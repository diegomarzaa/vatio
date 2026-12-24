"""System tweak catalog: orchestrates desktop & power daemons cleanly.

User/desktop settings talk over D-Bus/GSettings (PowerProfiles, UPower/asusd, Mutter DisplayConfig,
gsd-power, gsd-rfkill). Kernel/sysfs knobs owned by another daemon (PPD, TuneD, TLP, auto-cpufreq)
are detected and stepped aside from; remaining low-level kernel knobs default to read-only audit
unless the user explicitly opts in via `advanced_kernel_tweaks`.
"""

import glob
import json
import os
import shutil
import subprocess
from pathlib import Path

from gi.repository import Gio, GLib

from vatio.config import find_helper, load_config
from vatio.providers.base import dbus_set_prop
from vatio.providers.charge_limit import ChargeLimitProvider, sysfs_charge_limit_paths
from vatio.providers.conflicts import ConflictDetector
from vatio.providers.display import DisplayProvider
from vatio.providers.power_profiles import PowerProfilesProvider
from vatio.providers.radios import RadiosProvider, find_iw, wifi_iface, wifi_powersave_state

KBD_LEVELS = (0, 33, 66, 100)
POLICY = "/usr/share/polkit-1/actions/io.github.vatio.helper.policy"

_ppd = PowerProfilesProvider()
_charge = ChargeLimitProvider()
_display = DisplayProvider()
_radios = RadiosProvider()
_conflicts = ConflictDetector()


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


def _bool_file(path, on="1"):
    v = _read(path)
    return None if v is None else v == on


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


def _gs(schema):
    src = Gio.SettingsSchemaSource.get_default()
    return Gio.Settings.new(schema) if src and src.lookup(schema, True) else None


def _kbd_led():
    for p in glob.glob("/sys/class/leds/*kbd_backlight*"):
        return p
    return None


# ---------- readers & hardware probes

def get_power_profile():
    return _ppd.get()


def get_brightness():
    return _display.get_brightness()


def get_refresh_rate():
    hz = _display.get_refresh_rate()
    if hz is None:
        return None
    rates = _display.builtin_refresh_rates()
    if len(rates) >= 2:
        if abs(hz - rates[0]) <= 0.5:
            return "lowest"
        if abs(hz - rates[-1]) <= 0.5:
            return "highest"
    return int(round(hz))


def get_dark_style():
    return _display.get_dark_style()


def _is_oled_panel():
    cfg = load_config()
    quirk = None
    try:
        from vatio.quirks import match_quirk
        quirk = match_quirk()
    except Exception:  # noqa: BLE001
        pass
    oled, _ = _display.detect_oled(quirk=quirk, cfg=cfg)
    return oled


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
    return _radios.get_bluetooth()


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
    return wifi_powersave_state()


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


# ---------- catalog
# kind: bool | choice ; backend: user | root ; advanced: collapsed unless "Show advanced"
# audit_only: True for kernel policy knobs (read-only audit by default unless advanced_kernel_tweaks=True)

TWEAKS = {
    "power_profile": {
        "label": "Power profile", "kind": "choice", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "choices": [("power-saver", "Power Saver"), ("balanced", "Balanced"), ("performance", "Performance")],
        "desc": "Delegated to PowerProfiles D-Bus (PPD, tuned-ppd, or tlp-pd).",
        "icon": "power-profile-power-saver-symbolic", "get": get_power_profile,
        "available": lambda: _ppd.available(),
    },
    "brightness": {
        "label": "Brightness", "kind": "choice", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "choices": [(10, "10%"), (25, "25%"), (40, "40%"), (60, "60%"), (80, "80%"), (100, "100%")],
        "desc": "Display backlight via gsd-power (1–3 W depending on level).",
        "icon": "display-brightness-symbolic", "get": get_brightness,
        "available": lambda: get_brightness() is not None,
    },
    "refresh_rate": {
        "label": "Refresh rate", "kind": "choice", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "choices": [("lowest", "Lowest (power save)"), ("highest", "Highest")],
        "desc": "Switches built-in display refresh rate temporarily via Mutter DisplayConfig.",
        "icon": "video-display-symbolic", "get": get_refresh_rate,
        "available": lambda: _display.refresh_rate_supported(),
    },
    "dark_style": {
        "label": "Dark style (OLED)", "kind": "bool", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "desc": "GNOME dark color scheme; measurably saves power on OLED panels.",
        "icon": "weather-clear-night-symbolic", "get": get_dark_style,
        "available": lambda: _is_oled_panel() and get_dark_style() is not None,
    },
    "bluetooth": {
        "label": "Bluetooth", "kind": "bool", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "desc": "Be careful if you rely on Bluetooth mice, keyboards, or headphones.",
        "icon": "bluetooth-active-symbolic", "get": get_bluetooth,
        "available": lambda: get_bluetooth() is not None,
    },
    "kbd_backlight": {
        "label": "Keyboard backlight", "kind": "choice", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "choices": [(0, "Off"), (33, "Low"), (66, "Medium"), (100, "High")],
        "desc": "Keyboard LED brightness via gsd-power.",
        "icon": "keyboard-brightness-symbolic", "get": get_kbd,
        "available": lambda: _kbd_led() is not None,
    },
    "animations": {
        "label": "Animations", "kind": "bool", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "desc": "Less GPU work for GNOME Shell transitions.",
        "icon": "applications-graphics-symbolic", "get": get_animations,
        "available": lambda: _gs("org.gnome.desktop.interface") is not None,
    },
    "idle_delay": {
        "label": "Blank screen after", "kind": "choice", "backend": "user", "advanced": False, "audit_only": False,
        "risk": "low",
        "choices": [(30, "30 s"), (60, "1 min"), (120, "2 min"), (300, "5 min"), (600, "10 min"), (0, "Never")],
        "desc": "Useful when stepping away or leaving an AI agent working.",
        "icon": "video-display-symbolic", "get": get_idle_delay,
        "available": lambda: _gs("org.gnome.desktop.session") is not None,
    },
    "boost": {
        "label": "CPU Turbo", "kind": "bool", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "low",
        "desc": "Avoids turbo spikes. Managed by PPD/TuneD/TLP when present.",
        "icon": "power-profile-performance-symbolic",
        "get": get_boost, "available": boost_supported,
    },
    "wifi_powersave": {
        "label": "Wi-Fi power saving", "kind": "bool", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "low",
        "desc": "Lets the Wi-Fi radio sleep between packets. Usually enabled by NetworkManager.",
        "icon": "network-wireless-symbolic", "get": get_wifi_powersave,
        "available": lambda: wifi_iface() is not None and find_iw() is not None,
    },
    "max_freq_pct": {
        "label": "CPU max frequency", "kind": "choice", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "low",
        "choices": [(30, "30%"), (40, "40%"), (50, "50%"), (60, "60%"), (80, "80%"), (100, "100%")],
        "desc": "Hard clock ceiling under sustained loads (builds, tests).",
        "icon": "speedometer-symbolic", "get": get_max_freq_pct,
        "available": lambda: os.path.exists("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq"),
    },
    "epp": {
        "label": "CPU energy preference (EPP)", "kind": "choice", "backend": "root", "advanced": True,
        "audit_only": True, "risk": "low",
        "choices": [("power", "Power save"), ("balance_power", "Balanced power"),
                    ("balance_performance", "Balanced performance"), ("performance", "Performance")],
        "desc": "Direct amd-pstate / intel_pstate hint. Owned by PowerProfiles when active.",
        "icon": "speedometer-symbolic",
        "get": lambda: _read("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
        "available": lambda: os.path.exists("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
    },
    "audio_powersave": {
        "label": "Audio power saving", "kind": "bool", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "low",
        "desc": "Powers down the audio codec after 1 s of silence. May cause a faint pop.",
        "icon": "audio-speakers-symbolic",
        "get": lambda: (_int("/sys/module/snd_hda_intel/parameters/power_save") or 0) > 0
        if _int("/sys/module/snd_hda_intel/parameters/power_save") is not None else None,
        "available": lambda: os.path.exists("/sys/module/snd_hda_intel/parameters/power_save"),
    },
    "pci_runtime_pm": {
        "label": "PCI runtime PM", "kind": "bool", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "medium",
        "desc": "Suspends idle PCI devices (excluding bridges, network, storage, USB, GPUs). Consider TLP.",
        "icon": "drive-harddisk-symbolic", "get": get_pci_runtime_pm,
        "available": lambda: os.path.exists("/sys/bus/pci/devices"),
    },
    "usb_autosuspend": {
        "label": "USB autosuspend", "kind": "bool", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "medium",
        "desc": "Suspends idle USB devices (excludes HID mice/keyboards). Consider TLP.",
        "icon": "media-removable-symbolic", "get": get_usb_autosuspend,
        "available": lambda: os.path.exists("/sys/bus/usb/devices"),
    },
    "pcie_aspm": {
        "label": "PCIe ASPM policy", "kind": "choice", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "high",
        "choices": [("default", "Default"), ("powersave", "Powersave"), ("performance", "Performance")],
        "desc": "Firmware-dependent; aggressive ASPM can hang some Wi-Fi/NVMe controllers.",
        "icon": "network-wired-symbolic", "get": get_pcie_aspm, "available": aspm_supported,
    },
    "nmi_watchdog": {
        "label": "NMI watchdog", "kind": "bool", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "low",
        "desc": "Kernel lockup debugger. Disabling avoids periodic interrupts.",
        "icon": "system-run-symbolic", "get": lambda: _bool_file("/proc/sys/kernel/nmi_watchdog"),
        "available": lambda: os.path.exists("/proc/sys/kernel/nmi_watchdog"),
    },
    "dirty_writeback": {
        "label": "Disk writeback", "kind": "choice", "backend": "root", "advanced": True, "audit_only": True,
        "risk": "medium",
        "choices": [(500, "5 s"), (1500, "15 s"), (3000, "30 s"), (6000, "60 s")],
        "desc": "Batches disk writes to wake the SSD less often. Longer = slightly higher data-loss window.",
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


def managed_by(key):
    """Return external owner label if another active daemon owns this setting, else None."""
    return _conflicts.owner_of(key)


def ownership_map():
    """Return dict of tweak_key -> external owner label for all managed knobs."""
    return _conflicts.ownership_map()


def short(key, value):
    """Compact preview chip label: 'Brightness: 25%', 'CPU Turbo: off'..."""
    t = TWEAKS.get(key)
    if not t:
        return f"{key}: {value}"
    if key == "refresh_rate" and isinstance(value, (int, float)):
        return f"{t['label']}: {int(round(value))} Hz"
    if t["kind"] == "bool":
        return t["label"] if value else f"{t['label']}: off"
    txt = next((lbl for v, lbl in t.get("choices", []) if v == value), str(value))
    return f"{t['label']}: {txt}"


def hardware_available(key):
    """True if hardware/desktop API supports the tweak, ignoring policy/conflict gates."""
    fn = TWEAKS.get(key, {}).get("available")
    try:
        return bool(fn()) if fn else True
    except Exception:  # noqa: BLE001
        return False


def available(key, include_audit=False):
    """False when unsupported, owned by another daemon, or gated behind kernel audit opt-in."""
    if not hardware_available(key):
        return False
    if managed_by(key) is not None:
        return False
    meta = TWEAKS.get(key, {})
    if meta.get("audit_only") and not include_audit and not load_config().get("advanced_kernel_tweaks", False):
        return False
    return True


def get(key):
    try:
        return TWEAKS[key]["get"]()
    except Exception:  # noqa: BLE001
        return None


def get_all():
    return {k: get(k) for k in TWEAKS}


def _set_user(key, value):
    if key == "power_profile":
        return _ppd.set(value)
    if key == "brightness":
        return _display.set_brightness(value)
    if key == "refresh_rate":
        return _display.set_refresh_rate(value)
    if key == "dark_style":
        return _display.set_dark_style(bool(value))
    if key == "kbd_backlight":
        led = _kbd_led()
        mx = _int(f"{led}/max_brightness") if led else None
        if not mx:
            return "no keyboard backlight available"
        return dbus_set_prop(
            "org.gnome.SettingsDaemon.Power", "/org/gnome/SettingsDaemon/Power",
            "org.gnome.SettingsDaemon.Power.Keyboard", "Brightness",
            GLib.Variant("i", int(value)), system=False,
        )
    if key == "bluetooth":
        return _radios.set_bluetooth(bool(value))
    if key == "animations":
        s = _gs("org.gnome.desktop.interface")
        return None if s and s.set_boolean("enable-animations", bool(value)) else "could not update animations"
    if key == "idle_delay":
        s = _gs("org.gnome.desktop.session")
        return None if s and s.set_uint("idle-delay", int(value)) else "could not update idle delay"
    return f"unknown setting: {key}"


def set_many(values, allow_advanced=False):
    """values: dict key->value. Applies safely respecting daemon ownership and audit gates."""
    errors, root = {}, {}
    adv_ok = bool(allow_advanced or load_config().get("advanced_kernel_tweaks", False))

    for k, v in values.items():
        if v is None:
            continue
        owner = managed_by(k)
        if owner is not None:
            # Step aside silently when another daemon owns this knob
            continue
        if k == "charge_limit":
            err = _charge.set(v, helper_fn=helper_set)
            if err:
                errors[k] = err
            continue
        meta = TWEAKS.get(k)
        if not meta:
            errors[k] = "unknown setting"
            continue
        if not hardware_available(k):
            continue
        if meta.get("audit_only") and not adv_ok:
            continue
        if k == "pcie_aspm" and str(v) == "powersupersave" and not allow_advanced:
            # Never apply powersupersave automatically
            continue
        if meta["backend"] == "root":
            root[k] = ROOT_ENCODE[k](v)
        else:
            err = _set_user(k, v)
            if err:
                errors[k] = err

    if root:
        for k, err in helper_set(root).items():
            if err:
                errors[k] = err
    Gio.Settings.sync()
    return errors


def screen_off():
    """Turn off the display via Mutter DPMS (Wayland & X11); X11 xset fallback."""
    err = dbus_set_prop(
        "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
        "org.gnome.Mutter.DisplayConfig", "PowerSaveMode", GLib.Variant("i", 3), system=False,
    )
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
    return sysfs_charge_limit_paths()


def charge_limit_supported():
    return _charge.supported()


def charge_limit_current():
    return _charge.get()


def charge_limit_owner():
    return _charge.owner_label()
