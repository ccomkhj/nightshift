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
| Your team's cluster, if you were given a file for it | `nightshift cluster join FILE` |
| Kubernetes | `nightshift cluster add big --context my-cluster --create-namespace` |
| Kubernetes on your computer (Docker Desktop) | `nightshift cluster add big --context docker-desktop --create-namespace` |
| A machine you can SSH into | `nightshift machine add big ubuntu@my-host` |
| Docker on your computer | nothing to do: use `--on local` instead of `--on big` below |

`kubectl config get-contexts` lists the names for `--context`. `big` is a name you choose. If the command says
that the cluster has no default StorageClass, which is common on EKS, run it again with `--storage-class NAME`
and one of the names it shows. The file of a team can make the cluster
[pay for Claude](kubernetes.md#for-a-team); then you need no `nightshift login`.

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
If you committed to that branch yourself, `pull` leaves it alone and says how to merge the shift's newer work.

To review it with your team instead, `nightshift pull --pr` also pushes the branch and opens a draft pull request.
It uses `git` and [`gh`](https://cli.github.com) on your computer, logged in. Your CI then runs the agent's code
[before anyone has read it](security.md).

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

For when you want a file to review, or a pipeline to submit. Put your login into the namespace once, unless the
cluster [pays for Claude](kubernetes.md#for-a-team):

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

## Work on a spec or an issue

Pass it instead of the text, or together with it, in any mix:

```bash
nightshift run spec.md --done-when "make test"                            # a file
nightshift run ENG-123 --done-when "make test"                            # a Linear issue
nightshift run 12 --done-when "make test"                                 # a GitHub issue of the repository you are in
nightshift run ENG-123 docs/api.md "Only do step 1" --done-when "make test"
```

The address of a GitHub issue, a Linear issue or a Linear document works too, and so does `owner/repo#12`.

- **Text needs a space in it.** Anything without one must be a file or an issue. If it is neither, nothing starts.
- **Text wins** where it differs from the files and issues.
- **An issue named inside a text is not read.** Write `nightshift run ENG-123`, not `"Implement ENG-123"`.

Your computer reads the issue and sends its text. The sandbox gets no key and no access to GitHub or Linear, so
the shift cannot change the issue either.

- **GitHub** needs [`gh`](https://cli.github.com), logged in.
- **Linear** needs Claude Code on your computer to be connected to Linear: `claude mcp list` shows it.
  It costs one small Claude call.
- **Comments, images and attached files are not sent.** Save an attached file on your computer and pass it as well.
- **Read the issue first if a stranger could have written it.** The agent does what it says.

## Give the shift access to AWS

A shift gets no AWS access by default: your `~/.aws` and SSO login stay on your computer. On EKS, give it an
IAM role. No key is stored, and the login renews itself through the night.

**Once**, an admin creates the role and links it to a service account in the nightshift namespace. The
cluster needs an [IAM OIDC provider](https://docs.aws.amazon.com/eks/latest/userguide/enable-iam-roles-for-service-accounts.html).
`<POLICY_ARN>` is the policy that says what the agent may do.

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
OIDC=$(aws eks describe-cluster --name my-cluster --query cluster.identity.oidc.issuer --output text | sed 's|https://||')

cat > trust.json <<EOF
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRoleWithWebIdentity",
  "Principal": {"Federated": "arn:aws:iam::${ACCOUNT}:oidc-provider/${OIDC}"},
  "Condition": {"StringEquals": {"${OIDC}:sub": "system:serviceaccount:nightshift:nightshift-aws",
                                 "${OIDC}:aud": "sts.amazonaws.com"}}}]}
EOF
aws iam create-role --role-name nightshift-aws --assume-role-policy-document file://trust.json
aws iam attach-role-policy --role-name nightshift-aws --policy-arn <POLICY_ARN>

kubectl --context my-cluster -n nightshift create serviceaccount nightshift-aws
kubectl --context my-cluster -n nightshift annotate serviceaccount nightshift-aws \
  "eks.amazonaws.com/role-arn=arn:aws:iam::${ACCOUNT}:role/nightshift-aws"
```

**For each run**, pass the service account with `--pod-patch`. It works with `--manifest` too.

```bash
echo '{"serviceAccountName": "nightshift-aws", "container": {"env": [{"name": "AWS_REGION", "value": "eu-central-1"}]}}' > aws.json
nightshift run "..." --done-when "..." --on big --pod-patch aws.json --setup "pip install boto3"
```

To make sure that the shift has the role, add this check. It passes only if AWS answers with the role's name:

```bash
  --done-when "python3 -c 'import boto3; print(boto3.client(\"sts\").get_caller_identity())' | grep assumed-role/nightshift-aws/"
```

- **Give the role as little as possible.** The agent works unattended and can do everything the role allows.
  Everyone who can start shifts in the namespace can use the role.
- **The sandbox image has no `aws` command.** Install what you need with `--setup`, or use your own `--image`.
  `--setup` runs only once per shift: after `resume` or the loss of a node, what it installed outside the
  workspace is gone. For long runs, prefer the image.
- **Private addresses are blocked** if your cluster enforces the NetworkPolicy in
  [`kubernetes-namespace.yaml`](kubernetes-namespace.yaml). For an RDS database or a VPC endpoint, add an egress rule.
- **Not on EKS?** Pass keys from your shell: `-e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_REGION`, and
  `-e AWS_SESSION_TOKEN` if they are temporary. Temporary keys can expire during the night. With `--manifest`,
  put them into the Secret instead.

## Give the shift MCP servers

MCP servers and plugins you set up on your computer do not travel with the shift. Claude in the sandbox reads
the `.mcp.json` of your repository. Commit or `git add` it, with the name of the key instead of the key:

```json
{"mcpServers": {"tracker": {"type": "http", "url": "https://example.com/mcp",
  "headers": {"Authorization": "Bearer ${TRACKER_API_KEY}"}}}}
```

```bash
nightshift run "..." --done-when "..." --on big -e TRACKER_API_KEY
```

With `--manifest`, put the key into the Secret instead. `nightshift logs` shows every call as `mcp__tracker__...`.

- **The server must accept a key or token.** Nobody is there at night to log in with a browser.
- **The agent can do everything the key allows.** Use a read-only key if it only has to read.

## Write a goal that works overnight

- **Let a command decide.** Tests, a linter, a benchmark script. Repeat `--done-when` for several.
- **No command for it?** Say it in words: `--criteria "The README explains every option"`. A second Claude
  session checks it and must give evidence.
- **Say what must not change:** "Keep the public API unchanged."
- **Long brief?** Put it in a file: `nightshift run brief.md`.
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

All commands and options: the [reference](reference.md).
