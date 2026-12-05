"""Paths, default configuration, and persistent runtime state (with inter-process file locking)."""

import copy
import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path

APP_ID = "vatio"
HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / APP_ID
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / APP_ID
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = STATE_DIR / "state.json"
LOCK_FILE = STATE_DIR / "lock"
HISTORY_FILE = STATE_DIR / "history.jsonl"
EVENTS_FILE = STATE_DIR / "events.jsonl"
CONTEXT_FILE = STATE_DIR / "context.json"

HELPER_CANDIDATES = (
    "/usr/libexec/vatio-helper",
    "/usr/local/libexec/vatio-helper",
    "/usr/lib/vatio/vatio-helper",
)


def find_helper():
    """Return path to an executable vatio-helper, or None if not installed."""
    env = os.environ.get("VATIO_HELPER")
    if env and os.access(env, os.X_OK):
        return env
    for path in HELPER_CANDIDATES:
        if os.access(path, os.X_OK):
            return path
    return None


HELPER = find_helper() or "/usr/local/libexec/vatio-helper"

# Presets: what each level changes on the system. None / omitted = leave unchanged.
LEVELS = {
    "none": {},
    "light": {
        "power_profile": "balanced",
        "boost": False,
    },
    "balanced": {
        "power_profile": "power-saver",
        "boost": False,
        "wifi_powersave": True,
        "audio_powersave": True,
        "animations": False,
    },
    "max": {
        "power_profile": "power-saver",
        "boost": False,
        "epp": "power",
        "wifi_powersave": True,
        "audio_powersave": True,
        "nmi_watchdog": False,
        "dirty_writeback": 1500,
        "pcie_aspm": "powersave",
        "pci_runtime_pm": True,
        "kbd_backlight": 0,
        "animations": False,
        "brightness": 25,
        "idle_delay": 60,
    },
}
LEVEL_LABELS = {
    "none": "No system changes",
    "light": "Light",
    "balanced": "Balanced",
    "max": "Maximum",
}
LEVEL_ALIASES = {
    "ninguno": "none",
    "suave": "light",
    "equilibrado": "balanced",
    "maximo": "max",
}


def normalize_level(lvl):
    key = str(lvl or "none").strip().lower()
    key = LEVEL_ALIASES.get(key, key)
    return key if key in LEVELS else "none"


DEFAULT_PROFILE = {
    "id": "",
    "name": "",
    "icon": "",
    "level": "balanced",
    "freeze_others": False,      # sleep all apps except keep_apps
    "others_mode": "sleep",      # sleep (0% CPU) | throttle (CPUQuota cap)
    "keep_apps": [],
    "freeze_apps": [],           # if freeze_others is False: sleep these apps
    "freeze_services": [],       # user services to sleep
    "containers": "keep",        # keep | pause_all | pause_except
    "keep_containers": [],
    "tweaks": {},                # overrides over level: key -> value (None = ignore level)
}

DEFAULT_CONFIG = {
    "version": 2,
    "panel_label": "none",        # none | watts | time | percent | watts_time
    "panel_scroll": "none",       # none | profile
    "ui_location": "quick",       # quick (GNOME Quick Settings) | panel (dedicated top bar icon)
    "throttle_pct": 10,           # CPU quota when throttling an app
    "show_advanced": False,
    "protected_apps": [],         # never frozen or throttled automatically
    "charge_limit": None,         # 50..100 or None (leave untouched)
    "profiles": [
        {"id": "normal", "name": "Normal", "builtin": True},
        {**DEFAULT_PROFILE, "id": "saver", "name": "Battery Saver",
         "icon": "power-profile-power-saver-symbolic", "level": "balanced"},
        {**DEFAULT_PROFILE, "id": "max-saver", "name": "Max Saver",
         "icon": "weather-clear-night-symbolic", "level": "max",
         "freeze_others": True, "keep_apps": ["gnome-terminal-server", "ptyxis", "kgx"],
         "containers": "pause_all"},
    ],
    "monitor": {
        "interval_battery": 30,         # polling interval when menu/window closed (s)
        "interval_ac": 120,
        "sleep_minimized": False,       # sleep/throttle selected apps when minimized
        "sleep_minimized_apps": [],
        "sleep_minimized_delay": 30,
        "sleep_minimized_battery_only": True,
        "sleep_minimized_mode": "sleep",  # sleep | throttle
        "alert_dgpu": True,
        "alert_power": True,
        "alert_ram": True,
        "alert_crash": True,
        "crash_ignore": [
            "tracker-extract", "tracker-miner", "gvfsd", "evolution", "update-notifier",
            "apport", "abrt-", "gsd-", "xdg-desktop-portal", "ibus-",
        ],
        "suggest_on_unplug": True,
        "auto_profile_on_unplug": "",   # profile id or ""
        "restore_on_plug": False,
        "low_bat_pct": 20,              # low-battery threshold
        "low_bat_profile": "",          # profile id when dropping below threshold or ""
        "thaw_on_focus": True,
        "auto_freeze_idle_min": 0,      # 0 = disabled
        "ram_alert_pct": 8,
        "pulse_apps": [],               # sleeping apps briefly woken to sync notifications
        "pulse_every_min": 5,
        "pulse_secs": 5,
    },
    "ai": {
        "enabled": True,
        "provider": "codex",
        "analyze_alerts": False,        # automatically open assistant on alerts
        # Opens in a terminal. {prompt} {context_file} {model} {effort} {dir} are substituted.
        "terminal": "",                 # "" = auto-detect terminal emulator
        "providers": {
            "codex": {
                "label": "Codex",
                "model": "",
                "effort": "medium",
                # {no_mcp}: Vatio disables external MCP servers & plugins for clean fast startup
                "command": "codex -m {model} -c model_reasoning_effort=\"{effort}\" {no_mcp} -C {dir} {prompt}",
            },
            "claude": {
                "label": "Claude Code",
                "model": "",
                "effort": "",
                "command": "claude --model {model} --strict-mcp-config {prompt}",
            },
            "custom": {
                "label": "Custom",
                "model": "",
                "effort": "",
                "command": "",
            },
        },
    },
}


def _merge(defaults, data):
    out = copy.deepcopy(defaults)
    for k, v in (data or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    try:
        data = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    cfg = _merge(DEFAULT_CONFIG, data)
    # Upgrade legacy non-interactive assistant templates (exec / -p) -> interactive templates
    for k, prov in cfg["ai"]["providers"].items():
        cmd = prov.get("command", "")
        if "{outfile}" in cmd or " exec " in f" {cmd} " or " -p " in f" {cmd} ":
            prov["command"] = DEFAULT_CONFIG["ai"]["providers"].get(k, {}).get("command", "")
    if cfg["ai"]["providers"].get("custom", {}).get("label") == "Personalizado":
        cfg["ai"]["providers"]["custom"]["label"] = "Custom"
    if cfg.get("panel_scroll") == "brightness":
        cfg["panel_scroll"] = "none"

    profiles = []
    for p in cfg["profiles"]:
        if p.get("builtin"):
            profiles.append(p)
        else:
            merged = {**DEFAULT_PROFILE, **p}
            merged["level"] = normalize_level(merged.get("level", "none"))
            profiles.append(merged)
    cfg["profiles"] = profiles
    if not any(p["id"] == "normal" for p in cfg["profiles"]):
        cfg["profiles"].insert(0, {"id": "normal", "name": "Normal", "builtin": True})
    return cfg


def save_config(cfg):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    tmp.replace(CONFIG_FILE)


def find_profile(cfg, ref):
    ref_l = str(ref).strip().lower()
    for p in cfg["profiles"]:
        if p["id"] == ref or p["name"].lower() == ref_l:
            return p
    return None


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


EMPTY_STATE = {"boot_id": "", "active_profile": "normal", "modified": False, "top_up": False,
               "snapshot": {}, "frozen": [], "paused": [], "thawed": [], "throttled": []}


@contextmanager
def state_lock():
    """Exclusive file lock around state.json; changes are persisted atomically on exit."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = read_state()
        if not state.get("boot_id"):
            state["boot_id"] = boot_id()
        yield state
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(STATE_FILE)


def read_state():
    try:
        return {**copy.deepcopy(EMPTY_STATE), **json.loads(STATE_FILE.read_text())}
    except (OSError, ValueError):
        return copy.deepcopy(EMPTY_STATE)


def append_jsonl(path, obj, keep=2000):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    try:
        lines = path.read_text().splitlines()
        if len(lines) > keep * 1.5:
            path.write_text("\n".join(lines[-keep:]) + "\n")
    except OSError:
        pass


def read_jsonl(path, last=500):
    try:
        lines = path.read_text().splitlines()[-last:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out
