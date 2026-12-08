#!/usr/bin/env python3
"""Install or remove the agent_panes.py hooks."""
import argparse
import json
import os
import shlex
import shutil
from datetime import datetime
from pathlib import Path

EVENTS = ("SubagentStart", "SubagentStop")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path.home() / ".claude/settings.json")
    parser.add_argument("--dest", type=Path, default=Path.home() / ".claude/hooks/team")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()

    script = args.dest.resolve() / "agent_panes.py"
    command = f"python3 -I {shlex.quote(str(script))} hook"
    path = args.settings.resolve()  # write through a symlinked settings file, don't replace the link
    old = path.read_text() if path.exists() else None
    settings = json.loads(old) if old else {}  # invalid JSON aborts before anything changes
    before = json.dumps(settings)
    hooks = settings.get("hooks", {})

    for event in EVENTS:
        groups = hooks.get(event, [])
        present = any(h.get("command") == command for g in groups for h in g.get("hooks", []))
        if args.uninstall and present:
            kept = []
            for group in groups:
                rest = [h for h in group.get("hooks", []) if h.get("command") != command]
                if rest or not group.get("hooks"):
                    kept.append({**group, "hooks": rest} if "hooks" in group else group)
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        elif not args.uninstall and not present:
            ours = {"hooks": [{"type": "command", "command": command, "timeout": 10}]}
            hooks[event] = groups + [ours]
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)

    if not args.uninstall:  # the script goes in before the settings that point at it
        script.parent.mkdir(parents=True, exist_ok=True)
        temp = script.with_suffix(".tmp")
        shutil.copyfile(Path(__file__).with_name("agent_panes.py"), temp)
        os.replace(temp, script)

    if json.dumps(settings) != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.touch(mode=0o600)
        temp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
        if old is not None:
            backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S-%f}")
            shutil.copy2(path, backup)
            shutil.copymode(path, temp)
            print(f"backup: {backup}")
        os.replace(temp, path)

    if args.uninstall:
        script.unlink(missing_ok=True)
    print(f"{'removed from' if args.uninstall else 'installed in'} {path}")


if __name__ == "__main__":
    main()
