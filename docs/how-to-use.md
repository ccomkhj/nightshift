# How to use nightshift

You give Claude a goal and a command that proves it is done. nightshift runs Claude in a sandbox until
that command passes. You get a report and a git branch.

You need [Claude Code](https://claude.com/claude-code) with a subscription (Pro, Max, Team or Enterprise),
[`uv`](https://docs.astral.sh/uv/) or `pipx`, `git`, and one place to run: a Kubernetes cluster your `kubectl`
can reach, a machine you can SSH into, or Docker on your computer.

## 1. Set up (once)

```bash
uv tool install git+https://github.com/ccomkhj/nightshift
nightshift login        # opens the browser: click Authorize. No API key.
```

Then tell nightshift where to run. Pick **one**:

| Where | Command |
|---|---|
| Kubernetes | `nightshift cluster add big --context my-cluster --create-namespace` |
| Kubernetes on your computer (Docker Desktop) | `nightshift cluster add big --context docker-desktop --create-namespace` |
| A machine you can SSH into | `nightshift machine add big ubuntu@my-host` |
| Docker on your computer | nothing to do: use `--on local` instead of `--on big` below |

`kubectl config get-contexts` lists the names for `--context`. `big` is a name you choose.

## 2. Check that it works (one minute)

```bash
nightshift demo --agent claude --on big     # Claude fixes a toy project with 3 bugs
nightshift logs -f                          # watch it; returns when the shift ends
```

It should end with `succeeded`. The first run takes a few minutes longer, because the sandbox image is
downloaded or built.

## 3. Run it on your project

```bash
cd my-project
nightshift run "Fix the failing tests" --done-when "pytest -q" --protect tests/ --on big
```

- `--done-when` is the command that must succeed. Claude cannot declare victory before it does.
- `--protect` keeps Claude from changing the tests to make them pass.
- The first machine or cluster you add is the default, so you can leave out `--on`.
- If your tests need packages, add `--setup "pip install -e .[dev]"`.

The shift now runs without you, for at most 8 hours (`--budget 2h` changes that). You can close your laptop,
unless the shift runs on it.

## 4. Get the result

```bash
nightshift report --open     # what was done, in the browser
nightshift pull              # the changes, as a branch nightshift/<id>
```

`pull` prints the two commands to review and merge the branch. Nothing reaches your code before you merge.

## While it runs

| I want to ... | Command |
|---|---|
| see how far it is | `nightshift status` |
| see everything in the browser | `nightshift ui` |
| tell Claude something | `nightshift tell "Do not touch the database schema"` |
| stop it and keep the work | `nightshift stop` |
| continue it with more time | `nightshift resume --budget 2h` |
| see all shifts | `nightshift ls` |
| delete one | `nightshift rm ID` |

These act on your latest shift. Add an ID from `nightshift ls` for another one (`tell` takes `--id ID`).

## Submit with kubectl instead

For when you want a file to review, or a pipeline to submit. Put your login into the namespace once:

```bash
kubectl --context my-cluster -n nightshift create secret generic nightshift-credentials --from-env-file=$HOME/.nightshift/env
```

Then add `--manifest` to any `run` or `demo`, and give the result to `kubectl`:

```bash
nightshift demo --agent claude --on big --manifest > test-run.yaml
kubectl --context my-cluster create -f test-run.yaml
nightshift status --watch
```

Always pass `--context`, so that the shift does not land in whatever cluster you used last. Make a new file
for every run.

## Write a goal that works overnight

- **Let a command decide.** Tests, a linter, a benchmark script. Repeat `--done-when` for several.
- **No command for it?** Say it in words: `--criteria "The README explains every option"`. A second Claude
  session checks it and must give evidence.
- **Say what must not change:** "Keep the public API unchanged."
- **Long brief?** Put it in a file: `nightshift run --goal-file brief.md`.
- **Commit or `git add` first.** New files that git does not know are not sent.

## When something goes wrong

`nightshift status` says why in its first lines. The usual cases:

| It says | Do this |
|---|---|
| No credentials found | `nightshift login` |
| the agent's login was refused | `nightshift login`, then `nightshift resume -e CLAUDE_CODE_OAUTH_TOKEN` (on a cluster) |
| waiting for the usage limit to reset | nothing: it continues by itself |
| ran out of memory | `nightshift resume --memory 16g` (on a cluster) |
| waiting for a node: Insufficient cpu | the cluster is full, or the sandbox too big: stop it and run again with a smaller `--cpu` and `--memory` |
| You may not create ... in namespace | ask your cluster admin to apply [`kubernetes-namespace.yaml`](kubernetes-namespace.yaml) |
| stalled, or blocked | read `nightshift report`, then `nightshift resume -m "your hint"` |

Everything else, with all options: the [README](../README.md).
