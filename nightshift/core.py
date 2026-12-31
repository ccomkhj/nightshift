"""Everything the CLI and the dashboard do: machines, launching shifts, reading state.

A Machine is a place that can run sandboxes. Two backends implement it:

  DockerMachine (here)      an SSH destination or this computer. It needs nothing but
                            a login and Docker; all remote work is plain shell piped
                            through the user's own `ssh`.
  KubeMachine (kube.py)     a Kubernetes cluster, driven through the user's `kubectl`.
                            Every shift gets a pod sized for that shift.

Everything outside the Machine classes is backend-agnostic.
"""
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PKG = Path(__file__).resolve().parent
TERMINAL = ("succeeded", "out_of_budget", "stalled", "blocked", "stopped", "failed")
LOST = "the sandbox is not running (try `nightshift resume`)"

CLAUDE_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"  # the user's Claude subscription, see login.py
# Other ways to pay for Claude Code. They are never picked up from the shell, only from an explicit --env:
# Claude Code prefers them to the subscription, so an exported API key would silently be billed per use.
CLAUDE_CLOUDS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
CLAUDE_BILLED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") + CLAUDE_CLOUDS
# a person's or an account's own secret, unlike the switches to a cloud provider above
CLAUDE_SECRETS = (CLAUDE_TOKEN, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# credentials forwarded into the sandbox automatically when present locally
AGENT_ENV = {
    "claude": [CLAUDE_TOKEN, "ANTHROPIC_MODEL"],
    "codex": ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"],
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "custom": [],
}
AGENT_REQUIRED = {
    "claude": ([CLAUDE_TOKEN] + list(CLAUDE_BILLED),
               "Run `nightshift login` once to use your Claude subscription."),
    "codex": (["OPENAI_API_KEY", "CODEX_API_KEY"], "Set OPENAI_API_KEY."),
    "gemini": (["GEMINI_API_KEY", "GOOGLE_API_KEY"], "Set GEMINI_API_KEY."),
}


class NightshiftError(Exception):
    """An error with a message meant for the user."""


# ----------------------------------------------------------------------------
# local config
# ----------------------------------------------------------------------------

def home():
    p = Path(os.environ.get("NIGHTSHIFT_HOME") or (Path.home() / ".nightshift"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_config():
    path = home() / "config.json"
    cfg = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text())
        except ValueError:
            raise NightshiftError("%s is not valid JSON" % path)
    cfg.setdefault("machines", {})
    cfg.setdefault("default_machine", None)
    cfg.setdefault("slack", {})
    return cfg


def save_config(cfg):
    path = home() / "config.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


def env_file_values():
    """KEY=VALUE lines from ~/.nightshift/env: a place to keep agent credentials."""
    values = {}
    path = home() / "env"
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip().replace("export ", "")] = v.strip().strip('"').strip("'")
    return values


def save_env_value(name, value):
    """Set one line of ~/.nightshift/env, readable only by the user. Returns the path."""
    path = home() / "env"
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [l for l in lines if l.strip().replace("export ", "").split("=", 1)[0].strip() != name]
    tmp = path.with_suffix(".tmp")
    with open(os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write("\n".join(lines + ["%s=%s" % (name, value)]) + "\n")
    os.replace(str(tmp), str(path))
    return path


def registry_dir():
    p = home() / "runs"
    p.mkdir(exist_ok=True)
    return p


def registry_load(run_id):
    try:
        return json.loads((registry_dir() / (run_id + ".json")).read_text())
    except (OSError, ValueError):
        return None


def registry_all():
    out = {}
    for p in registry_dir().glob("*.json"):
        try:
            out[p.stem] = json.loads(p.read_text())
        except ValueError:
            continue
    return out


# ----------------------------------------------------------------------------
# sizes shared by every backend
# ----------------------------------------------------------------------------

SIZE_UNITS = {"k": 2 ** 10, "m": 2 ** 20, "g": 2 ** 30, "t": 2 ** 40}


def parse_size(text):
    """'64g', '64Gi', '512M', '1.5t' -> bytes. Units are binary, as in Docker and Kubernetes."""
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kmgt])(i?b?)$", str(text).strip().lower())
    if not m:
        raise NightshiftError("Cannot read size '%s'. Use forms like 64g, 512m or 1.5t." % text)
    return int(float(m.group(1)) * SIZE_UNITS[m.group(2)])


def fmt_size(nbytes):
    """Bytes -> a Kubernetes quantity that is also readable: '64Gi', '1536Mi'."""
    return "%dGi" % (nbytes >> 30) if nbytes % (1 << 30) == 0 else "%dMi" % max(1, nbytes >> 20)


def parse_cpu(text):
    """'16', '0.5' -> the same number as a canonical string."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        raise NightshiftError("Cannot read CPU count '%s'. Use a number like 16 or 0.5." % text)
    return "%g" % value


# ----------------------------------------------------------------------------
# machines
# ----------------------------------------------------------------------------

def run_argv(argv, stdin=None, timeout=180, text=True, where="the machine", cwd=None):
    """Run a command. `stdin` may be bytes or an open file. Returns (returncode, stdout, stderr)."""
    kwargs = {"cwd": cwd}
    if isinstance(stdin, (bytes, bytearray)):
        kwargs["input"] = bytes(stdin)
    else:
        kwargs["stdin"] = stdin if stdin is not None else subprocess.DEVNULL
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise NightshiftError("Timed out talking to %s" % where)
    except FileNotFoundError as exc:
        raise NightshiftError("Could not run %s: is it installed?" % exc.filename)
    out, err = proc.stdout, proc.stderr.decode("utf-8", "replace")
    return proc.returncode, (out.decode("utf-8", "replace") if text else out), err


# The fields of state.json that code outside the sandbox may use, with their types. The agent can write anything into
# that file, so a field that is not listed here does not get out of the sandbox, and one of the wrong type is None.
CHECK = {"name": str, "cmd": str, "passed": bool, "exit_code": float, "duration": float, "tail": str}
CRITERION = {"text": str, "passed": bool, "evidence": str}
STATE = {
    "goal": str, "status": str, "phase": str, "reason": str, "final_status": str, "branch": str, "summary": str,
    "agent": {"kind": str, "model": str, "cmd": str},
    "started_at": str, "updated_at": str, "finished_at": str, "base_sha": str, "head_sha": str,
    "budget_seconds": float, "spent_seconds": float, "cost_usd": float, "max_cost_usd": float,
    "iteration": float, "max_iterations": float,
    "diff": {"files": float, "insertions": float, "deletions": float},
    "checks": [CHECK], "baseline": [CHECK], "criteria": [CRITERION], "events": [{"at": str, "text": str}],
    "iterations": [{
        "n": float, "started_at": str, "status": str, "duration": float, "headline": str, "summary": str, "commit": str,
        "files": float, "insertions": float, "deletions": float, "cost_usd": float, "agent_exit": float,
        "timed_out": bool, "oom": bool, "reverted": [str], "checks": [CHECK], "review": [CRITERION]}],
}
# what a terminal obeys or what turns text around, except line breaks and tabs
CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def typed(value, shape):
    """What `shape` allows of a value from the sandbox, else None. An entry of a list always has all its fields."""
    if isinstance(shape, dict):
        return {k: typed(value[k], sh) for k, sh in shape.items() if k in value} if isinstance(value, dict) else None
    if isinstance(shape, list):
        items = [typed(v, shape[0]) for v in value] if isinstance(value, list) else []
        if isinstance(shape[0], dict):
            blank = {k: "" if sh is str else [] if isinstance(sh, list) else None for k, sh in shape[0].items()}
            return [{k: blank[k] if item.get(k) is None else item[k] for k in blank} for item in items if item is not None]
        return [item for item in items if item is not None]
    if shape is str:
        return CONTROL.sub("", value) if isinstance(value, str) else None
    if shape is float:   # or int; NaN and what is too large to calculate with are neither
        return value if type(value) in (int, float) and abs(value) < 1e15 else None
    return value if isinstance(value, shape) else None


def finish_state(raw, run_id, machine, alive, lost_reason=LOST, starting_ok=True):
    """The state of a shift, from the text of its state.json or from a dict. Every state goes through here: it keeps
    what STATE allows, fills in what only the machine knows, and marks a shift whose sandbox died as lost.
    `starting_ok` says that a shift without a sandbox may simply not have started yet."""
    if not isinstance(raw, dict):
        try:
            raw = json.loads(raw or "{}")
        except (ValueError, RecursionError):
            raw = {}
    st = typed(raw, STATE) or {}
    st["iterations"] = [it for it in st.get("iterations") or [] if it["n"] is not None]
    st["id"] = run_id
    st["status"] = st.get("status") or "starting"
    st["machine"] = machine
    st["owner"] = None   # a machine that several people use may know it
    st["alive"] = alive
    stale = st["status"] not in TERMINAL and st["status"] != "lost" and not alive
    if stale and (st["status"] != "starting" or not starting_ok):
        st["status"], st["reason"] = "lost", lost_reason
    return st


class Machine:
    """A place that can run sandboxes. This is the whole contract between nightshift and a backend.

    A backend implements the methods that raise NotImplementedError. `sh_argv` is the central
    one: it runs a shell script with the shift's run directory as working directory, wherever
    that directory lives. Reading files, messages, archives and logs are built on it here.
    """
    kind = None
    has_manifest = False

    def __init__(self, name):
        self.name = name
        self.env = {}   # variables every sandbox of this machine gets, unless the user sets them otherwise

    # ---- implemented by a backend -------------------------------------------

    def to_dict(self):
        """The machine's entry in config.json."""
        raise NotImplementedError

    def describe(self):
        """One line for `nightshift machine ls`."""
        raise NotImplementedError

    def check(self):
        """Probe the machine. Returns {"ok": can it run shifts, "status", "facts", "hint"}.
        Raises NightshiftError if it cannot be reached at all."""
        raise NotImplementedError

    def prepare(self, opts, say):
        """Called before a launch. Raises unless a shift with these options can start here.
        An option the backend cannot honour is an error, never ignored."""
        raise NotImplementedError

    def resolve_image(self, image, dockerfile, custom, say):
        """The image reference to run. `dockerfile` is the text to build from when `image`
        is not given; `custom` says that it comes from the user's repository."""
        raise NotImplementedError

    def start(self, run_id, upload, env, image, opts, say):
        """Create the sandbox, unpack the tar file `upload` into its run directory and start
        the runner there with `env`. On failure nothing is left behind."""
        raise NotImplementedError

    def manifest(self, run_id, upload, secret, image, opts):
        """The same as start(), as text for the user to submit. Only backends that have such a format do this.
        `secret` says where the sandbox finds its environment: {"name", "optional"}."""
        raise NotImplementedError

    def fetch_states(self, run_id=None):
        """{id: state} for one shift or all of them, each passed through finish_state()."""
        raise NotImplementedError

    def sh_argv(self, run_id, script, tty=False):
        """argv that runs `script` with the run directory as working directory."""
        raise NotImplementedError

    def shell_argv(self, run_id):
        """argv for an interactive shell in the workspace."""
        raise NotImplementedError

    def stop(self, run_id):
        """Stop the shift. The runner writes its report before the sandbox goes away."""
        raise NotImplementedError

    def resume(self, run_id, add="2h", opts=None):
        """Restart the sandbox of a stopped, finished or lost shift with `add` more time."""
        raise NotImplementedError

    def remove(self, run_id):
        """Delete the sandbox and the run directory."""
        raise NotImplementedError

    # ---- the same on every backend ------------------------------------------

    def reject(self, opts, *names):
        bad = [n for n in names if (opts or {}).get(n)]
        if bad:
            raise NightshiftError("%s cannot be used on '%s': it is a %s machine." % (
                ", ".join("--" + {"docker_args": "docker-arg"}.get(n, n.replace("_", "-")) for n in bad),
                self.name, self.kind))

    def sh(self, run_id, script, stdin=None, timeout=180, text=True):
        return run_argv(self.sh_argv(run_id, script), stdin, timeout, text, "machine '%s'" % self.name)

    def sh_must(self, run_id, script, what, **kw):
        rc, out, err = self.sh(run_id, script, **kw)
        if rc != 0:
            raise NightshiftError("%s failed on machine '%s':\n%s" % (what, self.name, err.strip()[-1500:]))
        return out

    def get_state(self, run_id):
        states = self.fetch_states(run_id)
        if run_id not in states:
            raise NightshiftError("Shift %s was not found on machine '%s'" % (run_id, self.name))
        return states[run_id]

    def read_file(self, run_id, rel, tail_bytes=None):
        """Read a file from the run directory (text). Returns '' if missing."""
        if ".." in Path(rel).parts or rel.startswith("/"):
            raise NightshiftError("bad path")
        path = shlex.quote(rel)
        cmd = ("tail -c %d %s" % (int(tail_bytes), path)) if tail_bytes else ("cat %s" % path)
        rc, out, _ = self.sh(run_id, "[ -f %s ] && %s" % (path, cmd), timeout=60)
        return out if rc == 0 else ""

    def tell(self, run_id, text):
        line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "text": text.strip()}) + "\n"
        self.sh_must(run_id, "cat >> inbox.jsonl", "Sending the message", stdin=line.encode())

    def export_bundle(self, run_id, rng):
        """A git bundle of `rng` from the workspace: (returncode, bytes, stderr)."""
        return self.sh(run_id, "git -c safe.directory=* -C workspace bundle create - %s" % shlex.quote(rng),
                       timeout=900, text=False)

    def pull_archive(self, run_id, dest):
        rc, data, err = self.sh(run_id, "tar -C workspace -czf - .", timeout=900, text=False)
        if rc != 0:
            raise NightshiftError("Could not archive the workspace: %s" % err.strip()[-500:])
        Path(dest).write_bytes(data)
        return len(data)

    def follow_logs(self, run_id):
        """Let the shift log flow to our terminal until the shift ends or we are interrupted. Returns the exit code."""
        st = self.get_state(run_id)
        if not st["alive"] and st["status"] != "starting":
            sys.stdout.write(self.read_file(run_id, "run.log", tail_bytes=20000))
            sys.stdout.flush()
            return 0
        try:
            proc = subprocess.run(self.sh_argv(run_id, FOLLOW_SCRIPT), stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except KeyboardInterrupt:
            return 130
        if proc.returncode != 0:
            if self.get_state(run_id)["status"] in TERMINAL:  # the sandbox went away under us because the shift ended
                return 0
            sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        return proc.returncode


# state.json is written with one space of indentation, so this matches the status of the shift, not of a session.
# RESUME exists until the runner has taken note of it: until then the status is that of the previous end.
FOLLOW_SCRIPT = r"""{ tail -n 200 -F run.log 2>/dev/null & t=$!
trap 'kill $t; exit 130' INT TERM
while kill -0 $t 2>/dev/null && { [ -f RESUME ] || ! grep -qE '^ "status": "(%s)"' state.json 2>/dev/null; }; do sleep 2; done
sleep 1; kill $t 2>/dev/null; true; }""" % "|".join(TERMINAL)

CHECK_SCRIPT = r"""
echo "os=$(uname -sm)"
echo "cpus=$( (nproc || sysctl -n hw.ncpu) 2>/dev/null)"
echo "mem_kb=$( (awk '/MemTotal/{print $2}' /proc/meminfo || echo $(( $(sysctl -n hw.memsize) / 1024 ))) 2>/dev/null)"
echo "disk_kb=$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2{print $4}')"
echo "gpu=$( (nvidia-smi --query-gpu=name --format=csv,noheader | head -1) 2>/dev/null)"
if docker info >/dev/null 2>&1; then echo "docker=docker"
elif sudo -n docker info >/dev/null 2>&1; then echo "docker=sudo docker"
elif command -v docker >/dev/null 2>&1; then echo "docker=denied"
else echo "docker=missing"; fi
echo "docker_version=$( (docker --version | sed 's/Docker version \([^,]*\).*/\1/') 2>/dev/null)"
"""

# tar stores a link as a link, so the state of a shift cannot be another file of the machine
LIST_SCRIPT = r"""
cd "$BASE" 2>/dev/null || exit 0
$DOCKER ps --filter label=nightshift.run --format 'alive {{.Label "nightshift.run"}}' 2>/dev/null
set --
for d in %s; do
  [ -f "${d}spec.json" ] || continue
  echo "run ${d%%/}"
  [ -e "${d}state.json" ] && set -- "$@" "${d}state.json"
done
echo "@@states"
[ $# = 0 ] || COPYFILE_DISABLE=1 tar -cf - "$@" 2>/dev/null || true
"""

# The agent can write to its run directory. The second mount makes `workspace` in it a mount point, which the
# agent cannot replace with a link that Docker would follow the next time it starts the sandbox.
MOUNTS = '-v "$RUN":/nightshift -v "$RUN/workspace":/nightshift/workspace -v "$RUN/workspace":/workspace'

START_SCRIPT = r"""set -e
RUN="$BASE/{id}"
if [ -e "$RUN" ]; then echo "run directory already exists" >&2; exit 1; fi
mkdir -p "$RUN/workspace"
tar -x -C "$RUN" -f -
( umask 077; mv "$RUN/.env.upload" "$BASE/{id}.env" )
RUN="$(cd "$RUN" && pwd)"
$DOCKER run -d --name nightshift-{id} --init --restart on-failure:3 --label nightshift.run={id} \
  --env-file "$BASE/{id}.env" {mounts} -w /workspace \
  {extra} {image} python3 /nightshift/runner.py >/dev/null
"""

# ${BASE:?} makes the shell stop instead of deleting from / if BASE were ever empty
REMOVE_SCRIPT = r"""$DOCKER rm -f nightshift-{id} >/dev/null 2>&1 || true
RUN="${{BASE:?}}/{id}"
if [ -d "$RUN" ]; then
  rm -rf "$RUN" 2>/dev/null || $DOCKER run --rm -v "$BASE":/b alpine rm -rf /b/{id} 2>/dev/null || sudo -n rm -rf "$RUN"
fi
rm -f "$RUN.env"
"""

# The agent can put links into the run directory. In a container of its own they lead nowhere on the machine.
IO_SCRIPT = r"""IMAGE=$($DOCKER inspect -f '{{{{.Image}}}}' nightshift-{id}) || exit 1
RUN="$BASE/{id}"
exec $DOCKER run --rm -i --init --network none --user "$(id -u):$(id -g)" {mounts} -w /nightshift \
  --entrypoint bash "$IMAGE" -c {script}"""


class DockerMachine(Machine):
    """An SSH destination, or this computer, with Docker. Anything in ~/.ssh/config
    (aliases, jump hosts, agents, keys) just works."""
    kind = "docker"

    def __init__(self, name, dest=None, port=None, identity=None, docker="docker", **_):
        Machine.__init__(self, name)
        self.dest = dest
        self.port = port
        self.identity = identity
        self.docker = docker or "docker"

    @property
    def is_local(self):
        return not self.dest

    @property
    def base(self):
        """Shell expression for the directory that holds run directories."""
        if self.is_local:
            return shlex.quote(str(home() / "sandboxes"))
        return '"$HOME/.nightshift/runs"'

    def to_dict(self):
        return {"dest": self.dest, "port": self.port, "identity": self.identity, "docker": self.docker}

    def describe(self):
        return "%s%s" % (self.dest or "this computer", "  -p %s" % self.port if self.port else "")

    def ssh_argv(self, tty=False):
        argv = ["ssh", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
                "-o", "StrictHostKeyChecking=accept-new"]
        if not tty:
            argv += ["-o", "BatchMode=yes"]
        cm = control_dir()
        if cm:  # share one SSH connection so that polling is fast
            argv += ["-o", "ControlMaster=auto", "-o", "ControlPath=%s/%%C" % cm, "-o", "ControlPersist=120"]
        if self.port:
            argv += ["-p", str(self.port)]
        if self.identity:
            argv += ["-i", os.path.expanduser(self.identity)]
        if tty:
            argv.append("-t")
        return argv + [self.dest]

    def argv(self, script, tty=False):
        script = "export DOCKER=%s BASE=%s\n%s" % (shlex.quote(self.docker), self.base, script)
        if self.is_local:
            return ["bash", "-c", script]
        return self.ssh_argv(tty) + ["bash -c " + shlex.quote(script)]

    def run(self, script, stdin=None, timeout=180, text=True):
        """Run a shell script on the machine. Inside the script $DOCKER and $BASE are set."""
        return run_argv(self.argv(script), stdin, timeout, text, "machine '%s'" % self.name)

    def must(self, script, what, **kw):
        rc, out, err = self.run(script, **kw)
        if rc != 0:
            detail = (err.strip() or (out.strip() if isinstance(out, str) else ""))[-1500:]
            if rc == 255 and not self.is_local:
                raise NightshiftError("Cannot reach machine '%s' over SSH (%s).\n%s" % (self.name, self.dest, detail))
            raise NightshiftError("%s failed on machine '%s':\n%s" % (what, self.name, detail))
        return out

    def stream(self, script, stdin=None):
        """Run a script and let its output flow to sys.stdout, wherever that points now. Returns the exit code."""
        kwargs = {"input": stdin} if isinstance(stdin, (bytes, bytearray)) else {"stdin": subprocess.DEVNULL}
        try:
            return subprocess.run(self.argv(script), stdout=sys.stdout, **kwargs).returncode
        except KeyboardInterrupt:
            return 130

    def install_docker(self):
        return self.stream("curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker \"$USER\" || true")

    # ---- the Machine contract -----------------------------------------------

    def check(self):
        out = self.must(CHECK_SCRIPT, "Machine check", timeout=60)
        info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        facts = [info.get("os", "?"), "%s CPUs" % (info.get("cpus") or "?"),
                 "%s GB RAM" % round(int(info.get("mem_kb") or 0) / 1048576, 1),
                 "%s GB free disk" % round(int(info.get("disk_kb") or 0) / 1048576, 1)]
        if info.get("gpu"):
            facts.append("GPU " + info["gpu"])
        docker = info.get("docker")
        res = {"ok": docker in ("docker", "sudo docker"), "facts": ", ".join(facts), "hint": ""}
        if res["ok"]:
            self.docker = docker
            res["status"] = "Docker %s%s" % (info.get("docker_version") or "ok", " (via sudo)" if docker != "docker" else "")
        elif docker == "denied":
            res["status"] = "Docker is installed, but this user may not use it"
            res["hint"] = "sudo usermod -aG docker $USER   (then log out and in again)"
        else:
            res["status"] = "Docker is not installed"
            res["hint"] = "nightshift machine setup %s" % self.name
        return res

    def prepare(self, opts, say):
        self.reject(opts, "storage", "pod_patch")
        info = self.check()
        if not info["ok"]:
            raise NightshiftError("%s on '%s'. Fix it with:\n\n    %s" % (info["status"], self.name, info["hint"]))
        say("Machine %s is ready (%s)" % (self.name, info["facts"]))

    def resolve_image(self, image, dockerfile, custom, say):
        if image:
            return image
        tag = "nightshift-sandbox:" + dockerfile_hash(dockerfile)
        rc, _, _ = self.run("$DOCKER image inspect %s >/dev/null 2>&1" % tag, timeout=60)
        if rc != 0:
            say("Building the sandbox image on %s (first time only, takes a few minutes)" % self.name)
            if self.stream("$DOCKER build -t %s - " % tag, stdin=dockerfile.encode()) != 0:
                raise NightshiftError("Building the sandbox image failed on machine '%s'" % self.name)
        return tag

    def start(self, run_id, upload, env, image, opts, say):
        with tarfile.open(str(upload), "a") as tar:  # the credentials travel with the upload, then move out of the run directory
            data = "".join("%s=%s\n" % kv for kv in sorted(env.items())).encode()
            ti = tarfile.TarInfo(".env.upload")
            ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
            tar.addfile(ti, io.BytesIO(data))
        extra = list(opts.get("docker_args") or [])
        if opts.get("cpu"):
            extra.append("--cpus=" + parse_cpu(opts["cpu"]))
        if opts.get("memory"):
            extra.append("--memory=%d" % parse_size(opts["memory"]))
        if opts.get("gpus"):
            extra += ["--gpus", str(opts["gpus"])]
        script = START_SCRIPT.format(id=run_id, mounts=MOUNTS, extra=" ".join(shlex.quote(a) for a in extra), image=shlex.quote(image))
        with open(str(upload), "rb") as fh:
            self.must(script, "Starting the sandbox", stdin=fh, timeout=1800)

    def fetch_states(self, run_id=None):
        pattern = shlex.quote(run_id) + "/" if run_id else "*/"
        rc, out, err = self.run(LIST_SCRIPT % pattern, timeout=45, text=False)
        if rc != 0:
            raise NightshiftError("Cannot reach machine '%s': %s" % (self.name, err.strip()[-300:]))
        head, _, archive = out.partition(b"@@states\n")
        words = [line.split(" ", 1) for line in head.decode().splitlines()]
        alive = {rid for word, rid in words if word == "alive"}
        states = {rid: "" for word, rid in words if word == "run"}
        if archive:
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                for member in tar:
                    if member.isreg():
                        states[member.name.split("/")[0]] = tar.extractfile(member).read()
        return {rid: finish_state(raw, rid, self.name, rid in alive) for rid, raw in states.items()}

    def sh_argv(self, run_id, script, tty=False):
        return self.argv(IO_SCRIPT.format(id=run_id, mounts=MOUNTS, script=shlex.quote(script)), tty)

    def shell_argv(self, run_id):
        return self.argv("$DOCKER exec -it -w /workspace nightshift-%s bash" % run_id, tty=True)

    def stop(self, run_id):
        self.sh_must(run_id, "touch STOP", "Stopping the shift")
        self.must("$DOCKER stop -t 90 nightshift-%s >/dev/null 2>&1 || true" % run_id, "Stopping the shift", timeout=150)

    def resume(self, run_id, add="2h", opts=None):
        self.reject(opts, "cpu", "memory", "gpus", "storage", "env")
        req = json.dumps({"add_seconds": parse_duration(add)})
        self.sh_must(run_id, "cat > RESUME && rm -f STOP", "Resuming the shift", stdin=req.encode())
        self.must("$DOCKER start nightshift-%s >/dev/null" % run_id, "Resuming the shift")

    def remove(self, run_id):
        self.must(REMOVE_SCRIPT.format(id=shlex.quote(run_id)), "Removing the shift", timeout=300)


def control_dir():
    """Directory for SSH connection-sharing sockets, or None if unavailable.
    Unix socket paths are limited to ~104 bytes, so long home directories fall back to /tmp."""
    if os.name == "nt":
        return None
    for cand in (home() / "cm", Path("/tmp") / ("nightshift-%d" % os.getuid())):
        if len(str(cand)) + 60 > 104:  # "/" + 40 char hash + ssh's temporary suffix
            continue
        try:
            cand.mkdir(mode=0o700, parents=True, exist_ok=True)
            if cand.stat().st_uid == os.getuid():
                return cand
        except OSError:
            continue
    return None


def machine_from_config(name, entry):
    if entry.get("kind") == "k8s":
        from .kube import KubeMachine
        return KubeMachine(name, **entry)
    return DockerMachine(name, **entry)


def get_machine(name=None, cfg=None):
    cfg = cfg or load_config()
    if name is None:
        name = cfg.get("default_machine")
        if name is None:
            if len(cfg["machines"]) == 1:
                name = next(iter(cfg["machines"]))
            elif not cfg["machines"]:
                raise NightshiftError(
                    "No machine registered yet. Add a machine you can already SSH into, or a Kubernetes cluster:\n\n"
                    "    nightshift machine add mybox ubuntu@ec2-12-34-56-78.compute.amazonaws.com\n"
                    "    nightshift cluster add mycluster --context my-kube-context\n"
                    "    nightshift cluster join FILE     (if your team has a file for its cluster)\n\n"
                    "or use --on local to run in Docker on this computer.")
            else:
                raise NightshiftError("Several machines are registered; pick one with --on NAME (%s)"
                                      % ", ".join(sorted(cfg["machines"])))
    if name == "local":
        return DockerMachine("local")
    if name not in cfg["machines"]:
        raise NightshiftError("Unknown machine '%s'. Registered: %s" % (name, ", ".join(sorted(cfg["machines"])) or "none"))
    return machine_from_config(name, cfg["machines"][name])


def all_machines(cfg=None):
    cfg = cfg or load_config()
    machines = [machine_from_config(n, m) for n, m in sorted(cfg["machines"].items())]
    if (home() / "sandboxes").exists() or not machines:
        machines.append(DockerMachine("local"))
    return machines


# ----------------------------------------------------------------------------
# launching a shift
# ----------------------------------------------------------------------------

def parse_duration(text):
    """'8h', '90m', '1h30m', '45s' -> seconds."""
    text = str(text).strip().lower()
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])", text)
    if not parts or "".join(a + b for a, b in parts) != text.replace(" ", ""):
        raise NightshiftError("Cannot read duration '%s'. Use forms like 8h, 90m or 1h30m." % text)
    return int(sum(float(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u] for n, u in parts))


def fmt_dur(seconds):
    seconds = int(max(0, seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh %02dm" % (h, m)
    if m:
        return "%dm %02ds" % (m, s)
    return "%ds" % s


def make_run_id(goal):
    """A readable id that is also a valid Docker name and Kubernetes label and object name."""
    words = re.findall(r"[a-z0-9]+", goal.lower())
    stop = {"the", "a", "an", "to", "of", "and", "in", "on", "for", "so", "that", "all", "is", "it", "with"}
    words = [w for w in words if w not in stop][:3] or ["shift"]
    return ("-".join(words)[:28].strip("-") + "-" + uuid.uuid4().hex[:4])


def git_out(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo)] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise NightshiftError("git %s failed: %s" % (" ".join(args), proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8", "replace").strip()


def find_repo(path):
    if not shutil.which("git"):
        return None
    proc = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL)
    if proc.returncode != 0:
        return None
    top = proc.stdout.decode().strip()
    has_commit = subprocess.run(["git", "-C", top, "rev-parse", "--verify", "-q", "HEAD"], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL).returncode == 0
    return Path(top) if has_commit else None


def pack_repo(repo, dest):
    """Bundle HEAD plus uncommitted changes to tracked files. Returns info dict."""
    head = git_out(repo, "rev-parse", "HEAD")
    snapshot = git_out(repo, "stash", "create") or head
    untracked = [l for l in git_out(repo, "ls-files", "--others", "--exclude-standard").splitlines() if l]
    ref = "refs/nightshift/base"
    git_out(repo, "update-ref", ref, snapshot)
    try:
        git_out(repo, "bundle", "create", str(dest), ref)
    finally:
        git_out(repo, "update-ref", "-d", ref, check=False)
    return {"head": head, "dirty": snapshot != head, "untracked": len(untracked), "size": os.path.getsize(str(dest))}


def read_env_flags(flags, saved):
    """--env NAME=VALUE, or NAME to take the value from the shell or ~/.nightshift/env."""
    env = {}
    for item in flags or []:
        name, eq, value = item.partition("=")
        if not eq:
            value = os.environ.get(name, saved.get(name))
        if value is None:
            raise NightshiftError("--env %s: that variable is not set in your shell" % name)
        env[name] = value
    if pays_for_claude(env):
        env.setdefault(CLAUDE_TOKEN, "")  # asked for by name, so it replaces the subscription
        if not any(env.get(k) for k in CLAUDE_CLOUDS):
            env.update(dict.fromkeys(CLAUDE_CLOUDS, ""))  # ... and a cloud account, which Claude Code would prefer to a key
    check_env(env)
    return env


def check_env(env):
    for k, v in env.items():
        if "\n" in v or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            raise NightshiftError("Environment variable %s cannot be passed to the sandbox (bad name or multi-line value)" % k)


def pays_for_claude(env):
    """Does this environment pay for Claude Code in another way than with the user's subscription?"""
    return any(env.get(k) for k in CLAUDE_BILLED)


def collect_env(agent_kind, extra, cfg, machine_env=None):
    """Environment for the sandbox. Later wins: the machine's variables, the user's notification settings, saved
    values, auto-forwarded agent credentials, --env flags. Where the machine pays for Claude, the user's own Claude credentials stay on
    this computer unless a flag names them."""
    env = dict(machine_env or {})
    slack = cfg.get("slack") or {}
    for cfg_key, env_key in (("webhook", "NIGHTSHIFT_SLACK_WEBHOOK"), ("bot_token", "NIGHTSHIFT_SLACK_BOT_TOKEN"),
                             ("channel", "NIGHTSHIFT_SLACK_CHANNEL"), (None, "NIGHTSHIFT_WEBHOOK"), (None, "NIGHTSHIFT_SLACK_API")):
        value = os.environ.get(env_key) or slack.get(cfg_key)
        if value:
            env[env_key] = value
    saved = env_file_values()
    own = dict(saved)
    for key in AGENT_ENV.get(agent_kind, []):
        if os.environ.get(key):
            own[key] = os.environ[key]
    if pays_for_claude(env):
        own = {k: v for k, v in own.items() if k not in CLAUDE_SECRETS}
    env.update(own)
    env.update(read_env_flags(extra, saved))
    check_env(env)
    required = AGENT_REQUIRED.get(agent_kind)
    if required and not any(env.get(k) for k in required[0]):
        raise NightshiftError("No credentials found for the '%s' agent. %s\n"
                              "%s is also read, as KEY=VALUE lines." % (agent_kind, required[1], home() / "env"))
    return env


def claude_login(env):
    """What pays for a Claude Code shift with this environment, in words."""
    if env.get(CLAUDE_TOKEN):
        return "your Claude subscription"
    return "%s (billed per use, not your subscription)" % next(k for k in CLAUDE_BILLED if env.get(k))


def dockerfile_hash(text):
    """The tag of a sandbox image: the same Dockerfile gives the same tag everywhere.
    .github/workflows/image.yml publishes the built-in image under this tag."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def launch(machine, goal, checks=(), criteria=(), budget="8h", max_iterations=None, max_cost=None, agent="claude",
           agent_cmd=None, model=None, image=None, setup=None, protect=(), env=(), docker_args=(), gpus=None,
           cpu=None, memory=None, storage=None, pod_patch=None,
           repo_dir=".", no_repo=False, iteration_timeout="45m", extra_spec=None, manifest_secret=None, say=print):
    """Start a shift. Returns the registry record.

    With `manifest_secret` nothing is started or contacted: the result is the text of a manifest that
    starts the shift when the user submits it, with the credentials in the cluster's Secret of that name."""
    cfg = load_config()
    goal = (goal or "").strip()
    if not goal:
        raise NightshiftError("A goal is required.")
    kind = "custom" if agent_cmd else agent
    if kind not in AGENT_ENV:
        raise NightshiftError("Unknown agent '%s'. Choose from: claude, codex, gemini, or use --agent-cmd." % agent)
    if manifest_secret and not machine.has_manifest:
        raise NightshiftError("--manifest needs a cluster: pass --on CLUSTER (see `nightshift cluster add`).")
    if manifest_secret and env:
        raise NightshiftError("A manifest contains no credentials or other variables: put them into the Secret %s." % manifest_secret)
    sandbox_env = {} if manifest_secret else collect_env(kind, env, cfg, machine.env)
    run_id = make_run_id(goal)
    opts = {k: v for k, v in (("cpu", cpu), ("memory", memory), ("gpus", gpus), ("storage", storage),
                              ("docker_args", list(docker_args or [])), ("pod_patch", pod_patch)) if v}
    if not manifest_secret:
        machine.prepare(opts, say)
        if kind == "claude":
            say("Claude Code uses %s" % claude_login(sandbox_env))

    repo = None if no_repo else find_repo(repo_dir)
    spec = {
        "id": run_id, "goal": goal, "machine": machine.name, "branch": "nightshift/" + run_id,
        "checks": [{"name": c, "cmd": c} for c in checks], "criteria": list(criteria), "protect": list(protect),
        "setup": setup, "budget_seconds": parse_duration(budget), "max_iterations": max_iterations,
        "max_cost_usd": max_cost, "iteration_timeout": parse_duration(iteration_timeout),
        "agent": {"kind": kind, "model": model, "cmd": agent_cmd},
    }
    spec.update(extra_spec or {})

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        pack = None
        if repo:
            pack = pack_repo(repo, tmp / "repo.bundle")
            note = " with your uncommitted changes" if pack["dirty"] else ""
            say("Packed %s @ %s%s (%.1f MB)" % (repo.name, pack["head"][:8], note, pack["size"] / 1e6))
            if pack["untracked"]:
                say("  note: %d untracked file(s) are not included; `git add` them if the agent needs them" % pack["untracked"])
        else:
            say("No git repository here: the agent starts from an empty workspace")

        custom = repo / ".nightshift" / "Dockerfile" if repo else None
        custom = custom if custom and custom.exists() else None
        tag = machine.resolve_image(image, (custom or PKG / "sandbox" / "Dockerfile").read_text(), bool(custom), say)
        say("Sandbox image ready (%s)" % tag)

        archive = tmp / "upload.tar"
        with tarfile.open(str(archive), "w") as tar:
            def add_bytes(name, data, mode=0o644):
                ti = tarfile.TarInfo(name)
                ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
                tar.addfile(ti, io.BytesIO(data))
            add_bytes("spec.json", json.dumps(spec, indent=1).encode())
            add_bytes("runner.py", (PKG / "sandbox" / "runner.py").read_bytes())
            if pack:
                tar.add(str(tmp / "repo.bundle"), arcname="repo.bundle")
        if manifest_secret:
            optional = kind == "custom" or (kind == "claude" and pays_for_claude(machine.env))
            return machine.manifest(run_id, archive, {"name": manifest_secret, "optional": optional}, tag, opts)
        machine.start(run_id, archive, sandbox_env, tag, opts, say)

    record = {"id": run_id, "machine": machine.name, "goal": goal, "created_at": time.time(), "image": tag,
              "repo": str(repo) if repo else None, "upstream_sha": pack["head"] if pack else None,
              "branch": spec["branch"]}
    (registry_dir() / (run_id + ".json")).write_text(json.dumps(record, indent=1))
    return record


# ----------------------------------------------------------------------------
# reading state
# ----------------------------------------------------------------------------

def list_runs(machine_name=None):
    """States from every machine (in parallel), newest first. Unreachable machines are reported."""
    cfg = load_config()
    machines = [get_machine(machine_name, cfg)] if machine_name else all_machines(cfg)
    reg = registry_all()
    runs, errors = [], {}

    def one(m):
        try:
            return m, m.fetch_states(), None
        except NightshiftError as exc:
            return m, {}, str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for m, states, err in pool.map(one, machines):
            if err:
                errors[m.name] = err
                for rid, rec in reg.items():
                    if rec.get("machine") == m.name:
                        runs.append({"id": rid, "goal": rec.get("goal", ""), "machine": m.name, "status": "unreachable",
                                     "started_at": None, "created_at": rec.get("created_at")})
            for rid, st in states.items():
                st["created_at"] = (reg.get(rid) or {}).get("created_at")
                if not st.get("goal"):
                    st["goal"] = (reg.get(rid) or {}).get("goal", "")
                runs.append(st)
    runs.sort(key=lambda r: (r.get("started_at") or "", r.get("created_at") or 0), reverse=True)
    return runs, errors


def find_run(prefix=None):
    """Resolve a (possibly abbreviated or omitted) run id to (machine, id)."""
    reg = registry_all()
    if prefix is None:
        if not reg:
            runs = list_runs()[0]  # submitted with kubectl, or by a teammate
            if runs:
                return get_machine(runs[0]["machine"]), runs[0]["id"]
            raise NightshiftError("No shifts yet. Start one with `nightshift run`.")
        rid = max(reg, key=lambda r: reg[r].get("created_at", 0))
        return get_machine(reg[rid]["machine"]), rid
    matches = [r for r in reg if r == prefix] or [r for r in reg if r.startswith(prefix)]
    if len(matches) == 1:
        return get_machine(reg[matches[0]]["machine"]), matches[0]
    if len(matches) > 1:
        raise NightshiftError("'%s' matches several shifts: %s" % (prefix, ", ".join(sorted(matches))))
    runs, _ = list_runs()  # maybe a teammate started it on a shared machine
    found = [r for r in runs if r["id"] == prefix] or [r for r in runs if r["id"].startswith(prefix)]
    if len(found) == 1:
        return get_machine(found[0]["machine"]), found[0]["id"]
    raise NightshiftError("No shift matches '%s'. See `nightshift ls`." % prefix)


# ----------------------------------------------------------------------------
# acting on a shift
# ----------------------------------------------------------------------------

def remove(machine, run_id):
    machine.remove(run_id)
    path = registry_dir() / (run_id + ".json")
    if path.exists():
        path.unlink()


def pull(machine, run_id, repo_dir="."):
    """Fetch the shift's branch into the local repository. Returns (branch, n_commits) or raises."""
    rec = registry_load(run_id) or {}
    machine.get_state(run_id)  # raises if the shift is gone
    branch = "nightshift/" + run_id
    repo = find_repo(repo_dir)
    if not repo:
        raise NightshiftError("Run this inside the git repository the shift was started from "
                              "(or use `nightshift pull %s --archive out.tar.gz`)." % run_id)
    base = rec.get("upstream_sha")
    if base and subprocess.run(["git", "-C", str(repo), "cat-file", "-e", base + "^{commit}"],
                               stderr=subprocess.DEVNULL).returncode != 0:
        base = None  # a different clone: fetch full history
    rng = "%s..%s" % (base, branch) if base else branch
    rc, data, err = machine.export_bundle(run_id, rng)
    if rc != 0:
        if "empty bundle" in err:
            return branch, 0
        raise NightshiftError("Could not export the branch from the sandbox:\n%s" % err.strip()[-800:])
    with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as fh:
        fh.write(data)
        bundle = fh.name
    try:
        current = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if current == branch:
            raise NightshiftError("Branch %s is checked out here; switch to another branch first." % branch)
        fetched = "refs/nightshift-pull/" + run_id     # what the last pull brought. Git would take refs/nightshift/ for the branch
        before = git_out(repo, "rev-parse", "-q", "--verify", fetched, check=False)
        git_out(repo, "fetch", "-q", "--no-tags", bundle, "+refs/heads/%s:%s" % (branch, fetched))
    finally:
        os.unlink(bundle)
    move_branch(repo, branch, fetched, before)
    count = git_out(repo, "rev-list", "--count", rng, check=False)
    return branch, int(count or 0)


def move_branch(repo, branch, fetched, before):
    """Bring a local branch to what was fetched, without losing a commit that the user made on it. `before` is what
    the last pull fetched: a branch that is still there is not the user's work, even if the agent rewrote its own."""
    ref = "refs/heads/" + branch
    old, new = (git_out(repo, "rev-parse", "-q", "--verify", r, check=False) for r in (ref, fetched))
    has = lambda tip, commit: git_out(repo, "merge-base", tip, commit, check=False) == commit
    if old and has(old, new):
        return      # nothing new, or the user has merged it already
    if old and old != before and not has(new, old):
        raise NightshiftError("Your local branch %s has commits that are not from the shift. Nothing was changed.\n"
                              "Merge the shift's work into it and try again:\n\n    git checkout %s && git merge %s && git checkout -"
                              % (branch, branch, fetched))
    git_out(repo, "update-ref", ref, new)


def knows_start(repo, start):
    """Whether a branch of this repository has the commit a shift started from. Local branches of shifts do not
    count: `pull` creates them for a shift of any project. The commit may hold the uncommitted changes that `run`
    sent, which no branch has: then its parent counts."""
    refs = [ref for commit in (start, start + "^")
            for ref in git_out(repo, "for-each-ref", "--format=%(refname)", "--contains", commit,
                               "refs/heads", "refs/remotes", check=False).splitlines()]
    return any(not ref.startswith("refs/heads/nightshift/") for ref in refs)


def open_pull_request(machine, run_id, st, repo_dir="."):
    """Push the branch that `pull` fetched to origin and open a draft pull request for it, with the user's own git
    and gh. A pull request that is already open gets the new commits instead. `st` is the state from before `pull`:
    a later one could describe commits that were not fetched.
    Returns (url, created). The url is None if the shift has not committed anything."""
    branch, repo = "nightshift/" + run_id, find_repo(repo_dir)
    ref = "refs/heads/" + branch
    if git_out(repo, "rev-parse", ref) == st.get("base_sha"):  # `pull` also counts the user's own uncommitted changes
        return None, False
    advice = "Try again with `nightshift pull %s --pr`." % run_id

    def must(what, argv, stdin=None):
        rc, out, err = run_argv(argv, stdin=stdin, timeout=900, where="GitHub", cwd=str(repo))
        if rc != 0:
            raise NightshiftError("%s failed: %s" % (what, err.strip()[-800:]))
        return out.strip()

    try:
        if "origin" not in git_out(repo, "remote").splitlines():
            raise NightshiftError("this repository has no remote called origin to push to.")
        start = (registry_load(run_id) or {}).get("upstream_sha") or st.get("base_sha")
        if not start or not knows_start(repo, start):  # pushing would publish the history of another project
            advice = "Run it inside the repository the shift was started from."
            raise NightshiftError("the shift started from a commit that is on no branch here, except on those of shifts. Nothing was pushed.")
        # gh goes first: without a login nothing is pushed
        found = json.loads(must("gh pr list", ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "url,isCrossRepository"]))
        found = [pr for pr in found if not pr["isCrossRepository"]]  # a fork may have a branch of the same name
        retry, advice = advice, "If origin has commits that you do not have, merge them into that branch first. " + advice
        must("git push", ["git", "push", "--no-follow-tags", "origin", "%s:%s" % (ref, ref)])
        advice = "It is also on origin already, without a pull request. " + retry
        if found:
            return found[0]["url"], False
        title, body = pull_request_text(run_id, dict(st, goal=(registry_load(run_id) or {}).get("goal") or st.get("goal")))
        return must("gh pr create", ["gh", "pr", "create", "--draft", "--head", branch, "--title=" + title, "--body-file", "-"],
                    stdin=body.encode("utf-8", "replace")), True
    except NightshiftError as exc:
        raise NightshiftError("Could not bring the shift to GitHub: %s\nIts work is safe in your local branch %s. %s"
                              % (exc, branch, advice))


def pull_request_text(run_id, st):
    """(title, body) of a pull request. The state comes from the sandbox, so its text must not notify anybody:
    a zero-width space after every @, also after one written as an HTML entity."""
    def text(value):
        return re.sub(r"(?i)@|&(?:#0*64(?!\d)|#x0*40(?![\da-f])|commat);?", "@\u200b", str(value or "").strip()[:20000])

    def line(value):
        return " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())

    goal = str(st.get("goal") or "").strip()
    title = line(re.sub(r"^#+\s+", "", goal.split("\n")[0])) or "nightshift " + run_id
    title = text(title if len(title) <= 70 else title[:69].rstrip() + "…")
    status = line(st["status"]).replace("_", " ")
    outcome = "Succeeded" if status == "succeeded" else "The shift has not succeeded: " + status
    done = ["- %s `` %s ``" % ("PASS" if c["passed"] else "FAIL", text(line(c["cmd"]))) for c in st.get("checks") or []]
    done += ["- %s: %s" % ("not judged" if c["passed"] is None else "PASS" if c["passed"] else "FAIL", text(line(c["text"])))
             for c in st.get("criteria") or []]
    return title, "\n\n".join([
        "An agent wrote this without supervision, with [nightshift](https://github.com/ccomkhj/nightshift).",
        "**%s.** %s" % (text(outcome), text(line(st.get("reason")))),
        "Shift `%s`. Full report: `nightshift report %s`" % (run_id, run_id),
        "## Goal", text(goal),
        "## Definition of done",
        *(["These are the last results. They can be older than the last commit."] if done and status != "succeeded" else []),
        "\n".join(done) or "Nothing was checked.",
        "## Summary of the agent", text(st.get("summary")) or "The agent has not written one."]) + "\n"


def fetch_report(machine, run_id):
    """Download report.html; returns the local path or None if not written yet."""
    text = machine.read_file(run_id, "report.html")
    if not text.strip():
        return None
    out = home() / "reports"
    out.mkdir(exist_ok=True)
    path = out / (run_id + ".html")
    path.write_text(text, encoding="utf-8")
    return path
