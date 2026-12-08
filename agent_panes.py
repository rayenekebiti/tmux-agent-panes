#!/usr/bin/env python3
"""A view-only tmux pane per active Claude Code subagent.

hook  - SubagentStart / SubagentStop hook, JSON on stdin
view  - runs inside the pane and follows the agent's transcript
watch - detached after a stop; brings the pane back if another hook blocked that stop
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
ESCAPES = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"  # OSC
                     r"|(?:\x1b[P_^X]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"  # DCS, APC, PM, SOS
                     r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
                     r"|\x1b[ -/]*[0-~]", re.DOTALL)
WATCH_SECONDS = 600  # longest a competing SubagentStop hook may take to block


def clean(text):
    """Make untrusted text safe to print on a terminal."""
    text = ESCAPES.sub("", str(text)).replace("\t", " ")
    return "".join(c for c in text if c == "\n" or unicodedata.category(c)[0] != "C")


def parse(line):
    try:
        entry = json.loads(line)
        return entry if isinstance(entry, dict) else {}
    except ValueError:
        return {}


def is_block(entry):
    content = (entry.get("message") or {}).get("content")
    return bool(entry.get("type") == "user" and entry.get("isMeta")
                and isinstance(content, str) and content.startswith("Stop hook feedback:"))


def render(line):
    """Readable lines for one transcript line."""
    entry = parse(line)
    try:
        if is_block(entry):
            return ["! stop blocked, still working"]
        if entry.get("type") != "assistant":
            return []
        out = []
        for block in entry["message"]["content"]:
            if block.get("type") == "text":
                out.append(clean(block["text"]).strip())
            elif block.get("type") == "tool_use":
                args = block.get("input") or {}
                keys = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")
                short = next((args[k] for k in keys if args.get(k)), None) or json.dumps(args)
                short = " ".join(clean(short).split())
                out.append(f"> {clean(block.get('name'))}: {short[:150]}")
        return [s for s in out if s]
    except (AttributeError, KeyError, TypeError):
        return []


def tmux(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=5,
                          stdin=subprocess.DEVNULL, check=True).stdout.strip()


def panes(*scope):
    """(pane_id, agent_id, height) rows."""
    out = tmux("list-panes", *scope, "-F", "#{pane_id},#{@agent_id},#{pane_height}")
    return [row.split(",") for row in out.splitlines()]


def find_pane(agent_id):
    return next((p for p, a, _ in panes("-a") if a == agent_id), None)


def open_pane(path, agent_id, lead, title):
    """Open the agent's pane, or cancel its pending close if it is still there."""
    lock = os.path.join(tempfile.gettempdir(), f"agent-panes-{os.getuid()}.lock")
    with os.fdopen(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)  # parallel starts must see each other's panes
        existing = find_pane(agent_id)
        if existing:
            tmux("set-option", "-p", "-u", "-t", existing, "@agent_stop")
            return
        agents = [row for row in panes("-t", lead) if row[1]]
        # First agent takes a column beside the lead; later ones share that column.
        where = (["-v", "-t", max(agents, key=lambda r: int(r[2]))[0]] if agents
                 else ["-h", "-l", "40%", "-t", lead])
        delay = os.environ.get("AGENT_PANES_DELAY", "10")
        idle = os.environ.get("AGENT_PANES_IDLE", "1800")
        # Several arguments make tmux exec the command directly, without a shell.
        pane = tmux("split-window", "-d", "-P", "-F", "#{pane_id}", *where, "--", sys.executable, "-I",
                    os.path.abspath(__file__), "view", path, lead, title, delay, idle)
        tmux("set-option", "-p", "-t", pane, "@agent_id", agent_id)
        tmux("select-pane", "-t", pane, "-T", title)  # -d and -T cannot share one call
        tmux("select-pane", "-t", pane, "-d")  # view only
        tmux("set-option", "-w", "-t", lead, "pane-border-status", "top")
        # Even out the agent column by height only; select-layout -E can also resize the lead.
        column = [row for row in panes("-t", lead) if row[1]]
        for row in column[:-1]:
            tmux("resize-pane", "-t", row[0], "-y", str(sum(int(r[2]) for r in column) // len(column)))


def hook():
    lead = os.environ.get("TMUX_PANE", "")
    if not re.fullmatch(r"%\d+", lead):
        return
    event = json.load(sys.stdin)
    agent_id = event["agent_id"]
    if not AGENT_ID.fullmatch(agent_id):
        return
    name = f"agent-{agent_id}.jsonl"
    # tmux expands #(command) in titles, so keep to a safe alphabet.
    title = re.sub(r"[^A-Za-z0-9_.: -]", "", str(event.get("agent_type") or ""))[:40] or "agent"
    # SubagentStart has no agent_transcript_path: <project>/<session>.jsonl -> <project>/<session>/subagents/
    path = event.get("agent_transcript_path") or os.path.join(
        event["transcript_path"].removesuffix(".jsonl"), "subagents", name)
    if not os.path.isabs(path) or os.path.basename(path) != name:
        return
    if event["hook_event_name"] == "SubagentStart":
        open_pane(path, agent_id, lead, title)
    elif event["hook_event_name"] == "SubagentStop":
        offset = os.path.getsize(path) if os.path.exists(path) else 0
        pane = find_pane(agent_id)
        if pane:
            tmux("set-option", "-p", "-t", pane, "@agent_stop", str(time.time_ns()))
            subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "watch", path, str(offset),
                              agent_id, lead, title], start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def new_lines(path, offset):
    """Complete lines appended since offset, and the new offset."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    data = data[:data.rfind(b"\n") + 1]
    return data.decode("utf-8", "replace").splitlines(), offset + len(data)


def watch(path, offset, agent_id, lead, title):
    offset = int(offset)
    end = time.time() + WATCH_SECONDS
    while time.time() < end and os.path.exists(path):
        lines, offset = new_lines(path, offset)
        if any(is_block(parse(line)) for line in lines):
            open_pane(path, agent_id, lead, title)
            return
        time.sleep(0.3)


def view(path, lead, title, delay, idle):
    me = os.environ["TMUX_PANE"]
    sys.stdout.reconfigure(errors="replace", line_buffering=True)
    print(f"[{clean(title)}] watching")
    offset, started, stop, deadline = 0, time.time(), "", None
    while lead in tmux("list-panes", "-a", "-F", "#{pane_id}").split():
        lines, offset = new_lines(path, offset)
        for line in lines:
            for text in render(line):
                print(text)
        mark = tmux("display", "-p", "-t", me, "#{@agent_stop}")
        if mark != stop:
            stop, deadline = mark, time.time() + float(delay) if mark else None
            print(f"--- finished, closing in {float(delay):g}s ---" if mark else "--- resumed ---")
        if deadline and time.time() >= deadline:
            # Checked and killed inside the tmux server, so a concurrent resume cannot be lost.
            tmux("if-shell", "-F", "-t", me, f"#{{==:#{{@agent_stop}},{stop}}}", f"kill-pane -t {me}")
        # shortcut: a silent tool call longer than the idle limit also closes the pane; raise it if that bites.
        last = os.path.getmtime(path) if os.path.exists(path) else started
        if not mark and time.time() - max(last, started) > float(idle):
            break
        time.sleep(0.2)
    tmux("kill-pane", "-t", me)


if __name__ == "__main__":
    try:
        {"hook": hook, "view": view, "watch": watch}[sys.argv[1]](*sys.argv[2:])
    except Exception:
        pass  # a viewer problem must never block or fail Claude
    sys.exit(0)
