# Rules for changes to nightshift

Read [CONTRIBUTING.md](CONTRIBUTING.md) for the layout and how to run the tests. Each rule below names what enforces it.
"Review" means that nothing fails when you skip it, so check it yourself.

| Rule | Enforced by |
|---|---|
| The agent in the sandbox can write anything. Outside it, use only fields of its state that `STATE` in `core.py` allows. | `finish_state()` drops the rest; `test_no_state_file_of_a_sandbox_can_break_or_steer_what_reads_it`, `test_everything_the_runner_tells_leaves_the_sandbox` |
| Never take a path, branch, id, link or tag from the sandbox as it is, and escape its text for the place where it is shown (terminal, HTML, Markdown). | Review, and tests for the known cases, e.g. `test_the_sandbox_cannot_choose_the_id_of_its_shift`, `test_a_listing_does_not_follow_a_link_the_sandbox_made`, `test_text_from_the_sandbox_mentions_nobody_and_is_no_option` |
| Never overwrite the user's commits or settings unless a flag says so. Move a local branch only with `move_branch()`; register a machine only with `register()`. | `test_pull_never_drops_a_commit_of_the_user`, `test_joining_registers_what_the_team_wrote_down`; review for new commands |
| Ask `claude_payer()` in the runner who pays for Claude. Do not list credentials anywhere else. | `test_who_pays_for_claude_is_who_was_named_last_and_most_exactly` |
| Tests that need Docker or a cluster go into `tests/test_e2e.py`, the only file that CI runs with them. | `test_what_needs_a_sandbox_or_a_cluster_is_in_the_file_that_ci_runs` |
| An error that tells the user what to do must be right in the state that caused it. Follow the advice in the test of that error. | Review |
| An option a backend cannot honour is an error, never silently ignored. | `reject()`; `test_options_of_the_other_backend_are_errors` |
| Commands and links in the documentation exist. | `test_documented_commands_exist`, `test_documentation_links_exist` |
| No runtime dependencies, on the laptop or in the sandbox. The runner is one file and works with Python 3.8. | Review (CI starts at a newer Python) |
| The remote machine needs only Docker, a cluster only the user's own `kubectl` access. Do not add host or cluster requirements. | Review |
| Code outside a backend goes through the `Machine` contract in `core.py` instead of naming Docker, SSH or kubectl. | Review (`cluster add --create-namespace` and `print_manifest()` in `cli.py` still break it) |
| Every change to the loop has a test in `tests/test_runner.py` that drives the real loop with a small scripted agent. | Review |
| A new agent is a case in `agent_command()` in the runner and its credential names in `AGENT_ENV` in `core.py`. | Review |

When a mistake happens a second time, fix it and make it impossible, or add a check that fails on it. Add a rule here only if neither
works, or to name the check. An exception to a check stands on the offending line with a reason, an expiry date and the person who approved it.
