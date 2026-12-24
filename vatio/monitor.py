"""Lightweight rule checks and profile prediction (no AI needed; AI assistant is optional)."""

import os
import re
import statistics
import time
from collections import deque
from pathlib import Path

from vatio import core
from vatio.config import EVENTS_FILE, HISTORY_FILE, STATE_DIR, append_jsonl, read_jsonl
from vatio.names import app_label

POWER_LOG = STATE_DIR / "power.jsonl"
CRASH_DIRS = ("/var/crash", "/var/lib/systemd/coredump")


def _fmt(x, dec=1):
    return f"{x:.{dec}f}"


def crash_exe(path):
    """Extract executable name from an apport .crash or systemd-coredump filename."""
    name = Path(path).name
    if name.endswith(".crash"):        # _usr_libexec_tracker-extract-3.1000.crash
        stem = name.rsplit(".", 2)[0]
        m = re.match(r"^_(?:usr_local_s?bin|usr_libexec|usr_s?bin|s?bin)_(.+)$", stem)
        return m.group(1) if m else stem.split("_")[-1]
    if name.startswith("core."):       # core.<comm>.<uid>.<boot>.<pid>.<ts>.zst
        parts = name.split(".")
        return parts[1] if len(parts) > 1 else ""
    return ""


def _median(xs):
    s = sorted(xs)
    return s[len(s) // 2] if s else None


class Monitor:
    def __init__(self):
        self.power = deque(maxlen=720)          # (ts, watts, profile) ~1h at 5s
        self.last_cpu = {}                      # key -> (ts, usec)
        self.last_ctxt = {}                     # key -> (ts, switches)
        self.last_io = {}                       # key -> (ts, bytes)
        self.cpu_pct = {}                       # key -> % of one core
        self.wakeups_s = {}                     # key -> voluntary context switches / s
        self.io_rate_bps = {}                   # key -> disk/io bytes per second
        self.est_watts = {}                     # key -> estimated watts
        self.impact_score = {}                  # key -> composite energy impact score
        self.impact_tier = {}                   # key -> high | medium | low
        self.focus = {}                         # key -> last focused ts
        self.cooldown = {}                      # alert kind -> ts
        self.dgpu_since = None
        self.prev_on_battery = None
        self.crash_seen = self._crash_files()
        self.units = []
        self.groups = {}
        self.containers = []
        self.dgpu = {"present": False, "awake": False, "vendor": "Discrete", "users": []}
        self.containers_ts = 0
        self.units_ts = 0

    # ---------------------------------------------------- sampling

    def sample(self, profile_id):
        """Cheap sysfs/procfs telemetry: battery, RAM, and discrete GPU status."""
        now = time.time()
        self.bat = core.battery_status()
        self.mem = core.mem_status()
        self.dgpu = core.dgpu_status()
        if self.bat["on_battery"] and self.bat["watts"] is not None:
            self.power.append((now, self.bat["watts"], profile_id))
        return self.bat

    def sample_units(self):
        """Scan user cgroups and compute CPU%, wakeups/s, and energy impact."""
        now = time.time()
        self.units = core.scan_units()
        self.groups = core.apps_grouped(self.units)
        dgpu_users = {u.lower() for u in (self.dgpu.get("users") or [])}
        for key, g in self.groups.items():
            prev = self.last_cpu.get(key)
            if prev and now > prev[0]:
                self.cpu_pct[key] = max(0.0, (g["cpu_usec"] - prev[1]) / 1e4 / (now - prev[0]))
            self.last_cpu[key] = (now, g["cpu_usec"])

            prev_c = self.last_ctxt.get(key)
            if prev_c and now > prev_c[0]:
                self.wakeups_s[key] = max(0.0, (g["ctxt_switches"] - prev_c[1]) / (now - prev_c[0]))
            self.last_ctxt[key] = (now, g["ctxt_switches"])

            prev_io = self.last_io.get(key)
            io_b = g.get("io_bytes", 0)
            if prev_io and now > prev_io[0]:
                self.io_rate_bps[key] = max(0.0, (io_b - prev_io[1]) / (now - prev_io[0]))
            self.last_io[key] = (now, io_b)

            cpu = self.cpu_pct.get(key, 0.0)
            wake = self.wakeups_s.get(key, 0.0)
            score = cpu + wake / 80.0 + (25.0 if key in dgpu_users else 0.0)
            self.impact_score[key] = score
            self.impact_tier[key] = "high" if score >= 15 else ("medium" if score >= 3 else "low")
        self.units_ts = now

    def io_busy_keys(self, threshold_bps=256 * 1024):
        return {k for k, rate in self.io_rate_bps.items() if rate >= threshold_bps}

    def sample_containers(self):
        self.containers = core.list_containers()
        self.containers_ts = time.time()

    def top_consumers(self, n=5):
        items = [(k, v) for k, v in self.cpu_pct.items() if k in self.groups and not self.groups[k]["frozen"]]
        return sorted(items, key=lambda kv: -kv[1])[:n]

    def note_focus(self, key):
        if key:
            self.focus[key] = time.time()

    def recent_apps(self, minutes=15):
        lim = time.time() - minutes * 60
        keys = {k for k, t in self.focus.items() if t >= lim}
        return keys or {k for k, g in self.groups.items() if g["kind"] == "app" and not g["frozen"]}

    # ---------------------------------------------------- rules

    def _can(self, kind, minutes):
        if time.time() - self.cooldown.get(kind, 0) < minutes * 60:
            return False
        self.cooldown[kind] = time.time()
        return True

    @staticmethod
    def _crash_files():
        out = set()
        for d in CRASH_DIRS:
            try:
                out |= {os.path.join(d, f) for f in os.listdir(d)
                        if f.endswith((".crash", ".zst", ".lz4", ".xz")) or f.startswith("core.")}
            except OSError:
                pass
        return {f: os.path.getmtime(f) for f in out if os.path.exists(f)}

    def check(self, cfg, profile_id):
        """Return list of events {type, title, body, actions: [(label, action)]}."""
        m, ev, now = cfg["monitor"], [], time.time()
        bat = self.bat

        # AC / battery transition
        if self.prev_on_battery is not None and bat["on_battery"] != self.prev_on_battery:
            ev.append({"type": "unplugged" if bat["on_battery"] else "plugged", "title": "", "body": "",
                       "actions": []})
        self.prev_on_battery = bat["on_battery"]

        # Discrete GPU awake on battery
        if bat["on_battery"] and self.dgpu["awake"]:
            self.dgpu_since = self.dgpu_since or now
            if m["alert_dgpu"] and now - self.dgpu_since > 45 and self._can("dgpu", 20):
                vendor = self.dgpu.get("vendor", "Discrete")
                who = ", ".join(app_label(u.lower()) for u in self.dgpu["users"]) or "a system process"
                sleepable = [u.lower() for u in self.dgpu["users"] if u.lower() in self.groups][:2]
                acts = [(f"Sleep {app_label(u)}", {"type": "freeze", "app": u}) for u in sleepable]
                ev.append({"type": "dgpu", "title": f"{vendor} GPU is awake on battery",
                           "body": f"Used by: {who}. Usually adds 5–8 W.", "actions": acts})
        else:
            self.dgpu_since = None

        # High power draw compared to this profile's recent median
        span = now - self.power[0][0] if self.power else 0
        if m["alert_power"] and bat["on_battery"] and span > 600:
            same = [w for t, w, p in self.power if p == profile_id and now - t < 1800]
            recent = [w for t, w, p in self.power if now - t < 150]
            base, cur = _median(same), _median(recent)
            if base and cur and len(same) >= 10 and len(recent) >= 2 and cur > base * 1.6 and cur > base + 3 and self._can("power", 15):
                top = self.top_consumers(3)
                body = f"Drawing {_fmt(cur)} W now; typical for this profile is {_fmt(base)} W."
                if top:
                    body += " Top apps: " + ", ".join(f"{app_label(k)} ({v:.0f}%)" for k, v in top) + "."
                acts = [(f"Sleep {app_label(k)}", {"type": "freeze", "app": k}) for k, _ in top[:1]]
                ev.append({"type": "power", "title": "Higher power draw than usual", "body": body,
                           "actions": acts})

        # Low free RAM
        if m["alert_ram"] and self.mem["avail_pct"] < m.get("ram_alert_pct", 8) and self._can("ram", 20):
            big = sorted(self.groups.values(), key=lambda g: -g["mem"])[:3]
            body = f"{_fmt(self.mem['available'] / 2**30)} GB free. Top memory: " + \
                ", ".join(f"{app_label(g['key'])} ({_fmt(g['mem'] / 2**30)} GB)" for g in big)
            ev.append({"type": "ram", "title": "Running low on RAM", "body": body, "actions": []})

        # App crashes (rate-limited to once per binary every 6h)
        if m["alert_crash"]:
            files = self._crash_files()
            new = [f for f, t in files.items() if self.crash_seen.get(f) != t and t > now - 600]
            self.crash_seen = files
            ignore = tuple(m.get("crash_ignore", []))
            for f in new:
                exe = crash_exe(f)
                if not exe or exe.startswith(ignore) or not self._can(f"crash:{exe}", 360):
                    continue
                ev.append({"type": "crash", "title": f"{app_label(exe)} crashed",
                           "body": "Click to diagnose in terminal.", "actions": [], "file": f, "exe": exe})
                break

        # Low battery while on Normal profile
        low_pct = int(m.get("low_bat_pct", 20))
        if bat["on_battery"] and (bat["percent"] or 100) <= low_pct and profile_id == "normal" and self._can("low", 30):
            ev.append({"type": "low", "title": f"Battery at {bat['percent']}%",
                       "body": "Still using Normal profile.", "actions": []})

        for e in ev:
            if e["title"]:
                append_jsonl(EVENTS_FILE, {"ts": now, "type": e["type"], "title": e["title"], "body": e["body"]})
        return ev

    # ---------------------------------------------------- idle apps

    def idle_apps(self, cfg, profile, minutes):
        protected = set(cfg.get("protected_apps", [])) | set(profile.get("keep_apps", []))
        per_app = cfg.get("app_idle_timeouts") or {}
        now = time.time()
        out = []
        for k, g in self.groups.items():
            if g["kind"] != "app" or g["frozen"] or k in protected:
                continue
            app_mins = per_app.get(k, minutes)
            if not app_mins or app_mins <= 0:
                continue
            lim = now - app_mins * 60
            if k in self.focus and self.focus.get(k, 0) < lim:
                out.append(k)
        return out


# ---------------------------------------------------- profile prediction

def _jaccard(a, b):
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a | b else 0.0


def predict_profile(cfg, apps, on_battery=True):
    """Best non-Normal profile for currently active apps. Returns (profile, reason) or (None, '')."""
    hist = [h for h in read_jsonl(HISTORY_FILE, 400) if h.get("profile") != "normal"]
    now = time.time()
    apps = set(apps)
    best, best_score, reason = None, 0.0, ""
    for p in cfg["profiles"]:
        if p["id"] == "normal":
            continue
        score, uses = 0.0, 0
        for h in hist:
            if h["profile"] == p["id"] and h.get("on_battery", True) == on_battery:
                age_days = (now - h["ts"]) / 86400
                score += _jaccard(apps, h.get("apps", [])) / (1 + age_days / 7)
                uses += 1
        keep = set(p.get("keep_apps", [])) | set(cfg.get("protected_apps", []))
        if p.get("freeze_others"):
            missing = apps - keep
            if missing:
                score -= 2.0 * len(missing)      # would sleep an app currently in use
            elif apps:
                score += 0.8
        else:
            score += 0.5                         # keeps all apps running: always safe
        if score > best_score:
            best, best_score = p, score
            reason = (f"used {uses} times with similar apps" if uses
                      else "keeps your currently active apps running")
    return (best, reason) if best_score >= 0.5 else (None, "")


def profile_power_stats(days=30):
    """Median power draw (W) per profile on battery over recent history."""
    lim = time.time() - days * 86400
    by = {}
    for r in read_jsonl(POWER_LOG, 5000):
        if r.get("ts", 0) >= lim and r.get("w"):
            by.setdefault(r["profile"], []).append(r["w"])
    return {p: {"w": round(statistics.median(ws), 2), "n": len(ws)} for p, ws in by.items()}
