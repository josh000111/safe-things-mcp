"""AppleScript shapes for delete_todo / bulk_delete_todo and their undo.

Both were proven against live Things 3 (2026-12-12, Test account):

* ``move (to do id X) to project id P`` fails on a trashed to-do with
  ``Cannot move to-do (301)``; ``set project of (to do id X) to project id P``
  restores it (and keeps a completed to-do completed).
* ``delete (to do id X)`` fails on a completed/canceled to-do with ``-1728``,
  although ``to do id X`` resolves for reads; ``delete (first to do of list
  "Logbook" whose id is "X")`` works.

Everything is mocked; nothing touches real Things data.
"""
from __future__ import annotations

import pytest

from safe_things_mcp import config
from safe_things_mcp.services import applescript, things_repo
from safe_things_mcp.services.handlers import bulk_delete_todo, delete_project, delete_todo
from safe_things_mcp.state import sort_session, undo_log

from .test_preview_names import PROJ, T1, T2, T3, repo  # noqa: F401
from .test_preview_safety_fixes import world  # noqa: F401  (fixture; needs ``repo``)

pytestmark = pytest.mark.usefixtures("isolated_state_db")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "ALLOW_APPLESCRIPT", True)
    monkeypatch.setattr(things_repo, "get_tag_names", lambda: set())
    monkeypatch.setattr(sort_session, "active", lambda: None)


def _scripts(world):
    return [c[1] for c in world.commands if c[0] == "as"]


# ---------- restore ----------


def test_restore_to_project_uses_set_project_not_move():
    script = delete_todo.restore_script("T", {"original_project": "P1"})
    assert 'set project of (to do id "T") to project id "P1"' in script
    assert "move" not in script  # `move ... to project` is rejected for trashed to-dos (301)


def test_restore_to_area_and_list_still_use_move():
    area = delete_todo.restore_script("T", {"original_area": "A1"})
    assert 'move (to do id "T") to area id "A1"' in area
    loose = delete_todo.restore_script("T", {"original_list": "Someday"})
    assert 'move (to do id "T") to list "Someday"' in loose


# ---------- delete ----------


def test_delete_script_open_todo_uses_direct_reference():
    assert delete_todo.delete_script("T", "incomplete") == (
        'tell application "Things3" to delete (to do id "T")'
    )


@pytest.mark.parametrize("status", ["completed", "canceled"])
def test_delete_script_finished_todo_goes_through_logbook(status):
    script = delete_todo.delete_script("T", status)
    assert 'delete (first to do of list "Logbook" whose id is "T")' in script
    assert 'delete (to do id "T")' not in script  # fails with -1728 on finished to-dos


async def test_delete_todo_completed_uses_logbook_form(world):
    world.rows[T3]["status"] = "completed"
    await delete_todo.execute({"todo_id": T3})
    [script] = _scripts(world)
    assert f'first to do of list "Logbook" whose id is "{T3}"' in script


async def test_delete_todo_open_keeps_direct_form(world):
    await delete_todo.execute({"todo_id": T3})
    [script] = _scripts(world)
    assert f'delete (to do id "{T3}")' in script


async def test_bulk_delete_picks_form_per_item(world):
    world.rows[T2]["status"] = "completed"
    await bulk_delete_todo.execute({"todo_ids": [T1, T2]})
    s1, s2 = _scripts(world)
    assert f'delete (to do id "{T1}")' in s1
    assert f'first to do of list "Logbook" whose id is "{T2}"' in s2


# ---------- undo round trip (project member) ----------


async def test_undo_delete_of_project_member_restores_via_set_project(world):
    world.rows[T1]["project"] = PROJ
    out = await delete_todo.execute({"todo_id": T1})
    world.commands.clear()
    await delete_todo.undo(undo_log.get(out["undo_id"]))
    [script] = _scripts(world)
    assert f'set project of (to do id "{T1}") to project id "{PROJ}"' in script


# ---------- undo of a finished loose to-do ----------

# `move (to do id X) to list ...` untrashes but also reopens a completed/canceled
# to-do and erases its date (verified live 2026-12-12), so both are re-applied.

_DATE_PROPERTY = {"completed": "completion date", "canceled": "cancellation date"}


def _assert_reapplies(script, uuid, status, kind="to do"):
    prop = _DATE_PROPERTY[status]
    ref = f'({kind} id "{uuid}")'
    read = script.index(f'set stoppedOn to {prop} of {ref}')
    move = script.index(f'move {ref} to list')
    mark = script.index(f'set status of {ref} to {status}')
    dated = script.index(f'set {prop} of {ref} to stoppedOn')
    assert read < move < mark < dated  # the date is gone once the move has run


@pytest.mark.parametrize("status", ["completed", "canceled"])
def test_restore_finished_loose_todo_reapplies_status_and_date(status):
    script = delete_todo.restore_script("T", {"original_list": "Inbox", "status": status})
    _assert_reapplies(script, "T", status)


def test_restore_open_loose_todo_leaves_status_alone():
    script = delete_todo.restore_script("T", {"original_list": "Inbox", "status": "incomplete"})
    assert "status" not in script


@pytest.mark.parametrize("status", ["completed", "canceled"])
async def test_undo_delete_of_finished_loose_todo(world, status):
    world.rows[T3]["status"] = status
    out = await delete_todo.execute({"todo_id": T3})
    world.commands.clear()
    await delete_todo.undo(undo_log.get(out["undo_id"]))
    [script] = _scripts(world)
    _assert_reapplies(script, T3, status)


async def test_bulk_undo_reapplies_only_to_finished_items(world):
    world.rows[T2]["status"] = "completed"
    world.rows[T2].pop("project", None)  # loose: restored by a list move
    out = await bulk_delete_todo.execute({"todo_ids": [T1, T2]})
    world.commands.clear()
    await bulk_delete_todo.undo(undo_log.get(out["undo_id"]))
    s1, s2 = _scripts(world)
    assert "status" not in s1
    _assert_reapplies(s2, T2, "completed")


# ---------- projects ----------


def _project_row(monkeypatch, status="incomplete", **extra):
    row = {"uuid": "P", "type": "project", "title": "Proj", "status": status, **extra}
    monkeypatch.setattr(things_repo, "get_project_row", lambda uuid: row)
    return row


@pytest.mark.parametrize("status", ["completed", "canceled"])
async def test_finished_project_delete_and_undo(world, monkeypatch, status):
    _project_row(monkeypatch, status)
    out = await delete_project.execute({"project_id": "P"})
    [delete] = _scripts(world)
    assert 'delete (first to do of list "Logbook" whose id is "P")' in delete
    assert 'id "P")\n' not in delete  # the direct forms fail with -1728
    world.commands.clear()
    await delete_project.undo(undo_log.get(out["undo_id"]))
    [restore] = _scripts(world)
    _assert_reapplies(restore, "P", status, kind="project")


def _failing_script(monkeypatch, then=lambda: None):
    async def fail(script):
        then()
        raise RuntimeError("osascript failed")

    monkeypatch.setattr(applescript, "run_script", fail)


async def test_failed_project_delete_leaves_no_undo_row(monkeypatch):
    # A leftover row let undo() move, and so reopen, a project never deleted.
    _project_row(monkeypatch, "completed")
    _failing_script(monkeypatch)
    with pytest.raises(RuntimeError, match="osascript failed"):
        await delete_project.execute({"project_id": "P"})
    assert undo_log.recent(limit=10) == []


async def test_project_delete_error_after_trashing_keeps_undo_row(monkeypatch):
    row = _project_row(monkeypatch)
    _failing_script(monkeypatch, then=lambda: row.update(trashed=True))
    with pytest.raises(RuntimeError):
        await delete_project.execute({"project_id": "P"})
    assert [e["target_uuid"] for e in undo_log.recent(limit=10)] == ["P"]


# ---------- a failed to-do delete leaves no undo entry for what never moved ----------


def _trash_until(monkeypatch, world, failing, *, trashes_failing=False):
    """run_script that trashes each to-do, then errors on ``failing``."""

    async def run(script):
        uid = next(u for u in (T1, T2, T3) if f'"{u}"' in script)
        if uid != failing or trashes_failing:
            world.rows[uid]["trashed"] = True
        if uid == failing:
            raise RuntimeError("osascript failed")

    monkeypatch.setattr(applescript, "run_script", run)


def _entries():
    return [undo_log.get(e["id"]) for e in undo_log.recent(limit=10)]


async def test_failed_todo_delete_leaves_no_undo_row(world, monkeypatch):
    _trash_until(monkeypatch, world, failing=T3)
    with pytest.raises(RuntimeError, match="osascript failed"):
        await delete_todo.execute({"todo_id": T3})
    assert _entries() == []


async def test_todo_delete_error_after_trashing_keeps_undo_row(world, monkeypatch):
    _trash_until(monkeypatch, world, failing=T3, trashes_failing=True)
    with pytest.raises(RuntimeError):
        await delete_todo.execute({"todo_id": T3})
    assert [e["target_uuid"] for e in _entries()] == [T3]


async def test_bulk_delete_failing_first_leaves_no_undo_row(world, monkeypatch):
    _trash_until(monkeypatch, world, failing=T1)
    with pytest.raises(RuntimeError, match="osascript failed"):
        await bulk_delete_todo.execute({"todo_ids": [T1, T2, T3]})
    assert _entries() == []


@pytest.mark.parametrize("trashes_failing, expected", [(False, [T1]), (True, [T1, T2])])
async def test_bulk_delete_failing_midway_keeps_only_trashed_items(
    world, monkeypatch, trashes_failing, expected
):
    _trash_until(monkeypatch, world, failing=T2, trashes_failing=trashes_failing)
    with pytest.raises(RuntimeError, match="osascript failed"):
        await bulk_delete_todo.execute({"todo_ids": [T1, T2, T3]})
    [entry] = _entries()
    assert [i["target_uuid"] for i in entry["before_state"]["items"]] == expected
    assert entry["before_state"]["count"] == len(expected)
