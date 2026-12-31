#!/usr/bin/env python3
"""nightshift sandbox runner.

This single file is copied to the remote machine and runs *inside* the sandbox
container. It owns the whole overnight loop, so your laptop can be closed:

    setup -> baseline checks -> [agent session -> commit -> checks -> judge]* -> report -> notify

It only uses the Python standard library (3.8+) so it works in any image that
has python3, git and bash.

Layout of the run directory (mounted at /nightshift):

    spec.json          what to do (written by the CLI)
    state.json         live state, polled by the CLI / dashboard
    run.log            everything, human readable
    notes.md           the agent's memory between sessions
    inbox.jsonl        messages from the human (`nightshift tell`)
    iterations/NNN/    prompt.md, agent.log, checks.log, diff.patch, summary.md
    SUMMARY.md         the agent's final write-up
    report.html        the morning report
"""
import html
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(os.environ.get("NIGHTSHIFT_ROOT", "/nightshift"))
WS = Path(os.environ.get("NIGHTSHIFT_WORKSPACE", "/workspace"))

TERMINAL = ("succeeded", "out_of_budget", "stalled", "blocked", "stopped", "failed")
SECRET_ENV = ("NIGHTSHIFT_SLACK_WEBHOOK", "NIGHTSHIFT_SLACK_BOT_TOKEN", "NIGHTSHIFT_WEBHOOK")
MAX_CRASHES = 3  # the sandbox was killed this often without finishing a session in between
CLAUDE_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"  # the user's Claude subscription
CLOUD_LOGINS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
# Billed per use. Claude Code takes the first of these that is set, and any of them before the subscription.
CLAUDE_BILLED = CLOUD_LOGINS + ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
LOGIN_ERRORS = ("authentication_failed", "oauth_org_not_allowed", "account_on_hold", "billing_error")
JUNK = "__pycache__/\n*.pyc\n.pytest_cache/\n.venv/\nnode_modules/\n.DS_Store\n"
GOAL_CRITERION = "The goal, as stated, is fully achieved and you verified it yourself (not just claimed in notes)."


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------

def now():
    return time.time()


def iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else now()))


def fmt_dur(seconds):
    seconds = int(max(0, seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh %02dm" % (h, m)
    if m:
        return "%dm %02ds" % (m, s)
    return "%ds" % s


def claude_payer(env):
    """The variable that pays for Claude Code in this environment, or None. The subscription wins: child_env() hides
    the others from Claude Code then."""
    return next((k for k in (CLAUDE_TOKEN,) + CLAUDE_BILLED if env.get(k)), None)


def read_text(path, default=""):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default


def tail(text, limit):
    text = text or ""
    if len(text) <= limit:
        return text
    return "[... %d earlier characters trimmed ...]\n%s" % (len(text) - limit, text[-limit:])


def write_atomic(path, text):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def first_line(text, limit=200):
    for line in (text or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:limit]
    return ""


def oom_kills():
    """How many processes of this sandbox the kernel has killed for lack of memory (cgroup v2, then v1)."""
    for path in ("/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory/memory.oom_control"):
        m = re.search(r"^oom_kill (\d+)", read_text(path), re.M)
        if m:
            return int(m.group(1))
    return 0


def memory_limit():
    """The memory limit of the sandbox as text, or '' if there is none."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        text = read_text(path).strip()
        if text.isdigit() and int(text) < 1 << 60:
            return " (limit %.3g GB)" % (int(text) / 2 ** 30)
    return ""


# ----------------------------------------------------------------------------
# privilege drop: the container starts as root, the agent runs as a normal user
# that owns the bind-mounted run directory (so files are not root-owned on the
# host, and agent CLIs that refuse to run as root are happy).
# ----------------------------------------------------------------------------

def drop_privileges():
    if os.geteuid() != 0 or os.environ.get("NIGHTSHIFT_KEEP_ROOT"):
        return
    import pwd

    st = ROOT.stat()
    uid, gid = st.st_uid, st.st_gid
    if uid == 0:
        uid = gid = 1000
        subprocess.run(["chown", "-R", "%d:%d" % (uid, gid), str(ROOT)], check=False)
    try:
        pw = pwd.getpwuid(uid)
        name, home = pw.pw_name, pw.pw_dir
    except KeyError:
        name, home = "nightshift", "/home/nightshift"
        subprocess.run(["groupadd", "-o", "-g", str(gid), name], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        rc = 1
        try:
            rc = subprocess.run(["useradd", "-o", "-m", "-u", str(uid), "-g", str(gid), "-s", "/bin/bash", name],
                                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        except OSError:
            pass
        if rc != 0:
            with open("/etc/passwd", "a") as fh:
                fh.write("%s:x:%d:%d::%s:/bin/bash\n" % (name, uid, gid, home))
    os.makedirs(home, exist_ok=True)
    try:
        if os.stat(home).st_uid != uid:
            os.chown(home, uid, gid)
    except OSError:
        pass
    if os.path.isdir("/etc/sudoers.d"):
        try:
            p = "/etc/sudoers.d/nightshift"
            with open(p, "w") as fh:
                fh.write("%s ALL=(ALL) NOPASSWD:ALL\n" % name)
            os.chmod(p, 0o440)
        except OSError:
            pass
    try:
        os.chown(str(WS), uid, gid)
    except OSError:
        pass
    os.setgroups([gid])
    os.setgid(gid)
    os.setuid(uid)
    os.environ.update(HOME=home, USER=name, LOGNAME=name)


# ----------------------------------------------------------------------------
# agent adapters
# ----------------------------------------------------------------------------

def agent_command(agent):
    """Return (argv, output_format). The prompt is always written to stdin and
    is also available at $NIGHTSHIFT_PROMPT_FILE."""
    kind = agent.get("kind", "claude")
    model = agent.get("model")
    if kind == "claude":
        cmd = ["claude", "-p", "--dangerously-skip-permissions", "--output-format", "stream-json", "--verbose"]
        if model:
            cmd += ["--model", model]
        return cmd, "claude-json"
    if kind == "codex":
        cmd = ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"]
        if model:
            cmd += ["-m", model]
        return cmd + ["-"], "text"
    if kind == "gemini":
        cmd = ["gemini", "--yolo"]
        if model:
            cmd += ["-m", model]
        return cmd, "text"
    if kind == "custom":
        return ["bash", "-lc", agent["cmd"]], "text"
    raise ValueError("unknown agent kind: %s" % kind)


def brief_tool_input(name, data):
    if not isinstance(data, dict):
        return ""
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        if data.get(key):
            return str(data[key]).replace("\n", " ")[:200]
    return json.dumps(data)[:200]


class ClaudeStream:
    """Turns Claude Code's stream-json into a readable log and extracts cost."""

    def __init__(self):
        self.cost = None
        self.last_text = ""
        self.is_error = False
        self.error = None       # why the session ended early: "authentication_failed", "rate_limit", ...
        self.resets_at = None   # when a used-up limit of the subscription resets

    def feed(self, line):
        line = line.rstrip("\n")
        if not line.startswith("{"):
            return line + "\n" if line else ""
        try:
            ev = json.loads(line)
        except ValueError:
            return line + "\n"
        kind = ev.get("type")
        out = []
        if kind == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            self.resets_at = info.get("resetsAt") if info.get("status") == "rejected" else None
        elif kind == "assistant":
            self.error = ev.get("error")
            for part in (ev.get("message") or {}).get("content") or []:
                if part.get("type") == "text" and part.get("text", "").strip():
                    self.last_text = part["text"].strip()
                    out.append(part["text"].strip() + "\n")
                elif part.get("type") == "tool_use":
                    out.append("  > %s  %s\n" % (part.get("name", "tool"), brief_tool_input(part.get("name"), part.get("input"))))
        elif kind == "result":
            if ev.get("total_cost_usd") is not None:
                self.cost = float(ev["total_cost_usd"])
            self.is_error = bool(ev.get("is_error"))
            if self.is_error and ev.get("result"):
                out.append("[agent error] %s\n" % str(ev["result"])[:2000])
        return "".join(out)


# ----------------------------------------------------------------------------
# prompts
# ----------------------------------------------------------------------------

WORK_PROMPT = """\
You are an autonomous software agent working a night shift. A human gave you one goal and went to
sleep. Nobody is available to answer questions: make reasonable decisions yourself and keep moving.

You work in sessions. This is session {n}. Each session starts with a fresh memory: the ONLY things
that carry over are the files in the workspace ({ws}) and your notes file ({notes}).

# The goal

{goal}

# Definition of done

After every session an automatic verifier runs. The shift ends successfully only when ALL of this holds:

{done}

# Where things stand

- Session: {n}{max_iter}
- Time left in the budget: {time_left}
{check_status}
{extra}
# How to work

1. Read {notes} first. It is your memory. If it is empty, this is the first session: explore the
   workspace, then write a short plan there.
2. Pick the most valuable next step toward the goal and do it properly. Prefer real progress on the
   hardest remaining problem over cosmetic work. Run things yourself to verify they work.
3. You are in a disposable sandbox with sudo. Install whatever you need. Your work is committed to
   git automatically after every session, so you do not need to commit (you may if it helps you).
4. Do NOT game the verifier: never weaken, delete, skip or special-case tests or checks to make them
   pass. If a check is genuinely wrong, explain why in the notes and leave it alone.
5. Keep the session focused: finish one meaningful chunk of work rather than starting five. You will
   get another session. Do not wait for long idle periods; if something takes hours, start it in the
   background, record how to check on it in the notes, and end the session.
6. Before you finish, update {notes}: what is done, what you learned (including dead ends, so you do
   not retry them), and exactly what to do next.
7. Also write 1-3 sentences describing what this session accomplished to {summary_file}
   (plain text, written for the human's morning report).
8. If you are truly blocked on something only the human can provide (a credential, a decision that is
   not yours to make), write the question to {blocked} and stop. Use this only as a last resort.
"""

JUDGE_PROMPT = """\
You are an independent, skeptical reviewer. Another agent worked on the goal below and the automatic
command checks now pass. Your job is to decide whether each acceptance criterion is REALLY met.

Do not trust notes or claims: inspect the workspace ({ws}) and run things yourself. Do not modify
the workspace. Fail a criterion if the evidence is weak, if it is only partially met, or if it was
met by cheating (for example weakened tests or hard-coded outputs).

# The goal

{goal}

# Criteria to judge

{criteria}

# Output

Write your verdict as JSON to {verdict_file} with exactly this shape, then stop:

{{"criteria": [{{"index": 1, "passed": true, "evidence": "one or two sentences"}}]}}

Include one entry per criterion, in order. When a criterion fails, the evidence must say precisely
what is missing so the other agent can fix it.
"""

SUMMARY_PROMPT = """\
The night shift on the goal below has ended with status: {status} ({reason}).

Write the morning report for the human as Markdown to {summary_file}. They will read it with coffee,
so be concrete and honest. Keep it under 400 words. Use these sections:

## Outcome        (one paragraph: was the goal achieved? what is the state of things?)
## What changed   (the important changes and why, not a file list)
## Verification   (what was run and what it showed)
## Open issues    (anything unfinished, risky or worth a second look; say "None" if none)
## Next steps     (what you would do next)

Do not modify the workspace ({ws}). Your notes are at {notes}.

# The goal

{goal}

# Final check results

{check_status}
"""


# ----------------------------------------------------------------------------
# the runner
# ----------------------------------------------------------------------------

class SandboxKilled(Exception):
    pass


class Runner:
    def __init__(self):
        self.spec = json.loads((ROOT / "spec.json").read_text())
        self.lock = threading.RLock()
        self.proc = None
        self.stop_requested = False
        self.interrupted = False
        self.restarted = False
        self.session_start = now()
        self.notes = ROOT / "notes.md"
        self.blocked = ROOT / "BLOCKED.md"
        self.state_path = ROOT / "state.json"
        self.log_path = ROOT / "run.log"
        self.state = self.load_state()

    # ---- state -------------------------------------------------------------

    def load_state(self):
        if self.state_path.exists():
            try:
                st = json.loads(self.state_path.read_text())
                st["_prior_spent"] = st.get("spent_seconds", 0)
                self.restarted = True
                return st
            except ValueError:
                pass
        spec = self.spec
        return {
            "id": spec["id"],
            "goal": spec["goal"],
            "status": "starting",
            "phase": "starting",
            "reason": "",
            "machine": spec.get("machine", ""),
            "agent": spec.get("agent", {}),
            "branch": spec.get("branch", ""),
            "started_at": iso(),
            "updated_at": iso(),
            "finished_at": None,
            "budget_seconds": spec.get("budget_seconds", 8 * 3600),
            "max_iterations": spec.get("max_iterations"),
            "max_cost_usd": spec.get("max_cost_usd"),
            "spent_seconds": 0,
            "_prior_spent": 0,
            "cost_usd": None,
            "iteration": 0,
            "base_sha": None,
            "head_sha": None,
            "checks": [],
            "baseline": [],
            "criteria": [{"text": c, "passed": None, "evidence": ""} for c in self.judged_criteria()],
            "iterations": [],
            "diff": {"files": 0, "insertions": 0, "deletions": 0},
            "events": [],
            "inbox_seen": 0,
            "agent_failures": 0,
            "idle_iterations": 0,
        }

    def judged_criteria(self):
        crit = list(self.spec.get("criteria") or [])
        if not crit and not self.spec.get("checks"):
            crit = [GOAL_CRITERION]
        return crit

    def spent(self):
        return self.state.get("_prior_spent", 0) + (now() - self.session_start)

    def remaining(self):
        return self.state["budget_seconds"] - self.spent()

    def save(self):
        with self.lock:
            self.state["spent_seconds"] = round(self.spent(), 1)
            self.state["updated_at"] = iso()
            out = {k: v for k, v in self.state.items() if not k.startswith("_")}
            write_atomic(self.state_path, json.dumps(out, indent=1))

    def set(self, **kw):
        with self.lock:
            self.state.update(kw)
        self.save()

    def log(self, msg, event=False):
        line = "[%s] %s\n" % (time.strftime("%H:%M:%S", time.gmtime()), msg)
        with self.lock:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
            if event:
                self.state["events"] = (self.state["events"] + [{"at": iso(), "text": msg}])[-200:]
        sys.stdout.write(line)
        sys.stdout.flush()

    def raw_log(self, text):
        if not text:
            return
        with self.lock:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(text)
        sys.stdout.write(text)  # `docker logs` and `kubectl logs` show the whole shift too
        sys.stdout.flush()

    # ---- process helpers ---------------------------------------------------

    def child_env(self, extra=None):
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        env.setdefault("IS_SANDBOX", "1")
        env.setdefault("CI", "1")
        env.setdefault("GEMINI_CLI_TRUST_WORKSPACE", "true")  # else Gemini CLI refuses to run headless
        payer = claude_payer(env)
        for key in (CLAUDE_TOKEN,) + CLAUDE_BILLED:
            if not env.get(key) or (payer == CLAUDE_TOKEN and key != payer):  # blank: the user chose another way to pay
                env.pop(key, None)
        env["NIGHTSHIFT"] = "1"
        env["NIGHTSHIFT_NOTES"] = str(self.notes)
        if env.get("OPENAI_API_KEY") and not env.get("CODEX_API_KEY"):
            env["CODEX_API_KEY"] = env["OPENAI_API_KEY"]
        env.update(extra or {})
        return env

    def sh(self, cmd, timeout=None, cwd=None):
        """Run a shell command in the workspace; return (exit_code, output, duration)."""
        t0 = now()
        try:
            proc = subprocess.Popen(["bash", "-lc", cmd], cwd=str(cwd or WS), env=self.child_env(),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as exc:
            return 127, str(exc), 0.0
        try:
            out, _ = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            self.kill_group(proc)
            out, _ = proc.communicate()
            out = (out or b"") + ("\n[nightshift] timed out after %s\n" % fmt_dur(timeout)).encode()
            rc = 124
        return rc, (out or b"").decode("utf-8", "replace"), now() - t0

    def git(self, *args, check=False):
        proc = subprocess.run(["git", "-c", "safe.directory=*"] + list(args), cwd=str(WS),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout.decode("utf-8", "replace")
        if check and proc.returncode != 0:
            raise RuntimeError("git %s failed: %s" % (" ".join(args), out.strip()))
        return proc.returncode, out

    @staticmethod
    def kill_group(proc):
        for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
            try:
                os.killpg(proc.pid, sig)
            except (OSError, ProcessLookupError):
                return
            try:
                proc.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                continue

    def run_agent(self, prompt, out_dir, timeout, label="agent", extra_env=None):
        """Run one agent session. Returns dict(exit_code, duration, cost, last_text, timed_out)."""
        out_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = out_dir / ("%s.prompt.md" % label)
        prompt_file.write_text(prompt, encoding="utf-8")
        cmd, fmt = agent_command(self.spec["agent"])
        env = self.child_env(dict(extra_env or {}, NIGHTSHIFT_PROMPT_FILE=str(prompt_file)))
        stream = ClaudeStream() if fmt == "claude-json" else None
        result = {"exit_code": None, "duration": 0.0, "cost": None, "last_text": "", "timed_out": False,
                  "error": None, "resets_at": None}
        t0 = now()
        log_file = open(out_dir / ("%s.log" % label), "a", encoding="utf-8")
        raw_file = open(out_dir / ("%s.raw.jsonl" % label), "a", encoding="utf-8") if stream else None
        try:
            proc = subprocess.Popen(cmd, cwd=str(WS), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            msg = "[nightshift] could not start agent %r: %s\n" % (cmd[0], exc)
            log_file.write(msg)
            log_file.close()
            self.raw_log(msg)
            result.update(exit_code=127, last_text=msg.strip())
            return result
        self.proc = proc

        def feed():
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.close()
            except (OSError, ValueError):
                pass

        def pump():
            last = []
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace")
                if stream:
                    raw_file.write(line)
                    text = stream.feed(line)
                else:
                    text = line
                    if line.strip():
                        last.append(line.rstrip())
                        del last[:-15]
                if text:
                    log_file.write(text)
                    log_file.flush()
                    self.raw_log(text)
            if not stream:
                result["last_text"] = "\n".join(last)

        threading.Thread(target=feed, daemon=True).start()
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            proc.wait(timeout=max(5, timeout))
        except subprocess.TimeoutExpired:
            result["timed_out"] = True
            self.kill_group(proc)
        reader.join(timeout=10)  # a leftover background child may keep the pipe open
        if not reader.is_alive():
            proc.stdout.close()
        self.proc = None
        result["exit_code"] = proc.returncode
        result["duration"] = now() - t0
        if stream:
            result["cost"] = stream.cost
            result["last_text"] = stream.last_text
            result["error"], result["resets_at"] = stream.error, stream.resets_at
            if stream.is_error and result["exit_code"] == 0:
                result["exit_code"] = 1
        if result["timed_out"]:
            msg = "[nightshift] session hit its time limit (%s) and was stopped\n" % fmt_dur(timeout)
            log_file.write(msg)
            self.raw_log(msg)
        log_file.close()
        if raw_file:
            raw_file.close()
        if result["cost"]:
            with self.lock:
                self.state["cost_usd"] = round((self.state.get("cost_usd") or 0) + result["cost"], 4)
        return result

    def run_agent_through_limits(self, make_prompt, out_dir, max_timeout, **kw):
        """run_agent(), but when the usage limit of the subscription is reached, wait for its reset and run the
        session again: that is neither a failure of the agent nor a session without progress.
        If the limit outlasts the budget, the result has a "limit" that says so."""
        while True:
            res = self.run_agent(make_prompt(), out_dir, min(max_timeout, max(60, self.remaining())), **kw)
            if res["error"] != "rate_limit" or self.stop_requested:
                return res
            # without a reset time it is a passing overload, or a limit whose end nobody told us
            wait = max(0, res["resets_at"] + 60 - now()) if res["resets_at"] else self.spec.get("limit_retry", 600)
            until = iso(now() + wait)
            if wait >= self.remaining():
                res["limit"] = "the usage limit of the agent resets at %s, after the end of the time budget" % until
                return res
            self.log("Usage limit reached; the shift continues at %s" % until, event=True)
            self.set(phase="waiting for the usage limit to reset at %s" % until)
            end = now() + wait
            while now() < end and not self.stop_requested:
                time.sleep(1)
            if self.stop_requested:
                return res
            self.set(phase="working")

    # ---- workspace ---------------------------------------------------------

    def prepare_workspace(self):
        self.git("config", "--global", "--add", "safe.directory", "*")
        if self.git("config", "--global", "user.email")[0] != 0:
            self.git("config", "--global", "user.email", "nightshift@localhost")
            self.git("config", "--global", "user.name", "nightshift")
        branch = self.spec.get("branch") or ("nightshift/" + self.spec["id"])
        if not (WS / ".git").exists():
            bundle = ROOT / "repo.bundle"
            self.git("init", "-q", check=True)
            if bundle.exists():
                self.log("Unpacking your repository into the sandbox")
                self.git("fetch", "-q", str(bundle), "refs/nightshift/base", check=True)
                self.git("checkout", "-q", "-b", branch, "FETCH_HEAD", check=True)
            else:
                self.log("No repository was uploaded: starting from an empty workspace")
                self.git("checkout", "-q", "-b", branch)
                self.git("commit", "-q", "--allow-empty", "-m", "nightshift: empty workspace", check=True)
        # what running the checks leaves behind is not work, also in a repository without a .gitignore
        exclude = WS / ".git" / "info" / "exclude"
        if JUNK not in read_text(exclude):
            exclude.parent.mkdir(exist_ok=True)
            with open(exclude, "a", encoding="utf-8") as fh:
                fh.write("\n" + JUNK)
        if not self.state.get("base_sha"):
            self.state["base_sha"] = self.git("rev-parse", "HEAD", check=True)[1].strip()
        self.state["branch"] = branch
        self.state["head_sha"] = self.git("rev-parse", "HEAD")[1].strip()

    def enforce_protected(self):
        paths = self.spec.get("protect") or []
        if not paths:
            return []
        base = self.state["base_sha"]
        self.git("add", "-A")
        # existing files may not be modified or deleted; adding new files next to them is fine
        rc, out = self.git("diff", "--cached", "--no-renames", "--name-only", "--diff-filter=MD", base, "--", *paths)
        changed = [p for p in out.splitlines() if p.strip()] if rc == 0 else []
        if not changed:
            return []
        self.git("checkout", "-q", base, "--", *changed)
        self.log("Protected paths were modified and have been restored: " + ", ".join(changed[:10]), event=True)
        return changed

    def commit(self, message):
        """Commit everything; return (sha, files, insertions, deletions) relative to the previous head."""
        prev = self.state.get("head_sha")
        self.git("add", "-A")
        if self.git("diff", "--cached", "--quiet")[0] != 0:
            self.git("commit", "-q", "--no-verify", "-m", message)
        head = self.git("rev-parse", "HEAD")[1].strip()
        files = ins = dels = 0
        if prev and head != prev:
            for line in self.git("diff", "--numstat", prev, head)[1].splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    files += 1
                    ins += int(parts[0]) if parts[0].isdigit() else 0
                    dels += int(parts[1]) if parts[1].isdigit() else 0
        self.state["head_sha"] = head
        return head, files, ins, dels, prev

    def total_diff(self):
        files = ins = dels = 0
        for line in self.git("diff", "--numstat", self.state["base_sha"], "HEAD")[1].splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                files += 1
                ins += int(parts[0]) if parts[0].isdigit() else 0
                dels += int(parts[1]) if parts[1].isdigit() else 0
        return {"files": files, "insertions": ins, "deletions": dels}

    # ---- checks and judging ------------------------------------------------

    def run_checks(self, out_dir):
        results = []
        log = []
        timeout = self.spec.get("check_timeout", 1800)
        for chk in self.spec.get("checks") or []:
            self.log("Check: %s" % chk["cmd"])
            rc, out, dur = self.sh(chk["cmd"], timeout=timeout)
            passed = rc == 0
            self.log("  -> %s (exit %d, %s)" % ("PASS" if passed else "FAIL", rc, fmt_dur(dur)))
            log.append("$ %s\n%s\n[exit %d, %s]\n" % (chk["cmd"], out.rstrip(), rc, fmt_dur(dur)))
            results.append({"name": chk.get("name") or chk["cmd"], "cmd": chk["cmd"], "passed": passed,
                            "exit_code": rc, "duration": round(dur, 1), "tail": tail(out.strip(), 3000)})
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "checks.log").write_text("\n".join(log), encoding="utf-8")
        return results

    def check_status_text(self, checks=None, with_output=True):
        checks = self.state["checks"] if checks is None else checks
        lines = []
        if checks:
            lines.append("- Command checks after the last session:")
            for c in checks:
                lines.append("  - [%s] `%s` (exit %s)" % ("PASS" if c["passed"] else "FAIL", c["cmd"], c["exit_code"]))
        failed_crit = [c for c in self.state["criteria"] if c["passed"] is False]
        if failed_crit:
            lines.append("- The reviewer rejected these criteria last time:")
            for c in failed_crit:
                lines.append("  - %s\n    Reviewer: %s" % (c["text"], c["evidence"] or "(no evidence given)"))
        if with_output:
            for c in checks:
                if not c["passed"] and c.get("tail"):
                    lines.append("\nOutput of the failing check `%s` (tail):\n\n```\n%s\n```" % (c["cmd"], tail(c["tail"], 2500)))
        return "\n".join(lines) if lines else "- No checks have run yet."

    def judge(self, out_dir):
        """Ask a fresh agent session to judge the natural-language criteria."""
        crit = self.state["criteria"]
        if not crit:
            return True
        verdict_file = out_dir / "verdict.json"
        if verdict_file.exists():
            verdict_file.unlink()
        prompt = JUDGE_PROMPT.format(
            ws=WS, goal=self.spec["goal"], verdict_file=verdict_file,
            criteria="\n".join("%d. %s" % (i + 1, c["text"]) for i, c in enumerate(crit)))
        self.set(phase="reviewing")
        self.log("Reviewer: judging %d criteria" % len(crit), event=True)
        self.run_agent_through_limits(lambda: prompt, out_dir, self.spec.get("judge_timeout", 1200), label="judge",
                                      extra_env={"NIGHTSHIFT_MODE": "judge", "NIGHTSHIFT_VERDICT_FILE": str(verdict_file)})
        # the reviewer must not change the workspace
        self.git("reset", "-q", "--hard", "HEAD")
        verdicts = {}
        try:
            data = json.loads(verdict_file.read_text())
            for item in data.get("criteria", []):
                verdicts[int(item.get("index", 0))] = item
        except (OSError, ValueError, TypeError, AttributeError):
            self.log("Reviewer did not produce a readable verdict; treating criteria as not met", event=True)
        ok = True
        for i, c in enumerate(crit):
            v = verdicts.get(i + 1)
            c["passed"] = bool(v and v.get("passed") is True)
            c["evidence"] = str((v or {}).get("evidence") or ("" if v else "The reviewer gave no verdict for this criterion."))[:1000]
            ok = ok and c["passed"]
            self.log("  [%s] %s" % ("PASS" if c["passed"] else "FAIL", c["text"][:120]))
        return ok

    # ---- prompt ------------------------------------------------------------

    def done_text(self):
        lines = []
        for c in self.spec.get("checks") or []:
            lines.append("- This command exits with status 0 when run from %s: `%s`" % (WS, c["cmd"]))
        for c in self.state["criteria"]:
            lines.append("- An independent reviewer agrees that: %s" % c["text"])
        return "\n".join(lines)

    def inbox(self):
        msgs = []
        for line in read_text(ROOT / "inbox.jsonl").splitlines():
            try:
                msgs.append(json.loads(line))
            except ValueError:
                continue
        return msgs

    def build_prompt(self, n, iter_dir, reverted):
        extra = []
        msgs = self.inbox()
        seen = self.state.get("inbox_seen", 0)
        if msgs:
            extra.append("# Messages from the human\n\nThe human left these instructions. They override your own plan.\n")
            for i, m in enumerate(msgs):
                extra.append("- %s%s" % ("(NEW) " if i >= seen else "", m.get("text", "")))
            extra.append("")
            self.state["inbox_seen"] = len(msgs)
        protect = self.spec.get("protect") or []
        if protect:
            extra.append("# Protected paths\n\nYou must not modify these paths; changes to existing files there are reverted "
                         "automatically after each session: %s\n" % ", ".join("`%s`" % p for p in protect))
            if reverted:
                extra.append("Last session you changed protected files and they were restored: %s\n" % ", ".join(reverted[:20]))
        last = next((r for r in self.state["iterations"] if r["n"] == n - 1), {})
        if last.get("status") == "interrupted":
            extra.append("# The last session was cut off\n\nThe sandbox was stopped in the middle of session %d. The files it "
                         "changed are still here, but the notes may be out of date and its background processes are gone. "
                         "It may have run out of memory%s.\n" % (n - 1, memory_limit()))
        if last.get("oom"):
            extra.append("# Warning: out of memory\n\nIn the last session the system killed processes because the sandbox used "
                         "all of its memory%s. You cannot get more: use less, for example smaller batches, fewer "
                         "parallel jobs or streaming instead of loading everything.\n" % memory_limit())
        if n > 1 and self.state.get("idle_iterations", 0) > 0:
            extra.append("# Warning\n\nThe last %d session(s) changed nothing in the workspace. If you are stuck, "
                         "try a different approach.\n" % self.state["idle_iterations"])
        max_iter = self.state.get("max_iterations")
        return WORK_PROMPT.format(
            n=n, ws=WS, notes=self.notes, goal=self.spec["goal"].strip(), done=self.done_text(),
            max_iter=" of at most %d" % max_iter if max_iter else "",
            time_left=fmt_dur(self.remaining()),
            check_status=self.check_status_text(),
            extra=("\n" + "\n".join(extra)) if extra else "",
            summary_file=iter_dir / "summary.md", blocked=self.blocked)

    # ---- main loop ---------------------------------------------------------

    def heartbeat(self):
        while True:
            time.sleep(10)
            if (ROOT / "STOP").exists() and not self.stop_requested:
                self.request_stop()
            if self.state["status"] in TERMINAL:
                return
            try:
                self.save()
            except OSError:
                pass

    def request_stop(self, signum=None, *_):
        """Stop working. A stop is the user's when the STOP file exists (`nightshift stop` writes
        it first). A bare signal is the machine taking the sandbox away: see run()."""
        if signum is not None and not (ROOT / "STOP").exists():
            self.interrupted = True
        self.stop_requested = True
        proc = self.proc
        if proc is not None:
            threading.Thread(target=self.kill_group, args=(proc,), daemon=True).start()

    def setup(self):
        self.set(status="running", phase="setup")
        self.log("nightshift run %s on %s" % (self.spec["id"], self.spec.get("machine") or "this machine"), event=True)
        self.prepare_workspace()
        self.save()
        if self.spec.get("setup") and not self.state.get("setup_done"):
            self.log("Setup: %s" % self.spec["setup"], event=True)
            rc, out, dur = self.sh(self.spec["setup"], timeout=self.spec.get("setup_timeout", 3600))
            (ROOT / "setup.log").write_text(out, encoding="utf-8")
            self.raw_log(tail(out, 6000) + "\n")
            if rc != 0:
                self.log("Setup command failed (exit %d). The agent will have to deal with it." % rc, event=True)
            self.state["setup_done"] = True
        if not self.state.get("baseline_done"):
            if self.spec.get("checks"):
                self.set(phase="baseline")
                self.log("Baseline: running checks before any work", event=True)
                base = self.run_checks(ROOT / "iterations" / "000")
                self.state["baseline"] = [dict(c) for c in base]
                self.state["checks"] = base
            self.state["baseline_done"] = True
            self.save()

    def over_budget(self):
        st = self.state
        if self.remaining() <= 0:
            return "time budget of %s used up" % fmt_dur(st["budget_seconds"])
        if st.get("max_iterations") and st["iteration"] >= st["max_iterations"]:
            return "reached the limit of %d sessions" % st["max_iterations"]
        if st.get("max_cost_usd") and (st.get("cost_usd") or 0) >= st["max_cost_usd"]:
            return "cost limit of $%.2f reached" % st["max_cost_usd"]
        return None

    def loop(self):
        st = self.state
        spec = self.spec
        checks_ok = bool(st["checks"]) and all(c["passed"] for c in st["checks"])
        if st["iteration"] == 0 and checks_ok and not st["criteria"]:
            return "succeeded", "all checks already passed before any work was done"
        reverted = []
        while True:
            if self.stop_requested:
                return "stopped", "stopped by the user"
            reason = self.over_budget()
            if reason:
                return "out_of_budget", reason
            n = st["iteration"] + 1
            iter_dir = ROOT / "iterations" / ("%03d" % n)
            iter_dir.mkdir(parents=True, exist_ok=True)
            record = {"n": n, "started_at": iso(), "status": "running", "duration": None, "headline": "",
                      "checks": [], "files": 0, "insertions": 0, "deletions": 0, "commit": None,
                      "cost_usd": None, "agent_exit": None, "reverted": []}
            with self.lock:
                st["iteration"] = n
                st["iterations"].append(record)
            self.set(phase="working")
            self.log("=" * 30 + " session %d " % n + "=" * 30)
            self.log("Session %d started (%s left)" % (n, fmt_dur(self.remaining())), event=True)

            killed = oom_kills()
            res = self.run_agent_through_limits(
                lambda: self.build_prompt(n, iter_dir, reverted), iter_dir, spec.get("iteration_timeout", 2700), extra_env={
                "NIGHTSHIFT_MODE": "work", "NIGHTSHIFT_SESSION": str(n),
                "NIGHTSHIFT_SUMMARY_FILE": str(iter_dir / "summary.md")})
            record.update(agent_exit=res["exit_code"], cost_usd=res["cost"], timed_out=res["timed_out"])
            if self.stop_requested:
                record["status"] = "interrupted"

            reverted = self.enforce_protected()
            record["reverted"] = reverted
            headline = first_line(read_text(iter_dir / "summary.md")) or first_line(res["last_text"]) or "(no summary written)"
            summary_full = read_text(iter_dir / "summary.md").strip() or res["last_text"].strip()
            head, files, ins, dels, prev = self.commit("nightshift: session %d\n\n%s" % (n, summary_full[:2000]))
            record.update(headline=headline, summary=summary_full[:1500], commit=head[:12], files=files,
                          insertions=ins, deletions=dels)
            if prev and prev != head:
                (iter_dir / "diff.patch").write_text(tail(self.git("diff", prev, head)[1], 2000000), encoding="utf-8")
            st["diff"] = self.total_diff()
            st["idle_iterations"] = 0 if files else st.get("idle_iterations", 0) + 1

            # a session that dies immediately without doing anything is an agent problem (bad key,
            # rate limit, CLI missing), not a work problem: back off instead of burning sessions.
            agent_broken = res["exit_code"] not in (0, None) and not files and not res["timed_out"] and not self.stop_requested
            st["agent_failures"] = st.get("agent_failures", 0) + 1 if agent_broken else 0

            if not self.stop_requested:
                self.set(phase="verifying")
                checks = self.run_checks(iter_dir)
                record["checks"] = [{k: c[k] for k in ("name", "cmd", "passed", "exit_code", "duration")} for c in checks]
                st["checks"] = checks
                checks_ok = all(c["passed"] for c in checks)
                record["duration"] = round(now() - _parse_iso(record["started_at"]), 1)
                if record["status"] == "running":
                    record["status"] = "passed" if (checks_ok and checks) else "done"
                st["crashes"] = 0
                record["oom"] = oom_kills() > killed
                if record["oom"]:
                    self.log("The sandbox ran out of memory%s and processes were killed" % memory_limit(), event=True)
                self.log("Session %d finished: %s | %d files, +%d -%d | checks %d/%d" % (
                    n, headline[:100], files, ins, dels, sum(c["passed"] for c in checks), len(checks)), event=True)
                self.save()

                if self.blocked.exists() and read_text(self.blocked).strip():
                    return "blocked", first_line(read_text(self.blocked), 300)
                if checks_ok and not agent_broken:
                    if not st["criteria"]:
                        return "succeeded", "all checks pass"
                    # only spend a review when there is something new to review
                    if files or any(c["passed"] is None for c in st["criteria"]) or n == 1:
                        verdict = self.judge(iter_dir)
                        record["review"] = [dict(c) for c in st["criteria"]]
                        self.save()
                        if verdict:
                            return "succeeded", "all checks pass and the reviewer accepted every criterion"
            else:
                record["duration"] = round(now() - _parse_iso(record["started_at"]), 1)
                self.save()
                continue

            if res.get("limit"):
                return "out_of_budget", res["limit"]
            if res["error"] in LOGIN_ERRORS:  # retrying cannot help
                cloud = claude_payer(self.child_env())
                if cloud in CLOUD_LOGINS:  # a personal token is not the way out
                    return "failed", "the cloud account that pays for Claude refused the agent (%s; %s is set). Ask whoever set it up, then: %s" % (
                        first_line(res["last_text"], 150), cloud, "nightshift resume %s" % spec["id"])
                return "failed", "the agent's login was refused (%s). Run `nightshift login`, then: %s" % (
                    first_line(res["last_text"], 150), "nightshift resume %s -e CLAUDE_CODE_OAUTH_TOKEN" % spec["id"])
            if agent_broken:
                fails = st["agent_failures"]
                if fails >= spec.get("max_agent_failures", 6):
                    if record["oom"]:
                        return "failed", "the agent ran out of memory%s %d times in a row; give the sandbox more" % (memory_limit(), fails)
                    return "failed", "the agent failed to run %d times in a row (see the session log: %s)" % (
                        fails, tail(res["last_text"], 300).replace("\n", " "))
                wait = min(spec.get("retry_backoff", 60) * (2 ** (fails - 1)), 900)
                wait = 0 if record["oom"] else min(wait, max(0, self.remaining()))  # waiting does not free memory
                self.log("Agent exited with code %s without doing anything; waiting %s before retrying (%d/%d)" % (
                    res["exit_code"], fmt_dur(wait), fails, spec.get("max_agent_failures", 6)), event=True)
                self.set(phase="backing off")
                end = now() + wait
                while now() < end and not self.stop_requested:
                    time.sleep(1)
            elif st["idle_iterations"] >= spec.get("stall_limit", 3):
                return "stalled", "%d sessions in a row changed nothing" % st["idle_iterations"]

    def finalize(self, status, reason):
        st = self.state
        self.log("Shift ended: %s (%s)" % (status, reason), event=True)
        self.set(status="finishing", phase="writing report", reason=reason, final_status=status)
        try:
            st["diff"] = self.total_diff()
        except Exception:
            pass
        summary_file = ROOT / "SUMMARY.md"
        want_summary = (status not in ("stopped", "failed") and st["iteration"] > 0
                        and not self.spec.get("no_summary") and not self.stop_requested)
        if want_summary:
            if summary_file.exists():
                summary_file.unlink()
            prompt = SUMMARY_PROMPT.format(status=status.replace("_", " "), reason=reason, summary_file=summary_file,
                                           ws=WS, notes=self.notes, goal=self.spec["goal"].strip(),
                                           check_status=self.check_status_text(with_output=False))
            self.run_agent(prompt, ROOT / "iterations" / "final", self.spec.get("summary_timeout", 600), label="summary",
                           extra_env={"NIGHTSHIFT_MODE": "summary", "NIGHTSHIFT_SUMMARY_FILE": str(summary_file)})
            self.git("reset", "-q", "--hard", "HEAD")
        if status == "blocked":
            summary = "## The agent is blocked and needs you\n\n" + read_text(self.blocked)
            summary += "\n\n" + read_text(summary_file)
        else:
            summary = read_text(summary_file)
        if not summary.strip():
            summary = fallback_summary(st)
        with self.lock:
            st["status"] = status
            st["phase"] = "done"
            st["finished_at"] = iso()
            st["summary"] = summary[:20000]
        self.save()
        try:
            diffstat = self.git("diff", "--stat=120", st["base_sha"], "HEAD")[1]
            diff = self.git("diff", st["base_sha"], "HEAD")[1]
        except Exception:
            diffstat, diff = "", ""
        report = render_report(st, summary, diffstat, diff, read_text(self.notes))
        write_atomic(ROOT / "report.html", report)
        self.log("Report written to %s" % (ROOT / "report.html"))
        try:
            for line in notify(st, ROOT / "report.html"):
                self.log(line, event=True)
        except Exception as exc:  # never let a notification failure lose the run
            self.log("Notification failed: %r" % exc, event=True)
        self.save()

    def run(self):
        st = self.state
        resume = ROOT / "RESUME"
        if st["status"] in TERMINAL:
            if not resume.exists():
                return
            try:
                req = json.loads(resume.read_text() or "{}")
            except ValueError:
                req = {}
            resume.unlink()
            with self.lock:
                st["budget_seconds"] = st.get("spent_seconds", 0) + float(req.get("add_seconds", 3600))
                if st.get("max_iterations"):
                    st["max_iterations"] = st["iteration"] + int(req.get("add_iterations") or st["max_iterations"])
                if st.get("max_cost_usd"):
                    st["max_cost_usd"] = (st.get("cost_usd") or 0) + float(req.get("add_cost") or st["max_cost_usd"])
                st.update(status="running", finished_at=None, reason="", idle_iterations=0, agent_failures=0, crashes=0)
            for name in ("STOP", "BLOCKED.md"):
                if (ROOT / name).exists():
                    (ROOT / name).unlink()
            self.log("Resumed with %s more time" % fmt_dur(self.remaining()), event=True)
        else:
            left_cleanly = st.pop("left_cleanly", False)
            if resume.exists():  # resumed after a crash or reboot: the shift simply continues
                resume.unlink()
                st["crashes"] = 0
            elif self.restarted and not left_cleanly:
                st["crashes"] = st.get("crashes", 0) + 1
            if st["iterations"] and st["iterations"][-1].get("status") == "running":
                st["iterations"][-1]["status"] = "interrupted"
                self.log("Sandbox restarted; continuing after an interrupted session", event=True)
        if (ROOT / "STOP").exists():
            (ROOT / "STOP").unlink()
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        threading.Thread(target=self.heartbeat, daemon=True).start()
        try:
            if st.get("crashes", 0) >= MAX_CRASHES:  # end with a report instead of crashing all night
                raise SandboxKilled("the sandbox was killed %d times in a row, most likely because it ran out of memory%s"
                                    % (st["crashes"], memory_limit()))
            self.save()
            self.setup()
            status, reason = self.loop()
        except SandboxKilled as exc:
            status, reason = "failed", str(exc)
        except Exception as exc:
            import traceback
            self.raw_log(traceback.format_exc())
            status, reason = "failed", "internal error: %r" % exc
        if self.interrupted and status == "stopped" and not (ROOT / "STOP").exists():
            # The sandbox is being shut down without a stop request: the host reboots, or a cluster
            # takes the node away. The session's work is committed. Leave the shift unfinished and
            # exit non-zero, so that whatever restarts the sandbox continues it.
            self.log("Sandbox interrupted by the machine; the shift continues when the sandbox restarts", event=True)
            st["left_cleanly"] = True
            self.save()
            sys.exit(143)
        self.finalize(status, reason)


def _parse_iso(text):
    import calendar
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def fallback_summary(st):
    lines = ["## Outcome", "", "Status: **%s** (%s)." % (st["status"].replace("_", " "), st.get("reason", "")), "",
             "## Sessions", ""]
    for it in st["iterations"]:
        lines.append("- **Session %d**: %s" % (it["n"], it.get("headline") or ""))
    if not st["iterations"]:
        lines.append("- No sessions were run.")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# report
# ----------------------------------------------------------------------------

STATUS_LABEL = {
    "succeeded": ("Goal achieved", "ok"),
    "out_of_budget": ("Ran out of budget", "warn"),
    "stalled": ("Stalled", "warn"),
    "blocked": ("Blocked: needs you", "warn"),
    "stopped": ("Stopped", "muted"),
    "failed": ("Failed", "bad"),
}


def md_inline(text):
    text = html.escape(text, quote=False)
    codes = []

    def stash(m):
        codes.append(m.group(1))
        return "\x00%d\x00" % (len(codes) - 1)

    text = re.sub(r"`([^`]+)`", stash, text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*([^*\s][^*]*?)\*(?![\w*])", r"<em>\1</em>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', text)
    return re.sub(r"\x00(\d+)\x00", lambda m: "<code>%s</code>" % codes[int(m.group(1))], text)


def md_to_html(md):
    """A small, safe Markdown subset: headings, lists, code fences, tables, paragraphs."""
    out, para, lines, i = [], [], (md or "").splitlines(), 0
    list_tag = None

    def flush():
        if para:
            out.append("<p>%s</p>" % md_inline(" ".join(para)))
            del para[:]

    def close_list():
        nonlocal list_tag
        if list_tag:
            out.append("</%s>" % list_tag)
            list_tag = None

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush(); close_list()
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            out.append("<pre><code>%s</code></pre>" % html.escape("\n".join(block), quote=False))
        elif re.match(r"^#{1,6}\s", stripped):
            flush(); close_list()
            level = len(stripped) - len(stripped.lstrip("#"))
            out.append("<h%d>%s</h%d>" % (min(level + 1, 6), md_inline(stripped[level:].strip()), min(level + 1, 6)))
        elif stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\|?[\s:|-]+\|[\s:|-]*$", lines[i + 1].strip()):
            flush(); close_list()
            cells = lambda row: [c.strip() for c in row.strip().strip("|").split("|")]
            out.append("<table><thead><tr>%s</tr></thead><tbody>" % "".join("<th>%s</th>" % md_inline(c) for c in cells(line)))
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % md_inline(c) for c in cells(lines[i])))
                i += 1
            out.append("</tbody></table>")
            continue
        elif re.match(r"^([-*+]|\d+[.)])\s+", stripped):
            flush()
            tag = "ol" if stripped[0].isdigit() else "ul"
            if list_tag != tag:
                close_list()
                out.append("<%s>" % tag)
                list_tag = tag
            out.append("<li>%s</li>" % md_inline(re.sub(r"^([-*+]|\d+[.)])\s+", "", stripped)))
        elif not stripped:
            flush(); close_list()
        elif list_tag and line.startswith(("  ", "\t")):
            out[-1] = out[-1][:-5] + " " + md_inline(stripped) + "</li>"
        else:
            close_list()
            para.append(stripped)
        i += 1
    flush(); close_list()
    return "\n".join(out)


REPORT_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#1a1f2b;--muted:#667085;--line:#e4e7ec;--ok:#12805c;--okbg:#e3f6ee;
--bad:#c0362c;--badbg:#fdeceb;--warn:#a15c07;--warnbg:#fdf3dc;--mutedbg:#eef0f3;--accent:#4f46e5;--code:#f2f4f7}
@media(prefers-color-scheme:dark){:root{--bg:#0e1117;--card:#161b22;--text:#e6e9ef;--muted:#8b95a7;--line:#2a313c;
--ok:#3fcf8e;--okbg:#12281f;--bad:#ff7b72;--badbg:#2d1614;--warn:#f0b74a;--warnbg:#2c2210;--mutedbg:#222831;
--accent:#8b85ff;--code:#1f252e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
.wrap{max-width:920px;margin:0 auto;padding:32px 20px 80px}
.brand{color:var(--muted);font-size:13px;letter-spacing:.04em;text-transform:uppercase;margin-bottom:10px}
h1{font-size:26px;line-height:1.3;margin:10px 0 6px}h2{font-size:17px;margin:0 0 12px}h3{font-size:15px;margin:18px 0 6px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:16px 0}
.badge{display:inline-block;padding:3px 12px;border-radius:999px;font-weight:600;font-size:13px}
.ok{color:var(--ok);background:var(--okbg)}.bad{color:var(--bad);background:var(--badbg)}
.warn{color:var(--warn);background:var(--warnbg)}.muted{color:var(--muted);background:var(--mutedbg)}
.sub{color:var(--muted);font-size:14px}.goal{white-space:pre-wrap;font-size:16px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin:16px 0}
.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px}
.stat b{display:block;font-size:20px}.stat span{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
code{background:var(--code);padding:1px 5px;border-radius:5px;font:13px ui-monospace,SFMono-Regular,Menlo,monospace}
pre{background:var(--code);padding:12px 14px;border-radius:8px;overflow:auto;font:12.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
pre code{background:none;padding:0}
.pill{display:inline-block;min-width:44px;text-align:center;padding:1px 8px;border-radius:6px;font-size:12px;font-weight:700}
.tl{list-style:none;margin:0;padding:0}.tl li{display:grid;grid-template-columns:34px 1fr auto;gap:12px;padding:10px 0;border-bottom:1px solid var(--line)}
.tl li:last-child{border:0}.num{width:28px;height:28px;border-radius:50%;background:var(--mutedbg);color:var(--muted);
display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700}
.dots span{display:inline-block;width:10px;height:10px;border-radius:50%;margin-left:4px;background:var(--bad)}
.dots span.p{background:var(--ok)}.meta{color:var(--muted);font-size:12.5px}
details summary{cursor:pointer;color:var(--accent);font-weight:600}
.add{color:var(--ok)}.del{color:var(--bad)}.hunk{color:var(--accent)}
a{color:var(--accent)}footer{color:var(--muted);font-size:12.5px;text-align:center;margin-top:30px}
"""


def render_diff(diff, limit=400000):
    if not diff.strip():
        return "<p class='sub'>No changes.</p>"
    truncated = len(diff) > limit
    out = []
    for line in diff[:limit].splitlines():
        esc = html.escape(line, quote=False)
        if line.startswith("+") and not line.startswith("+++"):
            out.append('<span class="add">%s</span>' % esc)
        elif line.startswith("-") and not line.startswith("---"):
            out.append('<span class="del">%s</span>' % esc)
        elif line.startswith("@@"):
            out.append('<span class="hunk">%s</span>' % esc)
        else:
            out.append(esc)
    note = "<p class='sub'>Diff truncated. Pull the branch to see everything.</p>" if truncated else ""
    return "<pre>%s</pre>%s" % ("\n".join(out), note)


def render_report(st, summary_md, diffstat, diff, notes):
    e = lambda s: html.escape(str(s if s is not None else ""), quote=True)
    label, cls = STATUS_LABEL.get(st["status"], (st["status"], "muted"))
    checks, baseline = st.get("checks") or [], {c["cmd"]: c for c in st.get("baseline") or []}
    rows = []
    for c in checks:
        b = baseline.get(c["cmd"])
        before = "" if b is None else '<span class="pill %s">%s</span>' % (("ok", "PASS") if b["passed"] else ("bad", "FAIL"))
        after = '<span class="pill %s">%s</span>' % (("ok", "PASS") if c["passed"] else ("bad", "FAIL"))
        rows.append("<tr><td><code>%s</code></td><td>%s</td><td>%s</td></tr>" % (e(c["cmd"]), before, after))
    for c in st.get("criteria") or []:
        state = ("muted", "N/A") if c["passed"] is None else (("ok", "PASS") if c["passed"] else ("bad", "FAIL"))
        ev = "<div class='meta'>Reviewer: %s</div>" % e(c["evidence"]) if c.get("evidence") else ""
        rows.append("<tr><td>%s%s</td><td></td><td><span class='pill %s'>%s</span></td></tr>" % (e(c["text"]), ev, state[0], state[1]))
    criteria_html = ("<table><thead><tr><th>Criterion</th><th>Before</th><th>After</th></tr></thead><tbody>%s</tbody></table>"
                     % "".join(rows)) if rows else "<p class='sub'>No criteria were defined.</p>"
    timeline = []
    for it in st.get("iterations") or []:
        dots = "".join('<span class="%s" title="%s"></span>' % ("p" if c["passed"] else "", e(c["cmd"])) for c in it.get("checks") or [])
        meta = "%s &middot; %d files, +%d &minus;%d" % (fmt_dur(it.get("duration")), it.get("files", 0), it.get("insertions", 0), it.get("deletions", 0))
        if it.get("cost_usd"):
            meta += " &middot; $%.2f" % it["cost_usd"]
        if it.get("reverted"):
            meta += " &middot; restored %d protected file(s)" % len(it["reverted"])
        timeline.append('<li><div class="num">%d</div><div>%s<div class="meta">%s</div></div><div class="dots">%s</div></li>'
                        % (it["n"], e(it.get("summary") or it.get("headline") or ""), meta, dots))
    d = st.get("diff") or {}
    cost = "$%.2f" % st["cost_usd"] if st.get("cost_usd") else "n/a"
    passed = sum(1 for c in checks if c["passed"]) + sum(1 for c in st.get("criteria") or [] if c["passed"])
    total = len(checks) + len(st.get("criteria") or [])
    stats = [(fmt_dur(st.get("spent_seconds")), "Time worked"), (str(st.get("iteration", 0)), "Sessions"),
             ("%d / %d" % (passed, total), "Criteria met"), ("%d" % d.get("files", 0), "Files changed"),
             ("+%d &minus;%d" % (d.get("insertions", 0), d.get("deletions", 0)), "Lines"), (cost, "Agent cost")]
    branch = st.get("branch") or ""
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>nightshift report: %(title)s</title>
<style>%(css)s</style></head><body><div class="wrap">
<div class="brand">nightshift &middot; morning report &middot; %(id)s</div>
<span class="badge %(cls)s">%(label)s</span>
<h1 class="goal">%(goal)s</h1>
<div class="sub">%(reason)s &middot; ran on <b>%(machine)s</b> with <b>%(agent)s</b> &middot; %(started)s &rarr; %(finished)s (UTC)</div>
<div class="stats">%(stats)s</div>
<div class="card"><h2>Summary</h2>%(summary)s</div>
<div class="card"><h2>Definition of done</h2>%(criteria)s</div>
<div class="card"><h2>Timeline</h2><ul class="tl">%(timeline)s</ul></div>
<div class="card"><h2>Get the work</h2><p>The result is on branch <code>%(branch)s</code> inside the sandbox. From your repository run:</p>
<pre>nightshift pull %(id)s
git diff HEAD...%(branch)s</pre></div>
<div class="card"><h2>Changes</h2><pre>%(diffstat)s</pre><details><summary>Full diff</summary>%(diff)s</details></div>
<div class="card"><details><summary>Agent notes</summary>%(notes)s</details></div>
<footer>Generated by nightshift at %(now)s UTC</footer>
</div></body></html>""" % {
        "title": e(first_line(st["goal"], 80)), "css": REPORT_CSS, "id": e(st["id"]), "cls": cls, "label": e(label),
        "goal": e(st["goal"].strip()), "reason": e((st.get("reason") or "").capitalize()),
        "machine": e(st.get("machine") or "local"), "agent": e((st.get("agent") or {}).get("kind", "agent")),
        "started": e((st.get("started_at") or "").replace("T", " ").rstrip("Z")),
        "finished": e((st.get("finished_at") or "").replace("T", " ").rstrip("Z")),
        "stats": "".join('<div class="stat"><b>%s</b><span>%s</span></div>' % s for s in stats),
        "summary": md_to_html(summary_md), "criteria": criteria_html,
        "timeline": "".join(timeline) or "<li><div></div><div class='sub'>No sessions were run.</div><div></div></li>",
        "branch": e(branch), "diffstat": e(diffstat.rstrip() or "No changes."), "diff": render_diff(diff),
        "notes": md_to_html(notes) or "<p class='sub'>No notes.</p>", "now": iso().replace("T", " ").rstrip("Z"),
    }


# ----------------------------------------------------------------------------
# notifications
# ----------------------------------------------------------------------------

def http_post(url, data, headers, timeout=30):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def slack_payload(st):
    emoji = {"succeeded": ":white_check_mark:", "failed": ":x:", "blocked": ":raising_hand:",
             "stopped": ":octagonal_sign:"}.get(st["status"], ":warning:")
    label = STATUS_LABEL.get(st["status"], (st["status"], ""))[0]
    checks = st.get("checks") or []
    crit = st.get("criteria") or []
    lines = ["%s `%s`" % (":white_check_mark:" if c["passed"] else ":x:", c["cmd"][:150]) for c in checks]
    lines += ["%s %s" % (":white_check_mark:" if c["passed"] else (":x:" if c["passed"] is False else ":grey_question:"), c["text"][:150]) for c in crit]
    d = st.get("diff") or {}
    fields = ["*Time worked*\n%s" % fmt_dur(st.get("spent_seconds")), "*Sessions*\n%d" % st.get("iteration", 0),
              "*Changes*\n%d files, +%d -%d" % (d.get("files", 0), d.get("insertions", 0), d.get("deletions", 0)),
              "*Machine*\n%s" % (st.get("machine") or "local")]
    if st.get("cost_usd"):
        fields.append("*Agent cost*\n$%.2f" % st["cost_usd"])
    summary = (st.get("summary") or "").strip()
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": "nightshift: %s" % label, "emoji": True}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "%s *Goal:* %s\n_%s_" % (emoji, st["goal"].strip()[:600], (st.get("reason") or "")[:300])}},
        {"type": "section", "fields": [{"type": "mrkdwn", "text": f} for f in fields]},
    ]
    if lines:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Definition of done*\n" + "\n".join(lines)[:2800]}})
    if summary:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": tail(summary, 2500).replace("**", "*")}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "Full report: `nightshift report %s`  |  Get the code: `nightshift pull %s`" % (st["id"], st["id"])}]})
    return {"text": "nightshift: %s: %s" % (label, first_line(st["goal"], 120)), "blocks": blocks}


def notify(st, report_path):
    """Send the end-of-shift notifications. Returns log lines."""
    done = []
    payload = slack_payload(st)
    webhook = os.environ.get("NIGHTSHIFT_SLACK_WEBHOOK")
    token = os.environ.get("NIGHTSHIFT_SLACK_BOT_TOKEN")
    channel = os.environ.get("NIGHTSHIFT_SLACK_CHANNEL")
    api = os.environ.get("NIGHTSHIFT_SLACK_API", "https://slack.com/api").rstrip("/")
    if webhook:
        try:
            http_post(webhook, json.dumps(payload).encode(), {"Content-Type": "application/json"})
            done.append("Slack: message sent")
        except (urllib.error.URLError, OSError) as exc:
            done.append("Slack webhook failed: %s" % exc)
    if token and channel:
        auth = {"Authorization": "Bearer " + token}
        try:
            thread = None
            if not webhook:
                resp = json.loads(http_post(api + "/chat.postMessage", json.dumps(dict(payload, channel=channel)).encode(),
                                            dict(auth, **{"Content-Type": "application/json; charset=utf-8"})))
                if not resp.get("ok"):
                    raise OSError("chat.postMessage: %s" % resp.get("error"))
                thread, channel = resp.get("ts"), resp.get("channel", channel)
                done.append("Slack: message sent")
            body = Path(report_path).read_bytes()
            name = "nightshift-%s.html" % st["id"]
            from urllib.parse import urlencode
            resp = json.loads(http_post(api + "/files.getUploadURLExternal",
                                        urlencode({"filename": name, "length": len(body)}).encode(),
                                        dict(auth, **{"Content-Type": "application/x-www-form-urlencoded"})))
            if not resp.get("ok"):
                raise OSError("files.getUploadURLExternal: %s" % resp.get("error"))
            http_post(resp["upload_url"], body, {"Content-Type": "application/octet-stream"})
            complete = {"files": [{"id": resp["file_id"], "title": "nightshift report: " + first_line(st["goal"], 80)}],
                        "channel_id": channel}
            if thread:
                complete["thread_ts"] = thread
            resp = json.loads(http_post(api + "/files.completeUploadExternal", json.dumps(complete).encode(),
                                        dict(auth, **{"Content-Type": "application/json; charset=utf-8"})))
            if not resp.get("ok"):
                raise OSError("files.completeUploadExternal: %s" % resp.get("error"))
            done.append("Slack: report.html uploaded")
        except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
            done.append("Slack upload failed: %s" % exc)
    generic = os.environ.get("NIGHTSHIFT_WEBHOOK")
    if generic:
        try:
            body = {k: st.get(k) for k in ("id", "goal", "status", "reason", "machine", "branch", "iteration",
                                           "spent_seconds", "cost_usd", "checks", "criteria", "diff", "summary")}
            http_post(generic, json.dumps(body).encode(), {"Content-Type": "application/json"})
            done.append("Webhook: delivered")
        except (urllib.error.URLError, OSError) as exc:
            done.append("Webhook failed: %s" % exc)
    return done


def main():
    drop_privileges()
    Runner().run()


if __name__ == "__main__":
    main()
