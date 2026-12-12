"""No dead undo rows, no false success.

A failed or ignored change must leave no ``undo_log`` row; a partly applied one
keeps a row that holds only what changed. Everything runs against ``Things``, an
in-memory fake that can fail loudly, ignore commands silently, or do either
after the first N mutating commands.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest

from safe_things_mcp import config
from safe_things_mcp.services import applescript, things_repo, url_scheme
from safe_things_mcp.services.handlers import (
    REGISTRY, create_ai_tag, create_tag, delete_ai_tag, manage_ai_tag,
)
from safe_things_mcp.state import ai_tag_routing, undo_log

pytestmark = pytest.mark.usefixtures("isolated_state_db")

T1, T2, T3 = "todo-1", "todo-2", "todo-3"
P, P2 = "proj-1", "proj-2"
H1, H2 = "head-1", "head-2"
MARKER = "__NEWLY ADDED BY AI__"


def _todo(uuid, title, **kw):
    return {"uuid": uuid, "type": "to-do", "title": title, "status": "incomplete",
            "start": "Anytime", "start_date": None, "project": None, "area": None,
            "notes": "", "deadline": None, "tags": [], "trashed": False,
            "created": "2026-01-01 00:00:00", "modified": "2026-01-01 00:00:00", **kw}


class Things:
    def __init__(self):
        self.rows = {
            T1: _todo(T1, "One", tags=["Errand", "*Old*"]),
            T2: _todo(T2, "Two"),
            T3: _todo(T3, "Three"),
            P: _todo(P, "Proj", type="project"),
            P2: _todo(P2, "Other", type="project"),
            H1: _todo(H1, "__DESIGN__", project=P),
            H2: _todo(H2, "__BUILD__", project=P),
        }
        self.checklists = {T1: ["a", "b"]}
        self.tags = {"Errand": None, "AI": None, "*Old*": "AI"}
        self.commands: list[str] = []
        self.mode = "ok"          # ok | error | ignore
        self.allow = 0            # mutating commands that still work before `mode` applies
        self._tick = 0
        self._new = 0

    # ----- failure injection -----

    def break_(self, mode, after=0):
        self.mode, self.allow = mode, after

    def heal(self):
        self.mode, self.allow = "ok", 0
        self.commands.clear()

    def _gate(self) -> bool:
        """True if the mutating command should take effect."""
        if self.mode == "ok":
            return True
        if self.allow > 0:
            self.allow -= 1
            return True
        if self.mode == "error":
            raise RuntimeError("stand-in: command failed")
        return False

    # ----- writes -----

    def _touch(self, row):
        self._tick += 1
        row["modified"] = f"2026-02-01 00:00:{self._tick:02d}"

    def create(self, title, **kw):
        self._new += 1
        uuid = f"new-{self._new}"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.rows[uuid] = _todo(uuid, title, created=now, modified=now, **kw)
        return uuid

    async def launch(self, url):
        self.commands.append(url)
        if not self._gate():
            return
        parsed = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        command = parsed.path.strip("/")
        if command == "add":
            self.create(q["title"], project=q.get("list-id"))
        elif command == "add-project":
            self.create(q["title"], type="project")
        elif command == "json":
            data = json.loads(q["data"])[0]["attributes"]
            self.create(data["title"], type="project")
        else:
            self._update(q)

    def _update(self, q):
        row = self.rows[q["id"]]
        if q.get("canceled") == "true":
            row["status"] = "canceled"
        elif q.get("completed") == "true":
            row["status"] = "completed"
        elif q.get("canceled") == "false" or q.get("completed") == "false":
            row["status"] = "incomplete"
        for key in ("title", "notes"):
            if key in q:
                row[key] = q[key]
        if "deadline" in q:
            row["deadline"] = q["deadline"] or None
        if "tags" in q:
            row["tags"] = [t for t in q["tags"].split(",") if t]
        when = q.get("when")
        if when:
            today = datetime.now().strftime("%Y-%m-%d")
            row["start"] = "Someday" if when == "someday" else "Anytime"
            row["start_date"] = {"today": today, "anytime": None, "someday": None}.get(when, when)
        if "list-id" in q:
            row["project"] = q["list-id"] or None
        if "area-id" in q:
            row["area"] = q["area-id"] or None
        lines = lambda key: [t for t in q[key].split("\n") if t]  # noqa: E731
        items = self.checklists.get(q["id"], [])
        if "append-checklist-items" in q:
            self.checklists[q["id"]] = items + lines("append-checklist-items")
        if "prepend-checklist-items" in q:
            self.checklists[q["id"]] = lines("prepend-checklist-items") + items
        if "checklist-items" in q:
            self.checklists[q["id"]] = lines("checklist-items")
        self._touch(row)

    async def run_script(self, script):
        read = re.search(r'set t to tag "([^"]*)"', script)
        if read:
            return self.tags.get(read.group(1)) or ""
        self.commands.append(script)
        if not self._gate():
            return ""
        if m := re.search(r'make new tag with properties \{name:"([^"]*)"(?:, parent tag:tag "([^"]*)")?', script):
            self.tags[m.group(1)] = m.group(2)
        elif m := re.search(r'delete tag "([^"]*)"', script):
            self.tags.pop(m.group(1), None)
        elif m := re.search(r'set name of tag "([^"]*)" to "([^"]*)"', script):
            self.tags[m.group(2)] = self.tags.pop(m.group(1))
        elif m := re.search(r'set parent tag of tag "([^"]*)" to tag "([^"]*)"', script):
            self.tags[m.group(1)] = m.group(2)
        elif m := re.search(r'set tag names of to do id "([^"]*)" to "([^"]*)"', script):
            row = self.rows[m.group(1)]
            row["tags"] = [t for t in m.group(2).split(",") if t]
            self._touch(row)
        else:
            for uuid in re.findall(r'move to do id "([^"]*)" to list "Inbox"', script):
                row = self.rows[uuid]
                row.update(start="Inbox", start_date=None, project=None, area=None)
                self._touch(row)
        return ""

    # ----- reads -----

    def get(self, uuid):
        row = self.rows.get(uuid)
        return copy.deepcopy(row) if row else None

    def project(self, uuid):
        row = self.get(uuid)
        if row and row["type"] == "project":
            row["items"] = [copy.deepcopy(r) for r in self.rows.values() if r["project"] == uuid]
        return row

    def find(self, title, created_after, kind="to-do"):
        matches = [r for r in self.rows.values() if r["title"] == title
                   and r["type"] == kind and r["created"] >= created_after]
        return copy.deepcopy(matches[-1]) if matches else None

    def container(self, container_type, container_id):
        return [u for u, r in self.rows.items() if r["project"] == container_id]

    def tag_rows(self, name):
        if name not in self.tags:
            return []
        return [{"uuid": name, "parent_uuid": self.tags[name],
                 "parent_title": self.tags[name], "child_count": 0}]

    def carriers(self, name):
        return [{"uuid": u, "title": r["title"], "kind": "to-do", "status": r["status"],
                 "trashed": False, "prior_tags": list(r["tags"])}
                for u, r in self.rows.items() if name in r["tags"]]


@pytest.fixture
def things(monkeypatch):
    t = Things()
    monkeypatch.setattr(url_scheme, "launch", t.launch)
    monkeypatch.setattr(applescript, "run_script", t.run_script)
    for name in ("get", "get_todo", "todo"):
        monkeypatch.setattr(things_repo, name, t.get)
    monkeypatch.setattr(things_repo, "project", t.project)
    monkeypatch.setattr(things_repo, "get_project_row", t.project)
    monkeypatch.setattr(things_repo, "areas", lambda include_items=False: [])
    monkeypatch.setattr(things_repo, "get_checklist_items",
                        lambda u: [{"title": x} for x in t.checklists.get(u, [])])
    monkeypatch.setattr(things_repo, "get_tag_names", lambda: set(t.tags))
    monkeypatch.setattr(things_repo, "tag_rows", t.tag_rows)
    monkeypatch.setattr(things_repo, "items_with_tag", t.carriers)
    monkeypatch.setattr(things_repo, "find_recent_by_title", t.find)
    monkeypatch.setattr(things_repo, "find_recent_project_by_title",
                        lambda title, after: t.find(title, after, "project"))
    monkeypatch.setattr(things_repo, "get_container_todo_uuids", t.container)
    monkeypatch.setattr(config, "THINGS_AUTH_TOKEN", "tok-xyz")
    monkeypatch.setattr(config, "ALLOW_APPLESCRIPT", True)
    monkeypatch.setattr(config, "AI_TAG_PARENT", "AI")
    monkeypatch.setattr(config, "WRITE_POLL_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(config, "WRITE_POLL_INTERVAL_SECONDS", 0.01)
    for module in (create_tag, create_ai_tag, delete_ai_tag, manage_ai_tag,
                   REGISTRY["apply_ai_tags"], REGISTRY["cleanup_ai_tags"]):
        monkeypatch.setattr(module, "WRITE_POLL_TIMEOUT_SECONDS", 0.1)
        monkeypatch.setattr(module, "WRITE_POLL_INTERVAL_SECONDS", 0.01)
    ai_tag_routing.insert("*Old*", T1, None, None, True)
    return t


def rows():
    return [undo_log.get(r["id"]) for r in undo_log.recent(limit=50)]


async def run(kind, payload):
    return await REGISTRY[kind].execute(payload)


async def undo(entry):
    return await REGISTRY[entry["action_kind"]].undo(entry)


# Actions whose change travels by URL (an ignored URL is silent).
URL_ACTIONS = {
    "complete_todo": {"todo_id": T1},
    "cancel_todo": {"todo_id": T1},
    "update_todo": {"todo_id": T1, "title": "New"},
    "move_todo": {"todo_id": T1, "target": "today"},
    "cancel_project": {"project_id": P},
    "update_project": {"project_id": P, "title": "New"},
    "bulk_complete": {"todo_ids": [T1, T2]},
    "bulk_cancel": {"todo_ids": [T1, T2]},
    "bulk_move": {"todo_ids": [T1, T2], "target": "today"},
    "bulk_update": {"todo_ids": [T1, T2], "title": "New"},
    "update_heading": {"project_id": P, "heading_id_or_name": H1, "new_name": "Ship"},
    "delete_heading": {"project_id": P, "heading_id_or_name": H1},
    "bulk_delete_heading": {"project_id": P, "heading_ids_or_names": [H1, H2]},
    "append_checklist": {"todo_id": T1, "items": ["c"]},
    "prepend_checklist": {"todo_id": T1, "items": ["c"]},
    "replace_checklist": {"todo_id": T1, "items": ["x", "y"]},  # same count as before
    "add_todo": {"title": "Fresh"},
    "add_project": {"title": "Fresh project"},
    "bulk_add_todo": {"items": [{"title": "n1"}, {"title": "n2"}]},
    "add_heading": {"project_id": P, "name": "Fresh"},
    "move_under_ai_heading": {"todo_ids": [T1, T2], "project_id": P},
}
SCRIPT_ACTIONS = {
    "reorder_todos": {"container_type": "project", "container_id": P,
                      "master_order": [H2, H1], "original_order": [H1, H2]},
    "apply_ai_tags": {"items": [{"todo_uuid": T2, "add_tags": ["*Old*"]}]},
    "cleanup_ai_tags": {"todo_uuids": [T1]},
    "create_ai_tag": {"name": "*New*"},
    "create_tag": {"name": "NewTag"},
    "manage_ai_tag": {"name": "*Old*", "new_name": "*Older*"},
    "delete_ai_tag": {"name": "*Old*"},
}
ALL_ACTIONS = {**URL_ACTIONS, **SCRIPT_ACTIONS}


@pytest.mark.parametrize("kind", ALL_ACTIONS)
async def test_the_action_works_on_the_fake(things, kind):
    """Guards the tests below: with nothing broken, each action succeeds."""
    await run(kind, copy.deepcopy(ALL_ACTIONS[kind]))
    assert rows()


@pytest.mark.parametrize("kind", ALL_ACTIONS)
async def test_launch_or_script_error_leaves_no_row(things, kind):
    things.break_("error")
    with pytest.raises(Exception):
        await run(kind, copy.deepcopy(ALL_ACTIONS[kind]))
    assert rows() == []


@pytest.mark.parametrize("kind", URL_ACTIONS)
async def test_ignored_url_raises_and_leaves_no_row(things, kind):
    things.break_("ignore")
    with pytest.raises(RuntimeError):
        await run(kind, copy.deepcopy(URL_ACTIONS[kind]))
    assert rows() == []


@pytest.mark.parametrize("kind", ["apply_ai_tags", "cleanup_ai_tags", "create_ai_tag",
                                  "create_tag", "manage_ai_tag", "delete_ai_tag"])
async def test_ignored_tag_script_raises_and_leaves_no_row(things, kind):
    things.break_("ignore")
    with pytest.raises(RuntimeError):
        await run(kind, copy.deepcopy(SCRIPT_ACTIONS[kind]))
    assert rows() == []


async def test_error_message_never_carries_the_auth_token(things, monkeypatch):
    async def launch(url):
        raise RuntimeError(f"Command '['open', '{url}']' returned non-zero exit status 1.")

    monkeypatch.setattr(url_scheme, "launch", launch)
    with pytest.raises(RuntimeError) as err:
        await run("complete_todo", {"todo_id": T1})
    assert "tok-xyz" not in str(err.value)


async def test_unreadable_db_keeps_the_row_and_says_so(things, monkeypatch):
    real = things.launch

    async def launch(url):
        await real(url)

        def locked(uuid):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(things_repo, "get", locked)

    monkeypatch.setattr(url_scheme, "launch", launch)
    with pytest.raises(RuntimeError, match="kept"):
        await run("complete_todo", {"todo_id": T1})
    assert len(rows()) == 1


# ---------- partial failures ----------

BULK = {
    "bulk_complete": {"todo_ids": [T1, T2, T3]},
    "bulk_cancel": {"todo_ids": [T1, T2, T3]},
    "bulk_move": {"todo_ids": [T1, T2, T3], "target": "today"},
    "bulk_update": {"todo_ids": [T1, T2, T3], "title": "New"},
    "bulk_delete_heading": {"project_id": P, "heading_ids_or_names": [H1, H2]},
}


@pytest.mark.parametrize("mode", ["ignore", "error"])
@pytest.mark.parametrize("kind", BULK)
async def test_partial_bulk_keeps_and_undoes_only_the_changed_items(things, kind, mode):
    payload = copy.deepcopy(BULK[kind])
    ids = payload.get("todo_ids") or payload["heading_ids_or_names"]
    original = {u: things.get(u) for u in ids}
    things.break_(mode, after=1)
    with pytest.raises(RuntimeError) as err:
        await run(kind, payload)
    [entry] = rows()
    assert [i["target_uuid"] for i in entry["before_state"]["items"]] == ids[:1]
    assert entry["before_state"]["count"] == 1
    assert entry["id"] in str(err.value)
    for uuid in ids[1:]:
        assert uuid in str(err.value)

    things.heal()
    await undo(entry)
    assert all(ids[0] in c for c in things.commands) and things.commands
    restored = things.get(ids[0])
    for key in ("title", "status", "start", "start_date"):
        assert restored[key] == original[ids[0]][key]


async def test_partial_bulk_move_to_inbox_keeps_only_moved(things, monkeypatch):
    real = things.run_script

    async def half(script):
        """One AppleScript moves the batch; it dies after the first line."""
        if "move to do id" not in script:
            return await real(script)
        await real("\n".join(line for line in script.splitlines() if T2 not in line))
        raise RuntimeError("Things got an error")

    monkeypatch.setattr(applescript, "run_script", half)
    with pytest.raises(RuntimeError):
        await run("bulk_move", {"todo_ids": [T1, T2], "target": "inbox"})
    [entry] = rows()
    assert [i["target_uuid"] for i in entry["before_state"]["items"]] == [T1]


async def test_partial_apply_ai_tags_keeps_every_entry_of_a_changed_todo(things):
    things.break_("error", after=2)
    with pytest.raises(RuntimeError):
        await run("apply_ai_tags", {"items": [
            {"todo_uuid": T2, "add_tags": ["*Old*"]},
            {"todo_uuid": T2, "add_tags": ["Errand"]},
            {"todo_uuid": T3, "add_tags": ["*Old*"]},
        ]})
    [entry] = rows()
    assert [i["todo_uuid"] for i in entry["before_state"]["items"]] == [T2, T2]

    things.heal()
    await undo(entry)
    assert things.rows[T2]["tags"] == []
    assert not any(T3 in c for c in things.commands)


async def test_apply_ai_tags_side_effect_tag_does_not_keep_a_row(things):
    things.break_("error", after=1)  # the new AI tag is created, the assign fails
    with pytest.raises(RuntimeError, match=r"\*Fresh\*"):
        await run("apply_ai_tags", {"items": [{"todo_uuid": T2, "add_tags": ["*Fresh*"]}]})
    assert rows() == []


async def test_partial_cleanup_keeps_only_stripped_todos(things):
    things.rows[T2]["tags"] = ["*Old*"]
    ai_tag_routing.insert("*Old*", T2, None, None, True)
    things.break_("error", after=1)
    with pytest.raises(RuntimeError):
        await run("cleanup_ai_tags", {"todo_uuids": [T1, T2]})
    [entry] = rows()
    assert [i["todo_uuid"] for i in entry["before_state"]["items"]] == [T1]
    assert ai_tag_routing.get_transient_for_todos([T1]) == []

    things.heal()
    await undo(entry)
    assert set(things.rows[T1]["tags"]) == {"Errand", "*Old*"}
    assert not any(T2 in c for c in things.commands)
    assert len(ai_tag_routing.get_transient_for_todos([T1, T2])) == 2


async def test_partial_bulk_add_keeps_the_added_items(things):
    things.break_("ignore", after=1)
    with pytest.raises(RuntimeError) as err:
        await run("bulk_add_todo", {"items": [{"title": "n1"}, {"title": "n2"}], "list_id": P})
    [entry] = rows()
    assert [i["title"] for i in entry["after_state"]["items"]] == ["n1"]
    assert entry["id"] in str(err.value)


async def test_add_that_landed_despite_an_error_keeps_a_usable_row(things, monkeypatch):
    real = things.launch

    async def launch(url):
        await real(url)
        raise RuntimeError("open reported failure")

    monkeypatch.setattr(url_scheme, "launch", launch)
    with pytest.raises(RuntimeError, match="kept"):
        await run("add_todo", {"title": "Fresh"})
    [entry] = rows()
    assert entry["target_uuid"] == "new-1"


async def test_add_project_bad_area_leaves_no_row(things):
    with pytest.raises(ValueError, match="does not exist"):
        await run("add_project", {"title": "X", "area": "Nope"})
    assert rows() == [] and things.commands == []


async def test_add_project_failed_populate_keeps_the_project_row(things):
    things.break_("ignore", after=1)  # the project is created, the moves are ignored
    with pytest.raises(RuntimeError, match="new-1"):
        await run("add_project", {"title": "Fresh", "member_todo_ids": [T1, T2]})
    [entry] = rows()
    assert entry["action_kind"] == "add_project" and entry["target_uuid"] == "new-1"


@pytest.mark.parametrize("kind", ["create_tag", "create_ai_tag"])
async def test_created_parent_alone_does_not_keep_a_row(things, kind):
    del things.tags["AI"]
    payload = {"name": "*New*", "parent": "AI"}
    things.break_("error", after=1)
    with pytest.raises(RuntimeError, match="'AI'"):
        await run(kind, payload)
    assert rows() == []


async def test_manage_ai_tag_reparent_failure_keeps_the_real_name(things):
    things.tags["Elsewhere"] = None
    things.break_("error", after=1)  # rename lands, reparent fails
    with pytest.raises(RuntimeError, match="kept"):
        await run("manage_ai_tag", {"name": "*Old*", "new_name": "*Older*", "new_parent": "Elsewhere"})
    [entry] = rows()
    assert entry["target_uuid"] == "*Older*"
    assert entry["after_state"] == {"name": "*Older*", "parent": "AI"}

    things.heal()
    await undo(entry)
    assert things.tags["*Old*"] == "AI" and "*Older*" not in things.tags


# ---------- reorder / move under AI heading ----------

DUMMY_REORDER = {
    "container_type": "project", "container_id": P, "master_order": [H2, H1],
    "original_order": [H1, H2], "dummy_creation_plan": [{"name": "NATIVE", "todo_position": 0}],
}


def _reorders(things):
    return [c for c in things.commands if "reorder to dos" in c]


async def test_reorder_failure_after_dummy_keeps_row_and_undo_skips_reorder(things):
    things.break_("error", after=1)  # the dummy is created, the reorder fails
    with pytest.raises(RuntimeError, match="kept"):
        await run("reorder_todos", copy.deepcopy(DUMMY_REORDER))
    [entry] = rows()
    assert entry["before_state"]["created_dummy_uuids"] == ["new-1"]
    assert entry["before_state"]["reordered"] is False

    things.heal()
    await undo(entry)
    assert _reorders(things) == []
    assert things.rows["new-1"]["status"] == "canceled"


async def test_reorder_undo_without_the_flag_still_reorders(things):
    result = await run("reorder_todos", copy.deepcopy(SCRIPT_ACTIONS["reorder_todos"]))
    entry = undo_log.get(result["undo_id"])
    assert entry["before_state"]["reordered"] is True
    del entry["before_state"]["reordered"]  # a row written by the previous version
    things.heal()
    await undo(entry)
    assert len(_reorders(things)) == 1


async def test_move_under_keeps_only_moved_items_and_undo_skips_reorder(things):
    things.break_("ignore", after=3)  # marker, separator, first move
    with pytest.raises(RuntimeError, match=T2):
        await run("move_under_ai_heading", {"todo_ids": [T1, T2], "project_id": P})
    [entry] = rows()
    before = entry["before_state"]
    assert [i["target_uuid"] for i in before["items"]] == [T1]
    assert before["marker_created"] and before["separator_created"]
    assert before["reordered"] is False

    things.heal()
    await undo(entry)
    assert _reorders(things) == []
    assert things.rows[T1]["project"] is None
    assert not any(T2 in c for c in things.commands)


async def test_move_under_failure_after_marker_keeps_the_marker_row(things):
    things.break_("error", after=1)  # marker created, separator fails
    with pytest.raises(RuntimeError, match="kept"):
        await run("move_under_ai_heading", {"todo_ids": [T1], "project_id": P})
    [entry] = rows()
    assert entry["before_state"]["marker_created"] is True
    assert entry["before_state"]["items"] == []


# ---------- a no-op still succeeds ----------


@pytest.mark.parametrize("kind, payload", [
    ("update_todo", {"todo_id": T2, "title": "Two"}),
    ("update_project", {"project_id": P, "title": "Proj"}),
    ("move_todo", {"todo_id": T2, "target": "anytime"}),
    ("bulk_move", {"todo_ids": [T2, T3], "target": "anytime"}),
    ("bulk_update", {"todo_ids": [T2], "title": "Two"}),
    ("replace_checklist", {"todo_id": T1, "items": ["a", "b"]}),
])
async def test_no_op_succeeds(things, kind, payload):
    things.break_("ignore")  # Things does not touch `modified` for a same-value write
    result = await run(kind, payload)
    assert result["undo_id"] and len(rows()) == 1


async def test_cleanup_of_a_vanished_todo_leaves_no_row(things):
    """A routing row can outlive its to-do; that must not keep a dead undo row."""
    ai_tag_routing.insert("*Old*", "gone", None, None, True)
    things.break_("error")
    with pytest.raises(RuntimeError):
        await run("cleanup_ai_tags", {"todo_uuids": ["gone"]})
    assert rows() == []


async def test_change_that_landed_despite_a_send_error_is_not_called_partial(things, monkeypatch):
    real = things.launch

    async def launch(url):
        await real(url)
        raise RuntimeError("open reported failure")

    monkeypatch.setattr(url_scheme, "launch", launch)
    with pytest.raises(RuntimeError, match="change did happen") as err:
        await run("complete_todo", {"todo_id": T1})
    assert "part of" not in str(err.value)
    [entry] = rows()
    assert entry["id"] in str(err.value)
