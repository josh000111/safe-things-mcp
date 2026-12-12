"""Live tests (``*_live.py``) run only when explicitly asked for.

They create and delete items in whatever Things database the account has, so a
plain ``pytest`` must skip them. These tests run the real ``conftest.py`` over
throwaway dummy files in a subprocess; no real live test is executed.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

OPT_IN = "SAFE_THINGS_MCP_LIVE_TESTS"


def _run_dummy_suite(tmp_path: Path, opt_in: str | None) -> str:
    shutil.copy(Path(__file__).with_name("conftest.py"), tmp_path / "conftest.py")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_dummy_live.py").write_text("def test_live():\n    pass\n")
    (tmp_path / "test_dummy.py").write_text("def test_ordinary():\n    pass\n")

    env = {k: v for k, v in os.environ.items() if k not in (OPT_IN, "PYTEST_ADDOPTS")}
    if opt_in is not None:
        env[OPT_IN] = opt_in
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-rs", "-p", "no:cacheprovider"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize("opt_in", [None, "", "0"])
def test_live_tests_are_skipped_without_opt_in(tmp_path, opt_in):
    output = _run_dummy_suite(tmp_path, opt_in)

    assert "1 passed, 1 skipped" in output
    assert f"{OPT_IN}=1" in output  # the skip reason says how to opt in


def test_live_tests_run_with_opt_in(tmp_path):
    output = _run_dummy_suite(tmp_path, "1")

    assert "2 passed" in output


def test_opt_in_reason_wins_over_the_file_s_own_skip(tmp_path):
    (tmp_path / "test_token_live.py").write_text(
        "import pytest\n"
        "pytestmark = pytest.mark.skipif(True, reason='needs a token')\n"
        "def test_live():\n    pass\n"
    )

    output = _run_dummy_suite(tmp_path, None)

    assert "needs a token" not in output
    assert "SKIPPED [1] test_token_live.py" in output
    assert "1 passed, 2 skipped" in output
