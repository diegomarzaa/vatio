"""Human-readable names and icons for app/service keys."""

import os

from gi.repository import Gio

KNOWN = {
    "gnome-terminal-server": ("Terminal", "org.gnome.Terminal"),
    "ptyxis": ("Terminal", "org.gnome.Ptyxis"),
    "ptyxis-agent": ("Terminal", "org.gnome.Ptyxis"),
    "kgx": ("Console", "org.gnome.Console"),
    "chrome": ("Google Chrome", "google-chrome"),
    "tracker-miner-fs-3": ("File Indexer (Tracker)", "system-search"),
    "evolution-calendar-factory": ("Evolution: Calendar", "x-office-calendar"),
    "evolution-addressbook-factory": ("Evolution: Contacts", "x-office-address-book"),
    "evolution-alarm-notify": ("Evolution: Reminders", "x-office-calendar"),
    "syncthing": ("Syncthing", "syncthing"),
    "espanso": ("Espanso", "espanso"),
    "update-notifier": ("Update Notifier", "system-software-update"),
    "gsd-disk-utility-notify": ("Disk Notifications", "drive-harddisk"),
    "touchegg": ("Touchégg (gestures)", "input-touchpad"),
}

_index = None


def _build():
    idx = {}
    for info in Gio.AppInfo.get_all():
        if not isinstance(info, Gio.DesktopAppInfo):
            continue
        name = info.get_display_name() or info.get_name()
        icon = info.get_icon().to_string() if info.get_icon() else None
        keys = set()
        exe = info.get_executable()
        if exe:
            keys.add(os.path.basename(exe).lower())
        did = (info.get_id() or "").removesuffix(".desktop").lower()
        keys |= {did, did.split(".")[-1]}
        wm = info.get_startup_wm_class()
        if wm:
            keys.add(wm.lower())
        for k in keys:
            if k and k not in idx:
                idx[k] = (name, icon)
    return idx


def lookup(key):
    global _index
    if key in KNOWN:
        return KNOWN[key]
    if _index is None:
        _index = _build()
    return _index.get(key) or (key, "application-x-executable")


def app_label(key):
    return lookup(key)[0]


def app_icon(key):
    return lookup(key)[1] or "application-x-executable"
