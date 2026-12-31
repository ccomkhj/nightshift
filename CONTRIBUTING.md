# Contributing to nightshift

Thanks for helping. The project aims to stay small, dependency-free and easy to read.

## Development

```bash
python -m unittest discover -s tests                 # fast tests, no Docker or cluster needed
NIGHTSHIFT_E2E=1 python -m unittest tests.test_e2e   # a complete shift in Docker
NIGHTSHIFT_E2E=1 NIGHTSHIFT_E2E_CONTEXT=docker-desktop python -m unittest tests.test_e2e tests.test_admin   # ... on that cluster
python -m nightshift demo && python -m nightshift ui # try your change by hand
```

The cluster tests work with any local cluster (Docker Desktop, kind, minikube). They use namespaces of their
own (`nightshift-e2e-...`) and delete them. Run them after every change to `kube.py` or `docs/kubernetes-*.yaml`: the
fast tests check nightshift's logic, but only a cluster checks the manifests. CI runs them on several
Kubernetes versions, because clusters differ in what they accept. It does not run `tests.test_admin` on a cluster yet.

Set `NIGHTSHIFT_HOME` to a scratch directory to keep experiments away from your real configuration.

## Layout

| Path | What it is |
|---|---|
| `nightshift/sandbox/runner.py` | The shift loop. Runs inside the sandbox, standard library only, Python 3.8+. |
| `nightshift/sandbox/Dockerfile` | The default sandbox image. |
| `nightshift/core.py` | The `Machine` contract, its SSH/Docker backend, launching, listing, pull. |
| `nightshift/login.py` | `nightshift login`: a token for the Claude subscription, through `claude setup-token`. |
| `nightshift/goal.py` | What `run` works on: texts, files, issues, documents. A new tracker is a new case in `fetch()`. |
| `nightshift/kube.py` | The Kubernetes backend: a shift is a PVC, a Secret and a Job, driven through `kubectl`. |
| `tests/fake_kubectl.py` | A stand-in for `kubectl` whose pods are local processes, so the fast tests run whole shifts through `kube.py`. |
| `nightshift/cli.py` | The command line. |
| `nightshift/server.py`, `nightshift/ui/index.html` | The dashboard: a small JSON API and one HTML file. |
| `README.md` | One line per topic and a link. The detail lives in `docs/`. |
| `docs/how-to-use.md` | The guide for new users. |
| `docs/*.md` | One page per topic. A test checks that the commands and links in them and in the README exist. |
| `docs/kubernetes-namespace.yaml` | Namespace, Role, limits and NetworkPolicy for a team. Its verbs must cover `PERMISSIONS` in `kube.py`; a test compares them. |
| `docs/kubernetes-cleanup.yaml` | Optional: a CronJob that deletes old finished shifts. Its script is inline; `tests/test_admin.py` runs it from there. |
| `docs/eks/` | What an admin sets up once for a shared EKS cluster, and `team.json`, the profile that members join. |
| `nightshift/demo/` | The toy project and scripted agent behind `nightshift demo`. |

## Ground rules

- No runtime dependencies, on the laptop or in the sandbox.
- The remote machine needs only Docker, a cluster only the user's own `kubectl` access. Do not add host or cluster requirements.
- Code outside a backend never names Docker, SSH or kubectl: it goes through the `Machine` contract in `core.py`. A new backend implements that contract and nothing else changes.
- An option a backend cannot honour is an error, never silently ignored.
- Every change to the loop needs a test in `tests/test_runner.py`; those tests drive the real loop with small scripted agents.
- Adding an agent means adding a case to `agent_command()` in the runner and its credential names to `AGENT_ENV` in `core.py`.

By contributing you agree that your work is licensed under Apache 2.0.
