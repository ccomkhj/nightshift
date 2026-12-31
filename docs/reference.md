# Commands and options

## Commands

```
nightshift machine add NAME DEST     register a machine (user@host or an ssh config alias)
nightshift machine check [NAME]      check SSH, Docker, CPUs, memory, disk, GPU
nightshift machine setup NAME        install Docker on the machine
nightshift machine ls | rm | default
nightshift cluster add NAME          register a Kubernetes namespace (--context, -n, --cpu, --memory, ...)
nightshift cluster join FILE         register the cluster that your team describes in a file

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
                                     (--pr: also open a draft pull request; --archive FILE: the whole workspace instead)
nightshift shell [ID]                open a shell inside the running sandbox
nightshift rm ID...                  delete a shift and its sandbox
nightshift ui                        open the dashboard
nightshift config slack ...          where to send reports
nightshift demo                      a complete shift on a toy project (--agent claude for a real one)
```

`ID` can be a prefix and defaults to the most recent shift.

To change what a name is registered with, repeat `machine add`, `cluster add` or `cluster join` with `--replace`.
`machine add` takes the usual SSH options: `-i ~/.ssh/key.pem`, `-p 2222`. Host aliases from `~/.ssh/config` work too.

### Pull requests

`pull --pr` pushes the branch to the remote `origin`, never with force, and opens a draft against the default branch
of the repository. If the branch has an open pull request, e.g. after `resume`, that one gets the new commits and
keeps its title and text. It refuses a shift that did not start from a commit on a branch of the repository you are in.
A shift that has not succeeded gets one too, and its text says so.

The branch starts from what you sent with `run`: commits you had not pushed and uncommitted changes become part of
the pull request.

### From a script

A script should not parse the banner of `run` or rely on "the most recent shift": another shift
may start in between. `run --json` prints the shift's record, so the script can address exactly
the shift it started:

```bash
record=$(nightshift run --json --on "$machine" --repo "$checkout" "$spec") || exit 1
id=$(printf '%s' "$record" | jq -er '.id') || exit 1
nightshift status "$id" --json
```

## `nightshift run` options

| Option | Default | |
|---|---|---|
| `WHAT` (repeatable) | | What to do: a text in quotes, a file (`spec.md`), a GitHub issue (`12`, `owner/repo#12`, URL), or a Linear issue or document (`ENG-123`, URL). Any mix; text wins. See [the guide](how-to-use.md#work-on-a-spec-or-an-issue). |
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

## Credentials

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
A cluster can bring variables too, and [pay for Claude](kubernetes.md#for-a-team) instead of you.

The guide shows how to give a shift [access to AWS](how-to-use.md#give-the-shift-access-to-aws) (on EKS with an
IAM role, without keys) and [MCP servers](how-to-use.md#give-the-shift-mcp-servers).

## Customising the sandbox

Commit a `.nightshift/Dockerfile` to your repository and nightshift uses it instead of the
built-in image, for example to start from a CUDA image or preinstall heavy dependencies. Start
from [`nightshift/sandbox/Dockerfile`](../nightshift/sandbox/Dockerfile).

## Slack

| Setup | What you get |
|---|---|
| `nightshift config slack --webhook URL` | A message with the outcome, the definition of done and the agent's summary. |
| `nightshift config slack --bot-token xoxb-... --channel C0123456` | The same message plus `report.html` attached as a file (the bot needs `chat:write` and `files:write`). |

Add `--test` to send a test message through the webhook.

Setting `NIGHTSHIFT_WEBHOOK` to a URL makes nightshift POST the final state as JSON, for
anything else you want to trigger.

## Recipes

```bash
# A migration with several checks
nightshift run \
  "Migrate the HTTP client from requests to httpx. Keep the public API unchanged." \
  --done-when "pytest -q" \
  --done-when "ruff check ." \
  --criteria "No module imports requests any more" \
  --protect tests/ \
  --budget 8h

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
