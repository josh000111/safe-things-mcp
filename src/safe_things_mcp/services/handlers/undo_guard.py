"""Keep the undo log honest when a change fails or is silently ignored.

Handlers still write their ``undo_log`` row *before* the mutation (V2 gate).
These helpers then make sure the row survives a failure only if something really
changed, and then holds only what changed:

* :func:`undo_row` wraps adds, tag changes and AppleScript actions.
* :func:`send_and_verify` sends URL and move actions and checks each item
  landed, so a URL that Things ignores is an error, not a success.

Accepted trade-off: a change Things applies *after* the poll timeout has no undo
entry, and the error message says so.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any

from ... import config
from ...state import undo_log
from .. import things_repo, url_scheme

# Fields a move can change.
MOVE_FIELDS = ("start", "start_date", "project", "area", "heading")

NOT_CREATED = (
    "No undo entry was recorded; if Things creates it later, undo() cannot reverse it."
)

_TOKEN = re.compile(r"auth-token=[^&\s'\"]+")


def redact(exc: object) -> str:
    """Error text safe to show: a failed ``open`` quotes the URL, token included."""
    return _TOKEN.sub("auth-token=***", str(exc))


@contextmanager
def undo_row(
    entry_id: str,
    keep: Callable[[], bool],
    note: Callable[[], str] | None = None,
) -> Iterator[None]:
    """On failure, delete the row unless ``keep()`` says something really changed.

    ``keep`` may also narrow the row to what changed. If it raises, the result
    is unknown and the row stays. ``note`` adds text to the error when the row
    is deleted (e.g. a side effect that undo never reverses).
    """
    try:
        yield
    except Exception as exc:
        try:
            kept = keep()
        except Exception as check_exc:
            raise RuntimeError(
                f"{redact(exc)} Things could not be read to see what changed "
                f"({redact(check_exc)}), so undo entry {entry_id} was kept."
            ) from None
        if kept:
            raise RuntimeError(
                f"{redact(exc)} Part of the change did happen, so undo entry "
                f"{entry_id} was kept."
            ) from None
        undo_log.delete(entry_id)
        extra = note() if note else ""
        if extra:
            raise RuntimeError(f"{redact(exc)} {extra}") from None
        raise


# ---------- send and verify ----------


@dataclass
class Step:
    """One item of a change: how to send it and how to tell what happened."""

    uuid: str
    read: Callable[[str], Any]
    landed: Callable[[Any], bool]  # the requested state is there
    changed: Callable[[Any], bool]  # the item differs from its snapshot
    send: Callable[[], Awaitable[Any]] | None = None  # None: another step's send covers it


@dataclass
class Outcome:
    rows: dict[str, Any]  # last successful read per uuid
    missed: list[str]  # ids that never showed the requested state
    unreadable: set[str]  # ids whose last read failed or found nothing
    error: Exception | None  # first error raised while sending


def read(getter: str) -> Callable[[str], Any]:
    """``things_repo.<getter>``, looked up at each read."""
    return lambda uuid: getattr(things_repo, getter)(uuid)


def send_url(url: str) -> Callable[[], Awaitable[None]]:
    return lambda: url_scheme.launch(url)


async def send_and_poll(steps: list[Step]) -> Outcome:
    """Send every step, then poll until all have landed.

    The timeout restarts while items keep landing. Polling still runs after a
    send error, because earlier URLs can apply late.
    """
    error: Exception | None = None
    for step in steps:
        if step.send is None:
            continue
        try:
            await step.send()
        except Exception as exc:
            error = exc
            break

    loop = asyncio.get_running_loop()
    deadline = loop.time() + config.WRITE_POLL_TIMEOUT_SECONDS
    pending = list(steps)
    rows: dict[str, Any] = {}
    while True:
        unreadable: set[str] = set()
        still: list[Step] = []
        for step in pending:
            try:
                row = step.read(step.uuid)
            except Exception:
                row = None
            if row is None:
                unreadable.add(step.uuid)
                still.append(step)
                continue
            rows[step.uuid] = row
            if step.landed(row):
                deadline = loop.time() + config.WRITE_POLL_TIMEOUT_SECONDS
            else:
                still.append(step)
        pending = still
        if not pending or loop.time() >= deadline:
            break
        await asyncio.sleep(config.WRITE_POLL_INTERVAL_SECONDS)

    return Outcome(rows, list(dict.fromkeys(s.uuid for s in pending)), unreadable, error)


def describe_failure(action: str, outcome: Outcome) -> str:
    parts = []
    if outcome.missed:
        parts.append(
            f"Timed out after {config.WRITE_POLL_TIMEOUT_SECONDS:g}s waiting for Things "
            f"to apply {action} to {', '.join(outcome.missed)} (is Things running with "
            "Things URLs enabled?)."
        )
    if outcome.error is not None:
        parts.append(f"Sending {action} failed: {redact(outcome.error)}.")
    return " ".join(parts)


async def send_and_verify(
    entry_id: str,
    steps: list[Step],
    *,
    action: str,
    before_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply ``steps`` and return ``{uuid: row}``, or raise with the undo log fixed up.

    Nothing changed: the row is deleted. Partly changed: ``before_state["items"]``
    is narrowed to the changed items. Result unknown (DB unreadable): kept.
    """
    outcome = await send_and_poll(steps)
    if not outcome.missed and outcome.error is None:
        return outcome.rows

    changed = [
        s.uuid for s in steps
        if s.uuid not in outcome.unreadable and s.changed(outcome.rows[s.uuid])
    ]
    unknown = [s.uuid for s in steps if s.uuid in outcome.unreadable]
    what = describe_failure(action, outcome)

    if not changed and not unknown:
        undo_log.delete(entry_id)
        raise RuntimeError(
            f"{what} Nothing was changed and no undo entry was recorded; if Things "
            "applies it later, undo() cannot reverse it."
        )

    if before_state and "items" in before_state:
        keep = {*changed, *unknown}
        items = [i for i in before_state["items"] if i["target_uuid"] in keep]
        undo_log.update_before_state(
            entry_id, {**before_state, "items": items, "count": len(items)}
        )
    if unknown:
        raise RuntimeError(
            f"{what} Things could not be read to confirm the result for "
            f"{', '.join(dict.fromkeys(unknown))}, so undo entry {entry_id} was kept."
        )
    applied = "Only part of the change was applied" if outcome.missed else "The change did happen"
    raise RuntimeError(f"{what} {applied}; undo('{entry_id}') reverts what did change.")


# ---------- what "landed" and "changed" mean ----------


def _titles(titles: Iterable[str]) -> list[str]:
    return [t.strip() for t in titles if t.strip()]


def checklist_snapshot(todo_id: str, items: list[dict] | None = None) -> dict[str, Any]:
    """Item titles plus the to-do's ``modified`` stamp. ``items`` saves a re-read."""
    if items is None:
        items = things_repo.get_checklist_items(todo_id)
    return {
        "titles": _titles(i.get("title") or "" for i in items),
        "modified": (things_repo.get(todo_id) or {}).get("modified"),
    }


def checklist_step(todo_id: str, before: dict, wanted: list[str], url: str) -> Step:
    """Compares titles, not counts, so a same-size replace Things ignores fails."""
    expected = _titles(wanted)
    return Step(
        todo_id,
        checklist_snapshot,
        landed=lambda snap: snap["titles"] == expected,
        changed=lambda snap: differs(snap, before, ("titles",)),
        send=send_url(url),
    )


def _value(row: dict, field: str) -> Any:
    if field == "tags":
        return set(row.get("tags") or [])
    return row.get(field) or None


def modified_advanced(row: dict, before: dict) -> bool:
    return (row.get("modified") or "") > (before.get("modified") or "")


def differs(row: dict, before: dict, fields: Iterable[str]) -> bool:
    """``modified`` advanced OR a field differs, so a change that Things
    normalises (tag order, trimmed notes) still counts as a change."""
    return modified_advanced(row, before) or any(
        _value(row, f) != _value(before, f) for f in fields
    )


def created_tags_note(names: Iterable[str], existed: set[str]) -> str:
    """Error text naming tags made along the way; undo never removes these."""
    present = things_repo.get_tag_names()
    left = [n for n in dict.fromkeys(names) if n and n not in existed and n in present]
    if not left:
        return ""
    return f"Tag(s) created along the way are still there: {', '.join(map(repr, left))}."


def tags_changed(uuid: str, before_tags: list[str]) -> bool:
    """Raises if the to-do cannot be read, so callers treat that as unknown."""
    row = things_repo.get_todo(uuid)
    if row is None:
        raise RuntimeError(f"to-do {uuid} could not be read")
    return set(row.get("tags") or []) != set(before_tags)


def status_step(
    uuid: str, read: Callable[[str], Any], before: dict, wanted: set[str], url: str
) -> Step:
    return Step(
        uuid,
        read,
        landed=lambda row: row.get("status") in wanted,
        changed=lambda row: differs(row, before, ("status",)),
        send=send_url(url),
    )


def field_step(
    uuid: str, read: Callable[[str], Any], before: dict, wanted: dict[str, Any], url: str
) -> Step:
    """``wanted`` is ``{row field: requested value}``. A same-value edit lands
    at once; a value Things rewrites lands when ``modified`` advances."""

    def landed(row: dict) -> bool:
        return modified_advanced(row, before) or all(
            _value(row, f) == _value(wanted, f) for f in wanted
        )

    return Step(
        uuid,
        read,
        landed=landed,
        changed=lambda row: differs(row, before, wanted),
        send=send_url(url),
    )


def in_container(row: dict, container_id: str) -> bool:
    """In the project or area, directly or under one of the project's headings."""
    if container_id in (row.get("project"), row.get("area")):
        return True
    if row.get("project") or not row.get("heading"):
        return False
    return (things_repo.todo(row["heading"]) or {}).get("project") == container_id


def _is_at(row: dict, params: dict[str, str]) -> bool:
    """Whether ``row`` is where the move asked (``{}`` means Inbox)."""
    if "list_id" in params:
        target = params["list_id"]
        if not target:
            return not (row.get("project") or row.get("area"))
        return in_container(row, target)
    start, start_date = row.get("start"), row.get("start_date")
    when = params.get("when")
    if when is None:
        return start == "Inbox" and not (row.get("project") or row.get("area"))
    if when == "today":
        return start == "Anytime" and start_date == date.today().isoformat()
    if when in ("anytime", "someday"):
        return start == when.capitalize() and not start_date
    return start_date == when


def move_step(
    uuid: str,
    before: dict,
    params: dict[str, str],
    send: Callable[[], Awaitable[Any]] | None,
) -> Step:
    return Step(
        uuid,
        read("get_todo"),
        landed=lambda row: modified_advanced(row, before) or _is_at(row, params),
        changed=lambda row: differs(row, before, MOVE_FIELDS),
        send=send,
    )
