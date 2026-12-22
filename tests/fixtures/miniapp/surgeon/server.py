"""Stand-in for Forge Surgeon: same identity, auth and MCP surface, no dependencies. Tests only."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .config import DATA, PORT
from .core import NAME


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def out(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        self.out(200, {"service": "forge-surgeon", "status": "PASS"}) if self.path == "/healthz" else self.out(404, {})

    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path != "/mcp": return self.out(404, {})
        tok = (self.headers.get("Authorization") or "")[7:]
        seat = next((k for k, v in DATA["seats"].items() if v["credential"] == tok), None)
        if not seat: return self.out(401, {"error": "invalid_token"})
        res = {"initialize": {"protocolVersion": "2025-06-18"}, "tools/list": {"tools": [{"name": "forge_health"}]},
               "tools/call": {"structuredContent": {"status": "PASS", "seat": seat}}}.get(m.get("method"))
        if res is None: return self.out(202, {})
        self.out(200, {"jsonrpc": "2.0", "id": m["id"], "result": res})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
