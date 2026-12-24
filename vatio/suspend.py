"""Suspend drain tracker and s2idle / suspend-then-hibernate diagnostics (Phase 3.3)."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from gi.repository import GLib

from vatio.config import STATE_DIR, append_jsonl, read_jsonl
from vatio.providers.base import dbus_call, read_sysfs

SUSPEND_LOG = STATE_DIR / "suspend.jsonl"
SUSPEND_PENDING = STATE_DIR / "suspend_pending.json"

# Thresholds above which s2idle drain is considered abnormal
ABNORMAL_WATTS = 0.60
ABNORMAL_PCT_PER_HR = 1.50


def suspend_history(last=30):
    return read_jsonl(SUSPEND_LOG, last=last)


def suspend_summary(records=None):
    recs = records if records is not None else suspend_history(50)
    if not recs:
        return None
    latest = recs[-1]
    watts_list = [r["watts_avg"] for r in recs if r.get("watts_avg") is not None]
    pct_list = [r["pct_per_hour"] for r in recs if r.get("pct_per_hour") is not None]
    return {
        "count": len(recs),
        "latest": latest,
        "median_watts": round(sorted(watts_list)[len(watts_list) // 2], 2) if watts_list else None,
        "median_pct_per_hour": round(sorted(pct_list)[len(pct_list) // 2], 2) if pct_list else None,
    }


def _mem_sleep_mode():
    txt = read_sysfs("/sys/power/mem_sleep", "") or ""
    for tok in txt.split():
        if tok.startswith("[") and tok.endswith("]"):
            return tok.strip("[]")
    return txt or "unknown"


class SuspendTracker:
    """Tracks battery drain across suspend/resume cycles and checks hibernation readiness."""

    def __init__(self, log_path=None, pending_path=None):
        self.log_path = Path(log_path) if log_path else SUSPEND_LOG
        self.pending_path = Path(pending_path) if pending_path else SUSPEND_PENDING

    def on_prepare_sleep(self, going, bat):
        """Call on logind PrepareForSleep(True/False). Returns new suspend record on wake or None."""
        now = time.time()
        if going:
            snap = {
                "ts": now,
                "energy_wh": bat.get("energy_wh"),
                "percent": bat.get("percent"),
                "mem_sleep": _mem_sleep_mode(),
                "on_battery": bool(bat.get("on_battery")),
            }
            try:
                self.pending_path.parent.mkdir(parents=True, exist_ok=True)
                self.pending_path.write_text(json.dumps(snap))
            except OSError:
                pass
            return None

        try:
            snap = json.loads(self.pending_path.read_text())
            self.pending_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            return None

        elapsed_s = now - float(snap.get("ts") or now)
        # Ignore < 5 minute cycles or cycles that started/woke on AC charging
        if elapsed_s < 300 or not bat.get("on_battery"):
            return None

        hours = elapsed_s / 3600.0
        e0, e1 = snap.get("energy_wh"), bat.get("energy_wh")
        p0, p1 = snap.get("percent"), bat.get("percent")
        wh_lost = max(0.0, round(float(e0) - float(e1), 2)) if (e0 is not None and e1 is not None) else None
        pct_lost = max(0.0, round(float(p0) - float(p1), 1)) if (p0 is not None and p1 is not None) else None

        watts_avg = round(wh_lost / hours, 2) if wh_lost is not None else None
        pct_per_hour = round(pct_lost / hours, 2) if pct_lost is not None else None
        abnormal = bool(
            (watts_avg is not None and watts_avg > ABNORMAL_WATTS)
            or (pct_per_hour is not None and pct_per_hour > ABNORMAL_PCT_PER_HR)
        )

        rec = {
            "ts_sleep": int(snap["ts"]),
            "ts_wake": int(now),
            "hours": round(hours, 2),
            "mem_sleep": snap.get("mem_sleep", "unknown"),
            "wh_lost": wh_lost,
            "pct_lost": pct_lost,
            "watts_avg": watts_avg,
            "pct_per_hour": pct_per_hour,
            "abnormal": abnormal,
        }
        append_jsonl(self.log_path, rec, keep=500)
        return rec

    def backfill_from_upower(self, full_wh=None):
        """Infer long discharge-free gaps from UPower battery history if log is empty."""
        if self.log_path.exists():
            return 0
        try:
            devs = dbus_call(
                "org.freedesktop.UPower", "/org/freedesktop/UPower", "org.freedesktop.UPower",
                "EnumerateDevices", None, "(ao)", system=True, timeout=2000,
            )[0]
            bat_path = next((d for d in devs if "battery_" in d), None)
            if not bat_path:
                return 0
            hist = dbus_call(
                "org.freedesktop.UPower", bat_path, "org.freedesktop.UPower.Device",
                "GetHistory", GLib.Variant("(suu)", ("charge", 7 * 86400, 500)),
                "(a(udu))", system=True, timeout=2000,
            )[0]
        except Exception:  # noqa: BLE001
            return 0

        # UPower returns newest-first or chronological depending on version; sort chronologically
        pts = sorted((int(ts), float(val), int(state)) for ts, val, state in hist if val > 0)
        added = 0
        for (t0, p0, s0), (t1, p1, s1) in zip(pts, pts[1:]):
            dt_h = (t1 - t0) / 3600.0
            # Long silent gap (>= 2h) where charge dropped while discharging/unknown (likely suspend)
            if dt_h >= 2.0 and s0 in (2, 0) and s1 in (2, 0) and p0 > p1:
                pct_lost = round(p0 - p1, 1)
                pct_hr = round(pct_lost / dt_h, 2)
                wh_lost = round(full_wh * (pct_lost / 100.0), 2) if full_wh else None
                watts_avg = round(wh_lost / dt_h, 2) if wh_lost is not None else None
                abnormal = bool(
                    (watts_avg is not None and watts_avg > ABNORMAL_WATTS)
                    or pct_hr > ABNORMAL_PCT_PER_HR
                )
                append_jsonl(self.log_path, {
                    "ts_sleep": t0,
                    "ts_wake": t1,
                    "hours": round(dt_h, 2),
                    "mem_sleep": _mem_sleep_mode(),
                    "wh_lost": wh_lost,
                    "pct_lost": pct_lost,
                    "watts_avg": watts_avg,
                    "pct_per_hour": pct_hr,
                    "abnormal": abnormal,
                    "inferred": True,
                }, keep=500)
                added += 1
        return added

    @staticmethod
    def diagnostics():
        """Inspect s2idle mode, ACPI wakeups, swap vs RAM, Secure Boot, and suspend-then-hibernate."""
        mem_sleep = _mem_sleep_mode()
        disk_mode = read_sysfs("/sys/power/disk", "") or "disabled"
        states = (read_sysfs("/sys/power/state", "") or "").split()

        # Enabled ACPI wakeups
        wakeups = []
        txt = read_sysfs("/proc/acpi/wakeup", "") or ""
        for line in txt.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and "*enabled" in line:
                wakeups.append(parts[0])

        # RAM & swap
        mem_gb = 0.0
        for line in (read_sysfs("/proc/meminfo", "") or "").splitlines():
            if line.startswith("MemTotal:"):
                mem_gb = round(int(line.split()[1]) / 1024 / 1024, 1)
                break
        swap_gb = 0.0
        try:
            r = subprocess.run(["swapon", "--bytes", "--noheadings", "--raw"],
                               capture_output=True, text=True, timeout=2)
            for line in r.stdout.splitlines():
                cols = line.split()
                if len(cols) >= 3 and cols[2].isdigit():
                    swap_gb += int(cols[2]) / (1024 ** 3)
        except (OSError, subprocess.TimeoutExpired):
            pass
        swap_gb = round(swap_gb, 1)

        secure_boot = None
        if shutil.which("mokutil"):
            try:
                r = subprocess.run(["mokutil", "--sb-state"], capture_output=True, text=True, timeout=2)
                out = (r.stdout + r.stderr).lower()
                if "enabled" in out:
                    secure_boot = True
                elif "disabled" in out:
                    secure_boot = False
            except (OSError, subprocess.TimeoutExpired):
                pass

        hibernate_ok = "disk" in states and "disabled" not in disk_mode and swap_gb >= mem_gb * 0.9
        if hibernate_ok:
            sth_note = "suspend-then-hibernate can work on this machine (check systemd sleep.conf)."
        elif secure_boot:
            sth_note = f"Hibernate disabled (Secure Boot locks down kernel image hibernation; swap {swap_gb} GB / RAM {mem_gb} GB)."
        elif swap_gb < mem_gb:
            sth_note = f"Swap ({swap_gb} GB) is smaller than RAM ({mem_gb} GB); enlarge swap/resume offset to enable suspend-then-hibernate."
        else:
            sth_note = "Kernel hibernation is disabled (`mem_sleep=" + mem_sleep + "`)."

        tools = []
        if shutil.which("turbostat"):
            tools.append("sudo turbostat --Summary --interval 5  # inspect package C-state residency")
        tools.append("cat /proc/acpi/wakeup  # check devices allowed to wake the laptop")
        if os.path.exists("/sys/kernel/debug/amd_pmc"):
            tools.append("sudo cat /sys/kernel/debug/amd_pmc/s0ix_stats  # AMD s2idle residency")
        else:
            tools.append("Intel S0ixSelftestTool (github.com/intel/S0ixSelftestTool)  # S0ix blocker audit")

        return {
            "mem_sleep": mem_sleep,
            "power_states": states,
            "disk_mode": disk_mode,
            "enabled_wakeups": wakeups,
            "ram_gb": mem_gb,
            "swap_gb": swap_gb,
            "secure_boot": secure_boot,
            "hibernate_supported": hibernate_ok,
            "suspend_then_hibernate_note": sth_note,
            "tools": tools,
        }
