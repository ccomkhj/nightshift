"""Tests for `nightshift pull --pr`: the real command line and git, a bare repository as origin, and a fake `gh`."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nightshift import core
from nightshift.cli import main

BRANCH = "nightshift/x"
URL = "https://github.com/o/r/pull/7"

# Remembers every call, and the open pull requests by branch. FORKS in its folder says they come from forks. FAIL in its folder names a subcommand that fails.
FAKE_GH = """#!%s
import json, pathlib, sys
here, args = pathlib.Path(__file__).parent, sys.argv[1:]
with open(here / "calls", "a") as fh:
    fh.write(json.dumps([args, sys.stdin.read()]) + "\\n")
if (here / "FAIL").exists() and (here / "FAIL").read_text() == args[1]:
    sys.exit("gh says no")
prs = here / "prs"
known = json.loads(prs.read_text()) if prs.exists() else {}
branch = args[args.index("--head") + 1]
if args[1] == "list":
    print(json.dumps([{"url": known[branch], "isCrossRepository": (here / "FORKS").exists()}] if branch in known else []))
elif args[1] == "create":
    if branch in known and not (here / "FORKS").exists():
        sys.exit("a pull request for branch already exists")
    known[branch] = %r
    prs.write_text(json.dumps(known))
    print(known[branch])
"""


class PullRequestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.bin, self.mine, self.origin, self.sandbox = (base / n for n in ("bin", "mine", "origin.git", "sandbox"))
        self.bin.mkdir()
        self.bundle_extra = []   # what else a sandbox puts into the bundle
        (self.bin / "gh").write_text(FAKE_GH % (sys.executable, URL))
        (self.bin / "gh").chmod(0o755)
        env = mock.patch.dict(os.environ, {
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "NIGHTSHIFT_HOME": str(base / "home"), "NO_COLOR": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        env.start()
        self.addCleanup(env.stop)
        self.git(base, "init", "-q", "--bare", str(self.origin))
        self.git(base, "init", "-q", "-b", "main", str(self.mine))
        self.git(self.mine, "commit", "-q", "--allow-empty", "-m", "init")
        self.git(self.mine, "remote", "add", "origin", str(self.origin))
        self.git(self.mine, "push", "-q", "origin", "main")
        self.git(base, "clone", "-q", "-b", "main", str(self.origin), str(self.sandbox))
        self.git(self.sandbox, "checkout", "-q", "-b", BRANCH)
        start = self.git(self.sandbox, "rev-parse", "HEAD")
        self.state = {"id": "x", "goal": "Fix the tests", "status": "succeeded", "reason": "all checks pass", "base_sha": start}
        self.record(goal="Fix the tests", upstream_sha=start)

    def git(self, cwd, *args):
        return subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def record(self, **fields):
        (core.registry_dir() / "x.json").write_text(json.dumps(dict(fields, id="x", machine="box")))

    def work(self, message):
        self.git(self.sandbox, "commit", "-q", "--allow-empty", "-m", message)

    def pull(self, *args):
        """Run `nightshift pull x ARGS`: (exit code, stdout, stderr)."""
        state, sandbox, extra = self.state, self.sandbox, self.bundle_extra

        class Sandbox(core.Machine):
            def get_state(self, run_id):
                return dict(state)

            def export_bundle(self, run_id, rng):
                proc = subprocess.run(["git", "bundle", "create", "-", rng] + extra, cwd=str(sandbox),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                return proc.returncode, proc.stdout, proc.stderr.decode()

        with mock.patch.object(core, "find_run", return_value=(Sandbox("box"), "x")), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = main(["pull", "x", "--repo", str(self.mine)] + list(args))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def gh_calls(self, command):
        path = self.bin / "calls"
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [(args, stdin) for args, stdin in calls if args[:2] == ["pr", command]]

    def created(self):
        """(title, body) of the only pull request that was created."""
        (args, body), = self.gh_calls("create")
        title, = [a[len("--title="):] for a in args if a.startswith("--title=")]
        return title, body

    def pushed(self):
        return self.git(self.origin, "for-each-ref", "--format=%(contents:subject)", "refs/heads/" + BRANCH)

    def test_the_first_pull_opens_a_draft(self):
        self.work("session 1")
        self.state.update(checks=[{"cmd": "make test", "passed": True}, {"cmd": "make lint", "passed": False}],
                          criteria=[{"text": "docs are clear", "passed": None}], summary="Rewrote the parser.")
        code, out, err = self.pull("--pr")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(URL, out)
        self.assertNotIn("not succeeded", out)
        self.assertEqual(self.pushed(), "session 1")
        (args, _), = self.gh_calls("create")
        self.assertIn("--draft", args)
        self.assertEqual(args[args.index("--head") + 1], BRANCH)
        title, body = self.created()
        self.assertEqual(title, "Fix the tests")
        for text in ("nightshift", "**Succeeded.** all checks pass", "PASS `` make test ``", "FAIL `` make lint ``",
                     "not judged: docs are clear", "Rewrote the parser.", "`nightshift report x`"):
            self.assertIn(text, body)
        self.assertNotIn("not succeeded", body)
        self.assertNotIn("older than", body)

    def test_a_second_pull_updates_the_same_pull_request(self):
        self.work("session 1")
        self.pull("--pr")
        self.work("session 2")
        code, out, err = self.pull("--pr")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(URL, out)
        self.assertEqual(self.pushed(), "session 2")
        self.assertEqual(len(self.gh_calls("create")), 1)

    def test_a_shift_without_commits_opens_nothing(self):
        code, out, _ = self.pull("--pr")
        self.assertEqual((code, self.pushed(), self.gh_calls("create")), (0, "", []))
        self.assertIn("has not committed any changes", out)

    def test_uncommitted_changes_of_the_user_are_not_work_of_the_shift(self):
        self.work("WIP on main")                         # `run` sends them as a commit on top of the user's HEAD
        self.state["base_sha"] = self.git(self.sandbox, "rev-parse", "HEAD")
        code, out, _ = self.pull("--pr")
        self.assertEqual((code, self.pushed(), self.gh_calls("create")), (0, "", []))
        self.assertIn("has not committed any changes", out)

    def test_the_local_branch_survives_every_failure(self):
        self.work("session 1")

        def fails(*says):
            code, _, err = self.pull("--pr")
            self.assertEqual(code, 1)
            for text in says + ("local branch " + BRANCH,):
                self.assertIn(text, err)
            self.assertEqual(self.git(self.mine, "log", "-1", "--format=%s", BRANCH), "session 1")

        (self.bin / "FAIL").write_text("list")           # e.g. not logged in: nothing is pushed
        fails("gh says no")
        self.assertEqual(self.pushed(), "")
        (self.bin / "FAIL").write_text("create")
        fails("gh says no", "on origin already")         # the user must know what is public
        (self.bin / "FAIL").unlink()
        self.git(self.mine, "remote", "rename", "origin", "elsewhere")
        fails("origin")
        self.git(self.mine, "remote", "rename", "elsewhere", "origin")
        self.assertEqual(self.pull("--pr")[0], 0)        # and the next try finishes the job
        self.assertEqual(self.pushed(), "session 1")

    def test_a_missing_gh_is_explained(self):
        self.work("session 1")
        (self.bin / "gh").unlink()
        (self.bin / "git").symlink_to(subprocess.check_output(["which", "git"], universal_newlines=True).strip())
        with mock.patch.dict(os.environ, PATH=str(self.bin)):
            code, _, err = self.pull("--pr")
        self.assertEqual((code, self.pushed()), (1, ""))
        self.assertIn("Could not run gh", err)
        self.assertIn("local branch " + BRANCH, err)

    def test_commits_of_others_on_the_branch_are_not_overwritten(self):
        self.work("session 1")
        self.pull("--pr")
        self.git(self.mine, "checkout", "-q", "--detach", BRANCH)
        self.git(self.mine, "commit", "-q", "--allow-empty", "-m", "by a teammate")
        self.git(self.mine, "push", "-q", "origin", "HEAD:refs/heads/" + BRANCH)
        self.git(self.mine, "checkout", "-q", "main")
        self.work("session 2")
        code, _, err = self.pull("--pr")
        self.assertEqual((code, self.pushed()), (1, "by a teammate"))
        self.assertIn("rejected", err)

        # the advice works, and keeps the merge
        self.assertIn("merge them into that branch first. Try again with `nightshift pull x --pr`", err)
        self.git(self.mine, "checkout", "-q", BRANCH)
        self.git(self.mine, "merge", "-q", "-m", "merged", "origin/" + BRANCH)
        self.git(self.mine, "checkout", "-q", "main")
        self.assertEqual((self.pull("--pr")[0], self.pushed()), (0, "merged"))

    def tip(self):
        return self.git(self.mine, "log", "-1", "--format=%s", BRANCH)

    def test_pull_never_drops_a_commit_of_the_user(self):
        self.work("session 1")
        self.assertEqual((self.pull()[0], self.tip()), (0, "session 1"))
        self.git(self.sandbox, "commit", "-q", "--allow-empty", "--amend", "-m", "session 1, rewritten")
        self.assertEqual((self.pull()[0], self.tip()), (0, "session 1, rewritten"))   # only the agent's own work is replaced

        self.git(self.mine, "checkout", "-q", BRANCH)
        self.git(self.mine, "commit", "-q", "--allow-empty", "-m", "mine")
        self.git(self.mine, "checkout", "-q", "main")
        self.assertEqual((self.pull()[0], self.tip()), (0, "mine"))                   # the shift has nothing new
        self.work("session 2")
        for _ in range(2):
            code, _, err = self.pull()
            self.assertEqual((code, self.tip()), (1, "mine"))
        advice, = [line.strip() for line in err.splitlines() if "git merge" in line]
        subprocess.run(advice.replace("git merge", "git merge -q --no-edit"), shell=True, cwd=str(self.mine), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        merged = self.git(self.mine, "rev-parse", BRANCH)
        self.assertEqual(self.pull()[0], 0)
        self.assertEqual(self.git(self.mine, "rev-parse", BRANCH), merged)

    def other_project(self):
        """The shift becomes one of a project that has nothing to do with this repository."""
        self.sandbox = self.sandbox.parent / "other"
        self.git(self.sandbox.parent, "init", "-q", "-b", BRANCH, str(self.sandbox))
        self.work("private")
        start = self.state["base_sha"] = self.git(self.sandbox, "rev-parse", "HEAD")
        self.work("session 1")
        return start

    def test_a_shift_of_another_project_is_not_pushed(self):
        start = self.other_project()
        for record in ({"upstream_sha": start}, {}):          # started here, or by a teammate
            self.record(**record)
            for _ in range(2):                                # the first try leaves its commits in the repository
                code, _, err = self.pull("--pr")
                self.assertEqual((code, self.pushed(), self.gh_calls("create")), (1, "", []))
                self.assertIn("Nothing was pushed", err)
        self.git(self.mine, "branch", "nightshift/earlier", BRANCH)     # another shift of that project was pulled before
        self.assertEqual((self.pull("--pr")[0], self.pushed()), (1, ""))

    def test_a_shift_from_uncommitted_changes_or_of_a_teammate_is_pushed(self):
        self.work("WIP on main")
        self.state["base_sha"] = self.git(self.sandbox, "rev-parse", "HEAD")
        self.work("session 1")
        self.record()
        self.assertEqual((self.pull("--pr")[0], self.pushed()), (0, "session 1"))

    def test_tags_of_the_sandbox_go_nowhere(self):
        self.work("session 1")
        self.git(self.sandbox, "tag", "-a", "-m", "t", "v9.9.9")
        self.git(self.mine, "config", "push.followTags", "true")
        self.git(self.mine, "tag", "-a", "-m", "mine", "v1", "main")    # the user's own tag is not for this push either
        self.bundle_extra = ["v9.9.9"]
        self.assertEqual(self.pull("--pr")[0], 0)
        self.assertEqual((self.git(self.mine, "tag"), self.git(self.origin, "tag"), self.pushed()), ("v1", "", "session 1"))

    def test_a_pull_request_of_a_fork_is_not_the_one_of_the_shift(self):
        self.work("session 1")
        (self.bin / "prs").write_text(json.dumps({BRANCH: "https://github.com/o/r/pull/666"}))
        (self.bin / "FORKS").write_text("")
        code, out, _ = self.pull("--pr")
        self.assertEqual((code, len(self.gh_calls("create"))), (0, 1))
        self.assertIn("Opened a draft pull request: " + URL, out)

    def test_the_text_never_claims_more_than_was_fetched(self):
        self.work("half done")
        self.state.update(status="running", reason="", checks=[{"cmd": "make test", "passed": True}])
        pull = core.pull

        def and_then_it_ends(*args):
            res = pull(*args)
            self.work("last session")
            self.state.update(status="succeeded", reason="all checks pass")
            return res
        with mock.patch.object(core, "pull", and_then_it_ends):
            self.assertEqual(self.pull("--pr")[0], 0)
        self.assertEqual(self.pushed(), "half done")
        self.assertIn("has not succeeded: running", self.created()[1])
        self.assertIn("can be older than the last commit", self.created()[1])

    def test_text_from_the_sandbox_mentions_nobody_and_is_no_option(self):
        self.work("session 1")
        self.record()                                    # a teammate's shift: the goal comes from the sandbox, too
        self.state.update(goal="--web @boss\x00\u202e " + "long " * 50 + "\nmore for @team", summary="cc @octocat &#64;octocat &commat;octocat",
                          reason="ask @lead", checks=[{"cmd": "true @cmd", "passed": True}], criteria=[{"text": "@crit", "passed": True}])
        self.assertEqual(self.pull("--pr")[0], 0)
        title, body = self.created()
        self.assertTrue(title.startswith("--web @\u200bboss long"), title)
        self.assertLess(len(title), 80)
        self.assertNotIn("\u202e", title)
        self.assertNotRegex(title + body, r"@(?!\u200b)|&#64;|&commat;")
        for name in ("team", "octocat", "lead", "cmd", "crit"):
            self.assertIn("@\u200b" + name, body)

    def test_a_shift_that_did_not_succeed_says_so(self):
        self.work("session 1")
        self.state.update(status="out_of_budget", reason="time is up")
        code, out, _ = self.pull("--pr")
        self.assertEqual(code, 0)
        self.assertIn("not succeeded: out of budget", out)
        self.assertIn("not succeeded: out of budget", self.created()[1])

    def test_an_archive_is_no_pull_request(self):
        code, _, err = self.pull("--pr", "--archive", "out.tar.gz")
        self.assertEqual(code, 2)
        self.assertRegex(err, "--archive.* not allowed with .*--pr")


if __name__ == "__main__":
    unittest.main()
