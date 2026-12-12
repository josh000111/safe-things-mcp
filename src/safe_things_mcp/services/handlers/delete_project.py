"""``delete_project`` handler — move a project to Things Trash via AppleScript.

Uses AppleScript ``delete`` which moves the project to Things Trash.
Undo uses AppleScript to move the project back to Anytime (original area
restore is not supported by Things' SDEF).

For open projects the delete and undo scripts use a ``try … on error … end
try`` cascade: ``project id`` first, then ``to do id``. A completed/canceled
project is deleted through the Logbook list (the direct forms fail with
-1728), and its undo re-applies status and date after the move, which would
otherwise reopen it. Verified live 2026-12-12.

This kind is in ``NEVER_BYPASS_KINDS`` — explicit confirm required.

Requires ``SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1``.
"""
from __future__ import annotations

from .. import things_repo
from .. import preview_names as pn
from .. import ref_checks
from .. import applescript
from ...state import undo_log
from . import delete_todo

KIND = "delete_project"


def make_preview(payload: dict) -> str:
    project_id = payload["project_id"]
    snapshot = payload.get("snapshot") or {}
    if "project_title" not in payload and snapshot.get("title"):
        # Older payloads carried the title only in a snapshot.
        project = f"'{snapshot['title']}' ({project_id})"
    else:
        project = pn.fmt(project_id, payload, "project_title")
    return (
        f"Deletes project AND all its tasks {project} → Things Trash. "
        "Undo restores the project from Trash to Anytime (area membership not restored). "
        "Trash auto-empties after 30 days."
    )


async def execute(payload: dict) -> dict:
    """Move a project to Things Trash via AppleScript.

    1. Verify AppleScript is enabled.
    2. Confirm project exists and is not already in Trash.
    3. Snapshot the full row (needed for undo).
    4. Write undo_log row BEFORE the AppleScript call (V2 acceptance gate).
    5. Run: tell application "Things3" to delete (to do id "X").
    6. Return result with undo_id.
    """
    from ...config import ALLOW_APPLESCRIPT
    if not ALLOW_APPLESCRIPT:
        raise RuntimeError(
            "delete_project requires SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1. "
            "Set the environment variable and restart the MCP server."
        )

    project_id = payload["project_id"]
    if not project_id:
        raise ValueError("project_id is required")

    # Raises if the id is a to-do/heading (things.py ignores type= for UUIDs).
    before = ref_checks.check_project(project_id)
    if before is None:
        raise ValueError(
            f"No project found with id={project_id!r}. It may already be deleted "
            "or the id may be wrong. Use list/search tools to find it."
        )
    if before.get("trashed"):  # things.py rows carry `trashed`, never a `list` key
        raise ValueError(
            f"Project {project_id!r} is already in Trash. "
            "Nothing to delete."
        )

    entry_id = undo_log.record(
        action_kind=KIND,
        target_uuid=project_id,
        before_state={
            "full": before,
            "title": before.get("title"),
            "original_area": before.get("area"),
        },
        after_state=None,
    )

    safe_id = applescript.escape(project_id)
    if before.get("status") in ("completed", "canceled"):
        # Neither direct form reaches a finished project (-1728).
        script = delete_todo.delete_script(project_id, before["status"])
    else:
        script = (
            f'tell application "Things3"\n'
            f'    try\n'
            f'        delete (project id "{safe_id}")\n'
            f'    on error\n'
            f'        delete (to do id "{safe_id}")\n'
            f'    end try\n'
            f'end tell'
        )
    try:
        await applescript.run_script(script)
    except Exception:
        # Nothing was trashed: drop the row, or a later undo() would "restore"
        # (move, and so reopen) a project that never left.
        if not (ref_checks.check_project(project_id) or {}).get("trashed"):
            undo_log.delete(entry_id)
        raise

    undo_log.attach_target(entry_id, target_uuid=project_id, after_state={"status": "trashed"})

    return {
        "action_kind": KIND,
        "undo_id": entry_id,
        "id": project_id,
        "title": before.get("title", ""),
        "note": (
            "Project and all its tasks moved to Things Trash. Use undo() to restore. "
            "Undo restores to Anytime (area membership not restored). "
            "Things auto-empties Trash after 30 days."
        ),
    }


async def undo(undo_entry: dict) -> dict:
    """Restore a deleted project from Things Trash to Anytime.

    Area restore via AppleScript is not supported by Things' SDEF — the
    project is always restored to Anytime as the safe fallback. The
    original_area is captured in before_state for reference.
    """
    from ...config import ALLOW_APPLESCRIPT
    if not ALLOW_APPLESCRIPT:
        raise RuntimeError(
            "Cannot undo delete_project without SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1. "
            "Set the environment variable and restart the MCP server."
        )

    target_uuid = undo_entry.get("target_uuid")
    if not target_uuid:
        raise RuntimeError(
            f"undo_log entry {undo_entry.get('id')!r} has no target_uuid; "
            "original delete may not have landed cleanly."
        )

    safe_id = applescript.escape(target_uuid)
    before_state = undo_entry.get("before_state") or {}
    status = (before_state.get("full") or {}).get("status")
    if status in ("completed", "canceled"):
        # A plain move would reopen it and erase its date.
        action = delete_todo.keep_finish(
            f'move (project id "{safe_id}") to list "Anytime"',
            f'(project id "{safe_id}")',
            status,
        )
    else:
        action = (
            f'try\n'
            f'        move (project id "{safe_id}") to list "Anytime"\n'
            f'    on error\n'
            f'        move (to do id "{safe_id}") to list "Anytime"\n'
            f'    end try'
        )
    script = (
        f'tell application "Things3"\n'
        f'    {action}\n'
        f'    return ""\n'
        f'end tell'
    )
    await applescript.run_script(script)
    undo_log.delete(undo_entry["id"])

    return {
        "undone": True,
        "action_kind": KIND,
        "target_uuid": target_uuid,
        "restored_to": "Anytime",
        "original_area": before_state.get("original_area"),
        "note": "Project restored to Anytime. Area membership was not restored (not supported via AppleScript).",
    }
