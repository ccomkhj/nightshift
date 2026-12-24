# Status and roadmap

## Status

nightshift is new. The shift loop, the backends (SSH, local Docker, Kubernetes), the dashboard,
reports and Slack delivery are covered by tests, including a complete shift in Docker. On real clusters
(Docker Desktop, and kind with several Kubernetes versions in CI) the tests also evict the pod, exhaust its
memory and run with the permissions of a team member. On a managed cluster it has so far run one short shift
(EKS, with an IAM role); autoscaling and spot nodes there are untested. The Claude Code
adapter has been run for real; the Codex and Gemini adapters follow their documented
non-interactive modes and need more field testing. Reports of what breaks are very welcome.

## Roadmap

A cluster turns "one agent on one box" into a fleet, and most of the plan builds on that:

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
