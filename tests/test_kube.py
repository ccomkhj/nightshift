"""Tests for the Kubernetes backend. Manifests and state logic are tested directly; whole
shifts run against tests/fake_kubectl.py, where a pod is a local process running the real runner."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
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
        for rule in job["spec"]["podFailurePolicy"]["rules"]:      # clusters before 1.35 reject a condition without status
            for cond in rule.get("onPodConditions", []):
                self.assertEqual(cond, {"type": "DisruptionTarget", "status": "True"})

    def test_pod_patch_reaches_pod_and_container(self):
        m = cluster()
        size = dict(m.sandbox_size({"pod_patch": {"runtimeClassName": "gvisor", "container": {"imagePullPolicy": "Always"}}}), image="i")
        pod = kube.job_manifest("x-1", size, m)["spec"]["template"]["spec"]
        self.assertEqual(pod["runtimeClassName"], "gvisor")
        self.assertEqual(pod["containers"][0]["imagePullPolicy"], "Always")
        self.assertEqual(pod["containers"][0]["name"], "sandbox")

    def test_a_pod_patch_is_merged_over_the_one_of_the_cluster(self):
        m = cluster(pod_patch={"serviceAccountName": "bedrock", "priorityClassName": "low", "container": {"env": [{"name": "A", "value": "1"}]}})
        pod = lambda opts: kube.pod_spec("x-1", dict(m.sandbox_size(opts), image="i"), m)
        both = pod({"pod_patch": {"priorityClassName": "high", "container": {"imagePullPolicy": "Always", "env": [{"name": "B", "value": "2"}]}}})
        self.assertEqual((both["serviceAccountName"], both["priorityClassName"]), ("bedrock", "high"))
        self.assertEqual(both["containers"][0]["imagePullPolicy"], "Always")
        self.assertEqual([e["name"] for e in both["containers"][0]["env"]], ["A", "B"])
        alone = pod({})                                            # the shift before it left nothing behind
        self.assertEqual((alone["serviceAccountName"], alone["priorityClassName"]), ("bedrock", "low"))
        self.assertEqual([e["name"] for e in alone["containers"][0]["env"]], ["A"])
        self.assertNotIn("imagePullPolicy", alone["containers"][0])

    def test_an_entry_of_an_older_version_still_loads(self):
        old = {"kind": "k8s", "context": "ctx", "namespace": "team", "image": None, "storage_class": None, "node_selector": {},
               "tolerations": [], "size": {"cpu": "4"}, "gpu_resource": "nvidia.com/gpu"}
        m = core.machine_from_config("big", old)
        self.assertEqual((m.env, m.sandbox_size({})["cpu"], m.sandbox_size({})["pod_patch"]), ({}, "4", None))
        new = dict(old, env={"AWS_REGION": "eu-central-1"}, pod_patch={"serviceAccountName": "bedrock"})
        self.assertEqual(core.machine_from_config("big", new).to_dict(), new)

    def test_a_patch_adds_volumes_and_keeps_the_workspace(self):
        m = cluster()
        patch = {"volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "datasets"}}],
                 "container": {"volumeMounts": [{"name": "data", "mountPath": "/data", "readOnly": True}]}}
        pod = kube.pod_spec("x-1", dict(m.sandbox_size({"pod_patch": patch}), image="i"), m)
        self.assertEqual([v["name"] for v in pod["volumes"]], ["run", "shm", "data"])
        self.assertEqual([v["mountPath"] for v in pod["containers"][0]["volumeMounts"]],
                         ["/nightshift", "/workspace", "/dev/shm", "/data"])

    def test_the_io_pod_runs_where_the_shift_ran_without_its_size_and_credentials(self):
        m = cluster(node_selector={"pool": "agents"}, tolerations=[{"key": "dedicated", "operator": "Exists"}])
        size = dict(m.sandbox_size({"memory": "64g", "gpus": "1", "pod_patch": {
            "imagePullSecrets": [{"name": "registry"}], "container": {"resources": {"limits": {"example.com/fpga": "1"}}}}}), image="private/img:1")
        pod = kube.io_manifest("x-1", size, m)["spec"]
        c = pod["containers"][0]
        self.assertEqual((c["image"], pod["imagePullSecrets"]), ("private/img:1", [{"name": "registry"}]))
        self.assertEqual((pod["nodeSelector"], pod["tolerations"]), ({"pool": "agents"}, [{"key": "dedicated", "operator": "Exists"}]))
        self.assertEqual(c["resources"]["limits"], {"cpu": "1", "memory": "2Gi"})
        self.assertNotIn("envFrom", c)
        self.assertIn({"name": "run", "mountPath": "/workspace", "subPath": "workspace"}, c["volumeMounts"])  # `nightshift shell`

    def test_a_manifest_holds_the_shift_but_no_credentials(self):
        m = cluster(namespace="team")
        with tempfile.TemporaryDirectory() as tmp:
            upload = Path(tmp) / "u.tar"
            upload.write_bytes(b"tar")
            text = m.manifest("x-1", upload, {"name": "mine", "optional": False}, "img", {"memory": "2g"})
            upload.write_bytes(os.urandom(1100000))
            with self.assertRaises(core.NightshiftError):
                m.manifest("x-1", upload, {"name": "mine", "optional": False}, "img", {})
        objs = {o["kind"]: o for o in map(json.loads, text.split("---\n")[1:])}
        self.assertTrue(text.startswith("---\n"))                   # kubectl 1.31 cannot read it otherwise
        self.assertEqual(sorted(objs), ["ConfigMap", "Job", "PersistentVolumeClaim"])
        self.assertEqual({o["metadata"]["namespace"] for o in objs.values()}, {"team"})
        size = json.loads(objs["PersistentVolumeClaim"]["metadata"]["annotations"][kube.ANN_SIZE])
        for pod in (objs["Job"]["spec"]["template"]["spec"], kube.pod_spec("x-1", size, m)):   # the second one: `nightshift resume`
            self.assertEqual(pod["containers"][0]["envFrom"], [{"secretRef": {"name": "mine", "optional": False}}])
        with tempfile.TemporaryDirectory() as home, unittest.mock.patch.dict(os.environ, NIGHTSHIFT_HOME=home):
            with self.assertRaises(core.NightshiftError):
                core.launch(core.DockerMachine("local"), "x", agent_cmd="true", no_repo=True, manifest_secret="mine")

    def test_the_example_role_grants_what_check_asks_for(self):
        text = (REPO / "docs" / "kubernetes-namespace.yaml").read_text()
        granted = set()
        for resources, verbs in re.findall(r"resources: \[(.*?)\]\n\s+verbs: \[(.*?)\]", text):
            granted |= {(v, r) for v in verbs.split(", ") for r in resources.split(", ")}
        self.assertLessEqual({(v, r.split(".")[0]) for v, r in kube.PERMISSIONS}, granted)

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


class FakeCluster(unittest.TestCase):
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
        for key in (core.CLAUDE_TOKEN,) + core.CLAUDE_BILLED:
            os.environ.pop(key, None)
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


class FakeClusterCase(FakeCluster):
    def test_a_whole_shift_then_a_bigger_resume(self):
        out = self.cli("demo", "--on", "big")
        self.assertIn("Sandbox size: 1 CPU, 1Gi memory, 20Gi disk", out)   # the demo is small, the volume has the default size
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
        self.assert_noted_before_the_job_went(rid)
        self.wait_for(rid, ("running", "finishing", "succeeded"))
        objs = self.objects()
        self.assertNotIn("Pod/nightshift-%s-io" % rid, objs)                # the volume was handed back to the shift
        limits = objs["Job/nightshift-" + rid]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
        self.assertEqual(limits, {"cpu": "8", "memory": "16Gi"})
        self.assertEqual(self.wait_for(rid, core.TERMINAL)["status"], "succeeded")

        self.cli("rm", rid)
        self.assertEqual(json.loads(self.cli("ls", "--json")), [])
        self.assertEqual(self.objects(), {})

    def test_a_cluster_that_refuses_the_pod_is_an_error_at_once(self):
        message = 'pods "nightshift-x" is forbidden: violates PodSecurity "restricted:latest"'
        (self.kube_dir / "refuse-pods").write_text(message)
        rc, _, err = self.cli_split("run", "--on", "big", "--no-repo", "--agent-cmd", "true", "--goal", "x")
        self.assertEqual(rc, 1)
        self.assertIn(message, err)
        self.assertEqual(self.objects(), {})
        # a quota that fills up later: the shift waits, and says for what
        size = dict(self.m.sandbox_size({}), image="img")
        self.m.create([{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {
            "name": "nightshift-late", "labels": {kube.LABEL: "late"},
            "annotations": {kube.ANN_SIZE: json.dumps(size)}}}, kube.job_manifest("late", size, self.m)], "test")
        st = self.m.get_state("late")
        self.assertEqual(st["status"], "starting")
        self.assertIn(message, st["reason"])

    def test_ended_shifts_say_so_and_resume_can_replace_credentials(self):
        (core.home() / "env").write_text("TOKEN=expired\n")
        agent = """sh -c 'case "$TOKEN" in renewed-*) touch done.txt;; *) exit 1;; esac'"""
        rec = core.launch(self.m, "Use the token", checks=["test -f done.txt"], agent_cmd=agent, no_repo=True,
                          extra_spec={"no_summary": True, "max_agent_failures": 1}, say=lambda m: None)
        rid = rec["id"]
        self.assertEqual(self.wait_for(rid, core.TERMINAL)["status"], "failed")
        self.assertIn("already ended: failed", self.cli("stop", rid))
        self.assertIn("this shift has ended", self.cli("tell", "hi", "--id", rid))
        self.assertIn("Session 1 finished", self.cli("logs", "-f", rid))       # returns instead of waiting forever
        self.cli("resume", rid, "-e", "TOKEN=renewed-4711")
        self.assertIn("Report written", self.cli("logs", "-f", rid))           # follows to the end of the shift, then returns
        self.assertEqual(self.wait_for(rid, core.TERMINAL)["status"], "succeeded")
        self.assertNotIn("renewed-4711", (self.kube_dir / "calls.log").read_text())   # no credentials in process arguments

    def assert_noted_before_the_job_went(self, rid):
        """The cleanup of a shared cluster takes a shift without a Job for as old as the last change of its volume."""
        calls = [json.loads(line) for line in (self.kube_dir / "calls.log").read_text().splitlines()]
        gone = [i for i, c in enumerate(calls) if c[0] == "delete" and "nightshift-" + rid in " ".join(c[1:3])]
        noted = [i for i, c in enumerate(calls) if c[0] == "annotate" and "nightshift-" + rid in c and kube.ANN_USED in " ".join(c)]
        self.assertEqual(noted, [gone[-1] - 1])

    def test_a_shift_that_cannot_be_read_does_not_hide_the_others(self):
        def volume(rid, **notes):
            return {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {
                "name": "nightshift-" + rid, "labels": {kube.LABEL: rid},
                "annotations": dict({kube.ANN_SIZE: json.dumps({"image": "img", "cpu": "1", "memory": "1Gi", "owner": "kim"})}, **notes)}}
        self.m.create([volume("read-1", **{kube.ANN_STATE: json.dumps({"status": "succeeded"})}), volume("unread-1")], "test")
        (self.kube_dir / "refuse-pods").write_text("exceeded quota: nightshift")
        states = {st["id"]: st for st in json.loads(self.cli("ls", "--json"))}
        self.assertEqual({rid: st["status"] for rid, st in states.items()}, {"read-1": "succeeded", "unread-1": "unreachable"})
        self.assertIn("exceeded quota", states["unread-1"]["reason"])
        self.assertEqual(states["unread-1"]["owner"], "kim")
        self.assertIn("exceeded quota", self.cli("status", "unread-1", ok=False))   # asked for by name, it is an error
        (self.kube_dir / "refuse-pods").unlink()                                      # nothing was noted: the next listing tries again
        self.assertNotIn("unreachable", self.cli("ls"))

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
            self.m.create([{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {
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
            self.assert_noted_before_the_job_went("pending-2")
        finally:
            self.m.wait_running = wait


class TeamClusterCase(FakeCluster):
    """What a team shares: a file that describes the cluster, who pays, and whose shift is whose."""

    def profile(self, text):
        path = Path(self.tmp.name) / "team.json"
        path.write_text(text if isinstance(text, str) else json.dumps(text))
        return str(path)

    def configure(self, **entry):
        """Change the cluster's entry in config.json."""
        cfg = core.load_config()
        cfg["machines"]["big"].update(entry)
        core.save_config(cfg)
        self.m = core.get_machine("big")

    def bedrock_cluster(self):
        """A cluster that pays for Claude, a user who has a token too, and a `claude` that writes down what it got."""
        self.configure(env={"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "eu-central-1", "PRICE": "$(HOME)$"})
        core.save_env_value(core.CLAUDE_TOKEN, "sk-ant-oat01-personal")
        claude = Path(self.tmp.name) / "bin" / "claude"
        claude.write_text('#!/bin/sh\necho "token=$CLAUDE_CODE_OAUTH_TOKEN bedrock=$CLAUDE_CODE_USE_BEDROCK region=$AWS_REGION price=$PRICE" >> seen.txt\n')
        claude.chmod(0o755)

    def claude_shift(self, **kw):
        """One session of Claude. The check passes when Claude got the user's token."""
        return core.launch(self.m, "Look around", checks=["grep -q token=sk seen.txt"], max_iterations=1, no_repo=True,
                           extra_spec={"no_summary": True}, say=lambda m: None, **kw)

    def seen(self, rid):
        self.wait_for(rid, core.TERMINAL)
        return self.m.read_file(rid, "workspace/seen.txt").splitlines()

    def git_email(self, email):
        os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="user.email", GIT_CONFIG_VALUE_0=email)

    def test_joining_registers_what_the_team_wrote_down(self):
        team = {"name": "team", "context": "team-ctx", "namespace": "shifts", "storage_class": "standard", "node_selector": {"dedicated": "nightshift"},
                "tolerations": [{"key": "dedicated", "operator": "Equal", "value": "nightshift", "effect": "NoSchedule"}],
                "size": {"cpu": "4", "memory": "16Gi", "storage": "50Gi"},
                "env": {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "eu-central-1"}, "pod_patch": {"serviceAccountName": "nightshift-bedrock"}}
        self.assertIn("team registered", self.cli("cluster", "join", self.profile(team)))
        saved = core.load_config()
        self.assertEqual(saved["default_machine"], "big")                    # the first one stays the default
        self.assertLessEqual({k: v for k, v in team.items() if k != "name"}.items(), saved["machines"]["team"].items())
        other = self.profile({"name": "team", "context": "other", "image": None})
        out = self.cli("cluster", "join", other, ok=False)                   # never silently: the team's settings would be gone
        self.assertIn("--replace", out)
        self.assertIn("nightshift-bedrock", out)
        self.assertEqual(core.get_machine("team").context, "team-ctx")
        self.cli("cluster", "join", "--default", "--replace", other)
        saved = core.load_config()
        self.assertEqual((saved["default_machine"], saved["machines"]["team"]["context"], saved["machines"]["team"]["env"]), ("team", "other", {}))

        # and from there, a shift needs nothing but `run`
        self.bedrock_cluster()
        (core.home() / "env").unlink()
        self.cli("cluster", "join", "--replace", self.profile(team))
        self.cli("run", "Look around", "--no-repo", "--done-when", "grep -q bedrock=1 seen.txt")
        self.m = core.get_machine("team")
        rid = core.find_run()[1]
        self.assertEqual(self.wait_for(rid, core.TERMINAL)["status"], "succeeded")
        pod = self.objects()["Job/nightshift-" + rid]["spec"]["template"]["spec"]
        self.assertEqual((pod["serviceAccountName"], pod["nodeSelector"], pod["containers"][0]["resources"]["limits"]["memory"]),
                         ("nightshift-bedrock", {"dedicated": "nightshift"}, "16Gi"))

    def test_a_file_that_does_not_describe_a_cluster_registers_nothing(self):
        before = core.load_config()
        good = {"name": "team", "context": "ctx"}
        for wrong, why in (("{", "JSON"), ([good], "one JSON object"), ({"context": "ctx"}, '"name" is missing'),
                           ({"name": "team", "context": ""}, '"context" is missing'), (dict(good, contxt="x"), "unknown key contxt"),
                           (dict(good, kind="k8s"), "unknown key kind"), (dict(good, name="local"), "'local' is built in"), (dict(good, name=3), '"name" must be'),
                           *((dict(good, namespace=n), '"namespace" must be') for n in ("--kubeconfig=k.yaml", "-n", "Team", "a/b", "a\n", "x" * 64, "")),
                           *((dict(good, pod_patch={"container": {"env": [{"name": key, "value": "1"}]}}), key) for key in (core.CLAUDE_TOKEN,) + core.CLAUDE_BILLED),
                           (dict(good, pod_patch={"container": {"env": ["x"]}}), '"env" in "pod_patch"'),
                           (dict(good, tolerations={}), '"tolerations" must be a list'), (dict(good, tolerations=["x"]), '"tolerations" must be a list of objects'),
                           (dict(good, node_selector=[]), '"node_selector" must be'), (dict(good, env={"CLAUDE_CODE_USE_BEDROCK": 1}), "CLAUDE_CODE_USE_BEDROCK"),
                           (dict(good, env={"a b": "1"}), "a b"), (dict(good, pod_patch="x"), '"pod_patch" must be'), (dict(good, pod_patch={"container": []}), '"container"'),
                           (dict(good, size={"cpu": "many"}), "many"), (dict(good, size={"memory": "lots"}), "lots"), (dict(good, size={"storage": "huge"}), "huge"),
                           (dict(good, size={"gpus": "1"}), '"size" can hold'),
                           *((dict(good, env={key: "x"}), key) for key in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"))):
            with self.subTest(file=wrong):
                rc, _, err = self.cli_split("cluster", "join", self.profile(wrong))
                self.assertEqual((rc, err[:7]), (1, "error: "))
                self.assertIn(why, err)
        self.assertIn("none.json", self.cli_split("cluster", "join", str(Path(self.tmp.name) / "none.json"))[2])
        self.assertEqual(core.load_config(), before)

    def test_check_finds_a_cluster_that_is_too_old(self):
        for version, fine in (("v1.30.9", False), ("v1.30.14-eks-609cc31", False), ("v1.9.0", False), ("1.29+", False), ("v1.31.0", True),
                              ("v1.36.7-eks-609cc31", True), ("v1.33.4+k3s1", True), ("v2.0.0", True)):
            (self.kube_dir / "server-version").write_text(version)
            info = self.m.check()
            self.assertEqual((info["ok"], version in info["status"]), (fine, True), info)
            self.assertEqual("1.31" in info["hint"], not fine)
        (self.kube_dir / "server-version").write_text("v1.30.9")
        rc, _, err = self.cli_split("run", "--on", "big", "--no-repo", "--agent-cmd", "true", "--goal", "x")
        self.assertEqual(rc, 1)
        self.assertIn("too old", err)
        self.assertEqual(json.loads(self.cli("ls", "--json")), [])

    def test_check_finds_a_cluster_where_no_volume_can_be_created(self):
        for classes, configured, status in (
                ('{"gp2": false, "gp3": false}', None, "no default StorageClass"), ('{"gp2": true, "gp3": false}', "gp4", None),
                ("{}", None, "no default StorageClass"), ('{"gp2": false, "gp3": true}', None, None), ('{"gp2": false}', "gp2", None),
                ("", None, None), ("", "gp4", None)):                       # may not be listed: nothing to say
            with self.subTest(classes=classes, configured=configured):
                (self.kube_dir / "storage-classes").write_text(classes)
                self.configure(storage_class=configured)
                info = self.m.check()
                self.assertEqual(info["ok"], status is None, info)
                self.assertEqual("no StorageClass gp4" in info["facts"], bool(classes) and configured == "gp4")   # may be a volume made by hand
                if status:
                    self.assertIn(status, info["status"])
                    for name in json.loads(classes):
                        self.assertIn(name, info["hint"])
                    self.assertTrue(info["hint"])

    def test_no_personal_token_reaches_a_cluster_that_pays(self):
        self.bedrock_cluster()
        core.save_env_value("ANTHROPIC_API_KEY", "sk-personal")
        core.save_env_value("AWS_REGION", "eu-west-1")
        rid = self.claude_shift()["id"]
        secret = self.objects()["Secret/nightshift-" + rid]["stringData"]
        self.assertEqual((secret["CLAUDE_CODE_USE_BEDROCK"], secret["AWS_REGION"]), ("1", "eu-west-1"))   # the user's own value wins
        self.assertNotIn("personal", (self.kube_dir / "objects.json").read_text())
        self.assertEqual(self.seen(rid), ["token= bedrock=1 region=eu-west-1 price=$(HOME)$"])

        rid = self.claude_shift(env=["CLAUDE_CODE_OAUTH_TOKEN"])["id"]       # asked for by name
        self.assertEqual(self.objects()["Secret/nightshift-" + rid]["stringData"][core.CLAUDE_TOKEN], "sk-ant-oat01-personal")
        self.assertEqual(self.seen(rid), ["token=sk-ant-oat01-personal bedrock= region=eu-west-1 price=$(HOME)$"])

    def test_a_key_that_is_asked_for_by_name_pays_instead_of_the_cluster(self):
        self.bedrock_cluster()
        claude = Path(self.tmp.name) / "bin" / "claude"
        claude.write_text('#!/bin/sh\necho "key=$ANTHROPIC_API_KEY bedrock=${CLAUDE_CODE_USE_BEDROCK-unset}" >> seen.txt\n')
        rid = self.claude_shift(env=["ANTHROPIC_API_KEY=sk-mine"])["id"]
        self.assertEqual(self.seen(rid), ["key=sk-mine bedrock=unset"])
        rid = self.claude_shift()["id"]
        self.assertEqual(self.seen(rid), ["key= bedrock=1"])
        self.m.resume(rid, "5m", {"env": core.read_env_flags(["ANTHROPIC_API_KEY=sk-mine"], {})})
        self.assertEqual(self.seen(rid)[1:], ["key=sk-mine bedrock=unset"])

    def test_the_way_to_set_an_image_does_not_drop_the_settings_of_a_team(self):
        with self.assertRaises(core.NightshiftError) as caught:
            self.m.resolve_image(None, "FROM x", True, print)
        self.assertNotIn("cluster add big --image", str(caught.exception))   # it would replace the whole entry
        self.assertIn('"image" in the file', str(caught.exception))

    def test_a_manifest_for_a_cluster_that_pays_ignores_a_token_in_the_shared_secret(self):
        self.bedrock_cluster()
        self.m.create([{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "team"},
                        "stringData": {core.CLAUDE_TOKEN: "sk-ant-oat01-old", "CLAUDE_CODE_USE_BEDROCK": ""}}], "test")
        text = self.claude_shift(manifest_secret="team")
        self.assertNotIn("sk-ant-oat01", text)
        job = [o for o in map(json.loads, text.split("---\n")[1:]) if o["kind"] == "Job"][0]
        self.assertIs(job["spec"]["template"]["spec"]["containers"][0]["envFrom"][0]["secretRef"]["optional"], True)
        self.m.must(["create", "-f", "-"], "test", stdin=text.encode())
        rid = job["metadata"]["labels"][kube.LABEL]
        self.assertEqual(self.seen(rid), ["token= bedrock=1 region=eu-central-1 price=$(HOME)$"])

        self.configure(env={})                                   # a teammate whose entry has no such variables
        self.m.resume(rid, "5m", {"env": {core.CLAUDE_TOKEN: "sk-ant-oat01-new"}})
        self.assertEqual(self.seen(rid)[1:], ["token=sk-ant-oat01-new bedrock= region=eu-central-1 price=$(HOME)$"])

    def test_how_to_submit_a_manifest_never_uploads_the_token_to_a_cluster_that_pays(self):
        manifest = ["run", "--on", "big", "--no-repo", "--goal", "x", "--manifest"]
        self.assertIn("--from-env-file", self.cli_split(*manifest)[2])
        self.bedrock_cluster()
        self.assertNotIn("--from-env-file", self.cli_split(*manifest)[2])
        self.assertIn("--from-env-file", self.cli_split(*manifest, "--agent", "codex")[2])   # the cluster does not pay for others

    def test_a_resumed_shift_keeps_its_pod(self):
        self.configure(pod_patch={"serviceAccountName": "before"})
        rid = core.launch(self.m, "x", agent_cmd="true", checks=["false"], max_iterations=1, no_repo=True,
                          extra_spec={"no_summary": True}, say=lambda m: None)["id"]
        self.wait_for(rid, core.TERMINAL)
        self.configure(pod_patch={"serviceAccountName": "after", "priorityClassName": "low"})
        self.m.resume(rid)
        pod = self.objects()["Job/nightshift-" + rid]["spec"]["template"]["spec"]
        self.assertEqual((pod["serviceAccountName"], pod.get("priorityClassName")), ("before", None))

    def test_a_shift_keeps_the_name_of_the_person_who_started_it(self):
        self.git_email("ada.lovelace+work@example.com")
        rid = core.launch(self.m, "x", agent_cmd="true", checks=["false"], max_iterations=1, no_repo=True,
                          extra_spec={"no_summary": True}, say=lambda m: None)["id"]
        self.wait_for(rid, core.TERMINAL)
        self.m.sh(rid, "sed -i.bak 's/^{/{\"owner\": \"mallory\",/' state.json")   # what the sandbox says about it does not count
        self.assertIn("mallory", self.m.read_file(rid, "state.json"))
        self.assertEqual(self.m.get_state(rid)["owner"], "ada.lovelace-work")
        labels = lambda: {k: o["metadata"]["labels"].get("nightshift.owner") for k, o in self.objects().items()}
        self.assertEqual({k.split("/")[0] for k in labels()}, {"Secret", "PersistentVolumeClaim", "Job", "Pod"})
        self.assertIn("Pod/nightshift-%s-io" % rid, labels())
        self.assertEqual(set(labels().values()), {"ada.lovelace-work"})
        self.assertRegex(self.cli("ls"), r"OWNER(.|\n)* ada\.lovelace-work ")

        self.git_email("bob@example.com")                                    # a teammate continues it
        self.m.resume(rid)
        self.assertEqual(set(labels().values()), {"ada.lovelace-work"})
        self.assertEqual(json.loads(self.cli("ls", "--json"))[0]["owner"], "ada.lovelace-work")

    def test_a_shift_of_an_older_version_has_no_owner(self):
        size = dict(self.m.sandbox_size({}), image="img")
        (self.kube_dir / "volumes" / "nightshift-old").mkdir(parents=True)
        self.m.create([{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {
            "name": "nightshift-old", "labels": {kube.LABEL: "old"}, "annotations": {kube.ANN_SIZE: json.dumps(size)}}}], "test")
        self.assertIsNone(json.loads(self.cli("ls", "--json"))[0]["owner"])
        self.assertRegex(self.cli("ls"), r"\nold +lost +big +- ")
        self.m.resume("old")
        self.assertNotIn("nightshift.owner", (self.kube_dir / "objects.json").read_text())

    def test_the_owner_is_always_a_valid_label(self):
        os.environ["LOGNAME"] = "login-name"
        for email, owner in (("a@example.com", "a"), ("_.x y._@example.com", "x-y"), ("a" * 62 + "-b@example.com", "a" * 62),
                             ("\u00fc@example.com", "login-name"), ("", "login-name")):
            self.git_email(email)
            text = core.launch(self.m, "x", agent_cmd="true", no_repo=True, manifest_secret="s", say=lambda m: None)
            for obj in map(json.loads, text.split("---\n")[1:]):            # ConfigMap, PersistentVolumeClaim, Job
                self.assertEqual(obj["metadata"]["labels"]["nightshift.owner"], owner)


if __name__ == "__main__":
    unittest.main()
