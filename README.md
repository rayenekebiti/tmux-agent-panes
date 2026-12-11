# tmux-agent-panes

When a Claude Code or Antigravity (`agy`) session running inside tmux delegates to a subagent, a
view-only pane opens beside it and shows the agent's text and tool calls. The pane closes 10 seconds
after the agent finishes.

Needs Linux, tmux 3.x and Python 3.9+. No other dependencies.

## Install

    python3 install.py

By default (`--target all`) this installs or updates hooks for both Claude Code and Antigravity:

- **Claude Code** (`--target claude`): copies `agent_panes.py` to `~/.claude/hooks/team/`, backs up
  `~/.claude/settings.json` (timestamped, beside it) and adds `SubagentStart` and `SubagentStop` hooks.
  Existing hooks are kept.
- **Antigravity** (`--target agy`): installs the `tmux-subagent-panes` plugin (`plugin.json`,
  `hooks.json` and `hooks/agent_panes.py`) into `~/.gemini/config/plugins/tmux-subagent-panes/`.

Use `--target claude` or `--target agy` to install only one target. Running it again is safe, and also
updates the script.

**Hooks load when a session starts**, so restart running Claude Code or Antigravity sessions to get panes.

## Uninstall

    python3 install.py --uninstall

Add `--target claude` or `--target agy` to remove only one target.

## Behaviour

- Outside tmux nothing happens.
- Focus stays on your pane. Agent panes share a column that starts at 40% of its width.
- Agent panes accept no input. Close one early with `prefix` + `x` after selecting it.
- If another `SubagentStop` hook blocks the stop, the pane stays (or reopens) until the real finish.
- If a stop is never reported (for example, the session is killed), the pane closes after 30 minutes
  without transcript activity.
- Pane titles need `pane-border-status`, which is turned on for the window and left on. Undo with
  `tmux set-option -w -u pane-border-status`.
- Mouse scrolling (`mouse`) is turned on for the session and left on so you can scroll agent panes with
  the mouse wheel. `set-clipboard` is also enabled (`on`) and `copy-command` is auto-configured (when
  unset and `wl-copy`, `xclip`, `xsel`, or `pbcopy` is available) so mouse-drag selections copy to the
  system clipboard; hold `Shift` while dragging for native terminal selection. Undo with
  `tmux set-option -u mouse`, `tmux set-option -s -u copy-command`, and
  `tmux set-option -s -u set-clipboard`.
- `AGENT_PANES_DELAY` (default 10) and `AGENT_PANES_IDLE` (default 1800), in seconds, can be set in the
  environment `claude` or `agy` starts from.

## Test

    python3 -m unittest test_agent_panes

Tests run on a private tmux socket and temporary directories.
