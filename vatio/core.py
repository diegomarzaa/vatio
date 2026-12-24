"""Core power/process engine: sysfs/UPower telemetry, systemd cgroups, containers, and reversible profiles.

Sleep = systemd FreezeUnit (fallback cgroup.freeze): 0% CPU while preserving memory/state.
Efficiency = systemd CPUWeight=idle (+ optional E-core pinning): runs only when CPU is otherwise idle.
Throttle = systemd CPUQuota cap (app stays responsive).
Containers pause via Docker/Podman (same kernel freezer mechanism). Nothing persists across reboot.
"""

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from vatio import tweaks
from vatio.config import (
    EMPTY_STATE, HISTORY_FILE, LEVELS, append_jsonl, boot_id, find_profile,
    load_config, normalize_level, state_lock,
)
from vatio.names import app_label
from vatio.providers.base import dbus_call, dbus_get_all
from vatio.providers.containers import ContainerProvider, group_containers
from vatio.providers.dgpu import DGPUProvider, dgpu_paths as _dgpu_paths, dgpu_users
from vatio.providers.radios import bluetooth_connected_devices
from vatio.providers.systemd_apps import SystemdAppProvider

UID = os.getuid()
USER_CG = Path(f"/sys/fs/cgroup/user.slice/user-{UID}.slice/user@{UID}.service")
SCAN_PARENTS = ("app.slice", "background.slice")

# Never frozen: critical desktop session components whose absence locks up the session.
PROTECTED_UNITS = {
    "dconf.service", "gnome-keyring-daemon.service", "gcr-ssh-agent.service",
    "gnome-session-monitor.service", "dbus.service", "dbus.socket", "vatio.service",
}
PROTECTED_PREFIXES = (
    "xdg-", "app-gnome\\x2dsession", "gnome-session", "gnome-shell",
    "snap.snapd-desktop-integration", "at-spi", "org.gnome.", "pipewire", "wireplumber",
    "evolution-source-registry", "gvfs-", "ibus", "fcitx", "gpg-agent", "ssh-agent",
    "app-vatio-", "app-gnome-vatio", "app-gnome-io.github.vatio", "io.github.vatio",
)
HELPER_EXES = {
    "chrome_crashpad_handler", "browser_crashpad_handler", "crashpad_handler",
    "bwrap", "xdg-dbus-proxy", "flatpak-session-helper", "snap-confine",
}
WORK_EXES = {
    "ssh", "scp", "sftp", "rsync", "cargo", "rustc", "gcc", "g++", "clang", "clang++",
    "cc1", "cc1plus", "ld", "lld", "make", "ninja", "cmake", "pytest", "jest", "vitest",
    "webpack", "vite", "esbuild", "docker-buildx", "apt", "dpkg", "flatpak", "dnf", "dnf5",
    "rpm", "pacman", "yay", "paru", "zypper", "nix", "podman", "go", "pip", "uv", "npm",
    "pnpm", "yarn", "codex", "claude", "aria2c", "curl", "wget", "rclone",
}
PRINT_APPS = {"evince", "papers", "okular", "libreoffice", "soffice.bin", "chrome", "firefox", "chromium", "cups"}

_systemd = SystemdAppProvider()
_containers = ContainerProvider()
_dgpu = DGPUProvider()


# ---------------------------------------------------------------- helpers

def _read(path, default=None):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def _unescape(s):
    return re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)


def _stat(pid):
    """(ppid, starttime) from /proc/pid/stat."""
    try:
        f = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(f[1]), int(f[19])
    except (OSError, IndexError, ValueError):
        return 0, 1 << 62


def _exe(pid):
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return _read(f"/proc/{pid}/comm", "") or ""


def _cg_pids(path):
    pids = []
    for root, _dirs, files in os.walk(path):
        if "cgroup.procs" in files:
            try:
                pids += [int(x) for x in Path(root, "cgroup.procs").read_text().split()]
            except (OSError, ValueError):
                pass
    return pids


def _cg_cpu_usec(path):
    for line in (_read(Path(path) / "cpu.stat", "") or "").splitlines():
        if line.startswith("usage_usec"):
            return int(line.split()[1])
    return 0


def _pid_io_bytes(pid):
    """Sum of /proc/<pid>/io read_bytes + write_bytes for transfer detection."""
    txt = _read(f"/proc/{pid}/io", "")
    if not txt:
        return 0
    total = 0
    for line in txt.splitlines():
        if line.startswith(("read_bytes:", "write_bytes:")):
            try:
                total += int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
    return total


def _pid_ctxt(pid):
    """Voluntary context switches (approximation of wakeups per second)."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("voluntary_ctxt_switches:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _own_unit():
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            parts = line.split("::", 1)[-1].split("/")
            for i, p in enumerate(parts):
                if p in SCAN_PARENTS and i + 1 < len(parts):
                    return parts[i + 1]
    except OSError:
        pass
    return None


def _flatpak_app_id(unit_name):
    """Extract Flatpak application ID from scope/unit names like app-flatpak-org.gnome.Boxes-123.scope."""
    if not unit_name.startswith("app-flatpak-"):
        return None
    rest = unit_name[len("app-flatpak-"):]
    rest = re.sub(r"-[^-]+\.(scope|service)$", "", rest)
    rest = re.sub(r"\.(scope|service)$", "", rest)
    app_id = _unescape(rest).strip().lower()
    return app_id or None


# ---------------------------------------------------------------- apps (cgroups + systemd)

@dataclass
class Unit:
    name: str              # cgroup/unit name (e.g. app-gnome-firefox-12345.scope)
    path: str
    key: str               # stable app/service identifier (executable, Flatpak ID, or service)
    kind: str              # app | service
    pids: list = field(default_factory=list)
    frozen: bool = False
    efficient: bool = False
    cpu_usec: int = 0
    mem_bytes: int = 0
    io_bytes: int = 0
    ctxt_switches: int = 0
    shared: set = field(default_factory=set)   # other apps living in the same cgroup (e.g. via xdg-open)


def scan_units():
    units, own = [], _own_unit()
    for parent in SCAN_PARENTS:
        base = USER_CG / parent
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for d in entries:
            n = d.name
            if not d.is_dir() or not n.endswith((".scope", ".service", ".slice")):
                continue
            if n == own or n in PROTECTED_UNITS or n.startswith(PROTECTED_PREFIXES):
                continue
            pids = _cg_pids(d)
            if not pids:
                continue
            shared = set()
            if n.endswith(".service"):
                kind, key = "service", _unescape(n[:-len(".service")])
            else:
                kind = "app"
                fp_id = _flatpak_app_id(n)
                stats = {p: _stat(p) for p in pids}
                exes = {p: _exe(p).lower() for p in pids}
                cands = [p for p in pids if exes[p] not in HELPER_EXES] or pids
                key = fp_id or exes[min(cands, key=lambda p: stats[p][1])]
                if not key:
                    continue
                pidset = set(pids)
                # Roots: processes whose parent is outside this cgroup. Distinct roots = shared cgroup.
                shared = {exes[p] for p in cands if stats[p][0] not in pidset and exes[p]} - {key}
            units.append(Unit(
                name=n, path=str(d), key=key, kind=kind, pids=pids, shared=shared,
                frozen=_read(d / "cgroup.freeze") == "1",
                efficient=_read(d / "cpu.idle") == "1",
                cpu_usec=_cg_cpu_usec(d),
                mem_bytes=int(_read(d / "memory.current", "0") or 0),
                io_bytes=sum(_pid_io_bytes(p) for p in pids),
                ctxt_switches=sum(_pid_ctxt(p) for p in pids),
            ))
    return units


def unit_of_pid(pid):
    if not pid or pid <= 1:
        return None
    try:
        cg = Path(f"/proc/{pid}/cgroup").read_text().split("::", 1)[-1].strip()
    except OSError:
        return None
    if f"user-{UID}.slice" not in cg:
        return None
    parts = cg.split("/")
    for i, p in enumerate(parts):
        if p in SCAN_PARENTS and i + 1 < len(parts):
            return parts[i + 1]
    return None


def freeze_unit_path(path, frozen, unit_name=None):
    """Freeze/thaw via systemd FreezeUnit/ThawUnit (falls back to raw cgroup.freeze)."""
    name = unit_name or Path(path).name
    return _systemd.freeze(name, path) if frozen else _systemd.thaw(name, path)


def apps_grouped(units=None):
    """key -> {key, kind, units[], frozen(all), efficient(all), cpu_usec, mem, io_bytes, ctxt_switches, shared}"""
    out = {}
    for u in units if units is not None else scan_units():
        g = out.setdefault(u.key, {
            "key": u.key, "kind": u.kind, "units": [], "cpu_usec": 0, "mem": 0,
            "io_bytes": 0, "ctxt_switches": 0, "shared": set(),
        })
        g["units"].append(u)
        g["shared"] |= u.shared
        g["cpu_usec"] += u.cpu_usec
        g["mem"] += u.mem_bytes
        g["io_bytes"] += u.io_bytes
        g["ctxt_switches"] += u.ctxt_switches
    for g in out.values():
        g["frozen"] = all(u.frozen for u in g["units"])
        g["efficient"] = all(u.efficient for u in g["units"])
    return out


def set_app_frozen(key, frozen):
    """Sleep/wake all units belonging to an app via systemd FreezeUnit/ThawUnit and record state."""
    groups = apps_grouped()
    g = groups.get(key)
    if not g:
        return f"not running: {key}"
    with state_lock() as st:
        for u in g["units"]:
            err = freeze_unit_path(u.path, frozen, unit_name=u.name)
            if err:
                return err
            if frozen and u.path not in st["frozen"]:
                st["frozen"].append(u.path)
            if not frozen:
                st["frozen"] = [p for p in st["frozen"] if p != u.path]
        if not frozen and key not in st["thawed"]:
            st["thawed"].append(key)
        if frozen:
            st["thawed"] = [k for k in st["thawed"] if k != key]
        if st["active_profile"] != "normal":
            st["modified"] = True
    return None


def set_unit_efficiency(name, on, path=None, pin_ecores=None):
    if pin_ecores is None:
        pin_ecores = bool(load_config().get("pin_efficient_to_ecores", True))
    return _systemd.set_efficiency(name, bool(on), cgroup_path=path, pin_ecores=pin_ecores)


def set_app_efficient(key, on):
    """Put an app into Efficiency (CPUWeight=idle + optional E-core pinning) or back to normal weight."""
    g = apps_grouped().get(key)
    if not g:
        return f"not running: {key}"
    pin_ecores = bool(load_config().get("pin_efficient_to_ecores", True))
    with state_lock() as st:
        eff_list = st.setdefault("efficient", [])
        for u in g["units"]:
            err = set_unit_efficiency(u.name, on, path=u.path, pin_ecores=pin_ecores)
            if err:
                return err
            if on and u.name not in eff_list:
                eff_list.append(u.name)
            if not on:
                st["efficient"] = [n for n in st["efficient"] if n != u.name]
        if not on and key not in st["thawed"]:
            st["thawed"].append(key)
        if on:
            st["thawed"] = [k for k in st["thawed"] if k != key]
        if st["active_profile"] != "normal":
            st["modified"] = True
    return None


def set_unit_throttle(name, pct):
    """Throttle a unit with CPUQuota (pct=None removes the limit)."""
    return _systemd.set_throttle(name, pct)


def set_app_throttled(key, on, pct=10):
    g = apps_grouped().get(key)
    if not g:
        return f"not running: {key}"
    with state_lock() as st:
        for u in g["units"]:
            err = set_unit_throttle(u.name, pct if on else None)
            if err:
                return err
            if on and u.name not in st["throttled"]:
                st["throttled"].append(u.name)
            if not on:
                st["throttled"] = [n for n in st["throttled"] if n != u.name]
        if st["active_profile"] != "normal":
            st["modified"] = True
    return None


# ---------------------------------------------------------------- safety guards

def _pids_by_unit(pids):
    out = {}
    for pid in pids:
        u = unit_of_pid(pid)
        if u:
            out.setdefault(u, set()).add(pid)
    return out


def _audio_stream_pids():
    """Return (playback_pids, capture_pids) via PipeWire/Pulse (pactl + pw-dump fallback)."""
    playback, capture = set(), set()
    for kind, dest in (("sink-inputs", playback), ("source-outputs", capture)):
        try:
            r = subprocess.run(["pactl", "-f", "json", "list", kind], capture_output=True, text=True, timeout=4)
            for item in json.loads(r.stdout or "[]"):
                if item.get("corked") is True:
                    continue
                pid = (item.get("properties") or {}).get("application.process.id")
                if pid and str(pid).isdigit():
                    dest.add(int(pid))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    # Also check PipeWire nodes via pw-dump for direct PipeWire calls/streams without PulseAudio bridge
    if shutil.which("pw-dump"):
        try:
            r = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=4)
            for obj in json.loads(r.stdout or "[]"):
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                info = obj.get("info") or {}
                if info.get("state") != "running":
                    continue
                props = info.get("props") or {}
                mc = str(props.get("media.class") or "")
                pid = props.get("application.process.id")
                if not pid or not str(pid).isdigit():
                    continue
                if mc.startswith("Stream/Output/Audio"):
                    playback.add(int(pid))
                elif mc.startswith("Stream/Input/Audio"):
                    capture.add(int(pid))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return playback, capture


def _audio_pids():
    playback, capture = _audio_stream_pids()
    return playback | capture


def _camera_pids(candidates):
    out = set()
    for pid in candidates:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                if os.readlink(f"/proc/{pid}/fd/{fd}").startswith("/dev/video"):
                    out.add(pid)
                    break
        except OSError:
            continue
    return out


def _printing_active():
    if not shutil.which("lpstat"):
        return False
    try:
        r = subprocess.run(["lpstat", "-o"], capture_output=True, text=True, timeout=2)
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def busy_reasons(units, fullscreen_keys=(), io_busy_keys=()):
    """key -> reason NOT to freeze automatically (audio, call/mic, camera, fullscreen, downloads, printing, work)."""
    reasons = {k: "fullscreen" for k in fullscreen_keys}
    for k in io_busy_keys:
        reasons.setdefault(k, "active transfer")
    unit_key = {u.name: u.key for u in units}

    playback, capture = _audio_stream_pids()
    for unit in _pids_by_unit(capture):
        if unit in unit_key:
            reasons.setdefault(unit_key[unit], "in a call / recording")
    for unit in _pids_by_unit(playback):
        if unit in unit_key:
            reasons.setdefault(unit_key[unit], "playing audio")

    all_pids = [p for u in units for p in u.pids]
    for unit in _pids_by_unit(_camera_pids(all_pids)):
        if unit in unit_key:
            reasons.setdefault(unit_key[unit], "using camera")

    if _printing_active():
        for u in units:
            if u.key in PRINT_APPS:
                reasons.setdefault(u.key, "printing")

    for u in units:
        if u.kind != "app" or u.key in reasons:
            continue
        for pid in u.pids:
            exe = _exe(pid).lower()
            if exe in WORK_EXES:
                reasons.setdefault(u.key, f"active task ({exe})")
                break
    return reasons


# ---------------------------------------------------------------- containers (Docker + Podman)

def docker_available():
    return _containers.available()


def list_containers():
    return _containers.list_containers()


def docker_cmd(action, names):
    return _containers.cmd(action, names)


def set_containers_paused(names, paused):
    """Pause or unpause containers in one batch call per runtime."""
    names = [n for n in names if n]
    if not names:
        return None
    err = docker_cmd("pause" if paused else "unpause", names)
    if err:
        return err
    with state_lock() as st:
        if paused:
            st["paused"] += [n for n in names if n not in st["paused"]]
        else:
            st["paused"] = [n for n in st["paused"] if n not in names]
        if st["active_profile"] != "normal":
            st["modified"] = True
    return None


def set_container_paused(name, paused):
    return set_containers_paused([name], paused)


def docker_groups(containers):
    return group_containers(containers)


def peripheral_batteries():
    """Connected peripheral batteries (mouse, keyboard, headphones) via UPower."""
    try:
        devs = dbus_call(
            "org.freedesktop.UPower", "/org/freedesktop/UPower", "org.freedesktop.UPower",
            "EnumerateDevices", None, "(ao)", system=True, timeout=2000,
        )[0]
    except Exception:  # noqa: BLE001
        return []
    icons = {
        5: "input-mouse-symbolic", 6: "input-keyboard-symbolic",
        17: "audio-headphones-symbolic", 18: "audio-headphones-symbolic",
        19: "audio-headphones-symbolic", 20: "audio-headphones-symbolic",
    }
    out = []
    for path in devs:
        if path.endswith("DisplayDevice"):
            continue
        props = dbus_get_all("org.freedesktop.UPower", path, "org.freedesktop.UPower.Device", system=True, timeout=1500)
        if not props:
            continue
        pct = props.get("Percentage", 0)
        if not props.get("IsPresent") or props.get("PowerSupply") or not pct or pct <= 0:
            continue
        model = (props.get("Model") or "").strip() or (props.get("NativePath") or "Peripheral")
        out.append({"model": model, "percent": int(round(pct)),
                    "icon": icons.get(props.get("Type"), "battery-good-symbolic")})
    return sorted(out, key=lambda d: d["model"].lower())


# ---------------------------------------------------------------- power & GPUs

def _power_supplies():
    bats, acs = [], []
    for d in sorted(Path("/sys/class/power_supply").glob("*")):
        t = _read(d / "type")
        if t == "Battery" and _read(d / "scope") != "Device":
            bats.append(d)
        elif t in ("Mains", "USB", "USB_PD") and _read(d / "scope") != "Device":
            acs.append(d)
    return bats, acs


def _bat_num(bat, name):
    v = _read(bat / name)
    return int(v) if v and v.lstrip("-").isdigit() else None


def _upower_display_percent():
    """Read UPower DisplayDevice Percentage so Vatio matches GNOME Shell top bar."""
    props = dbus_get_all(
        "org.freedesktop.UPower", "/org/freedesktop/UPower/devices/DisplayDevice",
        "org.freedesktop.UPower.Device", system=True, timeout=1500,
    )
    if props and props.get("IsPresent") and props.get("Percentage"):
        return int(round(float(props["Percentage"])))
    return None


def battery_status():
    bats, acs = _power_supplies()
    st = {"present": bool(bats), "percent": None, "watts": None, "status": "Unknown",
          "on_battery": False, "energy_wh": None, "full_wh": None, "design_wh": None,
          "hours_left": None, "cycles": None}
    if not bats:
        return st

    watts_sum, has_watts = 0.0, False
    en_sum, full_sum, design_sum = 0.0, 0.0, 0.0
    caps, statuses, cycles_list = [], [], []
    real_sysfs = all(str(b).startswith("/sys/class/power_supply") for b in bats)

    for bat in bats:
        cap = _bat_num(bat, "capacity")
        bstat = _read(bat / "status", "Unknown")
        statuses.append(bstat)
        cyc = _bat_num(bat, "cycle_count")
        if cyc and cyc > 0:
            cycles_list.append(cyc)
        pw = _bat_num(bat, "power_now")
        v_now = _bat_num(bat, "voltage_now")
        if pw is None and _bat_num(bat, "current_now") is not None and v_now is not None:
            pw = _bat_num(bat, "current_now") * v_now // 1_000_000
        if pw is not None:
            watts_sum += abs(pw) / 1e6
            has_watts = True

        en = _bat_num(bat, "energy_now")
        full = _bat_num(bat, "energy_full")
        design = _bat_num(bat, "energy_full_design")
        if en is None and full is None:
            v_ref = _bat_num(bat, "voltage_min_design") or v_now
            cn, cf, cd = _bat_num(bat, "charge_now"), _bat_num(bat, "charge_full"), _bat_num(bat, "charge_full_design")
            if v_ref:
                en = (cn * v_ref // 1_000_000) if cn is not None else None
                full = (cf * v_ref // 1_000_000) if cf is not None else None
                design = (cd * v_ref // 1_000_000) if cd is not None else None
        en_wh = en / 1e6 if en else 0.0
        full_wh = full / 1e6 if full else 0.0
        design_wh = design / 1e6 if design else 0.0
        en_sum += en_wh
        full_sum += full_wh
        design_sum += design_wh
        if cap is not None:
            caps.append((cap, full_wh or 1.0))

    st["energy_wh"] = en_sum if en_sum > 0 else None
    st["full_wh"] = full_sum if full_sum > 0 else None
    st["design_wh"] = design_sum if design_sum > 0 else None

    upower_pct = _upower_display_percent() if real_sysfs else None
    if upower_pct is not None:
        st["percent"] = min(100, max(0, upower_pct))
    elif st["energy_wh"] is not None and st["full_wh"]:
        st["percent"] = int(round(min(100.0, st["energy_wh"] * 100.0 / st["full_wh"])))
    elif caps:
        tot_w = sum(w for _, w in caps)
        st["percent"] = int(round(sum(c * w for c, w in caps) / tot_w))

    st["watts"] = watts_sum if has_watts else None
    st["cycles"] = max(cycles_list) if cycles_list else None
    if "Charging" in statuses:
        st["status"] = "Charging"
    elif "Discharging" in statuses:
        st["status"] = "Discharging"
    elif all(s == "Full" for s in statuses):
        st["status"] = "Full"
    elif statuses:
        st["status"] = statuses[0]

    ac_online = any(_read(ac / "online") == "1" for ac in acs)
    st["on_battery"] = (not ac_online) and st["status"] != "Charging"
    if st["on_battery"] and st["watts"] and st["watts"] > 0.3 and st["energy_wh"]:
        st["hours_left"] = st["energy_wh"] / st["watts"]
    return st


def dgpu_status():
    """{'present', 'awake', 'vendor', 'users': [exe names], 'supergfx'} without waking the GPU."""
    return _dgpu.status()


def mem_status():
    info = {}
    for line in (_read("/proc/meminfo", "") or "").splitlines():
        k, _, v = line.partition(":")
        info[k] = int(v.split()[0]) * 1024 if v.split() else 0
    total, avail = info.get("MemTotal", 1), info.get("MemAvailable", 0)
    return {"total": total, "available": avail, "avail_pct": avail * 100 / total}


# ---------------------------------------------------------------- profiles

def profile_tweaks(profile):
    """Target tweak values for a profile (level + explicit overrides), filtered by availability."""
    lvl = normalize_level(profile.get("level", "none"))
    target = dict(LEVELS.get(lvl, {}))
    for k, v in (profile.get("tweaks") or {}).items():
        if v is None or v == "":
            target.pop(k, None)
        else:
            target[k] = v
    return {k: v for k, v in target.items() if tweaks.available(k)}


def unit_targets(profile, cfg, units):
    """Return (to_sleep, to_efficiency, to_throttle, shared) Unit lists."""
    protected = set(cfg.get("protected_apps", []))
    keep = set(profile.get("keep_apps", [])) | protected
    freeze_others = bool(profile.get("freeze_others"))
    freeze_apps = set() if freeze_others else set(profile.get("freeze_apps", []))
    sleep, efficiency, throttle, shared = [], [], [], []
    mode = profile.get("others_mode", "sleep")
    others = efficiency if mode == "efficiency" else (throttle if mode == "throttle" else sleep)
    for u in units:
        if u.kind == "service":
            target = sleep if u.key in profile.get("freeze_services", []) and u.key not in protected else None
        elif u.key in freeze_apps and u.key not in protected:
            target = sleep
        elif freeze_others and u.key not in keep:
            target = others
        else:
            target = None
        if target is None:
            continue
        if u.shared and (u.shared & keep or not freeze_others):
            shared.append(u)
        else:
            target.append(u)
    return sleep, efficiency, throttle, shared


def _unit_targets(profile, cfg, units):
    """Compatibility 3-tuple helper (sleep, throttle_or_eff, shared) used by unit tests."""
    sleep, efficiency, throttle, shared = unit_targets(profile, cfg, units)
    return sleep, efficiency + throttle, shared


def preview(profile, cfg, units, containers):
    """What this profile would affect right now (shown in menu and profile editor)."""
    if profile.get("builtin"):
        return {"sleep": [], "efficiency": [], "throttle": [], "keep": [], "containers": 0, "tweaks": [], "normal": True}
    sleep, efficiency, throttle, shared = unit_targets(profile, cfg, units)
    sk = sorted({u.key for u in sleep})
    ek = sorted({u.key for u in efficiency} - set(sk))
    tk = sorted({u.key for u in throttle} - set(sk) - set(ek))
    keep = sorted({u.key for u in units if u.kind == "app"} - set(sk) - set(ek) - set(tk))
    tw = [{"key": k, "icon": tweaks.TWEAKS[k].get("icon", ""), "text": tweaks.short(k, v)}
          for k, v in profile_tweaks(profile).items() if k in tweaks.TWEAKS]
    if profile.get("bluetooth_if_unused") and "bluetooth" not in {t["key"] for t in tw} and tweaks.available("bluetooth"):
        tw.append({"key": "bluetooth", "icon": "bluetooth-active-symbolic", "text": "Bluetooth off if unused"})
    return {
        "sleep": sk,
        "efficiency": ek,
        "throttle": tk,
        "keep": keep,
        "shared": sorted(f"{u.key}+{'+'.join(sorted(u.shared))}" for u in shared),
        "containers": len(_container_targets(profile, containers)),
        "tweaks": tw,
        "normal": False,
    }


def profile_from_current(name, groups, containers, active_tweaks, throttled=(), efficient=()):
    """Create a profile capturing the current live state."""
    apps = [g for g in groups.values() if g["kind"] == "app"]
    throttled_set = set(throttled or ())
    efficient_set = set(efficient or ())
    asleep_apps = [g["key"] for g in apps if g["frozen"]]
    eff_apps = [g["key"] for g in apps if not g["frozen"]
                and (g.get("efficient") or any(u.name in efficient_set for u in g["units"]))]
    throttled_apps = [g["key"] for g in apps if not g["frozen"] and g["key"] not in eff_apps
                      and any(u.name in throttled_set for u in g["units"])]
    if asleep_apps:
        others_mode, active = "sleep", set(asleep_apps)
    elif eff_apps:
        others_mode, active = "efficiency", set(eff_apps)
    elif throttled_apps:
        others_mode, active = "throttle", set(throttled_apps)
    else:
        others_mode, active = "sleep", set()

    pid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "profile"
    paused = [c["name"] for c in containers if c["paused"]]
    return {
        "id": pid, "name": name, "icon": "", "level": "none",
        "freeze_others": bool(active), "others_mode": others_mode,
        "keep_apps": [g["key"] for g in apps if g["key"] not in active],
        "freeze_apps": [],
        "freeze_services": [g["key"] for g in groups.values() if g["kind"] == "service" and g["frozen"]],
        "containers": "pause_except" if paused else "keep",
        "keep_containers": [c["name"] for c in containers if not c["paused"]],
        "tweaks": dict(active_tweaks),
        "auto_freeze_idle_min": 0,
        "bluetooth_if_unused": False,
        "task_template": "",
    }


def _container_targets(profile, containers):
    mode = profile.get("containers", "keep")
    if mode == "pause_all":
        return [c["name"] for c in containers]
    if mode == "pause_except":
        keep = set(profile.get("keep_containers", []))
        return [c["name"] for c in containers if c["name"] not in keep]
    return []


def apply_profile(ref, record=True, context_apps=None, fullscreen_keys=(), io_busy_keys=(), notes=None):
    """Apply a profile after undoing anything the new one doesn't want. Returns list of errors."""
    notes = notes if notes is not None else []
    cfg = load_config()
    profile = find_profile(cfg, ref)
    if profile is None:
        return [f"profile not found: {ref}"]
    if profile["id"] == "normal":
        errs = restore_all()
        if record:
            _record(profile["id"], context_apps)
        return errs

    errors = []
    units = scan_units()
    containers = list_containers() if profile.get("containers", "keep") != "keep" else []
    sleep, efficiency, throttle, shared = unit_targets(profile, cfg, units)
    for u in shared:
        notes.append(f"{app_label(u.key)} stayed awake (shares cgroup with {', '.join(app_label(k) for k in sorted(u.shared))})")
    busy = busy_reasons(units, fullscreen_keys, io_busy_keys)
    for key in sorted({u.key for u in sleep + efficiency + throttle if u.key in busy and u.kind == "app"}):
        notes.append(f"{app_label(key)} stayed awake ({busy[key]})")
    sleep = [u for u in sleep if u.key not in busy or u.kind != "app"]
    efficiency = [u for u in efficiency if u.key not in busy]
    throttle = [u for u in throttle if u.key not in busy]

    want_frozen = {u.path: u.name for u in sleep}
    want_efficient = {u.name: u.path for u in efficiency}
    want_throttled = {u.name for u in throttle}
    want_paused = set(_container_targets(profile, containers))
    target_tweaks = profile_tweaks(profile)
    if profile.get("bluetooth_if_unused") and "bluetooth" not in target_tweaks and tweaks.available("bluetooth"):
        connected = bluetooth_connected_devices()
        if not connected:
            target_tweaks["bluetooth"] = False
        else:
            notes.append(f"Bluetooth stayed on (connected: {', '.join(connected[:2])})")

    pct = cfg.get("throttle_pct", 10)
    pin_ecores = bool(cfg.get("pin_efficient_to_ecores", True))

    with state_lock() as st:
        eff_state = st.setdefault("efficient", [])
        # 1) apps: sleep, efficiency, throttle
        for path in list(st["frozen"]):
            if path not in want_frozen:
                freeze_unit_path(path, False)
                st["frozen"].remove(path)
        for path, uname in want_frozen.items():
            err = freeze_unit_path(path, True, unit_name=uname)
            if err:
                errors.append(f"sleep {uname}: {err}")
            elif path not in st["frozen"]:
                st["frozen"].append(path)

        for name in list(eff_state):
            if name not in want_efficient:
                set_unit_efficiency(name, False, pin_ecores=pin_ecores)
                eff_state.remove(name)
        for name, cpath in want_efficient.items():
            if name not in eff_state:
                err = set_unit_efficiency(name, True, path=cpath, pin_ecores=pin_ecores)
                if err:
                    errors.append(f"efficiency {name}: {err}")
                else:
                    eff_state.append(name)

        for name in list(st["throttled"]):
            if name not in want_throttled:
                set_unit_throttle(name, None)
                st["throttled"].remove(name)
        for name in want_throttled - set(st["throttled"]):
            err = set_unit_throttle(name, pct)
            if err:
                errors.append(f"throttle {name}: {err}")
            else:
                st["throttled"].append(name)
        st["thawed"] = []

        # 2) containers
        unpause = [n for n in st["paused"] if n not in want_paused]
        if unpause:
            docker_cmd("unpause", unpause)
        st["paused"] = [n for n in st["paused"] if n in want_paused]
        pause = [c["name"] for c in containers if c["name"] in want_paused and not c["paused"]]
        err = docker_cmd("pause", pause)
        if err:
            errors.append(f"docker: {err}")
        else:
            st["paused"] += [n for n in pause if n not in st["paused"]]

        # 3) tweaks: restore old ones no longer requested, snapshot new ones
        back = {k: v for k, v in st["snapshot"].items() if k not in target_tweaks}
        for k, v in target_tweaks.items():
            if k not in st["snapshot"]:
                cur = tweaks.get(k)
                if cur is not None:
                    st["snapshot"][k] = cur
        errs = tweaks.set_many({**back, **target_tweaks}, allow_advanced=True)
        for k in back:
            if k not in errs:
                st["snapshot"].pop(k, None)
        errors += [f"{tweaks.TWEAKS.get(k, {}).get('label', k)}: {e}" for k, e in errs.items()]
        st["active_profile"] = profile["id"]
        st["modified"] = False
        st["boot_id"] = boot_id()
    if record:
        _record(profile["id"], context_apps)
    return errors


def restore_all():
    """Restore apps, containers, and system settings back to pre-profile state."""
    errors = []
    with state_lock() as st:
        for path in st.get("frozen", []):
            freeze_unit_path(path, False)
        for u in scan_units():                 # also wake anything frozen/efficient manually
            if u.frozen:
                freeze_unit_path(u.path, False, unit_name=u.name)
            if u.efficient:
                set_unit_efficiency(u.name, False, path=u.path)
        for name in st.get("efficient", []):
            set_unit_efficiency(name, False)
        for name in st.get("throttled", []):
            set_unit_throttle(name, None)
        if st.get("paused"):
            err = docker_cmd("unpause", st["paused"])
            if err:
                errors.append(f"docker: {err}")
        snap = dict(st.get("snapshot", {}))
        goal = st.get("goal") or {}
        for k, v in (goal.get("snapshot") or {}).items():
            snap.setdefault(k, v)
        errs = tweaks.set_many(snap, allow_advanced=True)
        errors += [f"{k}: {e}" for k, e in errs.items()]
        top_up = st.get("top_up", False)
        st.update({
            **EMPTY_STATE,
            "top_up": top_up,
            "snapshot": {k: v for k, v in snap.items() if k in errs},
            "boot_id": boot_id(),
        })
    return errors


def recover_after_boot():
    """After reboot: sysfs/cgroups reset automatically; restore persistent user tweaks."""
    with state_lock() as st:
        if not st["boot_id"] or st["boot_id"] == boot_id():
            return
        snap = dict(st.get("snapshot", {}))
        for k, v in ((st.get("goal") or {}).get("snapshot") or {}).items():
            snap.setdefault(k, v)
        user_back = {k: v for k, v in snap.items()
                     if tweaks.TWEAKS.get(k, {}).get("backend") == "user"}
        tweaks.set_many(user_back, allow_advanced=True)
        if st["paused"]:
            docker_cmd("unpause", st["paused"])
        st.update({**EMPTY_STATE, "boot_id": boot_id()})


def _record(profile_id, context_apps):
    st = battery_status()
    append_jsonl(HISTORY_FILE, {
        "ts": time.time(), "profile": profile_id,
        "apps": sorted(context_apps or []), "on_battery": st["on_battery"],
        "hour": time.localtime().tm_hour,
    })
