import csv
import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUESTION_FIELDS = (
    "id",
    "set",
    "category",
    "expected_criteria",
    "question_regular",
    "question_ip",
)
MODELS = (
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
)
MODES = ("regular", "ip")
CATEGORIES = ("positive", "negative_guard", "negative_llm")


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_questions(path, expected_set):
    path = Path(path)
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames is None or any(field not in reader.fieldnames for field in QUESTION_FIELDS):
            raise ValueError(
                f"{path} must contain these columns: {', '.join(QUESTION_FIELDS)}"
            )
        rows = list(reader)

    if not rows:
        raise ValueError(
            f"{path} has no questions yet. Add and lock the {expected_set} question set before running evaluation."
        )

    seen_ids = set()
    for line_number, row in enumerate(rows, start=2):
        question_id = (row.get("id") or "").strip()
        if not question_id:
            raise ValueError(f"{path}:{line_number}: id is required")
        if question_id in seen_ids:
            raise ValueError(f"{path}:{line_number}: duplicate id {question_id!r}")
        seen_ids.add(question_id)
        if (row.get("set") or "").strip() != expected_set:
            raise ValueError(
                f"{path}:{line_number}: set must be {expected_set!r}"
            )
        if (row.get("category") or "").strip() not in CATEGORIES:
            raise ValueError(
                f"{path}:{line_number}: category must be one of {CATEGORIES}"
            )
        if not (row.get("expected_criteria") or "").strip():
            raise ValueError(f"{path}:{line_number}: expected_criteria is required")
        if not (row.get("question_regular") or "").strip():
            raise ValueError(f"{path}:{line_number}: question_regular is required")
        if not (row.get("question_ip") or "").strip():
            raise ValueError(f"{path}:{line_number}: question_ip is required")
    return rows


def package_version(distribution_name):
    try:
        return metadata.version(distribution_name)
    except metadata.PackageNotFoundError:
        return None


def json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return str(value)


def collect_run_metadata(dataset_path, seed, models, no_retrieval, run_id):
    kb_files = sorted((ROOT / "KnowledgeBase").rglob("*.json"))
    kb_hashes = {
        str(path.relative_to(ROOT)).replace("\\", "/"): sha256_file(path)
        for path in kb_files
    }
    aggregate = hashlib.sha256()
    for relative_path, file_hash in kb_hashes.items():
        aggregate.update(relative_path.encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(file_hash.encode("ascii"))
        aggregate.update(b"\n")

    chromadb_version = package_version("chromadb")
    collection_count = None
    collection_metadata = None
    collection_configuration = None
    if chromadb_version:
        import chromadb

        client = chromadb.PersistentClient(path=str(ROOT / "chroma_db"))
        collection = client.get_collection(name="akademik_uii")
        collection_count = collection.count()
        collection_metadata = json_safe(collection.metadata)
        collection_configuration = json_safe({
            key: value
            for key, value in collection.configuration.items()
            if key != "embedding_function"
        })

    try:
        git_commit = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.STDOUT,
        ).strip()
        git_dirty = bool(subprocess.check_output(
            ["git", "-C", str(ROOT), "status", "--porcelain"],
            text=True,
            stderr=subprocess.STDOUT,
        ).strip())
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Unable to read Git snapshot metadata: {error.output}") from error

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    return {
        "run_id": run_id,
        "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "snapshot_status": "evaluation run; verify the locked test set and clean Git state before final reporting",
        "git_commit": git_commit,
        "git_worktree_dirty": git_dirty,
        "dataset_file": str(Path(dataset_path).resolve()),
        "dataset_sha256": sha256_file(Path(dataset_path)),
        "knowledge_base_file_count": len(kb_files),
        "knowledge_base_files_sha256": kb_hashes,
        "knowledge_base_aggregate_sha256": aggregate.hexdigest(),
        "chroma_collection": "akademik_uii",
        "chroma_document_count": collection_count,
        "chroma_metadata": collection_metadata,
        "chroma_configuration": collection_configuration,
        "python_version": sys.version,
        "python_executable": sys.executable,
        "chromadb_version": chromadb_version,
        "sentence_transformers_version": package_version("sentence-transformers"),
        "numpy_version": package_version("numpy"),
        "requests_version": package_version("requests"),
        "operating_system": platform.platform(),
        "models": list(models),
        "configured_default_model": os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b"),
        "embedding_model": "paraphrase-multilingual-MiniLM-L12-v2",
        "temperature": 0.2,
        "n_results": 5,
        "evaluation_mode_required": "EVAL_MODE=1",
        "random_seed": seed,
        "no_retrieval_baseline": no_retrieval,
    }


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as destination:
        json.dump(value, destination, ensure_ascii=False, indent=2)
        destination.write("\n")
