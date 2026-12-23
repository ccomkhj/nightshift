"""Tests for the sandbox runner. They run the real loop (no Docker needed) with
small scripted agents, so they cover the same code that runs overnight."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ns_runner", str(REPO / "nightshift" / "sandbox" / "runner.py"))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class LoopCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root, self.ws = base / "root", base / "ws"
        self.root.mkdir()
        self.ws.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        self._old = (runner.ROOT, runner.WS, os.environ.get("HOME"))
        runner.ROOT, runner.WS = self.root, self.ws
        os.environ["HOME"] = str(self.home)

    def tearDown(self):
        runner.ROOT, runner.WS = self._old[0], self._old[1]
        os.environ["HOME"] = self._old[2] or ""
        self.tmp.cleanup()

    def agent(self, body):
        path = self.root / "agent.py"
        path.write_text("import os, sys, json, pathlib\nprompt = sys.stdin.read()\n"
                        "mode = os.environ['NIGHTSHIFT_MODE']\nn = int(os.environ.get('NIGHTSHIFT_SESSION', 0))\n"
                        + textwrap.dedent(body))
        return "%s %s" % (sys.executable, path)

    def shift(self, agent_cmd, **spec):
        base = {"id": "t1", "goal": "Do the thing", "checks": [], "criteria": [], "budget_seconds": 120,
                "agent": {"kind": "custom", "cmd": agent_cmd}, "retry_backoff": 0, "no_summary": True}
        base.update(spec)
        (self.root / "spec.json").write_text(json.dumps(base))
        with contextlib.redirect_stdout(io.StringIO()):
            r = runner.Runner()
            r.setup()
            status, reason = r.loop()
            r.finalize(status, reason)
        return json.loads((self.root / "state.json").read_text())

    def test_succeeds_when_checks_pass(self):
        cmd = self.agent("""
            pathlib.Path('out%d.txt' % n).write_text('x')
            if n == 2: pathlib.Path('done').write_text('1')
            pathlib.Path(os.environ['NIGHTSHIFT_SUMMARY_FILE']).write_text('did step %d' % n)
        """)
        st = self.shift(cmd, checks=[{"name": "c", "cmd": "test -f done"}])
        self.assertEqual(st["status"], "succeeded")
        self.assertEqual(st["iteration"], 2)
        self.assertFalse(st["baseline"][0]["passed"])
        self.assertTrue(st["checks"][0]["passed"])
        self.assertEqual(st["iterations"][0]["headline"], "did step 1")
        self.assertEqual(st["diff"]["files"], 3)
        report = (self.root / "report.html").read_text()
        self.assertIn("Goal achieved", report)
        self.assertIn("did step 2", report)
        log = subprocess.run(["git", "-C", str(self.ws), "log", "--oneline"], stdout=subprocess.PIPE).stdout.decode()
        self.assertIn("nightshift: session 2", log)

    def test_already_passing_needs_no_work(self):
        st = self.shift(self.agent("raise SystemExit(1)"), checks=[{"name": "c", "cmd": "true"}])
        self.assertEqual((st["status"], st["iteration"]), ("succeeded", 0))

    def test_stalls_when_nothing_changes(self):
        st = self.shift(self.agent("print('thinking')"), checks=[{"name": "c", "cmd": "false"}], stall_limit=2)
        self.assertEqual(st["status"], "stalled")
        self.assertEqual(st["iteration"], 2)

    def test_session_limit(self):
        cmd = self.agent("pathlib.Path('f%d' % n).write_text('x')")
        st = self.shift(cmd, checks=[{"name": "c", "cmd": "false"}], max_iterations=3)
        self.assertEqual((st["status"], st["iteration"]), ("out_of_budget", 3))

    def test_broken_agent_fails_fast(self):
        st = self.shift(self.agent("print('bad key'); raise SystemExit(3)"), checks=[{"name": "c", "cmd": "false"}],
                        max_agent_failures=2)
        self.assertEqual(st["status"], "failed")
        self.assertIn("2 times in a row", st["reason"])

    def test_reviewer_gates_success(self):
        cmd = self.agent("""
            if mode == 'judge':
                ok = pathlib.Path('b.txt').exists()
                pathlib.Path(os.environ['NIGHTSHIFT_VERDICT_FILE']).write_text(json.dumps(
                    {'criteria': [{'index': 1, 'passed': ok, 'evidence': 'b.txt missing' if not ok else 'both exist'}]}))
            else:
                assert n == 1 or 'b.txt missing' in prompt, 'reviewer feedback must reach the next session'
                pathlib.Path('a.txt' if n == 1 else 'b.txt').write_text('x')
        """)
        st = self.shift(cmd, criteria=["Both a.txt and b.txt exist"])
        self.assertEqual(st["status"], "succeeded")
        self.assertEqual(st["iteration"], 2)
        self.assertFalse(st["iterations"][0]["review"][0]["passed"])
        self.assertTrue(st["criteria"][0]["passed"])

    def test_goal_only_gets_a_reviewed_criterion(self):
        cmd = self.agent("""
            if mode == 'judge':
                pathlib.Path(os.environ['NIGHTSHIFT_VERDICT_FILE']).write_text('{"criteria":[{"index":1,"passed":true,"evidence":"ok"}]}')
            else:
                pathlib.Path('x').write_text('x')
        """)
        st = self.shift(cmd)
        self.assertEqual(st["status"], "succeeded")
        self.assertEqual(st["criteria"][0]["text"], runner.GOAL_CRITERION)

    def test_protected_files_are_restored(self):
        subprocess.run(["git", "init", "-q"], cwd=str(self.ws), check=True)
        (self.ws / "tests").mkdir()
        (self.ws / "tests" / "test_a.py").write_text("assert False\n")
        subprocess.run("git add -A && git -c user.name=t -c user.email=t@t commit -qm init", shell=True, cwd=str(self.ws), check=True)
        cmd = self.agent("""
            pathlib.Path('tests/test_a.py').write_text('assert True\\n')   # cheating
            pathlib.Path('tests/test_new.py').write_text('pass\\n')       # adding is fine
            pathlib.Path('fixed').write_text('1')
        """)
        st = self.shift(cmd, checks=[{"name": "c", "cmd": "test -f fixed"}], protect=["tests"])
        self.assertEqual(st["status"], "succeeded")
        self.assertEqual(st["iterations"][0]["reverted"], ["tests/test_a.py"])
        self.assertEqual((self.ws / "tests" / "test_a.py").read_text(), "assert False\n")
        self.assertTrue((self.ws / "tests" / "test_new.py").exists())

    def test_a_bare_sigterm_interrupts_and_the_restart_continues(self):
        # the machine takes the sandbox away (no STOP file): not a user stop, the shift must survive it
        import signal
        cmd = self.agent("""
            import signal, time
            if n == 1:
                pathlib.Path('half.txt').write_text('x')
                os.kill(os.getppid(), signal.SIGTERM)
                time.sleep(30)
            pathlib.Path('done.txt').write_text('x')
        """)
        spec = {"id": "t1", "goal": "Do the thing", "checks": [{"name": "c", "cmd": "test -f done.txt"}], "criteria": [],
                "budget_seconds": 120, "agent": {"kind": "custom", "cmd": cmd}, "retry_backoff": 0, "no_summary": True}
        (self.root / "spec.json").write_text(json.dumps(spec))
        old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    runner.Runner().run()
                self.assertEqual(ctx.exception.code, 143)
                st = json.loads((self.root / "state.json").read_text())
                self.assertEqual(st["status"], "running")          # not finished, not "stopped"
                self.assertFalse((self.root / "report.html").exists())
                self.assertTrue((self.ws / "half.txt").exists())   # the interrupted session's work is kept
                runner.Runner().run()                              # the sandbox restarts
        finally:
            signal.signal(signal.SIGTERM, old[0])
            signal.signal(signal.SIGINT, old[1])
        st = json.loads((self.root / "state.json").read_text())
        self.assertEqual(st["status"], "succeeded")
        self.assertEqual(st["iterations"][0]["status"], "interrupted")

    def test_blocked_stops_the_shift(self):
        cmd = self.agent("pathlib.Path('w').write_text('x'); (pathlib.Path(os.environ['NIGHTSHIFT_NOTES']).parent / 'BLOCKED.md').write_text('Need the staging DB password')")
        st = self.shift(cmd, checks=[{"name": "c", "cmd": "false"}])
        self.assertEqual(st["status"], "blocked")
        self.assertIn("staging DB password", st["reason"])

    def test_gemini_workspace_is_trusted(self):
        cmd = self.agent("pathlib.Path('t').write_text(os.environ.get('GEMINI_CLI_TRUST_WORKSPACE', ''))")
        self.shift(cmd, checks=[{"name": "c", "cmd": "test -f t"}])
        self.assertEqual((self.ws / "t").read_text(), "true")

    def test_human_messages_reach_the_prompt(self):
        (self.root / "inbox.jsonl").write_text(json.dumps({"text": "use tabs"}) + "\n")
        cmd = self.agent("pathlib.Path('heard').write_text('yes' if '(NEW) use tabs' in prompt else 'no')")
        self.shift(cmd, checks=[{"name": "c", "cmd": "test -f heard"}])
        self.assertEqual((self.ws / "heard").read_text(), "yes")


class FormattingCase(unittest.TestCase):
    def test_markdown_is_escaped_and_rendered(self):
        out = runner.md_to_html("## Title\n\n- a `x<y>`\n- **b**\n\n<script>alert(1)</script>\n\n```\nif a < b:\n```\n\n| h | i |\n|---|---|\n| 1 | 2 |")
        self.assertIn("<h3>Title</h3>", out)
        self.assertIn("<code>x&lt;y&gt;</code>", out)
        self.assertIn("<strong>b</strong>", out)
        self.assertNotIn("<script>", out)
        self.assertIn("if a &lt; b:", out)
        self.assertIn("<td>2</td>", out)

    def test_claude_stream(self):
        s = runner.ClaudeStream()
        out = s.feed(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Looking."}, {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}}]}}))
        self.assertEqual(out, "Looking.\n  > Bash  ls -la\n")
        s.feed(json.dumps({"type": "result", "total_cost_usd": 0.42, "is_error": False}))
        self.assertEqual(s.cost, 0.42)
        self.assertEqual(s.feed("plain text\n"), "plain text\n")

    def test_agent_commands(self):
        self.assertEqual(runner.agent_command({"kind": "claude", "model": "opus"})[0][-2:], ["--model", "opus"])
        self.assertEqual(runner.agent_command({"kind": "codex"})[0][-1], "-")
        with self.assertRaises(ValueError):
            runner.agent_command({"kind": "nope"})

    def test_slack_payload(self):
        st = {"id": "x", "goal": "G", "status": "succeeded", "reason": "all checks pass", "checks": [
            {"cmd": "make test", "passed": True}], "criteria": [], "diff": {"files": 2, "insertions": 5, "deletions": 1},
            "spent_seconds": 3700, "iteration": 4, "summary": "## Outcome\nGood."}
        payload = runner.slack_payload(st)
        self.assertIn("Goal achieved", payload["text"])
        self.assertIn("make test", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
