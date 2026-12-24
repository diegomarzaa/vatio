"""PowerProfiles D-Bus provider (power-profiles-daemon, tuned-ppd, tlp-pd)."""

from gi.repository import GLib

from vatio.providers.base import (
    Provider, ProviderStatus, dbus_get_all, dbus_name_owner, dbus_set_prop, systemd_unit_active,
)

TARGETS = (
    ("org.freedesktop.UPower.PowerProfiles", "/org/freedesktop/UPower/PowerProfiles"),
    ("net.hadess.PowerProfiles", "/net/hadess/PowerProfiles"),
)


class PowerProfilesProvider(Provider):
    """Controls CPU/platform power profiles via the standard PowerProfiles D-Bus API."""

    domain = "power_profile"

    def _endpoint(self):
        for bus_name, obj_path in TARGETS:
            if dbus_name_owner(bus_name, system=True):
                props = dbus_get_all(bus_name, obj_path, bus_name, system=True)
                if props is not None:
                    return bus_name, obj_path, props
        return None, None, None

    @staticmethod
    def _daemon_owner():
        if systemd_unit_active("tuned-ppd.service", system=True):
            return "tuned-ppd"
        if systemd_unit_active("tlp-pd.service", system=True):
            return "tlp-pd"
        if systemd_unit_active("power-profiles-daemon.service", system=True):
            return "power-profiles-daemon"
        for bus_name, _ in TARGETS:
            if dbus_name_owner(bus_name, system=True):
                return "power-profiles-daemon"
        return ""

    def available(self):
        bus_name, _, _ = self._endpoint()
        return bus_name is not None

    def details(self):
        bus_name, obj_path, props = self._endpoint()
        if not props:
            return {
                "available": False, "bus_name": "", "owner": "", "version": "",
                "active": None, "profiles": [], "actions": [], "holds": [],
                "degraded": "", "battery_aware": None,
            }
        profiles = [p.get("Profile") for p in props.get("Profiles", []) if isinstance(p, dict) and p.get("Profile")]
        return {
            "available": True,
            "bus_name": bus_name,
            "obj_path": obj_path,
            "owner": self._daemon_owner(),
            "version": str(props.get("Version") or ""),
            "active": props.get("ActiveProfile"),
            "profiles": profiles,
            "actions": list(props.get("Actions") or []),
            "holds": list(props.get("ActiveProfileHolds") or []),
            "degraded": str(props.get("PerformanceDegraded") or ""),
            "battery_aware": props.get("BatteryAware") if "BatteryAware" in props else None,
        }

    def available_profiles(self):
        return self.details()["profiles"]

    def get(self):
        return self.details()["active"]

    def set(self, value):
        bus_name, obj_path, props = self._endpoint()
        if not bus_name:
            return "PowerProfiles D-Bus service is not running"
        profs = [p.get("Profile") for p in (props or {}).get("Profiles", []) if isinstance(p, dict)]
        target = str(value)
        if profs and target not in profs:
            return f"profile '{target}' not supported ({', '.join(profs)})"
        return dbus_set_prop(bus_name, obj_path, bus_name, "ActiveProfile", GLib.Variant("s", target), system=True)

    def probe(self) -> ProviderStatus:
        d = self.details()
        notes = []
        if d["actions"]:
            notes.append(f"Actions: {', '.join(d['actions'])}")
        if d["battery_aware"] is not None:
            notes.append(f"Battery-aware: {'on' if d['battery_aware'] else 'off'}")
        if d["degraded"]:
            notes.append(f"Performance degraded: {d['degraded']}")
        return ProviderStatus(
            name="PowerProfilesProvider",
            domain=self.domain,
            available=d["available"],
            owner=d["owner"] or "none",
            version=d["version"],
            capabilities=d["profiles"],
            notes=notes,
        )
