"""A failed ``open`` must not leak the auth token in the error it raises."""
from __future__ import annotations

import subprocess
import traceback

import pytest

from safe_things_mcp.services import url_scheme

# Bound at import, before conftest's autouse fixture stubs ``url_scheme.launch``.
# ``subprocess.run`` is faked below, so nothing is ever opened.
REAL_LAUNCH = url_scheme.launch

TOKEN = "dummy-token-not-real"


@pytest.mark.parametrize("as_bytes", [True, False], ids=["bytes", "str"])
async def test_failed_open_masks_the_auth_token(monkeypatch, as_bytes):
    url = url_scheme.build_update_url(id="ABC", auth_token=TOKEN, completed=True)
    sent: list[list[str]] = []

    def failing_run(cmd, **kwargs):
        sent.append(cmd)
        echo = f"No application knows how to open URL {cmd[1]}"
        noise = echo.encode() if as_bytes else echo
        raise subprocess.CalledProcessError(1, cmd, output=noise, stderr=noise)

    monkeypatch.setattr(url_scheme.subprocess, "run", failing_run)

    with pytest.raises(subprocess.CalledProcessError) as caught:
        await REAL_LAUNCH(url)
    error = caught.value

    assert sent == [["open", url]]  # Things still gets the real token
    everything = "".join(
        [
            str(error),
            repr(error),
            repr((error.cmd, error.output, error.stderr)),
            "".join(traceback.format_exception(error)),
        ]
    )
    assert TOKEN not in everything
    assert "auth-token=***" in str(error)
    assert "id=ABC" in str(error) and "completed=true" in str(error)
    assert error.returncode == 1
    # ``raise ... from None`` would only hide the original; it must not be attached.
    assert error.__cause__ is None
    assert error.__context__ is None
