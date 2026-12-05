"""Closed action vocabulary shared by the shell menu, Settings app, CLI, and Assistant.

Every action is a dict with "type". execute() returns None on success or an error string.
Actions that depend on daemon runtime state (dismiss_alert, write_context, work_screen_off, etc.)
are handled directly in daemon.py.
"""

import re

from vatio import core, tweaks
from vatio.config import LEVELS, find_profile, load_config, normalize_level, read_state, save_config, state_lock


def unique_id(cfg, base):
    base = re.sub(r"[^a-z0-9]+", "-", str(base).lower()).strip("-") or "profile"
    pid, n = base, 2
    while any(p["id"] == pid for p in cfg["profiles"]):
        pid, n = f"{base}-{n}", n + 1
    return pid


def _app(a):
    return str(a.get("app", "")).strip().lower()


def _set_app_state(key, target_state):
    g = core.apps_grouped().get(key)
    if not g:
        return f"not running: {key}"
    throttled_set = set(read_state().get("throttled", []))
    is_throttled = any(u.name in throttled_set for u in g["units"])
    pct = load_config().get("throttle_pct", 10)
    if target_state != "sleep" and g["frozen"]:
        if err := core.set_app_frozen(key, False):
            return err
    if target_state != "throttle" and is_throttled:
        if err := core.set_app_throttled(key, False):
            return err
    if target_state == "throttle" and not is_throttled:
        return core.set_app_throttled(key, True, pct)
    if target_state == "sleep" and not g["frozen"]:
        return core.set_app_frozen(key, True)
    return None


def execute(a, notes=None):
    t = a.get("type")
    try:
        if t == "apply_profile":
            return "; ".join(core.apply_profile(a.get("profile", ""), notes=notes)) or None
        if t == "restore":
            return "; ".join(core.restore_all()) or None
        if t in ("freeze", "thaw"):
            return core.set_app_frozen(_app(a), t == "freeze")
        if t in ("throttle", "unthrottle"):
            return core.set_app_throttled(_app(a), t == "throttle", load_config().get("throttle_pct", 10))
        if t == "set_app_state":
            st = str(a.get("state", "")).strip().lower()
            if st not in ("awake", "throttle", "sleep"):
                return f"unknown app state: {st}"
            return _set_app_state(_app(a), st)
        if t in ("pause_container", "unpause_container"):
            return core.set_containers_paused([a.get("name", "")], t == "pause_container")
        if t == "pause_containers":
            names = a.get("names")
            if names == "all" or names is None:
                names = [c["name"] for c in core.list_containers()]
            return core.set_containers_paused(list(names), bool(a.get("paused", True)))
        if t == "save_current":
            cfg = load_config()
            st = read_state()
            snap = st["snapshot"]
            prof = core.profile_from_current(
                a.get("name") or "My profile", core.apps_grouped(), core.list_containers(),
                {k: tweaks.get(k) for k in snap}, throttled=st.get("throttled", []))
            prof["id"] = unique_id(cfg, a.get("id") or prof["id"])
            cfg["profiles"].append(prof)
            save_config(cfg)
            with state_lock() as cur:
                cur["active_profile"] = prof["id"]
                cur["modified"] = False
                cur["thawed"] = []
            return None
        if t == "update_current_profile":
            st = read_state()
            pid = st["active_profile"]
            if pid == "normal":
                return "no active profile to update"
            cfg = load_config()
            idx = next((i for i, p in enumerate(cfg["profiles"]) if p["id"] == pid and not p.get("builtin")), None)
            if idx is None:
                return "active profile cannot be edited"
            old = cfg["profiles"][idx]
            active_tw = {k: tweaks.get(k) for k in st["snapshot"]}
            prof = core.profile_from_current(old["name"], core.apps_grouped(), core.list_containers(),
                                             active_tw, throttled=st.get("throttled", []))
            lvl = normalize_level(old.get("level", "none"))
            base_tw = LEVELS.get(lvl, {})
            tw = {k: v for k, v in active_tw.items() if base_tw.get(k) != v}
            for k in base_tw:
                if k not in active_tw:
                    tw[k] = None
            prof.update({"id": old["id"], "icon": old.get("icon", ""), "level": lvl, "tweaks": tw})
            cfg["profiles"][idx] = prof
            save_config(cfg)
            with state_lock() as cur:
                cur["modified"] = False
                cur["thawed"] = []
            return None
        if t == "set_tweak":
            key = a.get("key")
            if key == "charge_limit":
                val = a.get("value")
                sys_val = 100 if val is None else int(val)
                errs = tweaks.set_many({"charge_limit": sys_val})
                if not errs and not a.get("top_up"):
                    cfg = load_config()
                    cfg["charge_limit"] = None if val is None else sys_val
                    save_config(cfg)
                return "; ".join(errs.values()) or None
            if key not in tweaks.TWEAKS:
                return f"unknown setting: {key}"
            with state_lock() as st:
                if a.get("track", True):
                    if key not in st["snapshot"]:
                        cur = tweaks.get(key)
                        if cur is not None:
                            st["snapshot"][key] = cur
                    if st["active_profile"] != "normal":
                        st["modified"] = True
            return "; ".join(tweaks.set_many({key: a.get("value")}).values()) or None
        if t == "screen_off":
            return tweaks.screen_off()
        if t == "save_profile":
            prof = dict(a.get("profile") or {})
            if not prof.get("name"):
                return "profile name is required"
            cfg = load_config()
            prof["id"] = prof.get("id") or unique_id(cfg, prof["name"])
            if prof["id"] == "normal":
                return "cannot overwrite the Normal profile"
            cfg["profiles"] = [p for p in cfg["profiles"] if p["id"] != prof["id"]] + [prof]
            save_config(cfg)
            return None
        if t == "delete_profile":
            cfg = load_config()
            p = find_profile(cfg, a.get("profile", ""))
            if not p or p.get("builtin"):
                return "profile not found or built-in"
            was_active = read_state().get("active_profile") == p["id"]
            cfg["profiles"].remove(p)
            save_config(cfg)
            if was_active:
                core.restore_all()
            return None
    except Exception as e:  # noqa: BLE001 — surfaced to user
        return str(e)
    return f"unknown action: {t}"
