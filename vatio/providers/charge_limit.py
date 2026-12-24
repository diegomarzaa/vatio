"""Battery charge-limit provider: UPower -> asusd -> vatio-helper fallback."""

import glob
import os

from gi.repository import GLib

from vatio.providers.base import (
    Provider, ProviderStatus, dbus_call, dbus_get_all, dbus_get_prop, dbus_name_owner,
    dbus_set_prop, read_sysfs, read_sysfs_int,
)

UPOWER = ("org.freedesktop.UPower", "/org/freedesktop/UPower", "org.freedesktop.UPower.Device")
ASUSD_NEW = ("xyz.ljones.Asusd", "/xyz/ljones", "xyz.ljones.Platform")
ASUSD_OLD = ("org.asuslinux.Daemon", "/org/asuslinux/Charge")


def sysfs_charge_limit_paths():
    out = []
    for end_path in sorted(glob.glob("/sys/class/power_supply/*/charge_control_end_threshold")):
        sup = os.path.dirname(end_path)
        if read_sysfs(f"{sup}/type") == "Battery" and read_sysfs(f"{sup}/scope") != "Device":
            out.append(end_path)
    return out


class ChargeLimitProvider(Provider):
    """Manages battery charge threshold via UPower (GNOME 48+), asusd, or sysfs helper."""

    domain = "charge_limit"

    def _upower_battery(self):
        try:
            devs = dbus_call(UPOWER[0], UPOWER[1], UPOWER[0], "EnumerateDevices", None, "(ao)", system=True)
        except Exception:  # noqa: BLE001
            return None, None
        for path in (devs or [[]])[0]:
            if path.endswith("DisplayDevice"):
                continue
            props = dbus_get_all(UPOWER[0], path, UPOWER[2], system=True)
            if props and props.get("Type") == 2 and props.get("ChargeThresholdSupported"):
                return path, props
        return None, None

    def _asusd_backend(self):
        if dbus_name_owner(ASUSD_NEW[0], system=True):
            props = dbus_get_all(ASUSD_NEW[0], ASUSD_NEW[1], ASUSD_NEW[2], system=True)
            if props and "ChargeControlEndThreshold" in props:
                return ("asusd_new", props.get("ChargeControlEndThreshold"))
        if dbus_name_owner(ASUSD_OLD[0], system=True):
            try:
                res = dbus_call(ASUSD_OLD[0], ASUSD_OLD[1], ASUSD_OLD[0], "Limit", None, "(y)", system=True)
                if res:
                    return ("asusd_old", int(res[0]))
            except Exception:  # noqa: BLE001
                pass
        return (None, None)

    def detect_backend(self):
        """Return (backend_id, owner_label, details_dict)."""
        up_path, up_props = self._upower_battery()
        if up_path:
            return "upower", "UPower (GNOME)", {"path": up_path, "props": up_props}
        as_kind, as_val = self._asusd_backend()
        if as_kind:
            return "asusd", "asusd", {"kind": as_kind, "value": as_val}
        if sysfs_charge_limit_paths():
            return "helper", "vatio-helper (sysfs)", {"paths": sysfs_charge_limit_paths()}
        return "none", "unsupported", {}

    def supported(self):
        backend, _, _ = self.detect_backend()
        return backend != "none"

    def owner_label(self):
        _, label, _ = self.detect_backend()
        return label

    def get(self):
        backend, _, info = self.detect_backend()
        if backend == "upower":
            props = info["props"]
            enabled = bool(props.get("ChargeThresholdEnabled"))
            end = props.get("ChargeEndThreshold")
            if not enabled:
                return 100
            return int(end) if end else 80
        if backend == "asusd":
            return int(info["value"]) if info.get("value") is not None else None
        if backend == "helper":
            for p in info["paths"]:
                v = read_sysfs_int(p)
                if v is not None:
                    return v
        return None

    def set(self, value, helper_fn=None):
        """Set threshold (50..100 or None=100). Uses UPower/asusd first, helper only as fallback."""
        target = 100 if value is None else int(value)
        backend, _, info = self.detect_backend()
        if backend == "upower":
            enable = target < 100
            try:
                dbus_call(
                    UPOWER[0], info["path"], UPOWER[2], "EnableChargeThreshold",
                    GLib.Variant("(b)", (enable,)), None, system=True, timeout=3000,
                )
            except GLib.Error as e:
                return e.message
            except Exception as e:  # noqa: BLE001
                return str(e)
            # If user requested a specific threshold different from UPower's current EndThreshold
            # and helper is available, update sysfs threshold too when supported.
            cur_end = info["props"].get("ChargeEndThreshold")
            if enable and cur_end and int(cur_end) != target and helper_fn is not None:
                res = helper_fn({"charge_limit": str(target)})
                return res.get("charge_limit")
            return None

        if backend == "asusd":
            if info["kind"] == "asusd_new":
                return dbus_set_prop(
                    ASUSD_NEW[0], ASUSD_NEW[1], ASUSD_NEW[2],
                    "ChargeControlEndThreshold", GLib.Variant("y", target), system=True,
                )
            try:
                dbus_call(
                    ASUSD_OLD[0], ASUSD_OLD[1], ASUSD_OLD[0], "SetLimit",
                    GLib.Variant("(y)", (target,)), None, system=True, timeout=3000,
                )
                return None
            except GLib.Error as e:
                return e.message
            except Exception as e:  # noqa: BLE001
                return str(e)

        if backend == "helper":
            if helper_fn is None:
                return "system helper is required"
            res = helper_fn({"charge_limit": str(target)})
            return res.get("charge_limit")

        return "charge limit not supported on this laptop"

    def set_top_up(self, enabled, configured_limit=80, helper_fn=None):
        target = 100 if enabled else (configured_limit or 100)
        return self.set(target, helper_fn=helper_fn)

    def probe(self) -> ProviderStatus:
        backend, label, info = self.detect_backend()
        notes = []
        if backend == "upower":
            p = info["props"]
            notes.append(
                f"Enabled={bool(p.get('ChargeThresholdEnabled'))} "
                f"Start={p.get('ChargeStartThreshold')} End={p.get('ChargeEndThreshold')}"
            )
        elif backend == "helper":
            notes.append("Using sysfs helper fallback (no UPower ChargeThresholdSupported)")
        return ProviderStatus(
            name="ChargeLimitProvider",
            domain=self.domain,
            available=backend != "none",
            owner=label,
            capabilities=[backend] if backend != "none" else [],
            notes=notes,
        )
