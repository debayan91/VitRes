#!/usr/bin/env python3
"""Analyze commit history from a Git backup and identify duplicate commit candidates.

This script works entirely from the backup export files created by `backup_repo.py`.
It does not modify the repository or execute any Git commands that change state.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, asdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PROMPT_STARTS = [
    "i ",
    "okay",
    "now",
    "make ",
    "can you",
    "why",
    "what",
    "go ahead",
    "continue",
]
PROMPT_CONTAINS = [
    "runtime error",
    "build error",
    "console error",
    "?",
]
GENERATED_KEYWORDS = [
    "implement",
    "configure",
    "initialize",
    "integrate",
    "refactor",
    "fix",
    "optimize",
    "add",
    "create",
    "update",
]

THRESHOLD_DEFAULT = 70
TOP_MATCHES = 100


@dataclass
class CommitRecord:
    hash: str
    date: str
    message: str
    patch_id: Optional[str]
    files_changed: int
    insertions: int
    deletions: int
    patch_text: str
    file_list: List[str]
    metadata: Dict[str, Any]


@dataclass
class ComparisonResult:
    commit_a: Dict[str, str]
    commit_b: Dict[str, str]
    score: float
    reasons: List[str]
    details: Dict[str, Any]


def print_progress(message: str) -> None:
    print(message, flush=True)


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def tokenize(text: str) -> Sequence[str]:
    return [token for token in re.findall(r"[a-z0-9']+", text.lower()) if token]


def intersection_ratio(a: Sequence[str], b: Sequence[str]) -> float:
    if not a or not b:
        return 0.0
    set_a = set(a)
    set_b = set(b)
    intersection = set_a & set_b
    union = set_a | set_b
    if not union:
        return 0.0
    return len(intersection) / len(union)


def ratio_from_counts(a: int, b: int) -> float:
    if a == 0 and b == 0:
        return 1.0
    if a == 0 or b == 0:
        return 0.0
    return min(a, b) / max(a, b)


def sequence_ratio(text_a: str, text_b: str) -> float:
    if not text_a or not text_b:
        return 0.0
    return SequenceMatcher(None, text_a, text_b).ratio()


def is_prompt_commit(message: str) -> bool:
    lower = message.strip().lower()
    if any(lower.startswith(prefix) for prefix in PROMPT_STARTS):
        return True
    if any(keyword in lower for keyword in PROMPT_CONTAINS):
        return True
    return False


def is_generated_commit(message: str) -> bool:
    lower = message.strip().lower()
    return any(lower.startswith(keyword + " ") or lower.startswith(keyword + "s ") for keyword in GENERATED_KEYWORDS)


def build_commit_record(backup_dir: Path, commit_meta: Dict[str, Any]) -> CommitRecord:
    commit_hash = commit_meta["hash"]
    detail_path = backup_dir / "commit_details" / f"{commit_hash}.json"
    patch_path = backup_dir / "patches" / f"{commit_hash}.patch"

    detail_data = load_json(detail_path)
    patch_text = patch_path.read_text(encoding="utf-8") if patch_path.exists() else ""

    diff_stats = detail_data.get("diff_stats", {})
    return CommitRecord(
        hash=commit_hash,
        date=commit_meta.get("commit_date", commit_meta.get("author_date", "")),
        message=commit_meta.get("commit_message", ""),
        patch_id=detail_data.get("patch_id"),
        files_changed=diff_stats.get("files_changed", 0),
        insertions=diff_stats.get("insertions", 0),
        deletions=diff_stats.get("deletions", 0),
        patch_text=patch_text,
        file_list=detail_data.get("file_list", []),
        metadata=detail_data.get("metadata", commit_meta),
    )


def score_file_overlap(files_a: Sequence[str], files_b: Sequence[str]) -> float:
    if not files_a and not files_b:
        return 1.0
    if not files_a or not files_b:
        return 0.0
    return intersection_ratio(files_a, files_b)


def score_message_similarity(a: str, b: str) -> float:
    normalized_a = normalize_text(a)
    normalized_b = normalize_text(b)
    seq_ratio = sequence_ratio(normalized_a, normalized_b)
    tokens_a = tokenize(normalized_a)
    tokens_b = tokenize(normalized_b)
    overlap = intersection_ratio(tokens_a, tokens_b)
    return max(seq_ratio, overlap)


def score_patch_text_similarity(a: str, b: str) -> float:
    return sequence_ratio(a, b)


def compare_commits(a: CommitRecord, b: CommitRecord) -> ComparisonResult:
    reasons: List[str] = []
    score = 0.0

    patch_id_match = a.patch_id and b.patch_id and a.patch_id == b.patch_id
    if patch_id_match:
        score += 50.0
        reasons.append("identical patch-id")

    file_overlap = score_file_overlap(a.file_list, b.file_list)
    score += file_overlap * 15.0
    if file_overlap == 1.0 and a.file_list:
        reasons.append("same files changed")
    elif file_overlap >= 0.5 and a.file_list:
        reasons.append("high file overlap")

    insertion_similarity = ratio_from_counts(a.insertions, b.insertions)
    deletion_similarity = ratio_from_counts(a.deletions, b.deletions)
    count_similarity = (insertion_similarity + deletion_similarity) / 2.0
    score += count_similarity * 10.0
    if count_similarity >= 0.9:
        reasons.append("similar insertion/deletion counts")

    msg_similarity = score_message_similarity(a.message, b.message)
    score += msg_similarity * 10.0
    if msg_similarity >= 0.7:
        reasons.append("similar commit messages")

    patch_similarity = score_patch_text_similarity(a.patch_text, b.patch_text)
    score += patch_similarity * 15.0
    if patch_similarity >= 0.7:
        reasons.append("similar patch content")

    if a.file_list and b.file_list and a.file_list == b.file_list:
        score += 5.0
        if "same files changed" not in reasons:
            reasons.append("exact file list match")

    if a.insertions == b.insertions and a.deletions == b.deletions and a.insertions != 0:
        score += 2.0
        reasons.append("equal insertion/deletion counts")

    score = min(100.0, max(0.0, score))

    if not reasons:
        if patch_id_match:
            reasons.append("identical patch-id")
        else:
            reasons.append("weak similarity")

    return ComparisonResult(
        commit_a={"hash": a.hash, "message": a.message},
        commit_b={"hash": b.hash, "message": b.message},
        score=round(score, 2),
        reasons=reasons,
        details={
            "file_overlap_ratio": round(file_overlap, 3),
            "insertion_similarity": round(insertion_similarity, 3),
            "deletion_similarity": round(deletion_similarity, 3),
            "message_similarity": round(msg_similarity, 3),
            "patch_similarity": round(patch_similarity, 3),
        },
    )


def build_json_safe_commit(record: CommitRecord) -> Dict[str, Any]:
    return {
        "hash": record.hash,
        "date": record.date,
        "message": record.message,
        "patch_id": record.patch_id,
        "files_changed": record.files_changed,
        "insertions": record.insertions,
        "deletions": record.deletions,
        "file_list": record.file_list,
    }


def save_json(path: Path, data: Any) -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=False)
        handle.write("\n")


def render_report(
    path: Path,
    total_commits: int,
    prompt_records: List[CommitRecord],
    generated_records: List[CommitRecord],
    duplicate_candidates: List[ComparisonResult],
    prompt_generated_matches: List[Dict[str, Any]],
    threshold: float,
) -> None:
    top_matches = sorted(duplicate_candidates, key=lambda item: item.score, reverse=True)[:TOP_MATCHES]
    strong_matches = [item for item in duplicate_candidates if item.score >= 90.0]
    unmatched_prompts = [match for match in prompt_generated_matches if match["score"] < threshold]
    unmatched_generated_hashes = {record.hash for record in generated_records}
    for match in prompt_generated_matches:
        if match["generated_commit"]:
            unmatched_generated_hashes.discard(match["generated_commit"]["hash"])

    with path.open("w", encoding="utf-8") as handle:
        handle.write(f"# Duplicate History Analysis\n\n")
        handle.write(f"Generated on: {datetime.now().isoformat()}\n\n")
        handle.write(f"## Summary\n\n")
        handle.write(f"- Total commits: {total_commits}\n")
        handle.write(f"- Prompt commits: {len(prompt_records)}\n")
        handle.write(f"- Generated commits: {len(generated_records)}\n")
        handle.write(f"- Duplicate candidate count: {len(duplicate_candidates)}\n")
        handle.write(f"- Strong matches (>90): {len(strong_matches)}\n")
        handle.write(f"- Prompt-to-generated matches below threshold ({threshold}): {len(unmatched_prompts)}\n")
        handle.write(f"- Unmatched generated commits: {len(unmatched_generated_hashes)}\n\n")

        handle.write("## Top 100 Strongest Matches\n\n")
        if top_matches:
            for index, match in enumerate(top_matches, 1):
                handle.write(f"### {index}. {match.commit_a['message']} ↔ {match.commit_b['message']}\n")
                handle.write(f"- Commit A: {match.commit_a['hash']}\n")
                handle.write(f"- Commit B: {match.commit_b['hash']}\n")
                handle.write(f"- Score: {match.score}\n")
                handle.write(f"- Reasons: {', '.join(match.reasons)}\n\n")
        else:
            handle.write("No duplicate candidates found.\n\n")

        handle.write("## Unmatched Prompt Commits\n\n")
        if unmatched_prompts:
            for match in unmatched_prompts:
                prompt = match["prompt_commit"]
                handle.write(f"- {prompt['hash']}: {prompt['message']} (best score: {match['score']})\n")
        else:
            handle.write("None. All prompt commits have a generated match above threshold.\n")
        handle.write("\n")

        handle.write("## Unmatched Generated Commits\n\n")
        if unmatched_generated_hashes:
            for commit_hash in sorted(unmatched_generated_hashes):
                handle.write(f"- {commit_hash}\n")
        else:
            handle.write("None. Every generated commit was the best match for at least one prompt commit.\n")
        handle.write("\n")

        handle.write("## Recommendations\n\n")
        handle.write(
            "- Review the top matched pairs first, especially those with identical patch-ids.\n"
            "- Treat prompt commits with strong generated matches as likely duplicates.\n"
            "- Confirm by examining actual patches and file lists before rewriting history.\n"
            "- Use the JSON outputs to drive any automated cleanup or rewrite script.\n"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Analyze backup commit exports and identify duplicate history candidates."
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Path to the backup directory containing commits.json, commit_details/, and patches/.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=THRESHOLD_DEFAULT,
        help="Minimum similarity score to include duplicate candidates.",
    )
    return parser.parse_args()


def find_backup_dir(root: Path) -> Optional[Path]:
    candidates = sorted(root.glob("repo_backup_*"))
    for candidate in candidates:
        if candidate.is_dir():
            required = {"commits.json", "commit_details", "patches"}
            entries = {entry.name for entry in candidate.iterdir()}
            if required.issubset(entries):
                return candidate
    return None


def main() -> int:
    args = parse_args()
    cwd = Path.cwd()
    backup_dir = args.backup_dir or find_backup_dir(cwd)
    if not backup_dir:
        print("Error: could not find a backup directory. Use --backup-dir to specify it.", file=sys.stderr)
        return 1

    print_progress("Loading commits...")
    commits_path = backup_dir / "commits.json"
    if not commits_path.exists():
        print(f"Error: commits.json not found in {backup_dir}", file=sys.stderr)
        return 1

    raw_commits = load_json(commits_path)
    records: List[CommitRecord] = []
    for index, commit_meta in enumerate(raw_commits, 1):
        print_progress(f"[{index}/{len(raw_commits)}] Processing commit {commit_meta.get('hash')}...")
        records.append(build_commit_record(backup_dir, commit_meta))

    total_commits = len(records)
    prompt_records = [record for record in records if is_prompt_commit(record.message)]
    generated_records = [record for record in records if is_generated_commit(record.message)]

    print_progress("Comparing commits...")
    duplicate_candidates: List[ComparisonResult] = []
    comparisons = 0
    for i in range(total_commits):
        for j in range(i + 1, total_commits):
            comparisons += 1
            if (comparisons % 1000) == 0:
                print_progress(f"Comparing commit {i + 1} of {total_commits}, pair {comparisons}...")
            result = compare_commits(records[i], records[j])
            if result.score >= args.threshold:
                duplicate_candidates.append(result)

    print_progress("Finding best prompt-to-generated matches...")
    generated_by_hash = {record.hash: record for record in generated_records}
    prompt_to_generated_matches: List[Dict[str, Any]] = []
    for prompt in prompt_records:
        best_match: Optional[Tuple[CommitRecord, float]] = None
        for generated in generated_records:
            match = compare_commits(prompt, generated)
            if best_match is None or match.score > best_match[1]:
                best_match = (generated, match.score)
        prompt_to_generated_matches.append(
            {
                "prompt_commit": build_json_safe_commit(prompt),
                "generated_commit": build_json_safe_commit(best_match[0]) if best_match else None,
                "score": round(best_match[1], 2) if best_match else 0.0,
            }
        )

    save_json(backup_dir / "duplicate_candidates.json", [asdict(result) for result in duplicate_candidates])
    save_json(backup_dir / "prompt_commits.json", [build_json_safe_commit(record) for record in prompt_records])
    save_json(backup_dir / "generated_commits.json", [build_json_safe_commit(record) for record in generated_records])
    save_json(backup_dir / "prompt_to_generated_matches.json", prompt_to_generated_matches)

    render_report(
        backup_dir / "analysis_report.md",
        total_commits=total_commits,
        prompt_records=prompt_records,
        generated_records=generated_records,
        duplicate_candidates=duplicate_candidates,
        prompt_generated_matches=prompt_to_generated_matches,
        threshold=args.threshold,
    )

    strong_matches = [item for item in duplicate_candidates if item.score >= 90.0]
    print("\nAnalysis completed.")
    print(f"Total commits: {total_commits}")
    print(f"Prompt commits: {len(prompt_records)}")
    print(f"Generated commits: {len(generated_records)}")
    print(f"Total comparisons: {comparisons}")
    print(f"Duplicate candidates: {len(duplicate_candidates)}")
    print(f"Strong matches (>90): {len(strong_matches)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
