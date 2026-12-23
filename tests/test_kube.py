"""Tests for the Kubernetes backend. Manifests and state logic are tested directly; whole
shifts run against tests/fake_kubectl.py, where a pod is a local process running the real runner."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from nightshift import core, kube

REPO = Path(__file__).resolve().parent.parent


def cluster(**kw):
    return kube.KubeMachine("big", context="ctx", **kw)


class ManifestCase(unittest.TestCase):
    def test_sizes_are_read_in_docker_and_kubernetes_forms(self):
        self.assertEqual(core.parse_size("64g"), 64 * 2 ** 30)
        self.assertEqual(core.parse_size("64Gi"), 64 * 2 ** 30)
        self.assertEqual(core.fmt_size(core.parse_size("1.5g")), "1536Mi")
        self.assertEqual(core.parse_cpu("16"), "16")
        for bad in ("lots", "64", "-1g"):
            with self.assertRaises(core.NightshiftError):
                core.parse_size(bad)
        with self.assertRaises(core.NightshiftError):
            core.parse_cpu("0")

    def test_every_call_pins_the_registered_context(self):
        self.assertEqual(cluster(namespace="team").argv(["get", "pods"])[:5],
                         ["kubectl", "--context", "ctx", "--namespace", "team"])
        with self.assertRaises(core.NightshiftError):
            kube.KubeMachine("big")

    def test_job_is_sized_per_shift(self):
        m = cluster(node_selector={"pool": "agents"}, tolerations=[{"key": "spot", "operator": "Exists"}], size={"cpu": "4"})
        size = dict(m.sandbox_size({"memory": "64g", "gpus": "2"}), image="img:1")
        self.assertEqual((size["cpu"], size["memory"], size["gpus"]), ("4", "64Gi", 2))  # option > cluster default > built-in
        job = kube.job_manifest("fix-tests-ab12", size, m)
        pod = job["spec"]["template"]["spec"]
        c = pod["containers"][0]
        self.assertEqual(c["resources"]["requests"], {"cpu": "4", "memory": "64Gi"})
        self.assertEqual(c["resources"]["limits"], {"cpu": "4", "memory": "64Gi", "nvidia.com/gpu": "2"})
        self.assertEqual(pod["nodeSelector"], {"pool": "agents"})
        self.assertIn({"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}, pod["tolerations"])
        self.assertIn({"key": "spot", "operator": "Exists"}, pod["tolerations"])
        self.assertIs(pod["automountServiceAccountToken"], False)  # the sandbox gets no cluster credentials
        self.assertEqual(pod["restartPolicy"], "Never")
        self.assertEqual(job["metadata"]["name"], "nightshift-fix-tests-ab12")

    def test_pod_patch_reaches_pod_and_container(self):
        m = cluster()
        size = dict(m.sandbox_size({"pod_patch": {"runtimeClassName": "gvisor", "container": {"imagePullPolicy": "Always"}}}), image="i")
        pod = kube.job_manifest("x-1", size, m)["spec"]["template"]["spec"]
        self.assertEqual(pod["runtimeClassName"], "gvisor")
        self.assertEqual(pod["containers"][0]["imagePullPolicy"], "Always")
        self.assertEqual(pod["containers"][0]["name"], "sandbox")

    def test_options_of_the_other_backend_are_errors(self):
        with self.assertRaises(core.NightshiftError):
            cluster().prepare({"docker_args": ["--privileged"]}, print)
        with self.assertRaises(core.NightshiftError):
            cluster().sandbox_size({"gpus": "all"})
        with self.assertRaises(core.NightshiftError):
            core.DockerMachine("local").prepare({"storage": "10g"}, print)

    def test_default_image_follows_the_dockerfile(self):
        m = cluster()
        self.assertEqual(m.resolve_image(None, "FROM x", False, print), "ghcr.io/ccomkhj/nightshift-sandbox:" + core.dockerfile_hash("FROM x"))
        self.assertEqual(m.resolve_image("mine:1", "FROM x", True, print), "mine:1")
        with self.assertRaises(core.NightshiftError):
            m.resolve_image(None, "FROM x", True, print)  # a cluster cannot build the repository's Dockerfile

    def test_classify(self):
        def pod(phase, role="shift", **status):
            return {"metadata": {"name": "p-" + phase, "labels": {kube.ROLE: role, kube.LABEL: "r"}},
                    "status": dict(status, phase=phase)}
        job = {"metadata": {}, "status": {}}
        pending = pod("Pending", conditions=[{"type": "PodScheduled", "status": "False", "message": "0/3 nodes are available"}])
        self.assertEqual(kube.classify({"job": job, "pods": [pending]})["waiting"], "waiting for a node: 0/3 nodes are available")
        pulling = pod("Pending", containerStatuses=[{"state": {"waiting": {"reason": "ErrImagePull", "message": "not found"}}}])
        self.assertEqual(kube.classify({"job": job, "pods": [pulling]})["waiting"], "ErrImagePull not found")
        self.assertEqual(kube.classify({"job": job, "pods": [pod("Running")]})["pod"], "p-Running")
        oom = pod("Failed", containerStatuses=[{"state": {"terminated": {"reason": "OOMKilled"}}}])
        done = {"metadata": {}, "status": {"conditions": [{"type": "Failed", "status": "True"}]}}
        view = kube.classify({"job": done, "pods": [oom], "size": {"memory": "8Gi"}})
        self.assertIsNone(view["waiting"])
        self.assertIn("ran out of memory (limit 8Gi)", view["failure"])
        self.assertIn("--memory", view["failure"])
        # a finished pod means nothing is coming, even before the Job says so; an io pod is not the shift
        self.assertIsNone(kube.classify({"job": job, "pods": [pod("Succeeded"), pod("Running", role="io")]})["waiting"])
        self.assertIsNone(kube.classify({"job": job, "pods": [pod("Running", role="io")]})["pod"])


class FakeClusterCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.kube_dir = base / "kube"
        (base / "bin").mkdir()
        self.kube_dir.mkdir()
        shim = base / "bin" / "kubectl"
        shim.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, REPO / "tests" / "fake_kubectl.py"))
        shim.chmod(0o755)
        self._env = dict(os.environ)
        os.environ.update(NIGHTSHIFT_HOME=str(base / "home"), FAKE_KUBE_DIR=str(self.kube_dir), NO_COLOR="1",
                          PATH=str(base / "bin") + os.pathsep + os.environ["PATH"], PYTHONPATH=str(REPO))
        (core.home() / "env").write_text("FAKE_AGENT_PAUSE=0\n")
        self.cli("cluster", "add", "big", "--context", "ctx", "--memory", "4g")
        self.m = core.get_machine("big")

    def tearDown(self):
        for rid in list(self.m.groups()):
            self.m.remove(rid)
        os.environ.clear()
        os.environ.update(self._env)
        self.tmp.cleanup()

    def cli(self, *args, cwd=None, ok=True):
        proc = subprocess.run([sys.executable, "-m", "nightshift"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout.decode()
        if ok:
            self.assertEqual(proc.returncode, 0, out)
        return out

    def cli_split(self, *args, cwd=None):
        proc = subprocess.run([sys.executable, "-m", "nightshift"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return proc.returncode, proc.stdout.decode(), proc.stderr.decode()

    def wait_for(self, rid, statuses, timeout=90):
        deadline = time.time() + timeout
        while True:
            st = self.m.get_state(rid)
            if st["status"] in statuses:
                return st
            self.assertLess(time.time(), deadline, "shift is %s: %s" % (st["status"], (self.kube_dir / "pod.log").read_text()[-3000:]))
            time.sleep(0.5)

    def objects(self):
        return json.loads((self.kube_dir / "objects.json").read_text())

    def test_a_whole_shift_then_a_bigger_resume(self):
        out = self.cli("demo", "--on", "big")
        self.assertIn("Sandbox size: 2 CPU, 4Gi memory, 20Gi disk", out)   # cluster default, built-in defaults
        repo = [l.split(":", 1)[1].strip() for l in out.splitlines() if "Demo repository" in l][0]
        rid = json.loads(self.cli("ls", "--json"))[0]["id"]
        st = self.wait_for(rid, core.TERMINAL + ("lost",))
        self.assertEqual((st["status"], st["iteration"]), ("succeeded", 3), self.cli("logs"))

        # the pod is gone: the listing is served from the snapshot on the volume, files through an io pod
        listed = json.loads(self.cli("ls", "--json"))[0]
        self.assertEqual((listed["status"], listed["alive"], listed["machine"]), ("succeeded", False, "big"))
        pvc = self.objects()["PersistentVolumeClaim/nightshift-" + rid]
        self.assertEqual(json.loads(pvc["metadata"]["annotations"][kube.ANN_STATE])["status"], "succeeded")
        self.assertIn("Goal achieved", Path(self.cli("report").strip()).read_text())
        self.assertIn("Fetched 3 commit(s)", self.cli("pull", cwd=repo))
        subprocess.run(["git", "merge", "-q", st["branch"]], cwd=repo, check=True)
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], cwd=repo, check=True,
                       stderr=subprocess.DEVNULL)

        self.cli("resume", rid, "-b", "1m", "--memory", "16g", "--cpu", "8")
        self.wait_for(rid, ("running", "finishing", "succeeded"))
        objs = self.objects()
        self.assertNotIn("Pod/nightshift-%s-io" % rid, objs)                # the volume was handed back to the shift
        limits = objs["Job/nightshift-" + rid]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
        self.assertEqual(limits, {"cpu": "8", "memory": "16Gi"})
        self.assertEqual(self.wait_for(rid, core.TERMINAL)["status"], "succeeded")

        self.cli("rm", rid)
        self.assertEqual(json.loads(self.cli("ls", "--json")), [])
        self.assertEqual(self.objects(), {})

    def slow_shift(self):
        # session 1 hangs; any later session finishes the job
        agent = """sh -c '[ "$NIGHTSHIFT_SESSION" = 1 ] && sleep 120; touch done.txt'"""
        rec = core.launch(self.m, "Wait and finish", checks=["test -f done.txt"], agent_cmd=agent, no_repo=True,
                          extra_spec={"no_summary": True}, say=lambda m: None)
        deadline = time.time() + 60
        while not self.m.get_state(rec["id"]).get("iteration"):   # until session 1 is under way
            self.assertLess(time.time(), deadline)
            time.sleep(0.3)
        return rec["id"]

    def git_repo(self, name):
        repo = Path(self.tmp.name) / name
        repo.mkdir()
        (repo / "a.txt").write_text("a\n")
        for cmd in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
            subprocess.run(["git", "-C", str(repo)] + cmd, check=True)
        return repo

    def test_run_json_gives_scripts_the_id_of_the_shift_they_started(self):
        repo = self.git_repo("repo")
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], stdout=subprocess.PIPE, check=True).stdout.decode().strip()
        shift = ["run", "--json", "--on", "big", "--agent-cmd", "sleep 60", "--goal", "Wait"]
        records = []
        for where in (["--no-repo"], ["--repo", str(repo)]):
            rc, out, err = self.cli_split(*(shift + where))
            self.assertEqual(rc, 0, err)
            self.assertIn("Shift started", err)
            records.append(json.loads(out))
        empty, packed = records
        self.assertNotEqual(empty["id"], packed["id"])
        for rec in records:
            self.assertEqual(rec["branch"], "nightshift/" + rec["id"])
        self.assertIsNone(empty["upstream_sha"])
        self.assertEqual(packed["upstream_sha"], head)
        for rec in records:   # the first one is no longer the latest: only its id finds it
            self.assertEqual(json.loads(self.cli("status", rec["id"], "--json"))["id"], rec["id"])

    def test_run_json_prints_nothing_on_stdout_when_no_shift_starts(self):
        repo = self.git_repo("custom-image")
        (repo / ".nightshift").mkdir()
        (repo / ".nightshift" / "Dockerfile").write_text("FROM scratch\n")   # a cluster cannot build it: launch fails
        rc, out, err = self.cli_split("run", "--json", "--on", "big", "--repo", str(repo), "--agent-cmd", "true", "--goal", "x")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("Cluster big is ready", err)
        rc, out, err = self.cli_split("run", "--json", "--follow", "--on", "big", "--no-repo", "--agent-cmd", "true", "--goal", "x")
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(json.loads(self.cli("ls", "--json")), [])

    def test_run_without_json_talks_to_the_terminal(self):
        rc, out, _ = self.cli_split("run", "--on", "big", "--no-repo", "--agent-cmd", "true", "--goal", "x")
        self.assertEqual(rc, 0)
        self.assertIn("Shift started", out)

    def test_stop_is_the_users_and_losing_the_pod_is_not(self):
        rid = self.slow_shift()
        pod = kube.classify(self.m.group(rid))["pod"]
        self.m.kubectl(["delete", "pod", pod])                    # the node goes away: SIGTERM, no STOP file
        st = self.wait_for(rid, core.TERMINAL + ("lost",))        # the Job's next pod continues on the same volume
        self.assertEqual((st["status"], st["iterations"][0]["status"]), ("succeeded", "interrupted"))

        rid = self.slow_shift()
        self.m.kubectl(["delete", "job", kube.obj_name(rid)])     # nothing will restart it now
        st = self.m.get_state(rid)
        self.assertEqual(st["status"], "lost")                    # unfinished, not "stopped"
        self.assertEqual(self.m.read_file(rid, "report.html"), "")
        self.m.resume(rid)
        self.assertEqual(self.wait_for(rid, core.TERMINAL)["status"], "succeeded")

        rid = self.slow_shift()
        self.m.tell(rid, "please hurry")
        self.m.stop(rid)
        st = self.m.get_state(rid)
        self.assertEqual((st["status"], st["reason"]), ("stopped", "stopped by the user"))
        self.assertIn("please hurry", self.m.read_file(rid, "inbox.jsonl"))
        self.assertTrue(self.m.read_file(rid, "report.html"))

    def test_a_shift_waiting_for_a_node(self):
        (self.kube_dir / "hold-pods").write_text("")
        wait, said = self.m.wait_running, []
        self.m.wait_running = lambda rid, say: wait(rid, say, timeout=0)
        upload = Path(self.tmp.name) / "u.tar"
        upload.write_bytes(b"")
        try:
            with self.assertRaises(core.NightshiftError) as ctx:
                self.m.start("pending-1", upload, {}, "img", {}, said.append)
            self.assertIn("Insufficient cpu", str(ctx.exception))
            self.assertIn("Insufficient cpu", said[0])             # the user sees why while waiting
            self.assertEqual(self.m.groups(), {})                  # a failed start leaves nothing behind

            self.m.wait_running = lambda rid, say: (_ for _ in ()).throw(KeyboardInterrupt())
            size = dict(self.m.sandbox_size({}), image="img")
            self.m.apply([{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {
                "name": "nightshift-pending-2", "labels": {kube.LABEL: "pending-2"},
                "annotations": {kube.ANN_SIZE: json.dumps(size)}}}, kube.job_manifest("pending-2", size, self.m)], "test")
            st = self.m.get_state("pending-2")
            self.assertEqual((st["status"], st["phase"]), ("starting", "scheduling"))
            self.assertIn("Insufficient cpu", st["reason"])
            with self.assertRaises(core.NightshiftError):          # no io pod may grab the volume before the shift does
                self.m.read_file("pending-2", "run.log")
            self.assertNotIn("Pod/nightshift-pending-2-io", self.objects())
            self.m.stop("pending-2")                               # stopping a shift that never started removes its Job
            self.assertNotIn("Job/nightshift-pending-2", self.objects())
        finally:
            self.m.wait_running = wait


if __name__ == "__main__":
    unittest.main()
