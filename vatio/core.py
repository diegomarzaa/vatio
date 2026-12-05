"""Core power/process engine: sysfs telemetry, cgroup apps, Docker, and reversible profiles.

Sleep = writing 1 to cgroup.freeze on the app's cgroup: 0% CPU while preserving all memory/state.
Throttle = CPUQuota cap via systemd user properties (app stays responsive). Containers pause with
`docker pause` (same kernel freezer mechanism). Nothing persists across a reboot.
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
from vatio.config import (EMPTY_STATE, HISTORY_FILE, LEVELS, append_jsonl, boot_id, find_profile,
                          load_config, normalize_level, state_lock)
from vatio.names import app_label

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
    "pnpm", "yarn", "codex", "claude",
}

VENDOR_NAMES = {
    "0x10de": "NVIDIA",
    "0x1002": "AMD",
    "0x8086": "Intel",
}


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


# ---------------------------------------------------------------- apps (cgroups)

@dataclass
class Unit:
    name: str              # cgroup name (e.g. app-gnome-firefox-12345.scope)
    path: str
    key: str               # stable app/service identifier (executable, Flatpak ID, or service)
    kind: str              # app | service
    pids: list = field(default_factory=list)
    frozen: bool = False
    cpu_usec: int = 0
    mem_bytes: int = 0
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
            units.append(Unit(name=n, path=str(d), key=key, kind=kind, pids=pids, shared=shared,
                              frozen=_read(d / "cgroup.freeze") == "1",
                              cpu_usec=_cg_cpu_usec(d),
                              mem_bytes=int(_read(d / "memory.current", "0") or 0),
                              ctxt_switches=sum(_pid_ctxt(p) for p in pids)))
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


def freeze_unit_path(path, frozen):
    try:
        Path(path, "cgroup.freeze").write_text("1" if frozen else "0")
        return None
    except OSError as e:
        return str(e)


def apps_grouped(units=None):
    """key -> {key, kind, units[], frozen(all), cpu_usec, mem, ctxt_switches, shared}"""
    out = {}
    for u in units if units is not None else scan_units():
        g = out.setdefault(u.key, {"key": u.key, "kind": u.kind, "units": [], "cpu_usec": 0, "mem": 0,
                                   "ctxt_switches": 0, "shared": set()})
        g["units"].append(u)
        g["shared"] |= u.shared
        g["cpu_usec"] += u.cpu_usec
        g["mem"] += u.mem_bytes
        g["ctxt_switches"] += u.ctxt_switches
    for g in out.values():
        g["frozen"] = all(u.frozen for u in g["units"])
    return out


def set_app_frozen(key, frozen):
    """Sleep/wake all cgroups belonging to an app and record state."""
    groups = apps_grouped()
    g = groups.get(key)
    if not g:
        return f"not running: {key}"
    with state_lock() as st:
        for u in g["units"]:
            err = freeze_unit_path(u.path, frozen)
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


def set_unit_throttle(name, pct):
    """Throttle a cgroup with CPUQuota (pct=None removes the limit)."""
    quota = f"CPUQuota={int(pct)}%" if pct else "CPUQuota="
    try:
        r = subprocess.run(["systemctl", "--user", "set-property", "--runtime", name, quota],
                           capture_output=True, text=True, timeout=10)
        return None if r.returncode == 0 else (r.stderr.strip() or "systemctl failed")
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)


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


def _audio_pids():
    """PIDs currently playing audio or holding an open mic (PipeWire/Pulse via pactl)."""
    pids = set()
    for kind in ("sink-inputs", "source-outputs"):
        try:
            r = subprocess.run(["pactl", "-f", "json", "list", kind], capture_output=True, text=True, timeout=5)
            for item in json.loads(r.stdout or "[]"):
                props = item.get("properties", {})
                if item.get("corked") is True:
                    continue
                pid = props.get("application.process.id")
                if pid and str(pid).isdigit():
                    pids.add(int(pid))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return pids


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


def busy_reasons(units, fullscreen_keys=()):
    """key -> reason NOT to freeze automatically (audio, camera, fullscreen, active dev work)."""
    reasons = {k: "fullscreen" for k in fullscreen_keys}
    unit_key = {u.name: u.key for u in units}
    for unit in _pids_by_unit(_audio_pids()):
        if unit in unit_key:
            reasons.setdefault(unit_key[unit], "playing audio")
    all_pids = [p for u in units for p in u.pids]
    for unit in _pids_by_unit(_camera_pids(all_pids)):
        if unit in unit_key:
            reasons.setdefault(unit_key[unit], "using camera")
    for u in units:
        if u.kind != "app" or u.key in reasons:
            continue
        for pid in u.pids:
            exe = _exe(pid).lower()
            if exe in WORK_EXES:
                reasons.setdefault(u.key, f"active task ({exe})")
                break
    return reasons


# ---------------------------------------------------------------- docker

def docker_available():
    return shutil.which("docker") is not None


def _container_cg(cid):
    for p in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope", f"/sys/fs/cgroup/docker/{cid}"):
        if os.path.exists(p):
            return p
    return f"/sys/fs/cgroup/system.slice/docker-{cid}.scope"


def list_containers():
    try:
        r = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.State}}"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            cid, name, st = parts
            cg = _container_cg(cid)
            out.append({"id": cid, "name": name, "paused": st == "paused",
                        "cpu_usec": _cg_cpu_usec(cg), "mem": int(_read(f"{cg}/memory.current", "0") or 0)})
    return out


def docker_cmd(action, names):
    if not names:
        return None
    try:
        r = subprocess.run(["docker", action, *names], capture_output=True, text=True, timeout=60)
        return None if r.returncode == 0 else r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)


def set_containers_paused(names, paused):
    """Pause or unpause containers in one Docker call."""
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


def _container_prefix(name):
    m = re.match(r"^(.+?)-[^-]+-\d+$", name)
    if m:
        return m.group(1)
    if "_" in name:
        return name.split("_", 1)[0]
    if "-" in name:
        return name.split("-", 1)[0]
    return ""


def docker_groups(containers):
    """Group containers by Compose project/prefix (>=2 containers); standalone ones in `singles`."""
    buckets, counts = {}, {}
    for c in containers:
        pref = _container_prefix(c["name"])
        buckets.setdefault(pref, []).append(c)
        if pref:
            counts[pref] = counts.get(pref, 0) + 1
    groups, singles = [], []
    for pref, items in sorted(buckets.items()):
        ordered = sorted(items, key=lambda c: c["name"])
        if pref and counts.get(pref, 0) >= 2:
            groups.append({"name": pref, "containers": ordered})
        else:
            singles.extend(ordered)
    singles.sort(key=lambda c: c["name"])
    return {"groups": groups, "singles": singles}


def peripheral_batteries():
    """Connected peripheral batteries (mouse, keyboard, headphones) via UPower."""
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        devs = bus.call_sync("org.freedesktop.UPower", "/org/freedesktop/UPower", "org.freedesktop.UPower",
                             "EnumerateDevices", None, GLib.VariantType("(ao)"),
                             Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
    except Exception:  # noqa: BLE001
        return []
    icons = {5: "input-mouse-symbolic", 6: "input-keyboard-symbolic",
             17: "audio-headphones-symbolic", 18: "audio-headphones-symbolic",
             19: "audio-headphones-symbolic", 20: "audio-headphones-symbolic"}
    out = []
    for path in devs:
        if path.endswith("DisplayDevice"):
            continue
        try:
            props = bus.call_sync("org.freedesktop.UPower", path, "org.freedesktop.DBus.Properties",
                                  "GetAll", GLib.Variant("(s)", ("org.freedesktop.UPower.Device",)),
                                  GLib.VariantType("(a{sv})"), Gio.DBusCallFlags.NONE, 1500, None).unpack()[0]
        except Exception:  # noqa: BLE001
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


def _dgpu_paths():
    gpus = [d for d in sorted(Path("/sys/bus/pci/devices").glob("*"))
            if (_read(d / "class", "") or "").startswith("0x03")]
    out = []
    for d in gpus:
        cls = _read(d / "class", "") or ""
        boot_vga = _read(d / "boot_vga")
        if cls.startswith("0x0302") or (len(gpus) >= 2 and boot_vga != "1"):
            out.append(d)
    return out


def _bat_num(bat, name):
    v = _read(bat / name)
    return int(v) if v and v.lstrip("-").isdigit() else None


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
    if st["energy_wh"] is not None and st["full_wh"]:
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
    """{'present', 'awake', 'vendor', 'users': [exe names]} without waking the GPU."""
    paths = _dgpu_paths()
    if not paths:
        return {"present": False, "awake": False, "vendor": "Discrete", "users": []}
    vendors = [VENDOR_NAMES.get(_read(p / "vendor"), "Discrete") for p in paths]
    vendor = vendors[0] if len(set(vendors)) == 1 else "Discrete"
    awake = any(_read(p / "power/runtime_status") == "active" for p in paths)
    return {"present": True, "awake": awake, "vendor": vendor, "users": dgpu_users(paths) if awake else []}


def dgpu_users(paths=None):
    paths = paths if paths is not None else _dgpu_paths()
    dri_nodes = set()
    has_nvidia = False
    for p in paths:
        if _read(p / "vendor") == "0x10de":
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
                if tgt in dri_nodes or (has_nvidia and re.fullmatch(r"/dev/nvidia\d+", tgt)):
                    users.add(_exe(int(pid)))
                    break
        except OSError:
            continue
    return sorted(users)


def mem_status():
    info = {}
    for line in (_read("/proc/meminfo", "") or "").splitlines():
        k, _, v = line.partition(":")
        info[k] = int(v.split()[0]) * 1024 if v.split() else 0
    total, avail = info.get("MemTotal", 1), info.get("MemAvailable", 0)
    return {"total": total, "available": avail, "avail_pct": avail * 100 / total}


# ---------------------------------------------------------------- profiles

def profile_tweaks(profile):
    """Target tweak values for a profile (level + explicit overrides)."""
    lvl = normalize_level(profile.get("level", "none"))
    target = dict(LEVELS.get(lvl, {}))
    for k, v in (profile.get("tweaks") or {}).items():
        if v is None or v == "":
            target.pop(k, None)
        else:
            target[k] = v
    return {k: v for k, v in target.items() if tweaks.available(k)}


def _unit_targets(profile, cfg, units):
    """Return (to_sleep, to_throttle, shared) Unit lists.
    A cgroup shared with an app that must stay awake is skipped to avoid side effects.
    """
    protected = set(cfg.get("protected_apps", []))
    keep = set(profile.get("keep_apps", [])) | protected
    freeze_others = bool(profile.get("freeze_others"))
    freeze_apps = set() if freeze_others else set(profile.get("freeze_apps", []))
    sleep, throttle, shared = [], [], []
    others = throttle if profile.get("others_mode") == "throttle" else sleep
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
    return sleep, throttle, shared


def preview(profile, cfg, units, containers):
    """What this profile would affect right now (shown in menu and profile editor)."""
    if profile.get("builtin"):
        return {"sleep": [], "throttle": [], "keep": [], "containers": 0, "tweaks": [], "normal": True}
    sleep, throttle, shared = _unit_targets(profile, cfg, units)
    sk = sorted({u.key for u in sleep})
    tk = sorted({u.key for u in throttle} - set(sk))
    keep = sorted({u.key for u in units if u.kind == "app"} - set(sk) - set(tk))
    tw = [{"key": k, "icon": tweaks.TWEAKS[k].get("icon", ""), "text": tweaks.short(k, v)}
          for k, v in profile_tweaks(profile).items() if k in tweaks.TWEAKS]
    return {"sleep": sk, "throttle": tk, "keep": keep,
            "shared": sorted(f"{u.key}+{'+'.join(sorted(u.shared))}" for u in shared),
            "containers": len(_container_targets(profile, containers)), "tweaks": tw, "normal": False}


def profile_from_current(name, groups, containers, active_tweaks, throttled=()):
    """Create a profile capturing the current live state."""
    apps = [g for g in groups.values() if g["kind"] == "app"]
    throttled_set = set(throttled or ())
    asleep_apps = [g["key"] for g in apps if g["frozen"]]
    throttled_apps = [g["key"] for g in apps if not g["frozen"]
                      and any(u.name in throttled_set for u in g["units"])]
    use_throttle = (not asleep_apps) and bool(throttled_apps)
    pid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "profile"
    paused = [c["name"] for c in containers if c["paused"]]
    active = set(throttled_apps if use_throttle else asleep_apps)
    return {
        "id": pid, "name": name, "icon": "", "level": "none",
        "freeze_others": bool(active), "others_mode": "throttle" if use_throttle else "sleep",
        "keep_apps": [g["key"] for g in apps if g["key"] not in active],
        "freeze_apps": [],
        "freeze_services": [g["key"] for g in groups.values() if g["kind"] == "service" and g["frozen"]],
        "containers": "pause_except" if paused else "keep",
        "keep_containers": [c["name"] for c in containers if not c["paused"]],
        "tweaks": dict(active_tweaks),
    }


def _container_targets(profile, containers):
    mode = profile.get("containers", "keep")
    if mode == "pause_all":
        return [c["name"] for c in containers]
    if mode == "pause_except":
        keep = set(profile.get("keep_containers", []))
        return [c["name"] for c in containers if c["name"] not in keep]
    return []


def apply_profile(ref, record=True, context_apps=None, fullscreen_keys=(), notes=None):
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
    sleep, throttle, shared = _unit_targets(profile, cfg, units)
    for u in shared:
        notes.append(f"{app_label(u.key)} stayed awake (shares cgroup with {', '.join(app_label(k) for k in sorted(u.shared))})")
    busy = busy_reasons(units, fullscreen_keys)
    for key in sorted({u.key for u in sleep + throttle if u.key in busy and u.kind == "app"}):
        notes.append(f"{app_label(key)} stayed awake ({busy[key]})")
    sleep = [u for u in sleep if u.key not in busy or u.kind != "app"]
    throttle = [u for u in throttle if u.key not in busy]
    want_frozen = {u.path for u in sleep}
    want_throttled = {u.name for u in throttle}
    want_paused = set(_container_targets(profile, containers))
    target_tweaks = profile_tweaks(profile)
    pct = cfg.get("throttle_pct", 10)

    with state_lock() as st:
        # 1) apps: sleep & throttle
        for path in list(st["frozen"]):
            if path not in want_frozen:
                freeze_unit_path(path, False)
                st["frozen"].remove(path)
        for path in want_frozen:
            err = freeze_unit_path(path, True)
            if err:
                errors.append(f"sleep {Path(path).name}: {err}")
            elif path not in st["frozen"]:
                st["frozen"].append(path)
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
        errs = tweaks.set_many({**back, **target_tweaks})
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
        for path in st["frozen"]:
            freeze_unit_path(path, False)
        for u in scan_units():                 # also wake anything frozen manually
            if u.frozen:
                freeze_unit_path(u.path, False)
        for name in st["throttled"]:
            set_unit_throttle(name, None)
        if st["paused"]:
            err = docker_cmd("unpause", st["paused"])
            if err:
                errors.append(f"docker: {err}")
        errs = tweaks.set_many(st["snapshot"])
        errors += [f"{k}: {e}" for k, e in errs.items()]
        top_up = st.get("top_up", False)
        st.update({**EMPTY_STATE, "top_up": top_up,
                   "snapshot": {k: v for k, v in st["snapshot"].items() if k in errs},
                   "boot_id": boot_id()})
    return errors


def recover_after_boot():
    """After reboot: sysfs/cgroups reset automatically; restore persistent user tweaks."""
    with state_lock() as st:
        if not st["boot_id"] or st["boot_id"] == boot_id():
            return
        user_back = {k: v for k, v in st["snapshot"].items()
                     if tweaks.TWEAKS.get(k, {}).get("backend") == "user"}
        tweaks.set_many(user_back)
        if st["paused"]:
            docker_cmd("unpause", st["paused"])
        st.update({**EMPTY_STATE, "boot_id": boot_id()})


def _record(profile_id, context_apps):
    st = battery_status()
    append_jsonl(HISTORY_FILE, {"ts": time.time(), "profile": profile_id,
                                "apps": sorted(context_apps or []), "on_battery": st["on_battery"],
                                "hour": time.localtime().tm_hour})
