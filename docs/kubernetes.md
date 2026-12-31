# Kubernetes

A single machine is as big as it is. On a cluster, each shift asks for what it needs.

```bash
# Once: register a namespace of a cluster your kubectl can already reach.
nightshift cluster add big --context my-cluster --create-namespace
nightshift demo --on big                  # check the cluster in a minute: a scripted agent, no login
nightshift demo --on big --agent claude   # the same with Claude on your subscription

# Size the sandbox per shift. With a node autoscaler, the node appears for the shift and goes away after it.
nightshift run "Make import of data/large.parquet at least 3x faster" \
  -d "python bench/check_speedup.py --min 3.0" --on big --cpu 32 --memory 128g --storage 200g

# Ran out of memory at 3 am? The workspace is on a volume. Continue in a bigger pod.
nightshift resume --memory 256g
```

No cluster at hand? The one in Docker Desktop, kind or minikube works too:
`nightshift cluster add laptop --context docker-desktop --create-namespace`.

Everything else (`status`, `logs`, `tell`, `stop`, `report`, `pull`, the dashboard) works the same.

## How it works

A shift on a cluster is three objects in your namespace, and nothing else:

| Object | What it is |
|---|---|
| **PersistentVolumeClaim** | The run directory and workspace. It *is* the shift: it outlives every pod. |
| **Job** | Runs the loop in a pod with the CPU, memory and GPUs you asked for. |
| **Secret** | The sandbox environment (the agent's credentials). |

A shift submitted with `kubectl` has a ConfigMap with the upload instead, and shares the Secret you made.

- **Sized per shift.** `--cpu`, `--memory`, `--gpus N`, `--storage`. Requests equal limits, so the pod
  is the last to be evicted. Defaults are 2 CPUs, 8Gi and 20Gi; set your own per cluster with
  `nightshift cluster add ... --cpu 8 --memory 32g`.
- **Survives losing the node.** If a spot instance is reclaimed or a node is drained, the Job starts
  a new pod on the same volume and the shift continues after its last committed session. Such
  interruptions do not count as failures. This makes cheap spot GPUs usable for overnight work.
- **Costs nothing when done.** When the loop ends the pod ends, and the autoscaler can remove the
  node. Reading the report or pulling the branch later starts a tiny short-lived pod on the volume.
- **Tells you why it waits.** While the cluster finds a node, `nightshift run` and `nightshift status`
  show the scheduler's own message. If a quota or a policy of the cluster forbids the sandbox, `run` fails
  at once with the cluster's reason.
- **Survives running out of memory.** The agent is told that it hit the limit, so that it can use less.
  If it keeps happening, the shift ends with a report that says so, and `nightshift resume --memory 16g`
  continues it in a bigger pod.
- **Replaces credentials.** A token expired during the night? Run `nightshift login`, then
  `nightshift resume -e CLAUDE_CODE_OAUTH_TOKEN`.
- **No cluster access from the sandbox.** The pod gets no service account token.
- **Your kubectl.** nightshift calls the `kubectl` you already use, so SSO and exec plugins work. The
  context is pinned when you register the cluster; nightshift never follows `kubectl config current-context`.

## What the cluster needs

Kubernetes 1.31 or newer, a default StorageClass (or `--storage-class`), and
permission for you to manage Jobs, PersistentVolumeClaims, Secrets and Pods in the namespace.
`nightshift machine check` verifies all three (the StorageClass only if you may list them). For node pools, use
`--node-selector pool=agents` and `--toleration dedicated=agents:NoSchedule` at `cluster add`. Anything else in the pod spec
(a `runtimeClassName` such as gVisor, `imagePullSecrets`, a priority class) goes through
`--pod-patch FILE.json`. Lists of objects such as volumes are added to what nightshift sets. This mounts a
dataset that is already in the cluster:

```json
{"volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "datasets"}}],
 "container": {"volumeMounts": [{"name": "data", "mountPath": "/data", "readOnly": true}]}}
```

The sandbox image is pulled from `ghcr.io/ccomkhj/nightshift-sandbox`. A cluster cannot build a
`.nightshift/Dockerfile`: build and push that image yourself and pass `--image`.

## For a team

On EKS, follow [Set up a shared EKS cluster](eks/README.md). Elsewhere, an admin applies
[`kubernetes-namespace.yaml`](kubernetes-namespace.yaml) once: a namespace, a Role with the least nightshift needs,
limits for one shift and for all together, and a NetworkPolicy that keeps sandboxes away from the
cluster and your private network (if your network plugin enforces such policies).
[`kubernetes-cleanup.yaml`](kubernetes-cleanup.yaml) is optional. It deletes shifts 14 days after they ended, also
those that nobody pulled. Members of the namespace
see the same shifts and [can read each other's credentials](security.md#in-a-shared-namespace).

Then write the cluster down once, in a file that everyone can get:

```json
{"name": "team", "context": "my-cluster", "namespace": "nightshift", "storage_class": "gp3",
 "node_selector": {"dedicated": "nightshift"},
 "tolerations": [{"key": "dedicated", "operator": "Equal", "value": "nightshift", "effect": "NoSchedule"}],
 "size": {"cpu": "4", "memory": "16Gi", "storage": "50Gi"},
 "env": {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "eu-central-1"},
 "pod_patch": {"serviceAccountName": "nightshift-bedrock"}}
```

```bash
nightshift cluster join team.json      # after the file changes: again, with --replace
nightshift run "Fix the failing tests" --done-when "make test"
```

- **Only `name` and `context` are required.** `context` must be what the cluster is called in everyone's
  kubeconfig. Apart from `env` and `pod_patch`, the keys are the options of `cluster add` with `_` for `-`.
- **`env`** goes into every shift. What a user sets in `~/.nightshift/env` or with `--env` wins.
- **`pod_patch`** goes into every new shift. `--pod-patch` is merged over it.
- **The cluster can pay for Claude.** Here a service account with an IAM role pays through Amazon Bedrock, so
  nobody needs `nightshift login`. Your own login then stays on your computer, unless you ask for it by name:
  `-e CLAUDE_CODE_OAUTH_TOKEN`.
- **No secrets in the file.** Everyone who gets it can read it. `join` refuses Claude credentials.

`nightshift ls` shows who started each shift: the name from your git email, or your login name. It is also the
label `nightshift.owner` on everything the shift creates in the cluster.

## Submit with kubectl

`--manifest` starts nothing. It prints the shift as a manifest, for `kubectl`, a review or a pipeline.
[The guide](how-to-use.md#submit-with-kubectl-instead) shows the steps, including the Secret you create once.
After that, any shift can be submitted in one line, and followed with `kubectl`:

```bash
nightshift run "Fix the failing tests" -d "make test" --on big --manifest | kubectl --context my-cluster create -f -
kubectl --context my-cluster -n nightshift logs -f -l nightshift.role=shift
```

The manifest contains your repository but no credentials, and describes one shift: make a new one for each run.
If the cluster [pays for Claude](#for-a-team), no Secret is needed. The variables from its `env` stand in the
manifest and win over the Secret.
`nightshift ls`, `report`, `pull` and the rest find the shift as usual. The repository may have up to 1 MB
compressed, the limit of a ConfigMap; for larger ones use `nightshift run` without `--manifest`. If a
namespace is shared, give everyone a Secret of their own with `--secret NAME`.

If the cluster refuses the volume, `kubectl` reports that but still creates the rest. `nightshift` cannot see such a
shift, and its pod waits forever and uses up the quota. Delete what is left, with the ID from the names in the output:

```bash
kubectl --context my-cluster -n nightshift delete job,configmap -l nightshift.run=ID
```
