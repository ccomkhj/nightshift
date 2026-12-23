import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from nightshift import core, server
from nightshift.cli import build_parser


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
        self.assertIn("ANTHROPIC_API_KEY", str(ctx.exception))

    def test_env_collection(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-test"
        os.environ["MY_FLAG"] = "1"
        (core.home() / "env").write_text("# saved\nSAVED=yes\n")
        cfg = core.load_config()
        cfg["slack"] = {"webhook": "https://hooks.example/abc"}
        env = core.collect_env("claude", ["MY_FLAG", "OTHER=2"], cfg)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-test")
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

    def test_cli_parses_a_full_run(self):
        args = build_parser().parse_args(["run", "Make", "it", "work", "-d", "make test", "-d", "make lint", "-c", "docs updated",
                                          "-b", "6h", "--protect", "tests/", "--on", "box", "--gpus", "all"])
        self.assertEqual(args.goal_words, ["Make", "it", "work"])
        self.assertEqual(args.done_when, ["make test", "make lint"])
        self.assertEqual((args.budget, args.on, args.gpus), ("6h", "box", "all"))


if __name__ == "__main__":
    unittest.main()
