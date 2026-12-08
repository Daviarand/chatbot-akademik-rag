# Evaluation toolkit

This folder contains the evaluation runner and analysis tools for the academic RAG chatbot. It does not contain a final question set yet: `questions_dev.csv` and `questions_test.csv` are header-only templates and must be completed and reviewed before a run.

## What this evaluates

- The final answer path across the three allowlisted Groq models and Regular/IP language modes.
- A locked positive/negative question set with one answer attempt per model, mode, and question.
- End-to-end request latency for successful requests that actually invoke the LLM.
- Retrieval IDs, metadata, distances, timings, token usage when returned by Groq, status codes, and retry attempts.

Personal-record guard and deterministic course-package paths are recorded as their own paths. They are excluded from cross-model LLM latency summaries. The no-retrieval capability exists in the implementation for a possible future approved experiment, but it is **out of the current experiment scope** and must not be used for current development/final results unless the researcher explicitly changes that decision. No comparison claim between RAG and an LLM without retrieval is supported.

## Prepare the question sets

Fill `questions_dev.csv` and `questions_test.csv` using these columns:

```text
id,set,category,expected_criteria,question_regular,question_ip
```

Allowed `set` values are `dev` and `test`. Allowed categories:

- `positive`: answer is supported by the KB.
- `negative_guard`: personal-record question intentionally handled by the deterministic privacy guard.
- `negative_llm`: negative/ambiguous/out-of-domain question expected to reach the LLM and be refused or clarified.

Provide a criterion and both language variants for every row. Use the development set to validate scripts and discover implementation defects. Lock the final test set before any model answers it; do not add KB aliases or FAQs in response to a failed locked test. If a genuine bug is found, record and fix it transparently, then create a new evaluation snapshot and test-set version.

## Start the Flask server in evaluation mode

In PowerShell window 1:

```powershell
$env:EVAL_MODE = "1"
.\.venv\Scripts\python.exe app.py
```

The evaluation mode is enabled when the Flask process starts. Restart Flask after changing the environment variable. It accepts a per-request model only from this allowlist:

- `qwen/qwen3.8-27b`
- `openai/gpt-oss-20b`
- `openai/gpt-oss-120b`

Without `EVAL_MODE=1`, requests retain the normal response schema, ignore evaluation-only fields, and use the configured `GROQ_MODEL`. Evaluation calls go to Groq and can consume API quota. Never put API keys in the CSV files, commands, logs, or source control. The runner does not print the key.

## Pilot run on the development set

In PowerShell window 2, after filling `questions_dev.csv`:

```powershell
.\.venv\Scripts\python.exe evaluation\run_eval.py --set dev
```

The runner uses a fixed seed (`20261206` by default), shuffles questions, rotates model order across questions/modes, and sends a fresh request with empty `conversation_history` and `session_context` each time. Flask exposes a process-instance ID in evaluation metadata; the runner persists the first-seen IDs in `evaluation\runs\server_instances.json` and marks the first response observed from each server process as `warmup=True`. This works across development/final runs and runner resumes. Results remain stored, but warm-up rows are excluded from latency summaries. If the server receives a request but its response is lost before the runner can observe the process ID, the first later response from that process is the first observable warm-up marker.

The runner retries HTTP 429 and 5xx responses at most twice by default, honors `Retry-After`, and otherwise uses bounded backoff. Waiting between retries is excluded from measured request time. Every evaluation job is keyed by `(run_id, question_id, mode, model)` and has an `attempt_no`, final `status` (`success` or `failed`), `status_detail`, `rerun`, and `supersedes` record ID. Every attempt is appended to CSV and JSONL; failed rows are never removed.

On an ordinary resume, successful jobs are skipped. If the run contains failed jobs, the runner reports their count and stops before sending more requests; pass `--retry-failed` to retry only those previously failed jobs, while allowing never-attempted jobs to proceed. A retry appends a row with an incremented attempt number, `rerun=True`, and `supersedes` pointing to the prior failed row. Jobs with any successful row are never run again, preventing duplicate successes. If a retry still fails, that row stays in the output and another explicit `--retry-failed` is required. Existing CSVs with the earlier result schema are upgraded in place while preserving their rows and assigning attempt metadata.

Example failed-job recovery:

```powershell
.\.venv\Scripts\python.exe evaluation\run_eval.py --set dev --retry-failed
```

The command uses the same run identity inputs as the interrupted run. Because the run ID hashes the code and dataset, changing either creates a different run identity; do not change code/data while attempting to resume a frozen run. If retries still end in failure, the runner exits with a non-zero status after saving every attempt.

Rerun timing happens later and outside the alternating model order, so it is not pooled into the primary latency numbers. `analyze.py` uses only the last row per job for labels, status, failures, and latency. It reports `main` and `rerun` latency groups separately.

Outputs are stored under `evaluation\runs\<run-id>\`:

- `run_metadata.json`: Git commit/dirty state, KB hashes, Chroma count/configuration, software versions, model list, seed, and run configuration.
- `results.csv`: append-only attempts keyed by run, question, mode, and model, including raw answer, status, attempt number, retry lineage, and response JSON.
- `results.jsonl`: the same attempts in line-delimited JSON.
- `evaluation\runs\server_instances.json`: persistent registry of server process IDs whose first response has already been marked warm-up; generated files are git-ignored.

Do not treat development-set results as final research results.

## Check test-set overlap with indexed KB questions

After freezing the KB and before calling models:

```powershell
.\.venv\Scripts\python.exe evaluation\check_leakage.py --set test --threshold 0.90
```

The tool encodes each test question and each question variant extracted from indexed Q&A documents with `paraphrase-multilingual-MiniLM-L12-v2`, then reports the nearest cosine similarity. A score at/above the threshold is a manual review flag, not proof of leakage. Inspect each flagged pair and document the decision; do not automatically delete legitimate domain questions.

## Run the locked final test

Only after the final set, KB, code, and Chroma configuration are frozen:

```powershell
.\.venv\Scripts\python.exe evaluation\run_eval.py --set test
```

Do not pass `--no-retrieval` for the current study. The researcher decided on 2026-12-08 not to run a no-retrieval baseline. If the scope is explicitly changed later, treat that as a separate experiment with a separate run ID and note that privacy-guard cases still do not measure LLM refusal capability.

## Create and complete blinded labels

```powershell
.\.venv\Scripts\python.exe evaluation\make_label_sheet.py --results evaluation\runs\<run-id>\results.csv
```

This creates `label_sheet.csv` and a separate `private_label_key.csv`. Keep the private key away from reviewers until their labels are complete. Ask reviewers to fill `reviewer1_label` and, if available, `reviewer2_label` using `Correct` or `Incorrect`. Give the second reviewer the blinded sheet only. Keep the question's expected criteria visible to raters so they apply the same rubric.

## Analyze labels and latency

```powershell
.\.venv\Scripts\python.exe evaluation\analyze.py `
  --results evaluation\runs\<run-id>\results.csv `
  --labels evaluation\runs\<run-id>\label_sheet.csv `
  --key evaluation\runs\<run-id>\private_label_key.csv `
  --run-id <run-id>
```

Outputs:

- `confusion_metrics.csv`: TP/FN/TN/FP and accuracy, recall, specificity, precision per model/mode; negative-guard and negative-LLM subsets are shown separately as well as combined.
- `latency_summary.csv`: n, median, P90, min/max, answer length, HTTP 429 attempts, and failures, separated into `main` and `rerun`.
- `analysis.md`: readable summary including Cohen's kappa when both reviewers supplied labels.

Correctly refused negatives are TN; incorrectly answered negatives are FP. Correct positives are TP; incorrect positives are FN. Empty labels are not counted. Analysis uses the last recorded attempt for each job. Latency summaries use successful non-warmup LLM/greeting paths only; deterministic guard/package paths are excluded. Main measurement and rerun latency are reported separately. The recorded elapsed time sums HTTP attempt durations but excludes retry waiting time.

## Freeze checklist

The question templates are intentionally blank and no evaluation snapshot is frozen by this toolkit. Before creating a final Git commit/tag:

1. Complete, review, and lock the final question set; store its checksum.
2. Ensure the KB and code are the versions intended for final evaluation.
3. Run leakage review and the pilot tooling checks.
4. Verify the manifest has the expected commit, a clean Git worktree, KB hashes, Chroma count, and `hnsw.space=cosine`.
5. Commit only the intended source, tests, and locked evaluation assets. Do not include `.env`, private keys, or unrelated worktree edits.
6. Create `eval-freeze-v1` only after the actual test set is present and the snapshot has passed review. Do not change frozen app/KB inputs without creating and documenting a new version.

Until these steps are complete, do not report the toolkit templates as an experiment or claim a final accuracy result.
