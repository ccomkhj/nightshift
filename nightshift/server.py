"""The local dashboard: a tiny HTTP server that reads shift state from your machines.

It binds to 127.0.0.1, keeps no database, and holds no state of its own: every
view is derived from the run directories on your machines.
"""
import json
import re
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, core
from .core import NightshiftError

UI_FILE = core.PKG / "ui" / "index.html"
FILE_RE = re.compile(r"^(run\.log|notes\.md|setup\.log|SUMMARY\.md|BLOCKED\.md|inbox\.jsonl|"
                     r"iterations/(\d{3}|final)/(agent|judge|summary)\.(log|prompt\.md)|"
                     r"iterations/\d{3}/(checks\.log|diff\.patch|summary\.md|verdict\.json))$")
REPORT_POLICY = "sandbox; default-src 'none'; style-src 'unsafe-inline'"


class Cache:
    """Short-lived cache so that several browser tabs do not multiply SSH calls."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}

    def get(self, key, ttl, fn):
        with self.lock:
            hit = self.data.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
        value = fn()
        with self.lock:
            self.data[key] = (time.time(), value)
        return value

    def clear(self):
        with self.lock:
            self.data.clear()


CACHE = Cache()
JOBS = {}
RUN_MACHINE = {}


def summary(st):
    keys = ("id", "goal", "status", "phase", "machine", "iteration", "spent_seconds", "budget_seconds", "started_at",
            "finished_at", "created_at", "alive", "cost_usd", "reason")
    out = {k: st.get(k) for k in keys}
    items = [c["passed"] for c in st.get("checks") or []] + [c["passed"] for c in st.get("criteria") or []]
    out["passed"], out["total"] = sum(1 for p in items if p), len(items)
    return out


def api_runs():
    def load():
        runs, errors = core.list_runs()
        for r in runs:
            RUN_MACHINE[r["id"]] = r["machine"]
        cfg = core.load_config()
        machines = sorted(cfg["machines"]) + ["local"]
        return {"runs": [summary(r) for r in runs], "errors": errors, "machines": machines,
                "default_machine": cfg.get("default_machine") or machines[0], "version": __version__}
    return CACHE.get("runs", 2.5, load)


def machine_for(run_id):
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", run_id):
        raise NightshiftError("bad run id")
    if run_id not in RUN_MACHINE:
        api_runs()
    if run_id not in RUN_MACHINE:
        machine, _ = core.find_run(run_id)
        RUN_MACHINE[run_id] = machine.name
    return core.get_machine(RUN_MACHINE[run_id])


def api_run(run_id):
    return CACHE.get("run:" + run_id, 1.5, lambda: machine_for(run_id).get_state(run_id))


def start_job(payload):
    job = {"lines": [], "done": False, "error": None, "run_id": None}
    job_id = uuid.uuid4().hex[:8]
    JOBS[job_id] = job

    def work():
        try:
            machine = core.get_machine(payload.get("machine") or None)
            rec = core.launch(
                machine, payload.get("goal", ""), checks=[c for c in payload.get("checks", []) if c.strip()],
                criteria=[c for c in payload.get("criteria", []) if c.strip()], budget=payload.get("budget") or "8h",
                agent=payload.get("agent") or "claude", model=payload.get("model") or None,
                protect=[p for p in payload.get("protect", []) if p.strip()], setup=payload.get("setup") or None,
                repo_dir=payload.get("repo") or ".", no_repo=not payload.get("repo"),
                max_cost=payload.get("max_cost") or None, cpu=payload.get("cpu") or None,
                memory=payload.get("memory") or None, gpus=payload.get("gpus") or None,
                storage=payload.get("storage") or None, say=lambda m: job["lines"].append(m.strip()))
            job["run_id"] = rec["id"]
            CACHE.clear()
        except NightshiftError as exc:
            job["error"] = str(exc)
        except Exception as exc:  # surface anything to the browser instead of a dead spinner
            job["error"] = "%s: %s" % (type(exc).__name__, exc)
        job["done"] = True

    threading.Thread(target=work, daemon=True).start()
    return {"job": job_id}


class Handler(BaseHTTPRequestHandler):
    server_version = "nightshift/" + __version__
    allowed_hosts = ()

    def log_message(self, *args):
        pass

    def send(self, code, body, ctype="application/json", headers=()):
        if not isinstance(body, (bytes, bytearray)):
            body = (json.dumps(body) if ctype == "application/json" else str(body)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def guard(self):
        # refuse DNS-rebinding: only answer requests addressed to us by a name we expect
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in self.allowed_hosts:
            self.send(403, {"error": "forbidden host"})
            return False
        return True

    def do_GET(self):
        if not self.guard():
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        parts = [p for p in url.path.split("/") if p]
        try:
            if not parts:
                return self.send(200, UI_FILE.read_bytes(), "text/html")
            if parts[0] != "api":
                return self.send(404, {"error": "not found"})
            if parts[1:] == ["runs"]:
                return self.send(200, api_runs())
            if len(parts) == 3 and parts[1] == "jobs":
                return self.send(200, JOBS.get(parts[2]) or {"done": True, "error": "unknown job", "lines": []})
            if len(parts) >= 3 and parts[1] == "runs":
                rid = parts[2]
                if len(parts) == 3:
                    return self.send(200, api_run(rid))
                if parts[3] == "file":
                    rel = (q.get("path") or [""])[0]
                    if not FILE_RE.match(rel):
                        return self.send(400, {"error": "file not allowed"})
                    tail = int((q.get("tail") or ["300000"])[0])
                    text = CACHE.get("file:%s:%s:%d" % (rid, rel, tail), 1.5,
                                     lambda: machine_for(rid).read_file(rid, rel, tail_bytes=min(tail, 2000000)))
                    return self.send(200, text, "text/plain")
                if parts[3] == "report":
                    text = machine_for(rid).read_file(rid, "report.html")
                    if not text.strip():
                        return self.send(404, "<p style='font-family:sans-serif;padding:24px'>The report is written when the shift ends.</p>", "text/html")
                    return self.send(200, text, "text/html", [("Content-Security-Policy", REPORT_POLICY)])
            return self.send(404, {"error": "not found"})
        except NightshiftError as exc:
            return self.send(502, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self):
        if not self.guard():
            return
        # a custom header cannot be sent cross-site without a CORS preflight, which we never approve
        if self.headers.get("X-Nightshift") != "1":
            return self.send(403, {"error": "missing X-Nightshift header"})
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}") if length else {}
            if parts == ["api", "runs"]:
                return self.send(200, start_job(payload))
            if len(parts) == 4 and parts[:2] == ["api", "runs"]:
                rid, action = parts[2], parts[3]
                machine = machine_for(rid)
                if action == "stop":
                    machine.stop(rid)
                elif action == "tell":
                    if not (payload.get("text") or "").strip():
                        return self.send(400, {"error": "empty message"})
                    machine.tell(rid, payload["text"])
                elif action == "resume":
                    if (payload.get("text") or "").strip():
                        machine.tell(rid, payload["text"])
                    machine.resume(rid, payload.get("budget") or "2h")
                elif action == "remove":
                    core.remove(machine, rid)
                    RUN_MACHINE.pop(rid, None)
                else:
                    return self.send(404, {"error": "unknown action"})
                CACHE.clear()
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})
        except NightshiftError as exc:
            return self.send(502, {"error": str(exc)})
        except ValueError:
            return self.send(400, {"error": "bad request"})


def serve(port=7777, open_browser=True, host="127.0.0.1"):
    Handler.allowed_hosts = {"localhost", "127.0.0.1", "::1", host}
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        raise NightshiftError("Cannot listen on %s:%d (%s). Try --port." % (host, port, exc.strerror or exc))
    httpd.daemon_threads = True
    url = "http://%s:%d" % ("localhost" if host == "127.0.0.1" else host, port)
    print("nightshift dashboard: %s   (Ctrl+C to quit)" % url)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()
