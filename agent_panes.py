#!/usr/bin/env python3
"""A view-only tmux pane per active Claude Code or Antigravity subagent.

hook     - Claude Code SubagentStart / SubagentStop hook, JSON on stdin
agy-hook - Antigravity PostToolUse / Stop hook, JSON on stdin
view     - runs inside the pane and follows the agent's transcript
watch    - detached after a stop; brings the pane back if another hook blocked that stop
"""
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
import urllib.parse

AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
FILE_TRANSCRIPT_RE = re.compile(r"file://([^\s\"'<>|]+/transcript\.jsonl)(?=$|[\s\"'<>|,;)\]])")
BRAIN_TRANSCRIPT_RE = re.compile(
    r"(?<![^\s\"'<>|=:(,])(/(?!/)[^\s\"'<>|]*/brain/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"(?:/[^\s\"'<>|]*)?/transcript\.jsonl)(?=$|[\s\"'<>|,;)\]])")
ABS_TRANSCRIPT_RE = re.compile(r"(?<![^\s\"'<>|=:(,])(/(?!/)(?:[^\s\"'<>|]+/)?transcript\.jsonl)(?=$|[\s\"'<>|,;)\]])")
BRAIN_UUID_RE = re.compile(
    r"/brain/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:/|$)")
ESCAPES = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"  # OSC
                     r"|(?:\x1b[P_^X]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|\Z)"  # DCS, APC, PM, SOS
                     r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
                     r"|\x1b[ -/]*[0-~]", re.DOTALL)
# shortcut: only well-known shapes, so other secrets still show; extend the patterns if one slips through.
SECRETS = re.compile(r"""(?ix)
    # keep this prefix, drop the value that follows it
    ( \bbearer\s+
    | \bauthorization\\?["']?\s*[:=]\s*\\?["']?(?:token|basic)\s+
    # runs are bounded: unbounded ones make long input quadratic
    # a longer name with a plain number is a counter (max_tokens, TOKEN_LIMIT)
    | token (?: [\w-]{1,64}\\?["']?\s*[:=]\s* (?!\d+(?![^\s"',;&}\\])) | \\?["']?\s*[:=]\s* )
    | (?:password|passwd|secret|api[_-]?key)[\w-]{0,64}\\?["']?\s*[:=]\s*
    | --[\w-]{0,64}(?:token|password|secret|api-?key)\s+ )
    (?: \\?"[^"\n]*" | '[^'\n]*' | [^\s"',;&}\\]+ )
    | (?-i: (?<![a-z])[sr]k_live_\w+| gh[pousr]_\w+ | github_pat_\w+ | xox[a-z]-[\w-]+ | xapp-[\w-]+
          | (?:AKIA|ASIA)[0-9A-Z]{16} | AIza[\w-]{30,} | ya29\.[\w-]+ )""")
WATCH_SECONDS = 600  # longest a competing SubagentStop hook may take to block


def clean(text):
    """Make untrusted text safe to print on a terminal."""
    text = ESCAPES.sub("", str(text)).replace("\t", " ")
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c)[0] != "C")
    return SECRETS.sub(lambda m: (m[1] or "") + "[redacted]", text)  # last, so escapes cannot split a key


def parse(line):
    try:
        entry = json.loads(line)
        return entry if isinstance(entry, dict) else {}
    except ValueError:
        return {}


def is_block(entry):
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if (entry.get("type") == "user" and entry.get("isMeta")
            and isinstance(content, str) and content.startswith("Stop hook feedback:")):
        return True
    if entry.get("type") == "SYSTEM_MESSAGE":
        sys_content = str(entry.get("content") or "")
        return ("\nStop hook blocked termination:" in sys_content
                or sys_content.startswith("Stop hook blocked termination:"))
    return False


def _unwrap_arg(val):
    if isinstance(val, str):
        try:
            decoded = json.loads(val)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
        return val
    return str(val)


TOOL_ARG_KEYS = (
    "CommandLine", "Path", "Prompt", "Message", "toolSummary", "Query", "Url", "Action",
    "command", "file_path", "path", "pattern", "url", "query", "description", "prompt",
)


def _format_tool(name, args):
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                args = parsed
        except ValueError:
            pass
    short = None
    if isinstance(args, dict):
        for k in TOOL_ARG_KEYS:
            if k in args and args[k] not in (None, ""):
                val = _unwrap_arg(args[k])
                if val:
                    short = val
                    break
    if short is None:
        short = json.dumps(args) if isinstance(args, dict) else _unwrap_arg(args)
    short = " ".join(clean(short).split())
    return f"> {clean(name)}: {short[:150]}"


def is_end(entry):
    """An API error or a user interrupt ends an agent without a SubagentStop."""
    if entry.get("type") == "assistant":
        return entry.get("isApiErrorMessage") is True
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = next((b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"), None)
    return entry.get("type") == "user" and str(content).startswith("[Request interrupted")


def render(line):
    """Readable lines for one transcript line."""
    entry = parse(line)
    try:
        if is_block(entry):
            return ["! stop blocked, still working"]
        kind = entry.get("type")
        out = []
        if kind == "assistant":
            for block in entry["message"]["content"]:
                if block.get("type") == "text":
                    out.append(clean(block["text"]).strip())
                elif block.get("type") == "tool_use":
                    out.append(_format_tool(block.get("name"), block.get("input") or {}))
        elif kind == "PLANNER_RESPONSE":
            if entry.get("content"):
                out.append(clean(entry["content"]).strip())
            for tc in (entry.get("tool_calls") or entry.get("toolCalls") or []):
                if isinstance(tc, dict):
                    name = tc.get("name") or tc.get("tool_name") or tc.get("toolName") or ""
                    args = tc.get("args") or tc.get("arguments") or tc.get("input") or {}
                    out.append(_format_tool(name, args))
        else:
            return []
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


def seconds(name, default):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return value if math.isfinite(value) and value >= 0 else float(default)


def lock_path():
    folder = os.environ.get("XDG_RUNTIME_DIR", "")
    if not os.path.isabs(folder) or not os.path.isdir(folder):
        folder = os.path.expanduser("~/.cache/tmux-agent-panes")
        os.makedirs(folder, mode=0o700, exist_ok=True)
    return os.path.join(folder, "agent-panes.lock")


def detect_clipboard_command():
    """Return the system clipboard copy command for the active display, or None."""
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        return "pbcopy"
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        return "wl-copy"
    if os.environ.get("DISPLAY"):
        if shutil.which("xclip"):
            return "xclip -in -selection clipboard"
        if shutil.which("xsel"):
            return "xsel --clipboard --input"
    return None


def configure_clipboard():
    """Auto-detect and set tmux copy-command if unset; best-effort."""
    try:
        current = tmux("show-options", "-s", "-v", "copy-command")
    except subprocess.CalledProcessError:
        return
    if current.strip():
        return
    cmd = detect_clipboard_command()
    if cmd:
        try:
            tmux("set-option", "-s", "copy-command", cmd)
        except subprocess.CalledProcessError:
            pass


def open_pane(path, agent_id, lead, title):
    """Open the agent's pane, or cancel its pending close if it is still there."""
    with os.fdopen(os.open(lock_path(), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)  # parallel starts must see each other's panes
        existing = find_pane(agent_id)
        if existing:
            tmux("set-option", "-p", "-u", "-t", existing, "@agent_stop")
            tmux("set-option", "-p", "-t", existing, "@agent_revived", str(time.time_ns()))
            return
        delay = str(seconds("AGENT_PANES_DELAY", "10"))
        idle = str(seconds("AGENT_PANES_IDLE", "1800"))
        for retry in (True, False):
            agents = [row for row in panes("-t", lead) if row[1]]
            # First agent takes a column beside the lead; later ones share that column.
            where = (["-v", "-t", max(agents, key=lambda r: int(r[2]))[0]] if agents
                     else ["-h", "-l", "40%", "-t", lead])
            try:
                # Several arguments make tmux exec the command directly, without a shell.
                pane = tmux("split-window", "-d", "-P", "-F", "#{pane_id}", *where, "--", sys.executable, "-I",
                            os.path.abspath(__file__), "view", path, lead, title, delay, idle)
                break
            except subprocess.CalledProcessError:
                if not retry:  # the chosen pane may have just closed; a second failure is real
                    raise
        tmux("set-option", "-p", "-t", pane, "@agent_id", agent_id)
        tmux("select-pane", "-t", pane, "-T", title)  # -d and -T cannot share one call
        tmux("select-pane", "-t", pane, "-d")  # view only
        tmux("set-option", "-w", "-t", lead, "pane-border-status", "top")
        tmux("set-option", "-t", lead, "mouse", "on")
        # Even out the agent column by height only; select-layout -E can also resize the lead.
        column = [row for row in panes("-t", lead) if row[1]]
        for row in column[:-1]:
            tmux("resize-pane", "-t", row[0], "-y", str(sum(int(r[2]) for r in column) // len(column)))
        configure_clipboard()


def safe_title(raw):
    # tmux expands #(command) in titles, so keep to a safe alphabet.
    return re.sub(r"[^A-Za-z0-9_.: -]", "", str(raw or ""))[:40] or "agent"


def _valid_agy_transcript(path):
    if not isinstance(path, str) or not path or path.startswith("//") or any(c in path for c in ("\x00", "\n", "\r")):
        return ""
    if not os.path.isabs(path) or ".." in path.split("/") or ".." in urllib.parse.unquote(path).split("/"):
        return ""
    norm = os.path.normpath(path)
    if not os.path.isabs(norm) or os.path.basename(norm) != "transcript.jsonl":
        return ""
    return norm


def extract_agy_target(event):
    if not isinstance(event, dict):
        return "", ""
    parent_id = str(event.get("conversationId") or event.get("conversation_id") or "")
    parent_path = _valid_agy_transcript(event.get("transcriptPath") or event.get("transcript_path") or "")
    result_keys = ("toolResult", "tool_result", "toolResponse", "tool_response", "result", "response")
    skip_top = {"transcriptPath", "transcript_path", "conversationId", "conversation_id",
                "rootConversationId", "root_conversation_id", "toolCall", "tool_call", *result_keys}
    found_path = ""
    found_id = ""

    def consider_path(raw):
        nonlocal found_path, found_id
        cand = _valid_agy_transcript(raw)
        if not cand or cand == parent_path:
            return
        if not found_path:
            found_path = cand
        if not found_id:
            m = BRAIN_UUID_RE.search(cand)
            if m and m.group(1) != parent_id:
                found_id = m.group(1)
            else:
                parent_dir = os.path.basename(os.path.dirname(cand))
                if UUID_RE.fullmatch(parent_dir) and parent_dir != parent_id:
                    found_id = parent_dir

    def walk(obj, depth=0):
        nonlocal found_id
        if depth > 16 or (found_path and found_id):
            return
        if isinstance(obj, str):
            for m in FILE_TRANSCRIPT_RE.finditer(obj):
                consider_path(urllib.parse.unquote(m.group(1)))
            for m in BRAIN_TRANSCRIPT_RE.finditer(obj):
                consider_path(m.group(1))
            for m in ABS_TRANSCRIPT_RE.finditer(obj):
                consider_path(m.group(1))
            if not (found_path and found_id) and obj.startswith("{") and obj.endswith("}"):
                try:
                    parsed = json.loads(obj)
                    if isinstance(parsed, dict):
                        walk(parsed, depth + 1)
                except ValueError:
                    pass
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if depth == 0 and k in skip_top:
                    continue
                if k in ("transcriptPath", "transcript_path") and isinstance(v, str):
                    consider_path(v)
                elif k in ("conversationId", "conversation_id", "agentId", "agent_id") and isinstance(v, str):
                    if UUID_RE.fullmatch(v) and v != parent_id and not found_id:
                        found_id = v
                else:
                    walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, depth + 1)

    for rk in result_keys:
        if rk in event:
            walk(event[rk], 1)
    walk(event, 0)
    if not found_path and found_id and parent_path:
        m = BRAIN_UUID_RE.search(parent_path)
        if m:
            brain_root = parent_path[:m.start()] + "/brain"
            consider_path(os.path.join(brain_root, found_id, "transcript.jsonl"))
    if not found_path or not found_id:
        return "", ""
    if not (UUID_RE.fullmatch(found_id) and AGENT_ID.fullmatch(found_id)):
        return "", ""
    return found_path, found_id


def agy_title(event):
    if not isinstance(event, dict):
        return "agent"
    tool_call = event.get("toolCall") or event.get("tool_call") or {}
    args = tool_call.get("args") or tool_call.get("arguments") or {} if isinstance(tool_call, dict) else {}
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            args = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        return "agent"
    role = _unwrap_arg(args.get("Role") or args.get("role") or "").strip()
    kind = _unwrap_arg(args.get("TypeName") or args.get("typeName") or args.get("type_name") or "").strip()
    return safe_title(role or kind)


def stop_pane(path, agent_id, lead, title="agent"):
    offset = os.path.getsize(path) if os.path.exists(path) else 0
    pane = find_pane(agent_id)
    if pane:
        try:
            current = tmux("display", "-p", "-t", pane, "#{pane_title}")
        except subprocess.CalledProcessError:
            current = ""
        preserved = re.sub(r"[^A-Za-z0-9_.: -]", "", current)[:40]
        watch_title = preserved or safe_title(title)
        tmux("set-option", "-p", "-t", pane, "@agent_stop", str(time.time_ns()))
        subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "watch", path, str(offset),
                          agent_id, lead, watch_title], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def hook():
    lead = os.environ.get("TMUX_PANE", "")
    if not os.environ.get("TMUX") or not re.fullmatch(r"%\d+", lead):
        return
    event = json.load(sys.stdin)
    agent_id = event["agent_id"]
    if not AGENT_ID.fullmatch(agent_id):
        return
    name = f"agent-{agent_id}.jsonl"
    title = safe_title(event.get("agent_type"))
    # SubagentStart has no agent_transcript_path: <project>/<session>.jsonl -> <project>/<session>/subagents/
    path = event.get("agent_transcript_path") or os.path.join(
        event["transcript_path"].removesuffix(".jsonl"), "subagents", name)
    if not os.path.isabs(path) or os.path.basename(path) != name:
        return
    if event["hook_event_name"] == "SubagentStart":
        open_pane(path, agent_id, lead, title)
    elif event["hook_event_name"] == "SubagentStop":
        stop_pane(path, agent_id, lead, title)


def agy_hook(action="", *_):
    try:
        lead = os.environ.get("TMUX_PANE", "")
        if not os.environ.get("TMUX") or not re.fullmatch(r"%\d+", lead):
            return
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return
        kind = action or ("start" if ("toolCall" in event or "tool_call" in event)
                          else "stop" if ("conversationId" in event or "conversation_id" in event)
                          else "")
        if kind == "start":
            path, agent_id = extract_agy_target(event)
            if not path or not agent_id:
                return
            open_pane(path, agent_id, lead, agy_title(event))
        elif kind == "stop":
            agent_id = str(event.get("conversationId") or event.get("conversation_id") or "")
            root_id = str(event.get("rootConversationId") or event.get("root_conversation_id") or "")
            if not agent_id or (root_id and agent_id == root_id) or not AGENT_ID.fullmatch(agent_id):
                return
            path = _valid_agy_transcript(event.get("transcriptPath") or event.get("transcript_path") or "")
            if not path:
                return
            stop_pane(path, agent_id, lead, "agent")
    except Exception:
        pass
    finally:
        print("{}", flush=True)


def new_lines(path, offset, max_bytes=1024 * 1024):
    """Complete lines appended since offset, and the new offset."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return [], offset
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return [], offset
        f = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return [], offset
    try:
        with f:
            f.seek(offset)
            data = f.read(max_bytes)
    except OSError:
        return [], offset
    data = data[:data.rfind(b"\n") + 1]
    return data.decode("utf-8", "replace").splitlines(), offset + len(data)


def alive(pane):
    """Raises, and so ends the caller, when the tmux server is gone."""
    return pane in tmux("list-panes", "-a", "-F", "#{pane_id}").split()


def watch(path, offset, agent_id, lead, title):
    offset = int(offset)
    end = time.time() + WATCH_SECONDS
    while time.time() < end and os.path.exists(path) and alive(lead):
        lines, offset = new_lines(path, offset)
        if any(is_block(parse(line)) for line in lines):
            open_pane(path, agent_id, lead, title)
            return
        time.sleep(0.3)


def view(path, lead, title, delay, idle):
    me = os.environ.get("TMUX_PANE", "")
    if not re.fullmatch(r"%\d+", me):
        return
    sys.stdout.reconfigure(errors="replace", line_buffering=True)
    print(f"[{clean(title)}] watching")
    offset, started, stop, deadline, ended = 0, time.time(), "", None, None
    while alive(lead):
        lines, offset = new_lines(path, offset)
        was_ended = ended
        for line in lines:
            for text in render(line):
                print(text)
            entry = parse(line)
            if is_end(entry):
                ended = time.time() + float(delay)
            elif entry.get("type") in ("user", "assistant", "PLANNER_RESPONSE"):
                ended = None
        if ended and not was_ended:
            revived = tmux("display", "-p", "-t", me, "#{@agent_revived}")
            print(f"--- stopped early, closing in {float(delay):g}s ---")
        # Unread lines are handled by the next pass, which cancels the close if they are activity.
        if ended and time.time() >= ended and not new_lines(path, offset)[0]:
            # Like the stop below: checked and killed inside the tmux server.
            tmux("if-shell", "-F", "-t", me, f"#{{==:#{{@agent_revived}},{revived}}}", f"kill-pane -t {me}")
            ended = None  # still here, so the agent was revived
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
        {"hook": hook, "agy-hook": agy_hook, "view": view, "watch": watch}[sys.argv[1]](*sys.argv[2:])
    except Exception:
        pass  # a viewer problem must never block or fail Claude
    sys.exit(0)
