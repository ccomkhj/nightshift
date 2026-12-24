<div align="center">

# 🌙 nightshift

**Give a coding agent a goal before bed. Wake up to a report.**

nightshift runs Claude Code, Codex or Gemini CLI in a sandbox on *your own* machine or Kubernetes
cluster, until the commands you chose pass or the time is up.

**[How to use](docs/how-to-use.md)** · [How it works](docs/how-it-works.md) · [Kubernetes](docs/kubernetes.md) · [Commands](docs/reference.md) · [Security](docs/security.md) · [FAQ](docs/faq.md)

[![How a shift works: the agent empties the tests, nightshift restores them, the check fails, the reviewer objects, and session 3 finishes](docs/how-it-works.gif)](https://github.com/user-attachments/assets/3b0fde58-2b38-4493-a0c9-3ddb2693161c)

**[▶ Watch with sound (1:28)](https://github.com/user-attachments/assets/3b0fde58-2b38-4493-a0c9-3ddb2693161c)**

<sub>A toy project with a script standing in for the AI; the nightshift output is real.</sub>

</div>

## Quick start

You need Python 3.9+, `git` and Docker.

```bash
pipx install git+https://github.com/ccomkhj/nightshift     # or: uv tool install
nightshift demo                                            # a toy project and a scripted agent, no login
nightshift ui                                              # watch it at http://localhost:7777
```

A real shift, on a machine you can SSH into:

```bash
nightshift login                                  # your Claude subscription, no API key
nightshift machine add gpu-box ubuntu@my-host     # the machine needs only Docker
nightshift run "Fix the failing tests" --done-when "pytest -q" --protect tests/ --budget 8h
# close the laptop, sleep
nightshift report --open                          # what was done
nightshift pull                                   # the changes, as a branch
```

**[How to use nightshift](docs/how-to-use.md)** goes through this step by step.

## What you get

- **A goal, not a prompt.** The agent is not done until your commands exit 0. [Definition of done](docs/how-it-works.md#the-definition-of-done)
- **No cheating.** Protected files are restored after every session. [How it works](docs/how-it-works.md)
- **Your compute.** Any SSH machine, or a cluster pod sized per shift. [Kubernetes](docs/kubernetes.md)
- **Specs and issues.** Start from a file, a GitHub issue or a Linear issue. [How](docs/how-to-use.md#work-on-a-spec-or-an-issue)
- **A sandbox.** The agent never gets your SSH keys or GitHub login. It is a container, not a hardened jail. [Security](docs/security.md)
- **A morning report.** One HTML file, also sent to Slack if you like. [Report](docs/how-it-works.md#the-morning-report) · [Slack](docs/reference.md#slack)
- **Nothing to host.** Pure Python standard library: no server, no database, no account.

## Dashboard

[![The dashboard: a shift's definition of done, its sessions, checks, diff and report](docs/dashboard.gif)](https://github.com/user-attachments/assets/59d8649e-3025-44d0-9de8-f676a795c2ec)

**[▶ Watch with sound (0:49)](https://github.com/user-attachments/assets/59d8649e-3025-44d0-9de8-f676a795c2ec)**

`nightshift ui` shows every shift, session, check and diff, and starts new ones. [More](docs/how-it-works.md#the-dashboard)

## Status

nightshift is new. Claude Code has been run for real; Codex and Gemini need more field testing. [Status and roadmap](docs/roadmap.md)

[Contributing](CONTRIBUTING.md) · [Apache 2.0](LICENSE)
