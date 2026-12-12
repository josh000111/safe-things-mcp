"""FastMCP entrypoint."""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from .state.db import init_state_db
from .tools import confirm, meta, propose, read, undo, write

# Sent to the client during the MCP handshake (the protocol ``instructions``
# field) and injected into the agent's context every session. Claude Code cuts
# it at 4,096 characters (2,048 before v2.1.296), so it holds only what the
# agent needs before it reads anything else, most safety-relevant first. The
# full judgment rules are in sorting_rules.py, served by get_sorting_rules.
# tests/test_sorting_rules.py fails if this grows past 2,048.
AGENT_INSTRUCTIONS = """\
safe-things-mcp controls Things 3 on macOS. Reads are safe. Every mutation is logged; \
undo() or undo(undo_id) reverses one step, undo_group(group_id) a whole sort (LIFO). \
There is no redo: re-run with corrections.

BEFORE sorting, organising, categorising, tagging, scheduling, deduplicating or \
bulk-deleting tasks in ANY list (Inbox, Today, Anytime, Someday, projects), call \
get_sorting_rules and follow it. The lines below are only its essentials. For a single \
action the user named directly (add, complete or move one task), just act.

When judging:
- Not confident? Never guess: leave a flag tag (*Unclear*, *Ambiguous Home*, \
*Duplicate?*, *No Time Signal*, *Review Delete?*).
- Never create an Area, and never use raw things:/// URLs or AppleScript to do it.
- Reuse existing projects/areas. New project only for >=3 tasks; get the user's approval \
of the full list first.
- Read each candidate with get_project, and the whole task list, before routing. Never \
route on a project title alone.
- Use one group_id across every propose_* call of a sort.
- Never reorder tasks already in a destination project unless the user asks.

WRITE TOOLS:
- Direct (add_inbox_todo, add_today_todo, add_anytime_todo, add_someday_todo, \
complete_todo) run immediately. Use when the user names the task and destination, asks \
for no confirmation, or the destination is one of those four lists and needs no judgment.
- propose_* stage an action; confirm_action() executes it. Use for a project/area UUID, \
judgment calls, and destructive or bulk work. SAFE_THINGS_MCP_AUTO_CONFIRM=1 skips the \
confirm, never for destructive or bulk.

After any confirmed change, remind the user they can undo it.
AI tagging needs SAFE_THINGS_MCP_ALLOW_APPLESCRIPT=1; the first call shows a one-time \
macOS Automation prompt the user must approve.\
"""


def build_server() -> FastMCP:
    init_state_db()
    mcp = FastMCP("safe-things-mcp", instructions=AGENT_INSTRUCTIONS)
    read.register(mcp)
    write.register(mcp)
    propose.register(mcp)
    confirm.register(mcp)
    undo.register(mcp)
    meta.register(mcp)
    return mcp


_USAGE = """usage: safe-things-mcp [--help | --version]

Local MCP server for Things 3 on macOS. Speaks MCP over stdin/stdout, so it is
meant to be launched by an MCP client (Claude Desktop, Claude Code, Cursor, ...),
not run by hand. Setup: https://github.com/josh000111/safe-things-mcp#install
"""


def main() -> None:
    # Handle the two flags by hand: without this the server starts and waits on
    # stdin, which looks like a hang to anyone trying `--help` in a terminal.
    import sys

    from . import __version__

    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(_USAGE, end="")
        return
    if "--version" in sys.argv[1:]:
        print(f"safe-things-mcp {__version__}")
        return
    build_server().run()


if __name__ == "__main__":
    main()
