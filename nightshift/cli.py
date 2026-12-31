"""nightshift command line."""
import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import __version__, core
from . import goal as goals
from .core import NightshiftError, fmt_dur

COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(text, code):
    return "\033[%sm%s\033[0m" % (code, text) if COLOR else str(text)


bold = lambda t: c(t, "1")
dim = lambda t: c(t, "2")
green = lambda t: c(t, "32")
red = lambda t: c(t, "31")
yellow = lambda t: c(t, "33")
cyan = lambda t: c(t, "36")

STATUS_STYLE = {
    "succeeded": (green, "succeeded"), "running": (cyan, "running"), "starting": (cyan, "starting"),
    "finishing": (cyan, "finishing"), "out_of_budget": (yellow, "out of budget"), "stalled": (yellow, "stalled"),
    "blocked": (yellow, "blocked"), "stopped": (dim, "stopped"), "failed": (red, "failed"), "lost": (red, "lost"),
    "unreachable": (red, "unreachable"),
}


def status_text(status, width=0):
    fn, label = STATUS_STYLE.get(status, (dim, status))
    return fn(label.ljust(width))


def ok(msg):
    print("  %s %s" % (green("✓"), msg), flush=True)


def say(msg):
    if msg.startswith("  "):
        print("    " + dim(msg.strip()), flush=True)
    else:
        ok(msg)


def progress(st):
    items = [x["passed"] for x in st.get("checks") or []] + [x["passed"] for x in st.get("criteria") or []]
    if not items:
        return "-"
    return "%d/%d" % (sum(1 for p in items if p), len(items))


# ----------------------------------------------------------------------------
# machine
# ----------------------------------------------------------------------------

def register(cfg, machine, args):
    """Probe a machine or cluster, print what was found and save it."""
    old, new = cfg["machines"].get(machine.name), machine.to_dict()
    if old and old != new and not args.replace:
        lines = ["  %s: %s -> %s" % (k, json.dumps(old.get(k)), json.dumps(new.get(k))) for k in sorted({**old, **new}) if old.get(k) != new.get(k)]
        raise NightshiftError("'%s' is registered already, and this would change its settings:\n%s\nRepeat the command with --replace, "
                              "or choose another name." % (machine.name, "\n".join(lines)))
    info = machine.check()
    ok("Reachable (%s)" % info["facts"])
    if info["ok"]:
        ok(info["status"])
    else:
        print("  %s %s" % (red("✗"), info["status"]))
        print("\n  Fix it with:  " + bold(info["hint"]))
    cfg["machines"][machine.name] = new
    if args.default or not cfg.get("default_machine"):
        cfg["default_machine"] = machine.name
    core.save_config(cfg)
    print("\n%s registered%s." % (bold(machine.name), " (default)" if cfg["default_machine"] == machine.name else ""))
    print("Start a shift:  " + bold('nightshift run "..." --done-when "<command that must pass>"'))


def check_name(name):
    if name == "local":
        raise NightshiftError("'local' is built in: use `--on local` to run on this computer.")


def cmd_machine(args):
    cfg = core.load_config()
    if args.action == "add":
        check_name(args.name)
        print("Checking %s ..." % bold(args.dest))
        register(cfg, core.DockerMachine(args.name, dest=args.dest, port=args.port, identity=args.identity), args)
    elif args.action == "ls":
        if not cfg["machines"]:
            print("Nothing registered yet. Add a machine:  nightshift machine add NAME user@host\n"
                  "or a Kubernetes cluster:               nightshift cluster add NAME --context CONTEXT\n"
                  "or your team's cluster:                nightshift cluster join FILE")
            return
        for name in sorted(cfg["machines"]):
            star = "*" if cfg.get("default_machine") == name else " "
            print("%s %-16s %s" % (star, bold(name), core.get_machine(name, cfg).describe()))
    elif args.action == "rm":
        if cfg["machines"].pop(args.name, None) is None:
            raise NightshiftError("Unknown machine '%s'" % args.name)
        if cfg.get("default_machine") == args.name:
            cfg["default_machine"] = next(iter(cfg["machines"]), None)
        core.save_config(cfg)
        print("Removed %s (nothing was deleted on the machine itself)." % args.name)
    elif args.action == "default":
        core.get_machine(args.name, cfg)
        cfg["default_machine"] = args.name
        core.save_config(cfg)
        print("Default machine is now %s." % bold(args.name))
    elif args.action == "check":
        names = [args.name] if args.name else (sorted(cfg["machines"]) or ["local"])
        for name in names:
            try:
                info = core.get_machine(name, cfg).check()
                print("%s  %s  %s" % (bold(name.ljust(14)), (green if info["ok"] else red)(info["status"]), dim(info["facts"])))
            except NightshiftError as exc:
                print("%s  %s" % (bold(name.ljust(14)), red(str(exc).splitlines()[0])))
    elif args.action == "setup":
        m = core.get_machine(args.name, cfg)
        if m.kind != "docker":
            raise NightshiftError("'%s' is a cluster: there is nothing to install on it." % args.name)
        print("Installing Docker on %s with the official get.docker.com script ..." % bold(args.name))
        rc = m.install_docker()
        if rc != 0:
            raise NightshiftError("Docker installation failed (exit %d)." % rc)
        # group membership needs a fresh login: drop the shared SSH connection
        if not m.is_local:
            subprocess.run(m.ssh_argv()[:-1] + ["-O", "exit", m.dest], stderr=subprocess.DEVNULL)
        info = m.check()
        cfg["machines"][args.name] = m.to_dict()
        core.save_config(cfg)
        (ok if info["ok"] else print)(info["status"])


def pairs(items, flag):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise NightshiftError("%s takes KEY=VALUE (got '%s')" % (flag, item))
        k, v = item.split("=", 1)
        out[k] = v
    return out


def parse_toleration(text):
    """KEY[=VALUE][:EFFECT], the form `kubectl taint` uses."""
    body, _, effect = text.partition(":")
    key, eq, value = body.partition("=")
    tol = {"key": key, "operator": "Equal" if eq else "Exists"}
    if eq:
        tol["value"] = value
    if effect:
        tol["effect"] = effect
    return tol


def cmd_cluster(args):
    from . import kube
    cfg = core.load_config()
    if args.action == "join":
        m = kube.read_profile(args.file)
        check_name(m.name)
    else:
        check_name(args.name)
        size = {k: v for k, v in (("cpu", args.cpu), ("memory", args.memory), ("storage", args.storage)) if v}
        m = kube.KubeMachine(args.name, context=args.context or kube.current_context(), namespace=args.namespace, image=args.image,
                             storage_class=args.storage_class, node_selector=pairs(args.node_selector, "--node-selector"),
                             tolerations=[parse_toleration(t) for t in args.toleration], size=size,
                             gpu_resource=args.gpu_resource)
    m.sandbox_size({})  # the defaults must be readable sizes
    m.volume_size({})
    print("Checking cluster %s, namespace %s ..." % (bold(m.context), bold(m.namespace)))
    if args.action == "add" and args.create_namespace:
        rc, _, err = m.kubectl(["create", "namespace", m.namespace])
        if rc != 0 and "AlreadyExists" not in err:
            raise NightshiftError("Could not create namespace %s:\n%s" % (m.namespace, err.strip()))
    register(cfg, m, args)


# ----------------------------------------------------------------------------
# run
# ----------------------------------------------------------------------------

def read_pod_patch(path):
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise NightshiftError("--pod-patch %s: %s" % (path, exc))


def print_manifest(machine, text, secret, claude):
    """The manifest to stdout, what to do with it to the terminal. `claude`: is Claude Code the agent?"""
    sys.__stdout__.write(text)
    sys.__stdout__.flush()
    kubectl = " ".join(machine.argv([]))
    if claude and core.pays_for_claude(machine.env):
        print("\n  This cluster pays for Claude Code. If the shift needs other variables, put them into the namespace once:\n    " + bold(
            "%s create secret generic %s --from-literal=NAME=VALUE" % (kubectl, secret)))
    else:
        print("\n  Once, put your credentials into the namespace (after `nightshift login`):\n    " + bold(
            "%s create secret generic %s --from-env-file=%s" % (kubectl, secret, core.home() / "env")))
    print("  Submit the manifest:\n    " + bold("%s create -f FILE" % kubectl) + dim("     (or pipe it:  ... | %s create -f -)" % kubectl))
    print("  Watch it:\n    " + bold("nightshift ls") + dim("   or   ") + bold("%s get jobs,pods" % kubectl) + "\n")


def cmd_login(args):
    from . import login
    path = login.login(sys.stdin.read() if args.token_stdin else None)
    print()
    ok("Shifts now use your Claude subscription (token saved in %s)" % path)
    if os.environ.get(core.CLAUDE_TOKEN):
        print(yellow("  ! %s is also set in your shell and takes precedence. Unset it." % core.CLAUDE_TOKEN))
    print("\n  Try it:  " + bold("nightshift demo --agent claude") + dim("   (add --on CLUSTER)") + "\n")


def say_source(line, warning=None):
    ok(line)
    if warning:
        print(yellow("  ! " + warning))


def cmd_run(args):
    if args.json and args.follow:
        raise NightshiftError("--json and --follow cannot be combined: follow the log with `nightshift logs -f ID`.")
    if not (args.what or args.goal or args.goal_file):
        raise NightshiftError('Say what to do:  nightshift run "Make the test suite pass" --done-when "pytest -q"')
    machine = core.get_machine(args.on)
    if args.manifest and (args.json or args.follow):
        raise NightshiftError("--manifest starts nothing: it cannot be combined with --json or --follow.")
    with contextlib.redirect_stdout(sys.stderr if args.json or args.manifest else sys.stdout):
        print(bold("\n  nightshift") + dim("  starting a shift on %s\n" % machine.name))
        goal = goals.build(args.what, texts=args.goal, files=args.goal_file, repo_dir=args.repo, say=say_source)
        record = core.launch(
            machine, goal, checks=args.done_when, criteria=args.criteria, budget=args.budget,
            max_iterations=args.max_sessions, max_cost=args.max_cost, agent=args.agent, agent_cmd=args.agent_cmd,
            model=args.model, image=args.image, setup=args.setup, protect=args.protect, env=args.env,
            docker_args=args.docker_arg, gpus=args.gpus, cpu=args.cpu, memory=args.memory, storage=args.storage,
            pod_patch=read_pod_patch(args.pod_patch), repo_dir=args.repo, no_repo=args.no_repo,
            iteration_timeout=args.session_timeout, manifest_secret=args.secret if args.manifest else None, say=say)
        if args.manifest:
            return print_manifest(machine, record, args.secret, args.agent == "claude" and not args.agent_cmd)
        ok("Shift started: %s" % bold(record["id"]))
    if args.json:
        print(json.dumps(record, indent=1))
        return
    print()
    print("  %s  %s" % (dim("Goal     "), goal.strip().splitlines()[0][:100]))
    for chk in args.done_when:
        print("  %s  %s" % (dim("Done when"), chk))
    for crit in args.criteria:
        print("  %s  %s" % (dim("Done when"), crit))
    print("  %s  %s" % (dim("Budget   "), fmt_dur(core.parse_duration(args.budget))))
    print()
    print("  Watch it      " + bold("nightshift ui") + dim("   or   ") + bold("nightshift logs -f"))
    print("  Steer it      " + bold('nightshift tell "focus on the parser first"'))
    print("  In the morning  " + bold("nightshift report --open") + dim("   then   ") + bold("nightshift pull"))
    print()
    print(dim("  The shift runs on this computer: keep it awake.\n" if machine.name == "local" else
              "  The shift runs on %s by itself. You can close your laptop.\n" % machine.name))
    if args.follow:
        return follow(machine, record["id"])


# ----------------------------------------------------------------------------
# inspect
# ----------------------------------------------------------------------------

def cmd_ls(args):
    runs, errors = core.list_runs(args.on)
    for name, err in errors.items():
        print(yellow("! machine %s unreachable: %s" % (name, err.splitlines()[0][:100])), file=sys.stderr)
    if args.json:
        print(json.dumps(runs, indent=1))
        return
    if not runs:
        print('No shifts yet. Start one:  nightshift run "..." --done-when "..."')
        return
    print(dim("%-30s %-14s %-12s %-14s %-6s %-5s %-16s %s" % ("ID", "STATUS", "MACHINE", "OWNER", "DONE", "SESS", "TIME", "GOAL")))
    for st in runs:
        t = "%s / %s" % (fmt_dur(st.get("spent_seconds")), fmt_dur(st.get("budget_seconds"))) if st.get("budget_seconds") else "-"
        goal = (st.get("goal") or "").strip().splitlines()[0][:50] if st.get("goal") else ""
        print("%-30s %s %-12s %-14s %-6s %-5s %-16s %s" % (st["id"], status_text(st["status"], 14), st.get("machine", ""),
                                                       st.get("owner") or "-", progress(st), st.get("iteration", "-"), t, goal))


def print_status(st):
    print()
    print("  %s  %s" % (bold(st["id"]), status_text(st["status"])) + (dim("  " + st.get("phase", "")) if st.get("phase") and st["status"] == "running" else ""))
    if st.get("reason"):
        print("  " + dim(st["reason"]))
    print()
    print("  " + (st.get("goal") or "").strip().replace("\n", "\n  "))
    print()
    budget = st.get("budget_seconds") or 0
    line = "  %s on %s   %s of %s used   %s session(s)" % (
        (st.get("agent") or {}).get("kind", "agent"), st.get("machine"), fmt_dur(st.get("spent_seconds")), fmt_dur(budget), st.get("iteration", 0))
    if st.get("cost_usd"):
        line += "   $%.2f" % st["cost_usd"]
    d = st.get("diff") or {}
    if d.get("files"):
        line += "   %d files +%d -%d" % (d["files"], d["insertions"], d["deletions"])
    print(dim(line))
    print()
    for chk in st.get("checks") or []:
        print("  %s %s" % (green("✓") if chk["passed"] else red("✗"), chk["cmd"]))
    for crit in st.get("criteria") or []:
        mark = dim("?") if crit["passed"] is None else (green("✓") if crit["passed"] else red("✗"))
        print("  %s %s" % (mark, crit["text"]))
        if crit.get("evidence") and crit["passed"] is False:
            print("      " + dim(crit["evidence"][:300]))
    its = st.get("iterations") or []
    if its:
        print()
        for it in its[-12:]:
            dots = "".join(green("●") if x["passed"] else red("●") for x in it.get("checks") or [])
            print("  %s %s %s  %s" % (dim("#%-3d" % it["n"]), dim((fmt_dur(it.get("duration")) if it.get("duration") else "…").rjust(7)),
                                      dots, (it.get("headline") or "working ...")[:100]))
    print()


def cmd_status(args):
    machine, rid = core.find_run(args.id)
    if args.json:
        print(json.dumps(machine.get_state(rid), indent=1))
        return
    while True:
        st = machine.get_state(rid)
        if args.watch:
            sys.stdout.write("\033[2J\033[H")
        print_status(st)
        if not args.watch or st["status"] in core.TERMINAL:
            return
        time.sleep(5)


def follow(machine, rid):
    rc = machine.follow_logs(rid)
    if rc == 0:
        st = machine.get_state(rid)
        print("\n  %s  %s  %s" % (bold(rid), status_text(st["status"]), dim(st.get("reason") or "")))
    return rc


def cmd_logs(args):
    machine, rid = core.find_run(args.id)
    if args.follow:
        return follow(machine, rid)
    rel = "run.log" if args.session is None else "iterations/%03d/agent.log" % args.session
    sys.stdout.write(machine.read_file(rid, rel, tail_bytes=args.bytes) or "(nothing logged yet)\n")


def cmd_report(args):
    machine, rid = core.find_run(args.id)
    path = core.fetch_report(machine, rid)
    if not path:
        st = machine.get_state(rid)
        print("The report is written when the shift ends. Current status: %s" % status_text(st["status"]))
        print("See progress with:  nightshift status %s" % rid)
        return 1
    print(path)
    if args.open:
        webbrowser.open(path.as_uri())


def cmd_pull(args):
    machine, rid = core.find_run(args.id)
    if args.archive:
        size = machine.pull_archive(rid, args.archive)
        print("Workspace saved to %s (%.1f MB)" % (args.archive, size / 1e6))
        return
    st = machine.get_state(rid) if args.pr else None
    branch, count = core.pull(machine, rid, args.repo)
    if not count:
        print("The shift has not committed any changes yet.")
        return
    ok("Fetched %d commit(s) into local branch %s" % (count, bold(branch)))
    if args.pr:
        url, created = core.open_pull_request(machine, rid, st, args.repo)
        if not url:
            print("The shift has not committed any changes yet.")
            return
        ok("%s %s" % ("Opened a draft pull request:" if created else "Pushed to the open pull request:", bold(url)))
        if st["status"] != "succeeded":
            print("  %s The shift has not succeeded: %s" % (yellow("!"), status_text(st["status"])))
        return
    print("\n  Review   " + bold("git diff HEAD...%s" % branch))
    print("  Take it  " + bold("git merge %s" % branch) + "\n")


def cmd_stop(args):
    machine, rid = core.find_run(args.id)
    status = machine.get_state(rid)["status"]
    if status in core.TERMINAL:
        print("%s has already ended: %s" % (rid, status_text(status)))
        return
    print("Stopping %s (the agent is interrupted and a report is written) ..." % rid)
    machine.stop(rid)
    print("Stopped. Work so far is kept:  nightshift pull %s   |   continue later:  nightshift resume %s" % (rid, rid))


def cmd_tell(args):
    machine, rid = core.find_run(args.id)
    machine.tell(rid, args.message)
    if machine.get_state(rid)["status"] in core.TERMINAL:
        print("Saved, but this shift has ended. The agent reads it if you continue:  nightshift resume %s" % rid)
    else:
        print("Delivered. The agent reads it at the start of its next session.")


def cmd_resume(args):
    machine, rid = core.find_run(args.id)
    if args.message:
        machine.tell(rid, args.message)
    opts = {k: v for k, v in (("cpu", args.cpu), ("memory", args.memory), ("gpus", args.gpus), ("storage", args.storage),
                              ("env", core.read_env_flags(args.env, core.env_file_values()))) if v}
    machine.resume(rid, args.budget, opts)
    print("Shift %s resumed with %s more. Follow it:  nightshift logs -f %s" % (rid, fmt_dur(core.parse_duration(args.budget)), rid))


def cmd_rm(args):
    for prefix in args.ids:
        machine, rid = core.find_run(prefix)
        core.remove(machine, rid)
        print("Removed %s (sandbox, workspace and logs deleted from %s)." % (rid, machine.name))


def cmd_shell(args):
    machine, rid = core.find_run(args.id)
    argv = machine.shell_argv(rid)
    os.execvp(argv[0], argv)


def cmd_ui(args):
    from . import server
    server.serve(args.port, open_browser=not args.no_open, host=args.host)


def cmd_config(args):
    cfg = core.load_config()
    if args.action == "slack":
        slack = cfg.setdefault("slack", {})
        for key in ("webhook", "bot_token", "channel"):
            if getattr(args, key) is not None:
                slack[key] = getattr(args, key) or None
        core.save_config(cfg)
        if args.test:
            if not slack.get("webhook"):
                raise NightshiftError("--test needs a webhook URL (nightshift config slack --webhook https://hooks.slack.com/...)")
            req = urllib.request.Request(slack["webhook"], data=json.dumps(
                {"text": ":crescent_moon: nightshift is connected. Reports from your shifts will arrive here."}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=20).read()
            ok("Test message sent")
        shown = {k: ("set" if v else "not set") for k, v in slack.items()}
        print("Slack: webhook %s, bot token %s, channel %s" % (shown.get("webhook", "not set"), shown.get("bot_token", "not set"),
                                                           slack.get("channel") or "not set"))
    elif args.action == "show":
        safe = json.loads(json.dumps(cfg))
        for k in ("webhook", "bot_token"):
            if safe.get("slack", {}).get(k):
                safe["slack"][k] = "***"
        print(json.dumps(safe, indent=2))
        print(dim("config: %s   credentials: %s" % (core.home() / "config.json", core.home() / "env")))


def cmd_demo(args):
    """A full shift on a toy project, by a scripted stand-in agent (needs no login) or by a real one."""
    scripted = args.agent == "scripted"
    src = core.PKG / "demo"
    work = Path(tempfile.mkdtemp(prefix="nightshift-demo-"))
    # a real agent must not find the script that knows the answers
    shutil.copytree(str(src), str(work / "textkit"), ignore=None if scripted else shutil.ignore_patterns("tools"))
    repo = work / "textkit"
    for cmd in (["init", "-q"], ["add", "-A"],
                ["-c", "user.name=demo", "-c", "user.email=demo@example.com", "commit", "-q", "-m", "textkit: initial (with bugs)"]):
        subprocess.run(["git", "-C", str(repo)] + cmd, check=True)
    machine = core.get_machine(args.on or "local")
    with contextlib.redirect_stdout(sys.stderr if args.manifest else sys.stdout):
        print(bold("\n  nightshift demo") + dim("  a toy project with 3 bugs, fixed by %s\n" % (
            "a scripted stand-in agent (no login needed)" if scripted else args.agent)))
        record = core.launch(
            machine, "Make the textkit test suite pass without changing the tests.",
            checks=["python3 -m unittest discover -s tests -q"], budget="10m" if scripted else "30m",
            agent="claude" if scripted else args.agent, agent_cmd="python3 tools/fake_agent.py" if scripted else None,
            image=args.image or ("python:3.12" if scripted else None), protect=["tests"], repo_dir=str(repo),
            cpu="1", memory="1g" if scripted else "2g",  # fits a laptop's cluster too
            manifest_secret=args.secret if args.manifest else None, say=say)
        if args.manifest:
            print_manifest(machine, record, args.secret, args.agent == "claude")
            return print(dim("  Demo repository: %s\n" % repo))
        ok("Shift started: %s" % bold(record["id"]))
    print("\n  Open the dashboard:  " + bold("nightshift ui") + "\n  Or follow along:     " + bold("nightshift logs -f") + "\n")
    print(dim("  Demo repository: %s\n" % repo))


# ----------------------------------------------------------------------------
# parser
# ----------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(prog="nightshift", description="Give a coding agent a goal before bed. Wake up to a report.",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog="""\
quick start:
  nightshift login                                       use your Claude subscription
  nightshift machine add mybox ubuntu@my-ec2-host        register a machine you can SSH into
  nightshift cluster add big --context my-cluster        ... or a Kubernetes cluster: any size, per shift
  nightshift run "Make CI green" --done-when "make test"   ... or a file or an issue: `nightshift run --help`
  nightshift ui                                          watch it in the browser
  nightshift report --open && nightshift pull            the next morning
""")
    p.add_argument("--version", action="version", version="nightshift " + __version__)
    sub = p.add_subparsers(dest="command", metavar="<command>")

    m = sub.add_parser("machine", help="register and check machines")
    ms = m.add_subparsers(dest="action", metavar="<action>")

    def registering(sp):
        sp.add_argument("--default", action="store_true", help="make this the default machine")
        sp.add_argument("--replace", action="store_true", help="drop the settings this name is registered with")
    ms.required = True
    a = ms.add_parser("add", help="register a machine you can already SSH into")
    a.add_argument("name", help="a short name you choose, e.g. gpu-box")
    a.add_argument("dest", help="SSH destination: user@host or a Host alias from ~/.ssh/config")
    a.add_argument("-p", "--port", type=int)
    a.add_argument("-i", "--identity", help="private key file (optional; your ssh config and agent are used otherwise)")
    registering(a)
    ms.add_parser("ls", help="list machines")
    a = ms.add_parser("rm", help="forget a machine")
    a.add_argument("name")
    a = ms.add_parser("default", help="choose the default machine")
    a.add_argument("name")
    a = ms.add_parser("check", help="check SSH, Docker and resources")
    a.add_argument("name", nargs="?")
    a = ms.add_parser("setup", help="install Docker on a machine")
    a.add_argument("name")
    m.set_defaults(func=cmd_machine)

    k = sub.add_parser("cluster", help="register a Kubernetes cluster (then use `nightshift machine ls|check|rm|default`)")
    ks = k.add_subparsers(dest="action", metavar="<action>")
    ks.required = True
    a = ks.add_parser("add", help="register a namespace of a cluster your kubectl can reach")
    a.add_argument("name", help="a short name you choose, e.g. big")
    a.add_argument("--context", help="kube context (default: kubectl's current context; it is pinned at registration)")
    a.add_argument("-n", "--namespace", default="nightshift", help="namespace for shifts (default nightshift)")
    a.add_argument("--create-namespace", action="store_true", help="create the namespace if it does not exist")
    a.add_argument("--image", help="default sandbox image for this cluster")
    a.add_argument("--storage-class", help="StorageClass for workspaces (default: the cluster's default)")
    a.add_argument("--node-selector", action="append", default=[], metavar="KEY=VALUE", help="run sandboxes only on matching nodes (repeatable)")
    a.add_argument("--toleration", action="append", default=[], metavar="KEY[=VALUE][:EFFECT]", help="tolerate a node taint (repeatable)")
    a.add_argument("--cpu", help="default CPUs per sandbox (default 2)")
    a.add_argument("--memory", help="default memory per sandbox (default 8Gi)")
    a.add_argument("--storage", help="default workspace volume size (default 20Gi)")
    a.add_argument("--gpu-resource", help="resource name of a GPU (default nvidia.com/gpu)")
    registering(a)
    a = ks.add_parser("join", help="register a cluster from a file that your team shares")
    a.add_argument("file", metavar="FILE", help="JSON that describes the cluster (see docs/kubernetes.md)")
    registering(a)
    k.set_defaults(func=cmd_cluster)

    s = sub.add_parser("login", help="use your Claude subscription for shifts (once)")
    s.add_argument("--token-stdin", action="store_true", help="read a token made with `claude setup-token` from stdin")
    s.set_defaults(func=cmd_login)

    def manifest_options(sp):
        sp.add_argument("--manifest", action="store_true",
                        help="start nothing: print a manifest of the shift for `kubectl create -f` (clusters)")
        sp.add_argument("--secret", default="nightshift-credentials", metavar="NAME",
                        help="with --manifest: the Secret of the namespace that holds the credentials (default nightshift-credentials)")

    r = sub.add_parser(
        "run", help="start a shift: an agent works toward a goal in a sandbox", formatter_class=argparse.RawDescriptionHelpFormatter,
        usage='nightshift run WHAT [WHAT ...] --done-when "COMMAND" [options]',
        description="""Start a shift: an agent works on WHAT in a sandbox, until COMMAND succeeds there.

WHAT is any mix of:
  text in quotes     "Fix the failing tests"
  a file             spec.md
  a GitHub issue     12  (of the repository you are in), owner/repo#12, or its URL
  from Linear        ENG-123, or the URL of an issue or a document
Text wins where it differs from the rest. An issue named inside a text is not read: pass it separately.

  nightshift run "Fix the failing tests" --done-when "make test"
  nightshift run ENG-123 --done-when "make test"
  nightshift run ENG-123 docs/api.md "Only do step 1" --done-when "make test" --done-when "make lint"

The code that is sent is the git repository you are in: committed files, and changes to files git knows.""")
    r.add_argument("what", nargs="*", metavar="WHAT", help="what to do (see above)")
    # older ways to say WHAT, for scripts
    r.add_argument("-g", "--goal", action="append", default=[], help=argparse.SUPPRESS)
    r.add_argument("-f", "--goal-file", action="append", default=[], help=argparse.SUPPRESS)

    g = r.add_argument_group("when it is done")
    g.add_argument("-d", "--done-when", action="append", default=[], metavar="COMMAND",
                   help="a command that must exit 0 for the goal to count as done (repeatable)")
    g.add_argument("-c", "--criteria", action="append", default=[], metavar="TEXT",
                   help="an acceptance criterion in plain words, judged by an independent reviewer session (repeatable)")
    g.add_argument("--protect", action="append", default=[], metavar="PATH",
                   help="path the agent may not change, e.g. tests/ (changes are reverted; repeatable)")

    g = r.add_argument_group("where it runs")
    g.add_argument("--on", metavar="MACHINE", help="machine to run on (default: your default machine; 'local' = this computer)")
    g.add_argument("--repo", default=".", help="repository to send (default: current directory)")
    g.add_argument("--no-repo", action="store_true", help="start from an empty workspace")

    g = r.add_argument_group("limits")
    g.add_argument("-b", "--budget", default="8h", help="time budget, e.g. 8h, 90m (default 8h)")
    g.add_argument("--max-sessions", type=int, help="stop after this many agent sessions")
    g.add_argument("--max-cost", type=float, metavar="USD", help="stop when the agent cost reaches this (agents that report cost)")
    g.add_argument("--session-timeout", default="45m", help="longest a single agent session may take (default 45m)")

    g = r.add_argument_group("agent")
    g.add_argument("--agent", default="claude", choices=["claude", "codex", "gemini"], help="coding agent (default claude)")
    g.add_argument("--model", help="model name passed to the agent")
    g.add_argument("--agent-cmd", metavar="CMD", help="use your own agent: a command that reads the prompt on stdin")

    g = r.add_argument_group("sandbox")
    g.add_argument("--setup", metavar="CMD", help="command run once in the sandbox before work starts (install deps ...)")
    g.add_argument("-e", "--env", action="append", default=[], metavar="NAME[=VALUE]", help="pass an environment variable into the sandbox")
    g.add_argument("--image", help="use this Docker image instead of the default sandbox image")
    g.add_argument("--cpu", metavar="N", help="CPUs for the sandbox, e.g. 16")
    g.add_argument("--memory", metavar="SIZE", help="memory for the sandbox, e.g. 64g")
    g.add_argument("--gpus", metavar="N|all", help="GPUs for the sandbox (a number on a cluster)")
    g.add_argument("--storage", metavar="SIZE", help="size of the workspace volume, e.g. 200g (clusters)")
    g.add_argument("--docker-arg", action="append", default=[], metavar="ARG", help="extra argument for docker run (repeatable; Docker machines)")
    g.add_argument("--pod-patch", metavar="FILE", help="JSON merged into the pod spec; a 'container' key is merged into the sandbox container (clusters)")

    g = r.add_argument_group("output")
    g.add_argument("--follow", action="store_true", help="follow the log after starting")
    g.add_argument("--json", action="store_true", help="print only the shift's record as JSON (progress goes to stderr)")
    manifest_options(g)
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("ls", help="list shifts on all machines")
    s.add_argument("--on", metavar="MACHINE")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_ls)

    def with_id(name, help, func):
        sp = sub.add_parser(name, help=help)
        sp.add_argument("id", nargs="?", help="shift id or prefix (default: the latest shift)")
        sp.set_defaults(func=func)
        return sp

    s = with_id("status", "show progress of a shift", cmd_status)
    s.add_argument("-w", "--watch", action="store_true")
    s.add_argument("--json", action="store_true")
    s = with_id("logs", "show the shift log", cmd_logs)
    s.add_argument("-f", "--follow", action="store_true")
    s.add_argument("--session", type=int, help="show one agent session")
    s.add_argument("--bytes", type=int, default=20000, help="how much of the end of the log to show")
    s = with_id("report", "download the HTML morning report", cmd_report)
    s.add_argument("--open", action="store_true", help="open it in the browser")
    s = with_id("pull", "fetch the shift's branch into your repository", cmd_pull)
    s.add_argument("--repo", default=".")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--pr", action="store_true", help="also push the branch to origin and open a draft pull request, with your git and gh login")
    g.add_argument("--archive", metavar="FILE.tar.gz", help="download the whole workspace as an archive instead")
    with_id("stop", "stop a shift (work is kept)", cmd_stop)
    s = sub.add_parser("tell", help="send the agent a message for its next session")
    s.add_argument("message")
    s.add_argument("--id", help="shift id (default: the latest shift)")
    s.set_defaults(func=cmd_tell)
    s = with_id("resume", "continue a finished or stopped shift with more budget", cmd_resume)
    s.add_argument("-b", "--budget", default="2h", help="extra time (default 2h)")
    s.add_argument("-m", "--message", help="guidance for the agent")
    s.add_argument("--cpu", metavar="N", help="continue with this many CPUs (clusters)")
    s.add_argument("--memory", metavar="SIZE", help="continue with this much memory, e.g. after running out (clusters)")
    s.add_argument("--gpus", metavar="N", help="continue with this many GPUs (clusters)")
    s.add_argument("--storage", metavar="SIZE", help="grow the workspace volume (clusters)")
    s.add_argument("-e", "--env", action="append", default=[], metavar="NAME[=VALUE]",
                   help="replace a variable of the sandbox, e.g. expired credentials (clusters)")
    s = sub.add_parser("rm", help="delete shifts and their sandboxes")
    s.add_argument("ids", nargs="+")
    s.set_defaults(func=cmd_rm)
    with_id("shell", "open a shell inside a running sandbox", cmd_shell)

    s = sub.add_parser("ui", help="open the dashboard")
    s.add_argument("--port", type=int, default=7777)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--no-open", action="store_true")
    s.set_defaults(func=cmd_ui)

    s = sub.add_parser("config", help="settings (Slack)")
    cs = s.add_subparsers(dest="action", metavar="<action>")
    cs.required = True
    a = cs.add_parser("slack", help="where to send the morning report")
    a.add_argument("--webhook", help="Slack incoming webhook URL")
    a.add_argument("--bot-token", help="Slack bot token (xoxb-...), needed to attach report.html")
    a.add_argument("--channel", help="channel ID for the bot token")
    a.add_argument("--test", action="store_true", help="send a test message")
    cs.add_parser("show", help="print the configuration")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("demo", help="try a complete shift in a minute, no login needed")
    s.add_argument("--on", metavar="MACHINE", help="machine or cluster to try (default: local)")
    s.add_argument("--agent", default="scripted", choices=["scripted", "claude", "codex", "gemini"],
                   help="who fixes the bugs: a script (default, no login needed) or a real agent")
    s.add_argument("--image", help="image with python3, git and the agent")
    manifest_options(s)
    s.set_defaults(func=cmd_demo)
    return p


def main(argv=None):
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if extra and getattr(args, "func", None) is cmd_run and not any(e.startswith("-") for e in extra):
        args.what += extra   # argparse takes WHAT in one piece only; people also write it after an option
    elif extra:
        parser.error("unrecognized arguments: " + " ".join(extra))
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return args.func(args) or 0
    except NightshiftError as exc:
        print(red("error: ") + str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # e.g. `nightshift logs | head`
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
