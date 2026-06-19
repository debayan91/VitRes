#!/usr/bin/env python3
"""Create a forensic backup of a Git repository before history rewrites.

This script is intended to be executed from the root of a Git repository.
It produces a timestamped backup directory containing a full bundle, commit
JSON exports, patch files, commit detail JSON files, and a summary.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def run_git(args: Sequence[str], cwd: Path, capture_output: bool = True) -> str:
    """Run a git command and return stdout, raising a user-friendly exception."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=capture_output,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except FileNotFoundError as exc:
        raise RuntimeError("Git is not installed or not available on PATH.") from exc
    except subprocess.CalledProcessError as exc:
        stdout = exc.stdout.decode("utf-8", errors="ignore") if isinstance(exc.stdout, bytes) else exc.stdout
        stderr = exc.stderr.decode("utf-8", errors="ignore") if isinstance(exc.stderr, bytes) else exc.stderr
        raise RuntimeError(
            f"Git command failed: git {' '.join(args)}\nstdout:\n{stdout}\nstderr:\n{stderr}"
        ) from exc


def ensure_git_repository(cwd: Path) -> None:
    """Verify current working directory is a Git repository root."""
    if not (cwd / ".git").exists():
        raise RuntimeError("Current directory does not appear to be the root of a Git repository.")
    run_git(["rev-parse", "--is-inside-work-tree"], cwd)


def timestamp() -> str:
    """Return a timestamp string suitable for directory naming."""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def write_json(path: Path, data: Any) -> None:
    """Write JSON data to a file using a stable, indented format."""
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")


def get_current_branch(cwd: Path) -> str:
    """Return the current branch or detached HEAD description."""
    branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    return branch


def get_repo_name(cwd: Path) -> str:
    """Return the repository directory name."""
    return cwd.name


def get_all_commits(cwd: Path) -> List[str]:
    """Return all commit hashes reachable from all refs."""
    output = run_git(["rev-list", "--all"], cwd)
    if not output:
        return []
    return output.splitlines()


def get_branch_ref_map(cwd: Path) -> Dict[str, List[str]]:
    """Map commit hashes to branch names for direct ref tips."""
    output = run_git(
        [
            "for-each-ref",
            "--format=%(objectname)%00%(refname:short)",
            "refs/heads",
            "refs/remotes",
        ],
        cwd,
    )
    ref_map: Dict[str, List[str]] = {}
    for line in output.splitlines():
        if not line:
            continue
        commit_hash, ref_name = line.split("\x00", 1)
        ref_map.setdefault(commit_hash, []).append(ref_name)
    return ref_map


def parse_commit_metadata(cwd: Path, commit_hash: str) -> Dict[str, Any]:
    """Extract commit metadata including author, committer, parents, and message."""
    format_string = (
        "%H%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cI%x1f%B"
    )
    output = run_git(["show", "--quiet", f"--format={format_string}", commit_hash], cwd)
    fields = output.split("\x1f", 6)
    if len(fields) != 7:
        raise RuntimeError(f"Unexpected metadata format for commit {commit_hash}")

    hash_value, parents, author_name, author_email, author_date, commit_date, message = fields
    parent_hashes = parents.split() if parents else []
    message = message.rstrip("\n")

    return {
        "hash": hash_value,
        "parent_hashes": parent_hashes,
        "author_name": author_name,
        "author_email": author_email,
        "author_date": author_date,
        "commit_date": commit_date,
        "commit_message": message,
    }


def parse_shortstat(text: str) -> Tuple[int, int, int]:
    """Parse the Git shortstat output to retrieve changed files, insertions, deletions."""
    text = text.strip()
    if not text:
        return 0, 0, 0
    files_changed = insertions = deletions = 0
    parts = text.split(",")
    for part in parts:
        part = part.strip()
        if part.endswith("file changed") or part.endswith("files changed"):
            files_changed = int(part.split()[0])
        elif part.endswith("insertion(+)") or part.endswith("insertions(+)"):
            insertions = int(part.split()[0])
        elif part.endswith("deletion(-)") or part.endswith("deletions(-)"):
            deletions = int(part.split()[0])
    return files_changed, insertions, deletions


def get_commit_stats(cwd: Path, commit_hash: str) -> Dict[str, Any]:
    """Retrieve shortstats and commit message for a single commit."""
    format_string = "%H%x1f%B"
    output = run_git(["show", "--quiet", f"--format={format_string}", "--shortstat", commit_hash], cwd)
    if not output:
        raise RuntimeError(f"Unexpected show output for commit stats {commit_hash}")

    lines = output.splitlines()
    header = lines[0]
    _, message = header.split("\x1f", 1)

    shortstat_line = ""
    if len(lines) > 1:
        for line in reversed(lines[1:]):
            trimmed = line.strip()
            if trimmed and ("changed" in trimmed or "files changed" in trimmed or "insertion" in trimmed or "deletion" in trimmed):
                shortstat_line = trimmed
                break

    files_changed, insertions, deletions = parse_shortstat(shortstat_line)
    return {
        "hash": commit_hash,
        "files_changed": files_changed,
        "insertions": insertions,
        "deletions": deletions,
        "commit_message": message.rstrip("\n"),
    }


def get_commit_file_list(cwd: Path, commit_hash: str) -> List[str]:
    """Get the list of files touched by a commit."""
    output = run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", commit_hash], cwd)
    if not output:
        return []
    return output.splitlines()


def get_commit_diff_stats(cwd: Path, commit_hash: str) -> Dict[str, int]:
    """Get diff stats for a commit as a dictionary."""
    output = run_git(["show", "--quiet", "--shortstat", "--format=", commit_hash], cwd)
    files_changed, insertions, deletions = parse_shortstat(output)
    return {
        "files_changed": files_changed,
        "insertions": insertions,
        "deletions": deletions,
    }


def get_patch_id(cwd: Path, commit_hash: str) -> Optional[str]:
    """Compute a stable patch-id for a commit."""
    try:
        patch_output = subprocess.run(
            ["git", "show", commit_hash],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        patch_id = subprocess.run(
            ["git", "patch-id", "--stable"],
            cwd=str(cwd),
            input=patch_output.stdout,
            capture_output=True,
            text=True,
            check=True,
        )
        patch_lines = [line.strip() for line in patch_id.stdout.splitlines() if line.strip()]
        if not patch_lines:
            return None
        first_line = patch_lines[0]
        parts = first_line.split()
        return parts[0] if parts else None
    except subprocess.CalledProcessError:
        return None


def write_patch_file(cwd: Path, commit_hash: str, destination: Path) -> None:
    """Write the raw commit patch to a file."""
    patch = run_git(["show", commit_hash], cwd)
    destination.write_text(patch + "\n", encoding="utf-8")


def build_summary(
    cwd: Path,
    total_commits: int,
    total_branches: int,
    first_commit_date: str,
    last_commit_date: str,
    backup_timestamp: str,
) -> Dict[str, Any]:
    """Build the summary object for the backup."""
    return {
        "repository_name": get_repo_name(cwd),
        "current_branch": get_current_branch(cwd),
        "total_commits": total_commits,
        "total_branches": total_branches,
        "first_commit_date": first_commit_date,
        "last_commit_date": last_commit_date,
        "backup_creation_timestamp": backup_timestamp,
    }


def get_bundle_size(bundle_path: Path) -> int:
    """Return file size in bytes for the bundle."""
    return bundle_path.stat().st_size


def main() -> int:
    cwd = Path.cwd()
    try:
        ensure_git_repository(cwd)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    backup_stamp = timestamp()
    backup_dir = cwd / f"repo_backup_{backup_stamp}"
    patches_dir = backup_dir / "patches"
    commit_details_dir = backup_dir / "commit_details"

    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
        patches_dir.mkdir(parents=True, exist_ok=False)
        commit_details_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        print(
            f"Error: backup directory already exists: {backup_dir}. Please remove it or rerun later.",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"Error creating backup directories: {exc}", file=sys.stderr)
        return 1

    bundle_path = backup_dir / "repo.bundle"
    try:
        print("Creating Git bundle...")
        run_git(["bundle", "create", str(bundle_path), "--all"], cwd)
    except RuntimeError as exc:
        print(f"Error creating bundle: {exc}", file=sys.stderr)
        return 1

    print("Collecting branch references...")
    branch_ref_map = get_branch_ref_map(cwd)
    try:
        branch_names = run_git(["branch", "--all", "--format=%(refname:short)"], cwd).splitlines()
        total_branches = len([name for name in branch_names if name.strip()])
    except RuntimeError:
        total_branches = len({ref for refs in branch_ref_map.values() for ref in refs})

    print("Collecting commit list...")
    commit_hashes = get_all_commits(cwd)
    total_commits = len(commit_hashes)
    if total_commits == 0:
        print("No commits found in this repository.", file=sys.stderr)
        return 1

    commits_export: List[Dict[str, Any]] = []
    stats_export: List[Dict[str, Any]] = []
    first_commit_date: Optional[str] = None
    last_commit_date: Optional[str] = None

    for index, commit_hash in enumerate(commit_hashes, start=1):
        print(f"[{index}/{total_commits}] Exporting commit {commit_hash}...")
        metadata = parse_commit_metadata(cwd, commit_hash)
        metadata["branch_references"] = branch_ref_map.get(commit_hash, [])

        commit_date = metadata["commit_date"]
        if first_commit_date is None or commit_date < first_commit_date:
            first_commit_date = commit_date
        if last_commit_date is None or commit_date > last_commit_date:
            last_commit_date = commit_date

        commits_export.append(metadata)
        stats_export.append(get_commit_stats(cwd, commit_hash))

        patch_file = patches_dir / f"{commit_hash}.patch"
        write_patch_file(cwd, commit_hash, patch_file)

        commit_detail: Dict[str, Any] = {
            "metadata": metadata,
            "file_list": get_commit_file_list(cwd, commit_hash),
            "diff_stats": get_commit_diff_stats(cwd, commit_hash),
            "patch_id": get_patch_id(cwd, commit_hash),
        }
        commit_details_path = commit_details_dir / f"{commit_hash}.json"
        write_json(commit_details_path, commit_detail)

    write_json(backup_dir / "commits.json", commits_export)
    write_json(backup_dir / "commit_stats.json", stats_export)
    summary = build_summary(
        cwd,
        total_commits=total_commits,
        total_branches=total_branches,
        first_commit_date=first_commit_date or "",
        last_commit_date=last_commit_date or "",
        backup_timestamp=backup_stamp,
    )
    write_json(backup_dir / "summary.json", summary)

    bundle_size = get_bundle_size(bundle_path)
    patch_count = len(list(patches_dir.glob("*.patch")))

    print("\nBackup completed successfully.")
    print(f"Backup location: {backup_dir}")
    print(f"Total commits exported: {total_commits}")
    print(f"Bundle size: {bundle_size} bytes")
    print(f"Patch count: {patch_count}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
