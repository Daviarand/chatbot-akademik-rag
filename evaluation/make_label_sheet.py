import argparse
import csv
import random
import secrets
from pathlib import Path

if __package__:
    from .common import ROOT
else:
    from common import ROOT

LABEL_FIELDS = (
    "blind_id",
    "question_id",
    "set",
    "category",
    "mode",
    "question",
    "expected_criteria",
    "answer",
    "reviewer1_label",
    "reviewer2_label",
)
KEY_FIELDS = (
    "blind_id",
    "record_id",
    "run_id",
    "model",
    "mode",
    "question_id",
)


def main():
    parser = argparse.ArgumentParser(
        description="Create a blinded answer-rating sheet and a separate private key."
    )
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--sheet-output", type=Path)
    parser.add_argument("--key-output", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--seed", type=int, default=20261206)
    args = parser.parse_args()

    with args.results.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        required = {
            "run_id", "record_id", "question_id", "set", "category", "mode",
            "question", "expected_criteria", "answer", "status", "model",
        }
        if reader.fieldnames is None or not required.issubset(reader.fieldnames):
            raise ValueError(f"{args.results} does not have the required evaluation fields")
        records = [
            row for row in reader
            if row.get("status") == "success"
            and (not args.run_id or row.get("run_id") == args.run_id)
        ]

    if not records:
        raise ValueError("No successful evaluation answers were found for the requested run.")

    random.Random(args.seed).shuffle(records)
    sheet_path = args.sheet_output or args.results.parent / "label_sheet.csv"
    key_path = args.key_output or args.results.parent / "private_label_key.csv"
    sheet_path = sheet_path.resolve()
    key_path = key_path.resolve()
    if sheet_path == key_path:
        raise ValueError("The blinded rating sheet and private key must be separate files.")
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)

    label_rows = []
    key_rows = []
    for row in records:
        blind_id = "BLIND-" + secrets.token_hex(6)
        label_rows.append({
            "blind_id": blind_id,
            "question_id": row["question_id"],
            "set": row["set"],
            "category": row["category"],
            "mode": row["mode"],
            "question": row["question"],
            "expected_criteria": row["expected_criteria"],
            "answer": row["answer"],
            "reviewer1_label": "",
            "reviewer2_label": "",
        })
        key_rows.append({
            "blind_id": blind_id,
            "record_id": row["record_id"],
            "run_id": row["run_id"],
            "model": row["model"],
            "mode": row["mode"],
            "question_id": row["question_id"],
        })

    with sheet_path.open("w", encoding="utf-8-sig", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=LABEL_FIELDS)
        writer.writeheader()
        writer.writerows(label_rows)
    with key_path.open("w", encoding="utf-8-sig", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=KEY_FIELDS)
        writer.writeheader()
        writer.writerows(key_rows)

    print(f"Blind rating sheet: {sheet_path}")
    print(f"Private mapping key: {key_path}")
    print("Keep the private key away from reviewers until their labels are complete.")


if __name__ == "__main__":
    main()
