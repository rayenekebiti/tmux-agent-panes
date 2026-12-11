import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SCRIPT = HERE / "agent_panes.py"
INSTALL = HERE / "install.py"
DELAY = 2.0


def wait_for(check, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def entry(kind, content, **extra):
    return {"type": kind, "message": {"content": content}, **extra}


BLOCK = entry("user", "Stop hook feedback:\nrun the tests", isMeta=True)


class TmuxCase(unittest.TestCase):
    """Every test gets its own tmux server on a private socket."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-panes-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.socket = "agent-panes-test-" + uuid.uuid4().hex[:10]
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        self.tmux("-f", "/dev/null", "new-session", "-d", "-x", "200", "-y", "50", "sleep", "600")
        self.addCleanup(self.tmux, "kill-server")
        path, self.lead = self.tmux("display", "-p", "#{socket_path}\n#{pane_id}").split("\n")
        self.env.update(TMUX=f"{path},1,0", TMUX_PANE=self.lead, TMPDIR=str(self.tmp),
                        AGENT_PANES_DELAY=str(DELAY), AGENT_PANES_IDLE="60")
        self.session = self.tmp / "sess.jsonl"

    def tmux(self, *args):
        return subprocess.run(["tmux", "-L", self.socket, *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def transcript(self, agent_id):
        return self.tmp / "sess" / "subagents" / f"agent-{agent_id}.jsonl"

    def append(self, agent_id, *entries):
        path = self.transcript(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def payload(self, event, agent_id, agent_type="feature-builder"):
        data = {"hook_event_name": event, "session_id": "sess", "transcript_path": str(self.session),
                "cwd": str(self.tmp), "agent_id": agent_id, "agent_type": agent_type}
        if event == "SubagentStop":
            data["agent_transcript_path"] = str(self.transcript(agent_id))
        return json.dumps(data)

    def popen(self, stdin, env=None):
        p = subprocess.Popen([sys.executable, "-I", str(SCRIPT), "hook"], env=env or self.env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p.stdin.write(stdin)
        p.stdin.close()
        p.stdin = None
        return p

    def finish(self, p):
        out, err = p.communicate(timeout=5)  # also proves no child keeps the hook's pipes open
        self.assertEqual((p.returncode, out, err), (0, "", ""))

    def hook(self, event, agent_id, agent_type="feature-builder"):
        self.finish(self.popen(self.payload(event, agent_id, agent_type)))

    def panes(self):
        """{agent_id: pane_id} for agent panes."""
        rows = self.tmux("list-panes", "-a", "-F", "#{@agent_id} #{pane_id}").split("\n")
        return dict(r.split(" ") for r in rows if not r.startswith(" ") and " " in r)

    def screen(self, agent_id):
        pane = self.panes().get(agent_id)
        return self.tmux("capture-pane", "-p", "-J", "-t", pane) if pane else ""

    def display(self, pane, fmt):
        return self.tmux("display", "-p", "-t", pane, fmt)

    def test_start_opens_titled_view_only_pane_without_stealing_focus(self):
        self.hook("SubagentStart", "a1")
        pane = self.panes()["a1"]
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        self.assertEqual(self.display(pane, "#{pane_title}"), "feature-builder")
        self.assertEqual(self.display(pane, "#{pane_input_off}"), "1")
        self.assertEqual(self.tmux("show-options", "-v", "-t", self.lead, "mouse"), "on")
        self.assertGreaterEqual(int(self.display(self.lead, "#{pane_width}")), 110)
        # the transcript does not exist at SubagentStart and appears later
        self.append("a1", entry("assistant", [{"type": "text", "text": "hello from agent"},
                                              {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}}]))
        self.assertTrue(wait_for(lambda: "hello from agent" in self.screen("a1")), self.screen("a1"))
        self.assertIn("> Bash: ls -la", self.screen("a1"))

    def test_stop_closes_pane_after_the_delay(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        began = time.time()
        self.hook("SubagentStop", "a1")
        self.assertLess(time.time() - began, DELAY)
        self.assertTrue(wait_for(lambda: "finished" in self.screen("a1")))
        self.assertTrue(wait_for(lambda: "a1" not in self.panes()))
        self.assertGreaterEqual(time.time() - began, DELAY)

    def test_blocked_stop_keeps_the_pane_until_the_real_finish(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        self.hook("SubagentStop", "a1")
        pane = self.panes()["a1"]
        self.append("a1", BLOCK)
        time.sleep(DELAY + 1)
        self.assertEqual(self.panes(), {"a1": pane})
        self.hook("SubagentStop", "a1")
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_block_arriving_after_the_pane_closed_reopens_it(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        self.hook("SubagentStop", "a1")
        self.assertTrue(wait_for(lambda: not self.panes()))
        self.append("a1", BLOCK)
        self.assertTrue(wait_for(lambda: "a1" in self.panes()))
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        time.sleep(DELAY + 1)
        self.assertIn("a1", self.panes())
        self.hook("SubagentStop", "a1")
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_parallel_agents_of_one_type_get_their_own_panes(self):
        procs = [self.popen(self.payload("SubagentStart", a)) for a in ("a1", "a2", "a3")]
        for p in procs:
            self.finish(p)
        self.assertEqual(sorted(self.panes()), ["a1", "a2", "a3"])
        self.assertGreaterEqual(int(self.display(self.lead, "#{pane_width}")), 110)
        self.assertEqual(self.display(self.lead, "#{pane_height}"), "49")  # full height under the title
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        heights = [int(self.display(p, "#{pane_height}")) for p in self.panes().values()]
        self.assertLessEqual(max(heights) - min(heights), 2, heights)
        self.hook("SubagentStop", "a2")
        self.assertTrue(wait_for(lambda: sorted(self.panes()) == ["a1", "a3"]))

    def test_pane_does_not_linger_when_the_stop_event_is_missed(self):
        self.env["AGENT_PANES_IDLE"] = "1"
        self.hook("SubagentStart", "a1")
        self.assertIn("a1", self.panes())
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_outside_tmux_does_nothing(self):
        env = {k: v for k, v in self.env.items() if k != "TMUX_PANE"}
        self.finish(self.popen(self.payload("SubagentStart", "a1"), env))
        self.assertEqual(self.panes(), {})

    def test_bad_input_never_fails_or_opens_anything(self):
        for stdin in ("", "not json", "[]", "{}", self.payload("SubagentStart", "../../etc/x"),
                      self.payload("SubagentStart", "a;b"), self.payload("SubagentStart", 7)):
            self.finish(self.popen(stdin))
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}"), self.lead)

    def test_hostile_agent_type_is_not_executed_by_tmux(self):
        marker = self.tmp / "pwned"
        self.hook("SubagentStart", "a1", f"#(touch {marker});$(touch {marker})\x1b]0;x\x07")
        title = self.display(self.panes()["a1"], "#{pane_title}")
        self.assertNotIn("#", title)
        time.sleep(0.5)
        self.assertFalse(marker.exists())

    def _isolated_env(self, tools=(), **extra):
        fake_bin = self.tmp / f"bin-{uuid.uuid4().hex[:6]}"
        fake_bin.mkdir()
        tmux_path = shutil.which("tmux")
        os.symlink(tmux_path, fake_bin / "tmux")
        for tool in tools:
            script = fake_bin / tool
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
        env = {k: v for k, v in self.env.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env["PATH"] = str(fake_bin)
        env.update(extra)
        return env

    def test_open_pane_configures_clipboard_when_unset(self):
        self.assertEqual(self.tmux("show-options", "-s", "-v", "copy-command"), "")
        self.tmux("set-option", "-s", "set-clipboard", "off")
        env = self._isolated_env(tools=("wl-copy",), WAYLAND_DISPLAY="wayland-0")
        self.finish(self.popen(self.payload("SubagentStart", "a1"), env=env))
        self.assertEqual(self.tmux("show-options", "-s", "-v", "set-clipboard"), "off")
        self.assertEqual(self.tmux("show-options", "-s", "-v", "copy-command"), "wl-copy")

    def test_open_pane_preserves_existing_copy_command(self):
        self.tmux("set-option", "-s", "copy-command", "custom-copy --flag")
        env = self._isolated_env(tools=("wl-copy",), WAYLAND_DISPLAY="wayland-0")
        self.finish(self.popen(self.payload("SubagentStart", "a1"), env=env))
        self.assertEqual(self.tmux("show-options", "-s", "-v", "copy-command"), "custom-copy --flag")

    def test_open_pane_handles_missing_clipboard_tool(self):
        env = self._isolated_env()
        self.finish(self.popen(self.payload("SubagentStart", "a1"), env=env))
        self.assertIn("a1", self.panes())
        self.assertEqual(self.tmux("show-options", "-s", "-v", "copy-command"), "")


class RenderCase(unittest.TestCase):
    def test_strips_escape_sequences_and_control_characters(self):
        from agent_panes import clean
        dirty = "a\x1b[31mred\x1b[0m\x1b]52;c;ZXZpbA==\x07b\x1bPq\x1b\\c\x9b2Jd\r\x00\x08‮e\n\tf"
        self.assertEqual(clean(dirty), "aredbcde\n f")

    def test_renders_readable_lines_only(self):
        from agent_panes import render
        line = json.dumps(entry("assistant", [
            {"type": "thinking", "thinking": "secret"},
            {"type": "text", "text": "hi\x1b[2J"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/a/b\nc" + "x" * 500}}]))
        text, tool = render(line)
        self.assertEqual(text, "hi")
        self.assertTrue(tool.startswith("> Read: /a/b c"), tool)
        self.assertLess(len(tool), 200)
        self.assertEqual(render(json.dumps(entry("user", [{"type": "tool_result", "content": "x"}]))), [])
        self.assertEqual(render("{broken"), [])
        self.assertEqual(render("[1]"), [])

    def test_redacts_secrets_in_clean(self):
        from agent_panes import clean
        self.assertEqual(clean("Authorization: Bearer supersecret123"), "Authorization: Bearer [redacted]")
        self.assertEqual(clean('api_key="my_secret_key"'), "api_key=[redacted]")
        self.assertEqual(clean("password=hunter2 --token tok123"), "password=[redacted] --token [redacted]")
        self.assertEqual(clean("ghp_" + "abcdef1234567890"), "[redacted]")
        self.assertEqual(clean("AKIA" + "IOSFODNN7EXAMPLE"), "[redacted]")
        self.assertEqual(clean("sk_" + "live_9876543210"), "[redacted]")
        # escape sequences cannot split a secret key
        self.assertEqual(clean("api_\x1b[31mkey=topsecret"), "api_key=[redacted]")
        # plain numeric counters like max_tokens are not redacted
        self.assertEqual(clean("max_tokens=4096"), "max_tokens=4096")

    def test_is_end_detects_api_error_and_interrupt(self):
        from agent_panes import is_end
        self.assertTrue(is_end({"type": "assistant", "isApiErrorMessage": True}))
        self.assertFalse(is_end({"type": "assistant", "isApiErrorMessage": False}))
        self.assertTrue(is_end(entry("user", "[Request interrupted by user]")))
        self.assertTrue(is_end(entry("user", [{"type": "text", "text": "[Request interrupted by user]"}])))
        self.assertFalse(is_end(entry("user", "normal message")))

    def test_seconds_falls_back_on_invalid_env(self):
        from unittest import mock
        from agent_panes import seconds
        for bad in ("abc", "-5", "nan", "inf", "-inf", ""):
            with mock.patch.dict(os.environ, {"AGENT_PANES_DELAY": bad, "AGENT_PANES_IDLE": bad}):
                self.assertEqual(seconds("AGENT_PANES_DELAY", "10"), 10.0, bad)
                self.assertEqual(seconds("AGENT_PANES_IDLE", "1800"), 1800.0, bad)
        with mock.patch.dict(os.environ, {"AGENT_PANES_DELAY": "0", "AGENT_PANES_IDLE": "42.5"}):
            self.assertEqual(seconds("AGENT_PANES_DELAY", "10"), 0.0)
            self.assertEqual(seconds("AGENT_PANES_IDLE", "1800"), 42.5)

    def test_lock_path_fallback_uses_cache_dir_not_claude(self):
        from unittest import mock
        from agent_panes import lock_path
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict(os.environ, {"HOME": home, "XDG_RUNTIME_DIR": "/nonexistent/runtime/dir"}):
                path = lock_path()
            self.assertEqual(path, os.path.join(home, ".cache", "tmux-agent-panes", "agent-panes.lock"))
            self.assertTrue(os.path.isdir(os.path.join(home, ".cache", "tmux-agent-panes")))
            self.assertFalse(os.path.exists(os.path.join(home, ".claude")))

    def test_unwrap_arg_decodes_json_strings_only(self):
        from agent_panes import _unwrap_arg
        self.assertEqual(_unwrap_arg('"ls -la"'), "ls -la")
        self.assertEqual(_unwrap_arg("plain text"), "plain text")
        self.assertEqual(_unwrap_arg("true"), "true")
        self.assertEqual(_unwrap_arg(42), "42")

    def test_renders_antigravity_planner_response_and_skips_noise(self):
        from agent_panes import render
        line = json.dumps({
            "type": "PLANNER_RESPONSE",
            "content": "Checking files with token=mysecret \x1b[31mdone\x1b[0m",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": '"ls -la --token supersecret"', "toolSummary": '"List"'}},
                {"name": "send_message", "args": {"Message": json.dumps("hello\nworld"), "Recipient": '"parent"'}},
            ],
        })
        self.assertEqual(render(line), [
            "Checking files with token=[redacted] done",
            "> run_command: ls -la --token [redacted]",
            "> send_message: hello world",
        ])
        # Also tolerate camelCase toolCalls
        camel = json.dumps({
            "type": "PLANNER_RESPONSE",
            "toolCalls": [{"name": "read_file", "args": {"Path": '"/tmp/foo.py"'}}],
        })
        self.assertEqual(render(camel), ["> read_file: /tmp/foo.py"])
        # Skip GENERIC tool results and normal SYSTEM_MESSAGE entries
        self.assertEqual(render(json.dumps({"type": "GENERIC", "content": "tool output"})), [])
        self.assertEqual(render(json.dumps({"type": "SYSTEM_MESSAGE", "content": "normal system note"})), [])

    def test_is_block_detects_antigravity_stop_hook_block(self):
        from agent_panes import is_block, render
        msg1 = {"type": "SYSTEM_MESSAGE", "content": "Header\nStop hook blocked termination: run tests"}
        msg2 = {"type": "SYSTEM_MESSAGE", "content": "Stop hook blocked termination: missing evidence"}
        normal = {"type": "SYSTEM_MESSAGE", "content": "Just a system message"}
        self.assertTrue(is_block(msg1))
        self.assertTrue(is_block(msg2))
        self.assertFalse(is_block(normal))
        self.assertEqual(render(json.dumps(msg1)), ["! stop blocked, still working"])
        self.assertEqual(render(json.dumps(msg2)), ["! stop blocked, still working"])
        self.assertFalse(is_block({"type": "error", "message": "rate limited"}))

    def test_extract_agy_target_variants_and_security(self):
        from agent_panes import extract_agy_target
        parent_id = "11111111-1111-1111-1111-111111111111"
        child_id = "22222222-2222-2222-2222-222222222222"
        parent_path = f"/home/u/.gemini/antigravity-cli/brain/{parent_id}/transcript.jsonl"
        child_path = f"/home/u/.gemini/antigravity-cli/brain/{child_id}/transcript.jsonl"

        # 1. file:// URL in toolResult
        ev1 = {"conversationId": parent_id, "transcriptPath": parent_path,
               "toolResult": f"Started subagent: file://{child_path}"}
        self.assertEqual(extract_agy_target(ev1), (child_path, child_id))

        # 2. plain /.../brain/<uuid>/.../transcript.jsonl path
        nested_path = f"/home/u/.gemini/antigravity-cli/brain/{child_id}/sub/transcript.jsonl"
        ev2 = {"conversationId": parent_id, "transcriptPath": parent_path,
               "toolResult": {"text": f"Transcript at {nested_path}"}}
        self.assertEqual(extract_agy_target(ev2), (nested_path, child_id))

        # 3. nested conversationId UUID derives child path from parent brain transcriptPath
        ev3 = {"conversationId": parent_id, "transcriptPath": parent_path,
               "toolResult": {"conversationId": child_id}}
        self.assertEqual(extract_agy_target(ev3), (child_path, child_id))

        # 4. skips parent transcriptPath and conversationId
        ev4 = {"conversationId": parent_id, "transcriptPath": parent_path, "toolResult": "ok"}
        self.assertEqual(extract_agy_target(ev4), ("", ""))

        # 5. rejects path traversal (raw and URL-encoded)
        bad_raw = f"/home/u/.gemini/antigravity-cli/brain/{child_id}/../../etc/transcript.jsonl"
        self.assertEqual(extract_agy_target({"toolResult": f"file://{bad_raw}"}), ("", ""))
        bad_enc = f"/home/u/.gemini/antigravity-cli/brain/{child_id}/%2e%2e/transcript.jsonl"
        self.assertEqual(extract_agy_target({"toolResult": f"file://{bad_enc}"}), ("", ""))

        # 6. rejects non-transcript.jsonl and relative paths
        self.assertEqual(extract_agy_target({"toolResult": "file:///etc/passwd"}), ("", ""))
        self.assertEqual(extract_agy_target({"toolResult": f"brain/{child_id}/transcript.jsonl"}), ("", ""))

    def test_extract_agy_target_rejects_traversal_and_non_transcript_filenames(self):
        from agent_panes import _valid_agy_transcript, extract_agy_target
        child_id = "22222222-2222-2222-2222-222222222222"
        base = f"/home/u/.gemini/antigravity-cli/brain/{child_id}"

        for bad in (
            f"{base}/%2E%2E/transcript.jsonl",
            f"{base}/../transcript.jsonl",
            f"{base}/other.jsonl",
            f"{base}/my_transcript.jsonl",
        ):
            self.assertEqual(_valid_agy_transcript(bad), "", bad)
            self.assertEqual(extract_agy_target({"toolResult": f"file://{bad}"}), ("", ""), bad)
            self.assertEqual(extract_agy_target({"toolResult": {"transcriptPath": bad}}), ("", ""), bad)

        for bad_structured in (
            f"relative/{child_id}/transcript.jsonl",
            f"{base}/transcript.jsonl.bak",
            f"{base}/transcript.jsonl\x00",
            f"{base}/transcript.jsonl\n",
            f"{base}/transcript.jsonl\r",
        ):
            self.assertEqual(_valid_agy_transcript(bad_structured), "", bad_structured)
            self.assertEqual(extract_agy_target({"toolResult": {"transcriptPath": bad_structured}}), ("", ""), bad_structured)
        self.assertEqual(extract_agy_target({"toolResult": f"relative/{child_id}/transcript.jsonl"}), ("", ""))

        self.assertEqual(extract_agy_target(None), ("", ""))
        self.assertEqual(extract_agy_target(["not", "a", "dict"]), ("", ""))

        # JSON-encoded string inside toolResult is parsed recursively
        good_path = f"{base}/transcript.jsonl"
        encoded = json.dumps({"transcriptPath": good_path})
        self.assertEqual(extract_agy_target({"toolResult": encoded}), (good_path, child_id))

        # Free-text .bak suffix and malformed file://relative/... are rejected
        self.assertEqual(extract_agy_target({"toolResult": f"file://{base}/transcript.jsonl.bak"}), ("", ""))
        self.assertEqual(extract_agy_target({"toolResult": f"see {base}/transcript.jsonl.bak"}), ("", ""))
        self.assertEqual(extract_agy_target({"toolResult": f"file://relative/{child_id}/transcript.jsonl"}), ("", ""))

    def test_extract_agy_target_ignores_tool_call_and_prioritizes_tool_result(self):
        from agent_panes import extract_agy_target
        parent_id = "11111111-1111-1111-1111-111111111111"
        decoy_id = "33333333-3333-3333-3333-333333333333"
        real_id = "22222222-2222-2222-2222-222222222222"
        parent_path = f"/home/u/.gemini/antigravity-cli/brain/{parent_id}/transcript.jsonl"
        decoy_path = f"/home/u/.gemini/antigravity-cli/brain/{decoy_id}/transcript.jsonl"
        real_path = f"/home/u/.gemini/antigravity-cli/brain/{real_id}/transcript.jsonl"

        # toolCall.args.Prompt decoy must be ignored; toolResult must win
        ev = {
            "conversationId": parent_id,
            "transcriptPath": parent_path,
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "Prompt": f"Inspect file://{decoy_path} and {decoy_id}",
                    "conversationId": decoy_id,
                },
            },
            "toolResult": f"Started: file://{real_path}",
        }
        self.assertEqual(extract_agy_target(ev), (real_path, real_id))

        # Only decoy in toolCall with no real target in toolResult -> empty
        ev_only_decoy = {
            "conversationId": parent_id,
            "transcriptPath": parent_path,
            "toolCall": {"args": {"Prompt": f"file://{decoy_path}", "conversationId": decoy_id}},
            "toolResult": "ok",
        }
        self.assertEqual(extract_agy_target(ev_only_decoy), ("", ""))

        # toolResult is prioritized over other top-level fields even when listed later
        ev_order = {
            "conversationId": parent_id,
            "transcriptPath": parent_path,
            "metadata": f"reference file://{decoy_path}",
            "toolResult": f"Started: file://{real_path}",
        }
        self.assertEqual(extract_agy_target(ev_order), (real_path, real_id))

    def test_new_lines_refuses_symlink(self):
        from agent_panes import new_lines
        with tempfile.TemporaryDirectory() as td:
            real = Path(td) / "real.jsonl"
            real.write_text('{"type": "PLANNER_RESPONSE", "content": "hi"}\n')
            link = Path(td) / "transcript.jsonl"
            link.symlink_to(real)
            self.assertEqual(new_lines(str(link), 0), ([], 0))

    def test_format_tool_handles_json_string_args_and_fallback(self):
        from agent_panes import render
        line = json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "run_command", "args": json.dumps({"CommandLine": "echo hi"})},
                {"name": "custom_tool", "args": {"alpha": 1}},
            ],
        })
        self.assertEqual(render(line), [
            "> run_command: echo hi",
            '> custom_tool: {"alpha": 1}',
        ])

    def test_agy_title_sanitizes_and_falls_back(self):
        from agent_panes import agy_title
        self.assertEqual(agy_title({"toolCall": {"args": {"Role": '"feature-builder"'}}}), "feature-builder")
        self.assertEqual(agy_title({"toolCall": {"args": {"TypeName": "code-reviewer"}}}), "code-reviewer")
        self.assertEqual(agy_title({"toolCall": {"args": {"Role": "#(evil);$(bad)"}}}), "evilbad")
        self.assertEqual(agy_title({"toolCall": {"args": {"Role": "a" * 60}}}), "a" * 40)
        self.assertEqual(agy_title({"toolCall": {"args": {}}}), "agent")
        self.assertEqual(agy_title({}), "agent")


class ClipboardCase(unittest.TestCase):
    def _detect(self, platform, env, available):
        from agent_panes import detect_clipboard_command

        with mock.patch("agent_panes.sys.platform", platform), \
             mock.patch.dict(os.environ, env, clear=True), \
             mock.patch("agent_panes.shutil.which", side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in available else None):
            return detect_clipboard_command()

    def test_detect_clipboard_command_macos(self):
        self.assertEqual(self._detect("darwin", {}, {"pbcopy"}), "pbcopy")
        self.assertIsNone(self._detect("darwin", {}, set()))

    def test_detect_clipboard_command_wayland(self):
        self.assertEqual(
            self._detect("linux", {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, {"wl-copy", "xclip", "xsel"}),
            "wl-copy",
        )

    def test_detect_clipboard_command_wayland_xwayland_fallback(self):
        self.assertEqual(
            self._detect("linux", {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, {"xclip", "xsel"}),
            "xclip -in -selection clipboard",
        )
        self.assertEqual(
            self._detect("linux", {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, {"xsel"}),
            "xsel --clipboard --input",
        )
        self.assertIsNone(
            self._detect("linux", {"WAYLAND_DISPLAY": "wayland-0"}, {"xclip", "xsel"}),
        )

    def test_detect_clipboard_command_x11(self):
        self.assertEqual(
            self._detect("linux", {"DISPLAY": ":0"}, {"xclip", "xsel"}),
            "xclip -in -selection clipboard",
        )
        self.assertEqual(
            self._detect("linux", {"DISPLAY": ":0"}, {"xsel"}),
            "xsel --clipboard --input",
        )
        self.assertIsNone(self._detect("linux", {"DISPLAY": ":0"}, set()))

    def test_detect_clipboard_command_no_display_or_tool(self):
        self.assertIsNone(self._detect("linux", {}, {"wl-copy", "xclip", "xsel", "pbcopy"}))
        self.assertIsNone(self._detect("linux", {"WAYLAND_DISPLAY": "", "DISPLAY": ""}, {"wl-copy", "xclip"}))

    def test_configure_clipboard_returns_early_when_show_options_fails(self):
        from agent_panes import configure_clipboard
        err = subprocess.CalledProcessError(1, "tmux")
        with mock.patch("agent_panes.tmux", side_effect=err) as tmux_mock, \
             mock.patch("agent_panes.detect_clipboard_command", return_value="wl-copy") as detect_mock:
            configure_clipboard()
        tmux_mock.assert_called_once_with("show-options", "-s", "-v", "copy-command")
        detect_mock.assert_not_called()

    def test_configure_clipboard_handles_set_option_failure(self):
        from agent_panes import configure_clipboard
        err = subprocess.CalledProcessError(1, "tmux")
        with mock.patch("agent_panes.tmux", side_effect=["", err]) as tmux_mock, \
             mock.patch("agent_panes.detect_clipboard_command", return_value="wl-copy"):
            configure_clipboard()
        self.assertEqual(tmux_mock.call_args_list, [
            mock.call("show-options", "-s", "-v", "copy-command"),
            mock.call("set-option", "-s", "copy-command", "wl-copy"),
        ])


class AgyTmuxCase(unittest.TestCase):
    """Integration tests for Antigravity agy-hook start/stop in a private tmux server."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-panes-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.socket = "agy-panes-test-" + uuid.uuid4().hex[:10]
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        self.tmux("-f", "/dev/null", "new-session", "-d", "-x", "200", "-y", "50", "sleep", "600")
        self.addCleanup(self.tmux, "kill-server")
        path, self.lead = self.tmux("display", "-p", "#{socket_path}\n#{pane_id}").split("\n")
        self.env.update(TMUX=f"{path},1,0", TMUX_PANE=self.lead, TMPDIR=str(self.tmp),
                        AGENT_PANES_DELAY=str(DELAY), AGENT_PANES_IDLE="60")
        self.root_id = str(uuid.uuid4())
        self.brain = self.tmp / "brain"

    def tmux(self, *args):
        return subprocess.run(["tmux", "-L", self.socket, *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def transcript(self, agent_id):
        return self.brain / agent_id / "transcript.jsonl"

    def append(self, agent_id, *entries):
        path = self.transcript(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def start_payload(self, agent_id, role="feature-builder", type_name=""):
        args = {}
        if role:
            args["Role"] = role
        if type_name:
            args["TypeName"] = type_name
        return json.dumps({
            "conversationId": self.root_id,
            "rootConversationId": self.root_id,
            "transcriptPath": str(self.transcript(self.root_id)),
            "toolCall": {"name": "invoke_subagent", "args": args},
            "toolResult": f"Subagent started: file://{self.transcript(agent_id)}",
        })

    def stop_payload(self, agent_id, root_id=None):
        return json.dumps({
            "conversationId": agent_id,
            "rootConversationId": root_id if root_id is not None else self.root_id,
            "transcriptPath": str(self.transcript(agent_id)),
        })

    def popen(self, action, stdin, env=None):
        cmd = [sys.executable, "-I", str(SCRIPT), "agy-hook"]
        if action:
            cmd.append(action)
        p = subprocess.Popen(cmd, env=env or self.env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p.stdin.write(stdin)
        p.stdin.close()
        p.stdin = None
        return p

    def finish(self, p):
        out, err = p.communicate(timeout=5)
        self.assertEqual((p.returncode, out.strip(), err), (0, "{}", ""))

    def agy(self, action, stdin, env=None):
        self.finish(self.popen(action, stdin, env=env))

    def panes(self):
        rows = self.tmux("list-panes", "-a", "-F", "#{@agent_id} #{pane_id}").split("\n")
        return dict(r.split(" ") for r in rows if not r.startswith(" ") and " " in r)

    def screen(self, agent_id):
        pane = self.panes().get(agent_id)
        return self.tmux("capture-pane", "-p", "-J", "-t", pane) if pane else ""

    def display(self, pane, fmt):
        return self.tmux("display", "-p", "-t", pane, fmt)

    def test_start_opens_view_only_titled_pane_and_renders_planner_response(self):
        aid = str(uuid.uuid4())
        self.agy("start", self.start_payload(aid, role="feature-builder"))
        pane = self.panes()[aid]
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        self.assertEqual(self.display(pane, "#{pane_title}"), "feature-builder")
        self.assertEqual(self.display(pane, "#{pane_input_off}"), "1")
        self.assertEqual(self.tmux("show-options", "-v", "-t", self.lead, "mouse"), "on")
        self.assertGreaterEqual(int(self.display(self.lead, "#{pane_width}")), 110)
        self.append(aid, {
            "type": "PLANNER_RESPONSE",
            "content": "hello from agy",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"echo ok"'}}],
        })
        self.assertTrue(wait_for(lambda: "hello from agy" in self.screen(aid)), self.screen(aid))
        self.assertIn("> run_command: echo ok", self.screen(aid))

    def test_parallel_starts_stack_vertically_with_equalized_heights(self):
        ids = [str(uuid.uuid4()) for _ in range(3)]
        procs = [self.popen("start", self.start_payload(aid, role=f"worker-{i}")) for i, aid in enumerate(ids)]
        for p in procs:
            self.finish(p)
        self.assertEqual(sorted(self.panes()), sorted(ids))
        self.assertGreaterEqual(int(self.display(self.lead, "#{pane_width}")), 110)
        self.assertEqual(self.display(self.lead, "#{pane_height}"), "49")
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        heights = [int(self.display(p, "#{pane_height}")) for p in self.panes().values()]
        self.assertLessEqual(max(heights) - min(heights), 2, heights)

    def test_hostile_role_and_type_name_sanitized(self):
        marker = self.tmp / "pwned"
        aid = str(uuid.uuid4())
        hostile = f"#(touch {marker});$(touch {marker})\x1b]0;x\x07"
        self.agy("start", self.start_payload(aid, role="", type_name=hostile))
        title = self.display(self.panes()[aid], "#{pane_title}")
        self.assertNotIn("#", title)
        time.sleep(0.5)
        self.assertFalse(marker.exists())

    def test_stop_delayed_close_and_blocked_stop_preserves_title_on_reopen(self):
        aid = str(uuid.uuid4())
        self.agy("start", self.start_payload(aid, role="security-reviewer"))
        self.append(aid, {"type": "PLANNER_RESPONSE", "content": "working"})
        began = time.time()
        self.agy("stop", self.stop_payload(aid))
        self.assertLess(time.time() - began, DELAY)
        self.assertTrue(wait_for(lambda: not self.panes()))
        self.assertGreaterEqual(time.time() - began, DELAY)
        # Blocked stop after pane closed reopens it with preserved original title
        self.append(aid, {"type": "SYSTEM_MESSAGE", "content": "Hook:\nStop hook blocked termination: fix lint"})
        self.assertTrue(wait_for(lambda: aid in self.panes()))
        pane = self.panes()[aid]
        self.assertEqual(self.display(pane, "#{pane_title}"), "security-reviewer")
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        # Blocked stop while pane is open keeps it open
        self.agy("stop", self.stop_payload(aid))
        self.append(aid, {"type": "SYSTEM_MESSAGE", "content": "Stop hook blocked termination: still failing"})
        time.sleep(DELAY + 1)
        self.assertEqual(self.panes(), {aid: pane})
        # Final real stop closes it
        self.agy("stop", self.stop_payload(aid))
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_stop_ignores_main_conversation(self):
        aid = str(uuid.uuid4())
        self.agy("start", self.start_payload(aid, role="builder"))
        # Main conversation stop has conversationId == rootConversationId
        self.agy("stop", self.stop_payload(self.root_id, root_id=self.root_id))
        time.sleep(DELAY + 0.5)
        self.assertIn(aid, self.panes())

    def test_stop_with_malformed_transcript_path_leaves_pane_open(self):
        aid = str(uuid.uuid4())
        self.agy("start", self.start_payload(aid, role="builder"))
        pane = self.panes()[aid]
        bad_paths = (
            "",
            f"brain/{aid}/transcript.jsonl",
            f"{self.brain}/{aid}/../{aid}/transcript.jsonl",
            f"{self.brain}/{aid}/%2e%2e/transcript.jsonl",
            f"{self.brain}/{aid}/other.jsonl",
            f"{self.brain}/{aid}/transcript.jsonl\x00",
        )
        for bad in bad_paths:
            payload = json.dumps({
                "conversationId": aid,
                "rootConversationId": self.root_id,
                "transcriptPath": bad,
            })
            self.agy("stop", payload)
        self.assertEqual(self.display(pane, "#{@agent_stop}"), "")
        self.assertEqual(self.panes(), {aid: pane})

    def test_outside_tmux_and_bad_input_return_empty_json_exit_0(self):
        env_no_tmux = {k: v for k, v in self.env.items() if k not in ("TMUX", "TMUX_PANE")}
        self.agy("start", self.start_payload(str(uuid.uuid4())), env=env_no_tmux)
        for stdin in ("", "not json", "[]", "{}", '{"toolResult": "file:///etc/passwd"}'):
            self.agy("start", stdin)
            self.agy("stop", stdin)
        self.assertEqual(self.panes(), {})


class InstallCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-panes-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.settings = self.tmp / "settings.json"
        self.dest = self.tmp / "hooks dir"
        self.plugin_dir = self.tmp / "tmux-subagent-panes"
        self.original = {"model": "x", "hooks": {
            "SubagentStop": [{"matcher": "^a$", "hooks": [{"type": "command", "command": "gate", "timeout": 60}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "loop"}]}]}}
        self.settings.write_text(json.dumps(self.original))

    def run_install(self, *args, env=None):
        return subprocess.run([sys.executable, "-I", str(INSTALL), *args], env=env, capture_output=True, text=True)

    def install(self, *args):
        return self.run_install("--settings", str(self.settings), "--dest", str(self.dest), *args)

    def backups(self):
        return list(self.tmp.glob("settings.json.bak-*"))

    def test_install_preserves_hooks_backs_up_and_is_idempotent(self):
        self.assertEqual(self.install().returncode, 0)
        first = self.settings.read_text()
        hooks = json.loads(first)["hooks"]
        command = f"python3 -I '{self.dest / 'agent_panes.py'}' hook"
        ours = {"hooks": [{"type": "command", "command": command, "timeout": 10}]}
        self.assertEqual(hooks["SubagentStart"], [ours])
        self.assertEqual(hooks["SubagentStop"], self.original["hooks"]["SubagentStop"] + [ours])
        self.assertEqual(hooks["Stop"], self.original["hooks"]["Stop"])
        self.assertEqual((self.dest / "agent_panes.py").read_bytes(), SCRIPT.read_bytes())
        self.assertEqual([json.loads(b.read_text()) for b in self.backups()], [self.original])
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.settings.read_text(), first)
        self.assertEqual(len(self.backups()), 1)

    def test_uninstall_restores_the_original_hooks(self):
        self.install()
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(json.loads(self.settings.read_text()), self.original)
        self.assertFalse((self.dest / "agent_panes.py").exists())
        self.assertEqual(self.install("--uninstall").returncode, 0)

    def test_invalid_settings_are_left_alone(self):
        self.settings.write_text("{oops")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.settings.read_text(), "{oops")
        self.assertFalse(self.dest.exists())

    def test_agy_install_creates_plugin_hooks_and_executable_script(self):
        res = self.run_install("--target", "agy", "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        plugin = json.loads((self.plugin_dir / "plugin.json").read_text())
        self.assertEqual(plugin["name"], "tmux-subagent-panes")
        self.assertEqual(plugin["version"], "2.0.0")
        hooks = json.loads((self.plugin_dir / "hooks.json").read_text())["tmux-subagent-panes"]
        self.assertEqual(hooks["PostToolUse"], [{
            "matcher": "invoke_subagent",
            "hooks": [{
                "type": "command",
                "command": "python3 -I ./hooks/agent_panes.py agy-hook start",
                "timeout": 10,
            }],
        }])
        self.assertEqual(hooks["Stop"], [{
            "hooks": [{
                "type": "command",
                "command": "python3 -I ./hooks/agent_panes.py agy-hook stop",
                "timeout": 10,
            }],
        }])
        script = self.plugin_dir / "hooks" / "agent_panes.py"
        self.assertEqual(script.read_bytes(), SCRIPT.read_bytes())
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
        self.assertEqual(self.backups(), [])

    def test_agy_install_removes_legacy_script(self):
        legacy = self.plugin_dir / "hooks" / "agy_tmux_pane.py"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("# legacy\n")
        res = self.run_install("--target", "agy", "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(legacy.exists())
        self.assertTrue((self.plugin_dir / "hooks" / "agent_panes.py").exists())

    def test_agy_install_is_idempotent(self):
        first_res = self.run_install("--target", "agy", "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(first_res.returncode, 0, first_res.stderr)
        plugin_first = (self.plugin_dir / "plugin.json").read_text()
        hooks_first = (self.plugin_dir / "hooks.json").read_text()
        script = self.plugin_dir / "hooks" / "agent_panes.py"
        script_first = script.read_bytes()

        second_res = self.run_install("--target", "agy", "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(second_res.returncode, 0, second_res.stderr)
        self.assertEqual((self.plugin_dir / "plugin.json").read_text(), plugin_first)
        self.assertEqual((self.plugin_dir / "hooks.json").read_text(), hooks_first)
        self.assertEqual(script.read_bytes(), script_first)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
        self.assertEqual(json.loads(plugin_first)["version"], "2.0.0")
        self.assertIn("tmux-subagent-panes", json.loads(hooks_first))

    def test_agy_uninstall_removes_files_and_empty_dirs(self):
        self.assertEqual(self.run_install("--target", "agy", "--plugin-dir", str(self.plugin_dir)).returncode, 0)
        res = self.run_install("--uninstall", "--target", "agy", "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.plugin_dir / "hooks" / "agent_panes.py").exists())
        self.assertFalse((self.plugin_dir / "hooks.json").exists())
        self.assertFalse((self.plugin_dir / "plugin.json").exists())
        self.assertFalse((self.plugin_dir / "hooks").exists())
        self.assertFalse(self.plugin_dir.exists())
        # Second uninstall is a clean no-op
        self.assertEqual(self.run_install("--uninstall", "--target", "agy", "--plugin-dir", str(self.plugin_dir)).returncode, 0)
        # Non-empty plugin dir preserves unrelated files
        self.assertEqual(self.run_install("--target", "agy", "--plugin-dir", str(self.plugin_dir)).returncode, 0)
        extra = self.plugin_dir / "README.local"
        extra.write_text("keep")
        self.assertEqual(self.run_install("--uninstall", "--target", "agy", "--plugin-dir", str(self.plugin_dir)).returncode, 0)
        self.assertTrue(extra.exists())
        self.assertFalse((self.plugin_dir / "plugin.json").exists())

    def test_all_target_installs_and_uninstalls_both_claude_and_agy(self):
        res = self.run_install("--target", "all", "--settings", str(self.settings),
                               "--dest", str(self.dest), "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.dest / "agent_panes.py").exists())
        self.assertIn("SubagentStart", json.loads(self.settings.read_text())["hooks"])
        self.assertTrue((self.plugin_dir / "plugin.json").exists())
        self.assertTrue((self.plugin_dir / "hooks.json").exists())
        self.assertEqual(stat.S_IMODE((self.plugin_dir / "hooks" / "agent_panes.py").stat().st_mode), 0o755)

        unres = self.run_install("--uninstall", "--target", "all", "--settings", str(self.settings),
                                 "--dest", str(self.dest), "--plugin-dir", str(self.plugin_dir))
        self.assertEqual(unres.returncode, 0, unres.stderr)
        self.assertEqual(json.loads(self.settings.read_text()), self.original)
        self.assertFalse((self.dest / "agent_panes.py").exists())
        self.assertFalse(self.plugin_dir.exists())

    def test_default_install_without_flags_installs_both_and_plugin_dir_alone_scopes_to_agy(self):
        fake_home = self.tmp / "fake_home"
        fake_home.mkdir()
        env = {**os.environ, "HOME": str(fake_home)}

        # Default with no --target and no path flags installs both Claude and Antigravity
        res = self.run_install(env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        claude_settings = fake_home / ".claude" / "settings.json"
        claude_script = fake_home / ".claude" / "hooks" / "team" / "agent_panes.py"
        agy_plugin = fake_home / ".gemini" / "config" / "plugins" / "tmux-subagent-panes"
        self.assertTrue(claude_settings.exists())
        self.assertIn("SubagentStart", json.loads(claude_settings.read_text())["hooks"])
        self.assertTrue(claude_script.exists())
        self.assertTrue((agy_plugin / "plugin.json").exists())
        self.assertTrue((agy_plugin / "hooks.json").exists())
        self.assertTrue((agy_plugin / "hooks" / "agent_panes.py").exists())

        # --plugin-dir alone without --target scopes to Antigravity only
        fake_home2 = self.tmp / "fake_home2"
        fake_home2.mkdir()
        env2 = {**os.environ, "HOME": str(fake_home2)}
        custom_plugin = self.tmp / "custom-plugin"
        res2 = self.run_install("--plugin-dir", str(custom_plugin), env=env2)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertTrue((custom_plugin / "plugin.json").exists())
        self.assertTrue((custom_plugin / "hooks.json").exists())
        self.assertFalse((fake_home2 / ".claude").exists())


if __name__ == "__main__":
    unittest.main()
