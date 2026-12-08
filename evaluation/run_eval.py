import argparse
import csv
import hashlib
import json
import random
import time
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

if __package__:
    from .common import (
        MODELS,
        MODES,
        ROOT,
        collect_run_metadata,
        read_questions,
        write_json,
    )
else:
    from common import MODELS, MODES, ROOT, collect_run_metadata, read_questions, write_json

RESULT_FIELDS = (
    "run_id",
    "record_id",
    "attempt_no",
    "rerun",
    "supersedes",
    "question_id",
    "set",
    "category",
    "expected_criteria",
    "mode",
    "model",
    "question",
    "status",
    "status_detail",
    "http_status",
    "attempt_statuses",
    "retry_count",
    "warmup",
    "server_instance_id",
    "elapsed_seconds",
    "attempt_elapsed_seconds",
    "path",
    "retrieval_ms",
    "llm_ms",
    "total_server_ms",
    "answer",
    "answer_chars",
    "answer_tokens",
    "prompt_tokens",
    "finish_reason",
    "sources",
    "retrieved",
    "response_json",
    "error",
)


def retry_delay(response, retry_number):
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                retry_time = parsedate_to_datetime(retry_after)
                if retry_time.tzinfo is None:
                    retry_time = retry_time.replace(tzinfo=timezone.utc)
                return max(
                    0.0,
                    (retry_time - datetime.now(timezone.utc)).total_seconds(),
                )
            except (TypeError, ValueError, OverflowError):
                pass
    return min(float(2 ** retry_number), 8.0)


def repair_jsonl(path):
    if not path.exists():
        return
    raw_lines = path.read_bytes().splitlines(keepends=True)
    valid_lines = []
    for line in raw_lines:
        try:
            json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            break
        valid_lines.append(line)
    if len(valid_lines) != len(raw_lines):
        temporary_path = path.with_suffix(path.suffix + ".tmp")
        temporary_path.write_bytes(b"".join(valid_lines))
        temporary_path.replace(path)


def result_job_key(row):
    return (
        row.get("run_id", ""),
        row.get("question_id", ""),
        row.get("mode", ""),
        row.get("model", ""),
    )


def normalize_result_row(row):
    normalized = {field: row.get(field, "") for field in RESULT_FIELDS}
    old_status = normalized["status"]
    if old_status not in {"success", "failed"}:
        normalized["status_detail"] = normalized["status_detail"] or old_status
        normalized["status"] = "success" if old_status == "success" else "failed"
    return normalized


def load_job_history(path, run_id):
    if not path.exists():
        return {}
    required_fields = {
        "run_id",
        "record_id",
        "question_id",
        "mode",
        "model",
        "status",
    }
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames is None or not required_fields.issubset(reader.fieldnames):
            raise ValueError(f"{path} has an incompatible result schema")
        history = {}
        attempts_by_job = defaultdict(int)
        for raw_row in reader:
            row = normalize_result_row(raw_row)
            if row.get("run_id") != run_id:
                continue
            key = result_job_key(row)
            attempts_by_job[key] += 1
            if not row.get("attempt_no"):
                row["attempt_no"] = attempts_by_job[key]
            history.setdefault(key, []).append(row)
        return history


def migrate_results_csv(path):
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames == list(RESULT_FIELDS):
            return
        if reader.fieldnames is None:
            raise ValueError(f"{path} has no result CSV header")
        required_fields = {
            "run_id",
            "record_id",
            "question_id",
            "mode",
            "model",
            "status",
        }
        if not required_fields.issubset(reader.fieldnames):
            raise ValueError(f"{path} has an incompatible result schema")
        rows = list(reader)

    attempts_by_job = defaultdict(int)
    migrated_rows = []
    for raw_row in rows:
        row = normalize_result_row(raw_row)
        key = result_job_key(row)
        attempts_by_job[key] += 1
        if not row.get("attempt_no"):
            row["attempt_no"] = attempts_by_job[key]
        if not row.get("rerun"):
            row["rerun"] = "False"
        if not row.get("supersedes"):
            row["supersedes"] = ""
        migrated_rows.append(row)

    temporary_path = path.with_suffix(path.suffix + ".tmp")
    try:
        with temporary_path.open("w", encoding="utf-8-sig", newline="") as destination:
            writer = csv.DictWriter(destination, fieldnames=RESULT_FIELDS)
            writer.writeheader()
            writer.writerows(migrated_rows)
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def plan_tasks(tasks, history, retry_failed):
    failed_jobs = {
        key: attempts
        for key, attempts in history.items()
        if attempts and attempts[-1]["status"] == "failed"
        and not any(attempt["status"] == "success" for attempt in attempts)
    }
    if failed_jobs and not retry_failed:
        return [], failed_jobs

    planned = []
    for task in tasks:
        key = (
            task.get("run_id", ""),
            task["question_id"],
            task["mode"],
            task["model"],
        )
        attempts = history.get(key, [])
        if any(attempt["status"] == "success" for attempt in attempts):
            continue
        if attempts:
            latest = attempts[-1]
            if latest["status"] != "failed":
                continue
            planned.append({
                **task,
                "attempt_no": max(int(attempt["attempt_no"] or 0) for attempt in attempts) + 1,
                "rerun": True,
                "supersedes": latest["record_id"],
            })
        else:
            planned.append({
                **task,
                "attempt_no": 1,
                "rerun": False,
                "supersedes": "",
            })
    return planned, failed_jobs


def failed_job_count(history):
    return sum(
        bool(attempts)
        and attempts[-1]["status"] == "failed"
        and not any(attempt["status"] == "success" for attempt in attempts)
        for attempts in history.values()
    )


def load_server_instances(path):
    if not path.exists():
        return set()
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(
        value.get("server_instance_ids"), list
    ):
        raise ValueError(f"{path} has an incompatible server instance registry")
    return set(value["server_instance_ids"])


def mark_server_warmup(record, seen_server_instances, registry_path):
    server_instance_id = record.get("server_instance_id")
    record["warmup"] = bool(
        server_instance_id and server_instance_id not in seen_server_instances
    )
    if record["warmup"]:
        seen_server_instances.add(server_instance_id)
        write_json(
            registry_path,
            {"server_instance_ids": sorted(seen_server_instances)},
        )
    return record


def make_run_id(dataset_path, seed, models, no_retrieval, base_url):
    source_files = [
        ROOT / "app.py",
        ROOT / "ingest.py",
        *sorted((ROOT / "KnowledgeBase").rglob("*.json")),
        *sorted(path for path in (ROOT / "evaluation").glob("*.py")),
    ]
    identity = {
        "dataset_sha256": hashlib.sha256(Path(dataset_path).read_bytes()).hexdigest(),
        "source_sha256": {
            str(path.relative_to(ROOT)).replace("\\", "/"): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in source_files
        },
        "seed": seed,
        "models": models,
        "no_retrieval": no_retrieval,
        "base_url": base_url.rstrip("/"),
    }
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]


def run_request(session, url, payload, retry_limit, timeout_seconds):
    attempt_statuses = []
    attempt_elapsed_seconds = []
    response = None
    request_error = None

    for attempt in range(retry_limit + 1):
        started = time.perf_counter()
        try:
            response = session.post(url, json=payload, timeout=timeout_seconds)
            elapsed = time.perf_counter() - started
            attempt_elapsed_seconds.append(elapsed)
            attempt_statuses.append(response.status_code)
            request_error = None
        except requests.RequestException as error:
            elapsed = time.perf_counter() - started
            attempt_elapsed_seconds.append(elapsed)
            attempt_statuses.append(None)
            request_error = f"{type(error).__name__}: {error}"
            break

        should_retry = response.status_code == 429 or 500 <= response.status_code <= 599
        if not should_retry or attempt == retry_limit:
            break
        time.sleep(retry_delay(response, attempt + 1))

    body = None
    if response is not None:
        try:
            body = response.json()
        except requests.exceptions.JSONDecodeError:
            body = None
    return (
        response,
        body,
        attempt_statuses,
        attempt_elapsed_seconds,
        request_error,
    )


def build_tasks(questions, models, seed):
    ordered_questions = list(questions)
    random.Random(seed).shuffle(ordered_questions)
    tasks = []
    for question_index, row in enumerate(ordered_questions):
        for mode_index, mode in enumerate(MODES):
            start_index = (question_index + mode_index) % len(models)
            rotated_models = models[start_index:] + models[:start_index]
            for model in rotated_models:
                question_field = "question_regular" if mode == "regular" else "question_ip"
                tasks.append({
                    "question_id": row["id"].strip(),
                    "set": row["set"].strip(),
                    "category": row["category"].strip(),
                    "expected_criteria": row["expected_criteria"].strip(),
                    "mode": mode,
                    "model": model,
                    "question": row[question_field].strip(),
                })
    return tasks


def result_record(
    run_id,
    task,
    warmup,
    response_data,
):
    response, body, statuses, timings, request_error = response_data
    final_status = response.status_code if response is not None else ""
    eval_meta = body.get("eval_meta") if isinstance(body, dict) else None
    answer = body.get("answer", "") if isinstance(body, dict) else ""
    sources = body.get("sources", []) if isinstance(body, dict) else []
    error = request_error

    if response is None:
        status_detail = "request_error"
    elif response.status_code != 200:
        status_detail = "http_error"
        if isinstance(body, dict):
            error = body.get("error") or body.get("message") or response.text[:1000]
        else:
            error = response.text[:1000]
    elif not isinstance(body, dict) or not isinstance(eval_meta, dict):
        status_detail = "missing_eval_meta"
        error = "Server did not return eval_meta. Start it with EVAL_MODE=1."
    elif not answer:
        status_detail = "api_error"
        error = body.get("error") or "Response did not contain an answer."
    else:
        status_detail = "success"

    usage = (eval_meta or {}).get("usage") or {}
    attempt_no = int(task.get("attempt_no", 1))
    record_id_data = (
        run_id,
        task["question_id"],
        task["mode"],
        task["model"],
        attempt_no,
    )
    record_id = hashlib.sha256(
        json.dumps(record_id_data, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]
    return {
        "run_id": run_id,
        "record_id": record_id,
        "attempt_no": attempt_no,
        "rerun": task.get("rerun", False),
        "supersedes": task.get("supersedes", ""),
        "question_id": task["question_id"],
        "set": task["set"],
        "category": task["category"],
        "expected_criteria": task["expected_criteria"],
        "mode": task["mode"],
        "model": task["model"],
        "question": task["question"],
        "status": "success" if status_detail == "success" else "failed",
        "status_detail": status_detail,
        "http_status": final_status,
        "attempt_statuses": json.dumps(statuses),
        "retry_count": max(0, len(statuses) - 1),
        "warmup": warmup,
        "server_instance_id": (eval_meta or {}).get("server_instance_id", ""),
        "elapsed_seconds": round(sum(timings), 6),
        "attempt_elapsed_seconds": json.dumps(
            [round(value, 6) for value in timings]
        ),
        "path": (eval_meta or {}).get("path", ""),
        "retrieval_ms": (eval_meta or {}).get("retrieval_ms", ""),
        "llm_ms": (eval_meta or {}).get("llm_ms", ""),
        "total_server_ms": (eval_meta or {}).get("total_server_ms", ""),
        "answer": answer,
        "answer_chars": len(answer) if isinstance(answer, str) else 0,
        "answer_tokens": usage.get("completion_tokens", ""),
        "prompt_tokens": usage.get("prompt_tokens", ""),
        "finish_reason": (eval_meta or {}).get("finish_reason", ""),
        "sources": json.dumps(sources, ensure_ascii=False),
        "retrieved": json.dumps(
            (eval_meta or {}).get("retrieved", []),
            ensure_ascii=False,
        ),
        "response_json": json.dumps(body, ensure_ascii=False) if body is not None else "",
        "error": error or "",
    }


def append_result(csv_writer, csv_file, jsonl_file, record):
    csv_writer.writerow(record)
    csv_file.flush()
    jsonl_file.write(json.dumps(record, ensure_ascii=False) + "\n")
    jsonl_file.flush()


def main():
    parser = argparse.ArgumentParser(
        description="Run the frozen academic-chatbot evaluation set against the local Flask API."
    )
    parser.add_argument("--set", choices=("dev", "test"), default="test")
    parser.add_argument("--questions", type=Path)
    parser.add_argument("--models", nargs="+", default=list(MODELS))
    parser.add_argument("--seed", type=int, default=20261206)
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--retry-limit", type=int, default=2)
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Rerun previously failed jobs without replacing their result rows.",
    )
    parser.add_argument("--no-retrieval", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()

    if not 0 <= args.retry_limit <= 2:
        parser.error("--retry-limit must be between 0 and 2")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if not args.models or len(set(args.models)) != len(args.models):
        parser.error("--models must contain unique allowed model names")
    unsupported_models = sorted(set(args.models) - set(MODELS))
    if unsupported_models:
        parser.error(f"unsupported model(s): {', '.join(unsupported_models)}")

    questions_path = args.questions or ROOT / "evaluation" / f"questions_{args.set}.csv"
    questions = read_questions(questions_path, args.set)
    run_id = make_run_id(
        questions_path,
        args.seed,
        args.models,
        args.no_retrieval,
        args.base_url,
    )
    output_dir = args.output_dir or ROOT / "evaluation" / "runs" / run_id
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    server_instances_path = ROOT / "evaluation" / "runs" / "server_instances.json"
    server_instances_path.parent.mkdir(parents=True, exist_ok=True)
    seen_server_instances = load_server_instances(server_instances_path)

    metadata_path = output_dir / "run_metadata.json"
    metadata_value = collect_run_metadata(
        questions_path,
        args.seed,
        args.models,
        args.no_retrieval,
        run_id,
    )
    if metadata_path.exists():
        previous_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if previous_metadata.get("run_id") != run_id:
            raise ValueError(
                f"{metadata_path} belongs to another run. Use a new --output-dir."
            )
    else:
        write_json(metadata_path, metadata_value)

    csv_path = output_dir / "results.csv"
    jsonl_path = output_dir / "results.jsonl"
    repair_jsonl(jsonl_path)
    migrate_results_csv(csv_path)
    history = load_job_history(csv_path, run_id)
    tasks = build_tasks(questions, args.models, args.seed)
    for task in tasks:
        task["run_id"] = run_id
    pending, failed_jobs = plan_tasks(tasks, history, args.retry_failed)
    planned_requests = len(tasks)
    print(f"Run ID: {run_id}")
    print(
        f"Questions: {len(questions)}; models: {len(args.models)}; "
        f"modes: {len(MODES)}"
    )
    successful_jobs = sum(
        any(attempt["status"] == "success" for attempt in attempts)
        for attempts in history.values()
    )
    print(
        f"Requests: {planned_requests}; successful jobs: {successful_jobs}; "
        f"previously failed jobs: {len(failed_jobs)}; pending: {len(pending)}"
    )
    print(f"Output directory: {output_dir}")
    print("Every request uses empty conversation history and session context.")
    if failed_jobs and not args.retry_failed:
        print(
            f"Found {len(failed_jobs)} failed job(s); no requests were sent. "
            "Run again with --retry-failed to append new attempts."
        )
        raise SystemExit(1)
    if args.retry_failed and failed_jobs:
        print(f"Retrying {len(failed_jobs)} failed job(s); earlier rows are preserved.")

    with csv_path.open(
        "a",
        encoding="utf-8",
        newline="",
    ) as csv_file, jsonl_path.open("a", encoding="utf-8", newline="\n") as jsonl_file:
        writer = csv.DictWriter(csv_file, fieldnames=RESULT_FIELDS)
        if csv_path.stat().st_size == 0:
            writer.writeheader()
            csv_file.flush()

        for index, task in enumerate(pending):
            payload = {
                "query": task["question"],
                "mode": task["mode"],
                "model": task["model"],
                "conversation_history": [],
                "session_context": {},
                "no_retrieval": args.no_retrieval,
            }
            response_data = run_request(
                requests,
                args.base_url.rstrip("/") + "/chat",
                payload,
                args.retry_limit,
                args.timeout,
            )
            record = result_record(run_id, task, False, response_data)
            mark_server_warmup(
                record,
                seen_server_instances,
                server_instances_path,
            )
            append_result(writer, csv_file, jsonl_file, record)
            print(
                f"{index + 1}/{len(pending)} {task['question_id']} "
                f"{task['mode']} {task['model']}: {record['status']} "
                f"attempt={record['attempt_no']} "
                f"HTTP {record['http_status'] or 'n/a'} "
                f"elapsed={record['elapsed_seconds']}s retries={record['retry_count']}"
            )

    updated_history = load_job_history(csv_path, run_id)
    unresolved_failures = failed_job_count(updated_history)
    if unresolved_failures:
        print(
            f"{unresolved_failures} job(s) remain failed. "
            "Their rows are preserved; use --retry-failed to attempt them again."
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
