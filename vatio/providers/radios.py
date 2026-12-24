"""Radios provider: gsd-rfkill Bluetooth toggle + BlueZ connected check + Wi-Fi power_save audit."""

import glob
import os
import shutil
import subprocess

from gi.repository import GLib

from vatio.providers.base import Provider, ProviderStatus, dbus_call, dbus_get_prop, dbus_set_prop

GSD_RFKILL = ("org.gnome.SettingsDaemon.Rfkill", "/org/gnome/SettingsDaemon/Rfkill")


def wifi_iface():
    for p in glob.glob("/sys/class/net/*/wireless"):
        return p.split("/")[4]
    return None


def find_iw():
    return shutil.which("iw", path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin")


def wifi_powersave_state():
    iface, iw = wifi_iface(), find_iw()
    if not iface or not iw:
        return None
    try:
        r = subprocess.run([iw, "dev", iface, "get", "power_save"], capture_output=True, text=True, timeout=5)
        return "on" in r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def bluetooth_connected_devices():
    """Return list of connected Bluetooth device names via BlueZ GetManagedObjects."""
    try:
        res = dbus_call(
            "org.bluez", "/", "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects", None, "(a{oa{sa{sv}}})", system=True, timeout=1500,
        )
        objs = res[0] if res else {}
    except Exception:  # noqa: BLE001
        return []
    connected = []
    for _path, ifaces in objs.items():
        dev = ifaces.get("org.bluez.Device1")
        if dev and dev.get("Connected"):
            connected.append(str(dev.get("Alias") or dev.get("Name") or dev.get("Address") or "Bluetooth device"))
    return connected


class RadiosProvider(Provider):
    """Coordinates Bluetooth (gsd-rfkill + BlueZ connected awareness) and Wi-Fi power-save status."""

    domain = "radios"

    def get_bluetooth(self):
        v = dbus_get_prop(*GSD_RFKILL, GSD_RFKILL[0], "BluetoothAirplaneMode", system=False)
        return None if v is None else not v

    def set_bluetooth(self, on):
        return dbus_set_prop(
            *GSD_RFKILL, GSD_RFKILL[0], "BluetoothAirplaneMode",
            GLib.Variant("b", not bool(on)), system=False,
        )

    def get(self):
        return {
            "bluetooth": self.get_bluetooth(),
            "bluetooth_connected": bluetooth_connected_devices(),
            "wifi_powersave": wifi_powersave_state(),
        }

    def probe(self) -> ProviderStatus:
        bt = self.get_bluetooth()
        wifi_ps = wifi_powersave_state()
        caps = []
        notes = []
        if bt is not None:
            caps.append("bluetooth(gsd-rfkill)")
        if wifi_ps is not None:
            caps.append("wifi_powersave")
            notes.append(f"Wi-Fi power save currently {'on' if wifi_ps else 'off'} (NetworkManager default)")
        return ProviderStatus(
            name="RadiosProvider",
            domain=self.domain,
            available=bool(caps),
            owner="gsd-rfkill + BlueZ + NetworkManager",
            capabilities=caps,
            notes=notes,
        )
