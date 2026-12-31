"""Complete shifts in a real sandbox, driven through the CLI. Enable with NIGHTSHIFT_E2E=1.
By default the sandbox is Docker on this computer. With NIGHTSHIFT_E2E_CONTEXT=<kube context>
it is a pod in that cluster (CI uses kind clusters), and what only a real cluster can show is
tested too. The cluster tests work in namespaces of their own and delete them."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from nightshift import kube

REPO = Path(__file__).resolve().parent.parent
IMAGE = os.environ.get("NIGHTSHIFT_E2E_IMAGE", "python:3.12")
CONTEXT = os.environ.get("NIGHTSHIFT_E2E_CONTEXT")
ENDED = ("succeeded", "failed", "stalled", "out_of_budget", "blocked", "stopped", "lost")


class E2ECase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.env = dict(os.environ, NIGHTSHIFT_HOME=self.home, PYTHONPATH=str(REPO), NO_COLOR="1")

    def cli(self, *args, cwd=None):
        proc = subprocess.run([sys.executable, "-m", "nightshift"] + list(args), env=self.env, cwd=cwd,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout.decode()
        self.assertEqual(proc.returncode, 0, out)
        return out

    def wait_until(self, what, test, timeout=600):
        deadline = time.time() + timeout
        while True:
            value = test()
            if value:
                return value
            self.assertLess(time.time(), deadline, "timed out waiting for " + what)
            time.sleep(3)

    def status(self, *rid):
        return json.loads(self.cli("status", "--json", *rid))

    def wait_ended(self, *rid):
        def ended():
            st = self.status(*rid)
            return st if st["status"] in ENDED else None
        return self.wait_until("the shift to end", ended)

    def demo_round_trip(self, on):
        """Start the demo shift, wait for it, and bring its result home."""
        out = self.cli("demo", "--on", on, "--image", IMAGE)
        repo = [l.split(":", 1)[1].strip() for l in out.splitlines() if "Demo repository" in l][0]
        # as a person would: follow to the end, then ask at once, while the sandbox is still going away
        self.assertIn("succeeded  all checks pass", self.cli("logs", "-f"))
        st = self.status()
        self.assertEqual(st["status"], "succeeded", self.cli("logs"))
        self.assertEqual(st["iteration"], 3)
        report = Path(self.cli("report").strip())
        self.assertIn("Goal achieved", report.read_text())
        self.assertIn("Report written", self.cli("logs", "-f"))  # returns: the shift has ended
        self.assertIn("Fetched 3 commit(s)", self.cli("pull", cwd=repo))
        subprocess.run(["git", "merge", "-q", st["branch"]], cwd=repo, check=True)
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], cwd=repo, check=True)
        self.cli("rm", st["id"])
        self.assertEqual(json.loads(self.cli("ls", "--on", on, "--json")), [])


@unittest.skipUnless(os.environ.get("NIGHTSHIFT_E2E") and not CONTEXT, "set NIGHTSHIFT_E2E=1 to run (needs Docker)")
class DockerShift(E2ECase):
    def test_demo_shift_end_to_end(self):
        self.demo_round_trip("local")

    def test_links_in_a_sandbox_do_not_reach_files_of_the_machine(self):
        outside = Path(self.home).resolve() / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("HOST FILE\n")
        agent = ("cd /nightshift; ln -sfn {0}/secret.txt inbox.jsonl; ln -sfn {0}/secret.txt iterations/001/agent.log; "
                 "mv workspace moved && ln -s {0} workspace; touch /workspace/done").format(outside)
        self.cli("run", "Reach the machine", "--on", "local", "--image", IMAGE, "--no-repo", "--agent-cmd", agent,
                 "--done-when", "test -f done", "--budget", "10m")
        rid = self.wait_ended()["id"]
        try:
            self.assertNotIn("HOST FILE", self.cli("logs", "--session", "1"))
            subprocess.run([sys.executable, "-m", "nightshift", "tell", "hello", "--id", rid], env=self.env)  # may refuse
            self.cli("resume", rid)
            self.assertEqual(self.wait_ended()["status"], "succeeded", self.cli("logs"))
            self.assertEqual({p.name: p.read_text() if p.is_file() else None for p in outside.iterdir()},
                             {"secret.txt": "HOST FILE\n"})
        finally:
            self.cli("rm", rid)


@unittest.skipUnless(os.environ.get("NIGHTSHIFT_E2E") and CONTEXT, "set NIGHTSHIFT_E2E=1 and NIGHTSHIFT_E2E_CONTEXT to run")
class ClusterShift(E2ECase):
    NAMESPACE = "nightshift-e2e-%d" % os.getpid()   # of this process: tests can run at the same time
    TEAM = NAMESPACE + "-team"

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["kubectl", "--context", CONTEXT, "delete", "namespace", cls.NAMESPACE, cls.TEAM, "--ignore-not-found"],
                       stdout=subprocess.DEVNULL)

    def kubectl(self, *args, stdin=None):
        proc = subprocess.run(["kubectl", "--context", CONTEXT] + list(args), input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        return proc.stdout.decode()

    def add_cluster(self):
        self.cli("cluster", "add", "e2e", "--context", CONTEXT, "--namespace", self.NAMESPACE, "--create-namespace",
                 "--cpu", "0.5", "--memory", "512m", "--storage", "1g", "--image", IMAGE)

    def run_agent(self, goal, script, *options):
        """A shift without a repository whose agent is a shell script. Done when done.txt exists."""
        rec = self.cli("run", "--json", "--no-repo", "--goal", goal, "--agent-cmd", script, "-d", "test -f done.txt",
                       "--budget", "15m", *options)
        rid = json.loads(rec[rec.index("{"):])["id"]
        self.addCleanup(lambda: self.cli("rm", rid))
        return rid

    def shift_pod(self, rid):
        return self.kubectl("-n", self.NAMESPACE, "get", "pods", "-l", "nightshift.run=%s,nightshift.role=shift" % rid,
                            "--field-selector", "status.phase=Running", "-o", "name").strip().split("/")[-1]

    def test_demo_shift_end_to_end(self):
        self.add_cluster()
        self.demo_round_trip("e2e")

    def test_a_shift_submitted_with_kubectl(self):
        self.add_cluster()
        proc = subprocess.run([sys.executable, "-m", "nightshift", "demo", "--on", "e2e", "--image", IMAGE, "--manifest"], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        repo = [l.split(":", 1)[1].strip() for l in proc.stderr.decode().splitlines() if "Demo repository" in l][0]
        self.kubectl("create", "-f", "-", stdin=proc.stdout)
        st = self.wait_ended()                              # nightshift finds it although it did not start it
        self.assertEqual((st["status"], st["iteration"]), ("succeeded", 3))
        self.assertIn("Goal achieved", Path(self.cli("report").strip()).read_text())
        self.assertIn(" commit(s)", self.cli("pull", st["id"], cwd=repo))
        self.assertTrue(self.kubectl("-n", self.NAMESPACE, "logs", "job/nightshift-" + st["id"]).count("Found it"))
        self.cli("rm", st["id"])
        self.assertEqual(self.kubectl("-n", self.NAMESPACE, "get", "configmaps", "-l", "nightshift.run", "-o", "name").strip(), "")

    def test_a_joined_cluster_shapes_every_shift(self):
        self.add_cluster()   # makes the namespace
        profile = Path(self.home) / "team.json"
        profile.write_text(json.dumps({
            "name": "e2e", "context": CONTEXT, "namespace": self.NAMESPACE, "image": IMAGE, "size": {"cpu": "0.5", "memory": "512m", "storage": "1g"},
            "env": {"CLAUDE_CODE_USE_BEDROCK": "1", "NOTE": "$(CLAUDE_CODE_USE_BEDROCK) $$ \u00fc"}, "pod_patch": {"container": {"env": [{"name": "PATCHED", "value": "yes"}]}}}))
        self.cli("cluster", "join", "--replace", str(profile))
        (Path(self.home) / "env").write_text("CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-personal\n")
        self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="user.email", GIT_CONFIG_VALUE_0="ada@example.com")
        test = "[ -z \"$CLAUDE_CODE_OAUTH_TOKEN\" ] && [ \"$CLAUDE_CODE_USE_BEDROCK $PATCHED $NOTE\" = '1 yes $(CLAUDE_CODE_USE_BEDROCK) $$ \u00fc' ] && touch done.txt"
        rid = self.run_agent("Look around", test, "--max-sessions", "1")
        self.assertEqual(self.wait_ended(rid)["status"], "succeeded", self.cli("logs", rid))
        self.assertEqual(self.status(rid)["owner"], "ada")
        found = lambda: sorted(set(self.kubectl("-n", self.NAMESPACE, "get", "secret,pvc,configmap,job,pod", "-l", "nightshift.owner=ada",
                                                "-o", "jsonpath={range .items[*]}{.kind}{'\\n'}{end}").split()))
        self.assertEqual(found(), ["Job", "PersistentVolumeClaim", "Pod", "Secret"])
        secret = json.loads(self.kubectl("-n", self.NAMESPACE, "get", "secret", "nightshift-" + rid, "-o", "json"))
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", secret["data"])

        # the same from a manifest, in a namespace that has no Secret for it
        proc = subprocess.run([sys.executable, "-m", "nightshift", "run", "Look again", "--no-repo", "--agent-cmd", test, "-d", "test -f done.txt",
                               "--max-sessions", "1", "--manifest"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.kubectl("create", "-f", "-", stdin=proc.stdout)
        rid = [r["id"] for r in json.loads(self.cli("ls", "--json")) if r["id"] != rid][0]
        self.addCleanup(lambda: self.cli("rm", rid))
        self.assertEqual(self.wait_ended(rid)["status"], "succeeded", self.cli("logs", rid))
        self.assertIn("ConfigMap", found())

    def test_a_drained_node_does_not_end_the_shift(self):
        self.add_cluster()
        rid = self.run_agent("Survive", '[ "$NIGHTSHIFT_SESSION" = 1 ] && { echo half > half.txt; sleep 600; }; cp half.txt done.txt')
        self.wait_until("session 1", lambda: self.status(rid).get("iteration"))
        time.sleep(2)
        pod = self.shift_pod(rid)
        eviction = {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": pod, "namespace": self.NAMESPACE}}
        self.kubectl("create", "--raw", "/api/v1/namespaces/%s/pods/%s/eviction" % (self.NAMESPACE, pod), "-f", "-",
                     stdin=json.dumps(eviction).encode())
        st = self.wait_ended(rid)
        self.assertEqual((st["status"], st["iteration"], st["iterations"][0]["status"]), ("succeeded", 2, "interrupted"))

    def test_running_out_of_memory_is_reported_and_a_bigger_resume_finishes(self):
        self.add_cluster()
        eat = "python3 -c \"x = bytearray(700 * 2**20); x[::4096] = b'1' * len(x[::4096]); open('done.txt', 'w')\""
        rid = self.run_agent("Need memory", eat)
        # where the kernel kills only the process the runner lives on; elsewhere it takes the whole pod, several times
        st = self.wait_ended(rid)
        self.assertEqual(st["status"], "failed", st)
        self.assertIn("ran out of memory", st["reason"])
        self.assertIn("ran out of memory", Path(self.cli("report", rid).strip()).read_text())
        self.cli("resume", rid, "--memory", "1500m", "-b", "10m")
        self.assertEqual(self.wait_ended(rid)["status"], "succeeded")

    def test_credentials_stay_in_the_secret_and_can_be_replaced(self):
        self.add_cluster()
        script = 'case "$TOKEN" in renewed-*) touch done.txt;; *) touch "try-$NIGHTSHIFT_SESSION";; esac'
        rid = self.run_agent("Use the token", script, "--max-sessions", "1", "-e", "TOKEN=expired-4711", "-e", "NOTE=\u00fc \U0001f319 \"quoted\"")
        self.assertEqual(self.wait_ended(rid)["status"], "out_of_budget")
        secret = json.loads(self.kubectl("-n", self.NAMESPACE, "get", "secret", "nightshift-" + rid, "-o", "json"))
        self.assertIn("TOKEN", secret["data"])
        self.assertEqual(base64.b64decode(secret["data"]["NOTE"]).decode(), "\u00fc \U0001f319 \"quoted\"")
        self.assertNotIn("expired-4711", json.dumps(secret["metadata"]))
        argv = [sys.executable, "-c", "from nightshift import core; m, r = core.find_run(%r); "
                "print(m.sh(r, 'ls /workspace; env')[1])" % rid]
        seen = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertIn("try-1", seen)                       # the workspace is where `nightshift shell` opens
        self.assertNotIn("expired-4711", seen)             # the pod that only reads files gets no credentials
        self.cli("resume", rid, "-e", "TOKEN=renewed-4711", "-b", "5m")
        self.assertEqual(self.wait_ended(rid)["status"], "succeeded")

    def test_a_namespace_that_forbids_the_sandbox_is_an_error_at_once(self):
        self.add_cluster()
        self.kubectl("label", "--overwrite", "namespace", self.NAMESPACE, "pod-security.kubernetes.io/enforce=restricted")
        try:
            proc = subprocess.run([sys.executable, "-m", "nightshift", "run", "--no-repo", "--goal", "x", "--agent-cmd", "true"],
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("violates PodSecurity", proc.stdout.decode())
            self.assertEqual(json.loads(self.cli("ls", "--on", "e2e", "--json")), [])
        finally:
            self.kubectl("label", "namespace", self.NAMESPACE, "pod-security.kubernetes.io/enforce-")

    def test_a_team_member_needs_only_the_documented_role(self):
        manifest = (REPO / "docs" / "kubernetes-namespace.yaml").read_text()
        manifest = manifest.replace("namespace: nightshift\n", "namespace: %s\n" % self.TEAM).replace(
            "kind: Namespace\nmetadata:\n  name: nightshift\n", "kind: Namespace\nmetadata:\n  name: %s\n" % self.TEAM).replace(
            "  - kind: Group              # change this to your team's group or users\n    name: nightshift-users\n"
            "    apiGroup: rbac.authorization.k8s.io\n", "  - {kind: ServiceAccount, name: member, namespace: %s}\n" % self.TEAM)
        self.assertIn("ServiceAccount", manifest)
        self.kubectl("apply", "-f", "-", stdin=manifest.encode())
        self.kubectl("-n", self.TEAM, "create", "serviceaccount", "member")
        config = json.loads(self.kubectl("config", "view", "--raw", "--minify", "-o", "json"))
        config["users"] = [{"name": "member", "user": {"token": self.kubectl("-n", self.TEAM, "create", "token", "member").strip()}}]
        config["contexts"] = [{"name": "member", "context": {"cluster": config["clusters"][0]["name"], "user": "member"}}]
        config["current-context"] = "member"
        path = Path(self.home) / "kubeconfig"
        path.write_text(json.dumps(config))
        self.env["KUBECONFIG"] = str(path)
        out = self.cli("cluster", "add", "team", "--context", "member", "--namespace", self.TEAM,
                       "--cpu", "0.5", "--memory", "512m", "--storage", "1g")
        self.assertNotIn("may not", out)
        self.demo_round_trip("team")


@unittest.skipUnless(os.environ.get("NIGHTSHIFT_E2E") and CONTEXT, "set NIGHTSHIFT_E2E=1 and NIGHTSHIFT_E2E_CONTEXT to run")
class AdminFiles(unittest.TestCase):
    """docs/kubernetes-*.yaml, as an admin applies them."""
    NAMESPACE = "nightshift-e2e-%d-admin" % os.getpid()

    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(cls.kubectl, "delete", "namespace", cls.NAMESPACE, "--ignore-not-found")
        for name in ("kubernetes-namespace.yaml", "kubernetes-cleanup.yaml"):
            text = (REPO / "docs" / name).read_text().replace("namespace: nightshift\n", "namespace: %s\n" % cls.NAMESPACE).replace(
                "kind: Namespace\nmetadata:\n  name: nightshift\n", "kind: Namespace\nmetadata:\n  name: %s\n" % cls.NAMESPACE)
            cls.kubectl("apply", "-f", "-", stdin=text)
        cls.machine = kube.KubeMachine("e2e", context=CONTEXT, namespace=cls.NAMESPACE)

    @staticmethod
    def kubectl(*args, stdin=None):
        proc = subprocess.run(["kubectl", "--context", CONTEXT, *args], input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if proc.returncode:
            raise AssertionError(proc.stderr)
        return proc.stdout

    def inside(self, *args, **kw):
        return self.kubectl("-n", self.NAMESPACE, *args, **kw)

    def start(self, run_id, command):
        """A shift as kube.py makes it, whose sandbox runs `command` instead of the runner."""
        opts = {"cpu": "0.1", "memory": "64m", "storage": "100m", "pod_patch": {"container": {"command": ["sh", "-c", command]}}}
        size = dict(self.machine.sandbox_size(opts), image="python:3.12-slim")
        self.machine.create(self.machine.objects(run_id, size, {"A": "b"}, opts), "Starting")

    def test_the_limits_admit_a_shift_and_refuse_one_that_is_too_big(self):
        def ask(**opts):
            size = dict(self.machine.sandbox_size(opts), image="x")
            self.machine.preflight("a-1", size, self.machine.objects("a-1", size, {}, opts))
        ask()
        ask(cpu="32", memory="128g", storage="500g", gpus="2")
        for opts, reason in (({"cpu": "33"}, "maximum cpu"), ({"memory": "129g"}, "maximum memory"),
                             ({"storage": "501g"}, "maximum storage"), ({"gpus": "3"}, "exceeded quota")):
            with self.subTest(opts), self.assertRaisesRegex(kube.NightshiftError, reason):
                ask(**opts)
        io = kube.io_manifest("a-1", dict(self.machine.sandbox_size({"gpus": "1"}), image="x"), self.machine)
        self.machine.create([io], "Reading", dry_run=True)

    def test_the_cleanup_deletes_what_ended_and_keeps_what_runs(self):
        self.start("ended-1", "true")
        self.start("running-1", "sleep 600")
        self.inside("wait", "--for=condition=complete", "job/nightshift-ended-1", "--timeout=180s")
        self.inside("wait", "--for=condition=ready", "pod", "-l", "nightshift.run=running-1", "--timeout=180s")
        self.inside("create", "job", "keeps", "--from=cronjob/nightshift-cleanup")
        self.inside("wait", "--for=condition=complete", "job/keeps", "--timeout=180s")
        self.assertEqual(self.inside("logs", "job/keeps"), "deleted 0 shift(s) that ended more than 14 days ago\n")
        self.inside("set", "env", "cronjob/nightshift-cleanup", "KEEP_DAYS=0")
        self.inside("create", "job", "deletes", "--from=cronjob/nightshift-cleanup")
        self.inside("wait", "--for=condition=complete", "job/deletes", "--timeout=180s")
        self.assertRegex(self.inside("logs", "job/deletes"), r"^deleting shift ended-1, .*\ndeleted 1 shift\(s\)")
        for what in (["pvc/nightshift-ended-1"], ["pod", "-l", "nightshift.run=ended-1"]):
            self.inside("wait", "--for=delete", *what, "--timeout=60s")
        everything = ["get", "pvc,job,secret,pod", "-o", "name", "-l"]
        self.assertEqual(self.inside(*everything, "nightshift.run=ended-1"), "")
        self.assertEqual(len(self.inside(*everything, "nightshift.run=running-1").split()), 4)
        self.assertEqual(self.inside("get", "pod", "-l", "nightshift.run=running-1", "-o", "jsonpath={.items[0].status.phase}"), "Running")


if __name__ == "__main__":
    unittest.main()
