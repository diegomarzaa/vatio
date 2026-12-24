"""App-specific power-saving advice (Phase 2.3): MPRIS VA-API check, browser saver, Electron wakeups."""

import time

from gi.repository import GLib

from vatio.names import app_label
from vatio.providers.base import dbus_call, dbus_get_prop

CHROMIUM_KEYS = {"chrome", "chromium", "chromium-browser", "google-chrome", "brave", "brave-browser", "msedge"}
FIREFOX_KEYS = {"firefox", "firefox-esr", "zen", "zen-bin", "librewolf"}
ELECTRON_KEYS = {
    "code", "codium", "cursor", "obsidian", "discord", "slack", "spotify",
    "chatgpt", "notion", "element-desktop", "signal-desktop", "telegram-desktop",
    "electron", "teams", "whatsapp-for-linux",
}


def _playing_mpris():
    """Return list of (bus_name, identity) for active MPRIS players currently playing."""
    try:
        names = dbus_call(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "ListNames", None, "(as)", system=False, timeout=1500,
        )[0]
    except Exception:  # noqa: BLE001
        return []
    playing = []
    for name in names:
        if not name.startswith("org.mpris.MediaPlayer2."):
            continue
        status = dbus_get_prop(
            name, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player",
            "PlaybackStatus", system=False, timeout=1000,
        )
        if status == "Playing":
            ident = dbus_get_prop(
                name, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2",
                "Identity", system=False, timeout=1000,
            ) or name.split(".")[3]
            playing.append((name, str(ident)))
    return playing


def _match_mpris_to_key(bus_name, ident, groups):
    tokens = [t.lower() for t in (bus_name.split(".")[3], ident.split()[0]) if t]
    for tok in tokens:
        if tok in groups:
            return tok
        for k in groups:
            if tok in k or k in tok:
                return k
    return None


def analyze_apps(mon, cfg=None, on_battery=True):
    """Return list of actionable non-spammy tips based on current app behavior."""
    groups = getattr(mon, "groups", {}) or {}
    cpu_pct = getattr(mon, "cpu_pct", {}) or {}
    wakeups_s = getattr(mon, "wakeups_s", {}) or {}
    focus = getattr(mon, "focus", {}) or {}
    now = time.time()
    advice = []
    seen_ids = set()

    # 1. MPRIS media playback using high CPU -> likely software video decoding (no VA-API)
    for bus_name, ident in _playing_mpris():
        key = _match_mpris_to_key(bus_name, ident, groups)
        if not key:
            continue
        g = groups.get(key)
        if not g or g["frozen"]:
            continue
        cpu = cpu_pct.get(key, 0.0)
        if cpu >= 25.0:
            aid = f"vaapi:{key}"
            if aid not in seen_ids:
                seen_ids.add(aid)
                advice.append({
                    "id": aid,
                    "app": key,
                    "title": f"{app_label(key)} is playing video at {cpu:.0f}% CPU",
                    "body": "Software decoding drains battery quickly. Enable VA-API hardware video decoding if supported.",
                    "action_label": "Throttle" if key in groups else "",
                    "action": {"type": "set_app_state", "app": key, "state": "throttle"} if key in groups else None,
                })

    # 2. Browsers on battery with significant background CPU or wakeups
    if on_battery:
        for key in sorted(groups):
            if key not in CHROMIUM_KEYS and key not in FIREFOX_KEYS:
                continue
            g = groups[key]
            if g["frozen"] or g.get("efficient"):
                continue
            cpu = cpu_pct.get(key, 0.0)
            wake = wakeups_s.get(key, 0.0)
            is_ff = key in FIREFOX_KEYS
            if (is_ff and (cpu >= 15.0 or wake >= 100)) or (not is_ff and (cpu >= 12.0 or wake >= 80)):
                aid = f"browser-saver:{key}"
                if aid not in seen_ids:
                    seen_ids.add(aid)
                    tip = ("Throttle tabs or set to Efficiency when not actively browsing."
                           if is_ff else
                           "Turn on Energy Saver & Memory Saver (chrome://settings/performance) or set to Efficiency when idle.")
                    advice.append({
                        "id": aid,
                        "app": key,
                        "title": f"{app_label(key)} wakes {wake:.0f}/s on battery",
                        "body": tip,
                        "action_label": "Set Efficiency",
                        "action": {"type": "set_app_state", "app": key, "state": "efficiency"},
                    })

    # 3. Noisy unfocused Electron apps -> suggest Efficiency or Sleep
    for key, g in sorted(groups.items()):
        if g["kind"] != "app" or g["frozen"] or g.get("efficient"):
            continue
        is_electron = key in ELECTRON_KEYS or any("electron" in u.name.lower() for u in g["units"])
        if not is_electron:
            continue
        last_focus = focus.get(key, 0)
        unfocused_long = last_focus == 0 or (now - last_focus >= 120)
        wake = wakeups_s.get(key, 0.0)
        cpu = cpu_pct.get(key, 0.0)
        if unfocused_long and (wake >= 40 or cpu >= 5.0):
            aid = f"electron-idle:{key}"
            if aid not in seen_ids:
                seen_ids.add(aid)
                advice.append({
                    "id": aid,
                    "app": key,
                    "title": f"{app_label(key)} wakes {wake:.0f}/s in the background",
                    "body": "Unfocused Electron app causing periodic CPU wakeups. Switch to Efficiency or Sleep to save power.",
                    "action_label": "Set Efficiency",
                    "action": {"type": "set_app_state", "app": key, "state": "efficiency"},
                })

    return advice[:4]
