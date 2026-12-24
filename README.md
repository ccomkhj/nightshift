<div align="center">

# 🌙 nightshift

**Give a coding agent a goal before bed. Wake up to a report.**

nightshift runs Claude Code, Codex or Gemini CLI in a sandbox on *your own* compute: any box you
can SSH into, or a Kubernetes cluster where every shift gets a pod of exactly the size it needs.
It keeps the agent working toward one goal until a definition of done is met, and sends you an
HTML report and a Slack message in the morning.

**[How to use](docs/how-to-use.md)** · [Quick start](#quick-start) · [How it works](#how-it-works) · [Dashboard](#dashboard) · [Commands](#commands) · [Security](#security-model) · [FAQ](#faq)

![nightshift dashboard](docs/dashboard.png)

</div>

```console
$ nightshift machine add gpu-box ubuntu@ec2-12-34-56-78.compute.amazonaws.com
$ nightshift run "Make the test suite pass on Python 3.13" \
                 --done-when "pytest -q" --protect tests/ --budget 8h

  ✓ Machine gpu-box is ready (32 CPUs, 124 GB RAM, 410 GB free disk)
  ✓ Packed my-repo @ a1b2c3d4 with your uncommitted changes (2.1 MB)
  ✓ Sandbox image ready
  ✓ Shift started: make-test-suite-3fa9

  The shift runs on gpu-box by itself. You can close your laptop.
```

![How a shift works: the agent empties the tests, nightshift restores them, the check fails, the reviewer objects, and session 3 finishes](docs/how-it-works.gif)

<sub>A toy project with a script standing in for the AI; the nightshift output is real.</sub>

## Why

Coding agents are good enough to work for hours, but the usual ways of running them are not:

- **On your laptop**, the run dies when the lid closes, and the agent has your whole machine.
- **In a vendor's cloud sandbox**, you get the machine they give you. No GPU, no 64 cores, no access
  to the data that lives on your own box.
- **In a tmux session over SSH**, it works until the agent stops to ask a question at 1 am, or
  declares victory while the tests are still red.

nightshift is the missing piece: a small tool that turns *"a machine I can SSH into"* into
*"a place where an agent works unattended toward a goal I can verify"*.

| | |
|---|---|
| **Your machines** | Register any SSH destination: an EC2 instance, a GPU workstation, a home server. The only requirement on the machine is Docker. Nothing else is installed there. |
| **Or your cluster** | Register a Kubernetes namespace and size each shift on its own: `--cpu 32 --memory 128g --gpus 1`. The cluster finds or adds the node, and releases it when the shift ends. Nothing is installed in the cluster. |
| **A goal, not a prompt** | You state the goal, as a sentence, a spec file, or a GitHub or Linear issue, and a definition of done: commands that must exit 0, and optionally criteria in plain words that an independent reviewer session must accept. The agent is not done until they pass. |
| **Runs without you** | The whole loop lives in the sandbox on the remote machine. Close the laptop, lose Wi-Fi, go to sleep. |
| **Sandboxed** | The agent gets a disposable container with sudo. It never touches the host, your SSH keys or your GitHub credentials. |
| **A morning report** | One self-contained HTML file: what was achieved, before/after of every criterion, a timeline, the diff. Also posted to Slack. |
| **Zero dependencies** | Pure Python standard library. No server to host, no database, no account. |

## Quick start

**New here? [How to use nightshift](docs/how-to-use.md) takes you from the installation to your first result, step by step.**

**Requirements:** Python 3.9+, `git` and `ssh` on your computer. Docker on the machine that does the work.

```bash
pipx install git+https://github.com/ccomkhj/nightshift     # or: uv tool install / pip install
```

### Try it in one minute (no login, no remote machine)

```bash
nightshift demo      # a toy repo with 3 bugs, fixed by a scripted stand-in agent in local Docker
nightshift ui        # watch it at http://localhost:7777
```

### Run a real shift

```bash
# 1. Register a machine you can already SSH into. Host aliases from ~/.ssh/config work too.
nightshift machine add gpu-box ubuntu@my-host            # add -i ~/.ssh/key.pem or -p 2222 if needed
nightshift machine setup gpu-box                         # only if Docker is not installed there yet

# 2. Use your Claude subscription (once; opens the browser). No API key.
nightshift login

# 3. From your repository, start a shift.
cd my-repo
nightshift run \
  "Migrate the HTTP client from requests to httpx. Keep the public API unchanged." \
  --done-when "pytest -q" \
  --done-when "ruff check ." \
  --criteria "No module imports requests any more" \
  --protect tests/ \
  --budget 8h

# 4. The next morning
nightshift report --open        # the HTML report
nightshift pull                 # fetch the result as a local branch: nightshift/<id>
git diff HEAD...nightshift/<id>
```

The goal can also be a spec or an issue, in any mix with text:

```bash
nightshift run spec.md --done-when "pytest -q"                       # a file
nightshift run 12 --done-when "pytest -q"                            # a GitHub issue of this repository
nightshift run ENG-123 "Only do step 1" --done-when "pytest -q"      # a Linear issue, and your own words
```

Your computer reads the issue; the sandbox gets only its text. [How that works](docs/how-to-use.md#work-on-a-spec-or-an-issue).

### Run a shift on Kubernetes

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
See [Kubernetes](#kubernetes) for how it works and what the cluster needs.

#### Submit with kubectl

`--manifest` starts nothing. It prints the shift as a manifest, for `kubectl`, a review or a pipeline:

```bash
# Once: put your credentials into the namespace.
nightshift login
kubectl --context my-cluster -n nightshift create secret generic nightshift-credentials --from-env-file=$HOME/.nightshift/env

# A test run: Claude fixes a toy project.
nightshift demo --on big --agent claude --manifest > test-run.yaml
kubectl --context my-cluster create -f test-run.yaml
kubectl --context my-cluster -n nightshift logs -f -l nightshift.role=shift

# Any shift works the same way.
nightshift run "Fix the failing tests" -d "make test" --on big --manifest | kubectl --context my-cluster create -f -
```

The manifest contains your repository but no credentials, and describes one shift: make a new one for each run.
`nightshift ls`, `report`, `pull` and the rest find the shift as usual. The repository may have up to 1 MB
compressed, the limit of a ConfigMap; for larger ones use `nightshift run` without `--manifest`. If a
namespace is shared, give everyone a Secret of their own with `--secret NAME`.

To get the report in Slack, configure it once:

```bash
nightshift config slack --webhook https://hooks.slack.com/services/... --test
```

## How it works

```
 your laptop                                  your machine (EC2, GPU box, ...)
┌──────────────────┐   ssh (your keys/config)  ┌───────────────────────────────────────────┐
│ nightshift run   │ ────────────────────────▶ │ Docker sandbox                            │
│                  │   repo bundle + goal      │  ┌─────────────────────────────────────┐  │
│ nightshift ui    │ ◀──────────────────────── │  │ runner.py  (the shift loop)         │  │
│ nightshift pull  │   state, logs, branch     │  │   agent session → commit → checks   │  │
└──────────────────┘                           │  │   → reviewer → repeat → report      │  │
        ▲                                      │  └─────────────────────────────────────┘  │
        │ Slack message + report.html          │  /workspace  (your repo, on its own branch) │
        └───────────────────────────────────── └───────────────────────────────────────────┘
```

1. **Pack.** Your repository (HEAD plus uncommitted changes to tracked files) is bundled with git
   and sent over SSH. No GitHub access is needed on the remote machine.
2. **Sandbox.** A container starts with your repo in `/workspace` on a new branch
   `nightshift/<id>`. The first run on a machine builds the sandbox image (a few minutes).
3. **Baseline.** Every `--done-when` command runs once before any work, so the report can show
   before and after.
4. **Sessions.** The agent works in sessions. Each session starts with fresh context and is told
   the goal, the definition of done, the latest check output, the time left and any messages from
   you. Its memory between sessions is a notes file it maintains itself. This keeps the agent
   sharp across many hours instead of drowning in one endless context.
5. **Verify.** After each session nightshift restores any protected file the agent modified,
   commits the work, and runs the checks. When all commands pass, a separate **reviewer session**
   with a skeptical prompt judges the plain-word criteria. Its objections go to the next session.
6. **Stop conditions.** The shift ends when everything passes, the budget (time, sessions or
   dollars) runs out, the agent changes nothing for several sessions (stalled), it reports that it
   needs you (blocked), or you stop it.
7. **Report.** The agent writes a summary, nightshift renders `report.html` and posts to Slack.

### Kubernetes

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
  context is pinned at `cluster add`; nightshift never follows `kubectl config current-context`.

What the cluster needs: Kubernetes 1.31 or newer, a default StorageClass (or `--storage-class`), and
permission for you to manage Jobs, PersistentVolumeClaims, Secrets and Pods in the namespace.
`nightshift machine check` verifies the permissions. For node pools, use `--node-selector pool=agents` and
`--toleration dedicated=agents:NoSchedule` at `cluster add`. Anything else in the pod spec
(a `runtimeClassName` such as gVisor, `imagePullSecrets`, a priority class) goes through
`--pod-patch FILE.json`. Lists of objects such as volumes are added to what nightshift sets. This mounts a
dataset that is already in the cluster:

```json
{"volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "datasets"}}],
 "container": {"volumeMounts": [{"name": "data", "mountPath": "/data", "readOnly": true}]}}
```

**For a team,** an admin applies [`docs/kubernetes-namespace.yaml`](docs/kubernetes-namespace.yaml) once: a
namespace, a Role with the least nightshift needs, and a NetworkPolicy that keeps sandboxes away from the
cluster and your private network (if your network plugin enforces such policies). Then everyone runs
`nightshift cluster add big --context my-cluster` and sees the same shifts. Members of the namespace can read each other's shifts and Secrets: give teams that
must not a namespace of their own.

The sandbox image is pulled from `ghcr.io/ccomkhj/nightshift-sandbox`. A cluster cannot build a
`.nightshift/Dockerfile`: build and push that image yourself and pass `--image`.

### The definition of done

This is the part that makes overnight runs worth it. An agent that decides for itself when it is
finished will stop early. nightshift takes that decision away from it.

| Flag | Meaning |
|---|---|
| `--done-when "CMD"` | A command that must exit 0. Use your tests, linter, type checker, benchmark script, anything. Repeatable. |
| `--criteria "TEXT"` | A criterion in plain words, judged by an independent reviewer session that inspects the workspace and must give evidence. Repeatable. |
| `--protect PATH` | Files the agent may not modify or delete (it may add new ones). Changes are reverted after every session, so it cannot pass by editing the tests. Repeatable. |
| *(neither)* | With only a goal, a reviewer must agree that the goal is fully achieved. |

### The morning report

![nightshift report](docs/report.png)

The report above is from a real Claude Code shift. It is a single HTML file with no external
assets, so it can be attached, archived or opened offline.

## Dashboard

![The dashboard: a shift's definition of done, its sessions, checks, diff and report](docs/dashboard.gif)

`nightshift ui` opens a local dashboard at `http://localhost:7777`. It has no backend of its own:
it reads the state of your shifts over SSH or kubectl, so there is nothing to deploy and nothing to
keep running. From it you can:

- see every shift on every machine, including shifts your teammates started on a shared box
- watch the definition of done turn green, session by session
- read each session's agent log, check output, diff and the exact prompt it was given
- send the agent a message, stop a shift, or resume one with more budget
- start a new shift from a form
- open the final report

## Commands

```
nightshift machine add NAME DEST     register a machine (user@host or an ssh config alias)
nightshift machine check [NAME]      check SSH, Docker, CPUs, memory, disk, GPU
nightshift machine setup NAME        install Docker on the machine
nightshift machine ls | rm | default
nightshift cluster add NAME          register a Kubernetes namespace (--context, -n, --cpu, --memory, ...)

nightshift login                     use your Claude subscription (once)
nightshift run WHAT [--json]         start a shift (see options below)
nightshift ls                        list shifts on all machines
nightshift status [ID] [-w]          definition of done, sessions, budget
nightshift logs [ID] [-f]            the shift log; --session N for one agent session
nightshift tell "MESSAGE"            steer the agent; it reads this at its next session
nightshift stop [ID]                 stop now, keep the work, write the report
nightshift resume [ID] -b 2h         continue a finished or stopped shift with more budget
                                     (on a cluster also: --cpu, --memory, --gpus, --storage, -e NAME)
nightshift report [ID] [--open]      download the HTML report
nightshift pull [ID]                 fetch the result into your repo as branch nightshift/<id>
nightshift shell [ID]                open a shell inside the running sandbox
nightshift rm ID...                  delete a shift and its sandbox
nightshift ui                        open the dashboard
nightshift config slack ...          where to send reports
nightshift demo                      a complete shift on a toy project (--agent claude for a real one)
```

`ID` can be a prefix and defaults to the most recent shift.

A script should not parse the banner of `run` or rely on "the most recent shift": another shift
may start in between. `run --json` prints the shift's record, so the script can address exactly
the shift it started:

```bash
record=$(nightshift run --json --on "$machine" --repo "$checkout" "$spec") || exit 1
id=$(printf '%s' "$record" | jq -er '.id') || exit 1
nightshift status "$id" --json
```

### `nightshift run` options

| Option | Default | |
|---|---|---|
| `WHAT` (repeatable) | | What to do: a text in quotes, a file (`spec.md`), a GitHub issue (`12`, `owner/repo#12`, URL), or a Linear issue or document (`ENG-123`, URL). Any mix; text wins. See [the guide](docs/how-to-use.md#work-on-a-spec-or-an-issue). |
| `-d, --done-when CMD` | | Command that must exit 0 (repeatable). |
| `-c, --criteria TEXT` | | Plain-word criterion for the reviewer (repeatable). |
| `--protect PATH` | | Path the agent may not modify (repeatable). |
| `-b, --budget` | `8h` | Time budget: `90m`, `8h`, `1h30m`, `2d`. |
| `--max-sessions N` | | Stop after N agent sessions. |
| `--max-cost USD` | | Stop when the agent's reported cost reaches this (Claude Code reports cost). |
| `--on MACHINE` | default machine | A machine or cluster. `local` runs in Docker on this computer. |
| `--agent` | `claude` | `claude`, `codex` or `gemini`. |
| `--agent-cmd CMD` | | Any other agent: a command that reads the prompt on stdin. |
| `--model NAME` | | Passed to the agent. |
| `--setup CMD` | | Runs once per shift before work starts, e.g. `pip install -e .[dev]`. It does not run again after `resume` or the loss of a node; what must survive that belongs in the image. |
| `-e, --env NAME[=VALUE]` | | Pass an environment variable into the sandbox (repeatable). |
| `--image IMAGE` | built-in | Use your own image (needs python3, git, bash and the agent CLI). |
| `--cpu N` / `--memory SIZE` | cluster: 2 / 8Gi | Size of the sandbox, e.g. `--cpu 16 --memory 64g`. On a Docker machine these are limits. |
| `--gpus N` | | Give the sandbox GPUs. On a Docker machine `all` works too. |
| `--storage SIZE` | cluster: 20Gi | Size of the workspace volume (clusters). |
| `--docker-arg ARG` | | Anything else for `docker run`, e.g. `--docker-arg=--network=none` (Docker machines). |
| `--pod-patch FILE` | | JSON merged into the pod spec; a `container` key is merged into the sandbox container (clusters). |
| `--session-timeout` | `45m` | Longest a single agent session may run. |
| `--repo PATH` | current directory | The repository to send. |
| `--no-repo` | | Start from an empty workspace. |
| `--manifest` | | Start nothing; print a manifest for `kubectl create -f` (clusters). `--secret NAME` says where its credentials are. |
| `--json` | | Print only the shift's record (`id`, `branch`, `upstream_sha`, ...) as JSON on stdout; progress goes to stderr. On failure stdout stays empty. Cannot be combined with `--follow`. |

### Credentials

**Claude Code runs on your Claude subscription** (Pro, Max, Team or Enterprise). `nightshift login` runs
`claude setup-token`, which opens the browser, and saves the resulting one-year token in `~/.nightshift/env`.

- **Never billed by surprise.** An `ANTHROPIC_API_KEY` in your shell is ignored. Claude Code would prefer
  it to the subscription, so nightshift passes it on only if you ask by name: `-e ANTHROPIC_API_KEY`.
- **Usage limits are waited out.** When the subscription reaches its limit, the shift sleeps until the limit
  resets and repeats the session. If that is after the end of the budget, it ends with a report instead.
- **A refused token** ends the shift at once. Run `nightshift login`, then
  `nightshift resume -e CLAUDE_CODE_OAUTH_TOKEN` (clusters).

Codex uses `OPENAI_API_KEY` and Gemini `GEMINI_API_KEY` from your shell. `~/.nightshift/env` holds
`KEY=VALUE` lines that go into every sandbox. Anything else the agent needs goes through `--env`.

The guide shows how to give a shift [access to AWS](docs/how-to-use.md#give-the-shift-access-to-aws) (on EKS with an
IAM role, without keys) and [MCP servers](docs/how-to-use.md#give-the-shift-mcp-servers).

### Customising the sandbox

Commit a `.nightshift/Dockerfile` to your repository and nightshift uses it instead of the
built-in image, for example to start from a CUDA image or preinstall heavy dependencies. Start
from [`nightshift/sandbox/Dockerfile`](nightshift/sandbox/Dockerfile).

### Slack

| Setup | What you get |
|---|---|
| `nightshift config slack --webhook URL` | A message with the outcome, the definition of done and the agent's summary. |
| `nightshift config slack --bot-token xoxb-... --channel C0123456` | The same message plus `report.html` attached as a file (the bot needs `chat:write` and `files:write`). |

Setting `NIGHTSHIFT_WEBHOOK` to a URL makes nightshift POST the final state as JSON, for
anything else you want to trigger.

## Recipes

```bash
# Get CI green
nightshift run "Fix the failing tests" -d "make test" --protect tests/

# A refactor with a hard guarantee and a soft one
nightshift run docs/migration-brief.md -d "pytest -q" -d "mypy src" \
  -c "No file under src/ imports the legacy db module"

# Performance work on a big machine: your benchmark script decides
nightshift run "Make import of data/large.parquet at least 3x faster" \
  -d "python bench/check_speedup.py --min 3.0" --protect bench/ --on big-box

# Train on your GPU box until a target metric is reached
nightshift run "Reach 92% validation accuracy on CIFAR-10 with a model under 5M parameters" \
  -d "python eval.py --min-acc 0.92 --max-params 5e6" --protect eval.py \
  --gpus all --budget 12h --session-timeout 2h --on gpu-box

# Greenfield, no repository
nightshift run idea.md --no-repo -c "A README explains how to run it" -c "It has tests and they pass"
```

## Security model

Running an agent with all permissions unattended is only reasonable inside a boundary. Here is
exactly what the boundary is:

- **Filesystem and processes:** the agent runs as a non-root user inside a Docker container. It
  sees its workspace and its run directory, not the host. It has sudo *inside the container*.
- **Your secrets:** the sandbox receives a git bundle, not your credentials. No SSH keys, no
  GitHub token, no cloud credentials, unless you pass them with `--env`. The agent's own login
  is in the sandbox by necessity.
- **Issues:** a GitHub or Linear issue is read on your computer, and only its text is sent. The agent does what
  that text says, so read an issue first if a stranger could have written it.
- **Your repository:** the agent cannot push anywhere. Its work stays on a branch in the sandbox
  until *you* run `nightshift pull`, review the diff and merge.
- **Network:** the sandbox has outbound network access by default, because the agent must reach
  its API and usually a package index. Restrict it with `--docker-arg=--network=...` if you need to.
- **On a cluster:** the pod has no service account token, so the agent cannot talk to the
  Kubernetes API. Credentials live in a Secret in your namespace until `nightshift rm`. The namespace may
  enforce the `baseline` Pod Security Standard, not `restricted`. Add the NetworkPolicy from
  [`docs/kubernetes-namespace.yaml`](docs/kubernetes-namespace.yaml) and a sandboxed runtime (`--pod-patch`
  with `runtimeClassName`) as your cluster allows.
- **Not a hardened jail:** this is container isolation. It protects against mistakes, not against a
  determined attacker with a container escape. Do not point an agent at untrusted repositories
  on a machine that holds things you cannot afford to lose.
- **The dashboard** listens on `127.0.0.1` only and rejects cross-site requests.

## FAQ

**How is this different from Claude Code on the web, Codex cloud or similar?**
Those run in the vendor's sandbox on the vendor's hardware. nightshift runs on hardware you choose
and already pay for, next to your data and GPUs, works with several agents, and adds an enforced
definition of done.

**How is this different from Conductor, Superset and other agent workspaces?**
Those are for working *with* several agents interactively on your own computer. nightshift is for
the hours when you are *not* there: one goal, verified completion, a report.

**What does a night cost?**
nightshift itself is free. Claude works within your subscription. Use `--max-cost`,
`--max-sessions` and `--budget` as hard limits. When the
subscription reaches a usage limit, the shift waits for the reset and continues.

**What if the machine reboots or the container crashes?**
If the sandbox process crashes, Docker restarts it and the shift continues from its last
committed session. After a reboot the shift shows as `lost`; `nightshift resume` restarts it with
workspace and notes intact. On a cluster a lost node is replaced without you: the Job starts a new
pod on the same volume.

**The machine is too small for my job.**
Use a cluster: `nightshift cluster add`, then size each shift with `--cpu`, `--memory`, `--gpus`
and `--storage`. See [Kubernetes](#kubernetes).

**Can my team use one shared machine?**
Yes. Everyone registers the same machine. Shifts are stored on the machine, so `nightshift ls`
and the dashboard show everybody's shifts.

**Does the remote machine need my repo, GitHub access or Python?**
No. Only Docker. Everything else travels over your SSH connection. A cluster needs nothing
installed either: everything travels through `kubectl`.

**Windows?**
Use WSL. The remote machine must run Linux.

## Status and roadmap

nightshift is new. The shift loop, the backends (SSH, local Docker, Kubernetes), the dashboard,
reports and Slack delivery are covered by tests, including a complete shift in Docker. On real clusters
(Docker Desktop, and kind with several Kubernetes versions in CI) the tests also evict the pod, exhaust its
memory and run with the permissions of a team member. On a managed cluster it has so far run one short shift
(EKS, with an IAM role); autoscaling and spot nodes there are untested. The Claude Code
adapter has been run for real; the Codex and Gemini adapters follow their documented
non-interactive modes and need more field testing. Reports of what breaks are very welcome.

Where this is going. A cluster turns "one agent on one box" into a fleet, and most of the plan
builds on that:

- **Tournaments:** `--attempts 8` runs the same goal as eight pods with different models or
  strategies; the definition of done and a metric pick the winner, the rest are deleted
- **Metric goals:** `--maximize "python bench.py"` with a leaderboard of attempts
- **Forked workspaces:** volume snapshots, so attempts start from a prepared workspace (dependencies
  installed, data downloaded) instead of from zero
- **Self-sizing:** the agent asks for a bigger sandbox ("this needs 200 GB RAM" or "now I need a GPU")
  and the shift moves itself there; an out-of-memory kill resumes bigger automatically, up to a cap
- **Right-sized phases:** a small pod while the agent thinks and edits, a large one only while it
  trains or benchmarks
- **A control plane in the cluster:** a shared team dashboard, a queue with quotas and priorities,
  scheduled shifts (`--at 23:00`, nightly maintenance goals), shifts that start by themselves from a Linear or GitHub issue
- **Cost in the report:** node-hours and agent spend per shift, with a budget in dollars across both
- **Images built in the cluster** from `.nightshift/Dockerfile` (BuildKit), no registry setup by hand
- **Network allowlists** as NetworkPolicy, and a hardened runtime (gVisor, Kata) by default where available
- optional pull request creation when a shift succeeds
- Discord, email and Linear/GitHub issue notifications

## Contributing

```bash
git clone https://github.com/ccomkhj/nightshift && cd nightshift
python -m unittest discover -s tests              # fast tests, no Docker
NIGHTSHIFT_E2E=1 python -m unittest tests.test_e2e  # a complete shift in Docker
```

The code is small on purpose: `nightshift/sandbox/runner.py` is the loop that runs in the
sandbox, `core.py` defines what a machine is and implements it for SSH and Docker, `kube.py`
implements it for Kubernetes, `cli.py` and `server.py` + `ui/index.html` are the two front ends. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache 2.0](LICENSE)
