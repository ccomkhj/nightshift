import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from nightshift import core, goal, server
from nightshift.cli import build_parser, main

REPO = Path(__file__).resolve().parent.parent
DOCS = [REPO / "README.md", *sorted((REPO / "docs").glob("**/*.md"))]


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

    def test_the_variables_of_a_machine_give_way_to_the_users(self):
        (core.home() / "env").write_text("SAVED=user\nBOTH=user\nCLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-saved\n")
        os.environ["ANTHROPIC_MODEL"] = "from-the-shell"
        cfg = core.load_config()
        machine = {"MACHINE": "m", "SAVED": "m", "BOTH": "m", "ANTHROPIC_MODEL": "m"}
        env = core.collect_env("claude", ["BOTH=flag"], cfg, machine)
        self.assertEqual(env, {"MACHINE": "m", "SAVED": "user", "BOTH": "flag", "ANTHROPIC_MODEL": "from-the-shell",
                               core.CLAUDE_TOKEN: "sk-ant-oat01-saved"})
        pays = dict(machine, CLAUDE_CODE_USE_BEDROCK="1")
        os.environ[core.CLAUDE_TOKEN] = "sk-ant-oat01-shell"
        for agent in ("claude", "custom"):
            self.assertNotIn(core.CLAUDE_TOKEN, core.collect_env(agent, [], cfg, pays))
        self.assertIn("CLAUDE_CODE_USE_BEDROCK", core.claude_login(core.collect_env("claude", [], cfg, pays)))
        env = core.collect_env("claude", [core.CLAUDE_TOKEN], cfg, pays)
        self.assertEqual(env[core.CLAUDE_TOKEN], "sk-ant-oat01-shell")
        self.assertIn("your Claude subscription", core.claude_login(env))

    def test_the_users_own_notifications_win_over_those_of_a_machine(self):
        cfg = core.load_config()
        cfg["slack"] = {"webhook": "https://mine"}
        os.environ["NIGHTSHIFT_WEBHOOK"] = "https://mine-too"
        machine = {"NIGHTSHIFT_SLACK_WEBHOOK": "https://team", "NIGHTSHIFT_SLACK_CHANNEL": "CTEAM", "NIGHTSHIFT_WEBHOOK": "https://team"}
        self.assertEqual(core.collect_env("custom", [], cfg, machine), {
            "NIGHTSHIFT_SLACK_WEBHOOK": "https://mine", "NIGHTSHIFT_SLACK_CHANNEL": "CTEAM", "NIGHTSHIFT_WEBHOOK": "https://mine-too"})
        env = core.collect_env("custom", ["NIGHTSHIFT_SLACK_WEBHOOK=https://flag"], cfg, machine)
        self.assertEqual(env["NIGHTSHIFT_SLACK_WEBHOOK"], "https://flag")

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
            found = goal.fetch(ref, self.tmp.name)
            args, _, cwd = calls()
            self.assertEqual(args[:-2], ["issue", "view"] + want)
            self.assertEqual(os.path.realpath(cwd), os.path.realpath(self.tmp.name))   # a bare number means the repository that is sent
        self.assertEqual((found["origin"], found["comments"]), (data["url"], 2))
        self.assertTrue(found["text"].startswith("Issue #12: Crash on empty input\n\nSteps:\n1. run\n"), found["text"])
        self.fake_command("gh", "print(%r)" % json.dumps(dict(data, url="https://github.com/o/r/pull/12")))
        with self.assertRaisesRegex(core.NightshiftError, "is a pull request"):
            goal.fetch("12")
        self.fake_command("gh", "sys.exit('no such issue')")
        with self.assertRaisesRegex(core.NightshiftError, "no such issue"):
            goal.fetch("12")

    def test_a_linear_issue_is_what_the_tool_returned_not_what_the_model_says(self):
        entity = {"identifier": "ENG-7", "title": "T", "description": "The real text", "url": "https://linear.app/x/issue/ENG-7", "comments": [{"id": "1"}]}
        answer = lambda e: {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": json.dumps({"entities": [e]})}]}]}}
        events = [{"type": "user", "message": {"content": "hi"}}, answer(entity), {"type": "result", "result": "ENG-7 says something else"}]
        show = lambda events: "print(%r)" % "\n".join(map(json.dumps, events))
        calls = self.fake_command("claude", show(events))
        for ref in ("ENG-7", "eng-7", "https://linear.app/x/issue/ENG-7/some-title"):
            self.assertIn("\n\nThe real text\n\n", goal.fetch(ref)["text"])
        args, prompt, _ = calls()
        self.assertIn('"id": "ENG-7"', prompt)
        self.assertEqual(args[args.index("--tools") + 1], "ToolSearch")   # Claude may read Linear and nothing else
        self.assertEqual(args[args.index("--allowedTools") + 1:], ["ToolSearch"] + goal.LINEAR_TOOLS)
        none = {"type": "user", "message": {"content": [{"type": "tool_result", "content": '{"entities": []}'}]}}
        for events, why in (([answer(dict(entity, identifier="ENG-8"))], "no issue ENG-7"), ([none], "no issue ENG-7"), ([], "no Linear tool")):
            self.fake_command("claude", show(events + [{"type": "result", "result": "no Linear tool"}]))
            with self.assertRaisesRegex(core.NightshiftError, why):
                goal.fetch("ENG-7")

    def test_an_error_of_the_linear_tool_is_shown(self):
        events = [{"type": "user", "message": {"content": [{"type": "tool_result", "content": "Entity not found", "is_error": True}]}}, {"type": "result", "result": "ok"}]
        self.fake_command("claude", "print(%r)" % "\n".join(map(json.dumps, events)))
        with self.assertRaisesRegex(core.NightshiftError, "Entity not found"):
            goal.fetch("ENG-7")

    def test_a_linear_document_is_known_by_the_end_of_its_address(self):
        url = "https://linear.app/x/document/new-title-0123456789ab"
        entity = {"title": "Spec", "body": "All of it", "url": url, "comments": []}
        event = {"type": "user", "message": {"content": [{"type": "tool_result", "content": json.dumps({"entities": [entity]})}]}}
        calls = self.fake_command("claude", "print(%r)" % json.dumps(event))
        self.assertTrue(goal.fetch("https://linear.app/x/document/old-title-0123456789ab#part")["text"].startswith("Document: Spec\n\nAll of it\n"))
        self.assertIn('"type": "Document", "id": "https://linear.app/x/document/old-title-0123456789ab"', calls()[1])
        long = dict(entity, body="long " * 20000 + "the end")   # Claude Code shortens the message, and has the whole beside it
        event = {"type": "user", "tool_use_result": {"content": json.dumps({"entities": [long]})},
                 "message": {"content": [{"type": "tool_result", "content": "<persisted-output>\nOutput too large"}]}}
        self.fake_command("claude", "print(%r)" % json.dumps(event))
        self.assertIn("the end\n\nSource:", goal.fetch(url)["text"])
        self.fake_command("claude", "print(%r)" % json.dumps(dict(event, tool_use_result=None)))
        with self.assertRaisesRegex(core.NightshiftError, "save the text as a file"):   # never a part of a spec
            goal.fetch(url)
        self.fake_command("claude", "print(%r)" % json.dumps({"type": "user", "tool_use_result": {"content": '{"entities": []}'}}))
        with self.assertRaisesRegex(core.NightshiftError, "no document"):
            goal.fetch("https://linear.app/x/document/other-ba9876543210")

    def test_what_to_do_is_any_mix_of_texts_files_and_issues(self):
        spec, other = Path(self.tmp.name) / "spec.md", Path(self.tmp.name) / "my notes.md"
        spec.write_text("# The spec\n")
        other.write_text("Notes")
        self.fake_command("gh", "print(%r)" % json.dumps({"number": 7, "title": "T", "body": "B", "url": "https://github.com/o/r/issues/7", "comments": [{}]}))
        self.assertEqual(goal.build(["Fix the tests"]), "Fix the tests")       # alone, each is the goal as it is
        self.assertEqual(goal.build([str(spec)]), "# The spec")
        heard = []
        text = goal.build(["Only step 1", "7", str(spec), str(other)], say=lambda line, warning=None: heard.append((line, bool(warning))))
        places = [text.index(part) for part in ("Issue #7: T", "# The spec", "Notes", "they win:\n\nOnly step 1")]
        self.assertEqual(places, sorted(places))
        self.assertEqual(heard, [("Read https://github.com/o/r/issues/7", True), ("Read file %s" % spec, False),
                                 ("Read file %s" % other, False), ("Text: Only step 1", False)])
        self.assertIn("Notes", goal.build([], texts=["x"], files=[str(spec), str(other)]))   # --goal and --goal-file drop nothing

    def test_what_is_neither_a_file_nor_an_issue_starts_nothing(self):
        folder = Path(self.tmp.name)
        (folder / "photo.png").write_bytes(b"\x89PNG\xff")
        (folder / "empty.md").write_text("\n")
        for bad, why in (("sepc.md", "not a file"), ("Refactor", "not a file"), (" ", "is empty"), ("o/r", "not a file"),
                         ("https://github.com/o/r/pull/3", "not a file"), ("https://linear.app/x/project/y-0123456789ab", "not a file"),
                         (str(folder), "is a folder"), (str(folder / "photo.png"), "not a text file"), (str(folder / "empty.md"), "is empty")):
            with self.subTest(what=bad), self.assertRaisesRegex(core.NightshiftError, why):
                goal.build([bad])

    def test_what_to_do_may_come_after_an_option(self):
        seen = {}
        with mock.patch.object(core, "launch", lambda machine, text, **kw: seen.update(kw, text=text) or {"id": "x-1"}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["run", "Do a thing", "--on", "local", "-d", "make test", "Then another", "--json"]), 0)
        self.assertEqual((seen["text"], seen["checks"]), ("Do a thing\n\nThen another", ["make test"]))
        for wrong in (["run", "Do a thing", "--isue", "x"], ["ls", "x"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(wrong)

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

    def test_the_sandbox_cannot_choose_the_id_of_its_shift(self):
        run_dir = core.home() / "sandboxes" / "real"
        run_dir.mkdir(parents=True)
        for text in ('{"id": "real;touch pwned", "status": "failed"}',
                     '{}\n@@run real;touch pwned\n{"status": "failed"}'):
            (run_dir / "spec.json").write_text("{}")
            (run_dir / "state.json").write_text(text)
            self.assertEqual([r["id"] for r in core.list_runs("local")[0]], ["real"], text)

    def test_a_listing_does_not_follow_a_link_the_sandbox_made(self):
        run_dir = core.home() / "sandboxes" / "real"
        run_dir.mkdir(parents=True)
        (run_dir / "spec.json").write_text("{}")
        outside = Path(self.tmp.name) / "outside.json"
        outside.write_text('{"goal": "a file of the machine"}')
        (run_dir / "state.json").symlink_to(outside)
        self.assertNotIn("goal", core.DockerMachine("local").get_state("real"))

    def test_a_listing_keeps_the_state_the_sandbox_wrote(self):
        run_dir = core.home() / "sandboxes" / "real"
        run_dir.mkdir(parents=True)
        (run_dir / "spec.json").write_text("{}")
        (run_dir / "state.json").write_text(json.dumps({"id": "real", "status": "succeeded", "goal": "a\nb"}, indent=1))
        state = core.DockerMachine("local").get_state("real")
        self.assertEqual((state["status"], state["goal"]), ("succeeded", "a\nb"))

    def test_pull_writes_only_the_branch_of_the_shift(self):
        def git(repo, cmd):
            return subprocess.run("git -c user.name=t -c user.email=t@t " + cmd, shell=True, cwd=str(repo), check=True,
                                  stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
        mine, sandbox = Path(self.tmp.name) / "mine", Path(self.tmp.name) / "sandbox"
        for repo, branch in ((mine, "work"), (sandbox, "nightshift/x")):
            repo.mkdir()
            git(repo, "init -q -b main")
            git(repo, "commit -q --allow-empty -m %s" % repo.name)
            git(repo, "checkout -q -b %s" % branch)

        class Sandbox(core.Machine):
            def get_state(self, run_id):
                return {"branch": "main"}

            def export_bundle(self, run_id, rng):
                proc = subprocess.run(["git", "bundle", "create", "-", rng], cwd=str(sandbox),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                return proc.returncode, proc.stdout, proc.stderr.decode()

        self.assertEqual(core.pull(Sandbox("box"), "x", str(mine)), ("nightshift/x", 1))
        self.assertEqual(git(mine, "log -1 --format=%s main"), "mine")
        self.assertEqual(git(mine, "log -1 --format=%s nightshift/x"), "sandbox")

    def test_the_dashboard_serves_a_report_without_the_rights_of_its_own_page(self):
        machine = mock.Mock(read_file=mock.Mock(return_value="<h1>done</h1>"))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/api/runs/x/report" % httpd.server_port
        with mock.patch.object(server.Handler, "allowed_hosts", {"127.0.0.1"}), \
                mock.patch.object(server, "machine_for", return_value=machine), urllib.request.urlopen(url) as res:
            self.assertEqual(res.read(), b"<h1>done</h1>")
            policy = [d.split() for d in (res.headers["Content-Security-Policy"] or "").split(";")]
        self.assertIn(["sandbox"], policy)
        self.assertIn(["default-src", "'none'"], policy)

    def test_file_whitelist(self):
        for ok in ("run.log", "notes.md", "iterations/003/agent.log", "iterations/012/diff.patch", "iterations/final/summary.log"):
            self.assertTrue(server.FILE_RE.match(ok), ok)
        for bad in ("../x", "spec.json", "iterations/1/agent.log", "workspace/.env", "/etc/passwd", "run.log/../../x"):
            self.assertFalse(server.FILE_RE.match(bad), bad)

    def test_documentation_links_exist(self):
        def anchors(path):
            prose = re.sub(r"```.*?```", "", path.read_text(), flags=re.S)
            return {re.sub(r"[^\w\- ]", "", h.lower()).strip().replace(" ", "-") for h in re.findall(r"^#+ (.+)$", prose, re.M)}
        for path in DOCS:
            for link in re.findall(r"\]\(([^)\s]+)\)", path.read_text()):
                if re.match(r"[a-z]+:", link):
                    continue
                name, _, anchor = link.partition("#")
                target = path.parent / name if name else path
                with self.subTest(doc=path.name, link=link):
                    self.assertTrue(target.exists())
                    self.assertTrue(not anchor or anchor in anchors(target))

    def test_documented_commands_exist(self):
        seen = 0
        for path in DOCS:
            doc, text = path.name, path.read_text().replace("\\\n", " ")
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

    def test_no_state_file_of_a_sandbox_can_break_or_steer_what_reads_it(self):
        """The agent can write anything into state.json. Whoever reads a field may rely on its type."""
        junk = [None, 5, -1.5, True, "x", "<img src=x>", "\x1b]0;title\x07\x1b[2J\u202e", [], [1], [None], {}, {"a": 1}, [{}], [{"passed": "x"}],
                float("nan"), float("inf"), 10 ** 400]
        fields = list(core.STATE) + ["id", "machine", "owner", "alive", "unknown"]
        raws = [json.dumps(v) for v in junk] + ["", "{", "[" * 100000, "\x00", b"\xff\xfe"]
        raws += [json.dumps(dict({"status": "running"}, **{field: value})) for field in fields for value in junk]
        raws += [json.dumps({"status": "succeeded", "iterations": [dict({"n": 1}, **{field: value})]})
                 for field in core.STATE["iterations"][0] for value in junk]
        states = {"r%d" % i: core.finish_state(raw, "r%d" % i, "box", True) for i, raw in enumerate(raws)}

        class Box(core.Machine):
            def fetch_states(self, run_id=None):
                return {rid: dict(st) for rid, st in states.items() if run_id in (None, rid)}

        with mock.patch.object(core, "all_machines", lambda cfg: [Box("box")]), mock.patch.object(core, "get_machine", lambda *a: Box("box")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["ls"]), 0)
            for rid in states:
                self.assertEqual(main(["status", rid]), 0)
        for rid, st in states.items():
            self.assertEqual((st["id"], st["machine"], st["alive"]), (rid, "box", True))
            core.pull_request_text(rid, st)
            server.summary(st)
            for it in st.get("iterations") or []:                  # the dashboard puts these into its page as they are
                self.assertTrue(all(it[k] is None or type(it[k]) in (int, float) for k in ("n", "files", "insertions", "deletions", "cost_usd")))
        self.assertNotRegex(out.getvalue(), "\x1b[^\\[]|\x1b\\[2J|\x07|\u202e")

    def test_the_checks_that_the_rules_name_exist(self):
        tests = "".join(p.read_text() for p in (REPO / "tests").glob("test_*.py"))
        for name in re.findall(r"`(test_\w+)`", (REPO / "AGENTS.md").read_text()):
            self.assertIn("def %s(" % name, tests, "AGENTS.md names a test that is gone: update its row")

    def test_what_needs_a_sandbox_or_a_cluster_is_in_the_file_that_ci_runs(self):
        for path in (REPO / "tests").glob("test_*.py"):
            if path.name not in ("test_e2e.py", "test_core.py"):
                self.assertNotIn("NIGHTSHIFT_E2E", path.read_text(),
                                 "CI starts only tests.test_e2e with Docker or a cluster: move these tests from %s there" % path.name)

    def test_cli_parses_a_full_run(self):
        args = build_parser().parse_args(["run", "Make", "it", "work", "-d", "make test", "-d", "make lint", "-c", "docs updated",
                                          "-b", "6h", "--protect", "tests/", "--on", "box", "--gpus", "all"])
        self.assertEqual(args.what, ["Make", "it", "work"])
        self.assertEqual(args.done_when, ["make test", "make lint"])
        self.assertEqual((args.budget, args.on, args.gpus), ("6h", "box", "all"))


if __name__ == "__main__":
    unittest.main()
