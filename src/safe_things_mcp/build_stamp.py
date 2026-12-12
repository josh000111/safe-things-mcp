"""Build stamp: lets health() say which code this server process is running.

The fingerprint taken when the process started is kept, and health() also
hashes the files on disk now. If the two differ, the folder was edited after
the server started and the server must be restarted to pick the edit up.

Everything here is best-effort and read-only: a missing ``git`` or a bundled
install with no ``.git`` yields ``git: None``, never an error.
"""
from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent


def source_hash(root: Path | None = None) -> str | None:
    """12-hex SHA-256 over every .py file's relative path and bytes, in sorted order.

    None when there are no .py files (a packaged/frozen install), so callers never
    mistake the hash of nothing for a real fingerprint."""
    root = root or PACKAGE_ROOT
    digest = hashlib.sha256()
    found = False
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        found = True
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:12] if found else None


def _has_git_dir(root: Path) -> bool:
    """True when ``root`` sits inside a git checkout (a .git within 4 levels up)."""
    return any((p / ".git").exists() for p in [root, *list(root.parents)[:4]])


def git_info(root: Path | None = None) -> dict[str, Any] | None:
    """Short commit and dirty flag of the repo containing ``root``; None if unavailable."""
    root = root or PACKAGE_ROOT
    if not _has_git_dir(root):
        # Packaged installs have no .git. Never launch `git` then: on a Mac without
        # developer tools it pops an "install command line tools" dialog.
        return None

    def git(*args: str) -> str | None:
        try:
            done = subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True, text=True, timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    commit = git("rev-parse", "--short", "HEAD")
    if commit is None:
        return None
    status = git("status", "--porcelain", "--", str(root))
    return {"commit": commit, "dirty": bool(status)}


def capture_start(root: Path | None = None) -> dict[str, Any]:
    return {
        "source_hash": source_hash(root),
        "git": git_info(root),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


_START = capture_start()  # taken at import, i.e. when the server process starts


def report() -> dict[str, Any]:
    now = source_hash(PACKAGE_ROOT)
    return {
        "package_path": str(PACKAGE_ROOT),
        "process_started_at": _START["started_at"],
        "git": _START["git"],
        "source_hash_at_start": _START["source_hash"],
        "source_hash_now": now,
        "source_changed_since_start": (
            None if now is None or _START["source_hash"] is None
            else now != _START["source_hash"]
        ),
    }
