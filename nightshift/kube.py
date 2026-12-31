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
docs/kubernetes-namespace.yaml is a namespace with the least a user of this backend needs.
"""
import base64
import copy
import getpass
import gzip
import json
import re
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import core
from .core import Machine, NightshiftError

LABEL = "nightshift.run"           # value: the shift id
ROLE = "nightshift.role"           # "shift" (the Job's pods) or "io"
OWNER = "nightshift.owner"         # who started the shift. It tells people apart, it does not keep anyone out
ANN_SIZE = "nightshift.dev/sandbox"  # on the PVC: {"image", "cpu", "memory", "gpus", "pod_patch", "owner", "secret", "env"}
ANN_STATE = "nightshift.dev/state"   # on the PVC: compact state of a shift whose pod is gone
ANN_USED = "nightshift.dev/used"     # on the PVC: when its Job was last deleted, which leaves no other trace of the time
DEFAULT_SIZE = {"cpu": "2", "memory": "8Gi", "storage": "20Gi"}
DEFAULT_IMAGE_REPO = "ghcr.io/ccomkhj/nightshift-sandbox"
GPU_RESOURCE = "nvidia.com/gpu"
MIN_VERSION = (1, 31)
START_TIMEOUT = 1800               # a new node, a volume and a large image can take a while
IO_TTL = 900                       # an io pod ends by itself after this many seconds
NO_POD = "the pod is being created"
MANIFEST_LIMIT = 1000 * 1000       # a ConfigMap holds at most 1 MiB
NO_UPLOAD = 64                     # exit code of a pod that never received its upload
# what nightshift does in the namespace, as (verb, resource)
PERMISSIONS = [(verb, res) for res, verbs in (
    ("jobs.batch", "get list watch create delete"), ("persistentvolumeclaims", "get list create patch delete"),
    ("secrets", "get list create patch delete"), ("configmaps", "list create delete"), ("pods", "get list watch create delete"), ("pods/exec", "create"))
    for verb in verbs.split()]
STATE_KEYS = ("id", "goal", "status", "phase", "reason", "agent", "branch", "started_at", "finished_at",
              "budget_seconds", "spent_seconds", "cost_usd", "iteration", "diff")

# The pod waits for the upload, then becomes the runner. A pod that replaces a lost one
# finds the run directory already there and continues at once.
BOOT = ("i=0; until [ -f /nightshift/.ready ]; do i=$((i+1)); "
        "if [ $i -gt %d ]; then echo 'nightshift: nothing was uploaded' >&2; exit %d; fi; sleep 1; done; "
        "exec python3 /nightshift/runner.py" % (START_TIMEOUT, NO_UPLOAD))
BAD_IMAGE = ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull")


def obj_name(run_id):
    return "nightshift-" + run_id


def labels_of(run_id, size, role=None):
    """The labels of an object of a shift. `size` is the ANN_SIZE record; one of an older version has no owner."""
    labels = {"app.kubernetes.io/name": "nightshift", LABEL: run_id}
    if role:
        labels[ROLE] = role
    if size.get("owner"):
        labels[OWNER] = size["owner"]
    return labels


def current_user():
    """The name of the user as a label value: from their git email, else from their login. None if there is neither."""
    try:
        email = core.run_argv(["git", "config", "user.email"], timeout=20)[1]
    except NightshiftError:   # no git here
        email = ""
    try:
        login = getpass.getuser()
    except (ImportError, KeyError, OSError):   # an account without a name, e.g. in a container
        login = ""
    valid = [re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:63].strip("-._") for name in (email.strip().split("@")[0], login)]
    return next((name for name in valid if name), None)


def merge(base, patch):
    """Deep-merge `patch` into `base`. Dicts merge, lists of objects (volumes, volumeMounts, env, ...)
    are added to, everything else is replaced."""
    for key, value in patch.items():
        old = base.get(key)
        if isinstance(value, dict) and isinstance(old, dict):
            merge(old, value)
        elif isinstance(value, list) and isinstance(old, list) and all(isinstance(v, dict) for v in value + old):
            base[key] = old + value
        else:
            base[key] = value
    return base


def documents(objects):
    """Objects as the text `kubectl create -f` reads. It starts with a separator because older kubectls take a
    stream that starts with "{" for JSON, and then fail at the first separator. Characters outside ASCII stay
    as they are: JSON escapes some of them in a way that YAML does not know."""
    return "".join("---\n%s\n" % json.dumps(o, indent=1, ensure_ascii=False) for o in objects)


def pod_spec(run_id, size, cluster):
    """The pod of a shift. `size` is the ANN_SIZE record; `cluster` a KubeMachine."""
    name = obj_name(run_id)
    resources = {"cpu": size["cpu"], "memory": size["memory"]}
    limits = dict(resources)
    tolerations = list(cluster.tolerations)
    if size.get("gpus"):
        limits[cluster.gpu_resource] = str(size["gpus"])
        tolerations.append({"key": cluster.gpu_resource, "operator": "Exists", "effect": "NoSchedule"})
    container = {
        "name": "sandbox", "image": size["image"], "command": ["sh", "-c", BOOT], "workingDir": "/workspace",
        "envFrom": [{"secretRef": size.get("secret") or {"name": name}}],
        # requests == limits: the pod is in the Guaranteed class, the last one evicted under pressure
        "resources": {"requests": resources, "limits": limits},
        "volumeMounts": [{"name": "run", "mountPath": "/nightshift"},
                         {"name": "run", "mountPath": "/workspace", "subPath": "workspace"},
                         {"name": "shm", "mountPath": "/dev/shm"}],
    }
    if size.get("env"):   # "$$" is a "$" here: Kubernetes would replace "$(NAME)"
        container["env"] = [{"name": k, "value": v.replace("$", "$$")} for k, v in sorted(size["env"].items())]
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
    return pod


def job_manifest(run_id, size, cluster):
    return {
        "apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": obj_name(run_id), "labels": labels_of(run_id, size)},
        "spec": {
            # a safety net: the runner itself gives up after a few crashes in a row, and can then still report
            "backoffLimit": 10,
            "podFailurePolicy": {"rules": [
                {"action": "FailJob", "onExitCodes": {"containerName": "sandbox", "operator": "In", "values": [NO_UPLOAD]}},
                # losing the node is not a failure of the shift: it does not count against backoffLimit.
                # `status` looks redundant, but clusters before 1.35 reject the Job without it
                {"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget", "status": "True"}]}]},
            "template": {
                "metadata": {"labels": labels_of(run_id, size, "shift"),
                             # an overnight run must not be moved to save a few cents
                             "annotations": {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false",
                                             "karpenter.sh/do-not-disrupt": "true"}},
                "spec": pod_spec(run_id, size, cluster)},
        },
    }


def io_manifest(run_id, size, cluster):
    """A small pod that mounts the volume of a shift whose own pod is gone. It is the shift's pod
    (so it can pull the same image and run on the same nodes) without its size and credentials."""
    pod = pod_spec(run_id, dict(size, gpus=None), cluster)
    pod["terminationGracePeriodSeconds"] = 1
    box = pod["containers"][0]
    box.pop("envFrom")
    box["command"] = ["sleep", str(IO_TTL)]
    box["resources"] = {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "1", "memory": "2Gi"}}
    return {"apiVersion": "v1", "kind": "Pod", "spec": pod,
            "metadata": {"name": obj_name(run_id) + "-io", "labels": labels_of(run_id, size, "io")}}


def pod_wait_reason(pod):
    """Why a pending pod is not running yet, in the cluster's own words."""
    status = pod.get("status") or {}
    for cs in status.get("containerStatuses") or []:
        waiting = (cs.get("state") or {}).get("waiting") or {}
        if waiting.get("reason") == "ContainerCreating":
            return "preparing the volume and the image (the first pull of an image on a node can take minutes)"
        if waiting.get("reason"):
            return ("%s %s" % (waiting["reason"], waiting.get("message") or "")).strip()
    for cond in status.get("conditions") or []:
        if cond.get("type") == "PodScheduled" and cond.get("status") != "True":
            return "waiting for a node: %s" % (cond.get("message") or cond.get("reason") or "not scheduled yet")
    return NO_POD


def pod_failure(pod, size):
    """What killed a failed pod, if the cluster knows, phrased with the way out."""
    status = pod.get("status") or {}
    for cs in status.get("containerStatuses") or []:
        ended = (cs.get("state") or {}).get("terminated") or {}
        if ended.get("exitCode") == NO_UPLOAD:
            return "the upload never arrived, so the shift did not start. Delete it with `nightshift rm` and run it again"
        if ended.get("reason") == "OOMKilled":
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
            out["waiting"] = NO_POD
    return out


class KubeMachine(Machine):
    """A namespace in a Kubernetes cluster."""
    kind = "k8s"
    has_manifest = True
    _io_locks = {}
    _io_guard = threading.Lock()

    def __init__(self, name, context=None, namespace="nightshift", image=None, storage_class=None,
                 node_selector=None, tolerations=None, size=None, gpu_resource=None, env=None, pod_patch=None, **_):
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
        self.env = dict(env or {})
        self.pod_patch = dict(pod_patch or {})   # merged into the pod of every new shift, before --pod-patch

    def to_dict(self):
        return {"kind": "k8s", "context": self.context, "namespace": self.namespace, "image": self.image,
                "storage_class": self.storage_class, "node_selector": self.node_selector,
                "tolerations": self.tolerations, "size": self.size, "gpu_resource": self.gpu_resource,
                "env": self.env, "pod_patch": self.pod_patch}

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

    def create(self, objects, what, dry_run=False):
        """`kubectl create`, not `apply`: apply would copy the Secret in clear text into an annotation.
        Separate documents, not a List: kubectl leaves the validation of those to the cluster."""
        self.must(["create", "-f", "-"] + (["--dry-run=server"] if dry_run else []), what, stdin=documents(objects).encode())

    def preflight(self, run_id, size, objects=()):
        """Ask the cluster whether it would accept these objects and the pod of the Job. A Job is always
        accepted; when a policy or quota then forbids its pod, the shift would wait forever."""
        pod = {"apiVersion": "v1", "kind": "Pod", "spec": pod_spec(run_id, size, self),
               "metadata": {"name": obj_name(run_id) + "-check", "labels": {LABEL: run_id}}}
        try:
            self.create(list(objects) + [pod], "Starting a sandbox here is not allowed: the check", dry_run=True)
        except NightshiftError as exc:
            if "does not support dry run" not in str(exc):  # an admission webhook we cannot ask
                raise

    def why_no_pod(self, run_id):
        """The Job controller's own words when it cannot create the pod (a quota, a policy)."""
        rc, out, _ = self.kubectl(["get", "events", "-o", "json", "--field-selector",
                                   "involvedObject.kind=Job,reason=FailedCreate,involvedObject.name=" + obj_name(run_id)], timeout=30)
        events = json.loads(out).get("items", []) if rc == 0 else []  # optional: a user may not read events
        return "the cluster refuses the pod: %s" % events[-1].get("message") if events else NO_POD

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
            hint = "\nSee the contexts you have with:  kubectl config get-contexts" if "does not exist" in err else ""
            raise NightshiftError("Cannot reach cluster '%s' (context %s).\n%s%s" % (self.name, self.context, err.strip()[-800:], hint))
        version = (json.loads(out).get("serverVersion") or {}).get("gitVersion", "?")
        facts = ["context %s" % self.context, "namespace %s" % self.namespace]
        res = {"ok": True, "status": "Kubernetes %s" % version, "hint": ""}
        rc, _, err = self.kubectl(["get", "namespace", self.namespace], timeout=30)
        if rc != 0 and "NotFound" in err:
            res.update(ok=False, status="Namespace %s does not exist" % self.namespace,
                       hint="kubectl --context %s create namespace %s" % (self.context, self.namespace))
        else:
            with ThreadPoolExecutor(max_workers=8) as pool:
                allowed = list(pool.map(lambda p: self.kubectl(["auth", "can-i"] + list(p), timeout=30)[0] == 0, PERMISSIONS))
            denied = ["%s %s" % p for p, yes in zip(PERMISSIONS, allowed) if not yes]
            if denied:
                res.update(ok=False, status="You may not %s in namespace %s" % (", ".join(denied), self.namespace),
                           hint="have an admin apply https://github.com/ccomkhj/nightshift/blob/main/docs/kubernetes-namespace.yaml")
        number = re.match(r"v?(\d+)\.(\d+)", version)
        if res["ok"] and number and tuple(map(int, number.groups())) < MIN_VERSION:
            res.update(ok=False, status="Kubernetes %s is too old" % version,
                       hint="have an admin upgrade the cluster to Kubernetes %d.%d or newer" % MIN_VERSION)
        if res["ok"]:
            res.update(self.check_storage_class(facts))
        rc, out, _ = self.kubectl(["get", "nodes", "-o", "json"], timeout=30)  # optional: many users may not list nodes
        if rc == 0:
            nodes = [n["status"].get("allocatable") or {} for n in json.loads(out).get("items", [])]
            gpus = sum(int(n.get(self.gpu_resource) or 0) for n in nodes)
            facts.append("%d nodes now%s" % (len(nodes), ", %d GPUs" % gpus if gpus else ""))
        res["facts"] = ", ".join(facts)
        return res

    def check_storage_class(self, facts):
        """What check() must add when no volume can be created: without a class, a shift waits forever. A class that
        is named but missing is only a fact: volumes made by hand may carry the name of a class that does not exist."""
        rc, out, _ = self.kubectl(["get", "storageclasses", "-o", "json"], timeout=30)
        if rc != 0:   # they belong to the whole cluster: many users may not list them
            return {}
        classes = {c["metadata"]["name"]: c["metadata"].get("annotations") or {} for c in json.loads(out).get("items", [])}
        if self.storage_class in classes:
            return {}
        if self.storage_class:
            facts.append("no StorageClass %s: only volumes made by hand can be used" % self.storage_class)
            return {}
        if any(k.endswith("/is-default-class") and v == "true" for ann in classes.values() for k, v in ann.items()):
            return {}
        hint = ("register the cluster again with one of its classes (%s): --storage-class of `cluster add`, or \"storage_class\" "
                "in the file for `cluster join`" % ", ".join(sorted(classes))) if classes else "have an admin create a StorageClass"
        return {"ok": False, "status": "The cluster has no default StorageClass", "hint": hint}

    def sandbox_size(self, opts, base=None):
        """Validated {"cpu", "memory", "gpus", "pod_patch"} from options, cluster defaults and built-in defaults.
        `base` is the size a shift already has."""
        pick = lambda key: opts.get(key) or (base or {}).get(key) or self.size.get(key) or DEFAULT_SIZE.get(key)
        size = {"cpu": core.parse_cpu(pick("cpu")), "memory": core.fmt_size(core.parse_size(pick("memory"))),
                "gpus": None, "pod_patch": opts.get("pod_patch") or (base or {}).get("pod_patch")}
        if size["pod_patch"] is not None and not isinstance(size["pod_patch"], dict):
            raise NightshiftError("--pod-patch must be a JSON object of pod spec fields.")
        if base is None and self.pod_patch:
            size["pod_patch"] = merge(copy.deepcopy(self.pod_patch), size["pod_patch"] or {})
        gpus = opts.get("gpus") or (base or {}).get("gpus")
        if gpus:
            if not str(gpus).isdigit() or int(gpus) < 1:
                raise NightshiftError("On a cluster --gpus takes a number of GPUs, e.g. --gpus 1 (got '%s')." % gpus)
            size["gpus"] = int(gpus)
        return size

    def volume_size(self, opts):
        return core.fmt_size(core.parse_size(opts.get("storage") or self.size.get("storage") or DEFAULT_SIZE["storage"]))

    def prepare(self, opts, say):
        self.reject(opts, "docker_args")
        size = self.sandbox_size(opts)
        storage = self.volume_size(opts)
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
                "To set it once, register the cluster again with everything it has now and the image: --image of\n"
                "`nightshift cluster add`, or \"image\" in the file for `nightshift cluster join`.")
        return "%s:%s" % (DEFAULT_IMAGE_REPO, core.dockerfile_hash(dockerfile))

    def start(self, run_id, upload, env, image, opts, say):
        size = dict(self.sandbox_size(opts), image=image, owner=current_user())
        objects = self.objects(run_id, size, env, opts)
        self.preflight(run_id, size, objects)
        try:
            self.create(objects, "Creating the sandbox")
            pod = self.wait_running(run_id, say)
            with open(str(upload), "rb") as fh:
                self.must(["exec", "-i", pod, "-c", "sandbox", "--", "sh", "-c",
                           "tar -x -C /nightshift -f - && touch /nightshift/.ready"],
                          "Uploading to the sandbox", stdin=fh, timeout=1800)
        except BaseException:
            self.delete(["job,secret,pvc", "-l", LABEL + "=" + run_id], wait=False)
            raise

    def objects(self, run_id, size, env, opts):
        """The Secret, PersistentVolumeClaim and Job of a shift."""
        name = obj_name(run_id)
        labels = labels_of(run_id, size)
        claim = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": self.volume_size(opts)}}}
        if self.storage_class:
            claim["storageClassName"] = self.storage_class
        return [
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "labels": labels}, "stringData": env},
            {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
             "metadata": {"name": name, "labels": labels, "annotations": {ANN_SIZE: json.dumps(size)}}, "spec": claim},
            job_manifest(run_id, size, self),
        ]

    def manifest(self, run_id, upload, secret, image, opts):
        """A shift for `kubectl create -f`. It is what start() creates, except that the upload travels in a
        ConfigMap and the credentials are a Secret of the namespace that the user made beforehand. The cluster's
        own variables stand in the pod, where they win over that Secret."""
        self.reject(opts, "docker_args")
        name = obj_name(run_id)
        with open(str(upload), "rb") as fh:
            blob = gzip.compress(fh.read(), mtime=0)
        if len(blob) > MANIFEST_LIMIT:
            raise NightshiftError("The repository is too large for a manifest (%.1f MB compressed, at most %.1f). Start it with "
                                  "`nightshift run` instead." % (len(blob) / 1e6, MANIFEST_LIMIT / 1e6))
        env = dict(self.env)
        if core.pays_for_claude(env):
            env[core.CLAUDE_TOKEN] = ""   # the Secret may hold one, and the runner would prefer it
        size = dict(self.sandbox_size(opts), image=image, owner=current_user(), secret=secret, env=env)
        _, claim, job = self.objects(run_id, size, {}, opts)
        config = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "labels": claim["metadata"]["labels"]},
                  "binaryData": {"upload.tar.gz": base64.b64encode(blob).decode()}}
        pod = job["spec"]["template"]["spec"]
        pod["volumes"].append({"name": "upload", "configMap": {"name": name}})
        box = pod["containers"][0]
        box["volumeMounts"].append({"name": "upload", "mountPath": "/upload"})
        box["command"] = ["sh", "-c", "[ -f /nightshift/.ready ] || { tar -xzf /upload/upload.tar.gz -C /nightshift && "
                                      "touch /nightshift/.ready; } || exit %d; exec python3 /nightshift/runner.py" % NO_UPLOAD]
        for obj in (config, claim, job):
            obj["metadata"]["namespace"] = self.namespace
        return documents((config, claim, job))

    def wait_running(self, run_id, say, timeout=START_TIMEOUT):
        """Wait for the shift pod to run; report what the cluster is waiting for. Returns the pod name."""
        deadline, last = time.time() + timeout, None
        while True:
            view = classify(self.group(run_id))
            if view["pod"]:
                return view["pod"]
            reason = view["waiting"] or view["failure"] or "it ended at once"
            if reason == NO_POD:
                reason = self.why_no_pod(run_id)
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
            states = dict(zip(groups, pool.map(lambda rid: self.shift_state(rid, groups[rid], full) if full
                                               else self.listed_state(rid, groups[rid]), groups)))
        for rid, st in states.items():
            st["owner"] = (groups[rid]["size"] or {}).get("owner")
        return states

    def listed_state(self, run_id, group):
        """One shift that cannot be read, because a quota refuses its io pod say, must not hide the others."""
        try:
            return self.shift_state(run_id, group, False)
        except NightshiftError as exc:
            return {"id": run_id, "machine": self.name, "status": "unreachable", "reason": str(exc), "alive": False}

    def shift_state(self, run_id, group, full):
        view = classify(group)
        if view["pod"]:
            rc, out, _ = self.kubectl(["exec", view["pod"], "-c", "sandbox", "--", "cat", "/nightshift/state.json"], timeout=45)
            if rc != 0 and self.has_ended(run_id, view["pod"]):
                return self.shift_state(run_id, self.group(run_id), full)
            return core.finish_state(self.parse_state(out if rc == 0 else ""), run_id, self.name, True)
        if view["waiting"] is not None:
            reason = self.why_no_pod(run_id) if view["waiting"] == NO_POD else view["waiting"]
            return core.finish_state({"status": "starting", "phase": "scheduling", "reason": reason},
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
                try:
                    self.create([io_manifest(run_id, group["size"], self)], "Reaching the shift's volume")
                except NightshiftError as exc:
                    if "AlreadyExists" not in str(exc):  # the dashboard or a teammate was faster
                        raise
            rc, _, err = self.kubectl(["wait", "--for=condition=Ready", "pod/" + name, "--timeout=300s"], timeout=330)
            if rc != 0:
                io = classify(self.group(run_id))["io"]
                raise NightshiftError("Could not mount the volume of shift %s on cluster '%s':\n%s"
                                      % (run_id, self.name, pod_wait_reason(io) if io else err.strip()[-600:]))
            return name

    def has_ended(self, run_id, pod):
        """After a failed exec: was it because the pod has just ended? For some seconds the cluster still calls
        such a pod running. If so, wait until the cluster has noticed, so that the caller can look again."""
        if self.kubectl(["exec", pod, "-c", "sandbox", "--", "true"], timeout=45)[0] == 0:
            return False
        for _ in range(30):
            if classify(self.group(run_id))["pod"] != pod:
                return True
            time.sleep(1)
        return False

    def exec_argv(self, pod, script, tty=False):
        return self.argv(["exec", "-i"] + (["-t"] if tty else []) +
                         [pod, "-c", "sandbox", "--", "sh", "-c", "cd /nightshift && " + script])

    def sh_argv(self, run_id, script, tty=False):
        return self.exec_argv(self.pod_for(run_id), script, tty)

    def sh(self, run_id, script, stdin=None, timeout=180, text=True):
        pod = self.pod_for(run_id)
        run = lambda: core.run_argv(self.exec_argv(pod, script), stdin, timeout, text, "cluster '%s'" % self.name)
        res = run()
        if res[0] != 0 and not pod.endswith("-io") and self.has_ended(run_id, pod):
            pod = self.pod_for(run_id)
            res = run()
        return res

    def shell_argv(self, run_id):
        return self.sh_argv(run_id, "cd /workspace && exec bash", tty=True)

    def note_use(self, run_id):
        """Before a Job is deleted: docs/kubernetes-cleanup.yaml tells the age of a shift without one by its volume."""
        self.kubectl(["annotate", "--overwrite", "pvc", obj_name(run_id),
                      "%s=%s" % (ANN_USED, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))])

    def stop(self, run_id):
        name, view = obj_name(run_id), classify(self.group(run_id))
        if view["pod"]:
            # the STOP file tells the runner that this is the user, not the cluster taking the node away
            self.kubectl(["exec", view["pod"], "-c", "sandbox", "--", "touch", "/nightshift/STOP"])
            rc, _, _ = self.kubectl(["wait", "--for=condition=complete", "job/" + name, "--timeout=150s"], timeout=180)
            if rc == 0:
                return
        self.note_use(run_id)
        self.delete(["job", name])  # not started yet, or not listening: the volume keeps the work

    def resume(self, run_id, add="2h", opts=None):
        opts = opts or {}
        name, group = obj_name(run_id), self.group(run_id)
        if not group["pvc"]:
            raise NightshiftError("Shift %s was not found on cluster '%s'" % (run_id, self.name))
        view = classify(group)
        if view["pod"] or view["waiting"] is not None:
            raise NightshiftError("Shift %s is still running. Stop it first:  nightshift stop %s" % (run_id, run_id))
        size = dict(self.sandbox_size(opts, base=group["size"]), image=group["size"]["image"],
                    owner=group["size"].get("owner"), secret=group["size"].get("secret"))
        if group["size"].get("env"):   # what the user now sets goes into the Secret, and must not be hidden by the pod's own
            size["env"] = {k: v for k, v in group["size"]["env"].items() if k not in (opts.get("env") or {})}
        self.preflight(run_id, size)
        if opts.get("env"):  # through stdin: arguments are visible to every user of this computer
            self.must(["patch", "secret", (size["secret"] or {}).get("name", name), "--type=merge", "--patch-file=/dev/stdin"], "Updating the credentials",
                      stdin=json.dumps({"stringData": opts["env"]}).encode())
        if opts.get("storage"):
            patch = {"spec": {"resources": {"requests": {"storage": core.fmt_size(core.parse_size(opts["storage"]))}}}}
            self.must(["patch", "pvc", name, "--type=merge", "-p", json.dumps(patch)], "Growing the volume")
        req = json.dumps({"add_seconds": core.parse_duration(add)})
        self.sh_must(run_id, "cat > RESUME && rm -f STOP", "Resuming the shift", stdin=req.encode(), timeout=400)
        self.note_use(run_id)
        self.delete(["job/" + name, "pod/" + name + "-io"])  # the volume attaches to one node at a time
        self.must(["annotate", "--overwrite", "pvc", name, "%s=%s" % (ANN_SIZE, json.dumps(size)), ANN_STATE + "-"],
                  "Resuming the shift")
        self.create([job_manifest(run_id, size, self)], "Resuming the shift")

    def remove(self, run_id):
        self.delete(["job,pod,secret,configmap,pvc", "-l", LABEL + "=" + run_id], wait=False)


def read_profile(path):
    """The cluster that a file for `nightshift cluster join` describes: a JSON object with a "name" and any key
    of KubeMachine.to_dict(). Someone else wrote it, so whatever is wrong with it is an error here."""
    def must(fine, why, *args):
        if not fine:
            raise NightshiftError("%s: %s" % (path, why % args))
    try:
        entry = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NightshiftError("%s cannot be read as JSON: %s" % (path, exc))
    must(isinstance(entry, dict), "it must hold one JSON object")
    known = dict(KubeMachine("-", context="-").to_dict(), name="-")
    del known["kind"]
    unknown = sorted(set(entry) - set(known))
    must(not unknown, "unknown key %s. Known are: %s", ", ".join(unknown), ", ".join(sorted(known)))
    entry = {k: v for k, v in entry.items() if v is not None}
    for key, value in entry.items():
        want = type(known[key] if known[key] is not None else "")
        must(isinstance(value, want), '"%s" must be %s', key, {str: "a text", dict: "an object", list: "a list"}[want])
    for key in ("name", "context"):
        must(entry.get(key), '"%s" is missing', key)
    for key in ("node_selector", "size", "env"):
        for k, v in entry.get(key, {}).items():
            must(isinstance(v, str), '"%s" in "%s" must be a text, in quotes', k, key)
    must(set(entry.get("size", {})) <= set(DEFAULT_SIZE), '"size" can hold %s', ", ".join(DEFAULT_SIZE))
    must(all(isinstance(t, dict) for t in entry.get("tolerations", [])), '"tolerations" must be a list of objects')
    must(re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", entry.get("namespace", "nightshift")),   # kubectl would take "--x" for an option
         '"namespace" must be a name of lower-case letters, digits and hyphens')
    container = entry.get("pod_patch", {}).get("container", {})
    must(isinstance(container, dict), '"container" in "pod_patch" must be an object')
    patched = container.get("env", [])
    must(isinstance(patched, list) and all(isinstance(e, dict) for e in patched), '"env" in "pod_patch" must be a list of objects')
    for key in (e.get("name") for e in patched):
        must(key != core.CLAUDE_TOKEN and key not in core.CLAUDE_BILLED, 'set %s in "env", not in "pod_patch": '
             'nightshift must know who pays for Claude', key)
    for key in core.CLAUDE_SECRETS:
        must(key not in entry.get("env", {}), '"env" must not hold %s: everyone who gets this file can read it. Let the '
             'cluster pay, e.g. with CLAUDE_CODE_USE_BEDROCK, or have everyone run `nightshift login`', key)
    core.check_env(entry.get("env", {}))
    return KubeMachine(**entry)


def current_context():
    rc, out, err = core.run_argv(["kubectl", "config", "current-context"], timeout=20)
    if rc != 0 or not out.strip():
        raise NightshiftError("kubectl has no current context. Pass one with --context (see `kubectl config get-contexts`).")
    return out.strip()
