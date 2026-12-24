"""Discrete GPU status provider (PCI runtime PM + supergfxd read-only detection)."""

import os
import re
import time
from pathlib import Path

from vatio.providers.base import Provider, ProviderStatus, dbus_call, dbus_name_owner, read_sysfs

_NVIDIA_DEV_RE = re.compile(r"/dev/nvidia\d+")

VENDOR_NAMES = {
    "0x10de": "NVIDIA",
    "0x1002": "AMD",
    "0x8086": "Intel",
}


def dgpu_paths():
    gpus = [d for d in sorted(Path("/sys/bus/pci/devices").glob("*"))
            if (read_sysfs(d / "class", "") or "").startswith("0x03")]
    out = []
    for d in gpus:
        cls = read_sysfs(d / "class", "") or ""
        boot_vga = read_sysfs(d / "boot_vga")
        if cls.startswith("0x0302") or (len(gpus) >= 2 and boot_vga != "1"):
            out.append(d)
    return out


def _exe_of(pid):
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return read_sysfs(f"/proc/{pid}/comm", "") or ""


def dgpu_users(paths=None):
    paths = paths if paths is not None else dgpu_paths()
    dri_nodes = set()
    has_nvidia = False
    for p in paths:
        if read_sysfs(p / "vendor") == "0x10de":
            has_nvidia = True
        drm_dir = p / "drm"
        if drm_dir.is_dir():
            for child in drm_dir.iterdir():
                if child.name.startswith(("card", "renderD")):
                    dri_nodes.add(f"/dev/dri/{child.name}")
    users = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                tgt = os.readlink(f"/proc/{pid}/fd/{fd}")
                if tgt in dri_nodes or (has_nvidia and _NVIDIA_DEV_RE.fullmatch(tgt)):
                    exe = _exe_of(int(pid))
                    if exe:
                        users.add(exe)
                    break
        except OSError:
            continue
    display_servers = {"xorg", "xwayland", "gnome-shell", "kwin_wayland", "sway"}
    return sorted(users, key=lambda u: (u.lower() in display_servers, u.lower()))


def supergfx_mode():
    """Return supergfxd GPU mode name ('Hybrid', 'Integrated', 'AsusMuxDgpu', ...) if running."""
    if not dbus_name_owner("org.supergfxctl.Daemon", system=True):
        return None
    modes = {0: "Hybrid", 1: "Integrated", 2: "NvidiaNoModeset", 3: "Vfio", 4: "AsusEgpu", 5: "AsusMuxDgpu"}
    try:
        res = dbus_call(
            "org.supergfxctl.Daemon", "/org/supergfxctl/Gfx",
            "org.supergfxctl.Daemon", "Mode", None, "(u)", system=True, timeout=1500,
        )
        return modes.get(res[0], str(res[0])) if res else None
    except Exception:  # noqa: BLE001
        return None


class DGPUProvider(Provider):
    """Monitors discrete GPU runtime power state without ever waking the device."""

    domain = "dgpu"

    def __init__(self):
        self._supergfx_cache = (0.0, None)

    def _cached_supergfx(self):
        now = time.monotonic()
        ts, val = self._supergfx_cache
        if now - ts >= 60:
            val = supergfx_mode()
            self._supergfx_cache = (now, val)
        return val

    def status(self):
        paths = dgpu_paths()
        if not paths:
            return {"present": False, "awake": False, "vendor": "Discrete", "users": [], "supergfx": None}
        vendors = [VENDOR_NAMES.get(read_sysfs(p / "vendor"), "Discrete") for p in paths]
        vendor = vendors[0] if len(set(vendors)) == 1 else "Discrete"
        awake = any(read_sysfs(p / "power/runtime_status") == "active" for p in paths)
        return {
            "present": True,
            "awake": awake,
            "vendor": vendor,
            "users": dgpu_users(paths) if awake else [],
            "supergfx": self._cached_supergfx(),
        }

    def get(self):
        return self.status()

    def probe(self) -> ProviderStatus:
        st = self.status()
        owner = "supergfxd" if st.get("supergfx") else ("kernel runtime D3" if st["present"] else "none")
        notes = []
        if st.get("supergfx"):
            notes.append(f"supergfxd mode: {st['supergfx']}")
        return ProviderStatus(
            name="DGPUProvider",
            domain=self.domain,
            available=st["present"],
            owner=owner,
            capabilities=[st["vendor"]] if st["present"] else [],
            notes=notes,
        )
