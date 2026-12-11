#!/usr/bin/env python3
"""Install or remove the agent_panes.py hooks."""
import argparse
import json
import os
import shlex
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

EVENTS = ("SubagentStart", "SubagentStop")
DEFAULT_SETTINGS = Path.home() / ".claude/settings.json"
DEFAULT_DEST = Path.home() / ".claude/hooks/team"
DEFAULT_PLUGIN_DIR = Path.home() / ".gemini/config/plugins/tmux-subagent-panes"

AGY_PLUGIN = {
    "name": "tmux-subagent-panes",
    "displayName": "Tmux Subagent Panes",
    "version": "2.0.0",
    "description": "Opens a view-only tmux pane tailing each subagent transcript when running inside tmux.",
}

AGY_HOOKS = {
    "tmux-subagent-panes": {
        "PostToolUse": [
            {
                "matcher": "invoke_subagent",
                "hooks": [
                    {
                        "type": "command",
                        "command": "python3 -I ./hooks/agent_panes.py agy-hook start",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "python3 -I ./hooks/agent_panes.py agy-hook stop",
                        "timeout": 10,
                    }
                ],
            }
        ],
    }
}


def _write_json_atomic(path: Path, data: dict):
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as tmp:
            temp = Path(tmp.name)
            tmp.write(payload)
        os.replace(temp, path)
    except Exception:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise


def _copy_file_atomic(src: Path, dst: Path, mode=None):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=dst.parent, prefix=f".{dst.name}.", delete=False
        ) as tmp:
            temp = Path(tmp.name)
            with open(src, "rb") as src_f:
                shutil.copyfileobj(src_f, tmp)
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, dst)
    except Exception:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise


def install_claude(settings_path: Path, dest: Path, uninstall: bool = False):
    script = dest.resolve() / "agent_panes.py"
    command = f"python3 -I {shlex.quote(str(script))} hook"
    path = settings_path.resolve()  # write through a symlinked settings file, don't replace the link
    old = path.read_text() if path.exists() else None
    settings = json.loads(old) if old else {}  # invalid JSON aborts before anything changes
    before = json.dumps(settings)
    hooks = settings.get("hooks", {})

    for event in EVENTS:
        groups = hooks.get(event, [])
        present = any(h.get("command") == command for g in groups for h in g.get("hooks", []))
        if uninstall and present:
            kept = []
            for group in groups:
                rest = [h for h in group.get("hooks", []) if h.get("command") != command]
                if rest or not group.get("hooks"):
                    kept.append({**group, "hooks": rest} if "hooks" in group else group)
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        elif not uninstall and not present:
            ours = {"hooks": [{"type": "command", "command": command, "timeout": 10}]}
            hooks[event] = groups + [ours]
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)

    if not uninstall:  # the script goes in before the settings that point at it
        script.parent.mkdir(parents=True, exist_ok=True)
        _copy_file_atomic(Path(__file__).with_name("agent_panes.py"), script)

    if json.dumps(settings) != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
            ) as tmp:
                temp = Path(tmp.name)
                tmp.write(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
            if old is not None:
                backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S-%f}")
                shutil.copy2(path, backup)
                shutil.copymode(path, temp)
                print(f"backup: {backup}")
            os.replace(temp, path)
        except Exception:
            if temp is not None:
                temp.unlink(missing_ok=True)
            raise

    if uninstall:
        script.unlink(missing_ok=True)
    print(f"{'removed from' if uninstall else 'installed in'} {path}")


def install_agy(plugin_dir: Path, uninstall: bool = False):
    plugin_dir = plugin_dir.resolve()
    hooks_dir = plugin_dir / "hooks"
    script = hooks_dir / "agent_panes.py"
    legacy = hooks_dir / "agy_tmux_pane.py"
    plugin_json = plugin_dir / "plugin.json"
    hooks_json = plugin_dir / "hooks.json"

    if uninstall:
        for p in (script, legacy, hooks_json, plugin_json):
            p.unlink(missing_ok=True)
        for d in (hooks_dir, plugin_dir):
            try:
                d.rmdir()
            except OSError:
                pass
        print(f"removed from {plugin_dir}")
        return

    hooks_dir.mkdir(parents=True, exist_ok=True)
    _copy_file_atomic(Path(__file__).with_name("agent_panes.py"), script, mode=0o755)
    legacy.unlink(missing_ok=True)
    _write_json_atomic(plugin_json, AGY_PLUGIN)
    _write_json_atomic(hooks_json, AGY_HOOKS)
    print(f"installed in {plugin_dir}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("claude", "agy", "all"), default=None,
                        help="target to install (default: all)")
    parser.add_argument("--settings", type=Path, default=None,
                        help=f"Claude settings.json path (default: {DEFAULT_SETTINGS})")
    parser.add_argument("--dest", type=Path, default=None,
                        help=f"Claude hooks directory (default: {DEFAULT_DEST})")
    parser.add_argument("--plugin-dir", type=Path, default=None,
                        help=f"Antigravity plugin directory (default: {DEFAULT_PLUGIN_DIR})")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()

    target = args.target
    if target is None:
        claude_explicit = args.settings is not None or args.dest is not None
        agy_explicit = args.plugin_dir is not None
        if claude_explicit and not agy_explicit:
            target = "claude"
        elif agy_explicit and not claude_explicit:
            target = "agy"
        else:
            target = "all"

    settings = args.settings if args.settings is not None else DEFAULT_SETTINGS
    dest = args.dest if args.dest is not None else DEFAULT_DEST
    plugin_dir = args.plugin_dir if args.plugin_dir is not None else DEFAULT_PLUGIN_DIR

    if target in ("claude", "all"):
        install_claude(settings, dest, uninstall=args.uninstall)
    if target in ("agy", "all"):
        install_agy(plugin_dir, uninstall=args.uninstall)


if __name__ == "__main__":
    main()
