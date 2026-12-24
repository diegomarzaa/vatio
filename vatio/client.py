"""D-Bus client for the Vatio daemon (single source of truth for UI, CLI, and Assistant).

If the daemon is not running, simple actions fall back to executing locally.
"""

import json

from gi.repository import Gio, GLib

BUS, PATH, IFACE = "io.github.Vatio", "/io/github/Vatio", "io.github.Vatio"


def _call(method, args=None, out="(s)", timeout=120000):
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return bus.call_sync(BUS, PATH, IFACE, method, args, GLib.VariantType(out) if out else None,
                         Gio.DBusCallFlags.NONE, timeout, None)


def call(action):
    """Execute an action dict (vatio/actions.py). Returns None or an error string."""
    try:
        return _call("Call", GLib.Variant("(s)", (json.dumps(action),))).unpack()[0] or None
    except GLib.Error:
        if action.get("type") in (
            "dismiss_alert", "write_context", "work_screen_off", "cancel_work_screen_off",
            "pause_rules", "top_up", "set_goal", "cancel_goal", "test_tweak",
        ):
            return "Vatio service is not running"
        from vatio import actions
        return actions.execute(action)


def power_history():
    """Recent [(ts, W, profile)] samples buffered in the daemon (~1h)."""
    try:
        return json.loads(_call("PowerHistory", timeout=5000).unpack()[0])
    except (GLib.Error, ValueError):
        return []


def state():
    """Live UI state snapshot, or None if the daemon is offline."""
    try:
        return json.loads(_call("GetState", timeout=5000).unpack()[0])
    except (GLib.Error, ValueError):
        return None


def preview(profile):
    """Live profile preview computed by the daemon (falls back locally if offline)."""
    try:
        return json.loads(_call("Preview", GLib.Variant("(s)", (json.dumps(profile),)), timeout=10000)
                          .unpack()[0])
    except (GLib.Error, ValueError):
        from vatio import core
        from vatio.config import load_config
        return core.preview(profile, load_config(), core.scan_units(), core.list_containers())


def doctor_report():
    """Fetch full integration report via daemon, or build locally if daemon offline."""
    try:
        return json.loads(_call("Doctor", timeout=10000).unpack()[0])
    except (GLib.Error, ValueError):
        from vatio import doctor
        return doctor.run_doctor()


def kernel_audit():
    """Fetch kernel power audit via daemon, or run locally if offline."""
    try:
        return json.loads(_call("Audit", timeout=10000).unpack()[0])
    except (GLib.Error, ValueError):
        from vatio import audit
        return audit.run_audit()


def test_tweak(key, value):
    """Run an A/B battery experiment for `(key, value)` via daemon (falls back locally)."""
    try:
        return json.loads(_call("TestTweak", GLib.Variant("(ss)", (key, json.dumps(value))), timeout=60000)
                          .unpack()[0])
    except (GLib.Error, ValueError):
        from vatio.experiments import ExperimentRunner
        return ExperimentRunner().run(key, value)


def set_window_active(active):
    """Tell daemon whether the main window is visible so it refreshes units/Docker live."""
    try:
        _call("WindowActive", GLib.Variant("(b)", (bool(active),)), out=None, timeout=2000)
    except GLib.Error:
        pass


def open_ui(what):
    """Ask the daemon to open Settings or the terminal Assistant. Returns None or error string."""
    try:
        _call("Open", GLib.Variant("(s)", (what,)), out=None, timeout=5000)
        return None
    except GLib.Error as e:
        return e.message
