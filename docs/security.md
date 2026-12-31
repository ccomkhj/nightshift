# Security model

Running an agent with all permissions unattended is only reasonable inside a boundary. Here is
exactly what the boundary is:

- **Filesystem and processes:** the agent runs as a non-root user inside a Docker container. It
  sees its workspace and its run directory, not the host. It has sudo *inside the container*.
- **Your secrets:** the sandbox receives a git bundle, not your credentials. No SSH keys, no
  GitHub token, no cloud credentials, unless you pass them with `--env` or the cluster you use
  [adds them to every shift](kubernetes.md#for-a-team). The agent's own login is in the sandbox by necessity.
- **Issues:** a GitHub or Linear issue is read on your computer, and only its text is sent. The agent does what
  that text says, so read an issue first if a stranger could have written it.
- **Your repository:** the agent cannot push anywhere. Its work stays on a branch in the sandbox
  until *you* run `nightshift pull`, review the diff and merge.
- **Pull requests:** `nightshift pull --pr` pushes from your computer with your login, before anyone has read the
  diff. The CI of your repository then runs the agent's code, including workflow files it changed, with whatever
  secrets CI gives to a pushed branch. If that is too much, use plain `pull` and push after your review.
- **Network:** the sandbox has outbound network access by default, because the agent must reach
  its API and usually a package index. Restrict it with `--docker-arg=--network=...` if you need to.
- **On a cluster:** the pod has no service account token, so the agent cannot talk to the
  Kubernetes API. Credentials live in a Secret in your namespace until `nightshift rm`. The namespace may
  enforce the `baseline` Pod Security Standard, not `restricted`. Add the NetworkPolicy from
  [`kubernetes-namespace.yaml`](kubernetes-namespace.yaml) and a sandboxed runtime (`--pod-patch`
  with `runtimeClassName`) as your cluster allows.
- **In a shared namespace,** see [below](#in-a-shared-namespace).
- **Not a hardened jail:** this is container isolation. It protects against mistakes, not against a
  determined attacker with a container escape. Do not point an agent at untrusted repositories
  on a machine that holds things you cannot afford to lose.
- **What comes back:** the sandbox cannot choose the id of its shift or the branch that `nightshift pull` writes,
  and the dashboard shows its report without running scripts in it.
  On a Docker machine, files of the run directory are opened only inside a container, so a link that the agent
  makes there leads nowhere on the machine.
- **The dashboard** listens on `127.0.0.1` only and rejects cross-site requests.

## In a shared namespace

Whoever can create pods in a namespace can read its Secrets, because a pod can use any of them. So every member
can read the values you pass with `--env`, your `~/.nightshift/env`, and the Claude token of your shift.

- **Let the cluster pay for Claude.** With a [cluster file](kubernetes.md#for-a-team) that does, no personal Claude
  token reaches the cluster, unless you ask for it with `-e`.
- **Everyone can use what the cluster offers,** such as the IAM role of a service account.
- **The owner of a shift is a label,** not a lock: every member can stop, resume or delete every shift.
- **Teams that must not see each other** need a namespace each.
