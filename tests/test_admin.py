"""Tests for the files an admin applies to a shared cluster: docs/kubernetes-*.yaml and docs/eks/.

The cleanup script runs as it stands in its YAML file, against a small API server. The last class applies the
files to a real cluster (see CONTRIBUTING.md), in a namespace of its own that it deletes."""
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from nightshift import kube

DOCS = Path(__file__).resolve().parent.parent / "docs"
CLEANUP = (DOCS / "kubernetes-cleanup.yaml").read_text()
CONTEXT = os.environ.get("NIGHTSHIFT_E2E_CONTEXT") if os.environ.get("NIGHTSHIFT_E2E") else None


def ago(days):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))


class FakeAPI(BaseHTTPRequestHandler):
    """Lists, gets and deletes the objects in `server.objects`, a dict of (resource, name)."""

    def answer(self):
        url = urlparse(self.path)
        path = re.fullmatch(r"/(?:api/v1|apis/batch/v1)/namespaces/team/([a-z]+)(?:/([^/]+))?", url.path)
        self.server.calls.append((self.command, *path.groups()))
        self.server.meanwhile(self.command, *path.groups())
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        resource, name = path.groups()
        if self.server.broken == (self.command, resource):
            code, res = 500, {}
        elif self.headers["Authorization"] != "Bearer secret-token":
            code, res = 401, {}
        elif name is None:
            key, _, value = parse_qs(url.query)["labelSelector"][0].partition("=")
            items = [o for (kind, _), o in self.server.objects.items() if kind == resource]
            code, res = 200, {"items": [o for o in items if o["metadata"]["labels"].get(key) in ([value] if value else self.server.ids)]}
        elif (resource, name) not in self.server.objects:
            code, res = 404, {}
        else:
            code, res = 200, self.server.objects[resource, name]
            if self.command == "DELETE":
                options = json.loads(body or b"{}")
                if options.get("preconditions", {}).get("resourceVersion", res["metadata"]["resourceVersion"]) != res["metadata"]["resourceVersion"]:
                    code, res = 409, {}
                else:
                    del self.server.objects[resource, name]
                    self.server.policies[resource] = options.get("propagationPolicy")
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(res).encode())

    do_GET = do_DELETE = answer

    def log_message(self, *args):
        pass


class CleanupCase(unittest.TestCase):
    def setUp(self):
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
        self.api.objects, self.api.ids, self.api.calls, self.api.policies, self.api.broken = {}, set(), [], {}, None
        self.api.meanwhile = lambda *call: None   # what others do in the cluster just before a call is answered
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

    def add(self, resource, run_id, created, suffix="", **more):
        name = "nightshift-" + run_id + suffix
        self.api.ids.add(run_id)
        self.api.objects[resource, name] = dict(
            {"metadata": {"name": name, "labels": {kube.LABEL: run_id}, "creationTimestamp": ago(created), "resourceVersion": "1"}}, **more)

    def shift(self, run_id, created, ended=None, condition="Complete"):
        """A shift as nightshift leaves it. `created` and `ended` are days ago; without `ended` it still runs."""
        for resource in ("secrets", "configmaps", "persistentvolumeclaims"):
            self.add(resource, run_id, created)
        self.add("pods", run_id, created, "-x7k2p")
        done = [{"type": condition, "status": "True", "lastTransitionTime": ago(ended)}] if ended is not None else []
        self.add("jobs", run_id, created, status={"conditions": [{"type": "Suspended", "status": "False", "lastTransitionTime": ago(created)}] + done})

    def clean(self, keep_days="14"):
        """Run the script of the CronJob. Returns its exit code and output."""
        script = textwrap.dedent(re.search(r"args:\n +- \|\n(.*)", CLEANUP, re.S).group(1))
        with tempfile.TemporaryDirectory() as login:
            Path(login, "token").write_text("secret-token")
            Path(login, "namespace").write_text("team")
            self.assertIn("/var/run/secrets/kubernetes.io/serviceaccount/", script)
            script = script.replace("/var/run/secrets/kubernetes.io/serviceaccount/", login + "/").replace("https://", "http://")
            # plain HTTP needs no certificate; the test on a real cluster covers TLS
            script = "import ssl; ssl.create_default_context = lambda cafile: None\n" + script
            env = dict(os.environ, KEEP_DAYS=keep_days, KUBERNETES_SERVICE_HOST="127.0.0.1", no_proxy="*",
                       KUBERNETES_SERVICE_PORT=str(self.api.server_port))
            proc = subprocess.run([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return proc.returncode, proc.stdout.decode()

    def left(self):
        """The shifts of which anything is left."""
        return {o["metadata"]["labels"][kube.LABEL] for o in self.api.objects.values()}

    def test_only_shifts_that_ended_long_ago_are_deleted(self):
        self.shift("old-1", created=30, ended=29)
        self.shift("crashed-1", created=30, ended=15, condition="Failed")
        self.shift("recent-1", created=30, ended=13)
        self.shift("resumed-1", created=1, ended=0.5)
        self.add("persistentvolumeclaims", "resumed-1", 30)          # an old volume with a new Job
        self.shift("running-1", created=30)
        code, out = self.clean()
        self.assertEqual((code, self.left()), (0, {"recent-1", "resumed-1", "running-1"}), out)
        self.assertIn("deleting shift old-1", out)
        self.assertIn("deleted 2 shift(s)", out)
        self.assertNotIn("recent-1", out)
        self.assertEqual(self.api.policies["jobs"], "Background")    # else the API may leave the pods of the Job

    def test_without_a_job_the_volume_and_the_pods_tell_the_age(self):
        for run_id in ("stopped-1", "read-1", "noted-1"):
            self.add("persistentvolumeclaims", run_id, 30)
        self.add("persistentvolumeclaims", "new-1", 2)
        self.add("pods", "stopped-1", 29, "-io")
        self.add("pods", "read-1", 1, "-io")
        self.api.objects["persistentvolumeclaims", "nightshift-noted-1"]["metadata"]["managedFields"] = [{"time": ago(1)}, {}]
        code, out = self.clean()
        self.assertEqual((code, self.left()), (0, {"read-1", "noted-1", "new-1"}), out)

    def test_a_finished_shift_that_is_being_read_or_resumed_is_kept(self):
        self.shift("old-1", created=30, ended=29)
        self.add("pods", "old-1", 0, "-io")
        self.assertEqual(self.clean()[0], 0)
        self.assertEqual(len(self.api.objects), 6)

    def test_the_volume_goes_last_so_that_the_next_cleanup_finishes_an_interrupted_one(self):
        self.shift("old-1", created=30, ended=29)
        for resource in ("configmaps", "persistentvolumeclaims"):
            self.api.broken = ("DELETE", resource)
            self.assertNotEqual(self.clean()[0], 0)
            self.assertIn(("persistentvolumeclaims", "nightshift-old-1"), self.api.objects)
        self.assertEqual(len(self.api.objects), 1)
        self.api.broken = None
        self.assertEqual((self.clean()[0], self.left()), (0, set()))

    def test_a_shift_that_is_resumed_during_the_cleanup_keeps_its_volume(self):
        volume = ("persistentvolumeclaims", "nightshift-old-1")
        for moment, left in ((("GET", "jobs", "nightshift-old-1"), 5), (("DELETE",) + volume, 1)):
            with self.subTest(moment):
                self.shift("old-1", created=30, ended=29)
                self.shift("old-2", created=30, ended=29)

                def resume(*call):
                    if call == moment:
                        self.api.objects[volume]["metadata"]["resourceVersion"] = "2"
                self.api.meanwhile = resume
                code, out = self.clean()
                self.assertEqual((code, self.left(), len(self.api.objects)), (0, {"old-1"}, left), out)
                self.assertIn(volume, self.api.objects)
                self.assertIn("deleted 1 shift(s)", out)

    def test_an_error_of_the_api_is_an_error_of_the_cleanup(self):
        self.shift("old-1", created=30, ended=29)
        for broken in (("GET", "persistentvolumeclaims"), ("GET", "jobs"), ("GET", "pods")):
            self.api.broken = broken
            self.assertNotEqual(self.clean()[0], 0, broken)
            self.assertEqual(len(self.api.objects), 5)               # nothing is deleted on a guess
        self.api.broken = None
        self.assertNotEqual(self.clean(keep_days="-1")[0], 0)
        self.assertEqual(len(self.api.objects), 5)

    def test_other_objects_of_the_namespace_are_left_alone(self):
        self.shift("old-1", created=30, ended=29)
        self.add("persistentvolumeclaims", "new-1", 1)
        self.add("persistentvolumeclaims", "new-1", 30, "-copy")     # somebody's own volume, with the label of a shift
        self.api.objects["secrets", "nightshift-credentials"] = {"metadata": {"labels": {}, "creationTimestamp": ago(90)}}
        self.assertEqual(self.clean()[0], 0)
        self.assertEqual(sorted(self.api.objects), [
            ("persistentvolumeclaims", "nightshift-new-1"), ("persistentvolumeclaims", "nightshift-new-1-copy"), ("secrets", "nightshift-credentials")])

    def test_the_role_grants_what_the_script_does_and_no_more(self):
        self.shift("old-1", created=30, ended=29)
        self.clean()
        used = {("delete" if method == "DELETE" else "get" if name else "list", resource) for method, resource, name in self.api.calls}
        granted = {(verb, resource) for resources, verbs in re.findall(r"resources: \[(.*?)\]\n\s+verbs: \[(.*?)\]", CLEANUP)
                   for verb in verbs.split(", ") for resource in resources.split(", ")}
        self.assertEqual(used, granted)


class ProfileCase(unittest.TestCase):
    """docs/eks/team.json, the profile that members join."""
    PROFILE = json.loads((DOCS / "eks" / "team.json").read_text())

    def test_a_shift_lands_on_the_nodes_and_the_storage_of_the_kit(self):
        pool, storage = ((DOCS / "eks" / name).read_text() for name in ("nodepool.yaml", "storageclass.yaml"))
        label = re.search(r"\n      labels:\n        (\S+): (\S+)\n", pool).groups()
        taint = re.search(r"\n      taints:\n        - key: (\S+)\n          value: (\S+)\n          effect: (\S+)\n", pool).groups()
        machine = kube.KubeMachine(**self.PROFILE)
        size = dict(machine.sandbox_size({}), image="x")
        objects = {o["kind"]: o["spec"] for o in machine.objects("a-1", size, {}, {}) if "spec" in o}
        pod = objects["Job"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], dict([label]))
        self.assertEqual(pod["tolerations"], [dict(zip(("key", "value", "effect"), taint), operator="Equal")])
        self.assertEqual(objects["PersistentVolumeClaim"]["storageClassName"], re.search(r"\n  name: (\S+)\n", storage).group(1))
        self.assertIn("\n  name: %s\n" % machine.namespace, (DOCS / "kubernetes-namespace.yaml").read_text())

    def test_the_profile_uses_the_role_and_holds_no_secret(self):
        self.assertEqual(self.PROFILE["pod_patch"], {"serviceAccountName": "nightshift-bedrock"})
        self.assertEqual(set(self.PROFILE["env"]), {"CLAUDE_CODE_USE_BEDROCK", "AWS_REGION"})
        self.assertEqual(set(self.PROFILE), {"name", "context", "namespace", "storage_class", "node_selector", "tolerations",
                                             "size", "env", "pod_patch"})


@unittest.skipUnless(CONTEXT, "set NIGHTSHIFT_E2E=1 and NIGHTSHIFT_E2E_CONTEXT to run (needs a cluster)")
class ClusterCase(unittest.TestCase):
    NAMESPACE = "nightshift-e2e-%d-admin" % os.getpid()

    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(cls.kubectl, "delete", "namespace", cls.NAMESPACE, "--ignore-not-found")
        for name in ("kubernetes-namespace.yaml", "kubernetes-cleanup.yaml"):
            text = (DOCS / name).read_text().replace("namespace: nightshift\n", "namespace: %s\n" % cls.NAMESPACE).replace(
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
