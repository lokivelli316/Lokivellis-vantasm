"""Fault-injection suite for the Vantasm guardian.

Every test is a documented failure from the December 2026 incident or the recovery directive.
Default: stand-in Surgeon. Set VANTASM_TEST_APP and VANTASM_TEST_VENV to run the same faults
against the real one, and VANTASM_TEST_RADAR to a command that serves the real Radar.
The Cloudflare edge and Vercel bridge are always simulated here; this is not live acceptance.
"""
import hashlib, importlib.util, json, os, re, shutil, signal, socket, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests/fixtures"
ENGINE = ROOT / "guardian/vantasm_guardian.py"
APP = Path(os.environ.get("VANTASM_TEST_APP", FIX / "miniapp"))
REAL = "VANTASM_TEST_APP" in os.environ
_port = [int(os.environ.get("VANTASM_TEST_BASE", "21000"))]


def free(n=1):
    out = []
    while len(out) < n:
        _port[0] += 1
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", _port[0])): out.append(_port[0])
    return out


class Case(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="vg-")); self.procs = []
        self.home = self.t / "home"; self.H = self.home / ".forge-surgeon"; self.G = self.H / "guardian"
        self.ctl = self.t / "ctl"; self.ctl.mkdir()
        shutil.copytree(APP, self.H / "app", ignore=shutil.ignore_patterns("__pycache__", ".git"), symlinks=True)
        (self.H / "backups").mkdir()
        self.radar_port, *ports = free(5); self.bridge_port = free()[0]
        v = self.H / "venv/bin"; v.mkdir(parents=True)
        real = os.environ.get("VANTASM_TEST_VENV")
        if real:
            (v / "python").write_text(f'#!/bin/sh\nexec "{real}/bin/python" "$@"\n')
        else:
            (v / "python").write_text(f'#!/bin/sh\n[ "$1" = -I ] && exit 0\nexec "{sys.executable}" "$@"\n')
        (v / "python").chmod(0o755)
        self.secret = {s: hashlib.sha256((s + str(self.t)).encode()).hexdigest() for s in ("auditor-seat", "builder-seat")}
        self.cfg = {"server": {"host": "127.0.0.1", "port": self.radar_port, "resource_url": "auto", "issuer_url": "https://forge-surgeon.invalid/"},
                    "seats": {s: {"credential": c, "permissions": ["read", "inspect"], "allowed_roots": [str(self.home)], "approval_requirements": {}} for s, c in self.secret.items()},
                    "commands": {}, "services": {}}
        (self.H / "config.json").write_text(json.dumps(self.cfg)); (self.H / "config.json").chmod(0o600)
        self.bare = self.t / "pages.git"; w = self.t / "seed"
        for c in (["init", "-q", "--bare", "-b", "main", str(self.bare)], ["init", "-q", "-b", "main", str(w)]): subprocess.run(["git", *c], check=True)
        (w / "vantasm").mkdir(); (w / "vantasm/endpoint.json").write_text('{"base_url":"http://127.0.0.1:1"}'); (w / "other.txt").write_text("untouched")
        g = ["git", "-C", str(w), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*g, "add", "."], check=True); subprocess.run([*g, "commit", "-qm", "seed"], check=True)
        subprocess.run([*g, "push", "-q", str(self.bare), "main"], check=True, stderr=subprocess.DEVNULL)
        self.env = {**os.environ, "HOME": str(self.home), "FORGE_SURGEON_HOME": str(self.H), "PREFIX": str(self.t / "usr"), "EDGE_CTL": str(self.ctl),
                    "VANTASM_CLOUDFLARED_BIN": str(FIX / "edge.py"), "VANTASM_URL_REGEX": r"http://127\.0\.0\.1:\d+", "VANTASM_PAGES_REPO": str(self.bare),
                    "VANTASM_BRIDGE_URL": f"http://127.0.0.1:{self.bridge_port}", "VANTASM_PORTS": ",".join(map(str, ports)), "VANTASM_ASSUME_ONLINE": "1",
                    "VANTASM_DNS_SETTLE": "0", "VANTASM_BACKOFF_BASE": "0.2", "VANTASM_CACHE_POLL": "0.3", "VANTASM_READY_WAIT": "12", "VANTASM_CACHE_WAIT": "12",
                    "VANTASM_GUARD_INTERVAL": "1", "VANTASM_FULL_INTERVAL": "3", "VANTASM_MIN_FREE_MB": "1"}
        self.env.pop("FORGE_SURGEON_PORT", None); (self.t / "usr/bin").mkdir(parents=True)
        r = os.environ.get("VANTASM_TEST_RADAR")
        self.spawn(r.format(port=self.radar_port, home=self.t / "radar").split() if r else [sys.executable, str(FIX / "edge.py"), "radar", str(self.radar_port)])
        self.spawn([sys.executable, str(FIX / "edge.py"), "bridge", str(self.bridge_port), str(self.bare)])
        for p in (self.radar_port, self.bridge_port): self.wait(lambda: not socket.socket().connect_ex(("127.0.0.1", p)), 15)

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None: p.kill()
            p.wait()
        for d in Path("/proc").iterdir():
            if d.name.isdigit():
                try: e = (d / "environ").read_bytes()
                except OSError: continue
                if str(self.t).encode() in e and int(d.name) != os.getpid():
                    try: os.kill(int(d.name), 9)
                    except OSError: pass
        shutil.rmtree(self.t, ignore_errors=True)

    def spawn(self, a, **k):
        p = subprocess.Popen(a, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, **k); self.procs.append(p); return p

    def wait(self, f, s=40):
        end = time.time() + s
        while time.time() < end:
            if f(): return True
            time.sleep(0.2)
        self.fail("condition not reached; state=" + json.dumps(self.state(), indent=1)[:3000])

    def run_g(self, *a, engine=ENGINE, **env):
        p = subprocess.run([sys.executable, str(engine), *a], env={**self.env, **env}, capture_output=True, text=True, timeout=240)
        self.out = p.stdout + p.stderr
        for s in self.secret.values(): self.assertNotIn(s, self.out, "a credential was printed")
        return p.returncode

    def repair(self, **env): return self.run_g("repair", **env)
    def state(self):
        try: return json.loads((self.G / "state.json").read_text())
        except Exception: return {}
    def kb(self, q, *a):
        c = sqlite3.connect(self.G / "incidents.sqlite3"); c.row_factory = sqlite3.Row
        try: return [dict(r) for r in c.execute(q, a)]
        finally: c.close()
    def sigs(self): return {r["signature"]: r for r in self.kb("SELECT * FROM incidents")}
    def up(self):
        self.assertEqual(self.repair(), 0, self.out); self.assertEqual(self.state()["state"], "OPERATIONAL")
    def published(self): return json.loads(subprocess.run(["git", "--git-dir", str(self.bare), "show", "main:vantasm/endpoint.json"], capture_output=True, text=True).stdout)
    def pid(self): return int((self.H / "runtime/server.pid").read_text())
    def tun(self): return self.kbkv("tunnel")
    def kbkv(self, k): return json.loads(self.kb("SELECT v FROM kv WHERE k=?", k)[0]["v"])


class Incident(Case):
    def test_radar_on_8765_is_never_accepted(self):
        """THE incident: Radar holds Surgeon's configured port, answers 200, and /mcp is 404."""
        radar = self.procs[0].pid
        self.up()
        self.assertNotEqual(self.state()["port"], self.radar_port)
        self.assertIn("WRONG_BACKEND", self.sigs())
        self.assertEqual(self.sigs()["WRONG_BACKEND"]["state"], "RESOLVED")
        self.assertIsNone(self.procs[0].poll(), "Radar must not be stopped"); self.assertEqual(radar, self.procs[0].pid)
        self.assertEqual(json.loads((self.H / "config.json").read_text()), self.cfg, "config must not be rewritten")
        self.assertEqual(self.published()["base_url"], self.tun()["url"]); self.assertEqual(self.published()["mcp_path"], "/mcp")
        self.assertEqual(self.state()["last_ok"]["evidence"]["seat"], "auditor-seat")

    def test_http_200_is_not_success(self):
        self.run_g("doctor"); st = self.state()
        self.assertEqual(st["state"], "DOWN"); L = {x["n"]: x for x in st["layers"]}
        self.assertEqual(L[7]["status"], "FAIL"); self.assertEqual(L[19]["status"], "FAIL")
        self.assertFalse((self.H / "runtime/server.pid").exists(), "doctor must not change anything")

    def test_dead_backend(self):
        self.up(); url = self.tun()["url"]; os.kill(self.pid(), 9); self.up()
        self.assertEqual(url, self.tun()["url"], "a healthy tunnel must survive a Surgeon restart")

    def test_hung_backend(self):
        self.up(); os.kill(self.pid(), signal.SIGSTOP); p = self.pid()
        c = sqlite3.connect(self.G / "incidents.sqlite3"); c.execute("UPDATE kv SET v='1' WHERE k='surgeon_started'"); c.commit(); c.close()
        self.up(); self.assertNotEqual(p, self.pid()); self.assertIn("SURGEON_HUNG", self.sigs())

    def test_stale_pid(self):
        self.up(); p = self.pid(); (self.H / "runtime/server.pid").write_text("999999\n"); self.up(); self.assertEqual(p, self.pid())

    def test_occupied_port_is_skipped(self):
        p = int(self.env["VANTASM_PORTS"].split(",")[0]); m = self.spawn([sys.executable, str(FIX / "edge.py"), "radar", str(p)])
        self.wait(lambda: not socket.socket().connect_ex(("127.0.0.1", p))); self.up()
        self.assertNotIn(self.state()["port"], (p, self.radar_port)); self.assertIsNone(m.poll())

    def test_tunnel_interruption(self):
        self.up(); old = self.tun(); os.kill(old["pid"], 9); self.up()
        self.assertNotEqual(old["url"], self.tun()["url"]); self.assertEqual(self.published()["base_url"], self.tun()["url"])

    def test_slow_edge_is_not_recycled(self):
        """The original gave up after 30 tries and threw away a healthy tunnel."""
        (self.ctl / "slow").write_text("6"); self.up()
        self.assertEqual(len(self.kb("SELECT * FROM attempts WHERE recipe='start_tunnel'")), 1)

    def test_dead_edge_is_recycled_only_after_the_window(self):
        """Tunnel process alive but the edge forgot it (Cloudflare 530): recycle, but not on the first bad answer."""
        self.up(); old = self.tun(); (self.ctl / "edge").write_text("down")
        c = sqlite3.connect(self.G / "incidents.sqlite3"); old["started"] = 1; c.execute("UPDATE kv SET v=? WHERE k='tunnel'", (json.dumps(old),)); c.commit(); c.close()
        self.run_g("doctor"); self.assertEqual(self.tun()["pid"], old["pid"]); self.assertIn("TUNNEL_DOWN", self.sigs())
        self.run_g("doctor"); self.repair(); self.assertNotEqual(self.tun()["pid"], old["pid"])
        (self.ctl / "edge").unlink(); self.up()

    def test_stale_hostname_never_selected(self):
        (self.H / "logs").mkdir(exist_ok=True); (self.H / "logs/cloudflared-quick.log").write_text("https://old-dead-name-here.trycloudflare.com\n" * 5)
        self.up(); self.assertNotIn("old-dead", json.dumps(self.published()))

    def test_stale_endpoint_republished(self):
        self.up(); w = self.t / "seed"; g = ["git", "-C", str(w), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*g, "pull", "-q", str(self.bare), "main"], check=True); (w / "vantasm/endpoint.json").write_text('{"base_url":"http://127.0.0.1:1"}')
        subprocess.run([*g, "commit", "-qam", "stale"], check=True); subprocess.run([*g, "push", "-q", str(self.bare), "HEAD:main"], check=True)
        self.up(); self.assertEqual(self.published()["base_url"], self.tun()["url"])
        self.assertEqual(subprocess.run(["git", "--git-dir", str(self.bare), "show", "main:other.txt"], capture_output=True, text=True).stdout, "untouched")

    def test_bridge_cache_waits(self):
        (self.ctl / "cache").write_text("5"); subprocess.run(["curl", "-s", "-o", "/dev/null", self.env["VANTASM_BRIDGE_URL"] + "/healthz"])
        self.up(); self.assertEqual(len(self.kb("SELECT * FROM attempts WHERE recipe='start_tunnel'")), 1)

    def test_offline_keeps_tunnel(self):
        self.up(); old = self.tun(); (self.ctl / "edge").write_text("down")
        self.assertNotEqual(self.repair(VANTASM_ASSUME_ONLINE="0"), 0); self.assertIn("OFFLINE", self.sigs()); self.assertEqual(old, self.tun())
        (self.ctl / "edge").unlink(); self.up(); self.assertEqual(old["url"], self.tun()["url"])

    def test_auth_failure_never_rotates(self):
        self.up(); c = json.loads((self.H / "config.json").read_text()); os.kill(self.pid(), 9)
        # Surgeon runs with one seat list, the config on disk has another: a genuine credential mismatch.
        time.sleep(.3); self.up(); bad = json.loads(json.dumps(c))
        for s in bad["seats"].values(): s["credential"] = "wrong-" + s["credential"][:40]
        (self.H / "config.json").write_text(json.dumps(bad)); os.utime(self.H / "config.json", (1, 1)); before = (self.H / "config.json").read_bytes()
        self.assertNotEqual(self.repair(), 0); self.assertEqual(self.sigs()["AUTH_REJECTED"]["needs_operator"], 1)
        self.assertEqual(before, (self.H / "config.json").read_bytes()); self.assertIn("NEEDS YOU", self.out)

    def test_config_restored_without_rotation(self):
        shutil.copy(self.H / "config.json", self.H / "backups/config-20261201T000000Z.json"); (self.H / "config.json").write_text('{"server": {"po')
        self.up(); self.assertEqual({s: v["credential"] for s, v in json.loads((self.H / "config.json").read_text())["seats"].items()}, self.secret)

    def test_truncated_source_restored(self):
        self.up(); f = self.H / "app/surgeon/server.py"; good = f.read_bytes(); f.write_bytes(good[:len(good) // 2] + b"\n\xb6\xbb\xa7("); os.kill(self.pid(), 9)
        self.up(); self.assertEqual(good, f.read_bytes()); self.assertTrue(list((self.G / "quarantine").rglob("server.py")))

    def test_missing_core_restored(self):
        self.up(); (self.H / "app/surgeon/core.py").unlink(); os.kill(self.pid(), 9); self.up(); self.assertTrue((self.H / "app/surgeon/core.py").exists())

    def test_both_corrupt_bridges_rejected(self):
        for f in (FIX / "corrupt-bridge").iterdir():
            self.assertEqual(f.stat().st_size, 1510); self.assertEqual(self.run_g("verify-bridge", str(f)), 1); self.assertIn("truncate", self.out)
        ok = self.t / "ok.js"; ok.write_text("module.exports = async (q, s) => s.end('ok');\n"); self.assertEqual(self.run_g("verify-bridge", str(ok)), 0, self.out)

    def test_no_new_corrupt_bridge_can_be_committed(self):
        b = ROOT / "integrations/vercel-oauth-bridge/api/bridge.js"
        if not b.exists(): self.skipTest("bridge not in tree")
        known = {hashlib.sha256(f.read_bytes()).hexdigest() for f in (FIX / "corrupt-bridge").iterdir()}
        if hashlib.sha256(b.read_bytes()).hexdigest() not in known: self.assertEqual(self.run_g("verify-bridge", str(b)), 0, self.out)

    def test_push_refused_is_reported_not_faked(self):
        h = self.bare / "hooks/pre-receive"; h.write_text("#!/bin/sh\nexit 1\n"); h.chmod(0o755)
        self.assertNotEqual(self.repair(), 0); self.assertEqual(self.state()["state"], "CONNECTED_TUNNEL_ONLY"); self.assertNotIn("STATE: OPERATIONAL", self.out)

    def test_repeated_failure_opens_breaker(self):
        (self.ctl / "refuse").write_text("1"); self.repair(); self.repair(); self.repair()
        self.assertLessEqual(len(self.kb("SELECT * FROM attempts WHERE recipe='start_tunnel'")), 2)
        self.assertEqual(self.state()["state"], "LOCAL_ONLY")

    def test_modes(self):
        self.run_g("mode", "diagnostic"); self.run_g("up"); self.assertEqual(self.state()["state"], "DOWN"); self.assertEqual(self.kb("SELECT * FROM attempts"), [])

    def test_engine_db_corruption(self):
        self.up(); (self.G / "incidents.sqlite3").write_bytes(b"garbage" * 5000)
        for s in ("-wal", "-shm"): (self.G / ("incidents.sqlite3" + s)).unlink(missing_ok=True)
        self.up(); self.assertIn("ENGINE_DB_CORRUPT", self.sigs())

    def test_no_secret_on_disk(self):
        self.up(); self.run_g("debug", "report")
        for f in self.G.rglob("*"):
            if f.is_file():
                b = f.read_bytes()
                for s in self.secret.values(): self.assertNotIn(s.encode(), b, f"credential leaked into {f}")


class Upgrade(Case):
    def cand(self):
        c = self.t / "cand"; shutil.copytree(APP, c, ignore=shutil.ignore_patterns("__pycache__", ".git"), symlinks=True); return c

    def test_good_upgrade(self):
        self.up(); c = self.cand(); (c / "surgeon/util.py").open("a").write("\nUPGRADED = 1\n")
        self.assertEqual(self.run_g("upgrade", str(c)), 0, self.out); self.assertIn("UPGRADED", (self.H / "app/surgeon/util.py").read_text()); self.up()
        self.assertEqual(self.run_g("rollback"), 0, self.out); self.assertNotIn("UPGRADED", (self.H / "app/surgeon/util.py").read_text())

    def test_corrupt_candidate_rejected(self):
        self.up(); p = self.pid(); c = self.cand(); (c / "surgeon/core.py").unlink()
        self.assertNotEqual(self.run_g("upgrade", str(c)), 0); self.assertEqual(p, self.pid(), "production must not restart"); self.assertEqual(self.run_g("doctor"), 0, self.out)

    def test_broken_at_runtime_rejected(self):
        self.up(); p = self.pid(); c = self.cand(); (c / "surgeon/core.py").open("a").write("\nraise RuntimeError('boom')\n")
        self.assertNotEqual(self.run_g("upgrade", str(c)), 0); self.assertEqual(p, self.pid())

    def test_fails_only_when_live_rolls_back(self):
        self.up(); good = (self.H / "app/surgeon/core.py").read_bytes(); c = self.cand()
        (c / "surgeon/core.py").open("a").write("\nimport os\nif 'staging' not in os.environ['FORGE_SURGEON_HOME']: raise RuntimeError('live only')\n")
        self.assertNotEqual(self.run_g("upgrade", str(c)), 0); self.assertEqual(good, (self.H / "app/surgeon/core.py").read_bytes()); self.up()

    def test_interrupted_upgrade(self):
        self.up(); prev = self.G / "prev-1"; os.replace(self.H / "app", prev); (self.G / "upgrade.json").write_text(json.dumps({"prev": str(prev)})); os.kill(self.pid(), 9)
        self.up(); self.assertTrue((self.H / "app/surgeon/server.py").exists())


class Supervision(Case):
    def install(self):
        (self.H / "vantasm-launch").write_text("#!/bin/sh\necho OLDPACK\n"); (self.H / "vantasm").write_text("#!/bin/sh\necho OLDCORE $1\n"); (self.H / "vantasm").chmod(0o755)
        os.symlink(self.H / "vantasm", self.t / "usr/bin/vantasm")
        p = subprocess.run(["bash", str(ROOT / "guardian/install.sh")], env=self.env, capture_output=True, text=True, timeout=240); self.out = p.stdout + p.stderr; return p.returncode
    def cli(self, *a): return subprocess.run([str(self.t / "usr/bin/vantasm"), *a], env=self.env, capture_output=True, text=True, timeout=200)
    def gpid(self): return int((self.G / "watch.lock").read_text() or 0)

    def test_one_command_then_hands_off(self):
        """Operator runs one command. After that every fault heals with nobody typing anything."""
        self.assertEqual(self.install(), 0, self.out); self.assertIn("STATE: OPERATIONAL", self.out)
        ok = lambda: self.state().get("state") == "OPERATIONAL"
        self.wait(lambda: self.gpid() > 0 and ok())
        p = self.pid(); os.kill(p, 9); self.wait(lambda: self.pid() != p and ok(), 60)
        t = self.tun(); os.kill(t["pid"], 9); self.wait(lambda: self.tun()["url"] != t["url"] and self.published()["base_url"] == self.tun()["url"] and ok(), 90)
        g = self.gpid(); os.kill(g, 9); self.wait(lambda: self.gpid() not in (0, g), 60)
        e = self.G / "vantasm_guardian.py"; good = e.read_bytes(); e.write_bytes(good[:3000]); os.kill(self.gpid(), 9)
        self.wait(lambda: e.read_bytes() == good, 60); p = self.pid(); os.kill(p, 9); self.wait(lambda: self.pid() != p and ok(), 90)
        self.assertEqual(len([r for r in self.kb("SELECT * FROM attempts") if r["result"] == "PASS" and r["recipe"] == "start_tunnel"]), 2)

    def test_standby_never_duplicates(self):
        self.assertEqual(self.install(), 0, self.out); self.wait(lambda: self.gpid() > 0); g = self.gpid()
        b = self.spawn([sys.executable, str(self.G / "vantasm_guardian.py"), "watch"]); time.sleep(3); self.assertIsNone(b.poll()); self.assertEqual(g, self.gpid())

    def test_existing_commands_survive_and_uninstall(self):
        self.assertEqual(self.install(), 0, self.out); self.assertIn("OLDCORE hello", self.cli("hello").stdout); self.assertEqual(self.cli("status").returncode, 0)
        self.assertEqual(self.install.__self__.cli("debug", "history").returncode, 0)
        p = subprocess.run(["bash", str(self.G / "install.sh"), "--uninstall"], env=self.env, capture_output=True, text=True); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("OLDCORE up", self.cli("up").stdout); self.assertEqual((self.H / "vantasm-launch").read_text(), "#!/bin/sh\necho OLDPACK\n")

    def test_damaged_download_changes_nothing(self):
        d = self.t / "dl"; shutil.copytree(ROOT / "guardian", d / "guardian"); (d / "guardian/vantasm_guardian.py").open("a").write("\n# x\n")
        p = subprocess.run(["bash", str(d / "guardian/install.sh")], env=self.env, capture_output=True, text=True); self.assertEqual(p.returncode, 4); self.assertFalse(self.G.exists())


if __name__ == "__main__":
    unittest.main()
