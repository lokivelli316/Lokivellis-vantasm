#!/usr/bin/env python3
"""Simulated services for guardian tests: a cloudflared + edge, a Vercel bridge, and Radar."""
import http.client, json, os, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

CTL = Path(os.environ.get("EDGE_CTL", "/nonexistent"))
flag = lambda n: (CTL / n).read_text().strip() if (CTL / n).exists() else ""


def relay(h, base):
    u, n = urlsplit(base), int(h.headers.get("Content-Length") or 0)
    body = h.rfile.read(n) if n else None
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
    c.request(h.command, h.path, body, {k: v for k, v in h.headers.items() if k.lower() not in ("host", "connection")})
    r = c.getresponse(); b = r.read()
    h.send_response(r.status)
    for k, v in r.getheaders():
        if k.lower() not in ("transfer-encoding", "connection", "content-length", "date", "server"): h.send_header(k, v)
    h.send_header("Content-Length", str(len(b))); h.end_headers(); h.wfile.write(b)


class Base(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def j(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)


def tunnel(origin):
    born = time.time()

    class T(Base):
        def do_GET(self):
            if flag("edge") == "down": return self.j(530, {"e": "error code: 1033"})
            if time.time() - born < float(flag("slow") or 0): return self.j(530, {"e": "error code: 1033"})
            try: relay(self, origin)
            except OSError: self.j(502, {})
        do_POST = do_GET
    s = ThreadingHTTPServer(("127.0.0.1", 0), T)
    if flag("refuse"): print("429 Too Many Requests", flush=True); sys.exit(1)
    print(f"INF |  http://127.0.0.1:{s.server_port}  |", flush=True)
    print("INF Registered tunnel connection connIndex=0", flush=True)
    s.serve_forever()


def bridge(port, repo):
    cache = {"at": 0.0, "url": ""}

    class B(Base):
        def do_GET(self):
            if "oauth" in self.path: return self.j(200, {"issuer": "x"})
            if time.time() - cache["at"] > float(flag("cache") or 0):
                r = subprocess.run(["git", "--git-dir", repo, "show", "main:vantasm/endpoint.json"], capture_output=True)
                cache.update(at=time.time(), url=json.loads(r.stdout or b"{}").get("base_url", ""))
            try: relay(self, cache["url"])
            except Exception: self.j(503, {"status": "HOLD"})
        do_POST = do_GET
    ThreadingHTTPServer(("127.0.0.1", port), B).serve_forever()


def radar(port):
    class R(Base):
        def do_GET(self): self.j(200, {"status": "LIVE", "service": "lokivelli-radar-http"}) if self.path == "/healthz" else self.j(404, {})
        def do_POST(self): self.j(404, {})
    ThreadingHTTPServer(("127.0.0.1", port), R).serve_forever()


def mute(port):
    import socket
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", port)); s.listen(50); time.sleep(3600)


if __name__ == "__main__":
    if sys.argv[1] == "tunnel": tunnel(sys.argv[sys.argv.index("--url") + 1])
    elif sys.argv[1] == "bridge": bridge(int(sys.argv[2]), sys.argv[3])
    elif sys.argv[1] == "radar": radar(int(sys.argv[2]))
    elif sys.argv[1] == "mute": mute(int(sys.argv[2]))
