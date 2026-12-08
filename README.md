# tmux-agent-panes

When a Claude Code session running inside tmux delegates to a subagent, a view-only pane opens beside
it and shows the agent's text and tool calls. The pane closes 10 seconds after the agent finishes.

Needs Linux, tmux 3.x and Python 3.9+. No other dependencies.

## Install

    python3 install.py

This copies `agent_panes.py` to `~/.claude/hooks/team/`, backs up `~/.claude/settings.json` (timestamped,
beside it) and adds `SubagentStart` and `SubagentStop` hooks. Existing hooks are kept. Running it again is
safe, and also updates the script.

**Hooks load when a Claude session starts**, so restart running sessions to get panes.

## Uninstall

    python3 install.py --uninstall

## Behaviour

- Outside tmux nothing happens.
- Focus stays on your pane. Agent panes share a column that starts at 40% of its width.
- Agent panes accept no input. Close one early with `prefix` + `x` after selecting it.
- If another `SubagentStop` hook blocks the stop, the pane stays (or reopens) until the real finish.
- If a stop is never reported (for example, the session is killed), the pane closes after 30 minutes
  without transcript activity.
- Pane titles need `pane-border-status`, which is turned on for the window and left on. Undo with
  `tmux set-option -w -u pane-border-status`.
- `AGENT_PANES_DELAY` (default 10) and `AGENT_PANES_IDLE` (default 1800), in seconds, can be set in the
  environment `claude` starts from.

## Test

    python3 -m unittest test_agent_panes

Tests run on a private tmux socket and temporary directories.
