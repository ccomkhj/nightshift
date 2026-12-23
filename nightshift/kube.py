"""The Kubernetes backend: every shift gets a pod sized for that shift.

Design rule: the cluster needs nothing installed. All work goes through the user's
own `kubectl`, so whatever kubeconfig, SSO or exec plugin they use just works. The
context is pinned when a cluster is registered and passed on every call: nightshift
never follows `kubectl config current-context`.

A shift is three objects, all labelled nightshift.run=<id>:

  PersistentVolumeClaim   the run directory (/nightshift, with the workspace inside).
                          It *is* the shift: it outlives every pod, and its annotations
                          hold the sandbox size and the last known state.
  Secret                  the sandbox environment (the agent's credentials).
  Job                     runs runner.py in a pod with the requested CPU, memory and GPUs.
                          If the node disappears (a spot interruption, a scale-down), the
                          Job starts a new pod on the same volume and the shift continues.

When the runner finishes, the pod ends and the cluster can release the node. Reading
files after that goes through a small short-lived "io" pod that mounts the volume.

The sandbox gets no Kubernetes credentials: no service account token is mounted.
"""
import copy
import json
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import core
from .core import Machine, NightshiftError

LABEL = "nightshift.run"           # value: the shift id
ROLE = "nightshift.role"           # "shift" (the Job's pods) or "io"
ANN_SIZE = "nightshift.dev/sandbox"  # on the PVC: {"image", "cpu", "memory", "gpus", "pod_patch"}
ANN_STATE = "nightshift.dev/state"   # on the PVC: compact state of a shift whose pod is gone
DEFAULT_SIZE = {"cpu": "2", "memory": "8Gi", "storage": "20Gi"}
DEFAULT_IMAGE_REPO = "ghcr.io/ccomkhj/nightshift-sandbox"
GPU_RESOURCE = "nvidia.com/gpu"
START_TIMEOUT = 1800               # a new node, a volume and a large image can take a while
IO_TTL = 900                       # an io pod removes itself after this many idle seconds
STATE_KEYS = ("id", "goal", "status", "phase", "reason", "agent", "branch", "started_at", "finished_at",
              "budget_seconds", "spent_seconds", "cost_usd", "iteration", "diff")

# The pod waits for the upload, then becomes the runner. A pod that replaces a lost one
# finds the run directory already there and continues at once.
BOOT = ("i=0; until [ -f /nightshift/.ready ]; do i=$((i+1)); "
        "if [ $i -gt %d ]; then echo 'nightshift: nothing was uploaded' >&2; exit 1; fi; sleep 1; done; "
        "exec python3 /nightshift/runner.py" % START_TIMEOUT)
BAD_IMAGE = ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull")


def obj_name(run_id):
    return "nightshift-" + run_id


def merge(base, patch):
    """Deep-merge `patch` into `base` (dicts merge, everything else is replaced)."""
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value
    return base


def job_manifest(run_id, size, cluster):
    """The Job of a shift. `size` is the ANN_SIZE record; `cluster` a KubeMachine."""
    name = obj_name(run_id)
    labels = {"app.kubernetes.io/name": "nightshift", LABEL: run_id}
    resources = {"cpu": size["cpu"], "memory": size["memory"]}
    limits = dict(resources)
    tolerations = list(cluster.tolerations)
    if size.get("gpus"):
        limits[cluster.gpu_resource] = str(size["gpus"])
        tolerations.append({"key": cluster.gpu_resource, "operator": "Exists", "effect": "NoSchedule"})
    container = {
        "name": "sandbox", "image": size["image"], "command": ["sh", "-c", BOOT], "workingDir": "/workspace",
        "envFrom": [{"secretRef": {"name": name}}],
        # requests == limits: the pod is in the Guaranteed class, the last one evicted under pressure
        "resources": {"requests": resources, "limits": limits},
        "volumeMounts": [{"name": "run", "mountPath": "/nightshift"},
                         {"name": "run", "mountPath": "/workspace", "subPath": "workspace"},
                         {"name": "shm", "mountPath": "/dev/shm"}],
    }
    pod = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,   # the sandbox cannot talk to the cluster
        "enableServiceLinks": False,
        "shareProcessNamespace": True,           # the pause container reaps the agent's zombies, like `docker --init`
        "terminationGracePeriodSeconds": 120,    # time for the runner to commit and write the report
        "containers": [container],
        "volumes": [{"name": "run", "persistentVolumeClaim": {"claimName": name}},
                    {"name": "shm", "emptyDir": {"medium": "Memory"}}],  # data loaders need more than 64 MB
    }
    if cluster.node_selector:
        pod["nodeSelector"] = dict(cluster.node_selector)
    if tolerations:
        pod["tolerations"] = tolerations
    patch = copy.deepcopy(size.get("pod_patch") or {})
    merge(container, patch.pop("container", {}))
    merge(pod, patch)
    return {
        "apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "labels": labels},
        "spec": {
            "backoffLimit": 3,
            # losing the node is not a failure of the shift: it does not count against backoffLimit
            "podFailurePolicy": {"rules": [{"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}]},
            "template": {
                "metadata": {"labels": dict(labels, **{ROLE: "shift"}),
                             # an overnight run must not be moved to save a few cents
                             "annotations": {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false",
                                             "karpenter.sh/do-not-disrupt": "true"}},
                "spec": pod},
        },
    }


def io_manifest(run_id, image):
    """A small pod that mounts the run directory of a shift whose own pod is gone."""
    name = obj_name(run_id)
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name + "-io", "labels": {"app.kubernetes.io/name": "nightshift", LABEL: run_id, ROLE: "io"}},
        "spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 1,
            "containers": [{"name": "sandbox", "image": image, "command": ["sleep", str(IO_TTL)],
                            "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}},
                            "volumeMounts": [{"name": "run", "mountPath": "/nightshift"}]}],
            "volumes": [{"name": "run", "persistentVolumeClaim": {"claimName": name}}],
        },
    }


def pod_wait_reason(pod):
    """Why a pending pod is not running yet, in the cluster's own words."""
    status = pod.get("status") or {}
    for cs in status.get("containerStatuses") or []:
        waiting = (cs.get("state") or {}).get("waiting") or {}
        if waiting.get("reason"):
            return ("%s %s" % (waiting["reason"], waiting.get("message") or "")).strip()
    for cond in status.get("conditions") or []:
        if cond.get("type") == "PodScheduled" and cond.get("status") != "True":
            return "waiting for a node: %s" % (cond.get("message") or cond.get("reason") or "not scheduled yet")
    return "the pod is being created"


def pod_failure(pod, size):
    """What killed a failed pod, if the cluster knows, phrased with the way out."""
    status = pod.get("status") or {}
    for cs in status.get("containerStatuses") or []:
        if ((cs.get("state") or {}).get("terminated") or {}).get("reason") == "OOMKilled":
            return ("the sandbox ran out of memory (limit %s). Give it more: nightshift resume %s --memory <SIZE>"
                    % ((size or {}).get("memory", "?"), pod["metadata"]["labels"].get(LABEL, "")))
    if status.get("reason") == "Evicted":
        return "the cluster evicted the sandbox: %s (try `nightshift resume`)" % (status.get("message") or "no reason given")
    return None


def classify(group):
    """Reduce the objects of one shift to what the state logic needs.

    Returns {"pod": name of the running shift pod or None,
             "waiting": why the shift pod is not running yet, or None if none is expected,
             "failure": what killed the last pod, or None,
             "io": the io pod object or None}."""
    shift_pods = [p for p in group["pods"] if p["metadata"]["labels"].get(ROLE) == "shift"
                  and not p["metadata"].get("deletionTimestamp")]
    shift_pods.sort(key=lambda p: p["metadata"].get("creationTimestamp") or "")
    out = {"pod": None, "waiting": None, "failure": None,
           "io": next((p for p in group["pods"] if p["metadata"]["labels"].get(ROLE) == "io"), None)}
    finished = False
    for pod in shift_pods:
        phase = (pod.get("status") or {}).get("phase")
        finished = finished or phase == "Succeeded"
        if phase == "Running":
            out["pod"] = pod["metadata"]["name"]
        elif phase == "Pending":
            out["waiting"] = pod_wait_reason(pod)
        elif phase == "Failed":
            out["failure"] = pod_failure(pod, group.get("size")) or out["failure"]
    job = group.get("job")
    if job and not out["pod"] and out["waiting"] is None:
        done = finished or any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                   for c in (job.get("status") or {}).get("conditions") or [])
        if not done and not job["metadata"].get("deletionTimestamp"):
            out["waiting"] = "the pod is being created"
    return out


class KubeMachine(Machine):
    """A namespace in a Kubernetes cluster."""
    kind = "k8s"
    _io_locks = {}
    _io_guard = threading.Lock()

    def __init__(self, name, context=None, namespace="nightshift", image=None, storage_class=None,
                 node_selector=None, tolerations=None, size=None, gpu_resource=None, **_):
        Machine.__init__(self, name)
        if not context:
            raise NightshiftError("Cluster '%s' has no kube context. Register it again with `nightshift cluster add`." % name)
        self.context = context
        self.namespace = namespace or "nightshift"
        self.image = image
        self.storage_class = storage_class
        self.node_selector = dict(node_selector or {})
        self.tolerations = list(tolerations or [])
        self.size = dict(size or {})          # this cluster's defaults for cpu, memory, storage
        self.gpu_resource = gpu_resource or GPU_RESOURCE

    def to_dict(self):
        return {"kind": "k8s", "context": self.context, "namespace": self.namespace, "image": self.image,
                "storage_class": self.storage_class, "node_selector": self.node_selector,
                "tolerations": self.tolerations, "size": self.size, "gpu_resource": self.gpu_resource}

    def describe(self):
        return "k8s  %s  namespace %s" % (self.context, self.namespace)

    # ---- kubectl -------------------------------------------------------------

    def argv(self, args):
        return ["kubectl", "--context", self.context, "--namespace", self.namespace] + list(args)

    def kubectl(self, args, stdin=None, timeout=120, text=True):
        return core.run_argv(self.argv(args), stdin, timeout, text, "cluster '%s'" % self.name)

    def must(self, args, what, **kw):
        rc, out, err = self.kubectl(args, **kw)
        if rc != 0:
            raise NightshiftError("%s failed on cluster '%s':\n%s" % (what, self.name, err.strip()[-1500:]))
        return out

    def get(self, what, selector=None):
        """`kubectl get` as a list of objects."""
        args = ["get", what, "-o", "json"] + (["-l", selector] if selector else [])
        rc, out, err = self.kubectl(args, timeout=60)
        if rc != 0:
            raise NightshiftError("Cannot reach cluster '%s': %s" % (self.name, err.strip()[-300:]))
        return json.loads(out).get("items", [])

    def apply(self, objects, what):
        body = json.dumps({"apiVersion": "v1", "kind": "List", "items": objects})
        self.must(["apply", "-f", "-"], what, stdin=body.encode())

    def delete(self, what, wait=True):
        # foreground: a Job is gone only when its pods are, so the volume is free afterwards
        self.kubectl(["delete"] + list(what) + ["--ignore-not-found", "--cascade=foreground",
                                                "--wait=%s" % ("true" if wait else "false")], timeout=300)

    def group(self, run_id):
        """The objects of one shift: {"pvc", "job", "pods", "size"}."""
        return self.groups(run_id).get(run_id) or {"pvc": None, "job": None, "pods": [], "size": None}

    def groups(self, run_id=None):
        groups = {}
        for obj in self.get("pvc,jobs,pods", LABEL + ("=" + run_id if run_id else "")):
            g = groups.setdefault(obj["metadata"]["labels"][LABEL], {"pvc": None, "job": None, "pods": [], "size": None})
            if obj["kind"] == "Pod":
                g["pods"].append(obj)
            elif obj["kind"] == "Job":
                g["job"] = obj
            else:
                g["pvc"] = obj
                ann = obj["metadata"].get("annotations") or {}
                g["size"] = json.loads(ann.get(ANN_SIZE) or "null")
                g["snapshot"] = json.loads(ann.get(ANN_STATE) or "null")
        # a shift is its volume: pods or jobs whose volume is being deleted are leftovers
        return {rid: g for rid, g in groups.items() if g["pvc"] and not g["pvc"]["metadata"].get("deletionTimestamp")}

    # ---- the Machine contract -----------------------------------------------

    def check(self):
        rc, out, err = self.kubectl(["version", "-o", "json"], timeout=30)
        if rc != 0:
            raise NightshiftError("Cannot reach cluster '%s' (context %s).\n%s" % (self.name, self.context, err.strip()[-800:]))
        version = (json.loads(out).get("serverVersion") or {}).get("gitVersion", "?")
        facts = ["context %s" % self.context, "namespace %s" % self.namespace]
        res = {"ok": True, "status": "Kubernetes %s" % version, "hint": ""}
        rc, _, err = self.kubectl(["get", "namespace", self.namespace], timeout=30)
        if rc != 0 and "NotFound" in err:
            res.update(ok=False, status="Namespace %s does not exist" % self.namespace,
                       hint="kubectl --context %s create namespace %s" % (self.context, self.namespace))
        else:
            needed = ["jobs.batch", "persistentvolumeclaims", "secrets", "pods", "pods/exec"]
            with ThreadPoolExecutor(max_workers=len(needed)) as pool:
                allowed = list(pool.map(lambda r: self.kubectl(["auth", "can-i", "create", r], timeout=30)[0] == 0, needed))
            denied = [r for r, yes in zip(needed, allowed) if not yes]
            if denied:
                res.update(ok=False, status="You may not create %s in namespace %s" % (", ".join(denied), self.namespace),
                           hint="ask for a Role in that namespace that allows it")
        rc, out, _ = self.kubectl(["get", "nodes", "-o", "json"], timeout=30)  # optional: many users may not list nodes
        if rc == 0:
            nodes = [n["status"].get("allocatable") or {} for n in json.loads(out).get("items", [])]
            gpus = sum(int(n.get(self.gpu_resource) or 0) for n in nodes)
            facts.append("%d nodes now%s" % (len(nodes), ", %d GPUs" % gpus if gpus else ""))
        res["facts"] = ", ".join(facts)
        return res

    def sandbox_size(self, opts, base=None):
        """Validated {"cpu", "memory", "gpus", "pod_patch"} from options, cluster defaults and built-in defaults."""
        pick = lambda key: opts.get(key) or (base or {}).get(key) or self.size.get(key) or DEFAULT_SIZE.get(key)
        size = {"cpu": core.parse_cpu(pick("cpu")), "memory": core.fmt_size(core.parse_size(pick("memory"))),
                "gpus": None, "pod_patch": opts.get("pod_patch") or (base or {}).get("pod_patch")}
        gpus = opts.get("gpus") or (base or {}).get("gpus")
        if gpus:
            if not str(gpus).isdigit() or int(gpus) < 1:
                raise NightshiftError("On a cluster --gpus takes a number of GPUs, e.g. --gpus 1 (got '%s')." % gpus)
            size["gpus"] = int(gpus)
        if size["pod_patch"] is not None and not isinstance(size["pod_patch"], dict):
            raise NightshiftError("--pod-patch must be a JSON object of pod spec fields.")
        return size

    def prepare(self, opts, say):
        self.reject(opts, "docker_args")
        size = self.sandbox_size(opts)
        storage = core.fmt_size(core.parse_size(opts.get("storage") or self.size.get("storage") or DEFAULT_SIZE["storage"]))
        info = self.check()
        if not info["ok"]:
            raise NightshiftError("%s on cluster '%s'. Fix it with:\n\n    %s" % (info["status"], self.name, info["hint"]))
        say("Cluster %s is ready (%s, %s)" % (self.name, info["status"], info["facts"]))
        say("Sandbox size: %s CPU, %s memory%s, %s disk" % (
            size["cpu"], size["memory"], ", %d GPU" % size["gpus"] if size["gpus"] else "", storage))

    def resolve_image(self, image, dockerfile, custom, say):
        if image or self.image:
            return image or self.image
        if custom:
            raise NightshiftError(
                "This repository has its own .nightshift/Dockerfile, and a cluster cannot build it for you.\n"
                "Build and push it to a registry the cluster can pull from, then pass --image REGISTRY/IMAGE:TAG\n"
                "(or set it once with `nightshift cluster add %s --image ...`)." % self.name)
        return "%s:%s" % (DEFAULT_IMAGE_REPO, core.dockerfile_hash(dockerfile))

    def start(self, run_id, upload, env, image, opts, say):
        name = obj_name(run_id)
        labels = {"app.kubernetes.io/name": "nightshift", LABEL: run_id}
        size = dict(self.sandbox_size(opts), image=image)
        storage = core.fmt_size(core.parse_size(opts.get("storage") or self.size.get("storage") or DEFAULT_SIZE["storage"]))
        claim = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": storage}}}
        if self.storage_class:
            claim["storageClassName"] = self.storage_class
        objects = [
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "labels": labels}, "stringData": env},
            {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
             "metadata": {"name": name, "labels": labels, "annotations": {ANN_SIZE: json.dumps(size)}}, "spec": claim},
            job_manifest(run_id, size, self),
        ]
        try:
            self.apply(objects, "Creating the sandbox")
            pod = self.wait_running(run_id, say)
            with open(str(upload), "rb") as fh:
                self.must(["exec", "-i", pod, "-c", "sandbox", "--", "sh", "-c",
                           "tar -x -C /nightshift -f - && touch /nightshift/.ready"],
                          "Uploading to the sandbox", stdin=fh, timeout=1800)
        except BaseException:
            self.delete(["job,secret,pvc", "-l", LABEL + "=" + run_id], wait=False)
            raise

    def wait_running(self, run_id, say, timeout=START_TIMEOUT):
        """Wait for the shift pod to run; report what the cluster is waiting for. Returns the pod name."""
        deadline, last = time.time() + timeout, None
        while True:
            view = classify(self.group(run_id))
            if view["pod"]:
                return view["pod"]
            reason = view["waiting"] or view["failure"] or "the pod is being created"
            if any(reason.startswith(bad) for bad in BAD_IMAGE):
                raise NightshiftError("The cluster cannot pull the sandbox image:\n%s" % reason)
            if view["waiting"] is None:
                raise NightshiftError("The sandbox pod did not start on cluster '%s': %s" % (self.name, reason))
            if reason != last:
                say("  " + reason[:300])
                last = reason
            if time.time() > deadline:
                raise NightshiftError("The sandbox pod did not start within %s on cluster '%s'. Last status:\n%s"
                                      % (core.fmt_dur(timeout), self.name, reason))
            time.sleep(3)

    def fetch_states(self, run_id=None):
        groups = self.groups(run_id)
        full = run_id is not None  # a listing is served from snapshots; one shift gets its whole state
        with ThreadPoolExecutor(max_workers=8) as pool:
            return dict(zip(groups, pool.map(lambda rid: self.shift_state(rid, groups[rid], full), groups)))

    def shift_state(self, run_id, group, full):
        view = classify(group)
        if view["pod"]:
            rc, out, _ = self.kubectl(["exec", view["pod"], "-c", "sandbox", "--", "cat", "/nightshift/state.json"], timeout=45)
            return core.finish_state(self.parse_state(out if rc == 0 else ""), run_id, self.name, True)
        if view["waiting"] is not None:
            return core.finish_state({"status": "starting", "phase": "scheduling", "reason": view["waiting"]},
                                     run_id, self.name, False)
        snapshot = group.get("snapshot")
        if snapshot and not full:
            return core.finish_state(snapshot, run_id, self.name, False)
        st = self.parse_state(self.sh(run_id, "cat state.json 2>/dev/null", timeout=400)[1])
        st = core.finish_state(st, run_id, self.name, False, view["failure"] or core.LOST, starting_ok=False)
        if not snapshot:  # so that the next listing needs no pod
            compact = {k: st[k] for k in STATE_KEYS if k in st}
            for key in ("checks", "criteria"):
                compact[key] = [{"passed": c.get("passed")} for c in st.get(key) or []]
            self.kubectl(["annotate", "--overwrite", "pvc", obj_name(run_id), "%s=%s" % (ANN_STATE, json.dumps(compact))])
        return st

    @staticmethod
    def parse_state(text):
        try:
            return json.loads(text or "{}")
        except ValueError:
            return {}

    def pod_for(self, run_id):
        """A running pod that mounts the run directory: the shift's own, else an io pod."""
        with self._io_guard:
            lock = self._io_locks.setdefault((self.context, self.namespace, run_id), threading.Lock())
        with lock:
            group = self.group(run_id)
            if not group["pvc"]:
                raise NightshiftError("Shift %s was not found on cluster '%s'" % (run_id, self.name))
            view = classify(group)
            if view["pod"]:
                return view["pod"]
            if view["waiting"] is not None:
                # an io pod now could pin the new volume to a zone or node the shift cannot use
                raise NightshiftError("Shift %s has not started yet: %s" % (run_id, view["waiting"]))
            io, name = view["io"], obj_name(run_id) + "-io"
            usable = io and (io.get("status") or {}).get("phase") in ("Running", "Pending") \
                and not io["metadata"].get("deletionTimestamp")
            if io and not usable:
                self.delete(["pod", name])
                io = None
            if not io:
                self.apply([io_manifest(run_id, group["size"]["image"])], "Reaching the shift's volume")
            rc, _, err = self.kubectl(["wait", "--for=condition=Ready", "pod/" + name, "--timeout=300s"], timeout=330)
            if rc != 0:
                raise NightshiftError("Could not mount the volume of shift %s on cluster '%s':\n%s"
                                      % (run_id, self.name, err.strip()[-600:]))
            return name

    def sh_argv(self, run_id, script, tty=False):
        return self.argv(["exec", "-i"] + (["-t"] if tty else []) +
                         [self.pod_for(run_id), "-c", "sandbox", "--", "sh", "-c", "cd /nightshift && " + script])

    def shell_argv(self, run_id):
        return self.sh_argv(run_id, "cd /workspace && exec bash", tty=True)

    def stop(self, run_id):
        name, view = obj_name(run_id), classify(self.group(run_id))
        if view["pod"]:
            # the STOP file tells the runner that this is the user, not the cluster taking the node away
            self.kubectl(["exec", view["pod"], "-c", "sandbox", "--", "touch", "/nightshift/STOP"])
            rc, _, _ = self.kubectl(["wait", "--for=condition=complete", "job/" + name, "--timeout=150s"], timeout=180)
            if rc == 0:
                return
        self.delete(["job", name])  # not started yet, or not listening: the volume keeps the work

    def resume(self, run_id, add="2h", opts=None):
        opts = opts or {}
        name, group = obj_name(run_id), self.group(run_id)
        if not group["pvc"]:
            raise NightshiftError("Shift %s was not found on cluster '%s'" % (run_id, self.name))
        view = classify(group)
        if view["pod"] or view["waiting"] is not None:
            raise NightshiftError("Shift %s is still running. Stop it first:  nightshift stop %s" % (run_id, run_id))
        size = dict(self.sandbox_size(opts, base=group["size"]), image=group["size"]["image"])
        if opts.get("storage"):
            patch = {"spec": {"resources": {"requests": {"storage": core.fmt_size(core.parse_size(opts["storage"]))}}}}
            self.must(["patch", "pvc", name, "--type=merge", "-p", json.dumps(patch)], "Growing the volume")
        req = json.dumps({"add_seconds": core.parse_duration(add)})
        self.sh_must(run_id, "cat > RESUME && rm -f STOP", "Resuming the shift", stdin=req.encode(), timeout=400)
        self.delete(["job/" + name, "pod/" + name + "-io"])  # the volume attaches to one node at a time
        self.must(["annotate", "--overwrite", "pvc", name, "%s=%s" % (ANN_SIZE, json.dumps(size)), ANN_STATE + "-"],
                  "Resuming the shift")
        self.apply([job_manifest(run_id, size, self)], "Resuming the shift")

    def remove(self, run_id):
        self.delete(["job,pod,secret,pvc", "-l", LABEL + "=" + run_id], wait=False)

    def export_bundle(self, run_id, rng, image):
        return self.sh(run_id, "git -c safe.directory=* -C workspace bundle create - %s" % shlex.quote(rng),
                       timeout=900, text=False)


def current_context():
    rc, out, err = core.run_argv(["kubectl", "config", "current-context"], timeout=20)
    if rc != 0 or not out.strip():
        raise NightshiftError("kubectl has no current context. Pass one with --context (see `kubectl config get-contexts`).")
    return out.strip()
