"""``move_under_ai_heading`` handler — move tasks into an existing project
under a ``__NEWLY ADDED BY AI__`` marker heading.

Algorithm:
1. Validate project and all todos exist (fail-fast before any mutation).
2. Capture prior to-do order and per-task inverse project membership.
3. Write undo_log row BEFORE any mutation (AGENTS.md V2 gate).
4. Find-or-create the marker and separator (idempotent), patching the row as
   each one is created.
5. Move each todo into the project via URL scheme.
6. Poll until each todo shows the new project membership; fail if one does not.
7. Reorder: [pre-existing todos] → [marker] → [newly moved todos].

On failure the row keeps only what changed (created markers, moved to-dos), and
``reordered`` tells undo whether there is an order to restore.

Undo (LIFO): restore prior order → move tasks back → cancel marker if created here.

Requires THINGS_AUTH_TOKEN and SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ... import config
from .. import applescript, things_repo, url_scheme
from .. import preview_names as pn
from .. import ref_checks
from ...state import undo_log
from . import undo_guard
from .dummy_heading import AI_NEWLY_ADDED_HEADING, AI_SEPARATOR_RULE
from .move_todo import _inverse_project

KIND = "move_under_ai_heading"

_CREATED_FMT = "%Y-%m-%d %H:%M:%S"


def make_preview(payload: dict) -> str:
    ids = payload.get("todo_ids") or []
    n = len(ids)
    if "project_title" in payload:
        project = pn.fmt(payload.get("project_id", ""), payload, "project_title")
    else:
        project = repr(payload.get("project_id", ""))
    return (
        f"Move {n} to-do{'s' if n != 1 else ''} into project {project} "
        f"under '{AI_NEWLY_ADDED_HEADING}' marker (created if absent)"
    ) + pn.todo_lines(ids, payload)


async def execute(payload: dict) -> dict:
    todo_ids = list(payload.get("todo_ids") or [])
    project_id = payload["project_id"]
    group_id = payload.get("group_id")

    if not todo_ids:
        raise ValueError("todo_ids must be non-empty.")

    auth_token = config.THINGS_AUTH_TOKEN
    if not auth_token:
        raise RuntimeError(
            "move_under_ai_heading requires THINGS_AUTH_TOKEN. Generate one in "
            "Things → Settings → General → Enable Things URLs → Manage."
        )

    if not config.ALLOW_APPLESCRIPT:
        raise RuntimeError(
            "move_under_ai_heading requires SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1. "
            "Set the environment variable and restart the MCP server."
        )

    if ref_checks.check_project(project_id) is None:  # raises on a to-do/heading id
        raise ValueError(
            f"Project {project_id!r} not found. "
            "Use list/search tools to find the correct project UUID."
        )

    # Validate all todos exist; filter out the marker if accidentally included.
    # Refuse the whole batch if any id is a project/heading/area, before any mutation.
    rows = ref_checks.check_todos(todo_ids, things_repo.get_todo)
    items: list[dict[str, Any]] = []
    for uid in todo_ids:
        row = rows.get(uid)
        if row is None:
            raise ValueError(
                f"No to-do found with id={uid!r}. Aborting before any mutation."
            )
        if row.get("title") == AI_NEWLY_ADDED_HEADING:
            continue  # silently drop the marker from the move list
        items.append({
            "target_uuid": uid,
            "title": row.get("title"),
            "inverse_params": _inverse_project(row),
        })

    if not items:
        raise ValueError(
            "No valid to-dos to move after filtering. "
            "(All supplied IDs were either missing or the marker itself.)"
        )

    # Capture prior state BEFORE any mutation.
    prior_order = things_repo.get_container_todo_uuids("project", project_id)

    # Write undo_log BEFORE any mutation (V2 acceptance gate).
    state: dict[str, Any] = {
        "project_id": project_id,
        "prior_order": prior_order,
        "items": items,
        "marker_uuid": None,
        "marker_created": None,
        "separator_uuid": None,
        "separator_created": None,
        "reordered": False,
    }
    entry_id = undo_log.record(
        action_kind=KIND,
        target_uuid=None,
        before_state=state,
        after_state=None,
        group_id=group_id,
    )
    in_flight: tuple[str, str, str] | None = None  # (state key, title, created_after)

    def save() -> None:
        undo_log.update_before_state(entry_id, state)

    def note_created(key: str, uuid: str, created: bool) -> None:
        state[f"{key}_uuid"], state[f"{key}_created"] = uuid, created
        save()

    def moved(uid: str) -> bool:
        row = things_repo.get_todo(uid)
        if row is None:
            raise RuntimeError(f"to-do {uid} could not be read")
        return undo_guard.differs(row, rows[uid], undo_guard.MOVE_FIELDS)

    def anything_changed() -> bool:
        if in_flight:
            key, title, created_after = in_flight
            match = things_repo.find_recent_by_title(title, created_after)
            if match is not None:
                note_created(key, match["uuid"], True)
        changed_items = [i for i in items if moved(i["target_uuid"])]
        created = state["marker_created"] or state["separator_created"]
        if not (changed_items or created or state["reordered"]):
            return False
        state["items"] = changed_items
        save()
        return True

    with undo_guard.undo_row(entry_id, anything_changed):
        # Find-or-create the marker, then the separator rule (idempotent).
        existing = _find_separator_and_marker(project_id)
        for key, title, poll in (
            ("marker", AI_NEWLY_ADDED_HEADING, _poll_for_marker),
            ("separator", AI_SEPARATOR_RULE, _poll_for_separator),
        ):
            if existing[key] is not None:
                note_created(key, existing[key], False)
                continue
            created_after = time.strftime(_CREATED_FMT, time.localtime(time.time() - 2))
            url = url_scheme.build_add_url_v2(title=title, list_id=project_id)
            in_flight = (key, title, created_after)
            await url_scheme.launch(url)
            note_created(key, (await poll(created_after))["uuid"], True)
            in_flight = None
        separator_uuid, marker_uuid = state["separator_uuid"], state["marker_uuid"]

        # Move todos into the project, and fail unless every one lands.
        steps = [
            undo_guard.Step(
                uid,
                undo_guard.read("get_todo"),
                landed=lambda row: undo_guard.in_container(row, project_id),
                changed=lambda row, uid=uid: undo_guard.differs(
                    row, rows[uid], undo_guard.MOVE_FIELDS
                ),
                send=undo_guard.send_url(url_scheme.build_update_url(
                    id=uid, auth_token=auth_token, list_id=project_id,
                )),
            )
            for uid in (item["target_uuid"] for item in items)
        ]
        outcome = await undo_guard.send_and_poll(steps)
        if outcome.missed or outcome.error:
            raise RuntimeError(undo_guard.describe_failure(KIND, outcome))

        # Reorder: pre-existing (sans separator & marker) → separator → marker → new todos.
        moved_uuids = [item["target_uuid"] for item in items]
        new_order = _build_new_order(prior_order, separator_uuid, marker_uuid, moved_uuids)
        await _reorder_project(project_id, new_order)
        state["reordered"] = True
        save()

    return {
        "action_kind": KIND,
        "undo_id": entry_id,
        "project_id": project_id,
        "separator_uuid": separator_uuid,
        "separator_created": state["separator_created"],
        "marker_uuid": marker_uuid,
        "marker_created": state["marker_created"],
        "moved_count": len(items),
        "final_order": new_order,
    }


async def undo(undo_entry: dict) -> dict:
    before = undo_entry.get("before_state") or {}
    project_id = before.get("project_id")
    prior_order: list[str] = before.get("prior_order") or []
    items: list[dict] = before.get("items") or []
    marker_uuid: str | None = before.get("marker_uuid")
    marker_created: bool | None = before.get("marker_created")
    separator_uuid: str | None = before.get("separator_uuid")
    separator_created: bool | None = before.get("separator_created")

    if not project_id:
        raise RuntimeError(
            f"undo_log entry {undo_entry.get('id')!r} has no project_id; "
            "original action may have failed before logging."
        )

    auth_token = config.THINGS_AUTH_TOKEN
    if not auth_token:
        raise RuntimeError(
            "Cannot undo move_under_ai_heading without THINGS_AUTH_TOKEN."
        )

    if not config.ALLOW_APPLESCRIPT:
        raise RuntimeError(
            "Cannot undo move_under_ai_heading without SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1."
        )

    # Step 1: Restore prior to-do order via AppleScript. Rows without the flag
    # predate it and may have been reordered.
    if prior_order and before.get("reordered", True):
        await _reorder_project(project_id, prior_order)

    # Step 2: Move tasks back to their original lists.
    inbox_items = [it for it in items if (it.get("inverse_params") or {}).get("to_inbox")]
    url_items = [it for it in items if it not in inbox_items]

    if inbox_items:
        lines = "\n".join(
            f'    move to do id "{applescript.escape(it["target_uuid"])}" to list "Inbox"'
            for it in inbox_items
        )
        script = f'tell application "Things3"\n{lines}\nend tell'
        await applescript.run_script(script)

    for item in url_items:
        inverse_params = item.get("inverse_params") or {}
        if inverse_params:
            url = url_scheme.build_update_url(
                id=item["target_uuid"],
                auth_token=auth_token,
                **inverse_params,
            )
            await url_scheme.launch(url)

    # Step 3: Cancel the marker only if this action created it.
    if marker_created and marker_uuid:
        url = url_scheme.build_update_url(
            id=marker_uuid,
            auth_token=auth_token,
            completed=True,
            canceled=True,
        )
        await url_scheme.launch(url)

    # Step 4: Cancel the separator only if this action created it.
    if separator_created and separator_uuid:
        url = url_scheme.build_update_url(
            id=separator_uuid,
            auth_token=auth_token,
            completed=True,
            canceled=True,
        )
        await url_scheme.launch(url)

    undo_log.delete(undo_entry["id"])

    return {
        "undone": True,
        "action_kind": KIND,
        "project_id": project_id,
        "restored_count": len(items),
        "marker_cancelled": bool(marker_created and marker_uuid),
        "separator_cancelled": bool(separator_created and separator_uuid),
    }


# ---------- internals ----------


def _build_new_order(
    prior_order: list[str],
    separator_uuid: str,
    marker_uuid: str,
    moved_uuids: list[str],
) -> list[str]:
    """Build the final ordered UUID list for the reorder command.

    Final order: before(existing, excluding separator & marker)
                 + [separator_uuid] + [marker_uuid]
                 + after(prior AI batches, excluding separator & marker)
                 + moved_uuids (new tasks)

    Idempotent: if the separator and/or marker already exist in prior_order,
    they are reused (not duplicated).
    """
    structural = {separator_uuid, marker_uuid}

    # Find the leftmost structural element to determine the split point.
    split_idx = None
    for i, u in enumerate(prior_order):
        if u in structural:
            split_idx = i
            break

    if split_idx is not None:
        # Strip any structural UUIDs that appear in the prefix/suffix.
        before = [u for u in prior_order[:split_idx] if u not in structural]
        after = [u for u in prior_order[split_idx:] if u not in structural]
        return before + [separator_uuid, marker_uuid] + after + moved_uuids

    # Neither was present: append separator + marker + moved after all existing tasks.
    clean_prior = [u for u in prior_order if u not in structural]
    return clean_prior + [separator_uuid, marker_uuid] + moved_uuids


def _find_separator_and_marker(project_id: str) -> dict[str, str | None]:
    """UUIDs of the marker and separator already in the project, if any."""
    found: dict[str, str | None] = {"marker": None, "separator": None}
    proj = things_repo.project(project_id)
    for item in (proj or {}).get("items") or []:
        if item.get("type") == "to-do":
            if item.get("title") == AI_NEWLY_ADDED_HEADING:
                found["marker"] = item["uuid"]
            elif item.get("title") == AI_SEPARATOR_RULE:
                found["separator"] = item["uuid"]
    return found


async def _poll_for_marker(created_after: str) -> dict:
    deadline = asyncio.get_running_loop().time() + config.WRITE_POLL_TIMEOUT_SECONDS
    while True:
        match = things_repo.find_recent_by_title(AI_NEWLY_ADDED_HEADING, created_after)
        if match is not None:
            return match
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(
                f"Timed out after {config.WRITE_POLL_TIMEOUT_SECONDS}s waiting for "
                f"marker {AI_NEWLY_ADDED_HEADING!r} to appear in Things. "
                "Is the Things app running with URL scheme enabled?"
            )
        await asyncio.sleep(config.WRITE_POLL_INTERVAL_SECONDS)


async def _poll_for_separator(created_after: str) -> dict:
    deadline = asyncio.get_running_loop().time() + config.WRITE_POLL_TIMEOUT_SECONDS
    while True:
        match = things_repo.find_recent_by_title(AI_SEPARATOR_RULE, created_after)
        if match is not None:
            return match
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(
                f"Timed out after {config.WRITE_POLL_TIMEOUT_SECONDS}s waiting for "
                f"separator {AI_SEPARATOR_RULE!r} to appear in Things. "
                "Is the Things app running with URL scheme enabled?"
            )
        await asyncio.sleep(config.WRITE_POLL_INTERVAL_SECONDS)


async def _reorder_project(project_id: str, order: list[str]) -> None:
    """Issue the AppleScript reorder command for a project."""
    escaped_id = applescript.escape(project_id)
    uuids_str = ",".join(applescript.escape(u) for u in order)
    script = (
        f'tell application "Things3" to '
        f'_private_experimental_ reorder to dos in project id "{escaped_id}" '
        f'with ids "{uuids_str}"'
    )
    await applescript.run_script(script)
