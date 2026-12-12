"""``delete_todo`` handler -- move a to-do to Things Trash via AppleScript.

Uses AppleScript ``delete`` which moves the task to Things Trash (same as
manually deleting in the Things UI). Things auto-empties Trash after 30 days.

**Undo** uses AppleScript ``move to do id X to list "..."`` (or project) to
restore the task from Trash back to its original container.

This kind is in ``NEVER_BYPASS_KINDS`` -- explicit confirm required regardless
of ``SAFE_THINGS_MCP_AUTO_CONFIRM``.

Requires ``SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1``.
"""
from __future__ import annotations

from datetime import date

from .. import things_repo
from .. import preview_names as pn
from .. import ref_checks
from .. import applescript
from ...state import undo_log

KIND = "delete_todo"


def make_preview(payload: dict) -> str:
    todo_id = payload["todo_id"]
    snapshot = payload.get("snapshot") or {}
    if "todo_title" not in payload and snapshot.get("title"):
        # Older payloads carried the title only in a snapshot.
        todo = f"'{snapshot['title']}' ({todo_id})"
    else:
        todo = pn.fmt(todo_id, payload, "todo_title")
    return (
        f"Delete to-do {todo} — moves to Things Trash. "
        "Undo restores it from Trash. Trash auto-empties after 30 days."
    )


async def execute(payload: dict) -> dict:
    """Move a to-do to Things Trash via AppleScript.

    1. Verify AppleScript is enabled.
    2. Confirm to-do exists and is not already in Trash.
    3. Snapshot the full row (needed for undo target).
    4. Write undo_log row BEFORE the AppleScript call (V2 acceptance gate).
    5. Run: tell application "Things3" to delete (to do id "X").
    6. Return result with undo_id.
    """
    from ...config import ALLOW_APPLESCRIPT
    if not ALLOW_APPLESCRIPT:
        raise RuntimeError(
            "delete_todo requires SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1."
            "Set the environment variable and restart the MCP server."
        )

    todo_id = payload["todo_id"]
    if not todo_id:
        raise ValueError("todo_id is required")

    before = things_repo.get_todo(todo_id)
    if before is None:
        raise ValueError(
            f"No to-do found with id={todo_id!r}. It may already be deleted "
            "or the id may be wrong. Use list/search tools to find it."
        )
    # Refuse project/heading/area ids: acting on them would hit the whole container.
    ref_checks.require_todo(todo_id, before)
    if before.get("trashed"):  # things.py rows carry `trashed`, never a `list` key
        raise ValueError(
            f"To-do {todo_id!r} is already in Trash. "
            "Nothing to delete."
        )

    entry_id = undo_log.record(
        action_kind=KIND,
        target_uuid=todo_id,
        before_state={
            "full": before,
            **snapshot_location(before),
            "title": before.get("title"),
        },
        after_state=None,
    )

    try:
        await applescript.run_script(delete_script(todo_id, before.get("status")))
    except Exception:
        # Nothing was trashed: drop the row, or a later undo() would "restore"
        # (and so move) a to-do that never left.
        if not reached_trash(todo_id):
            undo_log.delete(entry_id)
        raise

    undo_log.attach_target(entry_id, target_uuid=todo_id, after_state={"status": "trashed"})

    return {
        "action_kind": KIND,
        "undo_id": entry_id,
        "id": todo_id,
        "title": before.get("title", ""),
        "note": (
            "Moved to Things Trash. Use undo() to restore. "
            "Things auto-empties Trash after 30 days."
        ),
    }


def reached_trash(uuid: str) -> bool:
    """Whether Things shows the to-do as trashed (used after a failed delete)."""
    return bool((things_repo.get_todo(uuid) or {}).get("trashed"))


def snapshot_location(row: dict) -> dict:
    """Where a to-do lives, for undo, from the fields things.py really sets
    (``start`` / ``project`` / ``heading`` / ``area``; rows have no ``list`` key,
    which left every restore falling back to Inbox). A to-do under a native
    heading has no ``project`` of its own, so take the heading's."""
    project = row.get("project")
    if not project and row.get("heading"):
        project = (things_repo.todo(row["heading"]) or {}).get("project")
    return {
        "status": row.get("status"),  # picks the delete and restore forms
        "original_list": row.get("start"),  # Inbox / Anytime / Someday
        "original_project": project,
        "original_area": row.get("area"),
        # Scheduled loose to-dos are start="Anytime" (Today) or "Someday"
        # (Upcoming) plus a start_date; `start` alone would mis-restore them.
        "original_start_date": row.get("start_date"),
    }


def _restore_list(state: dict) -> str:
    """Built-in list a loose (no project/area) to-do is restored to.

    A scheduled to-do (``original_start_date`` recorded) goes to Today when the
    date is today or earlier, otherwise to Inbox: its date cannot be restored
    through AppleScript, and Someday (where ``start`` alone would send an
    Upcoming item) would hide it. Entries without a recorded date use
    ``original_list``, Inbox when unknown (including entries that predate the
    snapshot)."""
    raw = state.get("original_start_date")
    if raw:
        try:
            return "Today" if date.fromisoformat(str(raw)[:10]) <= date.today() else "Inbox"
        except ValueError:
            pass  # unparseable date: fall through to the plain list
    return _normalise_list_name(state.get("original_list") or "Inbox")


# AppleScript property holding the date a finished to-do was stopped, by status.
_STOP_DATE_PROPERTY = {"completed": "completion date", "canceled": "cancellation date"}


def restore_script(uuid: str, state: dict) -> str:
    """AppleScript that moves a trashed to-do back: its project, else its area,
    else a built-in list (see ``_restore_list``). Restoring under a native
    heading is not possible here (the to-do lands in its project), and a
    scheduled to-do's date is lost, as before.

    Moving a completed/canceled to-do to a built-in list reopens it and erases
    its date, so the date is read first and both are re-applied after the move
    (project and area restores keep them). Verified live 2026-12-12."""
    safe_id = applescript.escape(uuid)
    if state.get("original_project"):
        # Things rejects `move <trashed to-do> to project` ("Cannot move to-do",
        # 301) but accepts `set project of`, which also untrashes it and keeps a
        # completed to-do completed. Verified live 2026-12-12.
        action = (
            f'set project of (to do id "{safe_id}") to '
            f'project id "{applescript.escape(state["original_project"])}"'
        )
    elif state.get("original_area"):
        action = (
            f'move (to do id "{safe_id}") to '
            f'area id "{applescript.escape(state["original_area"])}"'
        )
    else:
        action = (
            f'move (to do id "{safe_id}") to '
            f'list "{applescript.escape(_restore_list(state))}"'
        )
        action = keep_finish(action, f'(to do id "{safe_id}")', state.get("status"))
    return (
        f'tell application "Things3"\n'
        f'    {action}\n'
        f'    return ""\n'
        f'end tell'
    )


def keep_finish(move: str, reference: str, status: str | None) -> str:
    """Wrap a move to a built-in list so it cannot reopen a finished item.

    For a completed/canceled ``reference`` the stop date is read before
    ``move`` and re-applied with the status after it; otherwise ``move`` is
    returned unchanged. Works for to-dos and projects."""
    date_property = _STOP_DATE_PROPERTY.get(status)
    if not date_property:
        return move
    return (
        f'set stoppedOn to {date_property} of {reference}\n'
        f'    {move}\n'
        f'    set status of {reference} to {status}\n'
        f'    if stoppedOn is not missing value then '
        f'set {date_property} of {reference} to stoppedOn'
    )


def delete_script(uuid: str, status: str | None) -> str:
    """AppleScript that moves a to-do to Trash.

    A completed/canceled to-do cannot be reached by ``delete (to do id X)``
    (Things answers -1728, though the same reference reads fine), so it is
    looked up through the Logbook list instead. Verified live 2026-12-12."""
    safe_id = applescript.escape(uuid)
    if status in ("completed", "canceled"):
        return (
            f'tell application "Things3" to delete '
            f'(first to do of list "Logbook" whose id is "{safe_id}")'
        )
    return f'tell application "Things3" to delete (to do id "{safe_id}")'


async def undo(undo_entry: dict) -> dict:
    """Restore a deleted to-do from Things Trash.

    Uses AppleScript ``move to do id X to`` the original project, else area,
    else built-in list (Inbox as the safe fallback).
    """
    from ...config import ALLOW_APPLESCRIPT
    if not ALLOW_APPLESCRIPT:
        raise RuntimeError(
            "Cannot undo delete_todo without SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1."
            "Set the environment variable and restart the MCP server."
        )

    target_uuid = undo_entry.get("target_uuid")
    if not target_uuid:
        raise RuntimeError(
            f"undo_log entry {undo_entry.get('id')!r} has no target_uuid; "
            "original delete may not have landed cleanly."
        )

    before_state = undo_entry.get("before_state") or {}
    script = restore_script(target_uuid, before_state)

    await applescript.run_script(script)
    undo_log.delete(undo_entry["id"])

    return {
        "undone": True,
        "action_kind": KIND,
        "target_uuid": target_uuid,
        "restored_to": (
            before_state.get("original_project")
            or before_state.get("original_area")
            or _restore_list(before_state)
        ),
    }


# ---------- internals ----------


_LIST_ALIASES: dict[str, str] = {
    "inbox": "Inbox",
    "today": "Today",
    "anytime": "Anytime",
    "someday": "Someday",
    "upcoming": "Upcoming",
    "logbook": "Logbook",
    "trash": "Trash",
}


def _normalise_list_name(name: str) -> str:
    """Return the AppleScript-canonical (title-case) list name.

    Falls back to 'Inbox' for unknown values -- the safe restore target.
    """
    return _LIST_ALIASES.get(name.lower(), "Inbox")
