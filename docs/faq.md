# FAQ

**Why not on my laptop, in a vendor's sandbox or in tmux?**
Coding agents are good enough to work for hours, but the usual ways of running them are not:

- **On your laptop**, the run dies when the lid closes, and the agent has your whole machine.
- **In a vendor's cloud sandbox**, you get the machine they give you. No GPU, no 64 cores, no access
  to the data that lives on your own box.
- **In a tmux session over SSH**, it works until the agent stops to ask a question at 1 am, or
  declares victory while the tests are still red.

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
and `--storage`. See [Kubernetes](kubernetes.md).

**Can my team use one shared machine?**
Yes. Everyone registers the same machine. Shifts are stored on the machine, so `nightshift ls`
and the dashboard show everybody's shifts.

**Does the remote machine need my repo, GitHub access or Python?**
No. Only Docker. Everything else travels over your SSH connection. A cluster needs nothing
installed either: everything travels through `kubectl`.

**Windows?**
Use WSL. The remote machine must run Linux.
