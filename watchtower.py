#!/usr/bin/env python3
"""WATCHTOWER - the always-on fleet watch.

Runs 24/7 on its own Pi 5, outside the nightly power-strip cut. Every
POLL_SECONDS it pings every fleet host and asks each STRINGS supervisor
for /status, keeps the latest picture in memory, writes a sample row per
target to SQLite, and turns changes into events (offline/online, app
changed or restarted, STRINGS restarted, throttling, heat, disk).

HTTP (no auth, trusted LAN only, same as STRINGS), port 8430:
  GET /status                 WATCHTOWER itself + every target's latest state
  GET /events?hours=24&limit=200&target=P3
  GET /history?target=QUAD&hours=6   sample rows for one target
"""

import configparser
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.1"

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "settings.ini"
DB_PATH = Path("/var/lib/watchtower/watchtower.db")

HTTP_PORT = 8430
POLL_SECONDS = 30
STATUS_TIMEOUT = 4
OFFLINE_AFTER = 2          # consecutive failed polls before a host counts as offline
KEEP_SAMPLES_DAYS = 90
KEEP_EVENTS_DAYS = 730

TEMP_HOT_C = 80.0          # event when a host crosses this...
TEMP_COOL_C = 75.0         # ...and again when it drops back under this
DISK_FULL_PCT = 90.0

# (name, ip, STRINGS port or None for ping-only hosts). Stack/rack order.
TARGETS = [
    ("MP", "192.168.68.77", None),      # runs SCRUTE, not STRINGS
    ("P1", "192.168.68.72", 8420),
    ("P2", "192.168.68.69", 8420),
    ("P3", "192.168.68.65", 8420),
    ("P4", "192.168.68.70", 8420),
    ("QUAD", "192.168.68.71", 8420),
    ("HIDEF-0", "192.168.68.59", 8420),
    ("HIDEF-1", "192.168.68.59", 8421),  # SPLITTER second screen
    ("BENCH", "192.168.68.58", None),   # no STRINGS
]


def load_targets():
    """settings.ini [targets] NAME = ip[:port] replaces the built-in list."""
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if not cp.read(SETTINGS_PATH) or not cp.has_section("targets"):
        return TARGETS
    out = []
    for name, value in cp.items("targets"):
        value = value.strip()
        ip, _, port = value.partition(":")
        out.append((name.upper(), ip, int(port) if port else None))
    return out


# --- local stats (WATCHTOWER's own health) ---------------------------------

def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def throttled_text(raw):
    """vcgencmd get_throttled -> the same words STRINGS reports."""
    try:
        bits = int(raw.split("=")[1], 16)
    except (IndexError, ValueError):
        return "?"
    if bits & 0x1:
        return "UNDERVOLTAGE"
    if bits & 0x4:
        return "THROTTLED"
    if bits & 0x8:
        return "TEMP LIMIT"
    if bits & 0x2:
        return "FREQ CAPPED"
    return "OK"


def local_stats():
    temp = _run(["vcgencmd", "measure_temp"])
    try:
        temp_c = float(temp.split("=")[1].split("'")[0])
    except (IndexError, ValueError):
        temp_c = None
    du = shutil.disk_usage("/")
    try:
        bat = int(Path("/sys/class/rtc/rtc0/battery_voltage").read_text()) / 1e6
    except (OSError, ValueError):
        bat = None
    with open("/proc/uptime") as f:
        up = float(f.read().split()[0])
    return {
        "hostname": socket.gethostname(),
        "version": VERSION,
        "cpu_temp": temp_c,
        "throttled": throttled_text(_run(["vcgencmd", "get_throttled"])),
        "disk_percent": round(100 * du.used / du.total, 1),
        "rtc_battery_v": round(bat, 2) if bat is not None else None,
        "uptime_s": round(up),
        "loadavg": [round(x, 2) for x in os.getloadavg()],
    }


# --- probing ----------------------------------------------------------------

def ping(ip):
    try:
        r = subprocess.run(["ping", "-c1", "-W2", ip], capture_output=True, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def fetch_status(ip, port):
    try:
        with urllib.request.urlopen(f"http://{ip}:{port}/status", timeout=STATUS_TIMEOUT) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def probe(target):
    name, ip, port = target
    status = fetch_status(ip, port) if port else None
    # A STRINGS answer proves the host is up; only ping when it didn't answer.
    up = True if status is not None else ping(ip)
    return name, up, status


# --- storage ----------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL, target TEXT, up INTEGER, strings INTEGER, app TEXT, pid INTEGER,
    app_uptime REAL, agent_uptime REAL, temp REAL, throttled TEXT,
    disk REAL, load1 REAL);
CREATE INDEX IF NOT EXISTS samples_tt ON samples(target, ts);
CREATE TABLE IF NOT EXISTS events (
    ts REAL, target TEXT, kind TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
"""


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def sample(self, ts, name, up, s):
        s = s or {}
        with self.lock:
            self.db.execute(
                "INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, name, int(up), int(bool(s)), s.get("app"), s.get("pid"),
                 s.get("app_uptime_s"), s.get("agent_uptime_s"), s.get("cpu_temp"),
                 s.get("throttled"), (s.get("disk") or {}).get("percent"),
                 (s.get("loadavg") or [None])[0]))

    def event(self, ts, name, kind, detail=""):
        with self.lock:
            self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (ts, name, kind, detail))
            self.db.commit()
        print(f"{time.strftime('%m-%d %H:%M:%S', time.localtime(ts))} {name} {kind} {detail}",
              flush=True)

    def commit(self):
        with self.lock:
            self.db.commit()

    def prune(self, now):
        with self.lock:
            self.db.execute("DELETE FROM samples WHERE ts < ?", (now - KEEP_SAMPLES_DAYS * 86400,))
            self.db.execute("DELETE FROM events WHERE ts < ?", (now - KEEP_EVENTS_DAYS * 86400,))
            self.db.commit()

    def query(self, sql, args):
        with self.lock:
            cur = self.db.execute(sql, args)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]


# --- the watch --------------------------------------------------------------

class TargetState:
    def __init__(self, name, ip, port):
        self.name, self.ip, self.port = name, ip, port
        self.up = None            # None until the first verdict
        self.strings = None
        self.fails = 0
        self.status = None
        self.last_seen = None
        self.hot = False
        self.disk_full = False

    def public(self):
        s = self.status or {}
        return {
            "name": self.name, "ip": self.ip, "port": self.port,
            "up": self.up, "strings": self.strings, "last_seen": self.last_seen,
            "app": s.get("app"), "pid": s.get("pid"),
            "app_uptime_s": s.get("app_uptime_s"),
            "agent_uptime_s": s.get("agent_uptime_s"),
            "hostname": s.get("hostname"),
            "cpu_temp": s.get("cpu_temp"), "throttled": s.get("throttled"),
            "disk_percent": (s.get("disk") or {}).get("percent"),
            "version": (s.get("versions") or {}).get(s.get("app") or ""),
        }


class Watch:
    def __init__(self, store, targets):
        self.store = store
        self.targets = [TargetState(*t) for t in targets]
        self.lock = threading.Lock()
        self.started = time.time()
        self.last_poll = None
        self.pool = ThreadPoolExecutor(max_workers=len(self.targets))

    def poll_once(self):
        now = time.time()
        results = {name: (up, st) for name, up, st in
                   self.pool.map(probe, [(t.name, t.ip, t.port) for t in self.targets])}
        with self.lock:
            for t in self.targets:
                up, st = results[t.name]
                self._judge(t, now, up, st)
                self.store.sample(now, t.name, up, st)
            self.last_poll = now
        self.store.commit()

    def _judge(self, t, now, up, st):
        ev = lambda kind, detail="": self.store.event(now, t.name, kind, detail)
        first = t.up is None

        if up:
            t.fails = 0
            t.last_seen = now
            if t.up is False:
                ev("online")
            elif first:
                ev("watching", "up")
            t.up = True
        else:
            t.fails += 1
            if t.up and t.fails >= OFFLINE_AFTER:
                ev("offline")
                t.up = False
            elif first:
                ev("watching", "down")
                t.up = False

        if not t.port or not up:
            return        # keep the last-known status: comparing against it after an
                          # outage shows a reboot (STRINGS uptime reset) and app changes

        # Host is up and should run STRINGS.
        if st is None:
            if t.strings:
                ev("strings_down")
            t.strings = False
            return
        if t.strings is False and not first:
            ev("strings_up")
        t.strings = True

        old = t.status
        if old:
            if (st.get("agent_uptime_s") or 0) < (old.get("agent_uptime_s") or 0):
                ev("strings_restarted")
            if st.get("app") != old.get("app"):
                ev("app_changed", f"{old.get('app')} -> {st.get('app')}")
            elif st.get("app") and (st.get("pid") != old.get("pid")
                                    or (st.get("app_uptime_s") or 0) < (old.get("app_uptime_s") or 0)):
                ev("app_restarted", f"{st.get('app')} pid {old.get('pid')} -> {st.get('pid')}")
            if st.get("throttled") != old.get("throttled"):
                ev("throttle", f"{old.get('throttled')} -> {st.get('throttled')}")

        temp = st.get("cpu_temp")
        if temp is not None:
            if not t.hot and temp >= TEMP_HOT_C:
                t.hot = True
                ev("hot", f"{temp:.1f} C")
            elif t.hot and temp < TEMP_COOL_C:
                t.hot = False
                ev("cooled", f"{temp:.1f} C")
        disk = (st.get("disk") or {}).get("percent")
        if disk is not None:
            if not t.disk_full and disk >= DISK_FULL_PCT:
                t.disk_full = True
                ev("disk_full", f"{disk:.0f}%")
            elif t.disk_full and disk < DISK_FULL_PCT - 2:
                t.disk_full = False
                ev("disk_ok", f"{disk:.0f}%")
        t.status = st

    def snapshot(self):
        with self.lock:
            return {
                "watchtower": local_stats() | {"watching_since": self.started,
                                               "last_poll": self.last_poll,
                                               "poll_seconds": POLL_SECONDS},
                "targets": [t.public() for t in self.targets],
            }

    def run(self):
        self.store.event(time.time(), "WATCHTOWER", "started", f"v{VERSION}")
        last_prune = 0
        while True:
            t0 = time.time()
            try:
                self.poll_once()
            except Exception as e:          # never let one bad poll stop the watch
                print(f"poll error: {e!r}", flush=True)
            if t0 - last_prune > 86400:
                self.store.prune(t0)
                last_prune = t0
            time.sleep(max(1, POLL_SECONDS - (time.time() - t0)))


# --- HTTP -------------------------------------------------------------------

def make_handler(watch, store):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            try:
                hours = float(q.get("hours", 24))
                limit = min(int(q.get("limit", 500)), 5000)
            except ValueError:
                return self._send(400, {"error": "bad number"})
            since = time.time() - hours * 3600
            if u.path == "/status":
                return self._send(200, watch.snapshot())
            if u.path == "/events":
                sql, args = "SELECT * FROM events WHERE ts >= ?", [since]
                if "target" in q:
                    sql += " AND target = ?"
                    args.append(q["target"].upper())
                sql += " ORDER BY ts DESC LIMIT ?"
                args.append(limit)
                return self._send(200, store.query(sql, args))
            if u.path == "/history":
                if "target" not in q:
                    return self._send(400, {"error": "target required"})
                return self._send(200, store.query(
                    "SELECT * FROM samples WHERE target = ? AND ts >= ? ORDER BY ts LIMIT ?",
                    [q["target"].upper(), since, limit]))
            self._send(404, {"error": "not found"})

    return Handler


def main():
    store = Store(DB_PATH)
    watch = Watch(store, load_targets())
    server = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), make_handler(watch, store))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    watch.run()


if __name__ == "__main__":
    main()
