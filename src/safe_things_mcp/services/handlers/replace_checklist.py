"""``replace_checklist`` handler — replace a to-do's entire checklist.

Uses ``things:///update?checklist-items=...`` (URL scheme).
Undo restores the prior checklist via another replace call.

Never auto-confirmed (listed in config.NEVER_BYPASS_KINDS).
"""
from __future__ import annotations

import asyncio

from ... import config
from .. import things_repo, url_scheme
from .. import preview_names as pn
from .. import ref_checks
from ...state import undo_log
from . import undo_guard

KIND = "replace_checklist"


def make_preview(payload: dict) -> str:
    items = payload.get("items", [])
    todo = pn.fmt(payload["todo_id"], payload, "todo_title")
    out = (
        f"Replace checklist of to-do {todo} with {len(items)} item(s)"
        + pn.item_lines([f"'{i}'" for i in items])
    )
    existing = payload.get("existing_checklist") or []
    if existing:
        out += f"\n  Existing {len(existing)} item(s) that will be removed:" + pn.item_lines(
            [f"'{i}'" for i in existing], indent="    "
        )
    return out


async def execute(payload: dict) -> dict:
    todo_id = payload["todo_id"]
    items: list[str] = payload.get("items", [])

    auth_token = config.THINGS_AUTH_TOKEN
    if not auth_token:
        raise RuntimeError(
            "replace_checklist requires THINGS_AUTH_TOKEN. Generate one in "
            "Things → Settings → General → Enable Things URLs → Manage, "
            "then export THINGS_AUTH_TOKEN before retrying."
        )

    todo = things_repo.get(todo_id)
    if todo is None:
        raise ValueError(
            f"No to-do found with id={todo_id!r}. It may have been deleted or "
            "the id may be wrong. Use list/search tools to find the right id."
        )
    # Refuse project/heading/area ids: acting on them would hit the whole container.
    ref_checks.require_todo(todo_id, todo)

    before_items = things_repo.get_checklist_items(todo_id)
    before = undo_guard.checklist_snapshot(todo_id, before_items)
    entry_id = undo_log.record(
        action_kind=KIND,
        target_uuid=todo_id,
        before_state={"items": before_items},
        after_state=None,
    )

    url = url_scheme.build_replace_checklist_url(
        todo_id=todo_id, items=items, auth_token=auth_token
    )
    await undo_guard.send_and_verify(
        entry_id,
        [undo_guard.checklist_step(todo_id, before, items, url)],
        action=KIND,
    )
    after_items = things_repo.get_checklist_items(todo_id)
    undo_log.attach_target(entry_id, target_uuid=todo_id, after_state={"items": after_items})

    return {
        "action_kind": KIND,
        "undo_id": entry_id,
        "todo_id": todo_id,
        "item_count": len(after_items),
    }


async def undo(undo_entry: dict) -> dict:
    target_uuid = undo_entry.get("target_uuid")
    if not target_uuid:
        raise RuntimeError(
            f"undo_log entry {undo_entry['id']} has no target_uuid."
        )

    auth_token = config.THINGS_AUTH_TOKEN
    if not auth_token:
        raise RuntimeError(
            "Cannot undo replace_checklist without THINGS_AUTH_TOKEN."
        )

    before_items: list[dict] = undo_entry.get("before_state", {}).get("items", [])
    titles = [item.get("title", "") for item in before_items]

    url = url_scheme.build_replace_checklist_url(
        todo_id=target_uuid, items=titles, auth_token=auth_token
    )
    await url_scheme.launch(url)

    restored = await _poll_for_item_count(target_uuid, expected_count=len(titles))
    undo_log.delete(undo_entry["id"])

    return {
        "undone": True,
        "action_kind": KIND,
        "target_uuid": target_uuid,
        "item_count": len(restored),
    }


async def _poll_for_item_count(todo_id: str, expected_count: int) -> list[dict]:
    deadline = asyncio.get_running_loop().time() + config.WRITE_POLL_TIMEOUT_SECONDS
    while True:
        items = things_repo.get_checklist_items(todo_id)
        if len(items) == expected_count:
            return items
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(
                f"Timed out waiting for {todo_id} checklist to reach "
                f"{expected_count} items; found {len(items)}."
            )
        await asyncio.sleep(config.WRITE_POLL_INTERVAL_SECONDS)
