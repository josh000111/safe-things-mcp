"""The server instructions must fit the client's cap, and the sorting rules
moved out of them must stay reachable through ``get_sorting_rules``.

Claude Code cuts server instructions at 4,096 characters (2,048 before
v2.1.296) and the agent never sees the rest.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from safe_things_mcp import server

INSTRUCTIONS_LIMIT = 2048
LIST_NAMES = ("Inbox", "Today", "Anytime", "Someday", "projects")
FLAG_TAGS = (
    "*Unclear*",
    "*Ambiguous Home*",
    "*Duplicate?*",
    "*No Time Signal*",
    "*Review Delete?*",
)
TRIGGERS = ("sorting", "organising", "categorising", "tagging", "scheduling",
            "deduplicating", "bulk-deleting")


@pytest.fixture
def tools(isolated_state_db):
    return {t.name: t for t in asyncio.run(server.build_server().list_tools())}


def _rules() -> str:
    from safe_things_mcp.sorting_rules import SORTING_RULES

    return SORTING_RULES


def test_instructions_fit_the_client_cap():
    assert len(server.AGENT_INSTRUCTIONS) <= INSTRUCTIONS_LIMIT


def test_instructions_send_the_agent_to_the_rules_first():
    text = server.AGENT_INSTRUCTIONS
    directive = text.index("get_sorting_rules")
    assert directive < 600
    opening = text[:directive]
    assert "BEFORE" in opening
    for word in TRIGGERS + LIST_NAMES:
        assert word in opening, word


@pytest.mark.parametrize("essential", [
    *FLAG_TAGS,
    "Never create an Area",
    "things:///",
    ">=3 tasks",
    "approval",
    "title alone",
    "group_id",
    "Never reorder",
    "confirm_action",
    "never for destructive or bulk",
    "undo_group",
    "SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1",
])
def test_instructions_keep_the_essential_rules(essential):
    assert essential in server.AGENT_INSTRUCTIONS


def test_get_sorting_rules_is_registered_and_returns_the_rules(tools):
    result = asyncio.run(server.build_server().call_tool("get_sorting_rules", {}))
    content = result[0] if isinstance(result, tuple) else result
    assert content[0].text == _rules()


def test_get_sorting_rules_sends_plain_text(tools):
    """A structured result reaches the agent as one JSON line full of \\n escapes."""
    assert tools["get_sorting_rules"].outputSchema is None
    result = asyncio.run(server.build_server().call_tool("get_sorting_rules", {}))
    assert not isinstance(result, tuple)  # a tuple carries structured content too


def test_get_sorting_rules_description_says_when_to_call_it(tools):
    description = tools["get_sorting_rules"].description
    assert "BEFORE" in description
    for word in TRIGGERS + LIST_NAMES:
        assert word in description, word
    assert len(description) <= INSTRUCTIONS_LIMIT


def test_apply_ai_tags_description_points_to_the_rules(tools):
    assert "get_sorting_rules" in tools["propose_apply_ai_tags"].description[:200]


@pytest.mark.parametrize("heading", [
    "The rules below apply ONLY",
    "BUILD CONTEXT FIRST.",
    "ABSTAIN RULE.",
    "CONTRASTIVE DISAMBIGUATION.",
    "ABSTAIN TAGS",
    "ROUTING TO AREAS.",
    "DUPLICATE-NAMED DESTINATIONS.",
    "NEW vs EXISTING PROJECTS.",
    "AREA PLACEMENT ON PROJECT CREATION.",
    "AI TAG NAMING:",
    "TAG CREATION TOOL CHOICE:",
    "SORT WORKFLOW",
    "REORDER GUARD:",
    "DISAMBIGUATION. When two projects/areas share a name",
])
def test_rules_keep_every_section(heading):
    assert heading in _rules()


def test_sort_workflow_reads_today():
    assert "list_inbox/list_today/list_anytime/search" in _rules()


def test_nothing_claims_areas_are_auto_created():
    from safe_things_mcp.models import ProposeAddProjectInput

    for text in (server.AGENT_INSTRUCTIONS, _rules(), ProposeAddProjectInput.__doc__):
        assert not re.search(r"(?<!NOT )auto-creates? the area", text)
    assert "it is NOT auto-created" in _rules()


def test_every_tool_named_in_the_guidance_exists(tools):
    text = server.AGENT_INSTRUCTIONS + _rules()
    named = set(re.findall(r"\b((?:get|list|add|propose|confirm|complete|undo|ensure)_[a-z_]+)", text))
    named -= {"propose_", "undo_id"}  # "propose_* tools" and a parameter name
    assert not sorted(named - set(tools))
