import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from nightshift import core, issue, server
from nightshift.cli import build_parser

REPO = Path(__file__).resolve().parent.parent


class CoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = dict(os.environ)
        os.environ["NIGHTSHIFT_HOME"] = str(Path(self.tmp.name) / "home")
        for key in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                    "CLAUDE_CODE_USE_VERTEX", "NIGHTSHIFT_SLACK_WEBHOOK"):
            os.environ.pop(key, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self.tmp.cleanup()

    def test_durations(self):
        self.assertEqual(core.parse_duration("8h"), 28800)
        self.assertEqual(core.parse_duration("1h30m"), 5400)
        self.assertEqual(core.parse_duration("45s"), 45)
        for bad in ("8", "soon", "8hours"):
            with self.assertRaises(core.NightshiftError):
                core.parse_duration(bad)
        self.assertEqual(core.fmt_dur(3725), "1h 02m")

    def test_run_ids_are_docker_safe(self):
        rid = core.make_run_id("Make the test-suite pass on Python 3.13!")
        self.assertRegex(rid, r"^make-test-suite-[0-9a-f]{4}$")
        self.assertRegex(core.make_run_id("!!!"), r"^shift-[0-9a-f]{4}$")

    def test_missing_credentials_are_explained(self):
        with self.assertRaises(core.NightshiftError) as ctx:
            core.collect_env("claude", [], core.load_config())
        self.assertIn("nightshift login", str(ctx.exception))

    def test_claude_uses_the_subscription_unless_a_key_is_asked_for_by_name(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-exported"
        cfg = core.load_config()
        with self.assertRaises(core.NightshiftError):              # an exported key is not a wish to be billed
            core.collect_env("claude", [], cfg)
        core.save_env_value(core.CLAUDE_TOKEN, "sk-ant-oat01-saved")
        env = core.collect_env("claude", [], cfg)
        self.assertEqual(env, {core.CLAUDE_TOKEN: "sk-ant-oat01-saved"})
        self.assertIn("subscription", core.claude_login(env))
        env = core.collect_env("claude", ["ANTHROPIC_API_KEY"], cfg)
        self.assertEqual((env["ANTHROPIC_API_KEY"], env[core.CLAUDE_TOKEN]), ("sk-exported", ""))
        self.assertIn("billed per use", core.claude_login(env))

    def test_login_picks_the_token_out_of_the_terminal_and_saves_it(self):
        token = "sk-ant-oat01-" + "Ab3_-" * 19
        fake = Path(self.tmp.name) / "bin" / "claude"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\n[ -t 0 ] && [ \"$1\" = setup-token ] || exit 1\n"
                        "printf 'Your token:\\r\\n\\033[33m%s\\033[39m\\r\\n'\n" % token)
        fake.chmod(0o755)
        (core.home() / "env").write_text("# mine\nOTHER=1\nCLAUDE_CODE_OAUTH_TOKEN=old\n")
        env = dict(os.environ, PATH=str(fake.parent) + os.pathsep + os.environ["PATH"], PYTHONPATH=str(REPO))
        run = lambda *args, **kw: subprocess.run([sys.executable, "-m", "nightshift", "login"] + list(args), env=env,
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        proc = run(stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        path = core.home() / "env"
        self.assertEqual(path.read_text(), "# mine\nOTHER=1\nCLAUDE_CODE_OAUTH_TOKEN=%s\n" % token)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(run("--token-stdin", input=b"sk-ant-api03-an-api-key\n").returncode, 1)
        self.assertEqual(run("--token-stdin", input=token.encode() + b"\n").returncode, 0)

    def fake_command(self, name, body):
        """Put a Python script called `name` first in PATH. It saves its arguments, stdin and directory in calls.json."""
        folder = Path(self.tmp.name) / "bin"
        folder.mkdir(exist_ok=True)
        calls = Path(self.tmp.name) / "calls.json"
        (folder / name).write_text("#!%s\nimport json, os, sys\njson.dump([sys.argv[1:], sys.stdin.read(), os.getcwd()], open(%r, 'w'))\n%s\n"
                                   % (sys.executable, str(calls), body))
        (folder / name).chmod(0o755)
        os.environ["PATH"] = str(folder) + os.pathsep + self._env["PATH"]
        return lambda: json.loads(calls.read_text())

    def test_a_github_issue_is_read_with_gh(self):
        data = {"number": 12, "title": "Crash on empty input", "body": "Steps:\r\n1. run", "url": "https://github.com/o/r/issues/12", "comments": [{}, {}]}
        calls = self.fake_command("gh", "print(%r)" % json.dumps(data))
        for ref, want in (("12", ["12"]), ("#12", ["12"]), ("o/r#12", ["12", "-R", "o/r"]), (data["url"], [data["url"]])):
            found = issue.fetch(ref, self.tmp.name)
            args, _, cwd = calls()
            self.assertEqual(args[:-2], ["issue", "view"] + want)
            self.assertEqual(os.path.realpath(cwd), os.path.realpath(self.tmp.name))   # a bare number means the repository that is sent
        self.assertEqual((found["name"], found["comments"]), ("Issue #12", 2))
        text = issue.goal(found, "Only step 1")
        self.assertTrue(text.startswith("Issue #12: Crash on empty input\n\nSteps:\n1. run\n"), text)
        self.assertTrue(text.endswith("they win:\nOnly step 1"), text)
        self.fake_command("gh", "print(%r)" % json.dumps(dict(data, url="https://github.com/o/r/pull/12")))
        with self.assertRaisesRegex(core.NightshiftError, "is a pull request"):
            issue.fetch("12")
        self.fake_command("gh", "sys.exit('no such issue')")
        with self.assertRaisesRegex(core.NightshiftError, "no such issue"):
            issue.fetch("12")

    def test_a_linear_issue_is_what_the_tool_returned_not_what_the_model_says(self):
        entity = {"identifier": "ENG-7", "title": "T", "description": "The real text", "url": "https://linear.app/x/issue/ENG-7", "comments": [{"id": "1"}]}
        answer = lambda e: {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": json.dumps({"entities": [e]})}]}]}}
        events = [{"type": "user", "message": {"content": "hi"}}, answer(entity), {"type": "result", "result": "ENG-7 says something else"}]
        show = lambda events: "print(%r)" % "\n".join(map(json.dumps, events))
        calls = self.fake_command("claude", show(events))
        for ref in ("ENG-7", "eng-7", "https://linear.app/x/issue/ENG-7/some-title"):
            self.assertEqual(issue.fetch(ref)["body"], "The real text")
        args, prompt, _ = calls()
        self.assertIn('"id": "ENG-7"', prompt)
        self.assertEqual(args[args.index("--tools") + 1], "ToolSearch")   # Claude may read Linear and nothing else
        self.assertEqual(args[args.index("--allowedTools") + 1:], ["ToolSearch"] + issue.LINEAR_TOOLS)
        none = {"type": "user", "message": {"content": [{"type": "tool_result", "content": '{"entities": []}'}]}}
        for events, why in (([answer(dict(entity, identifier="ENG-8"))], "no issue ENG-7"), ([none], "no issue ENG-7"), ([], "no Linear tool")):
            self.fake_command("claude", show(events + [{"type": "result", "result": "no Linear tool"}]))
            with self.assertRaisesRegex(core.NightshiftError, why):
                issue.fetch("ENG-7")

    def test_an_error_of_the_linear_tool_is_shown(self):
        events = [{"type": "user", "message": {"content": [{"type": "tool_result", "content": "Entity not found", "is_error": True}]}}, {"type": "result", "result": "ok"}]
        self.fake_command("claude", "print(%r)" % "\n".join(map(json.dumps, events)))
        with self.assertRaisesRegex(core.NightshiftError, "Entity not found"):
            issue.fetch("ENG-7")

    def test_what_is_not_an_issue_is_refused(self):
        for bad in ("", "fix the tests", "o/r", "o/r12", "https://github.com/o/r/pull/3", "https://example.com/ENG-7"):
            with self.subTest(ref=bad), self.assertRaisesRegex(core.NightshiftError, "is not an issue"):
                issue.fetch(bad)

    def test_env_collection(self):
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "sk-test"
        os.environ["MY_FLAG"] = "1"
        (core.home() / "env").write_text("# saved\nSAVED=yes\n")
        cfg = core.load_config()
        cfg["slack"] = {"webhook": "https://hooks.example/abc"}
        env = core.collect_env("claude", ["MY_FLAG", "OTHER=2"], cfg)
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-test")
        self.assertEqual((env["MY_FLAG"], env["OTHER"], env["SAVED"]), ("1", "2", "yes"))
        self.assertEqual(env["NIGHTSHIFT_SLACK_WEBHOOK"], "https://hooks.example/abc")
        with self.assertRaises(core.NightshiftError):
            core.collect_env("custom", ["NOT_SET_ANYWHERE"], cfg)

    def test_pack_repo_includes_uncommitted_changes(self):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        run = lambda cmd: subprocess.run(cmd, shell=True, cwd=str(repo), check=True, stdout=subprocess.DEVNULL)
        run("git init -q && echo one > a.txt && git add -A && git -c user.name=t -c user.email=t@t commit -qm init")
        (repo / "a.txt").write_text("two\n")
        (repo / "new.txt").write_text("untracked\n")
        bundle = Path(self.tmp.name) / "r.bundle"
        info = core.pack_repo(repo, bundle)
        self.assertTrue(info["dirty"])
        self.assertEqual(info["untracked"], 1)
        clone = Path(self.tmp.name) / "clone"
        clone.mkdir()
        subprocess.run("git init -q && git fetch -q %s refs/nightshift/base && git checkout -q FETCH_HEAD" % bundle,
                       shell=True, cwd=str(clone), check=True)
        self.assertEqual((clone / "a.txt").read_text(), "two\n")
        self.assertEqual((repo / "a.txt").read_text(), "two\n")  # the working tree is untouched
        self.assertEqual(core.git_out(repo, "for-each-ref", "refs/nightshift"), "")

    def test_machines(self):
        cfg = core.load_config()
        with self.assertRaises(core.NightshiftError):
            core.get_machine(None, cfg)
        cfg["machines"]["box"] = {"dest": "me@host", "port": 2222, "identity": None, "docker": "sudo docker"}
        m = core.get_machine(None, cfg)
        argv = m.argv("echo hi")
        self.assertEqual(argv[0], "ssh")
        self.assertIn("2222", argv)
        self.assertIn("me@host", argv)
        self.assertIn("sudo docker", argv[-1])
        self.assertTrue(core.get_machine("local", cfg).is_local)

    def test_control_socket_path_stays_short(self):
        os.environ["NIGHTSHIFT_HOME"] = str(Path(self.tmp.name) / ("deep" * 30))
        cm = core.control_dir()
        self.assertTrue(cm is None or len(str(cm)) + 60 <= 104)

    def test_local_listing_without_runs(self):
        self.assertEqual(core.DockerMachine("local").fetch_states(), {})

    def test_file_whitelist(self):
        for ok in ("run.log", "notes.md", "iterations/003/agent.log", "iterations/012/diff.patch", "iterations/final/summary.log"):
            self.assertTrue(server.FILE_RE.match(ok), ok)
        for bad in ("../x", "spec.json", "iterations/1/agent.log", "workspace/.env", "/etc/passwd", "run.log/../../x"):
            self.assertFalse(server.FILE_RE.match(bad), bad)

    def test_documented_commands_exist(self):
        seen = 0
        for doc in ("docs/how-to-use.md", "README.md"):
            text = (REPO / doc).read_text().replace("\\\n", " ")
            commands = [l for block in re.findall(r"```bash\n(.*?)```", text, re.S) for l in block.splitlines()]
            commands += [c for c in re.findall(r"`(nightshift [^`]+)`", text) if "..." not in c and "|" not in c]
            for line in commands:
                if not re.match(r"nightshift [a-z]", line) or line.startswith("nightshift/"):
                    continue
                argv = shlex.split(line, comments=True)[1:]
                argv = argv[:next((i for i, a in enumerate(argv) if a in (">", "|")), len(argv))]
                needs_more = argv in (["cluster", "add"], ["machine", "add"], ["tell"], ["rm"])   # a mention, not a command to type
                with self.subTest(doc=doc, line=line), contextlib.redirect_stderr(io.StringIO()) as err:
                    try:
                        needs_more or build_parser().parse_args(argv)
                    except SystemExit:
                        self.fail(err.getvalue())
                seen += 1
        self.assertGreater(seen, 40)

    def test_cli_parses_a_full_run(self):
        args = build_parser().parse_args(["run", "Make", "it", "work", "-d", "make test", "-d", "make lint", "-c", "docs updated",
                                          "-b", "6h", "--protect", "tests/", "--on", "box", "--gpus", "all"])
        self.assertEqual(args.goal_words, ["Make", "it", "work"])
        self.assertEqual(args.done_when, ["make test", "make lint"])
        self.assertEqual((args.budget, args.on, args.gpus), ("6h", "box", "all"))


if __name__ == "__main__":
    unittest.main()
