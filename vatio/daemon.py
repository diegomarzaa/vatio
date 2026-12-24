"""Background daemon for Vatio. The GNOME Shell extension, desktop window, and CLI talk to it via D-Bus.

Polling cadence: while closed, wakes only every `interval_battery`/`interval_ac` seconds (30s / 2min
by default), reads cheap sysfs/procfs stats, and emits StateChanged only if visible status changes.
While the menu or main window is open, refreshes live every 3s. AC/battery & PowerProfiles changes
arrive via D-Bus signals; suspend/resume arrives via logind `PrepareForSleep`. Window focus,
minimize, and fullscreen events arrive from the GNOME Shell extension (`WindowEvent`).

D-Bus (session): io.github.Vatio  /io/github/Vatio
"""

import json
import math
import os
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Notify", "0.7")
from gi.repository import Gio, GLib, Notify  # noqa: E402

from vatio import actions, advice, ai, audit, core, doctor, tweaks  # noqa: E402
from vatio.config import (CONFIG_FILE, STATE_DIR, append_jsonl, find_profile, load_config,
                          read_state, state_lock)  # noqa: E402
from vatio.experiments import ExperimentRunner  # noqa: E402
from vatio.goal import GoalController  # noqa: E402
from vatio.monitor import POWER_LOG, Monitor, predict_profile, profile_power_stats  # noqa: E402
from vatio.names import app_icon, app_label  # noqa: E402
from vatio.providers import ChargeLimitProvider, ConflictDetector, PowerProfilesProvider  # noqa: E402
from vatio.providers.base import get_bus  # noqa: E402
from vatio.suspend import SuspendTracker, suspend_summary  # noqa: E402
from vatio.telemetry import PowerEstimator  # noqa: E402

BUS_NAME, OBJ_PATH = "io.github.Vatio", "/io/github/Vatio"
XML = """<node><interface name="io.github.Vatio">
  <method name="GetState"><arg type="s" direction="out"/></method>
  <method name="Refresh"/>
  <method name="MenuClosed"/>
  <method name="WindowActive"><arg name="active" type="b" direction="in"/></method>
  <method name="Call"><arg name="action" type="s" direction="in"/><arg type="s" direction="out"/></method>
  <method name="Open"><arg name="what" type="s" direction="in"/></method>
  <method name="Preview"><arg name="profile" type="s" direction="in"/><arg type="s" direction="out"/></method>
  <method name="WindowEvent"><arg name="kind" type="s" direction="in"/><arg type="i" direction="in"/>
    <arg type="b" direction="in"/></method>
  <method name="PowerHistory"><arg type="s" direction="out"/></method>
  <method name="Doctor"><arg type="s" direction="out"/></method>
  <method name="Audit"><arg type="s" direction="out"/></method>
  <method name="TestTweak"><arg name="key" type="s" direction="in"/><arg name="value_json" type="s" direction="in"/>
    <arg type="s" direction="out"/></method>
  <signal name="StateChanged"><arg type="s"/></signal>
</interface></node>"""
QUICK = ("boost", "animations", "dark_style")
QUICK_LABELS = {"boost": "CPU Turbo", "animations": "Animations", "dark_style": "Dark style (OLED)"}
MENU_INTERVAL = 3
DGPU_MUTE = 20 * 60


def _find_launcher():
    exe = shutil.which("vatio")
    if exe:
        return [exe]
    dev_bin = Path(__file__).resolve().parent.parent / "bin" / "vatio"
    if dev_bin.is_file() and os.access(dev_bin, os.X_OK):
        return [str(dev_bin)]
    return [sys.executable, "-m", "vatio"]


def fmt_w(w):
    return f"{w:.1f} W" if w is not None else "— W"


def fmt_h(h, short=True):
    if h is None:
        return ""
    hh, mm = int(h), int(round((h - int(h)) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{hh}:{mm:02d}" if short else (f"{hh}h {mm}m" if hh else f"{mm}m")


class Daemon:
    def __init__(self, loop):
        self.loop = loop
        Notify.init("Vatio")
        self.cfg = load_config()
        self.mon = Monitor()
        self.estimator = PowerEstimator()
        self.suspend = SuspendTracker()
        self.goal = GoalController()
        self.ppd = PowerProfilesProvider()
        self.charge_provider = ChargeLimitProvider()
        self.conflicts = ConflictDetector()

        self.notes = []
        self.conn = None
        self.tweak_vals = {}
        self.alert = None
        self.alert_until = 0
        self.suggestion = None
        self.goal_status = None
        self.advice = []
        self.advice_ts = 0
        self.provider_meta = {}
        self.provider_ts = 0
        self.quick_keys = []
        self.charge_ok = False
        self.charge_managed_externally = False
        self.sysbus = None
        self._sys_subs = []
        self._cfg_reload_timer = 0
        self._refresh_lock = threading.Lock()
        self._refresh_in_flight = False
        self._refresh_pending = False
        self.menu_open = False
        self.window_live_until = 0
        self.timer = 0
        self.panel_sig = None
        self.min_timers = {}            # key -> (timeout id, minimized ts)
        self.dgpu_mute_until = 0
        self.previews = {}
        self.pulse_timer = 0
        self.pulse_last = {}
        self.slept_by_min = set()
        self.unit_key = {}             # cgroup -> app key cache
        self.fullscreen = set()
        self.power_buf = []
        self.stats = profile_power_stats()
        self.inhibit_proc = None
        self.inhibit_watch = 0
        self.work_mode_until = 0       # epoch seconds (>0), -1 = indefinite, 0 = inactive
        self.work_mode_blank = False
        self.rules_paused_until = 0
        self.profile_timer = 0
        self.profile_expires_at = 0
        self.peripherals = []
        self.peripherals_ts = 0

        self.cfg_monitor = Gio.File.new_for_path(str(CONFIG_FILE)).monitor_file(Gio.FileMonitorFlags.NONE, None)
        self.cfg_monitor.connect("changed", self._on_cfg_file_changed)
        self._subscribe_system()

        Gio.bus_own_name(Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
                         self._on_bus, None, lambda *_: (print("Vatio daemon is already running"), loop.quit()))

        core.recover_after_boot()
        self.mon.sample("normal")
        self.suspend.backfill_from_upower(full_wh=self.mon.bat.get("full_wh"))
        self._apply_charge_limit()
        self._sample_units()
        self._refresh_provider_meta()
        self._full_refresh_bg()
        self._schedule_pulse()
        self.tick()

    def _on_cfg_file_changed(self, *_args):
        if self._cfg_reload_timer:
            GLib.Source.remove(self._cfg_reload_timer)
        self._cfg_reload_timer = GLib.timeout_add(300, self._reload_cfg)

    def shutdown(self):
        for attr in ("_cfg_reload_timer", "timer", "pulse_timer"):
            sid = getattr(self, attr, 0)
            if sid:
                GLib.Source.remove(sid)
                setattr(self, attr, 0)
        if self.sysbus and not self.sysbus.is_closed():
            for sid in self._sys_subs:
                try:
                    self.sysbus.signal_unsubscribe(sid)
                except Exception:  # noqa: BLE001
                    pass
        self._sys_subs.clear()
        self._stop_work_mode()
        self._cancel_profile_timer()
        self.loop.quit()
        return False

    def _is_live(self):
        return self.menu_open or time.time() < self.window_live_until

    # ------------------------------------------------------------ system signals

    def _subscribe_system(self):
        try:
            self.sysbus = get_bus(system=True)
        except GLib.Error:
            self.sysbus = None
            return
        self._sys_subs.append(self.sysbus.signal_subscribe(
            "org.freedesktop.UPower", "org.freedesktop.DBus.Properties", "PropertiesChanged",
            None, None, Gio.DBusSignalFlags.NONE,
            lambda *a: GLib.idle_add(self._on_upower_change, a[2], a[5]),
        ))
        for ppd_path in ("/org/freedesktop/UPower/PowerProfiles", "/net/hadess/PowerProfiles"):
            self._sys_subs.append(self.sysbus.signal_subscribe(
                None, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                ppd_path, None, Gio.DBusSignalFlags.NONE,
                lambda *a: GLib.idle_add(self._on_ppd_change, a[5]),
            ))
        self._sys_subs.append(self.sysbus.signal_subscribe(
            "org.freedesktop.login1", "org.freedesktop.login1.Manager", "PrepareForSleep",
            "/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE,
            lambda *a: GLib.idle_add(self._on_sleep, a[5].unpack()[0]),
        ))

    def _on_upower_change(self, path, params):
        _iface, changed, _inv = params.unpack()
        if "OnBattery" in changed:
            self._reschedule(1)
        elif any(k in changed for k in ("ChargeThresholdEnabled", "ChargeEndThreshold")):
            if path and ("battery_" in path or "DisplayDevice" in path):
                self._refresh_provider_meta()
                self._reschedule(1)
        elif "Percentage" in changed and path == "/org/freedesktop/UPower/devices/DisplayDevice":
            try:
                new_pct = int(round(changed["Percentage"]))
            except (TypeError, ValueError):
                new_pct = None
            cur_pct = self.mon.bat.get("percent") if hasattr(self.mon, "bat") else None
            if new_pct is not None and new_pct != cur_pct:
                self._reschedule(1)
        return False

    def _on_ppd_change(self, params):
        _iface, changed, _inv = params.unpack()
        if not any(k in changed for k in ("ActiveProfile", "Actions", "BatteryAware")):
            return False
        if set(changed.keys()) == {"ActiveProfile"} and changed["ActiveProfile"] == self.provider_meta.get("ppd_active"):
            return False
        self._refresh_provider_meta()
        self.emit(force=False)
        return False

    def _on_sleep(self, going):
        bat = core.battery_status()
        rec = self.suspend.on_prepare_sleep(going, bat)
        if not going:
            self._apply_charge_limit()
            self.mon.power.clear()
            if rec and rec.get("abnormal") and self.cfg["monitor"].get("alert_suspend_drain", True):
                w_txt = f"{rec['watts_avg']:.2f} W" if rec.get("watts_avg") is not None else f"{rec['pct_per_hour']:.1f}%/h"
                ev = {
                    "type": "suspend",
                    "title": f"High suspend drain: {w_txt}",
                    "body": (f"Lost {rec.get('pct_lost', 0):.0f}% over {rec.get('hours', 0):.1f}h "
                             f"in {rec.get('mem_sleep', 's2idle')}. Open Vatio for diagnostics."),
                    "actions": [],
                }
                self.alert, self.alert_until = ev, time.time() + 900
                self._notify(ev["title"], ev["body"], [], ev)
            self._reschedule(2)
        return False

    def _apply_charge_limit(self):
        if not self.charge_provider.supported():
            return
        if self.conflicts.owner_of("charge_limit") is not None:
            return
        if read_state().get("top_up") and not self.mon.bat.get("on_battery"):
            return
        lim = self.cfg.get("charge_limit")
        if lim and lim != self.charge_provider.get():
            threading.Thread(target=tweaks.set_many, args=({"charge_limit": lim},), daemon=True).start()

    def _refresh_provider_meta(self):
        ppd_det = self.ppd.details()
        chg_probe = self.charge_provider.probe()
        tools = self.conflicts.detect_tools()
        owners = {}
        for tool in tools:
            for key in tool["owns"]:
                owners.setdefault(key, tool["label"])
        self.charge_ok = bool(chg_probe.available)
        self.charge_managed_externally = "charge_limit" in owners
        self.quick_keys = [k for k in QUICK if tweaks.hardware_available(k) and k not in owners]
        self.provider_meta = {
            "ppd_available": ppd_det["available"],
            "ppd_owner": ppd_det["owner"],
            "ppd_active": ppd_det["active"],
            "ppd_actions": ppd_det["actions"],
            "ppd_battery_aware": ppd_det["battery_aware"],
            "charge_owner": chg_probe.owner,
            "tools": tools,
            "conflicts": owners,
        }
        self.provider_ts = time.time()

    def _rules_paused(self):
        return time.time() < self.rules_paused_until

    def _stop_work_mode(self):
        if self.inhibit_watch:
            GLib.Source.remove(self.inhibit_watch)
            self.inhibit_watch = 0
        p = self.inhibit_proc
        self.inhibit_proc = None
        self.work_mode_until = 0
        self.work_mode_blank = False
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=1)
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass

    def _on_inhibit_exit(self, pid, _status):
        self.inhibit_watch = 0
        try:
            GLib.spawn_close_pid(pid)
        except Exception:  # noqa: BLE001
            pass
        if self.inhibit_proc and self.inhibit_proc.pid == pid:
            self.inhibit_proc = None
            self.work_mode_until = 0
            self.work_mode_blank = False
            self.emit()
        return False

    def _cancel_profile_timer(self):
        if self.profile_timer:
            GLib.Source.remove(self.profile_timer)
            self.profile_timer = 0
        self.profile_expires_at = 0

    def _expire_profile(self):
        self.profile_timer = 0
        self.profile_expires_at = 0
        self._run_action({"type": "apply_profile", "profile": "normal"})
        return False

    # ------------------------------------------------------------ D-Bus

    def _on_bus(self, conn, _name):
        self.conn = conn
        info = Gio.DBusNodeInfo.new_for_xml(XML).interfaces[0]
        conn.register_object(OBJ_PATH, info, self._on_call, None, None)

    def _on_call(self, _conn, _sender, _path, _iface, method, params, inv):
        if method == "GetState":
            if time.time() < self.window_live_until:
                self.window_live_until = time.time() + 15
            inv.return_value(GLib.Variant("(s)", (json.dumps(self.ui_state()),)))
        elif method == "Refresh":
            inv.return_value(None)
            self.menu_open = True
            self._full_refresh_bg()
            self._reschedule(MENU_INTERVAL)
        elif method == "MenuClosed":
            inv.return_value(None)
            self.menu_open = False
            self._reschedule(MENU_INTERVAL if self._is_live() else self._interval())
        elif method == "WindowActive":
            active = bool(params.unpack()[0])
            inv.return_value(None)
            self.window_live_until = (time.time() + 15) if active else 0
            if active:
                self._full_refresh_bg()
                self._reschedule(MENU_INTERVAL)
            elif not self.menu_open:
                self._reschedule(self._interval())
        elif method == "Call":
            try:
                action = json.loads(params.unpack()[0])
            except ValueError:
                inv.return_value(GLib.Variant("(s)", ("invalid JSON",)))
                return
            self._run_action(action, inv)
        elif method == "Open":
            self.open(params.unpack()[0])
            inv.return_value(None)
        elif method == "Preview":
            try:
                prof = json.loads(params.unpack()[0])
                out = self._preview(prof)
            except (ValueError, TypeError) as e:
                out = {"error": str(e)}
            inv.return_value(GLib.Variant("(s)", (json.dumps(out),)))
        elif method == "WindowEvent":
            inv.return_value(None)
            self._on_window_event(*params.unpack())
        elif method == "PowerHistory":
            inv.return_value(GLib.Variant("(s)", (json.dumps(list(self.mon.power)),)))
        elif method == "Doctor":
            def _run_doc():
                try:
                    out = json.dumps(doctor.run_doctor())
                except Exception as e:  # noqa: BLE001
                    out = json.dumps({"error": str(e)})
                GLib.idle_add(lambda: (inv.return_value(GLib.Variant("(s)", (out,))), False)[-1])
            threading.Thread(target=_run_doc, daemon=True).start()
        elif method == "Audit":
            def _run_aud():
                try:
                    out = json.dumps(audit.run_audit())
                except Exception as e:  # noqa: BLE001
                    out = json.dumps({"error": str(e)})
                GLib.idle_add(lambda: (inv.return_value(GLib.Variant("(s)", (out,))), False)[-1])
            threading.Thread(target=_run_aud, daemon=True).start()
        elif method == "TestTweak":
            key, val_json = params.unpack()
            def run_test():
                try:
                    val = json.loads(val_json)
                except ValueError:
                    val = val_json
                try:
                    res = ExperimentRunner().run(key, val)
                except Exception as e:  # noqa: BLE001
                    res = {"error": str(e)}
                out = json.dumps(res)
                GLib.idle_add(lambda: (
                    inv.return_value(GLib.Variant("(s)", (out,))),
                    self._full_refresh_bg(),
                    False,
                )[-1])
            threading.Thread(target=run_test, daemon=True).start()

    def emit(self, force=True):
        """When menu/window are closed, emit StateChanged only if visible top-bar state changed."""
        if not self.conn:
            return False
        state = self.ui_state()
        sig = (
            state["icon"], state["panel_text"], state["ui_location"], state["mode_label"],
            state["top_up"], state["work_mode"], state["work_mode_min"],
            state["rules_paused_min"], state["modified"], state["panel_scroll"],
            state["notice"], state["dgpu"].get("awake"),
            self.provider_meta.get("ppd_active"),
            bool(state.get("goal")), (state.get("goal") or {}).get("tier"),
        )
        if not (force or self._is_live() or sig != self.panel_sig):
            return False
        self.panel_sig = sig
        self.conn.emit_signal(None, OBJ_PATH, BUS_NAME, "StateChanged", GLib.Variant("(s)", (json.dumps(state),)))
        return False

    # ------------------------------------------------------------ UI state snapshot

    def _smoothed_watts(self, active=None):
        now = time.time()
        window = [s for s in self.mon.power if now - s[0] < 90]
        if active:
            same = [w for _t, w, p in window if p == active]
            if same:
                return statistics.median(same)
        recent = [w for _t, w, _p in window]
        return statistics.median(recent) if recent else self.mon.bat["watts"]

    def _preview(self, profile):
        if not self._is_live() and time.time() - self.mon.containers_ts > 60 and core.docker_available():
            self.mon.sample_containers()
        p = core.preview(profile, self.cfg, self.mon.units, self.mon.containers)
        p["sleep"] = [app_label(k) for k in p["sleep"]]
        p["efficiency"] = [app_label(k) for k in p.get("efficiency", [])]
        p["throttle"] = [app_label(k) for k in p["throttle"]]
        p["keep"] = [app_label(k) for k in p["keep"]]
        p["shared"] = [" + ".join(app_label(k) for k in s.split("+")) for s in p.get("shared", [])]
        st = self.stats.get(profile.get("id"))
        bat = self.mon.bat
        if st and st["n"] >= 3:
            p["watts"] = fmt_w(st["w"])
            if bat.get("energy_wh"):
                p["hours"] = fmt_h(bat["energy_wh"] / st["w"], short=False)
        return p

    def ui_state(self):
        st = read_state()
        active = st["active_profile"]
        bat, mon = self.mon.bat, self.mon
        w = self._smoothed_watts(active) if bat["on_battery"] else bat["watts"]
        h = (bat["energy_wh"] / w) if bat["on_battery"] and w and w > 0.3 and bat["energy_wh"] else None
        pct = bat["percent"] or 0
        mode = self.cfg.get("panel_label", "none")
        panel = ""
        if bat["present"]:
            if mode == "percent":
                panel = f"{pct}%"
            elif mode == "time" and h:
                panel = fmt_h(h)
            elif mode == "watts" and bat["on_battery"]:
                panel = fmt_w(w)
            elif mode == "watts_time" and bat["on_battery"]:
                panel = f"{fmt_w(w)} · {fmt_h(h)}" if h else fmt_w(w)
        if not bat["present"]:
            summary = "AC power"
        elif bat["on_battery"]:
            summary = f"{pct}% · {fmt_w(w)}" + (f" · {fmt_h(h, short=False)}" if h else "")
        else:
            ac_word = {"Charging": "charging", "Full": "full"}.get(bat["status"], "plugged in")
            summary = f"{pct}% · {ac_word}"

        asleep = sum(1 for g in mon.groups.values() if g["frozen"])
        eff_cnt = sum(1 for g in mon.groups.values() if not g["frozen"] and g.get("efficient"))
        paused = sum(1 for c in mon.containers if c["paused"])
        throttled = len(st.get("throttled", []))
        custom_idle = active == "normal" and bool(asleep or eff_cnt or paused or throttled or st["snapshot"])
        modified = bool(custom_idle or (active != "normal" and st.get("modified")))
        alert_on = self.alert and time.time() < self.alert_until
        notice = self.alert["title"] if alert_on else ""
        notice_kind = self.alert.get("type", "alert") if notice else ""
        if (not notice and self.cfg["monitor"].get("alert_dgpu", True)
                and bat["on_battery"] and mon.dgpu["awake"] and time.time() > self.dgpu_mute_until):
            vendor = mon.dgpu.get("vendor", "Discrete")
            notice, notice_kind = f"{vendor} GPU awake on battery", "dgpu"

        names = {p["id"]: p["name"] for p in self.cfg["profiles"]}
        if custom_idle:
            mode_label = "Custom"
            short_mode_label = "Custom"
        elif modified:
            base_name = names.get(active, active)
            mode_label = f"{base_name} · modified"
            short_mode_label = f"{base_name}*"
        else:
            mode_label = names.get(active, "Normal")
            short_mode_label = mode_label

        helper = tweaks.helper_available()
        charge_ok = self.charge_ok
        charge_owner = self.provider_meta.get("charge_owner") or self.charge_provider.owner_label()
        charge_managed_externally = self.charge_managed_externally
        work_mode = bool(self.inhibit_proc and self.inhibit_proc.poll() is None)
        now = time.time()
        if work_mode:
            work_mode_min = -1 if self.work_mode_until == -1 else max(
                0, int(math.ceil((self.work_mode_until - now) / 60)))
        else:
            work_mode_min = 0

        apps = sorted(
            mon.groups.values(),
            key=lambda g: (
                g["kind"] != "app",
                -mon.est_watts.get(g["key"], 0.0),
                -mon.impact_score.get(g["key"], 0.0),
                app_label(g["key"]).lower(),
            ),
        )
        throttled_keys = {g["key"] for g in mon.groups.values()
                          if any(u.name in st.get("throttled", []) for u in g["units"])}
        efficient_keys = {g["key"] for g in mon.groups.values()
                          if g.get("efficient") or any(u.name in st.get("efficient", []) for u in g["units"])}

        def app_state_of(g):
            if g["frozen"]:
                return "sleep"
            if g["key"] in efficient_keys:
                return "efficiency"
            if g["key"] in throttled_keys:
                return "throttle"
            return "awake"

        out = {
            "panel_text": panel,
            "panel_scroll": self.cfg.get("panel_scroll", "none"),
            "ui_location": self.cfg.get("ui_location", "quick"),
            "icon": "alert" if notice else (
                "saving" if active != "normal" or modified or work_mode or st.get("top_up") or self.goal_status else "normal"
            ),
            "summary": summary,
            "notice": notice,
            "notice_kind": notice_kind,
            "active": "custom" if custom_idle else active,
            "base_profile": active,
            "modified": modified,
            "mode_label": mode_label,
            "short_mode_label": short_mode_label,
            "top_up": bool(st.get("top_up")),
            "charge_limit_supported": charge_ok,
            "charge_owner": charge_owner,
            "can_top_up": bool(
                charge_ok and not charge_managed_externally
                and (not bat["on_battery"]) and self.cfg.get("charge_limit")
                and self.cfg["charge_limit"] < 100
                and (charge_owner != "vatio-helper (sysfs)" or helper)
            ),
            "work_mode": work_mode,
            "work_mode_min": work_mode_min,
            "work_mode_blank": bool(self.work_mode_blank) if work_mode else False,
            "rules_paused_min": max(0, int(math.ceil((self.rules_paused_until - now) / 60)))
            if self.rules_paused_until > now else 0,
            "profile_expires_min": max(0, int(math.ceil((self.profile_expires_at - now) / 60)))
            if self.profile_expires_at > now else 0,
            "helper_ok": helper,
            "providers": self.provider_meta,
            "goal": self.goal_status,
            "advice": self.advice,
            "suspend": suspend_summary(),
            "dgpu": mon.dgpu,
            "battery": {
                "present": bat["present"],
                "percent": pct,
                "watts": round(w, 2) if w is not None else None,
                "hours_left": h,
                "on_battery": bat["on_battery"],
                "status": bat["status"],
                "energy_wh": bat["energy_wh"],
                "full_wh": bat["full_wh"],
                "design_wh": bat["design_wh"],
                "cycles": bat.get("cycles"),
            },
            "peripherals": self.peripherals,
            "profiles": [{"id": p["id"], "name": p["name"], "icon": p.get("icon", "")}
                         for p in self.cfg["profiles"]],
            "suggestion": ({"id": self.suggestion["id"], "name": self.suggestion["name"]}
                           if self.suggestion and active == "normal" and not modified and bat["on_battery"] else None),
            "toggles": [
                {"key": k, "label": QUICK_LABELS[k], "value": bool(self.tweak_vals.get(k)),
                 "enabled": self.tweak_vals.get(k) is not None
                 and (tweaks.TWEAKS[k]["backend"] == "user" or helper)}
                for k in self.quick_keys
            ],
            "apps": [{
                "key": g["key"],
                "label": app_label(g["key"]),
                "icon": app_icon(g["key"]),
                "kind": g["kind"],
                "state": app_state_of(g),
                "frozen": g["frozen"],
                "efficient": g["key"] in efficient_keys,
                "throttled": g["key"] in throttled_keys,
                "shared": ", ".join(sorted(app_label(k) for k in g["shared"])),
                "impact": mon.impact_tier.get(g["key"], "low"),
                "wakeups": round(mon.wakeups_s.get(g["key"], 0)),
                "ram_mb": g["mem"] // 2**20,
                "cpu": round(mon.cpu_pct.get(g["key"], 0)),
                "est_watts": round(mon.est_watts.get(g["key"], 0.0), 2),
            } for g in apps],
            "containers": [{"name": c["name"], "paused": c["paused"]}
                           for c in sorted(mon.containers, key=lambda c: c["name"])],
            "docker_groups": core.docker_groups(mon.containers),
            "ai": bool(self.cfg["ai"].get("enabled")),
        }
        if self.menu_open:
            out["previews"] = self.previews
        return out

    # ------------------------------------------------------------ poll loop

    def _interval(self):
        m = self.cfg["monitor"]
        on_bat = self.mon.bat["on_battery"] if hasattr(self.mon, "bat") else True
        return max(5, int(m["interval_battery"] if on_bat else m["interval_ac"]))

    def _reschedule(self, seconds):
        if self.timer:
            GLib.Source.remove(self.timer)
        self.timer = GLib.timeout_add_seconds(int(seconds), self.tick)

    def _sample_units(self):
        self.mon.sample_units()
        self.unit_key = {u.name: u.key for u in self.mon.units}
        self.mon.est_watts = self.estimator.estimate_apps(
            self.mon.groups, self.mon.cpu_pct, self.mon.wakeups_s,
            self.mon.dgpu.get("users", []),
            total_w=self._smoothed_watts() if self.mon.bat.get("on_battery") else None,
            dgpu_awake=self.mon.dgpu.get("awake", False),
        )

    def _log_power(self, active):
        """Record 5-minute median power draw on battery for per-profile averages."""
        bat = self.mon.bat
        if not bat["on_battery"] or bat["watts"] is None:
            self.power_buf = []
            return
        self.power_buf.append((time.time(), bat["watts"], active))
        if self.power_buf[-1][0] - self.power_buf[0][0] >= 300:
            profs = {p for _t, _w, p in self.power_buf}
            if len(profs) == 1:
                append_jsonl(POWER_LOG, {"ts": int(time.time()), "profile": active,
                                         "w": round(statistics.median(w for _t, w, _p in self.power_buf), 2)})
                self.stats = profile_power_stats()
            self.power_buf = []

    def tick(self):
        self.timer = 0
        st = read_state()
        active = st["active_profile"]
        bat = self.mon.sample(active)
        m = self.cfg["monitor"]
        live = self._is_live()
        units_every = MENU_INTERVAL if live else max(60, self._interval())
        if time.time() - self.mon.units_ts >= units_every - 1:
            self._sample_units()
        if live and core.docker_available() and time.time() - self.mon.containers_ts >= MENU_INTERVAL - 1:
            self.mon.sample_containers()
        if time.time() - self.peripherals_ts >= 60:
            self.peripherals = core.peripheral_batteries()
            self.peripherals_ts = time.time()
        if time.time() - self.provider_ts >= 120:
            self._refresh_provider_meta()
        if time.time() - self.advice_ts >= (15 if live else 90):
            self.advice = advice.analyze_apps(self.mon, self.cfg, bat["on_battery"])
            self.advice_ts = time.time()

        if bat["on_battery"] and bat["watts"] is not None:
            self.estimator.observe(bat["watts"], self.mon.cpu_pct, self.mon.wakeups_s, self.mon.dgpu.get("awake"))
            self.mon.est_watts = self.estimator.estimate_apps(
                self.mon.groups, self.mon.cpu_pct, self.mon.wakeups_s,
                self.mon.dgpu.get("users", []),
                total_w=self._smoothed_watts(), dgpu_awake=self.mon.dgpu.get("awake", False),
            )

        self._log_power(active)
        self.goal_status, goal_msg = self.goal.evaluate(
            bat, self._smoothed_watts(active), self.mon, self.fullscreen,
        )
        if goal_msg:
            self._notify("Vatio Goal", goal_msg, [])

        for ev in self.mon.check(self.cfg, active):
            self._handle_event(ev, active)

        if not self._rules_paused() and bat["on_battery"] and active != "normal":
            prof = next((p for p in self.cfg["profiles"] if p["id"] == active), {})
            idle_mins = int(prof.get("auto_freeze_idle_min") or m.get("auto_freeze_idle_min") or 0)
            if idle_mins > 0 or self.cfg.get("app_idle_timeouts"):
                idle = [k for k in self.mon.idle_apps(self.cfg, prof, idle_mins) if k not in st["thawed"]]
                if idle:
                    busy = core.busy_reasons(self.mon.units, self.fullscreen, self.mon.io_busy_keys())
                    mode = m.get("auto_freeze_mode", "sleep")
                    for k in idle:
                        if k in busy:
                            continue
                        if mode == "efficiency":
                            core.set_app_efficient(k, True)
                        elif mode == "throttle":
                            core.set_app_throttled(k, True, self.cfg.get("throttle_pct", 10))
                        else:
                            core.set_app_frozen(k, True)

        if m.get("suggest_on_unplug") and bat["on_battery"] and active == "normal":
            self.suggestion = predict_profile(self.cfg, self.mon.recent_apps(), True)[0]
        else:
            self.suggestion = None
        self.emit(force=False)
        self._reschedule(MENU_INTERVAL if self._is_live() else self._interval())
        return False

    def _full_refresh_bg(self):
        with self._refresh_lock:
            if self._refresh_in_flight:
                self._refresh_pending = True
                return
            self._refresh_in_flight = True

        def work():
            vals = {}
            previews = {}
            try:
                self._refresh_provider_meta()
                vals = {k: tweaks.get(k) for k in self.quick_keys}
                self._sample_units()
                self.advice = advice.analyze_apps(self.mon, self.cfg, self.mon.bat.get("on_battery", True))
                self.advice_ts = time.time()
                self.peripherals = core.peripheral_batteries()
                self.peripherals_ts = time.time()
                if core.docker_available():
                    self.mon.sample_containers()
                for p in self.cfg["profiles"]:
                    try:
                        previews[p["id"]] = self._preview(p)
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                GLib.idle_add(self._after_refresh, vals, previews)
        threading.Thread(target=work, daemon=True).start()

    def _after_refresh(self, vals, previews):
        self.tweak_vals = vals
        self.previews = previews
        self.emit()
        with self._refresh_lock:
            self._refresh_in_flight = False
            rerun = self._refresh_pending
            self._refresh_pending = False
        if rerun:
            self._full_refresh_bg()
        return False

    def _reload_cfg(self):
        self._cfg_reload_timer = 0
        self.cfg = load_config()
        self._schedule_pulse()
        if self._is_live():
            self._full_refresh_bg()
        else:
            self.previews = {}
            self.emit()
        return False

    # ------------------------------------------------------------ actions

    def _run_action(self, action, inv=None):
        t = action.get("type")
        if t == "dismiss_alert":
            self.alert, self.alert_until = None, 0
            if action.get("dgpu") or (self.mon.dgpu["awake"] and self.mon.bat["on_battery"]):
                self.dgpu_mute_until = time.time() + DGPU_MUTE
            if inv:
                inv.return_value(GLib.Variant("(s)", ("",)))
            self.emit()
            return
        notes = []
        if t == "apply_profile":
            self._cancel_profile_timer()
            mins = action.get("minutes")
            if mins and str(action.get("profile", "")).lower() != "normal":
                secs = max(60, int(mins) * 60)
                self.profile_expires_at = time.time() + secs
                self.profile_timer = GLib.timeout_add_seconds(secs, self._expire_profile)
            apps = sorted(self.mon.recent_apps())
            fs = set(self.fullscreen)
            io_busy = self.mon.io_busy_keys()
            fn = lambda: "; ".join(core.apply_profile(action.get("profile", ""), True, apps, fs, io_busy, notes)) or None  # noqa: E731
        elif t == "restore":
            self._cancel_profile_timer()
            self.goal_status = None
            fn = lambda: actions.execute(action)  # noqa: E731
        elif t == "set_goal":
            def _start_goal():
                bat_now = core.battery_status()
                self.mon.bat = bat_now
                _g, err = self.goal.start(action.get("target", ""), bat_now)
                if err:
                    return err
                self.goal_status, _ = self.goal.evaluate(
                    bat_now, self._smoothed_watts(), self.mon, self.fullscreen,
                )
                return None
            fn = _start_goal
        elif t == "cancel_goal":
            self.goal.cancel()
            self.goal_status = None
            if inv:
                inv.return_value(GLib.Variant("(s)", ("",)))
            self.emit()
            return
        elif t == "test_tweak":
            def _test_tw():
                res = ExperimentRunner().run(action.get("key", ""), action.get("value"))
                if res.get("error"):
                    return res["error"]
                return None
            fn = _test_tw
        elif t == "screen_off":
            def _do_screen_off():
                time.sleep(0.6)
                return tweaks.screen_off()
            fn = _do_screen_off
        elif t == "work_screen_off":
            def _work_mode():
                self._stop_work_mode()
                mins = action.get("minutes")
                mins = 240 if mins is None else int(mins)
                blank = bool(action.get("blank", True))
                sleep_arg = "infinity" if mins <= 0 else str(max(60, mins * 60))
                try:
                    self.inhibit_proc = subprocess.Popen(
                        ["systemd-inhibit", "--what=idle:sleep", "--who=Vatio",
                         "--why=Keep awake requested by user", "--mode=block", "sleep", sleep_arg],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError as e:
                    return str(e)
                self.work_mode_until = -1 if mins <= 0 else (time.time() + max(60, mins * 60))
                self.work_mode_blank = blank
                pid = self.inhibit_proc.pid
                GLib.idle_add(lambda pid=pid: self._attach_inhibit_watch(pid) and False)
                if blank:
                    time.sleep(0.6)
                    return tweaks.screen_off()
                return None
            fn = _work_mode
        elif t == "cancel_work_screen_off":
            self._stop_work_mode()
            if inv:
                inv.return_value(GLib.Variant("(s)", ("",)))
            self.emit()
            return
        elif t == "pause_rules":
            mins = max(0, int(action.get("minutes") or 0))
            self.rules_paused_until = (time.time() + mins * 60) if mins > 0 else 0
            if inv:
                inv.return_value(GLib.Variant("(s)", ("",)))
            self.emit()
            return
        elif t == "top_up":
            enabled = bool(action.get("enabled", True))
            def _do_top_up():
                lim = self.cfg.get("charge_limit")
                if enabled and not lim:
                    return "no charge limit configured"
                err = self.charge_provider.set_top_up(enabled, lim, helper_fn=tweaks.helper_set)
                if err:
                    return err
                with state_lock() as cur:
                    cur["top_up"] = enabled
                return None
            fn = _do_top_up
        elif t == "write_context":
            fn = lambda: (ai.write_context(self.mon), None)[1]  # noqa: E731
        else:
            fn = lambda: actions.execute(action)  # noqa: E731

        def work():
            try:
                err = fn() or ""
            except Exception as e:  # noqa: BLE001
                err = str(e)
            GLib.idle_add(done, err)

        def done(err):
            if t in ("save_current", "update_current_profile", "save_profile", "delete_profile",
                     "set_tweak", "apply_template"):
                self.cfg = load_config()
            if inv:
                inv.return_value(GLib.Variant("(s)", (err,)))
            elif err:
                self._notify("Vatio", err, [])
            if notes:
                shown = notes[:3]
                if len(notes) > 3:
                    shown.append(f"...and {len(notes) - 3} more")
                self._notify("Some apps stayed awake", "\n".join(shown), [])
            if t != "write_context":
                self._full_refresh_bg()
            if t in ("apply_profile", "restore", "apply_template"):
                GLib.timeout_add_seconds(3, self._post_profile_sample)
            return False
        threading.Thread(target=work, daemon=True).start()

    def _post_profile_sample(self):
        active = read_state()["active_profile"]
        self.mon.sample(active)
        self.emit(force=True)
        return False

    def _attach_inhibit_watch(self, pid):
        if self.inhibit_proc and self.inhibit_proc.pid == pid:
            self.inhibit_watch = GLib.child_watch_add(GLib.PRIORITY_DEFAULT, pid, self._on_inhibit_exit)
        return False

    def _handle_event(self, ev, active):
        t, m = ev["type"], self.cfg["monitor"]
        if t == "unplugged":
            if read_state().get("top_up"):
                lim = self.cfg.get("charge_limit") or 100
                def _restore_lim():
                    if not self.charge_provider.set_top_up(False, lim, helper_fn=tweaks.helper_set):
                        with state_lock() as cur:
                            cur["top_up"] = False
                        GLib.idle_add(lambda: (self._notify(f"Charge limit restored to {lim}%", "", []),
                                               self.emit(), False)[-1])
                threading.Thread(target=_restore_lim, daemon=True).start()
            if self._rules_paused():
                return
            auto = m.get("auto_profile_on_unplug")
            if auto:
                prof = find_profile(self.cfg, auto)
                self._run_action({"type": "apply_profile", "profile": auto})
                if prof:
                    self._notify(f"{prof['name']} enabled on battery", "",
                                 [("Restore Normal", {"type": "apply_profile", "profile": "normal"})])
            elif m.get("suggest_on_unplug"):
                prof, why = predict_profile(self.cfg, self.mon.recent_apps(), True)
                if prof:
                    self._notify(f"Switch to \"{prof['name']}\"?", why[:1].upper() + why[1:] + ".",
                                 [("Enable", {"type": "apply_profile", "profile": prof["id"]})])
            return
        if t == "plugged":
            if not self._rules_paused() and m.get("restore_on_plug") and active != "normal":
                self._run_action({"type": "apply_profile", "profile": "normal"})
            return
        if t == "low":
            low_prof = m.get("low_bat_profile")
            if low_prof and not self._rules_paused() and active == "normal":
                prof = find_profile(self.cfg, low_prof)
                if prof:
                    self._run_action({"type": "apply_profile", "profile": prof["id"]})
                    self._notify(f"{ev['title']} · \"{prof['name']}\" enabled", "", [])
                    return
            prof, _ = predict_profile(self.cfg, self.mon.recent_apps(), True)
            acts = [(f"Enable \"{prof['name']}\"", {"type": "apply_profile", "profile": prof["id"]})] if prof else []
            self._notify(ev["title"], ev["body"], acts, ev)
            return
        self.alert, self.alert_until = ev, time.time() + 600
        self._notify(ev["title"], ev["body"], ev.get("actions", []), ev)
        ai_cfg = self.cfg["ai"]
        if ai_cfg.get("enabled") and ai_cfg.get("analyze_alerts") and t in ("power", "dgpu", "ram", "crash"):
            self.open("assistant_event")

    def _notify(self, title, body, actions_list, ev=None):
        n = Notify.Notification.new(title, body, "vatio")
        for i, (label, act) in enumerate(actions_list):
            def on_act(_n, _a, act=act, ev=ev):
                if ev and ev is self.alert:
                    self.alert, self.alert_until = None, 0
                    self.emit()
                self._run_action(act)
            n.add_action(f"a{i}", label, on_act)
        if ev and self.cfg["ai"].get("enabled"):
            n.add_action("ai", "Ask Assistant", lambda *_: self.open("assistant_event", ev))
        n.connect("closed", lambda n: self.notes.remove(n) if n in self.notes else None)
        self.notes.append(n)
        try:
            n.show()
        except GLib.Error:
            pass

    # ------------------------------------------------------------ window tracking (from shell extension)

    def _key_of_pid(self, pid):
        unit = core.unit_of_pid(pid) if pid > 0 else None
        if not unit:
            return None
        if unit not in self.unit_key:
            self._sample_units()
            self.unit_key.setdefault(unit, None)
        return self.unit_key.get(unit)

    def _on_window_event(self, kind, pid, flag):
        key = self._key_of_pid(pid)
        if not key:
            return
        if kind in ("focus", "fullscreen"):
            (self.fullscreen.add if flag else self.fullscreen.discard)(key)
            if kind == "fullscreen":
                return
            self.mon.note_focus(key)
        if kind in ("focus", "unminimize", "created"):
            self._cancel_min(key)
            if key in self.slept_by_min:
                self._wake(key)
            elif kind != "created" and self.cfg["monitor"].get("thaw_on_focus") and self._is_held(key):
                self._wake(key)
        elif kind == "minimize" and flag:
            m = self.cfg["monitor"]
            if (m.get("sleep_minimized") and key in m.get("sleep_minimized_apps", [])
                    and key not in self.cfg.get("protected_apps", [])):
                self._cancel_min(key)
                delay = max(5, int(m.get("sleep_minimized_delay", 30)))
                self.min_timers[key] = (GLib.timeout_add_seconds(delay, self._sleep_minimized, key), time.time())

    def _is_held(self, key):
        g = self.mon.groups.get(key)
        if not g:
            return False
        st = read_state()
        throttled = set(st.get("throttled", []))
        efficient = set(st.get("efficient", []))
        return (
            g["frozen"] or g.get("efficient")
            or any(u.name in throttled or u.name in efficient for u in g["units"])
        )

    def _cancel_min(self, key):
        tid = self.min_timers.pop(key, None)
        if tid:
            GLib.Source.remove(tid[0])

    def _sleep_minimized(self, key):
        _tid, since = self.min_timers.pop(key, (0, 0))
        if self._rules_paused():
            return False
        m = self.cfg["monitor"]
        if m.get("sleep_minimized_battery_only") and not self.mon.bat["on_battery"]:
            return False
        if self.mon.focus.get(key, 0) > since:
            return False
        self._sample_units()
        units = [u for u in self.mon.units if u.key == key]
        if not units or any(u.shared for u in units):
            return False
        if core.busy_reasons(units, self.fullscreen, self.mon.io_busy_keys()).get(key):
            return False
        mode = m.get("sleep_minimized_mode", "sleep")
        if mode == "efficiency":
            err = core.set_app_efficient(key, True)
        elif mode == "throttle":
            err = core.set_app_throttled(key, True, self.cfg.get("throttle_pct", 10))
        else:
            err = core.set_app_frozen(key, True)
        if err is None:
            self.slept_by_min.add(key)
            self._sample_units()
            self.emit(force=False)
        return False

    def _wake(self, key):
        g = self.mon.groups.get(key)
        if g and g["frozen"]:
            core.set_app_frozen(key, False)
            g["frozen"] = False
        st_data = read_state()
        throttled = set(st_data.get("throttled", []))
        efficient = set(st_data.get("efficient", []))
        if g and (g.get("efficient") or any(u.name in efficient for u in g["units"])):
            core.set_app_efficient(key, False)
            g["efficient"] = False
        if g and any(u.name in throttled for u in g["units"]):
            core.set_app_throttled(key, False)
        with state_lock() as st:
            if key not in st["thawed"]:
                st["thawed"].append(key)
        self.slept_by_min.discard(key)
        self.emit(force=False)

    # ------------------------------------------------------------ periodic wake (pulse)

    def _schedule_pulse(self):
        if self.pulse_timer:
            GLib.Source.remove(self.pulse_timer)
            self.pulse_timer = 0
        m = self.cfg["monitor"]
        if m.get("pulse_apps"):
            every = max(1, int(m.get("pulse_every_min", 5))) * 60
            self.pulse_timer = GLib.timeout_add_seconds(every, self._pulse)

    def _pulse(self):
        """Briefly wake sleeping messaging/mail apps so they can sync notifications."""
        m = self.cfg["monitor"]
        secs = max(2, int(m.get("pulse_secs", 5)))
        groups = core.apps_grouped()
        for key in m.get("pulse_apps", []):
            g = groups.get(key)
            if not g or not g["frozen"]:
                continue
            unit_refs = [(u.path, u.name) for u in g["units"]]
            for path, uname in unit_refs:
                core.freeze_unit_path(path, False, unit_name=uname)
            GLib.timeout_add_seconds(secs, self._pulse_end, key, unit_refs)
        return True

    def _pulse_end(self, key, unit_refs):
        if key in self.fullscreen or time.time() - self.mon.focus.get(key, 0) < 30:
            core.set_app_frozen(key, False)
            return False
        for path, uname in unit_refs:
            core.freeze_unit_path(path, True, unit_name=uname)
        return False

    # ------------------------------------------------------------ spawn windows outside daemon cgroup

    def _spawn(self, name, argv):
        unit = f"app-vatio-{name}-{int(time.time() * 1000) % 10**8}"
        cmd = ["systemd-run", "--user", "--collect", "--quiet", "--slice=app.slice", f"--unit={unit}",
               f"--working-directory={STATE_DIR}", "--", *argv]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            self._notify("Vatio", f"Could not launch window: {e}", [])

    def open(self, what, ev=None):
        launcher = _find_launcher()
        if what == "settings":
            return self._spawn("settings", [*launcher, "settings"])
        if what.startswith("page:"):
            return self._spawn("settings", [*launcher, "settings", "--page", what.split(":", 1)[1]])
        if what.startswith("profile:"):
            return self._spawn("settings", [*launcher, "settings", "--profile", what.split(":", 1)[1]])
        ev = (ev or self.alert) if what == "assistant_event" else None
        if what == "assistant_dgpu":
            vendor = self.mon.dgpu.get("vendor", "Discrete")
            users = ", ".join(self.mon.dgpu.get("users", [])) or "no visible process"
            ev = {"type": "dgpu", "title": f"{vendor} GPU is awake on battery",
                  "body": f"Processes holding GPU device nodes: {users}."}
            self.dgpu_mute_until = time.time() + DGPU_MUTE
            self.emit()

        def work():
            try:
                ai.write_context(self.mon, ev)
                argv = ai.command(ev, self.cfg)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(lambda e=e: self._notify("Assistant", str(e), []) and False)
                return
            GLib.idle_add(lambda argv=argv: (self._spawn("assistant", argv), False)[1])
        threading.Thread(target=work, daemon=True).start()
        if ev and ev is self.alert:
            self.alert, self.alert_until = None, 0
            self.emit()


def main():
    loop = GLib.MainLoop()
    daemon = Daemon(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, daemon.shutdown)
    loop.run()
