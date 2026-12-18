# WATCHTOWER

The always-on fleet watch for the McBrain CRT fleet. Runs 24/7 on its own
Raspberry Pi 5 (NVMe, RTC battery, own outlet), outside the nightly
power-strip cut that takes the rest of the fleet down.

Every 30 s it pings each fleet host and reads each STRINGS supervisor's
`/status`, keeps samples in SQLite (`/var/lib/watchtower/watchtower.db`,
90 days) and logs events (2 years):

| event | meaning |
|---|---|
| `offline` / `online` | host stopped/started answering (2 missed polls = offline) |
| `strings_down` / `strings_up` | host answers ping but STRINGS doesn't (or recovered) |
| `strings_restarted` | STRINGS uptime went backwards (reboot or service restart) |
| `app_changed` | assigned app switched |
| `app_restarted` | same app, new PID or uptime reset (crash or restart) |
| `throttle` | `vcgencmd get_throttled` status changed |
| `hot` / `cooled` | crossed 80 C / back under 75 C |
| `disk_full` / `disk_ok` | root disk crossed 90% |

## HTTP API (port 8430, no auth, trusted LAN only)

- `GET /status` - WATCHTOWER's own health + every target's latest state
- `GET /events?hours=24&limit=500&target=P3`
- `GET /history?target=QUAD&hours=6`

## Install

```
sudo git clone https://github.com/LawtonBarnes/watchtower /opt/watchtower
sudo cp /opt/watchtower/watchtower.service /etc/systemd/system/
sudo systemctl enable --now watchtower
```

Targets are built into `watchtower.py`; a `settings.ini` with a
`[targets]` section (`NAME = ip[:strings_port]`, no port = ping only)
replaces the list.

## Desk screen (temporary)

`screen.py` draws a status dashboard on the local monitor (tty7, direct
`/dev/fb0`, 1024x768): this node's health, the USB bus (SDR dongles in green,
NEW/GONE flags for 10 min after a plug/unplug), install status of the services
in `[screen] services = ...` (settings.ini, space-separated), the watcher's
view of the fleet and the latest events. Back/Esc toggles ABOUT.
Ctrl+Alt+F1 = terminal, Alt+F7 = back.

```
sudo apt install python3-pygame python3-numpy python3-evdev
sudo cp /opt/watchtower/watchtower-screen.service /etc/systemd/system/
sudo systemctl enable --now watchtower-screen
```
