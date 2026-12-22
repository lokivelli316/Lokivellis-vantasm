#!/usr/bin/env python3
"""Vantasm Guardian: out-of-band debugging, self-repair and recovery.

Standard library only, on purpose. It runs under the system Python, outside the
Surgeon venv and app directory, so it still works when Surgeon, the venv, the
tunnel, the bridge or the remote AI is gone.

Truth rules
  * HTTP 200 proves nothing. Every endpoint must identify as ``forge-surgeon``.
  * OPERATIONAL means an authenticated MCP tool call returned evidence through
    the public tunnel. Anything less is reported as exactly what it is.
  * It never creates, rotates or prints a credential, never weakens auth, and
    only signals processes it can prove belong to Vantasm.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import hashlib
import html
import http.client
import json
import os
import random
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0.0"
RECIPE_VERSION = "1"
SERVICE = "forge-surgeon"

HOME = Path(os.environ.get("HOME", str(Path.home())))
H = Path(os.environ.get("FORGE_SURGEON_HOME", str(HOME / ".forge-surgeon"))).expanduser()
G = H / "guardian"
RT = H / "runtime"
LOGS = H / "logs"
APP = H / "app"
PREFIX = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
CONFIG = Path(os.environ.get("FORGE_SURGEON_CONFIG", str(H / "config.json"))).expanduser()

BRIDGE = os.environ.get("VANTASM_BRIDGE_URL", "https://vantasm-bridge.vercel.app").rstrip("/")
PAGES_REPO = os.environ.get("VANTASM_PAGES_REPO", "https://github.com/lokivelli316/EARLYWINE-PRESIDENTIAL-BLUEPRINT.git")
PUBLISH_DIR = Path(os.environ.get("VANTASM_PUBLISH_DIR", str(HOME / ".local/share/vantasm/pages-publisher"))).expanduser()
DISCOVERY_REL = "vantasm/endpoint.json"
CLOUDFLARED = os.environ.get("VANTASM_CLOUDFLARED_BIN", "cloudflared")
URL_RE = re.compile(os.environ.get("VANTASM_URL_REGEX", r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com"))

# 8765 belongs to Lokivelli Radar (runit restarts it). Surgeon is never *placed*
# on a reserved port; a Surgeon already proven there is left alone.
RESERVED = {8765: "Lokivelli Radar", 8766: "API Inserter", 8767: "ACATMO bridge", 8771: "registered elsewhere",
            8788: "LokivelliSpeech", 8790: "Dragon Ball", 8795: "Generator"}
if str(PREFIX / "bin") not in os.environ.get("PATH", ""):      # boot and job-scheduler start with a bare PATH
    os.environ["PATH"] = f"{os.environ.get('PATH', '/system/bin')}:{PREFIX / 'bin'}"
PORTS = [int(p) for p in os.environ.get("VANTASM_PORTS", "8773,8774,8775,8776,8777,8778,8779,8780").split(",")]
SCAN = sorted(set(range(8765, 8800)) | set(PORTS))

READY_WAIT = int(os.environ.get("VANTASM_READY_WAIT", "240"))
CACHE_WAIT = int(os.environ.get("VANTASM_CACHE_WAIT", "420"))
INTERVAL = int(os.environ.get("VANTASM_GUARD_INTERVAL", "30"))
FULL_EVERY = int(os.environ.get("VANTASM_FULL_INTERVAL", "300"))
BACKOFF = float(os.environ.get("VANTASM_BACKOFF_BASE", "5"))
REQUIRED = ["__init__.py", "server.py", "config.py", "auth.py", "core.py", "policy.py", "util.py"]
PASS, HOLD, FAIL, UNKNOWN = "PASS", "HOLD", "FAIL", "UNKNOWN"


# ------------------------------------------------------------------ utilities
def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(path: Path) -> str:
    d = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            d.update(b)
    return d.hexdigest()


def atomic(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read(path: Path, limit: int = 65536) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def tail(path: Path, n: int = 8000, since: int = 0) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(since, f.tell() - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def load_config() -> dict | None:
    try:
        d = json.loads(CONFIG.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("seats"), dict) else None
    except (OSError, ValueError):
        return None


PLACEHOLDER = {"", "REPLACE_ME", "GENERATE_AT_INSTALL", "None"}


def seats(cfg: dict | None = None) -> dict[str, str]:
    cfg = cfg if cfg is not None else load_config() or {}
    out = {}
    for name, row in cfg.get("seats", {}).items():
        tok = str((row or {}).get("credential") or "")
        if tok not in PLACEHOLDER:
            out[name] = tok
    return out


_known_secrets: set[str] = set()
_PATTERNS = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|vo1\.)[A-Za-z0-9._-]{8,}"), "[REDACTED]"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (re.compile(r'(?i)("?(?:credential|password|secret|token|api[_-]?key)"?\s*[:=]\s*"?)[^"\s,}]{6,}'), r"\1[REDACTED]"),
]


def scrub(text) -> str:
    s = str(text)
    _known_secrets.update(seats().values())
    for t in _known_secrets:
        s = s.replace(t, "[REDACTED]")
    for rx, rep in _PATTERNS:
        s = rx.sub(rep, s)
    return s


def say(msg: str) -> None:
    print(scrub(msg), flush=True)


def run(argv: list[str], timeout: int = 60, cwd=None, env=None) -> tuple[int, str]:
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    e.update(env or {})
    try:
        p = subprocess.run(argv, cwd=cwd, env=e, timeout=timeout, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except FileNotFoundError:
        return 127, f"{argv[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out after {timeout}s"
    except OSError as x:
        return 126, f"{argv[0]}: {x}"


# ------------------------------------------------------------------ processes
def cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return ""


def alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    with contextlib.suppress(OSError, IndexError):
        if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
            with contextlib.suppress(ChildProcessError, OSError):
                os.waitpid(pid, os.WNOHANG)
            return False
    return True


def pidfile(path: Path) -> int:
    t = read(path, 32)
    return int(t) if t.isdigit() else 0


def _belongs(pid: int) -> bool:
    """A Surgeon from another control root (tests, a second install) is not ours."""
    with contextlib.suppress(OSError):
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        for row in env:
            if row.startswith(b"FORGE_SURGEON_HOME="):
                return Path(row.split(b"=", 1)[1].decode()).resolve() == H.resolve()
        for row in env:
            if row.startswith(b"HOME="):
                return (Path(row.split(b"=", 1)[1].decode()) / ".forge-surgeon").resolve() == H.resolve()
    return False


def surgeon_pids() -> list[int]:
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and re.search(r"-m surgeon\.server(\s|$)", cmdline(int(d.name))) and _belongs(int(d.name)):
            if alive(int(d.name)):
                out.append(int(d.name))
    return sorted(out)


def stop_pid(pid: int, must_contain: str) -> bool:
    """Signal a process only while its command line still proves what it is."""
    if not alive(pid) or not re.search(must_contain, cmdline(pid)):
        return False
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        if not alive(pid):
            return True
        time.sleep(0.2)
    if re.search(must_contain, cmdline(pid)):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        time.sleep(0.3)
    return not alive(pid)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


# ------------------------------------------------------------------ HTTP / MCP
class Resp:
    def __init__(self, status=0, body=b"", headers=None, err="", detail=""):
        self.status, self.body, self.headers, self.err, self.detail = status, body, headers or {}, err, detail

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8", "replace"))
        except ValueError:
            return None

    def brief(self) -> str:
        return f"HTTP {self.status}" if self.status else f"{self.err}: {self.detail}"


def doh(host: str) -> str | None:
    """Ask Cloudflare/Google directly. Phone resolvers cache 'not found' for new tunnel names."""
    for ip, path in (("1.1.1.1", "/dns-query"), ("8.8.8.8", "/resolve")):
        try:
            c = http.client.HTTPSConnection(ip, 443, timeout=8, context=ssl.create_default_context())
            c.request("GET", f"{path}?name={urllib.parse.quote(host)}&type=A", headers={"Accept": "application/dns-json"})
            for a in json.loads(c.getresponse().read(65536)).get("Answer", []):
                if a.get("type") == 1:
                    return a["data"]
        except Exception:
            continue
    return None


class _Pinned(http.client.HTTPSConnection):
    """Connect to a resolved IP while still verifying TLS against the real hostname."""
    ip = ""

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self.ip, self.port), self.timeout), server_hostname=self.host)


def fetch(method: str, url: str, headers=None, body=None, timeout=15.0, limit=2_000_000) -> Resp:
    u = urllib.parse.urlsplit(url)
    host, path = u.hostname or "", (u.path or "/") + (f"?{u.query}" if u.query else "")
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    hd = {"User-Agent": f"vantasm-guardian/{VERSION}", "Connection": "close", **(headers or {})}
    pinned = None
    for attempt in (0, 1):
        conn = None
        try:
            if u.scheme == "https":
                ctx = ssl.create_default_context()
                conn = (_Pinned if pinned else http.client.HTTPSConnection)(host, u.port or 443, timeout=timeout, context=ctx)
                if pinned:
                    conn.ip = pinned
            else:
                conn = http.client.HTTPConnection(host, u.port or 80, timeout=timeout)
            conn.request(method, path, body=data, headers=hd)
            r = conn.getresponse()
            ctype = r.getheader("Content-Type") or ""
            if "text/event-stream" in ctype:
                buf, end = b"", time.time() + timeout
                while time.time() < end and len(buf) < limit:
                    line = r.readline()
                    buf += line
                    if not line or (line in (b"\n", b"\r\n") and re.search(rb'data:.*"id"', buf)):
                        break
            else:
                buf = r.read(limit)
            return Resp(r.status, buf, {k.lower(): v for k, v in r.getheaders()})
        except socket.gaierror as x:
            if attempt == 0 and u.scheme == "https":
                pinned = doh(host)
                if pinned:
                    continue
            return Resp(err="dns", detail=str(x))
        except ssl.SSLError as x:
            return Resp(err="tls", detail=str(x))
        except (TimeoutError, socket.timeout) as x:
            return Resp(err="timeout", detail=str(x) or "timed out")
        except ConnectionRefusedError as x:
            return Resp(err="refused", detail=str(x))
        except (OSError, http.client.HTTPException) as x:
            return Resp(err="net", detail=f"{type(x).__name__}: {x}")
        finally:
            if conn:
                conn.close()
    return Resp(err="dns", detail="unresolved")


def online() -> bool:
    if os.environ.get("VANTASM_ASSUME_ONLINE") in ("0", "1"):
        return os.environ["VANTASM_ASSUME_ONLINE"] == "1"
    for ip in ("1.1.1.1", "8.8.8.8"):
        with contextlib.suppress(OSError):
            socket.create_connection((ip, 443), 5).close()
            return True
    return False


def identity(base: str, timeout=3.0) -> tuple[str, Resp]:
    r = fetch("GET", base + "/healthz", timeout=timeout)
    d = r.json() if r.status == 200 else None
    return (str(d.get("service", "unidentified")) if isinstance(d, dict) else ""), r


MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "vantasm-guardian", "version": VERSION}}}


def _rpc(r: Resp):
    d = r.json()
    if d is None:
        for line in r.body.decode("utf-8", "replace").splitlines():
            if line.startswith("data:"):
                with contextlib.suppress(ValueError):
                    m = json.loads(line[5:])
                    if isinstance(m, dict) and "id" in m:
                        return m
    return d if isinstance(d, dict) else None


def mcp_accept(base: str, seat: str, token: str, timeout=20.0) -> dict:
    """Prove the whole MCP path: 401 without auth, then a real authenticated tool call."""
    url, out = base + "/mcp", {"seat": seat, "ok": False, "stage": "unauthenticated"}
    r = fetch("POST", url, MCP_HEADERS, INIT, timeout)
    out["http"] = r.status
    if r.status != 401:
        out["error"] = r.brief()
        out["cls"] = classify(r) if r.status != 200 else "AUTH_NOT_ENFORCED"
        return out
    hd = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}

    def step(stage, body, want=True):
        out["stage"] = stage
        x = fetch("POST", url, hd, body, timeout)
        out["http"] = x.status
        if not want:
            return x.status in (200, 202, 204)
        m = _rpc(x) if x.status == 200 else None
        if not m or "result" not in m:
            out["error"] = scrub(json.dumps((m or {}).get("error")) if m else x.brief())[:300]
            out["cls"] = "AUTH_REJECTED" if x.status in (401, 403) else classify(x) if x.status != 200 else "MCP_PROTOCOL"
            return None
        if x.headers.get("mcp-session-id"):
            hd["Mcp-Session-Id"] = x.headers["mcp-session-id"]
        return m["result"]

    init = step("initialize", INIT)
    if init is None:
        return out
    out["protocol"] = init.get("protocolVersion")
    hd["MCP-Protocol-Version"] = str(out["protocol"])
    step("initialized", {"jsonrpc": "2.0", "method": "notifications/initialized"}, want=False)
    tools = step("tools/list", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    if tools is None:
        return out
    names = sorted(t.get("name", "") for t in tools.get("tools", []))
    out["tools"] = len(names)
    if "forge_health" not in names:
        out.update(error="forge_health is not exposed", cls="MCP_CAPABILITY")
        return out
    call = step("tools/call forge_health", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                            "params": {"name": "forge_health", "arguments": {}}})
    if call is None:
        return out
    ev = call.get("structuredContent")
    if not isinstance(ev, dict):
        with contextlib.suppress(Exception):
            ev = json.loads(call["content"][0]["text"])
    ev = ev if isinstance(ev, dict) else {}
    ev = ev.get("result", ev) if isinstance(ev.get("result", ev), dict) else ev
    out["evidence"] = {k: ev.get(k) for k in ("status", "seat", "version") if k in ev}
    if call.get("isError") or ev.get("status") != "PASS" or ev.get("seat") != seat:
        out.update(error=f"tool returned {scrub(json.dumps(out['evidence']))}", cls="MCP_TOOL_FAILED")
        return out
    out.update(ok=True, stage="complete", at=now())
    return out


def classify(r: Resp) -> str:
    if not r.status:
        return {"dns": "DNS_FAILURE", "refused": "CONNECTION_REFUSED", "timeout": "TIMEOUT", "tls": "TLS_FAILURE"}.get(r.err, "NETWORK")
    if r.status == 530 or b"error code: 1033" in r.body[:4000]:
        return "TUNNEL_UNREGISTERED"
    return {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "ROUTE_MISSING", 429: "RATE_LIMITED", 500: "SERVER_ERROR",
            502: "BACKEND_UNREACHABLE", 503: "UNAVAILABLE", 504: "GATEWAY_TIMEOUT"}.get(r.status, f"HTTP_{r.status}")


# ------------------------------------------------------------------ source integrity
def bridge_integrity(path: Path) -> list[str]:
    """Catch the exact way bridge.js was destroyed: a base64 preview cut with the word
    'truncate...' was decoded and committed, leaving binary junk after byte 1500."""
    import base64
    problems = []
    try:
        raw = path.read_bytes()
    except OSError as x:
        return [f"unreadable: {x}"]
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as x:
        problems.append(f"invalid UTF-8 at byte {x.start} of {len(raw)}")
    # The bad tail was decoded with atob() and re-saved as UTF-8, so check both byte views.
    tails = [raw[-24:]]
    with contextlib.suppress(UnicodeError):
        tails.append(raw.decode("utf-8")[-24:].encode("latin-1"))
    if any("truncate" in base64.b64encode(t[i:]).decode().lower() for t in tails for i in range(len(t))):
        problems.append("ends in a decoded 'truncate' marker: a shortened base64 preview was saved as source")
    text = raw.decode("utf-8", "replace")
    if "module.exports" not in text and "export default" not in text:
        problems.append("no exported request handler: file is incomplete")
    if shutil.which("node"):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "bridge.cjs"
            p.write_bytes(raw)
            rc, out = run(["node", "--check", str(p)], 20)
            if rc:
                problems.append("node syntax check failed")
    return problems


def source_problems(app: Path) -> dict[str, str]:
    bad, pkg = {}, app / "surgeon"
    for name in REQUIRED:
        f = pkg / name
        if not f.is_file():
            bad[f"surgeon/{name}"] = "missing"
        elif name != "__init__.py" and f.stat().st_size == 0:
            bad[f"surgeon/{name}"] = "empty"
    for f in sorted(pkg.glob("*.py")) if pkg.is_dir() else []:
        rel = f"surgeon/{f.name}"
        try:
            tree = ast.parse(f.read_bytes(), str(f))
        except (SyntaxError, ValueError, OSError) as x:
            bad[rel] = f"syntax: {type(x).__name__}: {x}"[:200]
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.level == 1 and n.module:
                m = n.module.split(".")[0]
                if not (pkg / f"{m}.py").exists() and not (pkg / m).is_dir():
                    bad.setdefault(f"surgeon/{m}.py", f"missing (imported by {rel})")
    return bad


def manifest(app: Path) -> dict[str, str]:
    out = {}
    for f in sorted(app.rglob("*")):
        rel = f.relative_to(app).as_posix()
        if f.is_file() and not f.is_symlink() and "__pycache__" not in rel and not rel.startswith((".git/", "build/")):
            out[rel] = sha(f)
    return out


def tree_id(m: dict[str, str]) -> str:
    core = {k: v for k, v in m.items() if k.startswith("surgeon/")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


# ------------------------------------------------------------------ knowledge base
class KB:
    def __init__(self):
        G.mkdir(parents=True, exist_ok=True)
        os.chmod(G, 0o700)
        self.path = G / "incidents.sqlite3"
        try:
            self._open()
        except sqlite3.DatabaseError:
            # Failure inside the engine itself: keep the broken file, start clean, say so.
            with contextlib.suppress(Exception):
                self.db.close()
            keep = self.path.with_suffix(f".corrupt-{int(time.time())}")
            os.replace(self.path, keep)
            for s in ("-wal", "-shm"):
                with contextlib.suppress(OSError):
                    os.unlink(str(self.path) + s)
            self._open()
            self.incident("ENGINE_DB_CORRUPT", "guardian", f"unreadable database preserved as {keep.name}",
                          "guardian knowledge base was damaged", state="RESOLVED")

    def _open(self):
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY, signature TEXT, component TEXT, first_seen TEXT,
          last_seen TEXT, recurrence INTEGER DEFAULT 1, evidence TEXT, root_cause TEXT, state TEXT, needs_operator INTEGER DEFAULT 0,
          regression TEXT, resolved_by TEXT, resolved_at TEXT);
        CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, incident INTEGER, recipe TEXT, recipe_version TEXT,
          conditions TEXT, result TEXT, detail TEXT, cost_s REAL, at REAL, at_iso TEXT);
        CREATE TABLE IF NOT EXISTS receipts(id INTEGER PRIMARY KEY, kind TEXT, at TEXT, body TEXT);
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);""")
        if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("quick_check failed")
        os.chmod(self.path, 0o600)

    def get(self, k, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k, v):
        self.db.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, scrub(json.dumps(v))))

    def receipt(self, kind, body):
        self.db.execute("INSERT INTO receipts(kind,at,body) VALUES(?,?,?)", (kind, now(), scrub(json.dumps(body))))

    def incident(self, sig, component, evidence, cause, needs_operator=False, state="OPEN") -> int:
        ev, cause = scrub(evidence)[:4000], scrub(cause)[:600]
        r = self.db.execute("SELECT id,state FROM incidents WHERE signature=? ORDER BY id DESC LIMIT 1", (sig,)).fetchone()
        if r:
            self.db.execute("UPDATE incidents SET last_seen=?, recurrence=recurrence+?, evidence=?, root_cause=?, state=?, needs_operator=? WHERE id=?",
                            (now(), 0 if r["state"] in ("OPEN", "BLOCKED") else 1, ev, cause, state, int(needs_operator), r["id"]))
            return r["id"]
        return self.db.execute("INSERT INTO incidents(signature,component,first_seen,last_seen,evidence,root_cause,state,needs_operator,regression) VALUES(?,?,?,?,?,?,?,?,?)",
                               (sig, component, now(), now(), ev, cause, state, int(needs_operator), REGRESSION.get(sig, "CANDIDATE"))).lastrowid

    def resolve_absent(self, active: set[str]):
        for r in self.db.execute("SELECT id,signature FROM incidents WHERE state IN('OPEN','BLOCKED')").fetchall():
            if r["signature"] not in active:
                w = self.db.execute("SELECT recipe FROM attempts WHERE incident=? AND result='PASS' ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
                self.db.execute("UPDATE incidents SET state='RESOLVED', resolved_by=?, resolved_at=? WHERE id=?",
                                (w["recipe"] if w else "cleared without repair", now(), r["id"]))

    def attempt(self, inc, recipe, cond, result, detail, cost):
        self.db.execute("INSERT INTO attempts(incident,recipe,recipe_version,conditions,result,detail,cost_s,at,at_iso) VALUES(?,?,?,?,?,?,?,?,?)",
                        (inc, recipe, RECIPE_VERSION, cond, result, scrub(detail)[:2000], round(cost, 2), time.time(), now()))


# signature -> regression test that locks the fix in
REGRESSION = {
    "SURGEON_DOWN": "test_dead_backend", "WRONG_BACKEND": "test_radar_on_8765_is_never_accepted",
    "STALE_PID": "test_stale_pid", "SOURCE_DAMAGED": "test_truncated_source_restored", "CONFIG_DAMAGED": "test_config_restored_without_rotation",
    "TUNNEL_DOWN": "test_tunnel_interruption", "TUNNEL_WRONG_PORT": "test_radar_on_8765_is_never_accepted",
    "TUNNEL_NOT_READY": "test_slow_edge_is_not_recycled", "DISCOVERY_STALE": "test_stale_endpoint_republished",
    "BRIDGE_CACHE": "test_bridge_cache_waits", "OFFLINE": "test_offline_keeps_tunnel", "AUTH_REJECTED": "test_auth_failure_never_rotates",
    "SURGEON_HUNG": "test_hung_backend", "BRIDGE_SOURCE_CORRUPT": "test_both_corrupt_bridges_rejected",
    "ENGINE_DB_CORRUPT": "test_engine_db_corruption",
}

# recipe -> (max runs, window seconds)
BUDGET = {"start_surgeon": (6, 3600), "restart_surgeon": (4, 3600), "restore_source": (3, 3600), "restore_config": (2, 3600),
          "start_tunnel": (6, 3600), "publish": (8, 3600), "install_deps": (2, 21600), "free_space": (2, 21600),
          "repair_pid": (20, 3600), "retire_old_tunnel": (4, 3600), "retire_legacy_watchdog": (4, 3600)}


# ------------------------------------------------------------------ the engine
class Guardian:
    def __init__(self, quiet=False):
        for d in (G, RT, LOGS):
            d.mkdir(parents=True, exist_ok=True)
        self.kb, self.quiet = KB(), quiet
        self.layers: list[dict] = []
        self.findings: list[dict] = []
        self.port = 0
        self.log_path = G / "guardian.log"

    # -- small state helpers
    def mode(self) -> str:
        m = read(G / "mode", 32)
        return m if m in ("automatic", "manual", "diagnostic", "disabled") else "automatic"

    def log(self, msg):
        msg = scrub(msg)
        with contextlib.suppress(OSError):
            if self.log_path.exists() and self.log_path.stat().st_size > 2_000_000:
                os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(f"{now()} {msg}\n")
        if not self.quiet:
            print(f"  {msg}", flush=True)

    def layer(self, n, name, status, detail=""):
        self.layers.append({"n": n, "name": name, "status": status, "detail": scrub(detail)[:400]})

    def find(self, sig, component, evidence, cause, recipe=None, operator=False):
        self.findings.append({"sig": sig, "component": component, "evidence": scrub(evidence)[:3000], "cause": cause,
                              "recipe": recipe, "operator": operator})

    def python(self) -> str:
        p = H / "venv/bin/python"
        return str(p) if p.exists() else sys.executable

    def probe_seat(self) -> tuple[str, str] | None:
        s = seats()
        for want in ("auditor-seat", "builder-seat", "architect-seat"):
            if want in s:
                return want, s[want]
        return next(iter(s.items()), None)

    # -- discovery of the *real* Surgeon, by identity
    def locate(self) -> tuple[int, dict[int, str]]:
        cfg = load_config() or {}
        first = []
        for v in (read(RT / "port", 16), os.environ.get("FORGE_SURGEON_PORT", ""), str(cfg.get("server", {}).get("port", ""))):
            if v.isdigit() and int(v) not in first:
                first.append(int(v))
        seen = {}
        tok = self.probe_seat()
        for p in first + [x for x in SCAN if x not in first]:
            with socket.socket() as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", p)):
                    continue
            who, r = identity(f"http://127.0.0.1:{p}")
            seen[p] = who or r.brief()
            if who == SERVICE:
                # Must accept *this* install's credential, not merely be a Surgeon.
                if tok is None or mcp_accept(f"http://127.0.0.1:{p}", *tok, timeout=10)["ok"] or len(surgeon_pids()) == 1:
                    return p, seen
        return 0, seen

    def tunnel(self) -> dict:
        t = self.kb.get("tunnel", {})
        pid = int(t.get("pid") or 0)
        if pid and alive(pid) and re.search(r"tunnel", cmdline(pid)):
            t["alive"] = True
            return t
        return {**t, "alive": False}

    # -- diagnosis
    def check(self, full=True) -> str:
        self.layers, self.findings = [], []
        # 1 Android
        android = Path("/system/build.prop").exists() or "com.termux" in str(PREFIX) and PREFIX.exists()
        free = shutil.disk_usage(H).free
        d = f"{free // 1048576} MB free"
        if android:
            _, rel = run(["getprop", "ro.build.version.release"], 5)
            _, ph = run(["settings", "get", "global", "settings_enable_monitor_phantom_procs"], 5)
            d = f"Android {rel.strip()}; phantom-process monitor={ph.strip()[:12] or 'unknown'}; " + d
        floor = int(os.environ.get("VANTASM_MIN_FREE_MB", "100")) * 1048576
        self.layer(1, "Android environment", (PASS if free > floor else FAIL) if android else UNKNOWN, d if android else "not Android; " + d)
        if free <= floor:
            self.find("STORAGE_EXHAUSTED", "android", d, "Phone storage is full; writes fail and services die", "free_space")
        # 2 Termux
        self.layer(2, "Termux environment", PASS if (PREFIX / "bin").is_dir() else UNKNOWN, str(PREFIX))
        # 3 deps
        rc, out = run([self.python(), "-I", "-c", "import mcp,uvicorn,starlette;print('ok')"], 60)
        missing = [t for t in (CLOUDFLARED, "git") if not shutil.which(t)]
        self.layer(3, "Packages and dependencies", PASS if rc == 0 and not missing else FAIL,
                   "present" if rc == 0 and not missing else f"venv: {out.strip().splitlines()[-1:] or 'ok'}; missing tools: {missing}")
        if rc or missing:
            self.find("DEPENDENCY_MISSING", "termux", out[-1500:] + str(missing), "A required package is not importable or installed", "install_deps")
        # 4 source
        bad = source_problems(APP)
        man = manifest(APP) if APP.is_dir() else {}
        lkg = self.kb.get("lkg")
        drift = bool(lkg and not bad and tree_id(man) != lkg["tree"])
        self.layer(4, "Installed source integrity", FAIL if bad else PASS,
                   json.dumps(bad) if bad else f"tree {tree_id(man)}" + ("; differs from last known good" if drift else ""))
        if bad:
            self.find("SOURCE_DAMAGED", "surgeon-source", json.dumps(bad), "Installed Surgeon source is missing, truncated or not valid Python", "restore_source")
        br = APP / "integrations/vercel-oauth-bridge/api/bridge.js"
        if br.exists() and (bp := bridge_integrity(br)):
            self.kb.incident("BRIDGE_SOURCE_CORRUPT", "bridge-source", f"{sha(br)} {bp}",
                             "The stored copy of the Vercel bridge is damaged. The deployed bridge is separate and unaffected.", True, "KNOWN_DAMAGED")
        # 5 config
        cfg = load_config()
        have = seats(cfg) if cfg else {}
        self.layer(5, "Configuration integrity", PASS if have else FAIL, f"{len(have)} enrolled seats" if have else "config missing, invalid, or has no enrolled seat")
        if not have:
            self.find("CONFIG_DAMAGED", "config", f"{CONFIG} parse={'ok' if cfg else 'failed'}", "Surgeon configuration cannot be used", "restore_config")
        elif CONFIG.stat().st_mode & 0o077:
            os.chmod(CONFIG, 0o600)
        # 6/7/8 process, service, route
        self.port, seen = self.locate()
        pids, rec = surgeon_pids(), pidfile(RT / "server.pid")
        foreign = {p: w for p, w in seen.items() if w != SERVICE}
        if self.port:
            if rec not in pids and pids:
                self.find("STALE_PID", "supervision", f"recorded {rec}, actual {pids}", "PID record does not match the live Surgeon", "repair_pid")
            self.layer(6, "Process supervision", PASS if rec in pids else HOLD, f"Surgeon pid {pids}; recorded {rec}; supervisor {'running' if self.supervised() else 'not running'}")
            self.layer(7, "Local service identity", PASS, f"{SERVICE} proven on 127.0.0.1:{self.port}")
        else:
            self.layer(6, "Process supervision", FAIL, f"Surgeon pids {pids}; recorded {rec}")
            self.layer(7, "Local service identity", FAIL, f"no {SERVICE} on any port; others answering: {foreign}")
            if pids and time.time() - self.kb.get("surgeon_started", 0) > 45:
                self.find("SURGEON_HUNG", "surgeon", f"pids {pids} alive, nothing identifies as {SERVICE}", "Surgeon process is alive but not serving", "restart_surgeon")
            else:
                want = (cfg or {}).get("server", {}).get("port")
                if want in foreign:
                    self.find("WRONG_BACKEND", "surgeon", f"port {want} answers as {foreign[want]!r}; {tail(LOGS / 'server.log', 1200)}",
                              f"Surgeon cannot bind its port because {foreign[want]} owns {want}; that service answers health checks with 200 and /mcp with 404", "start_surgeon")
                else:
                    self.find("SURGEON_DOWN", "surgeon", tail(LOGS / "server.log", 1500), "Surgeon is not running", "start_surgeon")
        local = {"ok": False}
        if self.port and have:
            local = mcp_accept(f"http://127.0.0.1:{self.port}", *self.probe_seat())
        rank = {"unauthenticated": 0, "initialize": 1, "initialized": 2, "tools/list": 2, "tools/call forge_health": 3, "complete": 4}[local.get("stage", "unauthenticated")]
        self.layer(8, "Backend /mcp route", PASS if rank >= 1 else FAIL, "rejects missing auth with 401" if rank else local.get("error", "no backend"))
        self.layer(9, "MCP initialization", PASS if rank >= 2 else FAIL, str(local.get("protocol") or local.get("error", "")))
        self.layer(10, "MCP capability discovery", PASS if rank >= 3 else FAIL, f"{local.get('tools', 0)} tools")
        if self.port and not local["ok"]:
            cls = local.get("cls", "MCP_PROTOCOL")
            if cls == "AUTH_REJECTED":
                if int(CONFIG.stat().st_mtime) > self.kb.get("surgeon_started", 0) and pids:
                    self.find("AUTH_STALE_PROCESS", "auth", str(local), "Config changed after Surgeon started; it still holds the old seat list", "restart_surgeon")
                else:
                    self.find("AUTH_REJECTED", "auth", str(local), "Surgeon rejects the enrolled seat credential. Credentials are never regenerated automatically.", None, True)
            else:
                self.find("LOCAL_MCP_FAILED", "surgeon", json.dumps(local), f"Local MCP failed at {local.get('stage')}", "restart_surgeon")
        # 11/12 tunnel
        t = self.tunnel()
        net = online()
        public = {"ok": False}
        if t["alive"] and t.get("url") and self.port and t.get("port") == self.port:
            who, r = identity(t["url"], 15)
            self.layer(11, "Cloudflare tunnel", PASS, f"pid {t['pid']} {t['url']} -> {self.port}")
            if who == SERVICE:
                self.layer(12, "Public tunnel readiness", PASS, "public health identifies forge-surgeon")
                public = mcp_accept(t["url"], *self.probe_seat()) if have else public
                self.kb.put("tunnel_fail", 0)
            else:
                age = time.time() - t.get("started", 0)
                cls = classify(r) if r.status != 200 else f"answered as {who}"
                self.layer(12, "Public tunnel readiness", HOLD if age < READY_WAIT else FAIL, f"{r.brief()} ({cls}); tunnel age {int(age)}s")
                if not net:
                    self.find("OFFLINE", "network", r.brief(), "The phone has no internet right now. The tunnel is kept and reconnects by itself.")
                elif age < READY_WAIT:
                    self.find("TUNNEL_NOT_READY", "tunnel", r.brief(), "New tunnel name is still spreading through DNS and the Cloudflare edge", "wait_ready")
                else:
                    n = self.kb.get("tunnel_fail", 0) + 1
                    self.kb.put("tunnel_fail", n)
                    self.find("TUNNEL_DOWN", "tunnel", f"{r.brief()} x{n}\n{tail(LOGS / 'cloudflared-guardian.log', 1500)}",
                              f"Tunnel stopped carrying traffic ({cls})", "start_tunnel" if n >= 3 else "wait_ready")
        else:
            why = "no internet" if not net else "not running" if not t["alive"] else f"points at {t.get('port')}, Surgeon is on {self.port}"
            self.layer(11, "Cloudflare tunnel", FAIL, why)
            self.layer(12, "Public tunnel readiness", FAIL, "no usable tunnel")
            if not net:
                self.find("OFFLINE", "network", "1.1.1.1 and 8.8.8.8 unreachable", "The phone has no internet right now")
            elif self.port and local["ok"]:
                self.find("TUNNEL_WRONG_PORT" if t["alive"] else "TUNNEL_DOWN", "tunnel", why, f"Tunnel {why}", "start_tunnel")
        # 13/14 discovery
        rec_, bridge_ok = None, False
        if public["ok"]:
            rec_ = self.remote_record() if full or self.kb.get("published") != t["url"] else {"base_url": t["url"]}
            fresh = bool(rec_ and rec_.get("base_url") == t["url"])
            self.layer(13, "Endpoint publication", PASS if fresh else FAIL, f"GitHub says {(rec_ or {}).get('base_url', 'unreadable')}")
            self.layer(14, "Discovery freshness", PASS if fresh else FAIL, str((rec_ or {}).get("updated_at", "")))
            if not fresh:
                self.find("DISCOVERY_STALE", "github", json.dumps(rec_), "GitHub discovery record does not name the live tunnel", "publish")
            # 15/16/17 bridge
            if fresh and full:
                h = fetch("GET", BRIDGE + "/healthz", timeout=25)
                m = fetch("POST", BRIDGE + "/mcp", MCP_HEADERS, INIT, 25)
                meta = fetch("GET", BRIDGE + "/.well-known/oauth-protected-resource", timeout=20)
                as_ = fetch("GET", BRIDGE + "/.well-known/oauth-authorization-server", timeout=20)
                route = h.status == 200 and m.status == 401
                oauth = meta.status == 200 and as_.status == 200 and isinstance(as_.json(), dict)
                bridge_ok = route and oauth
                self.layer(15, "Stable Vercel routing", PASS if route else HOLD, f"/healthz {h.brief()}, unauthenticated /mcp {m.brief()}")
                self.layer(16, "OAuth metadata", PASS if oauth else HOLD, f"resource {meta.brief()}, server {as_.brief()}")
                if not route:
                    age = time.time() - self.kb.get("published_at", 0)
                    if not h.status and h.err in ("dns", "timeout", "net", "refused"):
                        self.find("BRIDGE_UNREACHABLE", "vercel", h.brief(), "The phone cannot reach the bridge", "wait_cache")
                    elif age < CACHE_WAIT:
                        self.find("BRIDGE_CACHE", "vercel", f"{h.brief()} / {m.brief()}", "The bridge still holds the previous tunnel address; GitHub caches it for up to five minutes", "wait_cache")
                    else:
                        self.find("BRIDGE_ROUTING", "vercel", f"{h.brief()} / {m.brief()}", "Phone, tunnel and discovery are proven good; the deployed bridge is not forwarding. Needs the Vercel account.", None, True)
                self.kb.put("bridge", {"ok": bridge_ok, "at": now()})
            else:
                b = self.kb.get("bridge", {})
                bridge_ok = bool(b.get("ok"))
                for n, name in ((15, "Stable Vercel routing"), (16, "OAuth metadata")):
                    self.layer(n, name, UNKNOWN if not b else PASS if bridge_ok else HOLD, f"last checked {b.get('at', 'never')}")
        else:
            for n, name in ((13, "Endpoint publication"), (14, "Discovery freshness"), (15, "Stable Vercel routing"), (16, "OAuth metadata")):
                self.layer(n, name, UNKNOWN, "waits for a proven public endpoint")
        if self.port and t["alive"] and not public["ok"] and local["ok"] and any(x["n"] == 12 and x["status"] == PASS for x in self.layers):
            self.find("PUBLIC_MCP_FAILED", "tunnel", json.dumps(public), f"MCP works locally but fails through the tunnel at {public.get('stage')}", "start_tunnel")
        # 17..22 acceptance
        ok = public["ok"]
        self.layer(17, "Authentication", PASS if ok else FAIL, f"seat {public.get('seat')} accepted, missing credential rejected" if ok else str(public.get("error", local.get("error", "not reached"))))
        self.layer(18, "Authenticated tool discovery", PASS if ok else FAIL, f"{public.get('tools', 0)} tools through the public tunnel")
        self.layer(19, "Authenticated tool execution", PASS if ok else FAIL, "forge_health executed" if ok else "not executed")
        self.layer(20, "Returned execution evidence", PASS if ok else FAIL, json.dumps(public.get("evidence", {})))
        since = self.kb.get("ok_since") if ok else None
        if ok and not since:
            since = time.time()
        self.kb.put("ok_since", since)
        self.layer(21, "Persistent connectivity", PASS if ok and self.supervised() and time.time() - since > 600 else HOLD,
                   f"continuous for {int(time.time() - since)}s; supervisor {'running' if self.supervised() else 'not running'}" if ok else "not connected")
        rec22 = self.kb.db.execute("SELECT resolved_at,signature,resolved_by FROM incidents WHERE state='RESOLVED' AND resolved_by NOT LIKE 'cleared%' ORDER BY resolved_at DESC LIMIT 1").fetchone()
        self.layer(22, "Recovery after failure", PASS if rec22 else UNKNOWN, f"{rec22['signature']} fixed by {rec22['resolved_by']} at {rec22['resolved_at']}" if rec22 else "no recovery recorded yet")
        # housekeeping findings
        for name in ("cloudflared-quick.pid",):
            old = pidfile(RT / name)
            if old and old != int(t.get("pid") or 0) and alive(old) and "cloudflared" in cmdline(old) and public["ok"] and bridge_ok:
                self.find("OLD_TUNNEL", "tunnel", cmdline(old), "Vantasm's previous tunnel is still pointing at the wrong service", "retire_old_tunnel")
        wd = pidfile(RT / "watchdog.pid")
        if wd and alive(wd) and re.search(r"vantasm.*\bwatch\b", cmdline(wd)) and "guardian" not in cmdline(wd):
            self.find("LEGACY_WATCHDOG", "supervision", cmdline(wd), "The older watchdog would fight this one over the tunnel", "retire_legacy_watchdog")
        state = "OPERATIONAL" if ok and bridge_ok else "CONNECTED_TUNNEL_ONLY" if ok else "LOCAL_ONLY" if local["ok"] else "DOWN"
        if ok:
            self.kb.put("last_ok", {"at": public["at"], "url": t["url"], "port": self.port, "tools": public["tools"], "evidence": public["evidence"]})
            if not drift or not lkg:
                self.snapshot(man)
            elif time.time() - since > 600:
                self.snapshot(man)
        sigs = {f["sig"] for f in self.findings}
        self.kb.resolve_absent(sigs)
        for f in self.findings:
            f["id"] = self.kb.incident(f["sig"], f["component"], f["evidence"], f["cause"], f["operator"])
        self.state = state
        self.write_state(state)
        return state

    def write_state(self, state):
        atomic(G / "state.json", json.dumps({
            "service": "vantasm-guardian", "version": VERSION, "state": state, "mode": self.mode(), "checked_at": now(),
            "port": self.port, "tunnel": {k: v for k, v in self.tunnel().items() if k in ("url", "port", "pid", "alive")},
            "layers": self.layers, "findings": [{k: f[k] for k in ("sig", "component", "cause", "recipe", "operator")} for f in self.findings],
            "last_ok": self.kb.get("last_ok"), "last_known_good": self.kb.get("lkg"), "supervised": self.supervised()}, indent=2) + "\n")

    def supervised(self) -> bool:
        try:
            with open(G / "watch.lock", "a+") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
                return False
        except OSError:
            return True

    # -- last known good
    def snapshot(self, man=None):
        man = man or manifest(APP)
        tid = tree_id(man)
        cur = self.kb.get("lkg")
        if source_problems(APP) or (cur and cur["tree"] == tid and (G / "lkg" / cur["tree"] / "app").is_dir()):
            return
        dst, tmp = G / "lkg" / tid, G / "lkg" / f".{tid}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(APP, tmp / "app", ignore=shutil.ignore_patterns("__pycache__", ".git", "node_modules", "build"), symlinks=True)
        copied = manifest(tmp / "app")
        if tree_id(copied) != tid:
            shutil.rmtree(tmp, ignore_errors=True)
            self.log("snapshot aborted: source changed while copying")
            return
        atomic(tmp / "manifest.json", json.dumps({"tree": tid, "at": now(), "files": copied}, indent=1))
        shutil.rmtree(dst, ignore_errors=True)
        os.replace(tmp, dst)
        if cur and cur["tree"] != tid:
            self.kb.put("lkg_prev", cur)
        self.kb.put("lkg", {"tree": tid, "at": now(), "version": read(APP / "VERSION", 100), "files": len(copied)})
        self.kb.receipt("last-known-good", {"tree": tid})
        keep = {tid, (self.kb.get("lkg_prev") or {}).get("tree")}
        for d in (G / "lkg").iterdir():
            if d.name not in keep and not d.name.startswith("."):
                shutil.rmtree(d, ignore_errors=True)
        self.log(f"saved last known good Surgeon {tid}")

    def verified_lkg(self, which="lkg") -> Path | None:
        rec = self.kb.get(which)
        if not rec:
            return None
        d = G / "lkg" / rec["tree"]
        try:
            m = json.loads((d / "manifest.json").read_text())["files"]
        except (OSError, ValueError, KeyError):
            return None
        return d / "app" if manifest(d / "app") == m and not source_problems(d / "app") else None

    # -- repair recipes: each returns (ok, detail)
    def r_repair_pid(self):
        pids = surgeon_pids()
        if not pids:
            return False, "no Surgeon process"
        atomic(RT / "server.pid", f"{pids[0]}\n")
        atomic(H / "surgeon.pid", f"{pids[0]}\n")
        return True, f"recorded {pids[0]}"

    def _spawn(self, app: Path, port: int, home: Path, logf: Path) -> subprocess.Popen:
        env = {k: v for k, v in os.environ.items() if k not in ("FORGE_SURGEON_CONFIG", "PYTHONPATH")}
        env.update(FORGE_SURGEON_HOME=str(home), FORGE_SURGEON_PORT=str(port), PYTHONPATH=str(app))
        if home == H and CONFIG != H / "config.json":
            env["FORGE_SURGEON_CONFIG"] = str(CONFIG)
        with open(logf, "ab") as lf:
            return subprocess.Popen([self.python(), "-m", "surgeon.server"], cwd=app, env=env, stdin=subprocess.DEVNULL,
                                    stdout=lf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)

    def _wait_surgeon(self, p, port, seconds=45) -> bool:
        end = time.time() + seconds
        while time.time() < end and p.poll() is None:
            if identity(f"http://127.0.0.1:{port}")[0] == SERVICE:
                time.sleep(0.3)
                return p.poll() is None      # the identity we saw must be this process
            time.sleep(0.4)
        return False

    def r_start_surgeon(self, prefer=0):
        p0, seen = self.locate()
        if p0:
            self.port = p0
            return True, f"already serving on {p0}"
        order = [x for x in dict.fromkeys([prefer, int(read(RT / "port", 16) or 0) if read(RT / "port", 16).isdigit() else 0, *PORTS]) if x and x not in RESERVED]
        last = "no free port"
        for port in order:
            if not port_free(port):
                last = f"{port} in use by {seen.get(port, 'another service')}"
                continue
            logf = LOGS / "server.log"
            mark = logf.stat().st_size if logf.exists() else 0
            p = self._spawn(APP, port, H, logf)
            if self._wait_surgeon(p, port):
                self.port = port
                atomic(RT / "port", f"{port}\n")
                atomic(RT / "server.pid", f"{p.pid}\n")
                atomic(H / "surgeon.pid", f"{p.pid}\n")
                self.kb.put("surgeon_started", int(time.time()))
                return True, f"Surgeon pid {p.pid} on {port}"
            if p.poll() is None:
                stop_pid(p.pid, r"surgeon\.server")
            out = tail(logf, 6000, mark)
            last = out.strip()[-600:] or f"exited {p.returncode}"
            if re.search(r"address already in use|Errno 98", out):
                continue
            m = re.search(r"No module named '([\w.]+)'", out)
            if m and not m[1].startswith("surgeon"):
                self.find("DEPENDENCY_MISSING", "termux", last, f"Python package {m[1]} is missing", "install_deps")
            elif re.search(r"SyntaxError|IndentationError|No module named 'surgeon|cannot import name", out) and self.verified_lkg():
                ok, det = self.r_restore_source(everything=True)
                if ok:
                    return self.r_start_surgeon(prefer)
                last += "; " + det
            break
        return False, last

    def r_restart_surgeon(self):
        for pid in surgeon_pids():
            stop_pid(pid, r"surgeon\.server")
        return self.r_start_surgeon()

    def r_restore_source(self, everything=False):
        bad = source_problems(APP)
        src = self.verified_lkg() or self.verified_lkg("lkg_prev")
        if not src:
            for z in sorted(H.glob("backups/**/app"), key=lambda p: p.stat().st_mtime, reverse=True):
                if not source_problems(z):
                    src = z
                    break
        if not src:
            return False, "no verified copy of Surgeon exists on this phone yet"
        q = G / "quarantine" / datetime.now().strftime("%Y%m%d-%H%M%S")
        todo = list(manifest(src)) if everything else sorted(bad)
        done = []
        for rel in todo:
            s, d = src / rel, APP / rel
            if not s.is_file() or (d.is_file() and sha(d) == sha(s)):
                continue
            if d.exists():
                (q / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(d, q / rel)
            d.parent.mkdir(parents=True, exist_ok=True)
            t = d.with_name(d.name + ".guardian-tmp")
            shutil.copy2(s, t)
            os.replace(t, d)
            done.append(rel)
        left = source_problems(APP)
        if left and not everything:
            return self.r_restore_source(everything=True)
        return not left, f"restored {done}; damaged originals kept in {q.name}" if not left else f"still damaged: {left}"

    def r_restore_config(self):
        now_bad = CONFIG.exists()
        for c in sorted([*H.glob("backups/config-*.json"), *H.glob("backups/**/config.json"), *H.glob("config.json.bak*")],
                        key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                d = json.loads(c.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and isinstance(d.get("seats"), dict) and seats(d):
                if now_bad:
                    os.replace(CONFIG, CONFIG.with_name(f"config.json.damaged-{int(time.time())}"))
                atomic(CONFIG, json.dumps(d, indent=2) + "\n")
                return True, f"restored {c.name} with the original seats; nothing was regenerated"
        return False, "no usable config backup on this phone; enrolling a new credential needs you"

    def r_install_deps(self):
        notes = []
        tools = [t for t in ("cloudflared", "git") if not shutil.which(t)]
        if tools and shutil.which("pkg"):
            rc, out = run(["pkg", "install", "-y", *tools], 600)
            notes.append(f"pkg {tools} rc={rc}")
        rc, _ = run([self.python(), "-I", "-c", "import mcp,uvicorn,starlette"], 60)
        if rc and (H / "venv/bin/python").exists() and (APP / "requirements.txt").exists():
            rc, out = run([self.python(), "-m", "pip", "install", "-r", str(APP / "requirements.txt")], 900)
            notes.append(f"pip rc={rc} {out[-300:]}")
        rc, _ = run([self.python(), "-I", "-c", "import mcp,uvicorn,starlette"], 60)
        return rc == 0 and all(shutil.which(t) for t in (CLOUDFLARED, "git")), "; ".join(notes) or "no installer available here"

    def r_free_space(self):
        """Only trims Vantasm's own logs. It never deletes anyone else's files."""
        import gzip
        freed = 0
        for f in [*LOGS.glob("*.log"), *RT.glob("**/*.log")]:
            if f.stat().st_size > 1_000_000:
                text = tail(f, 200_000)
                size = f.stat().st_size
                with contextlib.suppress(OSError):
                    with open(f, "r+b") as h:
                        h.truncate(0)
                    with gzip.open(str(f) + ".tail.gz", "wt") as z:
                        z.write(scrub(text))
                    freed += size
        return freed > 0, f"trimmed {freed // 1024} KB of Vantasm logs" if freed else "Vantasm logs are already small; free some space on the phone"

    def r_start_tunnel(self):
        old = self.tunnel()
        port = self.port
        if identity(f"http://127.0.0.1:{port}")[0] != SERVICE:
            return False, f"refusing to publish port {port}: it is not {SERVICE}"
        logf = LOGS / "cloudflared-guardian.log"
        for proto in ("http2", "quic"):
            if logf.exists():
                os.replace(logf, LOGS / "cloudflared-guardian.prev.log")     # fresh log: never read a stale hostname
            argv = [CLOUDFLARED, "tunnel", "--no-autoupdate", "--protocol", proto, "--edge-ip-version", "4", "--url", f"http://127.0.0.1:{port}"]
            with open(logf, "ab") as lf:
                p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
            end, url = time.time() + 75, ""
            while time.time() < end and p.poll() is None:
                out = tail(logf, 60000)
                m = [u for u in URL_RE.findall(out) if "//api." not in u]
                url = m[-1] if m else ""
                if url and re.search(r"Registered tunnel connection", out):
                    self.kb.put("tunnel", {"pid": p.pid, "url": url, "port": port, "started": time.time(), "proto": proto})
                    self.kb.put("tunnel_fail", 0)
                    for f, v in (("public_url", url), ("tunnel_port", port), ("tunnel_protocol", proto)):
                        atomic(RT / f, f"{v}\n")
                    atomic(H / "tunnel.pid", f"{p.pid}\n")
                    if old.get("alive") and old["pid"] != p.pid:
                        stop_pid(int(old["pid"]), r"tunnel")
                    time.sleep(float(os.environ.get("VANTASM_DNS_SETTLE", "8")))   # avoid caching a 'not found'
                    return True, f"{url} -> {port} over {proto}"
                time.sleep(0.5)
            out = tail(logf, 3000)
            stop_pid(p.pid, r"tunnel")
            if re.search(r"429|Too Many Requests", out):
                return False, "Cloudflare is rate-limiting new quick tunnels; backing off"
        return False, scrub(out[-500:])

    def r_wait_ready(self):
        t = self.tunnel()
        end = t.get("started", 0) + READY_WAIT
        while time.time() < max(end, time.time() + 1 if time.time() < end else 0):
            if not self.tunnel()["alive"]:
                return False, "tunnel process exited"
            if identity(t["url"], 15)[0] == SERVICE:
                return True, f"public after {int(time.time() - t['started'])}s"
            time.sleep(4)
        return identity(t["url"], 15)[0] == SERVICE, "readiness window ended"

    def _git(self, *a, timeout=90):
        return run(["git", "-C", str(PUBLISH_DIR), *a], timeout)

    def remote_record(self) -> dict | None:
        """Independent retrieval straight from GitHub, not from our own working copy."""
        if not (PUBLISH_DIR / ".git").exists():
            PUBLISH_DIR.parent.mkdir(parents=True, exist_ok=True)
            rc, out = run(["git", "clone", "--depth=1", PAGES_REPO, str(PUBLISH_DIR)], 180)
            if rc:
                self.kb.put("git_error", out[-400:])
                return None
        rc, out = self._git("fetch", "--depth=1", "origin", "main")
        if rc:
            self.kb.put("git_error", out[-400:])
            return None
        rc, out = self._git("show", f"FETCH_HEAD:{DISCOVERY_REL}")
        with contextlib.suppress(ValueError):
            return json.loads(out) if rc == 0 else {}
        return {}

    def r_publish(self):
        t = self.tunnel()
        tok = self.probe_seat()
        if not (t["alive"] and tok and mcp_accept(t["url"], *tok)["ok"]):
            return False, "refusing to publish an endpoint that did not pass an authenticated tool call"
        for attempt in range(3):
            if self.remote_record() is None:
                return False, f"GitHub not readable: {self.kb.get('git_error')}"
            # Build the commit on the fetched tip without touching any other file in the repo.
            self._git("checkout", "-q", "--detach", "FETCH_HEAD")
            f = PUBLISH_DIR / DISCOVERY_REL
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"service": "vantasm", "base_url": t["url"], "bridge_url": BRIDGE, "health_path": "/healthz", "mcp_path": "/mcp",
                                     "updated_at": datetime.now(timezone.utc).isoformat(),
                                     "note": "Public routing metadata only. No credentials or seat tokens."}, indent=2) + "\n", encoding="utf-8")
            self._git("add", DISCOVERY_REL)
            rc, out = self._git("-c", "user.name=Vantasm Endpoint Publisher", "-c", "user.email=vantasm-endpoint@users.noreply.github.com",
                                "commit", "-q", "-m", "Refresh Vantasm tunnel endpoint", "--", DISCOVERY_REL)
            if rc and "nothing to commit" not in out:
                return False, out[-300:]
            rc, out = self._git("push", "origin", "HEAD:main", timeout=120)
            if rc == 0:
                break
            if not re.search(r"non-fast-forward|fetch first|rejected|cannot lock", out):
                return False, f"push refused: {out[-300:]}"
            time.sleep(1 + attempt)
        rec = self.remote_record()
        if (rec or {}).get("base_url") != t["url"]:
            return False, "pushed, but GitHub does not return the new address"
        self.kb.put("published", t["url"])
        self.kb.put("published_at", time.time())
        return True, f"published and read back {t['url']}"

    def r_wait_cache(self):
        end = min(self.kb.get("published_at", 0) + CACHE_WAIT, time.time() + CACHE_WAIT)
        while True:
            m = fetch("POST", BRIDGE + "/mcp", MCP_HEADERS, INIT, 25)
            h = fetch("GET", BRIDGE + "/healthz", timeout=25)
            if m.status == 401 and h.status == 200:
                return True, "bridge picked up the new tunnel"
            if time.time() >= end:
                return False, f"bridge still answers {h.brief()} / {m.brief()}"
            time.sleep(float(os.environ.get("VANTASM_CACHE_POLL", "15")))

    def r_retire_old_tunnel(self):
        pid = pidfile(RT / "cloudflared-quick.pid")
        ok = stop_pid(pid, r"cloudflared.*tunnel")
        if ok:
            os.replace(RT / "cloudflared-quick.pid", RT / "cloudflared-quick.pid.retired")
        return ok, f"stopped previous Vantasm tunnel {pid} after the replacement was proven"

    def r_retire_legacy_watchdog(self):
        pid = pidfile(RT / "watchdog.pid")
        return stop_pid(pid, r"vantasm.*\bwatch\b"), f"replaced older watchdog {pid}"

    # -- budgets, breakers, history
    def conditions(self, f) -> str:
        t = self.kb.get("tunnel", {})
        m = manifest(APP / "surgeon") if (APP / "surgeon").is_dir() else {}
        raw = [f["sig"], self.port, t.get("url"), hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest(),
               sha(CONFIG) if CONFIG.exists() else "", online()]
        return hashlib.sha256(json.dumps(raw).encode()).hexdigest()[:16]

    def allowed(self, recipe, cond) -> tuple[bool, str]:
        if recipe not in BUDGET:
            return True, ""
        cap, win = BUDGET[recipe]
        rows = self.kb.db.execute("SELECT result,conditions,at FROM attempts WHERE recipe=? AND at>? ORDER BY id DESC", (recipe, time.time() - win)).fetchall()
        if len(rows) >= cap:
            return False, f"circuit open: {recipe} already ran {len(rows)} times; retries after {int((rows[-1]['at'] + win - time.time()) / 60) + 1} min"
        same = [r for r in rows if r["conditions"] == cond and r["result"] == "FAIL"]
        if len(same) >= 2:
            return False, f"{recipe} already failed twice under identical conditions; waiting for something to change"
        if rows and rows[0]["result"] == "FAIL":
            n = next((i for i, r in enumerate(rows) if r["result"] == "PASS"), len(rows))
            wait = min(600, BACKOFF * 2 ** (n - 1)) * random.uniform(0.8, 1.2)
            left = rows[0]["at"] + wait - time.time()
            if left > 0:
                if left <= 30:
                    time.sleep(left)
                else:
                    return False, f"backing off {int(left)}s before retrying {recipe}"
        return True, ""

    def repair(self, f) -> bool:
        recipe, cond = f["recipe"], self.conditions(f)
        ok, why = self.allowed(recipe, cond)
        if not ok:
            self.log(f"HOLD {f['sig']}: {why}")
            self.kb.db.execute("UPDATE incidents SET state='BLOCKED' WHERE id=?", (f["id"],))
            return False
        prior = self.kb.db.execute("SELECT recipe FROM attempts WHERE incident=? AND result='PASS' ORDER BY id DESC LIMIT 1", (f["id"],)).fetchone()
        self.log(f"{f['sig']}: {f['cause']}")
        self.log(f"  repair -> {recipe}" + (" (worked last time)" if prior and prior["recipe"] == recipe else ""))
        t0 = time.time()
        try:
            ok, detail = getattr(self, "r_" + recipe)()
        except Exception as x:
            ok, detail = False, f"{type(x).__name__}: {x}\n{traceback.format_exc()[-800:]}"
        self.kb.attempt(f["id"], recipe, cond, "PASS" if ok else "FAIL", detail, time.time() - t0)
        self.log(f"  {'done' if ok else 'FAILED'}: {detail.splitlines()[0][:220] if detail else ''}")
        return ok

    def converge(self, full=True, force=False, budget_s=900) -> str:
        """DETECT -> DIAGNOSE -> REPAIR -> VERIFY until operational, blocked, or out of budget."""
        self.recover_journal()
        end, tried = time.time() + budget_s, 0
        while True:
            state = self.check(full)
            todo = [f for f in self.findings if f["recipe"]]
            if not todo or time.time() > end or tried > 25:
                break
            if self.mode() != "automatic" and not force:
                self.log(f"mode is {self.mode()}: diagnosed {[f['sig'] for f in todo]}, no repair made")
                break
            moved = False
            for f in todo:                      # a blocked repair never stops an independent one
                tried += 1
                if self.repair(f):
                    moved = True
                    break
            if not moved:
                break
        self.write_state(state)
        return state

    # -- supervision
    def quick_ok(self) -> bool:
        """Cheap heartbeat between full proofs: same process, same tunnel, both still identify."""
        t = self.tunnel()
        return bool(self.port and t["alive"] and t.get("port") == self.port and pidfile(RT / "server.pid") in surgeon_pids()
                    and identity(f"http://127.0.0.1:{self.port}")[0] == SERVICE and identity(t["url"], 15)[0] == SERVICE)

    def watch(self):
        lock = open(G / "watch.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)          # extra copies wait here as hot standby
        lock.seek(0)
        lock.truncate()
        lock.write(str(os.getpid()))
        lock.flush()
        self.log(f"supervisor {os.getpid()} active, mode {self.mode()}")
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if shutil.which("termux-wake-lock"):
            subprocess.Popen(["termux-wake-lock"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        last_full, last_state, streak = 0.0, "", 0
        while True:
            atomic(G / "heartbeat", str(int(time.time())))
            if self.mode() != "disabled":
                full = time.time() - last_full > FULL_EVERY or last_state != "OPERATIONAL"
                try:
                    if not full and self.quick_ok():
                        time.sleep(INTERVAL)
                        continue
                    with ops_lock():
                        quiet, self.quiet = self.quiet, True
                        state = self.converge(True)
                        self.quiet = quiet
                    last_full = time.time()
                    if state != last_state:
                        self.log(f"state {last_state or 'START'} -> {state}")
                        self.kb.receipt("state", {"from": last_state, "to": state})
                        with contextlib.suppress(Exception):
                            self.report()
                    streak = 0 if state == "OPERATIONAL" else streak + 1
                    last_state = state
                except sqlite3.DatabaseError as x:
                    self.log(f"knowledge base error: {x}; reopening")
                    self.kb = KB()
                except Exception as x:
                    streak += 1
                    self.log(f"supervisor error {type(x).__name__}: {x}")
            time.sleep(min(300, INTERVAL * 2 ** min(streak, 4)) * random.uniform(0.9, 1.1) if streak > 3 and not any(f["sig"] == "OFFLINE" for f in self.findings) else INTERVAL)

    # -- transactional upgrade
    def recover_journal(self):
        j = G / "upgrade.json"
        if not j.exists():
            return
        d = json.loads(read(j) or "{}")
        prev = Path(d.get("prev", "/nonexistent"))
        if prev.is_dir():
            if APP.exists():
                os.replace(APP, G / f"rejected-{int(time.time())}")
            os.replace(prev, APP)
            for pid in surgeon_pids():
                stop_pid(pid, r"surgeon\.server")
            self.log("an upgrade was interrupted; previous Surgeon restored")
            self.kb.receipt("rollback", {"reason": "interrupted upgrade", "tree": tree_id(manifest(APP))})
        j.unlink()

    def upgrade(self, source: str, ref: str | None) -> bool:
        self.recover_journal()
        before = manifest(APP)
        st = G / "staging"
        shutil.rmtree(st, ignore_errors=True)
        st.mkdir(parents=True)
        rec = {"source": scrub(source), "ref": ref, "from": tree_id(before), "at": now(), "steps": []}

        def step(name, ok, detail=""):
            rec["steps"].append({"step": name, "ok": ok, "detail": scrub(detail)[:500]})
            say(f"  [{'PASS' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
            return ok

        def done(ok):
            shutil.rmtree(st, ignore_errors=True)
            rec["result"] = "ACTIVATED" if ok else "REJECTED"
            self.kb.receipt("upgrade", rec)
            say(f"RESULT: {'PASS, candidate is live' if ok else 'HOLD, the running Surgeon was not replaced'}")
            return ok

        cand = st / "app"
        if Path(source).expanduser().is_dir():
            shutil.copytree(Path(source).expanduser(), cand, ignore=shutil.ignore_patterns(".git", "__pycache__"), symlinks=True)
        else:
            rc, out = run(["git", "clone", "-q", "--depth=1", *(["-b", ref] if ref else []), source, str(cand)], 300)
            if not step("acquire candidate", rc == 0, "" if rc == 0 else out[-200:]):
                return done(False)
            rec["revision"] = run(["git", "-C", str(cand), "rev-parse", "HEAD"])[1].strip()
            shutil.rmtree(cand / ".git", ignore_errors=True)
        bad = source_problems(cand)
        if not step("source complete and valid", not bad, json.dumps(bad) if bad else f"tree {tree_id(manifest(cand))}"):
            return done(False)
        br = cand / "integrations/vercel-oauth-bridge/api/bridge.js"
        if br.exists() and (bp := bridge_integrity(br)):
            say(f"  [HOLD] bundled bridge.js is damaged and was left out: {bp[0]}")
            rec["excluded"] = {"bridge.js": bp}
            br.unlink()
        # Prove it with this phone's real seats in a throwaway control root, beside production.
        port = next((p for p in reversed(PORTS) if p != self.port and p not in RESERVED and port_free(p)), 0)
        th = st / "home"
        th.mkdir(mode=0o700)
        fd = os.open(th / "config.json", os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(load_config(), f)
        proc = self._spawn(cand, port, th, st / "log")
        try:
            up = self._wait_surgeon(proc, port)
            acc = mcp_accept(f"http://127.0.0.1:{port}", *self.probe_seat()) if up else {"ok": False, "error": tail(st / "log", 400)}
        finally:
            stop_pid(proc.pid, r"surgeon\.server")
        if not step("authenticated tool call in staging", acc["ok"], f"{acc.get('tools')} tools" if acc["ok"] else str(acc.get("error"))[-300:]):
            return done(False)
        self.snapshot(before)
        prev = G / f"prev-{int(time.time())}"
        atomic(G / "upgrade.json", json.dumps({"prev": str(prev), "at": now()}))
        os.replace(APP, prev)
        os.replace(cand, APP)
        for pid in surgeon_pids():
            stop_pid(pid, r"surgeon\.server")
        ok, det = self.r_start_surgeon()
        acc = mcp_accept(f"http://127.0.0.1:{self.port}", *self.probe_seat()) if ok else {"ok": False, "error": det}
        if step("live verification", acc["ok"], str(acc.get("error", f"{acc.get('tools')} tools"))[-300:]):
            (G / "upgrade.json").unlink()
            shutil.rmtree(prev, ignore_errors=True)
            return done(True)
        self.recover_journal()
        ok, det = self.r_start_surgeon()
        step("automatic rollback", ok, det)
        return done(False)

    def rollback(self) -> bool:
        which = "lkg" if self.kb.get("lkg") and tree_id(manifest(APP)) != self.kb.get("lkg")["tree"] else "lkg_prev"
        src = self.verified_lkg(which)
        if not src:
            say("HOLD: no earlier verified version is stored yet")
            return False
        return self.upgrade(str(src), None)

    # -- reporting
    def report(self) -> dict:
        d = json.loads(read(G / "state.json", 10**7) or "{}")
        d["incidents"] = [dict(r) for r in self.kb.db.execute("SELECT * FROM incidents ORDER BY last_seen DESC LIMIT 200")]
        d["attempts"] = [dict(r) for r in self.kb.db.execute("SELECT * FROM attempts ORDER BY id DESC LIMIT 200")]
        d["receipts"] = [dict(r) for r in self.kb.db.execute("SELECT * FROM receipts ORDER BY id DESC LIMIT 100")]
        d["generated_at"] = now()
        out = G / "reports"
        atomic(out / "vantasm-report.json", scrub(json.dumps(d, indent=2)))
        md = [f"# Vantasm: {d.get('state')}", "", f"Checked {d.get('checked_at')} · mode {d.get('mode')}", "", "| # | Layer | Status | Detail |", "|---|---|---|---|"]
        md += [f"| {x['n']} | {x['name']} | {x['status']} | {x['detail'].replace('|', '/')} |" for x in d.get("layers", [])]
        md += ["", "## Incidents", ""] + [f"- **{i['signature']}** ({i['state']}, seen {i['recurrence']}x): {i['root_cause']} · fixed by {i['resolved_by'] or 'open'} · test `{i['regression']}`" for i in d["incidents"]]
        atomic(out / "vantasm-report.md", scrub("\n".join(md)) + "\n")
        atomic(out / "vantasm-report.html", scrub(render(d)))
        return d


def render(d: dict) -> str:
    e = lambda x: html.escape(str(x if x is not None else ""))
    rows = "".join(f"<tr class={e(x['status'])}><td>{x['n']}<td>{e(x['name'])}<td><b>{e(x['status'])}</b><td>{e(x['detail'])}" for x in d.get("layers", []))
    inc = "".join(f"<details><summary><b>{e(i['signature'])}</b> {e(i['state'])} · {i['recurrence']}×</summary><p>{e(i['root_cause'])}</p><p>Fixed by: {e(i['resolved_by'] or 'open')} · Test: {e(i['regression'])}</p><pre>{e(i['evidence'])}</pre></details>" for i in d["incidents"]) or "<p>None recorded.</p>"
    att = "".join(f"<tr class={e(a['result'])}><td>{e(a['at_iso'])}<td>{e(a['recipe'])}<td><b>{e(a['result'])}</b><td>{e(a['detail'][:200])}" for a in d["attempts"][:40])
    return """<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Vantasm Guardian</title><style>
:root{--bg:#050805;--fg:#eaffd0;--a:#e6ff00;--b:#39ff14;--c:#ff7a00;--p:#0d140b}[data-t=paper]{--bg:#fffdf2;--fg:#17200f;--a:#4b5a00;--b:#0a6b12;--c:#a83f00;--p:#f1efda}
[data-t=amber]{--bg:#120b00;--fg:#ffe3ad;--a:#ffc400;--b:#b7e000;--c:#ff7a00;--p:#1f1400}[data-t=contrast]{--bg:#000;--fg:#fff;--a:#ff0;--b:#0f0;--c:#ff9d3b;--p:#000}
body{background:var(--bg);color:var(--fg);font:var(--fs,20px)/1.5 system-ui;margin:0;padding:16px}main{max-width:1100px;margin:auto}h1{color:var(--a);font-size:1.8em;margin:.3em 0;border-bottom:6px solid var(--c)}h2{color:var(--b)}
button,select,summary{min-height:48px;font:inherit;background:var(--p);color:var(--fg);border:2px solid var(--b);padding:6px 14px;margin:4px 4px 4px 0}summary{cursor:pointer;display:list-item}
.w{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:34em}td{border-top:1px solid var(--b);padding:8px;vertical-align:top;overflow-wrap:anywhere}td:first-child,td b{white-space:nowrap;overflow-wrap:normal}.PASS b{color:var(--b)}.FAIL b,.HOLD b{color:var(--c)}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.8em}
.bar{height:8px;background:linear-gradient(90deg,var(--a),var(--b),var(--c),var(--a));background-size:300% 100%;animation:m calc(12s/var(--sp,1)) linear infinite}[data-m=off] .bar{animation-play-state:paused}@keyframes m{to{background-position:300% 0}}@media(prefers-reduced-motion:reduce){.bar{animation:none}}
</style><main><div class=bar></div><h1>VANTASM: """ + e(d.get("state")) + """</h1><p>Checked """ + e(d.get("checked_at")) + " · mode " + e(d.get("mode")) + " · supervisor " + ("running" if d.get("supervised") else "not running") + """</p>
<nav aria-label="Display"><button id=dn>Text −</button><button id=up>Text +</button><select id=th aria-label=Theme><option value=biohazard>Biohazard<option value=paper>Paper<option value=amber>Amber<option value=contrast>High contrast</select><button id=mo>Pause motion</button><select id=sp aria-label="Motion speed"><option value=.5>Slow<option value=1 selected>Normal<option value=2>Fast</select></nav>
<h2>Every layer</h2><div class=w><table>""" + rows + "</table></div><h2>Last proven tool call</h2><pre>" + e(json.dumps(d.get("last_ok"), indent=1)) + "</pre><h2>Incidents</h2>" + inc + "<h2>Repairs</h2><div class=w><table>" + att + """</table></div></main><script>
const r=document.documentElement,q=i=>document.getElementById(i);let s={f:20,t:'biohazard',m:'on',v:'1'};try{s={...s,...JSON.parse(localStorage.vg||'{}')}}catch{}
function go(){r.style.setProperty('--fs',s.f+'px');r.style.setProperty('--sp',s.v);r.dataset.t=s.t;r.dataset.m=s.m;q('th').value=s.t;q('sp').value=s.v;q('mo').textContent=s.m=='on'?'Pause motion':'Play motion';try{localStorage.vg=JSON.stringify(s)}catch{}}
q('dn').onclick=()=>{s.f=Math.max(16,s.f-2);go()};q('up').onclick=()=>{s.f=Math.min(36,s.f+2);go()};q('th').onchange=e=>{s.t=e.target.value;go()};q('sp').onchange=e=>{s.v=e.target.value;go()};q('mo').onclick=()=>{s.m=s.m=='on'?'off':'on';go()};go()</script></html>"""


@contextlib.contextmanager
def ops_lock():
    G.mkdir(parents=True, exist_ok=True)
    with open(G / "ops.lock", "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if sys.stdout.isatty():
                say("The supervisor is already working on it; waiting for it to finish")
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def ensure_supervisor() -> str:
    """Prefer Termux's own runit (it already runs Radar); fall back to a detached sentinel."""
    svc = PREFIX / "var/service/vantasm-guardian"
    if shutil.which("sv") and (svc / "supervise").exists():
        run(["sv", "up", str(svc)], 15)
        return "runit"
    sent = G / "vantasm-sentinel.sh"
    if sent.exists():
        with open(G / "sentinel.log", "ab") as lf:
            subprocess.Popen(["bash", str(sent)], stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True, close_fds=True,
                             env={k: v for k, v in os.environ.items()})
        return "sentinel"
    return "none"


def show(g: Guardian, verbose=True):
    if verbose:
        for x in g.layers:
            say(f"  {x['status']:<8}{x['n']:>2} {x['name']:<30} {x['detail'][:150]}")
    say(f"STATE: {g.state}")
    ok = g.kb.get("last_ok")
    if ok:
        say(f"Last proven tool call through the public tunnel: {ok['at']} ({ok['tools']} tools)")
    for f in g.findings:
        say(f"  {'NEEDS YOU' if f['operator'] else 'OPEN'}: {f['cause']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="vantasm")
    ap.add_argument("cmd", choices="launch up status doctor health repair recover upgrade rollback debug watch ensure mode down bridge-up credential verify-bridge version".split())
    ap.add_argument("args", nargs="*")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--ref")
    ap.add_argument("--connect-only", action="store_true")
    ap.add_argument("--watch", action="store_true", help="accepted for compatibility; supervision is always on")
    a = ap.parse_args(argv)
    if a.cmd == "version":
        say(f"vantasm guardian {VERSION}")
        return 0
    if a.cmd == "verify-bridge":
        p = bridge_integrity(Path(a.args[0]))
        say("PASS" if not p else "FAIL: " + "; ".join(p))
        return 1 if p else 0
    g = Guardian(quiet=a.json)
    if a.cmd == "watch":
        g.watch()
    if a.cmd == "ensure":
        say(f"supervisor: {'already running' if g.supervised() else ensure_supervisor()}")
        return 0
    if a.cmd == "mode":
        if a.args:
            if a.args[0] not in ("automatic", "manual", "diagnostic", "disabled"):
                say("choose: automatic, manual, diagnostic, disabled")
                return 2
            atomic(G / "mode", a.args[0] + "\n")
        say(f"mode: {g.mode()}")
        return 0
    if a.cmd == "credential":
        s = seats()
        if a.args[:1] == ["copy"]:
            name = a.args[1] if len(a.args) > 1 else "builder-seat"
            if name not in s or not shutil.which("termux-clipboard-set"):
                say("HOLD: that seat is not enrolled" if name not in s else "HOLD: clipboard needs the Termux:API app and package")
                return 4
            subprocess.run(["termux-clipboard-set"], input=s[name].encode(), timeout=20, check=True)
            say(f"{name} is on this phone's clipboard. It was not displayed or logged.")
            return 0
        say(f"Enrolled seats: {', '.join(s) or 'none'}")
        say("Tunnel changes, restarts and upgrades never require enrolling again.")
        return 0
    if a.cmd == "down":
        atomic(G / "mode", "disabled\n")
        with ops_lock():
            for pid in surgeon_pids():
                stop_pid(pid, r"surgeon\.server")
            t = g.tunnel()
            if t["alive"]:
                stop_pid(int(t["pid"]), "tunnel")
        say("Vantasm stopped; it stays off until 'vantasm launch'.")
        return 0
    if a.cmd == "debug":
        sub = (a.args or ["status"])[0]
        if sub == "history":
            for r in g.kb.db.execute("SELECT * FROM incidents ORDER BY last_seen DESC LIMIT 40"):
                say(f"#{r['id']} {r['last_seen']} {r['signature']} {r['state']} x{r['recurrence']} fixed by: {r['resolved_by'] or '-'}\n    {r['root_cause']}")
            return 0
        if sub == "report":
            g.report()
            say(f"{G / 'reports' / 'vantasm-report.html'}")
            return 0
        if sub != "status":
            say("debug status | history | report")
            return 2
        a.cmd = "status"
    if a.cmd in ("status", "health"):
        d = read(G / "state.json", 10**7)
        if not d:
            a.cmd = "doctor"
        elif a.json:
            say(d)
            return 0 if json.loads(d)["state"] == "OPERATIONAL" else 1
        else:
            d = json.loads(d)
            say(f"STATE: {d['state']} (checked {d['checked_at']}, supervisor {'running' if g.supervised() else 'NOT running'}, mode {g.mode()})")
            for x in d["layers"]:
                say(f"  {x['status']:<8}{x['n']:>2} {x['name']:<30} {x['detail'][:150]}")
            for f in d["findings"]:
                say(f"  {'NEEDS YOU' if f['operator'] else 'OPEN'}: {f['cause']}")
            return 0 if d["state"] == "OPERATIONAL" else 1
    with ops_lock():
        if a.cmd == "doctor":
            g.check()
            g.report()
        elif a.cmd == "upgrade":
            g.port = g.locate()[0]
            if not a.args:
                say("usage: vantasm upgrade <folder or git URL> [--ref BRANCH]")
                return 2
            return 0 if g.upgrade(a.args[0], a.ref) else 4
        elif a.cmd == "rollback":
            g.port = g.locate()[0]
            return 0 if g.rollback() else 4
        else:
            if a.cmd in ("launch", "up", "bridge-up") and g.mode() == "disabled":
                atomic(G / "mode", "automatic\n")
            if a.cmd == "launch" or a.cmd == "recover":
                # An explicit request from the operator resets the breakers once.
                g.kb.db.execute("DELETE FROM attempts WHERE result='FAIL' AND at>?", (time.time() - 21600,))
            say("Vantasm: checking the whole chain and repairing what is broken")
            g.converge(force=a.cmd in ("repair", "recover"))
            g.report()
    if a.cmd in ("launch", "up", "bridge-up", "recover") and not g.supervised():
        kind = ensure_supervisor()
        for _ in range(20):
            if g.supervised():
                break
            time.sleep(0.25)
        g.log(f"supervisor started ({kind})")
    if a.json:
        say(read(G / "state.json", 10**7))
    else:
        show(g)
    if a.cmd == "bridge-up" and g.tunnel()["alive"]:
        say(f"PASS: published {g.tunnel()['url']}" if g.state == "OPERATIONAL" else f"HOLD: {g.tunnel()['url']}")
    rc = 0 if g.state == "OPERATIONAL" else 4
    pack = H / "vantasm-launch"
    if a.cmd == "launch" and not a.connect_only and pack.exists():
        say("Starting the rest of the pack")
        env = dict(os.environ, VANTASM_CORE_BIN=str(G / "core-shim"), VANTASM_BRIDGE_BIN=str(H / "vantasm-bridge-up"), VANTASM_FEDERATION_PORT=str(g.port or PORTS[0]))
        subprocess.run(["bash", str(pack), *a.args], env=env)
    return rc


if __name__ == "__main__":
    sys.exit(main())
