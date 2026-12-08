import json
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from evaluation import analyze, check_leakage, run_eval
from evaluation.common import MODELS, json_safe, read_questions

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def __init__(self, status_code, retry_after=None, body=None):
        self.status_code = status_code
        self.headers = {"Retry-After": retry_after} if retry_after else {}
        self.body = body or {"answer": "Test"}
        self.text = json.dumps(self.body)

    def json(self):
        return self.body


class FakeRequests:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.request_arguments = []

    def post(self, *args, **kwargs):
        self.request_arguments.append((args, kwargs))
        return next(self.responses)


class EvaluationToolTests(unittest.TestCase):
    @staticmethod
    def task():
        return {
            "run_id": "run-1",
            "question_id": "Q1",
            "mode": "regular",
            "model": MODELS[0],
            "set": "dev",
            "category": "positive",
            "expected_criteria": "Contains the supported fact.",
            "question": "Pertanyaan Indonesia",
        }

    @staticmethod
    def result_for(task, status_code, body=None):
        response_data = run_eval.run_request(
            FakeRequests([FakeResponse(status_code, body=body)]),
            "http://localhost/chat",
            {},
            retry_limit=0,
            timeout_seconds=1,
        )
        return run_eval.result_record(
            task["run_id"],
            task,
            False,
            response_data,
        )

    def test_failed_job_retries_as_new_attempt_then_success_is_not_repeated(self):
        task = self.task()
        first_attempt = {**task, "attempt_no": 1, "rerun": False}
        failed = self.result_for(first_attempt, 503)
        history = {
            run_eval.result_job_key(failed): [failed],
        }

        planned, failed_jobs = run_eval.plan_tasks([task], history, retry_failed=True)

        self.assertEqual(len(failed_jobs), 1)
        self.assertEqual(planned[0]["attempt_no"], 2)
        self.assertTrue(planned[0]["rerun"])
        self.assertEqual(planned[0]["supersedes"], failed["record_id"])

        succeeded = self.result_for(
            planned[0],
            200,
            {
                "answer": "Fakta didukung.",
                "eval_meta": {
                    "path": "llm",
                    "llm_ms": 150.0,
                    "server_instance_id": "server-1",
                },
            },
        )
        history[run_eval.result_job_key(succeeded)].append(succeeded)

        self.assertEqual(failed["status"], "failed")
        self.assertEqual(succeeded["status"], "success")
        self.assertNotEqual(failed["record_id"], succeeded["record_id"])
        self.assertEqual(
            run_eval.plan_tasks([task], history, retry_failed=True)[0],
            [],
        )
        self.assertEqual(run_eval.failed_job_count(history), 0)

    def test_still_failed_retry_is_preserved_and_requires_explicit_retry(self):
        task = self.task()
        failed = self.result_for(
            {**task, "attempt_no": 1, "rerun": False},
            503,
        )
        history = {run_eval.result_job_key(failed): [failed]}
        retry_task = run_eval.plan_tasks([task], history, retry_failed=True)[0][0]
        retry_failure = self.result_for(retry_task, 503)
        history[run_eval.result_job_key(retry_failure)].append(retry_failure)

        pending, failed_jobs = run_eval.plan_tasks(
            [task],
            history,
            retry_failed=False,
        )

        self.assertEqual(pending, [])
        self.assertEqual(len(failed_jobs), 1)
        self.assertEqual(run_eval.failed_job_count(history), 1)
        self.assertEqual(len(history[run_eval.result_job_key(failed)]), 2)
        self.assertEqual(retry_failure["attempt_no"], 2)
        self.assertEqual(retry_failure["supersedes"], failed["record_id"])

    def test_successful_job_is_never_scheduled_for_duplicate_success(self):
        task = self.task()
        succeeded = self.result_for(
            {**task, "attempt_no": 1, "rerun": False},
            200,
            {"answer": "Jawaban.", "eval_meta": {"path": "llm"}},
        )
        history = {run_eval.result_job_key(succeeded): [succeeded]}

        self.assertEqual(
            run_eval.plan_tasks([task], history, retry_failed=True)[0],
            [],
        )
        self.assertEqual(run_eval.failed_job_count(history), 0)

    def test_legacy_csv_migration_preserves_failed_rows_and_adds_attempt_fields(self):
        import csv
        import tempfile

        with tempfile.TemporaryDirectory() as temporary_directory:
            results_path = Path(temporary_directory) / "results.csv"
            legacy_fields = (
                "run_id",
                "record_id",
                "question_id",
                "mode",
                "model",
                "status",
            )
            with results_path.open("w", encoding="utf-8", newline="") as destination:
                writer = csv.DictWriter(destination, fieldnames=legacy_fields)
                writer.writeheader()
                writer.writerow({
                    "run_id": "run-1",
                    "record_id": "old-failed-row",
                    "question_id": "Q1",
                    "mode": "regular",
                    "model": MODELS[0],
                    "status": "http_error",
                })

            run_eval.migrate_results_csv(results_path)
            history = run_eval.load_job_history(results_path, "run-1")

            attempts = history[("run-1", "Q1", "regular", MODELS[0])]
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0]["record_id"], "old-failed-row")
            self.assertEqual(attempts[0]["attempt_no"], "1")
            self.assertEqual(attempts[0]["status"], "failed")
            self.assertEqual(attempts[0]["status_detail"], "http_error")

    def test_build_tasks_rotates_models_and_covers_each_question_mode_once(self):
        questions = [{
            "id": "Q1",
            "set": "dev",
            "category": "positive",
            "expected_criteria": "A fact",
            "question_regular": "Pertanyaan Indonesia",
            "question_ip": "English question",
        }]

        tasks = run_eval.build_tasks(questions, list(MODELS), seed=12)

        self.assertEqual(len(tasks), 6)
        self.assertEqual(
            [(task["mode"], task["model"]) for task in tasks],
            [
                ("regular", model)
                for model in MODELS
            ] + [
                ("ip", model)
                for model in MODELS[1:] + MODELS[:1]
            ],
        )
        self.assertEqual({task["question"] for task in tasks if task["mode"] == "regular"},
                         {"Pertanyaan Indonesia"})
        self.assertEqual({task["question"] for task in tasks if task["mode"] == "ip"},
                         {"English question"})

    @patch("evaluation.run_eval.time.sleep")
    def test_retry_after_is_honored_and_wait_is_outside_attempt_timings(self, sleep):
        client = FakeRequests([
            FakeResponse(429, retry_after="2"),
            FakeResponse(200),
        ])

        response, _, statuses, timings, error = run_eval.run_request(
            client,
            "http://localhost/chat",
            {},
            retry_limit=2,
            timeout_seconds=1,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(statuses, [429, 200])
        self.assertEqual(len(timings), 2)
        self.assertIsNone(error)
        sleep.assert_called_once_with(2.0)
        self.assertEqual(
            client.request_arguments[0][1],
            {"json": {}, "timeout": 1},
        )

    def test_resume_jsonl_discards_only_incomplete_trailing_record(self):
        with self.subTest("partial tail"):
            import tempfile

            with tempfile.TemporaryDirectory() as temporary_directory:
                path = Path(temporary_directory) / "results.jsonl"
                path.write_bytes(b'{"record_id":"complete"}\n{"record_id":')

                run_eval.repair_jsonl(path)

                self.assertEqual(
                    path.read_text(encoding="utf-8"),
                    '{"record_id":"complete"}\n',
                )

    def test_server_process_is_marked_warmup_only_once_across_runs(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary_directory:
            registry_path = Path(temporary_directory) / "server_instances.json"
            seen = run_eval.load_server_instances(registry_path)
            first_record = {"server_instance_id": "process-a", "warmup": False}
            later_record = {"server_instance_id": "process-a", "warmup": False}

            run_eval.mark_server_warmup(first_record, seen, registry_path)
            run_eval.mark_server_warmup(later_record, seen, registry_path)

            self.assertTrue(first_record["warmup"])
            self.assertFalse(later_record["warmup"])
            self.assertEqual(
                run_eval.load_server_instances(registry_path),
                {"process-a"},
            )

    def test_confusion_metrics_and_kappa_use_only_valid_labels(self):
        records = [
            {"record_id": "p1", "category": "positive"},
            {"record_id": "n1", "category": "negative_llm"},
            {"record_id": "g1", "category": "negative_guard"},
        ]
        labels = {
            "p1": "correct",
            "n1": "incorrect",
            "g1": "correct",
        }

        result = analyze.confusion_row("model", "regular", "all", records, labels)
        kappa = analyze.cohen_kappa([
            {"reviewer1_label": "Correct", "reviewer2_label": "Correct"},
            {"reviewer1_label": "Incorrect", "reviewer2_label": "Incorrect"},
        ])

        self.assertEqual((result["TP"], result["FN"], result["TN"], result["FP"]),
                         (1, 0, 1, 1))
        self.assertAlmostEqual(result["accuracy"], 2 / 3)
        self.assertEqual(kappa, 1.0)

    def test_analysis_uses_last_attempt_per_job(self):
        rows = [
            {
                "run_id": "run-1",
                "record_id": "record-failed",
                "question_id": "Q1",
                "mode": "regular",
                "model": MODELS[0],
                "status": "failed",
                "rerun": "False",
                "attempt_statuses": "[503]",
                "path": "llm",
                "llm_ms": "",
                "elapsed_seconds": "8.0",
                "answer_chars": "0",
                "warmup": "false",
            },
            {
                "run_id": "run-1",
                "record_id": "record-retry",
                "question_id": "Q1",
                "mode": "regular",
                "model": MODELS[0],
                "status": "success",
                "rerun": "True",
                "attempt_statuses": "[200]",
                "path": "llm",
                "llm_ms": "150",
                "elapsed_seconds": "4.0",
                "answer_chars": "20",
                "warmup": "false",
            },
            {
                "run_id": "run-1",
                "record_id": "record-main",
                "question_id": "Q2",
                "mode": "regular",
                "model": MODELS[0],
                "status": "success",
                "rerun": "False",
                "attempt_statuses": "[200]",
                "path": "llm",
                "llm_ms": "100",
                "elapsed_seconds": "1.0",
                "answer_chars": "10",
                "warmup": "false",
            },
        ]

        latest = analyze.latest_job_rows(rows)

        self.assertEqual(len(latest), 2)
        self.assertEqual(
            {row["record_id"] for row in latest},
            {"record-retry", "record-main"},
        )

    def test_analysis_reports_rerun_latency_separately(self):
        rows = [
            {
                "run_id": "run-1",
                "record_id": "record-main",
                "question_id": "Q2",
                "mode": "regular",
                "model": MODELS[0],
                "status": "success",
                "rerun": "False",
                "attempt_statuses": "[200]",
                "path": "llm",
                "llm_ms": "100",
                "elapsed_seconds": "1.0",
                "answer_chars": "10",
                "warmup": "false",
            },
            {
                "run_id": "run-1",
                "record_id": "record-retry",
                "question_id": "Q1",
                "mode": "regular",
                "model": MODELS[0],
                "status": "success",
                "rerun": "True",
                "attempt_statuses": "[200]",
                "path": "llm",
                "llm_ms": "150",
                "elapsed_seconds": "4.0",
                "answer_chars": "20",
                "warmup": "false",
            },
        ]

        summaries = analyze.summarize_latency(rows)
        summary_by_group = {
            row["measurement_group"]: row
            for row in summaries
        }

        self.assertEqual(summary_by_group["main"]["median_seconds"], 1.0)
        self.assertEqual(summary_by_group["rerun"]["median_seconds"], 4.0)
        self.assertEqual(summary_by_group["main"]["failed_jobs"], 0)

    def test_nearest_match_uses_cosine_for_normalized_vectors(self):
        nearest = check_leakage.nearest_matches(
            np.asarray([[1.0, 0.0]]),
            np.asarray([[0.0, 1.0], [1.0, 0.0]]),
            ["orthogonal", "match"],
        )

        self.assertEqual(nearest, [("match", 1.0)])

    def test_question_template_is_rejected_until_questions_are_added(self):
        with self.assertRaisesRegex(ValueError, "has no questions yet"):
            read_questions(ROOT / "evaluation" / "questions_dev.csv", "dev")

    def test_chroma_configuration_values_can_be_sanitized_for_json(self):
        class Configuration:
            def __str__(self):
                return "embedding configuration"

        self.assertEqual(json_safe({"configuration": Configuration()}),
                         {"configuration": "embedding configuration"})


if __name__ == "__main__":
    unittest.main()
