"""System tweak catalog: inspect current values and apply changes.

User tweaks talk directly over D-Bus/GSettings (no helper subprocesses). Root tweaks go through
vatio-helper via pkexec, which only accepts this closed allowlist of kernel/sysfs parameters.
Everything controlled by the root helper lives in sysfs/procfs and resets on reboot.
"""

import glob
import json
import os
import shutil
import subprocess
from pathlib import Path

from gi.repository import Gio, GLib

from vatio.config import find_helper

KBD_LEVELS = (0, 33, 66, 100)
POLICY = "/usr/share/polkit-1/actions/io.github.vatio.helper.policy"


def _read(path, default=None):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def _int(path):
    try:
        return int(_read(path))
    except (TypeError, ValueError):
        return None


def helper_available():
    return find_helper() is not None and os.path.exists(POLICY)


def helper_set(pairs):
    """pairs: dict key->value (str). Returns dict key->error|None using a single pkexec call."""
    if not pairs:
        return {}
    helper = find_helper()
    if not helper or not os.path.exists(POLICY):
        return {k: "system helper is not installed" for k in pairs}
    try:
        r = subprocess.run(["pkexec", helper, "set"] + [f"{k}={v}" for k, v in pairs.items()],
                           capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return {k: str(e) for k in pairs}


# ---------- direct D-Bus / GSettings helpers

def _bus(system=False):
    return Gio.bus_get_sync(Gio.BusType.SYSTEM if system else Gio.BusType.SESSION, None)


def _prop_get(dest, path, iface, prop, system=False):
    try:
        v = _bus(system).call_sync(dest, path, "org.freedesktop.DBus.Properties", "Get",
                                   GLib.Variant("(ss)", (iface, prop)), GLib.VariantType("(v)"),
                                   Gio.DBusCallFlags.NONE, 2000, None)
        return v.unpack()[0]
    except GLib.Error:
        return None


def _prop_set(dest, path, iface, prop, variant, system=False):
    try:
        _bus(system).call_sync(dest, path, "org.freedesktop.DBus.Properties", "Set",
                               GLib.Variant("(ssv)", (iface, prop, variant)), None,
                               Gio.DBusCallFlags.NONE, 3000, None)
        return None
    except GLib.Error as e:
        return e.message


GSD_POWER = ("org.gnome.SettingsDaemon.Power", "/org/gnome/SettingsDaemon/Power")
GSD_RFKILL = ("org.gnome.SettingsDaemon.Rfkill", "/org/gnome/SettingsDaemon/Rfkill")
PPD = ("org.freedesktop.UPower.PowerProfiles", "/org/freedesktop/UPower/PowerProfiles")


def _gs(schema):
    src = Gio.SettingsSchemaSource.get_default()
    return Gio.Settings.new(schema) if src and src.lookup(schema, True) else None


def _wifi_iface():
    for p in glob.glob("/sys/class/net/*/wireless"):
        return p.split("/")[4]
    return None


def _find_iw():
    return shutil.which("iw", path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin")


def _kbd_led():
    for p in glob.glob("/sys/class/leds/*kbd_backlight*"):
        return p
    return None


# ---------- readers & hardware probes

def get_power_profile():
    return _prop_get(*PPD, PPD[0], "ActiveProfile", system=True)


def get_brightness():
    v = _prop_get(*GSD_POWER, "org.gnome.SettingsDaemon.Power.Screen", "Brightness")
    return None if v is None or v < 0 else v


def get_kbd():
    led = _kbd_led()
    if not led:
        return None
    cur, mx = _int(f"{led}/brightness"), _int(f"{led}/max_brightness")
    if cur is None or not mx:
        return None
    pct = cur * 100 / mx           # level 2/3 = 66.7%: snap to closest choice (0/33/66/100)
    return min(KBD_LEVELS, key=lambda v: abs(v - pct))


def get_bluetooth():
    v = _prop_get(*GSD_RFKILL, "org.gnome.SettingsDaemon.Rfkill", "BluetoothAirplaneMode")
    return None if v is None else not v


def get_animations():
    s = _gs("org.gnome.desktop.interface")
    return s.get_boolean("enable-animations") if s else None


def get_idle_delay():
    s = _gs("org.gnome.desktop.session")
    return s.get_uint("idle-delay") if s else None


def get_boost():
    v = _bool_file("/sys/devices/system/cpu/cpufreq/boost")
    if v is not None:
        return v
    no_turbo = _read("/sys/devices/system/cpu/intel_pstate/no_turbo")
    return None if no_turbo is None else no_turbo == "0"


def boost_supported():
    return (os.path.exists("/sys/devices/system/cpu/cpufreq/boost")
            or os.path.exists("/sys/devices/system/cpu/intel_pstate/no_turbo"))


def get_wifi_powersave():
    iface = _wifi_iface()
    iw = _find_iw()
    if not iface or not iw:
        return None
    try:
        r = subprocess.run([iw, "dev", iface, "get", "power_save"], capture_output=True, text=True, timeout=5)
        return "on" in r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def get_max_freq_pct():
    mx = _int("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    cur = _int("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq")
    return int(round(cur * 100 / mx / 10) * 10) if mx and cur else None


def aspm_supported():
    """The OS can change ASPM only if the kernel exposes per-link l0s/l1_aspm."""
    return bool(glob.glob("/sys/bus/pci/devices/*/link/l1_aspm") or glob.glob("/sys/bus/pci/devices/*/link/l0s_aspm"))


def get_pcie_aspm():
    if not aspm_supported():
        return None
    for tok in (_read("/sys/module/pcie_aspm/parameters/policy", "") or "").split():
        if tok.startswith("["):
            return tok.strip("[]")
    return None


def get_pci_runtime_pm():
    return os.path.exists("/run/vatio/pci_runtime_pm.json")


def get_usb_autosuspend():
    return os.path.exists("/run/vatio/usb_autosuspend.json")


def _bool_file(path, on="1"):
    v = _read(path)
    return None if v is None else v == on


# ---------- catalog
# kind: bool | choice ; backend: user | root ; advanced: collapsed unless "Show advanced"

TWEAKS = {
    "power_profile": {
        "label": "Power profile", "kind": "choice", "backend": "user", "advanced": False,
        "choices": [("power-saver", "Power Saver"), ("balanced", "Balanced"), ("performance", "Performance")],
        "desc": "GNOME power mode (CPU preference and platform thermal profile, if supported).",
        "icon": "power-profile-power-saver-symbolic", "get": get_power_profile,
        "available": lambda: get_power_profile() is not None,
    },
    "brightness": {
        "label": "Brightness", "kind": "choice", "backend": "user", "advanced": False,
        "choices": [(10, "10%"), (25, "25%"), (40, "40%"), (60, "60%"), (80, "80%"), (100, "100%")],
        "desc": "Display backlight is one of the biggest power draws: 1–3 W depending on level.",
        "icon": "display-brightness-symbolic", "get": get_brightness,
        "available": lambda: get_brightness() is not None,
    },
    "boost": {
        "label": "CPU Turbo", "kind": "bool", "backend": "root", "advanced": False,
        "desc": "Disabling turbo avoids power spikes in exchange for slightly lower peak speeds.",
        "icon": "power-profile-performance-symbolic",
        "get": get_boost, "available": boost_supported,
    },
    "bluetooth": {
        "label": "Bluetooth", "kind": "bool", "backend": "user", "advanced": False,
        "desc": "Be careful if you rely on Bluetooth mice, keyboards, or headphones.",
        "icon": "bluetooth-active-symbolic", "get": get_bluetooth,
        "available": lambda: get_bluetooth() is not None,
    },
    "kbd_backlight": {
        "label": "Keyboard backlight", "kind": "choice", "backend": "user", "advanced": False,
        "choices": [(0, "Off"), (33, "Low"), (66, "Medium"), (100, "High")],
        "desc": "Keyboard LED brightness.",
        "icon": "keyboard-brightness-symbolic", "get": get_kbd,
        "available": lambda: _kbd_led() is not None,
    },
    "animations": {
        "label": "Animations", "kind": "bool", "backend": "user", "advanced": False,
        "desc": "Less GPU work for GNOME Shell transitions.",
        "icon": "applications-graphics-symbolic", "get": get_animations,
        "available": lambda: _gs("org.gnome.desktop.interface") is not None,
    },
    "idle_delay": {
        "label": "Blank screen after", "kind": "choice", "backend": "user", "advanced": False,
        "choices": [(30, "30 s"), (60, "1 min"), (120, "2 min"), (300, "5 min"), (600, "10 min"), (0, "Never")],
        "desc": "Useful when stepping away or leaving an AI agent working.",
        "icon": "video-display-symbolic", "get": get_idle_delay,
        "available": lambda: _gs("org.gnome.desktop.session") is not None,
    },
    "wifi_powersave": {
        "label": "Wi-Fi power saving", "kind": "bool", "backend": "root", "advanced": True,
        "desc": "Lets the Wi-Fi radio sleep between packets. May add slight latency.",
        "icon": "network-wireless-symbolic", "get": get_wifi_powersave,
        "available": lambda: _wifi_iface() is not None and _find_iw() is not None,
    },
    "max_freq_pct": {
        "label": "CPU max frequency", "kind": "choice", "backend": "root", "advanced": True,
        "choices": [(30, "30%"), (40, "40%"), (50, "50%"), (60, "60%"), (80, "80%"), (100, "100%")],
        "desc": "Hard clock ceiling. Saves power under sustained loads (builds, tests).",
        "icon": "speedometer-symbolic", "get": get_max_freq_pct,
        "available": lambda: os.path.exists("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq"),
    },
    "epp": {
        "label": "CPU energy preference (EPP)", "kind": "choice", "backend": "root", "advanced": True,
        "choices": [("power", "Power save"), ("balance_power", "Balanced power"),
                    ("balance_performance", "Balanced performance"), ("performance", "Performance")],
        "desc": "Direct amd-pstate / intel_pstate hint. GNOME power profiles also change this.",
        "icon": "speedometer-symbolic",
        "get": lambda: _read("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
        "available": lambda: os.path.exists("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
    },
    "audio_powersave": {
        "label": "Audio power saving", "kind": "bool", "backend": "root", "advanced": True,
        "desc": "Powers down the audio codec after 1 s of silence. May cause a faint pop.",
        "icon": "audio-speakers-symbolic",
        "get": lambda: (_int("/sys/module/snd_hda_intel/parameters/power_save") or 0) > 0
        if _int("/sys/module/snd_hda_intel/parameters/power_save") is not None else None,
        "available": lambda: os.path.exists("/sys/module/snd_hda_intel/parameters/power_save"),
    },
    "pci_runtime_pm": {
        "label": "PCI runtime PM", "kind": "bool", "backend": "root", "advanced": True,
        "desc": "Suspends idle PCI devices. Excludes bridges, network, storage, USB, and GPUs.",
        "icon": "drive-harddisk-symbolic", "get": get_pci_runtime_pm,
        "available": lambda: os.path.exists("/sys/bus/pci/devices"),
    },
    "usb_autosuspend": {
        "label": "USB autosuspend", "kind": "bool", "backend": "root", "advanced": True,
        "desc": "Suspends idle USB devices. Mice and keyboards are excluded automatically.",
        "icon": "media-removable-symbolic", "get": get_usb_autosuspend,
        "available": lambda: os.path.exists("/sys/bus/usb/devices"),
    },
    "pcie_aspm": {
        "label": "PCIe ASPM policy", "kind": "choice", "backend": "root", "advanced": True,
        "choices": [("default", "Default"), ("powersave", "Powersave"), ("powersupersave", "Super powersave"),
                    ("performance", "Performance")],
        "desc": "Depends on firmware support; switch back to Default if you notice instability.",
        "icon": "network-wired-symbolic", "get": get_pcie_aspm, "available": aspm_supported,
    },
    "nmi_watchdog": {
        "label": "NMI watchdog", "kind": "bool", "backend": "root", "advanced": True,
        "desc": "Used only to debug kernel lockups. Turning it off avoids periodic wakeups.",
        "icon": "system-run-symbolic", "get": lambda: _bool_file("/proc/sys/kernel/nmi_watchdog"),
        "available": lambda: os.path.exists("/proc/sys/kernel/nmi_watchdog"),
    },
    "dirty_writeback": {
        "label": "Disk writeback", "kind": "choice", "backend": "root", "advanced": True,
        "choices": [(500, "5 s"), (1500, "15 s"), (3000, "30 s"), (6000, "60 s")],
        "desc": "Batches disk writes to wake the SSD less often. Longer = more data at risk on a crash.",
        "icon": "document-save-symbolic", "get": lambda: _int("/proc/sys/vm/dirty_writeback_centisecs"),
        "available": lambda: os.path.exists("/proc/sys/vm/dirty_writeback_centisecs"),
    },
}

ROOT_ENCODE = {
    "boost": lambda v: "1" if v else "0",
    "wifi_powersave": lambda v: "on" if v else "off",
    "max_freq_pct": lambda v: str(int(v)),
    "epp": str,
    "audio_powersave": lambda v: "1" if v else "0",
    "pci_runtime_pm": lambda v: "on" if v else "off",
    "usb_autosuspend": lambda v: "on" if v else "off",
    "pcie_aspm": str,
    "nmi_watchdog": lambda v: "1" if v else "0",
    "dirty_writeback": lambda v: str(int(v)),
    "charge_limit": lambda v: str(int(v)),
}


def short(key, value):
    """Compact preview chip label: 'Brightness: 25%', 'CPU Turbo: off'..."""
    t = TWEAKS.get(key)
    if not t:
        return f"{key}: {value}"
    if t["kind"] == "bool":
        return t["label"] if value else f"{t['label']}: off"
    txt = next((lbl for v, lbl in t.get("choices", []) if v == value), str(value))
    return f"{t['label']}: {txt}"


def available(key):
    """False when this hardware doesn't support the tweak: omitted from profiles, preview, and UI."""
    fn = TWEAKS.get(key, {}).get("available")
    try:
        return bool(fn()) if fn else True
    except Exception:  # noqa: BLE001
        return False


def get(key):
    try:
        return TWEAKS[key]["get"]()
    except Exception:  # noqa: BLE001
        return None


def get_all():
    return {k: get(k) for k in TWEAKS}


def _set_user(key, value):
    if key == "power_profile":
        return _prop_set(*PPD, PPD[0], "ActiveProfile", GLib.Variant("s", str(value)), system=True)
    if key == "brightness":
        return _prop_set(*GSD_POWER, "org.gnome.SettingsDaemon.Power.Screen", "Brightness",
                         GLib.Variant("i", int(value)))
    if key == "kbd_backlight":
        led = _kbd_led()
        mx = _int(f"{led}/max_brightness") if led else None
        if not mx:
            return "no keyboard backlight available"
        return _prop_set(*GSD_POWER, "org.gnome.SettingsDaemon.Power.Keyboard", "Brightness",
                         GLib.Variant("i", int(value)))
    if key == "bluetooth":
        return _prop_set(*GSD_RFKILL, "org.gnome.SettingsDaemon.Rfkill", "BluetoothAirplaneMode",
                         GLib.Variant("b", not value))
    if key == "animations":
        s = _gs("org.gnome.desktop.interface")
        return None if s and s.set_boolean("enable-animations", bool(value)) else "could not update animations"
    if key == "idle_delay":
        s = _gs("org.gnome.desktop.session")
        return None if s and s.set_uint("idle-delay", int(value)) else "could not update idle delay"
    return f"unknown setting: {key}"


def set_many(values):
    """values: dict key->value. Applies in batch (single pkexec). Returns dict of errors."""
    errors, root = {}, {}
    for k, v in values.items():
        if v is None:
            continue
        meta = TWEAKS.get(k)
        if meta and not available(k):
            continue
        if k == "charge_limit" or (meta and meta["backend"] == "root"):
            root[k] = ROOT_ENCODE[k](v)
        elif meta:
            err = _set_user(k, v)
            if err:
                errors[k] = err
        else:
            errors[k] = "unknown setting"
    for k, err in helper_set(root).items():
        if err:
            errors[k] = err
    Gio.Settings.sync()
    return errors


def screen_off():
    """Turn off the display via Mutter DPMS (Wayland & X11); X11 xset fallback."""
    err = _prop_set("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                    "org.gnome.Mutter.DisplayConfig", "PowerSaveMode", GLib.Variant("i", 3))
    if not err:
        return None
    if os.environ.get("XDG_SESSION_TYPE") == "x11":
        xset = shutil.which("xset")
        if xset:
            r = subprocess.run([xset, "dpms", "force", "off"], capture_output=True, text=True)
            if r.returncode == 0:
                return None
            return (r.stderr or err).strip()
    return err


def charge_limit_paths():
    out = []
    for end_path in sorted(glob.glob("/sys/class/power_supply/*/charge_control_end_threshold")):
        sup = os.path.dirname(end_path)
        if _read(f"{sup}/type") == "Battery" and _read(f"{sup}/scope") != "Device":
            out.append(end_path)
    return out


def charge_limit_supported():
    return bool(charge_limit_paths())


def charge_limit_current():
    for path in charge_limit_paths():
        val = _int(path)
        if val is not None:
            return val
    return None
