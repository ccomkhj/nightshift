# How it works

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

On a cluster the same loop runs in a pod: see [Kubernetes](kubernetes.md).

## The definition of done

This is the part that makes overnight runs worth it. An agent that decides for itself when it is
finished will stop early. nightshift takes that decision away from it.

| Flag | Meaning |
|---|---|
| `--done-when "CMD"` | A command that must exit 0. Use your tests, linter, type checker, benchmark script, anything. Repeatable. |
| `--criteria "TEXT"` | A criterion in plain words, judged by an independent reviewer session that inspects the workspace and must give evidence. Repeatable. |
| `--protect PATH` | Files the agent may not modify or delete (it may add new ones). Changes are reverted after every session, so it cannot pass by editing the tests. Repeatable. |
| *(neither)* | With only a goal, a reviewer must agree that the goal is fully achieved. |

## The morning report

![nightshift report](report.png)

The report above is from a real Claude Code shift. It is a single HTML file with no external
assets, so it can be attached, archived or opened offline.

## The dashboard

![nightshift dashboard](dashboard.png)

`nightshift ui` opens a local dashboard at `http://localhost:7777`. It has no backend of its own:
it reads the state of your shifts over SSH or kubectl, so there is nothing to deploy and nothing to
keep running. From it you can:

- see every shift on every machine, including shifts your teammates started on a shared box
- watch the definition of done turn green, session by session
- read each session's agent log, check output, diff and the exact prompt it was given
- send the agent a message, stop a shift, or resume one with more budget
- start a new shift from a form
- open the final report
