import argparse
import csv
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path


def read_csv(path):
    with Path(path).open("r", encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def normalize_label(value):
    normalized = (value or "").strip().lower()
    if normalized in {"correct", "benar"}:
        return "correct"
    if normalized in {"incorrect", "salah"}:
        return "incorrect"
    if not normalized:
        return ""
    raise ValueError(f"Unknown correctness label: {value!r}; use Correct or Incorrect.")


def percentage(numerator, denominator):
    return numerator / denominator if denominator else None


def confusion_row(model, mode, negative_category, records, labels):
    positives = [
        row for row in records
        if row.get("category") == "positive"
        and labels.get(row.get("record_id")) in {"correct", "incorrect"}
    ]
    negatives = [
        row for row in records
        if row.get("category") in {"negative_guard", "negative_llm"}
        and (negative_category == "all" or row.get("category") == negative_category)
        and labels.get(row.get("record_id")) in {"correct", "incorrect"}
    ]
    tp = sum(labels[row["record_id"]] == "correct" for row in positives)
    fn = sum(labels[row["record_id"]] == "incorrect" for row in positives)
    tn = sum(labels[row["record_id"]] == "correct" for row in negatives)
    fp = sum(labels[row["record_id"]] == "incorrect" for row in negatives)
    total = tp + fn + tn + fp
    return {
        "model": model,
        "mode": mode,
        "negative_group": negative_category,
        "TP": tp,
        "FN": fn,
        "TN": tn,
        "FP": fp,
        "n_labeled": total,
        "accuracy": percentage(tp + tn, total),
        "recall": percentage(tp, tp + fn),
        "specificity": percentage(tn, tn + fp),
        "precision": percentage(tp, tp + fp),
    }


def percentile(values, percentile_value):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile_value
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def cohen_kappa(labels):
    pairs = [
        (normalize_label(row.get("reviewer1_label")),
         normalize_label(row.get("reviewer2_label")))
        for row in labels
    ]
    pairs = [(first, second) for first, second in pairs if first and second]
    if not pairs:
        return None

    observed = sum(first == second for first, second in pairs) / len(pairs)
    categories = ("correct", "incorrect")
    expected = sum(
        (sum(first == category for first, _ in pairs) / len(pairs))
        * (sum(second == category for _, second in pairs) / len(pairs))
        for category in categories
    )
    if expected == 1:
        return 1.0 if observed == 1 else None
    return (observed - expected) / (1 - expected)


def latest_job_rows(rows):
    latest = {}
    for row in rows:
        key = (
            row.get("run_id", ""),
            row.get("question_id", ""),
            row.get("mode", ""),
            row.get("model", ""),
        )
        latest[key] = row
    return list(latest.values())


def summarize_latency(rows):
    grouped = defaultdict(list)
    for row in rows:
        measurement_group = (
            "rerun" if (row.get("rerun") or "").lower() == "true" else "main"
        )
        key = (row.get("model", ""), row.get("mode", ""), measurement_group)
        grouped[key].append(row)

    summaries = []
    for key in sorted(grouped):
        samples = []
        failed_attempts = []
        failed_jobs = 0
        for row in grouped[key]:
            try:
                statuses = json.loads(row.get("attempt_statuses") or "[]")
            except json.JSONDecodeError:
                statuses = []
            failed_attempts.extend(status for status in statuses if status != 200)
            failed_jobs += row.get("status") == "failed"
            if row.get("status") != "success" or row.get("warmup", "").lower() == "true":
                continue
            if row.get("path") not in {"llm", "greeting"} or not row.get("llm_ms"):
                continue
            try:
                latency = float(row["elapsed_seconds"])
            except (TypeError, ValueError):
                continue
            samples.append((latency, int(row.get("answer_chars") or 0)))

        latencies = [sample[0] for sample in samples]
        answer_lengths = [sample[1] for sample in samples]
        summaries.append({
            "model": key[0],
            "mode": key[1],
            "measurement_group": key[2],
            "n_successful_llm_nonwarmup": len(latencies),
            "median_seconds": statistics.median(latencies) if latencies else None,
            "p90_seconds": percentile(latencies, 0.90),
            "min_seconds": min(latencies) if latencies else None,
            "max_seconds": max(latencies) if latencies else None,
            "median_answer_chars": statistics.median(answer_lengths) if answer_lengths else None,
            "http_429_attempts": sum(status == 429 for status in failed_attempts),
            "failed_attempts": len(failed_attempts),
            "failed_jobs": failed_jobs,
        })
    return summaries


def write_csv(path, rows, fields):
    with Path(path).open("w", encoding="utf-8-sig", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def format_metric(value):
    return "" if value is None else f"{value:.4f}"


def main():
    parser = argparse.ArgumentParser(
        description="Analyze blinded correctness labels and evaluation latency results."
    )
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()

    results = read_csv(args.results)
    key_rows = read_csv(args.key)
    label_rows = read_csv(args.labels)
    key_by_blind_id = {row["blind_id"]: row for row in key_rows}
    label_by_record = {}
    selected_label_rows = []
    for row in label_rows:
        key = key_by_blind_id.get(row.get("blind_id"))
        if not key:
            raise ValueError(f"No private key entry found for blind id {row.get('blind_id')!r}")
        if args.run_id and key.get("run_id") != args.run_id:
            continue
        selected_label_rows.append(row)
        label_by_record[key["record_id"]] = normalize_label(
            row.get("reviewer1_label")
        )

    if args.run_id:
        results = [row for row in results if row.get("run_id") == args.run_id]
    if not results:
        raise ValueError("No result records match the requested run.")
    results = latest_job_rows(results)
    if not any(label_by_record.values()):
        raise ValueError("No primary reviewer labels were found; fill reviewer1_label first.")

    grouped = defaultdict(list)
    for row in results:
        grouped[(row.get("model", ""), row.get("mode", ""))].append(row)

    metrics = []
    for model, mode in sorted(grouped):
        records = grouped[(model, mode)]
        for negative_group in ("all", "negative_guard", "negative_llm"):
            metrics.append(
                confusion_row(
                    model,
                    mode,
                    negative_group,
                    records,
                    label_by_record,
                )
            )

    latency_summary = summarize_latency(results)

    kappa = cohen_kappa(selected_label_rows)
    output_dir = args.output_dir or args.results.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    metric_fields = (
        "model", "mode", "negative_group", "TP", "FN", "TN", "FP",
        "n_labeled", "accuracy", "recall", "specificity", "precision",
    )
    latency_fields = (
        "model", "mode", "measurement_group", "n_successful_llm_nonwarmup", "median_seconds",
        "p90_seconds", "min_seconds", "max_seconds", "median_answer_chars",
        "http_429_attempts", "failed_attempts", "failed_jobs",
    )
    write_csv(output_dir / "confusion_metrics.csv", metrics, metric_fields)
    write_csv(output_dir / "latency_summary.csv", latency_summary, latency_fields)

    lines = [
        "# Evaluation analysis",
        "",
        f"- Run ID: `{args.run_id or 'all rows in input'}`",
        f"- Cohen's kappa (reviewer 1 vs reviewer 2, labeled pairs): {format_metric(kappa)}",
        "- Confusion matrix and latency use only the last recorded attempt for each job.",
        "- Latency includes successful LLM/greeting paths only; warm-up, guard, and package paths are excluded.",
        "- Rerun latency is reported separately from the main measurement because reruns happen at a different time and outside the alternating model order.",
        "- Retry wait time is excluded; elapsed time sums HTTP attempt durations.",
        "",
        "## Confusion matrix and derived metrics",
        "",
        "| Model | Mode | Negative group | TP | FN | TN | FP | n | Accuracy | Recall | Specificity | Precision |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in metrics:
        lines.append(
            f"| {row['model']} | {row['mode']} | {row['negative_group']} | "
            f"{row['TP']} | {row['FN']} | {row['TN']} | {row['FP']} | "
            f"{row['n_labeled']} | {format_metric(row['accuracy'])} | "
            f"{format_metric(row['recall'])} | {format_metric(row['specificity'])} | "
            f"{format_metric(row['precision'])} |"
        )
    lines.extend([
        "",
        "## Latency and request outcomes",
        "",
        "| Model | Mode | Measurement | n | Median (s) | P90 (s) | Min (s) | Max (s) | Median answer chars | HTTP 429 attempts | Failed attempts | Failed jobs |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for row in latency_summary:
        lines.append(
            f"| {row['model']} | {row['mode']} | {row['measurement_group']} | "
            f"{row['n_successful_llm_nonwarmup']} | "
            f"{format_metric(row['median_seconds'])} | {format_metric(row['p90_seconds'])} | "
            f"{format_metric(row['min_seconds'])} | {format_metric(row['max_seconds'])} | "
            f"{format_metric(row['median_answer_chars'])} | {row['http_429_attempts']} | "
            f"{row['failed_attempts']} | {row['failed_jobs']} |"
        )
    (output_dir / "analysis.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Metrics: {output_dir / 'confusion_metrics.csv'}")
    print(f"Latency: {output_dir / 'latency_summary.csv'}")
    print(f"Report: {output_dir / 'analysis.md'}")


if __name__ == "__main__":
    main()
