#!/usr/bin/env python3
"""WATCHTOWER desk screen -- temporary "it's alive" dashboard for the Eyoyo
1024x768 monitor while WATCHTOWER sits on the desk getting its USB gear.

Shows this node's health, the USB bus (SDR dongles highlighted, NEW/GONE
flagged as things get plugged in), the services being installed, the fleet
watcher's latest view of every host, and the last events.

Runs on tty7 as watchtower-screen.service (direct /dev/fb0 + headless pygame +
evdev, same pattern as AMBIENCE / RADIO GA GA). Only draws while tty7 is the
active VT: Ctrl+Alt+F1 = terminal, Alt+F7 = back to the screen.

Keys: Back/Esc/Backspace toggles ABOUT.
Usage: screen.py              run on the console
       screen.py --snapshot F render one frame to a PNG and exit
"""
import configparser, datetime, fcntl, json, mmap, os, re, selectors, signal, socket
import subprocess, sys, time, urllib.request
from pathlib import Path

import numpy as np

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
import pygame  # noqa: E402

VERSION = "0.1"
BASE = Path(__file__).resolve().parent
FONT_PATH = BASE / "VCR_OSD_MONO_1.001.ttf"
LOGO_PATH = BASE / "metalshop-logo.png"
VT_NAME = "tty7"
API = "http://127.0.0.1:8430"

W, H = 1024, 768
MX, MY = 28, 22
ORANGE = (0xFF, 0xA5, 0x00)
WHITE = (255, 255, 255)
GREY = (0x90, 0x90, 0x90)
DIM = (0x48, 0x48, 0x48)
GREEN = (0x30, 0xFF, 0x30)
RED = (0xFF, 0x30, 0x30)
YELLOW = (0xFF, 0xFF, 0x00)
CYAN = (0x00, 0xFF, 0xFF)
BLACK = (0, 0, 0)

# USB IDs worth calling out (vendor:product -> label)
SDR_IDS = {
    "0bda:2838": "RTL-SDR", "0bda:2832": "RTL-SDR", "0bda:2813": "RTL-SDR",
    "1d50:60a1": "AIRSPY", "1d50:604b": "HACKRF", "1df7:2500": "SDRPLAY",
    "1df7:3000": "SDRPLAY", "1df7:3010": "SDRPLAY", "1df7:3020": "SDRPLAY",
}
DEFAULT_SERVICES = ["watchtower", "watchtower-screen", "readsb", "tar1090", "radiogaga"]
FLAG_SECONDS = 600                     # NEW / GONE tags stay this long
KDSETMODE, KD_TEXT, KD_GRAPHICS = 0x4B3A, 0x00, 0x01


# ---------------------------------------------------------------------------
class FrameBuffer:
    """Direct writer for /dev/fb0 -- same as bars.py / ambience screen.py."""

    def __init__(self, dev="/dev/fb0"):
        sysd = Path("/sys/class/graphics") / Path(dev).name
        self.width, self.height = (int(v) for v in (sysd / "virtual_size").read_text().split(","))
        self.bpp = int((sysd / "bits_per_pixel").read_text())
        self.stride = int((sysd / "stride").read_text())
        self.row_bytes = self.width * self.bpp // 8
        self.fd = os.open(dev, os.O_RDWR)
        self.mm = mmap.mmap(self.fd, self.stride * self.height, mmap.MAP_SHARED,
                            mmap.PROT_WRITE | mmap.PROT_READ)

    def write_surface(self, surface):
        if surface.get_size() != (self.width, self.height):
            # 4:3 canvas onto whatever fb we got: pillarbox, never stretch
            sw, sh = surface.get_size()
            scale = min(self.width / sw, self.height / sh)
            tw, th = int(sw * scale), int(sh * scale)
            out = pygame.Surface((self.width, self.height))
            out.blit(pygame.transform.smoothscale(surface, (tw, th)),
                     ((self.width - tw) // 2, (self.height - th) // 2))
            surface = out
        arr = pygame.surfarray.pixels3d(surface).transpose(1, 0, 2)
        if self.bpp == 16:
            r = arr[:, :, 0].astype(np.uint16) >> 3
            g = arr[:, :, 1].astype(np.uint16) >> 2
            b = arr[:, :, 2].astype(np.uint16) >> 3
            raw = ((r << 11) | (g << 5) | b).astype("<u2").tobytes()
        else:
            a = np.zeros((self.height, self.width, 1), np.uint8)
            raw = np.concatenate([arr[:, :, ::-1], a], axis=2).astype(np.uint8).tobytes()
        del arr
        if self.stride == self.row_bytes:
            self.mm.seek(0); self.mm.write(raw)
        else:
            for y in range(self.height):
                self.mm.seek(y * self.stride)
                self.mm.write(raw[y * self.row_bytes:(y + 1) * self.row_bytes])


# ---------------------------------------------------------------------------
def run(cmd, timeout=3):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def api(path):
    try:
        with urllib.request.urlopen(API + path, timeout=2) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def dur(s):
    if s is None:
        return "-"
    s = int(s)
    d, s = divmod(s, 86400); h, s = divmod(s, 3600); m = s // 60
    if d:
        return f"{d}D{h:02d}H"
    if h:
        return f"{h}H{m:02d}M"
    return f"{m}M"


def ip_addr():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.68.1", 9)); ip = s.getsockname()[0]; s.close()
        return ip
    except OSError:
        return "NO NETWORK"


def mem_used():
    try:
        info = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
        tot, avail = info["MemTotal"], info["MemAvailable"]
        return f"{(tot - avail) / 1048576:.1f} / {tot / 1048576:.1f} GB"
    except (OSError, KeyError, ValueError):
        return "-"


def wifi_signal():
    out = run(["/usr/sbin/iw", "dev", "wlan0", "link"])
    m = re.search(r"signal:\s*(-?\d+)", out)
    return int(m.group(1)) if m else None


def psu_ma():
    try:
        return int.from_bytes(Path("/proc/device-tree/chosen/power/max_current").read_bytes()[:4], "big")
    except OSError:
        return None


def usb_devices():
    """{'vid:pid@bus-dev': (id, name)} minus root hubs."""
    devs = {}
    for line in run(["lsusb"]).splitlines():
        m = re.match(r"Bus (\d+) Device (\d+): ID (\w{4}:\w{4})\s*(.*)", line)
        if not m or m.group(3).startswith("1d6b:"):
            continue
        devs[f"{m.group(3)}@{m.group(1)}-{m.group(2)}"] = (m.group(3), m.group(4).strip())
    return devs


def service_state(unit):
    out = run(["systemctl", "show", unit, "-p", "LoadState,ActiveState,SubState"])
    kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
    if kv.get("LoadState") != "loaded":
        return "NOT INSTALLED", DIM
    a = kv.get("ActiveState", "?")
    if a == "active":
        return "RUNNING", GREEN
    if a in ("activating", "reloading"):
        return a.upper(), YELLOW
    if a == "failed":
        return "FAILED", RED
    return "STOPPED", GREY


def load_services():
    cp = configparser.ConfigParser()
    cp.read(BASE / "settings.ini")
    raw = cp.get("screen", "services", fallback="")
    return raw.split() or DEFAULT_SERVICES


def keyboards():
    from evdev import InputDevice, list_devices, ecodes
    out = []
    for p in list_devices():
        try:
            d = InputDevice(p)
            if ecodes.KEY_ESC in d.capabilities().get(ecodes.EV_KEY, []):
                out.append(d)
            else:
                d.close()
        except OSError:
            pass
    return out


# ---------------------------------------------------------------------------
class Screen:
    def __init__(self):
        pygame.init()
        pygame.display.set_mode((W, H))
        self.canvas = pygame.Surface((W, H))
        f = lambda s: pygame.font.Font(str(FONT_PATH), s)
        self.f_title, self.f_big, self.f_head, self.f_body, self.f_small = f(44), f(30), f(22), f(20), f(17)
        self.about = False
        self.services = load_services()
        try:
            self.logo = pygame.image.load(str(LOGO_PATH)).convert_alpha()
        except (pygame.error, OSError):
            self.logo = None
        # cached data, refreshed on their own clocks
        self.next = {"status": 0, "events": 0, "usb": 0, "local": 0, "svc": 0}
        self.status = None
        self.events = None
        self.local = {}
        self.svc = []
        self.usb_seen = None              # key -> (id, name)
        self.usb_flags = {}               # key -> (kind, ts, id, name)
        self.started = time.time()

    # ---- data ------------------------------------------------------------
    def refresh(self, now):
        n = self.next
        if now >= n["status"]:
            self.status = api("/status"); n["status"] = now + 5
        if now >= n["events"]:
            self.events = api("/events?hours=48&limit=5"); n["events"] = now + 10
        if now >= n["usb"]:
            cur = usb_devices()
            if self.usb_seen is not None:
                for k in cur.keys() - self.usb_seen.keys():
                    self.usb_flags[k] = ("NEW", now, *cur[k])
                for k in self.usb_seen.keys() - cur.keys():
                    self.usb_flags[k] = ("GONE", now, *self.usb_seen[k])
            self.usb_seen = cur
            self.usb_flags = {k: v for k, v in self.usb_flags.items() if now - v[1] < FLAG_SECONDS}
            n["usb"] = now + 2
        if now >= n["local"]:
            self.local = {"ip": ip_addr(), "mem": mem_used(), "wifi": wifi_signal(), "psu": psu_ma()}
            n["local"] = now + 15
        if now >= n["svc"]:
            self.svc = [(u, *service_state(u)) for u in self.services]; n["svc"] = now + 5

    # ---- drawing helpers -------------------------------------------------
    def text(self, font, s, color, x, y, right=False, center=False):
        surf = font.render(str(s), True, color)
        if right:
            x -= surf.get_width()
        elif center:
            x -= surf.get_width() // 2
        self.canvas.blit(surf, (x, y))
        return x + surf.get_width()

    def section(self, title, x, y, w):
        self.text(self.f_head, title, ORANGE, x, y)
        pygame.draw.line(self.canvas, DIM, (x, y + 26), (x + w, y + 26), 1)
        return y + 34

    def row(self, label, value, color, x, y, lw=150):
        self.text(self.f_body, label, GREY, x, y)
        self.text(self.f_body, value, color, x + lw, y)

    # ---- main view -------------------------------------------------------
    def render(self, now_dt):
        now = time.time()
        self.refresh(now)
        c = self.canvas
        c.fill(BLACK)
        if self.about:
            self.render_about()
            return
        # header
        self.text(self.f_title, "WATCHTOWER", ORANGE, MX, MY)
        self.text(self.f_small, "DESK SCREEN " + VERSION, DIM, MX + 2, MY + 46)
        self.text(self.f_big, now_dt.strftime("%a %b %d").upper(), WHITE, W - MX, MY, right=True)
        self.text(self.f_big, now_dt.strftime("%I:%M:%S %p").lstrip("0"), WHITE, W - MX, MY + 32, right=True)
        # heartbeat: proves the screen loop itself is alive
        if int(now) % 2 == 0:
            pygame.draw.circle(c, RED, (W // 2 + 60, MY + 22), 7)
        top = MY + 82
        colw = (W - 2 * MX - 30) // 2
        lx, rx = MX, MX + colw + 30
        self.render_node(lx, top, colw, now)
        self.render_usb(rx, top, colw, now)
        y2 = 420
        self.render_fleet(lx, y2, colw, now)
        y3 = self.render_services(rx, y2, colw)
        self.render_events(rx, y3 + 12, colw)

    def render_node(self, x, y, w, now):
        y = self.section("THIS NODE", x, y, w)
        me = (self.status or {}).get("watchtower") or {}
        if not me:
            # still show local facts when the watcher API is down
            try:
                me["cpu_temp"] = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
                me["uptime_s"] = float(Path("/proc/uptime").read_text().split()[0])
            except (OSError, ValueError):
                pass
        L = self.local
        t = me.get("cpu_temp")
        tc = GREEN if t is not None and t < 65 else YELLOW if t is not None and t < 80 else RED
        thr = me.get("throttled")
        rtc = me.get("rtc_battery_v")
        wifi = L.get("wifi")
        wc = GREY if wifi is None else GREEN if wifi > -60 else YELLOW if wifi > -72 else RED
        psu = L.get("psu")
        rows = [
            ("ADDRESS", L.get("ip", "-"), WHITE),
            ("UPTIME", dur(me.get("uptime_s")), WHITE),
            ("CPU TEMP", f"{t:.1f} C" if t is not None else "-", tc),
            ("POWER", thr or "-", GREEN if thr == "OK" else RED if thr else GREY),
            ("PSU", f"{psu / 1000:.0f} A MAX" if psu else "-", GREEN if psu and psu >= 5000 else YELLOW),
            ("MEMORY", L.get("mem", "-"), WHITE),
            ("NVME", f"{me['disk_percent']:.1f}% USED" if me.get("disk_percent") is not None else "-", WHITE),
            ("RTC BATT", f"{rtc:.2f} V" if rtc else "-", GREEN if rtc and rtc > 2.8 else YELLOW),
            ("WIFI", f"{wifi} DBM" if wifi is not None else "-", wc),
        ]
        for label, val, col in rows:
            self.row(label, val, col, x, y); y += 26

    def render_services(self, x, y, w):
        y = self.section("SERVICES", x, y, w)
        for unit, state, col in self.svc:
            self.text(self.f_small, unit.upper(), DIM if col == DIM else WHITE, x, y)
            self.text(self.f_small, state, col, x + w, y, right=True)
            y += 23
        return y

    def render_usb(self, x, y, w, now):
        y = self.section("USB", x, y, w)
        devs = dict(self.usb_seen or {})
        gone = {k: (v[2], v[3]) for k, v in self.usb_flags.items() if v[0] == "GONE"}
        n_sdr = sum(1 for vid, _ in devs.values() if vid in SDR_IDS)
        self.text(self.f_body, f"{len(devs)} DEVICES", WHITE, x, y)
        self.text(self.f_body, f"{n_sdr} SDR", GREEN if n_sdr else GREY, x + w, y, right=True)
        y += 32
        items = [(k, v, False) for k, v in sorted(devs.items(), key=lambda kv: kv[0].split("@")[1])]
        items += [(k, v, True) for k, v in gone.items()]
        cw = self.f_small.size("M")[0]
        for k, (vid, name), is_gone in items[:10]:
            flag = self.usb_flags.get(k)
            sdr = SDR_IDS.get(vid)
            if is_gone:
                col, tag = RED, "GONE"
            elif flag and flag[0] == "NEW":
                col, tag = YELLOW, "NEW"
            else:
                col, tag = (GREEN if sdr else WHITE), ""
            right = vid if not tag or (tag == "NEW" and int(now) % 2) else tag
            self.text(self.f_small, right, col if right == tag else DIM, x + w, y, right=True)
            label = (sdr + " " if sdr else "") + (name or vid).upper()
            self.text(self.f_small, label[:(w - 10 * cw) // cw], col, x, y)
            y += 24
        if not items:
            self.text(self.f_body, "NOTHING PLUGGED IN", GREY, x, y)

    def render_fleet(self, x, y, w, now):
        y = self.section("FLEET WATCH", x, y, w)
        st = self.status
        if not st:
            self.text(self.f_body, "WATCHER API NOT ANSWERING", RED, x, y)
            return
        me = st.get("watchtower") or {}
        age = now - (me.get("last_poll") or 0)
        self.text(self.f_small, "LAST POLL", GREY, x, y)
        self.text(self.f_small, f"{int(age)}S AGO", GREEN if age < 75 else RED, x + 110, y)
        self.text(self.f_small, "WATCHING " + dur(now - (me.get("watching_since") or now)), GREY,
                  x + w, y, right=True)
        y += 28
        for t in st.get("targets", []):
            up = t.get("up")
            pygame.draw.circle(self.canvas, GREEN if up else RED, (x + 7, y + 10), 6)
            self.text(self.f_body, t["name"], WHITE if up else RED, x + 22, y)
            if not up:
                self.text(self.f_small, "DOWN " + dur(now - t["last_seen"]) if t.get("last_seen") else "DOWN",
                          RED, x + w, y + 2, right=True)
            elif t.get("strings"):
                app = (t.get("app") or "IDLE").upper()
                ver = t.get("version")
                self.text(self.f_small, f"{app} {ver}" if ver and t.get("app") else app, CYAN, x + 125, y + 2)
                tt = t.get("cpu_temp")
                if tt is not None:
                    self.text(self.f_small, f"{tt:.0f}C", GREEN if tt < 70 else YELLOW,
                              x + w - 80, y + 2, right=True)
                self.text(self.f_small, dur(t.get("app_uptime_s")), GREY, x + w, y + 2, right=True)
            elif t.get("strings") is False:
                self.text(self.f_small, "STRINGS DOWN", YELLOW, x + 125, y + 2)
            else:
                self.text(self.f_small, "PING OK", GREY, x + 125, y + 2)
            y += 28

    def render_events(self, x, y, w):
        y = self.section("EVENTS", x, y, w)
        ev = self.events
        if ev is None:
            self.text(self.f_body, "-", GREY, x, y)
            return
        if not ev:
            self.text(self.f_body, "QUIET", GREY, x, y)
            return
        colors = {"offline": RED, "online": GREEN, "strings_down": YELLOW, "strings_up": GREEN,
                  "hot": RED, "throttle": RED, "disk_full": RED}
        for e in ev[:5]:
            ts = datetime.datetime.fromtimestamp(e["ts"])
            self.text(self.f_small, ts.strftime("%I:%M%p").lstrip("0")[:-1], GREY, x, y)
            self.text(self.f_small, e["target"], WHITE, x + 75, y)
            self.text(self.f_small, e["kind"].replace("_", " ").upper()[:20],
                      colors.get(e["kind"], CYAN), x + 175, y)
            y += 26

    # ---- ABOUT -----------------------------------------------------------
    def render_about(self):
        self.text(self.f_big, f"WATCHTOWER {VERSION}", ORANGE, W // 2, 48, center=True)
        rows = [("SCREEN", "TEMPORARY DESK DASHBOARD"),
                ("DISPLAY", "EYOYO 14IN 1024X768"),
                ("WATCHER API", f"{self.local.get('ip', '-')}:8430"),
                ("TERMINAL", "CTRL+ALT+F1"),
                ("BACK HERE", "ALT+F7"),
                ("SERVICES", " ".join(s.upper() for s in self.services[:2])),
                ("", " ".join(s.upper() for s in self.services[2:]))]
        f = pygame.font.Font(str(FONT_PATH), 26)
        lh = 38
        y = 150
        for label, val in rows:
            if label:
                s = f.render(label, True, ORANGE)
                self.canvas.blit(s, (W // 2 - 20 - s.get_width(), y))
            self.canvas.blit(f.render(val, True, WHITE), (W // 2 + 20, y))
            y += lh
        if self.logo:
            self.canvas.blit(self.logo, ((W - self.logo.get_width()) // 2, H - 48 - self.logo.get_height()))


# ---------------------------------------------------------------------------
def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--snapshot":
        s = Screen()
        s.about = bool(os.environ.get("WT_ABOUT"))
        s.render(datetime.datetime.now())
        pygame.image.save(s.canvas, sys.argv[2])
        return
    from evdev import ecodes
    running = [True]
    signal.signal(signal.SIGTERM, lambda *_: running.__setitem__(0, False))
    signal.signal(signal.SIGINT, lambda *_: running.__setitem__(0, False))
    s = Screen()
    fb = FrameBuffer()
    tty = None
    try:
        tty = os.open("/dev/tty", os.O_RDWR)
        fcntl.ioctl(tty, KDSETMODE, KD_GRAPHICS)
    except OSError:
        tty = None
    sel = selectors.DefaultSelector()
    devs, last_scan = [], 0
    try:
        while running[0]:
            if time.time() - last_scan > 30:
                for d in devs:
                    try:
                        sel.unregister(d); d.close()
                    except Exception:
                        pass
                devs = keyboards()
                for d in devs:
                    sel.register(d, selectors.EVENT_READ)
                last_scan = time.time()
            try:
                active = Path("/sys/class/tty/tty0/active").read_text().strip() == VT_NAME
            except OSError:
                active = True
            if active:
                s.render(datetime.datetime.now())
                fb.write_surface(s.canvas)
            for key, _ in sel.select(timeout=1.0):
                try:
                    for e in key.fileobj.read():
                        if e.type == ecodes.EV_KEY and e.value == 1 and active and \
                                e.code in (ecodes.KEY_BACK, ecodes.KEY_ESC, ecodes.KEY_BACKSPACE):
                            s.about = not s.about
                except OSError:
                    last_scan = 0
    finally:
        if tty is not None:
            try:
                fcntl.ioctl(tty, KDSETMODE, KD_TEXT)
                os.write(tty, b"\033[2J\033[H")
            except OSError:
                pass
            os.close(tty)


if __name__ == "__main__":
    main()
