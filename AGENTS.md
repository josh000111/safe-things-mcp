# safe-things-mcp: instructions for AI coding agents and contributors

This file is for people (and coding agents) **changing or testing this repository**. It is not
part of the installed server: it is not in the wheel or the `.mcpb` extension, and users of the
MCP do not need it. Runtime safety lives in the code, not here.

`CLAUDE.md` imports this file, so Claude Code reads it too. Agents that read `AGENTS.md`
natively (Codex, Cursor, GitHub Copilot and others) need nothing extra.

## Project

Python FastMCP **stdio** server for Things 3 on macOS. V1: full reads (read-only SQLite), writes
**Inbox-only** via the Things URL scheme. V2: full-parity writes behind propose/confirm + undo.

## Hard rules

- **Run write-path tests against a throwaway Things database, never your real one.** The
  safest setup is a separate macOS user account with its own Things install, used only for
  testing. Before any write-path test, check which account you are in and stop if it is your
  real one.
- **If a session genuinely has to touch your real Things database, run
  `scripts/backup_things3.sh` first** and confirm a fresh timestamped `.thingsdatabase` landed
  in `~/Documents/Things DB Backups (Cultured Code)/`.
- **Never edit the Things database or its Group Container directory
  (`~/Library/Group Containers/JLMPQHK86H.com.culturedcode.ThingsMac/`) directly.** All writes
  go through the URL scheme or Things' own AppleScript interface. The V1 builder `build_add_url`
  in `services/url_scheme.py` is Inbox-only: it must keep raising `ValueError` for any other
  list, as a tripwire. Do not add a bypass. V2 writes to other destinations use separate
  builders (`build_add_url_v2` and friends) behind propose/confirm.

## V2 acceptance gate

No mutating tool ships in V2 without (a) an inverse call that undoes it, (b) a row written to
`undo_log` *before* the mutation, and (c) a passing round-trip undo test. Propose/confirm is
the second layer.

## Verification before "done"

Before claiming a task done:

1. `uv run pytest`: all green (or state clearly that no tests cover the change).
2. `uv run safe-things-mcp --help` runs without error.
3. `health()` returns `things_db_path`, `things_app_running=true`, `things_py_version`,
   `state_db_exists=true`, and a `build` block. After editing code, restart the MCP server:
   `build.source_changed_since_start` must be `false`, proving the running server has your
   edit. (`build` fields are `null` in packaged installs, which ship no source or `.git`.)
4. Write-path / URL-scheme changes: exercise them live against the throwaway database.
5. V2 destructive ops: undo round-trip proven.

If a step can't run in the current environment, say so explicitly. Never silently skip it.

## Conventions

- Python 3.11+. Run everything through `uv run ...` (never bare `python`).
- `tests/` is gitignored except for a handful of force-added regression tests. Add new
  regression tests for fixes with `git add -f`.
- Live tests (`tests/*_live.py`) change the Things database, so they are skipped unless you
  opt in with `SAFE_THINGS_MCP_LIVE_TESTS=1`. Only do that against a throwaway database (see
  Hard rules).
