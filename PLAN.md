# Plan: Unify Antigravity (`agy`) Subagent Tmux Pane Support

## Goal
Unify Antigravity (`agy`) subagent tmux pane support into `/home/rayene/tmux-agent-panes/agent_panes.py` and `install.py` so Antigravity subagents share the same right-hand stacked pane layout, lifecycle cleanup, view-only safety, and secret redaction as Claude Code, and can be synced/installed to `~/.gemini/config/plugins/tmux-subagent-panes`.

## Out of Scope
- Changing Claude Code's existing `hook` CLI contract (empty stdout, `SubagentStart` / `SubagentStop` JSON schema).
- Adding new third-party dependencies (remains Python 3.9+ stdlib + tmux 3.x only).
- Modifying `~/.gemini/config/plugins/development-department/` hooks.
- Supporting non-tmux terminal multiplexers.

## Design Choice
Extend `agent_panes.py` directly with an `agy-hook {start|stop}` subcommand and Antigravity transcript support in `render()` / `is_block()`, rather than maintaining a separate `agy_tmux_pane.py` wrapper. Both runtimes share `open_pane()`, `view()`, `watch()`, `clean()`, and `alive()` with zero duplicated layout or lifecycle logic.

## Flow

```mermaid
flowchart LR
    CC["Claude Code\nSubagentStart / SubagentStop"] --> Hook["hook()"]
    AgyStart["Antigravity\nPostToolUse (invoke_subagent)"] --> AgyHook["agy_hook() NEW"]
    AgyStop["Antigravity\nStop (subagent)"] --> AgyHook

    Hook --> Open["open_pane()"]
    AgyHook --> Open
    Hook --> StopMark["@agent_stop + watch()"]
    AgyHook --> StopMark

    Open --> View["view()"]
    View --> Render["render() :::changed"]
    Render --> Clean["clean() (escapes + SECRETS)"]
    StopMark --> Watch["watch()"]
    Watch --> IsBlock["is_block() :::changed"]
    IsBlock -- "blocked" --> Open
    View -- "delay / idle / lead gone" --> Kill["tmux kill-pane"]

    classDef changed stroke:#f59e0b,stroke-width:2px
```

## Acceptance Criteria
1. **Given** an Antigravity `PostToolUse` event for `invoke_subagent` inside tmux, **when** `agent_panes.py agy-hook start` runs, **then** it prints `{}` to stdout, exits 0, opens a view-only (`pane_input_off == 1`) titled pane in the 40% right-hand column without stealing focus from `TMUX_PANE`, and tags it with `@agent_id == <subagent_uuid>`.
2. **Given** 3 parallel Antigravity `PostToolUse` events for `invoke_subagent`, **when** `agy-hook start` runs concurrently, **then** all 3 panes stack vertically in the right-hand column with equalized heights (within 2 rows) while the lead pane retains full height and >= 40% width.
3. **Given** an Antigravity `transcript.jsonl` with `PLANNER_RESPONSE` entries (`content` and `tool_calls` with JSON-encoded arg strings), **when** `view()` follows it, **then** assistant text and `> Tool: summary` lines render with terminal escapes stripped and secrets redacted, while `GENERIC` tool results and normal `SYSTEM_MESSAGE` entries are skipped.
4. **Given** an open Antigravity subagent pane, **when** `agent_panes.py agy-hook stop` receives a `Stop` event with that subagent's `conversationId`, **then** it prints `{}`, sets `@agent_stop`, and closes the pane after `AGENT_PANES_DELAY` seconds.
5. **Given** an Antigravity `Stop` hook that is blocked by another hook (appending a `SYSTEM_MESSAGE` containing `Stop hook blocked termination:` to the transcript), **when** `watch()` sees that entry before or after the pane closes, **then** the pane stays open (or reopens) and prints `! stop blocked, still working` until the real `Stop` arrives.
6. **Given** an Antigravity `Stop` event for the main conversation (`conversationId == rootConversationId`), malformed JSON, or execution outside tmux, **when** `agy-hook` runs, **then** it prints `{}`, exits 0, and opens/closes nothing.
7. **Given** `python3 install.py --target agy`, **when** executed, **then** `~/.gemini/config/plugins/tmux-subagent-panes/` is updated with `plugin.json`, `hooks.json` (`PostToolUse` matcher `invoke_subagent` + `Stop`), and `hooks/agent_panes.py`, and legacy `hooks/agy_tmux_pane.py` is removed; `--uninstall --target agy` removes the installed plugin files cleanly.
8. **Given** all existing Claude Code tests, **when** `python3 -m unittest test_agent_panes` runs, **then** all existing and new tests pass.

## Handling Existing Uncommitted Changes in `agent_panes.py`
The working tree currently has uncommitted hardening improvements in `agent_panes.py` (`SECRETS` redaction in `clean()`, `is_end()` early-stop detection + `@agent_revived`, `seconds()` env validation, `XDG_RUNTIME_DIR` in `lock_path()`, `split-window` retry, `alive()`, and `TMUX` env check). Commit these first in Step 1 with unit tests so the Antigravity work builds on a clean, tested baseline.

## Steps

### Step 1: Commit existing hardening changes + add regression tests
- **Owner:** `feature-builder` (or `test-writer` for tests)
- **Files:**
  - `/home/rayene/tmux-agent-panes/agent_panes.py` (keep existing diff; refine `lock_path()` fallback from `~/.claude` to `~/.cache/tmux-agent-panes` so Antigravity-only installs don't create `~/.claude`)
  - `/home/rayene/tmux-agent-panes/test_agent_panes.py` (add tests for `SECRETS` redaction in `clean()`, `is_end()` early-close on `isApiErrorMessage` and `[Request interrupted`, and invalid `AGENT_PANES_DELAY`/`AGENT_PANES_IDLE` fallback)
- **Verification:**
  - `python3 -m unittest test_agent_panes`

### Step 2: Add Antigravity transcript rendering & blocked-stop detection
- **Owner:** `feature-builder`
- **Files:**
  - `/home/rayene/tmux-agent-panes/agent_panes.py`
  - `/home/rayene/tmux-agent-panes/test_agent_panes.py`
- **Signatures / Behavior:**
  - `is_block(entry)`: also return `True` when `entry.get("type") == "SYSTEM_MESSAGE"` and `"\nStop hook blocked termination:" in str(entry.get("content") or "")`.
  - `_unwrap_arg(val)`: if `val` is a JSON-encoded string (e.g. `"\"ls -la\""`), decode one layer via `json.loads` with fallback to `str(val)`.
  - `render(line)`: in addition to Claude Code's `type == "assistant"`, handle Antigravity's `type == "PLANNER_RESPONSE"`:
    - Render `entry.get("content")` via `clean(content).strip()`.
    - Render each item in `entry.get("tool_calls") or []` using priority keys `("CommandLine", "Path", "Prompt", "Message", "toolSummary", "Query", "Url", "Action")` (plus existing lowercase keys), unwrapping JSON-encoded string values, formatted as `f"> {clean(name)}: {short[:150]}"`.
- **Test:** Unit tests in `RenderCase` covering real Antigravity `PLANNER_RESPONSE` lines (text, `run_command`, `send_message`, JSON-encoded args, secret redaction), `GENERIC` / `SYSTEM_MESSAGE` skipping, and `is_block()` on `Stop hook blocked termination:`.
- **Command:** `python3 -m unittest test_agent_panes.RenderCase`

### Step 3: Add `agy-hook {start|stop}` entrypoint and target extraction
- **Owner:** `feature-builder`
- **Files:**
  - `/home/rayene/tmux-agent-panes/agent_panes.py`
  - `/home/rayene/tmux-agent-panes/test_agent_panes.py`
- **Signatures / Behavior:**
  - `extract_agy_target(event) -> tuple[str, str]`: extract `(transcript_path, agent_id)` from Antigravity `PostToolUse` payload (checking `file://...transcript.jsonl`, `/.../brain/<uuid>/.../transcript.jsonl`, and nested `conversationId` UUIDs, skipping parent `transcriptPath` / `conversationId`). Validate `transcript_path` is absolute, normalized (no `..`), ends with `transcript.jsonl`, and `agent_id` matches UUID / `AGENT_ID`.
  - `agy_title(event) -> str`: build title from `toolCall.args` (`Role` / `TypeName`), sanitized with the existing safe tmux alphabet `[^A-Za-z0-9_.: -]` (max 40 chars, fallback `"agent"`).
  - `stop_pane(path, agent_id, lead, title)`: extract shared stop helper used by both `hook()` (`SubagentStop`) and `agy_hook("stop")`.
  - `agy_hook(action="")`:
    - Always emits `{}` to stdout in a `finally` block (even on invalid JSON, outside tmux, or errors) so Antigravity's strict protojson parser never fails.
    - `action == "start"` (or inferred when `toolCall` is present): extracts `(path, agent_id)` and `title`, calls `open_pane(path, agent_id, lead, title)`.
    - `action == "stop"` (or inferred when `conversationId` is present without `toolCall`): ignores if `conversationId == rootConversationId`; otherwise validates `transcriptPath` and `agent_id = conversationId` and calls `stop_pane(path, agent_id, lead, title)`.
  - Register `"agy-hook": agy_hook` in `__main__` dispatch.
- **Test:** Integration tests in `TmuxCase` (or new `AgyTmuxCase`) verifying `agy-hook start` (single + 3 parallel stacked panes, view-only, focus preserved, hostile `Role`/`TypeName` sanitization), `agy-hook stop` (delayed close, blocked stop keeping/reopening pane, main conversation ignored), bad input / outside tmux returning `{}` with exit 0.
- **Command:** `python3 -m unittest test_agent_panes`

### Step 4: Extend `install.py` for Antigravity plugin sync/install + update `README.md`
- **Owner:** `feature-builder`
- **Files:**
  - `/home/rayene/tmux-agent-panes/install.py`
  - `/home/rayene/tmux-agent-panes/test_agent_panes.py`
  - `/home/rayene/tmux-agent-panes/README.md`
- **Signatures / Behavior:**
  - Add `--target {claude,agy,all}` (default `claude`) and `--plugin-dir PATH` (default `~/.gemini/config/plugins/tmux-subagent-panes`) to `install.py`.
  - `install_agy(plugin_dir, uninstall=False)`:
    - Install: atomically writes `plugin.json` (`version: "2.0.0"`), `hooks.json` (`PostToolUse` matcher `invoke_subagent` -> `python3 -I ./hooks/agent_panes.py agy-hook start`, `Stop` -> `python3 -I ./hooks/agent_panes.py agy-hook stop`, both `timeout: 10`), copies `agent_panes.py` to `hooks/agent_panes.py` (mode `0o755`), and removes legacy `hooks/agy_tmux_pane.py` if present.
    - Uninstall: removes `hooks/agent_panes.py`, `hooks.json`, `plugin.json`, and empty `hooks/` / plugin directories.
  - Update `README.md` with Antigravity install/uninstall instructions and supported runtimes.
- **Test:** Add tests in `InstallCase` for `--target agy` (fresh install, legacy `agy_tmux_pane.py` cleanup, idempotency, `--uninstall`) and `--target all`.
- **Command:** `python3 -m unittest test_agent_panes`

### Step 5: Sync installed Antigravity plugin & run security/code review
- **Owner:** `feature-builder` (sync) + `code-reviewer` & `security-reviewer` (parallel review)
- **Actions:**
  - Run `python3 /home/rayene/tmux-agent-panes/install.py --target agy` to sync `/home/rayene/.gemini/config/plugins/tmux-subagent-panes/`.
  - Route to `security-reviewer` (untrusted hook/transcript inputs, tmux command safety, path validation, secret redaction) and `code-reviewer` in parallel.

## Risks & Open Questions

### Risks
- **Security (route to `security-reviewer` after build):** `extract_agy_target()` parses untrusted `PostToolUse` tool output strings to locate `transcript.jsonl`; path normalization and strict `transcript.jsonl` filename + UUID validation are required to prevent reading arbitrary files. `agy_title()` must keep tmux's safe alphabet to prevent `#(...)` command execution.
- **Pane title on blocked stop reopen:** On `agy-hook stop`, Antigravity's `Stop` payload does not include `Role`/`TypeName` (so `watch()` would reopen with `"agent"` unless we read the existing pane's `#{pane_title}` before setting `@agent_stop`). Reading `tmux("display", "-p", "-t", pane, "#{pane_title}")` in `stop_pane()` preserves the exact original title on reopen.

### Open Questions (confirm before implementation if you want a different default)
1. **Transcript verbosity:** Plan matches `agent_panes.py`'s concise format (assistant text + `> Tool: summary`, skipping `GENERIC` tool results and `SYSTEM_MESSAGE`). Confirm you prefer this over `agy_tmux_pane.py`'s noisier output that also printed `[result]` and `[SYSTEM_MESSAGE]`.
2. **`install.py` default target:** Plan keeps `python3 install.py` defaulting to `claude` (with `--target agy` / `--target all`) for backwards compatibility. Let us know if you'd prefer `all` as the default.
3. **Uncommitted diff:** Plan commits the existing uncommitted hardening changes in `agent_panes.py` as Step 1 (with tests) before the Antigravity commits. Confirm that's fine.
