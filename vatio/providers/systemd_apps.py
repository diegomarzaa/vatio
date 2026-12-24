"""Systemd user manager provider for app freeze/thaw, efficiency (CPUWeight=idle), and throttling."""

import os
import subprocess
from pathlib import Path

from gi.repository import GLib

from vatio.providers.base import Provider, ProviderStatus, dbus_call, dbus_get_prop, read_sysfs

SYSTEMD_DEST = "org.freedesktop.systemd1"
SYSTEMD_PATH = "/org/freedesktop/systemd1"
SYSTEMD_MGR = "org.freedesktop.systemd1.Manager"
SYSTEMD_UNIT = "org.freedesktop.systemd1.Unit"
UINT64_MAX = (1 << 64) - 1


def parse_cpu_list(text):
    """Parse Linux CPU range list like '8-15,18,20-21' into sorted ints."""
    cpus = set()
    for part in (text or "").strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            if lo.isdigit() and hi.isdigit():
                cpus.update(range(int(lo), int(hi) + 1))
        elif part.isdigit():
            cpus.add(int(part))
    return sorted(cpus)


def cpu_mask_bytes(cpu_indices):
    """Encode CPU indices as little-endian bitmask bytes for systemd AllowedCPUs."""
    if not cpu_indices:
        return []
    n_bytes = max(8, (max(cpu_indices) // 8) + 1)
    buf = bytearray(n_bytes)
    for idx in cpu_indices:
        buf[idx // 8] |= 1 << (idx % 8)
    return list(buf)


def ecores_cpus():
    """Return sorted E-core CPU indices on Intel hybrid CPUs, or [] on homogeneous CPUs."""
    path = Path("/sys/devices/cpu_atom/cpus")
    if not path.exists():
        return []
    return parse_cpu_list(read_sysfs(path, ""))


def uclamp_info():
    """Report whether cpu.uclamp.max exists and is honoured by the active cpufreq driver."""
    gov = read_sysfs("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "")
    drv = read_sysfs("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver", "")
    uid = os.getuid()
    uc_path = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/cpu.uclamp.max")
    supported = uc_path.exists()
    honoured = supported and gov == "schedutil"
    if not supported:
        note = "cpu.uclamp.max not exposed by kernel"
    elif honoured:
        note = "schedutil governor active: uclamp.max is honoured"
    else:
        note = f"{drv or 'cpufreq'} ({gov or 'unknown'}) ignores uclamp; using CPUWeight=idle & CPUQuota"
    return {"supported": supported, "honoured": honoured, "governor": gov, "driver": drv, "note": note}


class SystemdAppProvider(Provider):
    """Controls user app scopes/services through org.freedesktop.systemd1 (FreezeUnit/SetUnitProperties)."""

    domain = "apps"

    def _unit_obj(self, unit_name):
        try:
            res = dbus_call(
                SYSTEMD_DEST, SYSTEMD_PATH, SYSTEMD_MGR, "GetUnit",
                GLib.Variant("(s)", (unit_name,)), "(o)", system=False, timeout=1500,
            )
            return res[0] if res else None
        except Exception:  # noqa: BLE001
            return None

    def _unit_iface(self, unit_name):
        return "org.freedesktop.systemd1.Service" if unit_name.endswith(".service") else "org.freedesktop.systemd1.Scope"

    def _manager_supports_freeze(self):
        try:
            res = dbus_call(
                SYSTEMD_DEST, SYSTEMD_PATH, "org.freedesktop.DBus.Introspectable",
                "Introspect", None, "(s)", system=False, timeout=1500,
            )
            xml = res[0] if res else ""
            return 'name="FreezeUnit"' in xml and 'name="ThawUnit"' in xml
        except Exception:  # noqa: BLE001
            return False

    def freezer_state(self, unit_name, cgroup_path=None):
        """Return (is_frozen: bool, state_str: str)."""
        obj = self._unit_obj(unit_name)
        if obj:
            fs = dbus_get_prop(SYSTEMD_DEST, obj, SYSTEMD_UNIT, "FreezerState", system=False)
            if isinstance(fs, str) and fs:
                return (fs in ("frozen", "freezing"), fs)
        if cgroup_path:
            raw = read_sysfs(Path(cgroup_path) / "cgroup.freeze")
            if raw == "1":
                return True, "frozen"
            if raw == "0":
                return False, "running"
        return False, "unknown"

    def freeze(self, unit_name, cgroup_path=None):
        """Freeze a user unit via systemd FreezeUnit, falling back to raw cgroup.freeze if needed."""
        if unit_name:
            try:
                dbus_call(
                    SYSTEMD_DEST, SYSTEMD_PATH, SYSTEMD_MGR, "FreezeUnit",
                    GLib.Variant("(s)", (unit_name,)), None, system=False, timeout=3000,
                )
                return None
            except GLib.Error as e:
                # Fall back to raw cgroup only if systemd doesn't implement FreezeUnit or unit vanished
                msg = e.message or str(e)
                if "UnknownMethod" not in msg and "Freeze" not in msg and cgroup_path is None:
                    return msg
            except Exception as e:  # noqa: BLE001
                if cgroup_path is None:
                    return str(e)
        if cgroup_path:
            try:
                Path(cgroup_path, "cgroup.freeze").write_text("1")
                return None
            except OSError as e:
                return str(e)
        return f"cannot freeze {unit_name}"

    def thaw(self, unit_name, cgroup_path=None):
        """Thaw a user unit via systemd ThawUnit, falling back to raw cgroup.freeze if needed."""
        if unit_name:
            try:
                dbus_call(
                    SYSTEMD_DEST, SYSTEMD_PATH, SYSTEMD_MGR, "ThawUnit",
                    GLib.Variant("(s)", (unit_name,)), None, system=False, timeout=3000,
                )
                return None
            except GLib.Error as e:
                msg = e.message or str(e)
                if "UnknownMethod" not in msg and "Thaw" not in msg and cgroup_path is None:
                    return msg
            except Exception as e:  # noqa: BLE001
                if cgroup_path is None:
                    return str(e)
        if cgroup_path:
            try:
                Path(cgroup_path, "cgroup.freeze").write_text("0")
                return None
            except OSError as e:
                return str(e)
        return f"cannot thaw {unit_name}"

    def set_efficiency(self, unit_name, on, cgroup_path=None, pin_ecores=True):
        """Set Efficiency (CPUWeight=idle / cpu.idle=1) and optional E-core pinning."""
        props = [("CPUWeight", GLib.Variant("t", 0 if on else UINT64_MAX))]
        ecores = ecores_cpus() if pin_ecores else []
        if ecores or not on:
            # Clear AllowedCPUs when leaving efficiency even if pin_ecores changed
            if ecores and on:
                props.append(("AllowedCPUs", GLib.Variant("ay", cpu_mask_bytes(ecores))))
            elif not on and os.path.exists("/sys/devices/cpu_atom/cpus"):
                props.append(("AllowedCPUs", GLib.Variant("ay", [])))
        try:
            dbus_call(
                SYSTEMD_DEST, SYSTEMD_PATH, SYSTEMD_MGR, "SetUnitProperties",
                GLib.Variant("(sba(sv))", (unit_name, True, props)),
                None, system=False, timeout=3000,
            )
            return None
        except Exception as dbus_err:  # noqa: BLE001
            # Fallback to direct cpu.idle if available
            if cgroup_path and Path(cgroup_path, "cpu.idle").exists():
                try:
                    Path(cgroup_path, "cpu.idle").write_text("1" if on else "0")
                    return None
                except OSError as e:
                    return str(e)
            return str(dbus_err)

    def is_efficient(self, unit_name=None, cgroup_path=None):
        """True if unit/cgroup currently uses idle scheduling (CPUWeight=0 / cpu.idle=1)."""
        if cgroup_path:
            raw = read_sysfs(Path(cgroup_path) / "cpu.idle")
            if raw == "1":
                return True
        if unit_name:
            obj = self._unit_obj(unit_name)
            if obj:
                w = dbus_get_prop(SYSTEMD_DEST, obj, self._unit_iface(unit_name), "CPUWeight", system=False)
                if w == 0:
                    return True
        return False

    def set_throttle(self, unit_name, pct):
        """Throttle unit via CPUQuotaPerSecUSec (pct=None resets to infinity)."""
        usec = int(pct) * 10000 if pct else UINT64_MAX
        try:
            dbus_call(
                SYSTEMD_DEST, SYSTEMD_PATH, SYSTEMD_MGR, "SetUnitProperties",
                GLib.Variant("(sba(sv))", (unit_name, True, [("CPUQuotaPerSecUSec", GLib.Variant("t", usec))])),
                None, system=False, timeout=3000,
            )
            return None
        except Exception:  # noqa: BLE001
            quota = f"CPUQuota={int(pct)}%" if pct else "CPUQuota="
            try:
                r = subprocess.run(
                    ["systemctl", "--user", "set-property", "--runtime", unit_name, quota],
                    capture_output=True, text=True, timeout=10,
                )
                return None if r.returncode == 0 else (r.stderr.strip() or "systemctl failed")
            except (OSError, subprocess.TimeoutExpired) as e:
                return str(e)

    def probe(self) -> ProviderStatus:
        freeze_ok = self._manager_supports_freeze()
        uc = uclamp_info()
        ec = ecores_cpus()
        caps = []
        if freeze_ok:
            caps.append("FreezeUnit/ThawUnit")
        caps.append("CPUWeight=idle")
        caps.append("CPUQuota")
        if ec:
            caps.append(f"E-cores({len(ec)})")
        notes = [uc["note"]]
        return ProviderStatus(
            name="SystemdAppProvider",
            domain=self.domain,
            available=freeze_ok,
            owner="systemd user manager",
            capabilities=caps,
            notes=notes,
        )
