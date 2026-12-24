"""Community hardware quirks database and anonymous savings report exporter (Phase 5.2)."""

import json
import platform
from pathlib import Path

from vatio import __version__
from vatio.config import load_config
from vatio.monitor import profile_power_stats
from vatio.providers.base import read_sysfs

QUIRKS_FILE = Path(__file__).resolve().parent / "data" / "quirks.json"


def read_dmi():
    """Read non-identifying DMI hardware model fields."""
    fields = ("sys_vendor", "product_name", "product_family", "board_name")
    return {f: read_sysfs(f"/sys/class/dmi/id/{f}", "") or "" for f in fields}


def load_quirks(path=None):
    p = Path(path) if path else QUIRKS_FILE
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _matches(rule, dmi):
    vendors = rule.get("sys_vendor") or []
    if vendors and not any(v.lower() == (dmi.get("sys_vendor") or "").lower() for v in vendors):
        return False
    p_terms = rule.get("product_name_contains") or []
    if p_terms:
        pname = (dmi.get("product_name") or "").lower()
        if not any(t.lower() in pname for t in p_terms):
            return False
    f_terms = rule.get("product_family_contains") or []
    if f_terms:
        pfam = (dmi.get("product_family") or "").lower()
        if not any(t.lower() in pfam for t in f_terms):
            return False
    return True


def match_quirk(dmi=None, quirks=None):
    """Return the first matching hardware quirk entry for this machine, or None."""
    dmi = dmi if dmi is not None else read_dmi()
    for entry in (quirks if quirks is not None else load_quirks()):
        if _matches(entry.get("match") or {}, dmi):
            return entry
    return None


def build_anonymous_report(mon=None):
    """Build a strictly anonymized savings & compatibility report (zero PII/paths/apps)."""
    from vatio.providers import (
        ChargeLimitProvider, ConflictDetector, DGPUProvider, DisplayProvider, PowerProfilesProvider,
    )

    dmi = read_dmi()
    quirk = match_quirk(dmi)
    cfg = load_config()
    names = {p["id"]: p["name"] for p in cfg.get("profiles", [])}
    ppd = PowerProfilesProvider().details()
    chg = ChargeLimitProvider().probe()
    dgpu = DGPUProvider().status()
    disp = DisplayProvider()
    oled, oled_src = disp.detect_oled(quirk=quirk, cfg=cfg)
    tools = [t["id"] for t in ConflictDetector().detect_tools()]

    # Summarize per-profile wattage using anonymized names for custom profiles
    stats = {}
    for idx, (pid, val) in enumerate(sorted(profile_power_stats().items()), 1):
        label = pid if pid in ("normal", "saver", "max-saver") else f"custom-profile-{idx}"
        if names.get(pid) in ("Normal", "Battery Saver", "Max Saver"):
            label = names[pid]
        stats[label] = val

    # Include experiment deltas if available
    exp_summary = {}
    try:
        from vatio.experiments import load_experiments
        for k, rec in load_experiments().items():
            exp_summary[k] = {
                "delta_w": rec.get("delta_w"),
                "verdict": rec.get("verdict"),
                "value": rec.get("value"),
            }
    except Exception:  # noqa: BLE001
        pass

    # Suspend drain summary (aggregates only)
    suspend_summary = None
    try:
        from vatio.suspend import suspend_summary as _sus_sum
        suspend_summary = _sus_sum()
    except Exception:  # noqa: BLE001
        pass

    bat_info = {}
    bat = getattr(mon, "bat", None) if mon else None
    if not bat:
        from vatio import core
        bat = core.battery_status()
    if bat and bat.get("present"):
        health = round(bat["full_wh"] * 100 / bat["design_wh"]) if bat.get("full_wh") and bat.get("design_wh") else None
        bat_info = {
            "design_wh": round(bat["design_wh"], 1) if bat.get("design_wh") else None,
            "full_wh": round(bat["full_wh"], 1) if bat.get("full_wh") else None,
            "health_pct": health,
            "cycles": bat.get("cycles"),
        }

    return {
        "schema": 1,
        "vatio_version": __version__,
        "kernel": platform.release(),
        "hardware": {
            "vendor": dmi.get("sys_vendor", ""),
            "product": dmi.get("product_name", ""),
            "family": dmi.get("product_family", ""),
            "quirk_id": quirk["id"] if quirk else None,
            "cpu_driver": read_sysfs("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver", ""),
            "dgpu_vendor": dgpu["vendor"] if dgpu.get("present") else None,
            "oled": oled,
            "oled_source": oled_src,
            "refresh_rates": disp.builtin_refresh_rates(),
        },
        "battery": bat_info,
        "ecosystem": {
            "active_tools": tools,
            "power_profiles_owner": ppd.get("owner") or None,
            "power_profiles_version": ppd.get("version") or None,
            "charge_limit_owner": chg.owner if chg.available else None,
        },
        "profile_median_watts": stats,
        "tested_tweaks": exp_summary,
        "suspend_drain": suspend_summary,
    }
