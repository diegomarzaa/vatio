"""Base provider contract and shared D-Bus / sysfs helpers."""

import threading
from dataclasses import dataclass, field
from pathlib import Path

from gi.repository import Gio, GLib

_BUS_LOCK = threading.Lock()
_BUSES = {}


@dataclass
class ProviderStatus:
    """Normalized capability, ownership, and conflict report for a provider."""

    name: str
    domain: str
    available: bool = False
    owner: str = ""
    version: str = ""
    capabilities: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def to_dict(self):
        return {
            "name": self.name,
            "domain": self.domain,
            "available": self.available,
            "owner": self.owner,
            "version": self.version,
            "capabilities": list(self.capabilities),
            "conflicts": list(self.conflicts),
            "notes": list(self.notes),
        }


class Provider:
    """Common interface for every system domain adapter."""

    domain = ""

    def probe(self) -> ProviderStatus:
        raise NotImplementedError

    def get(self):
        return None

    def set(self, value):
        return f"{self.domain or 'provider'} is read-only"

    def restore(self, previous=None):
        if previous is not None:
            return self.set(previous)
        return None

    def conflicts(self) -> list:
        return []


def read_sysfs(path, default=None):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def read_sysfs_int(path):
    v = read_sysfs(path)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def get_bus(system=False):
    key = bool(system)
    with _BUS_LOCK:
        bus = _BUSES.get(key)
        if bus is None or bus.is_closed():
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM if key else Gio.BusType.SESSION, None)
            _BUSES[key] = bus
        return bus


def dbus_get_prop(dest, path, iface, prop, system=False, timeout=2000):
    try:
        v = get_bus(system).call_sync(
            dest, path, "org.freedesktop.DBus.Properties", "Get",
            GLib.Variant("(ss)", (iface, prop)), GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE, timeout, None,
        )
        return v.unpack()[0]
    except Exception:  # noqa: BLE001
        return None


def dbus_get_all(dest, path, iface, system=False, timeout=2000):
    try:
        v = get_bus(system).call_sync(
            dest, path, "org.freedesktop.DBus.Properties", "GetAll",
            GLib.Variant("(s)", (iface,)), GLib.VariantType("(a{sv})"),
            Gio.DBusCallFlags.NONE, timeout, None,
        )
        return v.unpack()[0]
    except Exception:  # noqa: BLE001
        return None


def dbus_set_prop(dest, path, iface, prop, variant, system=False, timeout=3000):
    try:
        get_bus(system).call_sync(
            dest, path, "org.freedesktop.DBus.Properties", "Set",
            GLib.Variant("(ssv)", (iface, prop, variant)), None,
            Gio.DBusCallFlags.NONE, timeout, None,
        )
        return None
    except GLib.Error as e:
        return e.message
    except Exception as e:  # noqa: BLE001
        return str(e)


def dbus_call(dest, path, iface, method, args=None, out_type=None, system=False, timeout=3000):
    vtype = GLib.VariantType(out_type) if out_type else None
    res = get_bus(system).call_sync(
        dest, path, iface, method, args, vtype, Gio.DBusCallFlags.NONE, timeout, None,
    )
    return res.unpack() if res is not None else None


def dbus_name_owner(name, system=False):
    try:
        res = dbus_call(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "GetNameOwner", GLib.Variant("(s)", (name,)), "(s)", system=system, timeout=1500,
        )
        return res[0] if res else None
    except Exception:  # noqa: BLE001
        return None


def systemd_unit_active(unit_name, system=True):
    """Return True if a systemd unit is active/reloading on the system or user bus."""
    try:
        res = dbus_call(
            "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "GetUnit",
            GLib.Variant("(s)", (unit_name,)), "(o)", system=system, timeout=1500,
        )
        if not res:
            return False
        state = dbus_get_prop(
            "org.freedesktop.systemd1", res[0], "org.freedesktop.systemd1.Unit",
            "ActiveState", system=system, timeout=1500,
        )
        return state in ("active", "reloading")
    except Exception:  # noqa: BLE001
        return False
