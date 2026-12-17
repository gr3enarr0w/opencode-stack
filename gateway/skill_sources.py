"""Fetch and verify the SkillRet training split, keeping evaluation data separate."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

# ThakiCloud/SKILLRET, Apache-2.0. Only the published training files are inputs.
REVISION = "6583d7d2ed07644d0fb8938ed8178f3a7dc42a12"
BASE = f"https://huggingface.co/datasets/ThakiCloud/SKILLRET/resolve/{REVISION}/data"
SHA256 = {
    "queries": "e1189e402c74d11ba57af3bbc60308cc4a9b51f29f2de265e541d0599067624c",
    "skills": "b4978863f6c36c1d42af4a779f86b8e5809b4709c353aa698ec494e3ed663a2b",
    "qrels": "7480dbf936eeee9905c752a681b029bae8e13f67dcacdf4b716684ca21da83e1",
}


def verify(path, name):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != SHA256[name]:
        raise ValueError(f"SkillRet checksum mismatch for {name}")


def download(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name in SHA256:
        path = directory / f"{name}.jsonl"
        if path.exists():
            verify(path, name)
            continue
        with NamedTemporaryFile(dir=directory, delete=False) as tmp:
            staged = Path(tmp.name)
            try:
                with urlopen(f"{BASE}/{name}/train.jsonl", timeout=90) as response:
                    shutil.copyfileobj(response, tmp)
                tmp.flush()
                verify(staged, name)
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)


def records(directory, name):
    path = Path(directory) / f"{name}.jsonl"
    verify(path, name)
    with path.open(encoding="utf-8") as stream:
        yield from map(json.loads, stream)


def skillret_rows(directory):
    """Join publisher labels by ID. Never load or execute upstream skill code."""
    names = {r["id"]: r["name"] for r in records(directory, "skills")}
    labels = defaultdict(set)
    for row in records(directory, "qrels"):
        if row["relevance"] != 1 or row["skill_id"] not in names:
            raise ValueError("Unexpected SkillRet relevance or unknown skill")
        labels[row["query_id"]].add(row["skill_id"])
    for row in records(directory, "queries"):
        skills = sorted(labels.pop(row["id"], ()))
        if not skills or skills != sorted(row["skill_ids"]):
            raise ValueError(f"Inconsistent labels for {row['id']}")
        yield {
            "id": row["id"], "task": row["query"], "split": "train",
            "class": "single" if len(skills) == 1 else "complementary",
            "source": f"ThakiCloud/SKILLRET@{REVISION}", "stage": "initial",
            "expected_mode": "all", "expected_skills": skills,
            "skill_families": sorted({names[k] for k in skills}),
            "rejection_reasons": [],
        }
    if labels:
        raise ValueError("Unmatched SkillRet relevance judgments")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    download(parser.parse_args().directory)
