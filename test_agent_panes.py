import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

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


class InstallCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-panes-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.settings = self.tmp / "settings.json"
        self.dest = self.tmp / "hooks dir"
        self.original = {"model": "x", "hooks": {
            "SubagentStop": [{"matcher": "^a$", "hooks": [{"type": "command", "command": "gate", "timeout": 60}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "loop"}]}]}}
        self.settings.write_text(json.dumps(self.original))

    def install(self, *args):
        return subprocess.run([sys.executable, "-I", str(INSTALL), "--settings", str(self.settings),
                               "--dest", str(self.dest), *args], capture_output=True, text=True)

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


if __name__ == "__main__":
    unittest.main()
