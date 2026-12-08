import argparse
import csv
import re
from pathlib import Path

import numpy as np
import chromadb
from sentence_transformers import SentenceTransformer

if __package__:
    from .common import ROOT, read_questions
else:
    from common import ROOT, read_questions

EMBEDDING_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"
QUESTION_PATTERN = re.compile(r"^Pertanyaan:\s*(.*?)\s*\nJawaban:", re.DOTALL)


def extract_indexed_questions(documents):
    questions = []
    for document in documents:
        match = QUESTION_PATTERN.search(document or "")
        if match:
            question = match.group(1).strip()
            if question:
                questions.append(question)
    return list(dict.fromkeys(questions))


def nearest_matches(query_vectors, index_vectors, index_questions):
    similarities = np.matmul(query_vectors, index_vectors.T)
    best_indices = np.argmax(similarities, axis=1)
    return [
        (index_questions[index], float(similarities[row_index, index]))
        for row_index, index in enumerate(best_indices)
    ]


def main():
    parser = argparse.ArgumentParser(
        description="Flag evaluation questions semantically close to indexed KB questions."
    )
    parser.add_argument("--set", choices=("dev", "test"), default="test")
    parser.add_argument("--questions", type=Path)
    parser.add_argument("--threshold", type=float, default=0.90)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not -1.0 <= args.threshold <= 1.0:
        parser.error("--threshold must be between -1 and 1")

    questions_path = args.questions or ROOT / "evaluation" / f"questions_{args.set}.csv"
    questions = read_questions(questions_path, args.set)
    client = chromadb.PersistentClient(path=str(ROOT / "chroma_db"))
    collection = client.get_collection(name="akademik_uii")
    indexed = collection.get(include=["documents"])
    index_questions = extract_indexed_questions(indexed.get("documents") or [])
    if not index_questions:
        raise RuntimeError("No indexed question text was found in Chroma collection akademik_uii.")

    cases = []
    for row in questions:
        for mode, field in (
            ("regular", "question_regular"),
            ("ip", "question_ip"),
        ):
            cases.append({
                "id": row["id"],
                "mode": mode,
                "category": row["category"],
                "question": row[field].strip(),
            })

    model = SentenceTransformer(EMBEDDING_MODEL)
    query_vectors = model.encode(
        [case["question"] for case in cases],
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )
    index_vectors = model.encode(
        index_questions,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )
    matches = nearest_matches(query_vectors, index_vectors, index_questions)

    output_path = args.output or ROOT / "evaluation" / f"leakage_{args.set}.csv"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fields = (
        "question_id",
        "mode",
        "category",
        "question",
        "nearest_indexed_question",
        "cosine_similarity",
        "above_threshold",
        "threshold",
    )
    flagged = 0
    with output_path.open("w", encoding="utf-8-sig", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=fields)
        writer.writeheader()
        for case, (nearest, similarity) in zip(cases, matches):
            above_threshold = similarity >= args.threshold
            flagged += int(above_threshold)
            writer.writerow({
                "question_id": case["id"],
                "mode": case["mode"],
                "category": case["category"],
                "question": case["question"],
                "nearest_indexed_question": nearest,
                "cosine_similarity": f"{similarity:.6f}",
                "above_threshold": above_threshold,
                "threshold": args.threshold,
            })

    print(f"Indexed question variants: {len(index_questions)}")
    print(f"Evaluation question/mode pairs: {len(cases)}")
    print(f"Pairs at or above threshold {args.threshold}: {flagged}")
    print(f"Report: {output_path}")
    print("A high score is a review flag, not proof of data leakage.")


if __name__ == "__main__":
    main()
