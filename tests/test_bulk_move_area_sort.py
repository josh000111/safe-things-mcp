"""Regression: during a sort, propose_bulk_move into an Area raised
"No such task uuid found".

The sort checks whether the target is a user project (to decide on the AI
marker), and things.py raises ValueError when a task lookup gets an Area's UUID.
"""
from __future__ import annotations

import pytest

from safe_things_mcp import config
from safe_things_mcp.services import things_repo
from safe_things_mcp.services.handlers import bulk_move
from safe_things_mcp.state import pending, sort_session
from safe_things_mcp.tools.propose import propose_apply_ai_tags, propose_bulk_move

pytestmark = pytest.mark.usefixtures("isolated_state_db")


async def test_sort_can_bulk_move_into_an_area(isolated_state_db, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_APPLESCRIPT", True)

    def project(uid):  # what things.py does with an Area's UUID
        raise ValueError(f"No such task uuid found: {uid!r}")

    monkeypatch.setattr(things_repo, "project", project)
    sort_session.reset()
    await propose_apply_ai_tags(
        items=[{"todo_uuid": "t1", "add_tags": ["*X*"]}], group_id="sort-1"
    )

    result = await propose_bulk_move(todo_ids=["t1"], target="area-uuid", group_id="sort-1")

    action = pending.get(result["action_id"])
    assert action["kind"] == bulk_move.KIND  # a plain move: Areas get no marker
    assert action["payload"]["target"] == "area-uuid"
    assert action["payload"]["group_id"] == "sort-1"  # so undo_group covers it
    sort_session.reset()
