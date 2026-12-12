"""health() build stamp: which code is this server process actually running?

``source_hash`` fingerprints the package's .py files. The value taken when the
process started is kept, and health() also reports the on-disk value now, so a
server running stale code (edited after start, never restarted) is visible.
"""
from __future__ import annotations

import asyncio
import subprocess

from safe_things_mcp import build_stamp


def _pkg(tmp_path):
    root = tmp_path / "pkg"
    (root / "sub").mkdir(parents=True)
    (root / "a.py").write_text("x = 1\n")
    (root / "sub" / "b.py").write_text("y = 2\n")
    (root / "notes.txt").write_text("ignored")
    return root


def test_source_hash_is_stable_and_ignores_non_python(tmp_path):
    root = _pkg(tmp_path)
    h = build_stamp.source_hash(root)
    assert h == build_stamp.source_hash(root) and len(h) == 12
    (root / "notes.txt").write_text("changed")
    assert build_stamp.source_hash(root) == h


def test_source_hash_changes_when_a_python_file_changes(tmp_path):
    root = _pkg(tmp_path)
    before = build_stamp.source_hash(root)
    (root / "sub" / "b.py").write_text("y = 3\n")
    assert build_stamp.source_hash(root) != before


def test_git_info_is_none_outside_a_repo(tmp_path):
    assert build_stamp.git_info(_pkg(tmp_path)) is None


def test_git_is_never_launched_without_a_git_dir(tmp_path, monkeypatch):
    """Packaged installs have no .git. On a Mac without developer tools, running
    `git` pops an install dialog, so it must not even be attempted."""
    def boom(*a, **k):
        raise AssertionError("git must not be run when there is no .git directory")
    monkeypatch.setattr(build_stamp.subprocess, "run", boom)
    assert build_stamp.git_info(_pkg(tmp_path)) is None


def test_frozen_install_without_py_files_reports_unavailable(tmp_path):
    """PyInstaller builds ship no .py files: say 'unavailable', not a fake constant hash."""
    empty = tmp_path / "frozen"
    empty.mkdir()
    assert build_stamp.source_hash(empty) is None


def test_report_for_frozen_install_does_not_claim_unchanged(tmp_path, monkeypatch):
    empty = tmp_path / "frozen"
    empty.mkdir()
    monkeypatch.setattr(build_stamp, "PACKAGE_ROOT", empty)
    monkeypatch.setattr(build_stamp, "_START", build_stamp.capture_start(empty))
    rep = build_stamp.report()
    assert rep["source_hash_at_start"] is None
    assert rep["source_changed_since_start"] is None


def test_git_info_reports_commit_and_dirty(tmp_path):
    root = _pkg(tmp_path)
    run = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True,
                                    capture_output=True)
    run("init", "-q")
    run("-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    info = build_stamp.git_info(root)
    assert len(info["commit"]) >= 7 and info["dirty"] is False
    (root / "a.py").write_text("x = 2\n")
    assert build_stamp.git_info(root)["dirty"] is True


def test_git_info_never_raises_when_git_is_missing(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("git")
    monkeypatch.setattr(build_stamp.subprocess, "run", boom)
    assert build_stamp.git_info(_pkg(tmp_path)) is None


def test_report_flags_source_edited_after_start(tmp_path, monkeypatch):
    root = _pkg(tmp_path)
    monkeypatch.setattr(build_stamp, "PACKAGE_ROOT", root)
    start = build_stamp.capture_start(root)
    monkeypatch.setattr(build_stamp, "_START", start)
    assert build_stamp.report()["source_changed_since_start"] is False
    (root / "a.py").write_text("x = 99\n")
    rep = build_stamp.report()
    assert rep["source_changed_since_start"] is True
    assert rep["source_hash_at_start"] != rep["source_hash_now"]
    assert {"package_path", "process_started_at", "git"} <= set(rep)


def test_health_includes_build_stamp():
    import json

    from mcp.server.fastmcp import FastMCP

    from safe_things_mcp.tools import meta

    mcp = FastMCP("t")
    meta.register(mcp)
    res = asyncio.run(mcp.call_tool("health", {}))
    out = res[1] if isinstance(res, tuple) else json.loads(res[0].text)
    build = out["build"]
    assert len(build["source_hash_at_start"]) == 12
    assert build["source_changed_since_start"] is False
    assert build["package_path"].endswith("safe_things_mcp")
