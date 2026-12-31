#!/usr/bin/env python3
"""A stand-in for kubectl that keeps a tiny "cluster" in a directory ($FAKE_KUBE_DIR).

It implements just the calls nightshift/kube.py makes. A Job's pod is a local process
(the container command with /nightshift mapped to the volume's directory), so the real
runner runs under it. It tests nightshift's logic, not Kubernetes: the CI job that runs
tests/test_e2e.py on a kind cluster does that.

Knobs, as files in $FAKE_KUBE_DIR:
  hold-pods     new shift pods stay Pending (no node yet)
  refuse-pods   a policy or quota forbids new pods; the file holds the message
  server-version    what the server says it is (default v1.31.0-fake)
  storage-classes   a JSON object of name: is it the default (default {"standard": true}); empty: the user may not list them
"""
import base64
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ["FAKE_KUBE_DIR"])
DB = ROOT / "objects.json"


def load():
    return json.loads(DB.read_text()) if DB.exists() else {}


def save(db):
    DB.write_text(json.dumps(db, indent=1))


def knob(name, default):
    return (ROOT / name).read_text() if (ROOT / name).exists() else default


def vol(claim):
    return ROOT / "volumes" / claim


def exit_file(pod):
    return ROOT / ("exit-" + pod)


def refresh(db):
    """Let processes that ended show up as finished pods and Jobs."""
    for key, obj in db.items():
        if obj["kind"] == "Pod" and obj.get("_pid") and obj["status"]["phase"] == "Running":
            f = exit_file(obj["metadata"]["name"])
            if f.exists() and f.read_text().strip():
                obj["status"]["phase"] = "Succeeded" if f.read_text().strip() == "0" else "Failed"
                job = db.get("Job/" + obj.get("_job", ""))
                if job is not None and obj["status"]["phase"] == "Succeeded":
                    job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
    return db


def start_pod(db, job):
    name = job["metadata"]["name"]
    tpl = job["spec"]["template"]
    cont = tpl["spec"]["containers"][0]
    claim = tpl["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"]
    pod_name = "%s-%d" % (name, int(time.time() * 1000) % 100000)
    pod = {"kind": "Pod", "metadata": {"name": pod_name, "labels": tpl["metadata"]["labels"],
                                       "creationTimestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
           "status": {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False",
                                                          "message": "0/3 nodes are available: 3 Insufficient cpu."}]},
           "_job": name, "_claim": claim}
    if not (ROOT / "hold-pods").exists():
        d = vol(claim)
        (d / "workspace").mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, NIGHTSHIFT_ROOT=str(d), NIGHTSHIFT_WORKSPACE=str(d / "workspace"))
        env.update((db.get("Secret/" + cont["envFrom"][0]["secretRef"]["name"]) or {}).get("stringData") or {})
        env.update({e["name"]: e["value"].replace("$$", "$") for e in cont.get("env") or []})
        cmd = [a.replace("/nightshift", str(d)).replace("python3", sys.executable) for a in cont["command"]]
        for config in [v["configMap"]["name"] for v in tpl["spec"]["volumes"] if "configMap" in v]:
            files = ROOT / "configmaps" / config
            files.mkdir(parents=True, exist_ok=True)
            for file_name, data in db["ConfigMap/" + config]["binaryData"].items():
                (files / file_name).write_bytes(base64.b64decode(data))
            cmd = [a.replace("/upload/", "%s/" % files) for a in cmd]
        # the whole process group gets SIGTERM, as a container does; the wrapper outlives it to record the exit code
        wrapper = ("trap : TERM; \"$@\" & c=$!; wait $c; r=$?; while kill -0 $c 2>/dev/null; do wait $c; r=$?; done; "
                   "echo $r > %s" % exit_file(pod_name))
        proc = subprocess.Popen(["sh", "-c", wrapper, "sh"] + cmd, cwd=str(d / "workspace"), env=env,
                                stdin=subprocess.DEVNULL, stdout=open(str(ROOT / "pod.log"), "a"),
                                stderr=subprocess.STDOUT, start_new_session=True)
        pod["_pid"] = proc.pid
        pod["status"] = {"phase": "Running"}
    db["Pod/" + pod_name] = pod


def reconcile(db):
    """The Job controller: an unfinished Job without a live pod gets a new one (at most 4 in total)."""
    if (ROOT / "refuse-pods").exists():
        return db
    for job in [o for o in db.values() if o["kind"] == "Job" and not o["status"].get("conditions")]:
        pods = [o for o in db.values() if o["kind"] == "Pod" and o.get("_job") == job["metadata"]["name"]]
        if not any(p["status"]["phase"] in ("Running", "Pending", "Succeeded") for p in pods):
            if len(pods) >= 4:
                job["status"] = {"conditions": [{"type": "Failed", "status": "True"}]}
            else:
                start_pod(db, job)
    return db


def kill(obj):
    if obj.get("_pid") and obj["status"]["phase"] == "Running":
        try:
            os.killpg(obj["_pid"], signal.SIGTERM)
        except OSError:
            pass
        f = exit_file(obj["metadata"]["name"])
        for _ in range(300):
            if f.exists() and f.read_text().strip():
                break
            time.sleep(0.1)


def delete(db, key):
    obj = db.pop(key, None)
    if obj is None:
        return
    if obj["kind"] == "Job":
        for k in [k for k, o in db.items() if o["kind"] == "Pod" and o.get("_job") == obj["metadata"]["name"]]:
            delete(db, k)
    elif obj["kind"] == "Pod":
        kill(obj)
    elif obj["kind"] == "PersistentVolumeClaim":
        shutil.rmtree(str(vol(obj["metadata"]["name"])), ignore_errors=True)


KINDS = {"pvc": "PersistentVolumeClaim", "jobs": "Job", "job": "Job", "pods": "Pod", "pod": "Pod", "secret": "Secret", "configmap": "ConfigMap"}


def selected(db, kinds, selector):
    key, _, value = (selector or "").partition("=")
    for k, obj in sorted(db.items()):
        labels = obj["metadata"].get("labels") or {}
        if obj["kind"] in kinds and (not key or (key in labels and (not value or labels[key] == value))):
            yield k, obj


def public(obj):
    return {k: v for k, v in obj.items() if not k.startswith("_")}


def main(argv):
    args, i = [], 0
    while i < len(argv):  # global flags may come anywhere before the verb
        if argv[i] in ("--context", "--namespace"):
            i += 2
        else:
            break
    args = argv[i:]
    with open(str(ROOT / "calls.log"), "a") as fh:
        fh.write(json.dumps(args) + "\n")
    verb = args[0]
    opt = lambda flag: args[args.index(flag) + 1] if flag in args else None

    if verb == "exec":  # run outside the lock: it can take long and needs no objects after the lookup
        rest = args[1:args.index("--")]
        pod_name = [a for a in rest if not a.startswith("-") and a != "sandbox"][0]
        db = refresh(load())
        pod = db.get("Pod/" + pod_name)
        if not pod or pod["status"]["phase"] != "Running":
            sys.stderr.write("error: cannot exec into a container in a completed pod\n")
            return 1
        d = vol(pod["_claim"]) if pod.get("_claim") else vol(pod["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"])
        cmd = [a.replace("/nightshift", str(d)).replace("cd /workspace", "cd %s/workspace" % d) for a in args[args.index("--") + 1:]]
        return subprocess.run(cmd, cwd=str(d)).returncode

    lock = open(str(ROOT / "lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    db = reconcile(refresh(load()))
    try:
        if verb == "version":
            print(json.dumps({"serverVersion": {"gitVersion": knob("server-version", "v1.31.0-fake")}}))
        elif verb == "auth":
            return 0
        elif verb == "config":
            print("fake-context")
        elif verb == "get" and args[1] == "namespace":
            return 0
        elif verb == "get" and args[1] == "events":
            refuse = ROOT / "refuse-pods"
            print(json.dumps({"items": [{"message": "Error creating: " + refuse.read_text()}] if refuse.exists() else []}))
        elif verb == "get" and args[1] == "storageclasses":
            classes = knob("storage-classes", '{"standard": true}')
            if not classes:
                sys.stderr.write("Error from server (Forbidden): storageclasses.storage.k8s.io is forbidden\n")
                return 1
            print(json.dumps({"items": [{"metadata": {"name": name, "annotations": {
                "storageclass.kubernetes.io/is-default-class": json.dumps(default)}}} for name, default in json.loads(classes).items()]}))
        elif verb == "get" and args[1] == "nodes":
            print(json.dumps({"items": []}))
        elif verb == "get":
            kinds = {KINDS[k] for k in args[1].split(",")}
            print(json.dumps({"items": [public(o) for _, o in selected(db, kinds, opt("-l"))]}))
        elif verb == "create":
            for obj in [json.loads(doc) for doc in sys.stdin.read().split("---\n")[1:]]:
                key = "%s/%s" % (obj["kind"], obj["metadata"]["name"])
                if obj["kind"] == "Pod" and (ROOT / "refuse-pods").exists():
                    sys.stderr.write("Error from server (Forbidden): " + (ROOT / "refuse-pods").read_text())
                    return 1
                if key in db:
                    sys.stderr.write("Error from server (AlreadyExists): %s already exists\n" % key)
                    return 1
                if "--dry-run=server" in args:
                    continue
                obj.setdefault("status", {})
                db[key] = obj
                if obj["kind"] == "Job":
                    reconcile(db)
                elif obj["kind"] == "Pod":
                    obj["status"] = {"phase": "Running"}
                    obj["metadata"]["creationTimestamp"] = "2026-01-01T00:00:00Z"
        elif verb == "delete":
            targets = [a for a in args[1:] if not a.startswith("-") and a != opt("-l")]
            if opt("-l"):
                kinds = {KINDS[k] for k in targets[0].split(",")}
                for key in [k for k, _ in selected(db, kinds, opt("-l"))]:
                    delete(db, key)
            elif "/" in targets[0]:
                for t in targets:
                    delete(db, "%s/%s" % (KINDS[t.split("/")[0]], t.split("/")[1]))
            else:
                delete(db, "%s/%s" % (KINDS[targets[0]], targets[1]))
        elif verb == "annotate":
            obj = db["%s/%s" % (KINDS[[a for a in args if a in KINDS][0]], args[args.index("pvc") + 1])]
            ann = obj["metadata"].setdefault("annotations", {})
            for a in args[args.index("pvc") + 2:]:
                if a.endswith("-") and "=" not in a:
                    ann.pop(a[:-1], None)
                elif "=" in a:
                    k, v = a.split("=", 1)
                    ann[k] = v
        elif verb == "patch":
            obj = db["%s/%s" % (KINDS[args[1]], args[2])]
            if "--patch-file=/dev/stdin" in args:
                obj.setdefault("stringData", {}).update(json.loads(sys.stdin.read())["stringData"])
        elif verb == "wait":
            target = [a for a in args[1:] if "/" in a and not a.startswith("-")][0]
            if target.startswith("job/"):
                save(db)
                fcntl.flock(lock, fcntl.LOCK_UN)
                deadline = time.time() + 20  # the runner notices STOP within its 10 s heartbeat
                while time.time() < deadline:
                    job = refresh(load()).get("Job/" + target[4:]) or {}
                    if (job.get("status") or {}).get("conditions"):
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        save(refresh(load()))
                        return 0
                    time.sleep(0.2)
                return 1
        else:
            sys.stderr.write("fake kubectl: unsupported %r\n" % (args,))
            return 2
        save(db)
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
