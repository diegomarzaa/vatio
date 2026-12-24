"""Kernel power audit (Phase 1.5): read-only inspection, impact/risk rating, and TLP recommendations."""

import json

from vatio import tweaks
from vatio.config import STATE_DIR, load_config

EXPERIMENTS_FILE = STATE_DIR / "experiments.json"

AUDIT_SPECS = [
    {
        "key": "wifi_powersave",
        "recommended": True,
        "impact": "~0.1–0.3 W",
        "risk": "low",
        "note": "Usually managed by NetworkManager on Ubuntu/Fedora.",
    },
    {
        "key": "audio_powersave",
        "recommended": True,
        "impact": "~0.1–0.2 W",
        "risk": "low",
        "note": "Powers down HDA codec after 1 s of silence (may cause a faint pop).",
    },
    {
        "key": "nmi_watchdog",
        "recommended": False,
        "impact": "~0.05–0.1 W",
        "risk": "low",
        "note": "Debug timer only needed to diagnose hard kernel lockups.",
    },
    {
        "key": "dirty_writeback",
        "recommended": 1500,
        "impact": "~0.1–0.2 W",
        "risk": "medium",
        "note": "Batches disk writes to 15 s (slightly larger dirty buffer on power loss).",
    },
    {
        "key": "pci_runtime_pm",
        "recommended": True,
        "impact": "~0.1–0.5 W",
        "risk": "medium",
        "note": "Runtime D3 for idle PCIe peripherals; safer managed permanently via TLP.",
    },
    {
        "key": "usb_autosuspend",
        "recommended": True,
        "impact": "~0.1–0.4 W",
        "risk": "medium",
        "note": "Suspends idle non-HID USB devices; some audio DACs/hubs dislike it.",
    },
    {
        "key": "pcie_aspm",
        "recommended": "powersave",
        "impact": "~0.2–0.8 W",
        "risk": "high",
        "note": "Firmware-dependent; powersupersave is never offered by default due to Wi-Fi/NVMe hangs.",
    },
    {
        "key": "boost",
        "recommended": False,
        "impact": "cuts peak spikes",
        "risk": "low",
        "note": "Controlled automatically by PowerProfiles (PPD/tuned-ppd) when running.",
    },
    {
        "key": "epp",
        "recommended": "power",
        "impact": "0.2–1.0 W",
        "risk": "low",
        "note": "Owned by PowerProfiles (power-saver -> power/balance_power) on modern Linux.",
    },
]


def _read_experiments():
    try:
        data = json.loads(EXPERIMENTS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def format_val(key, val):
    if val is None:
        return "unsupported"
    meta = tweaks.TWEAKS.get(key, {})
    if meta.get("kind") == "bool":
        return "on" if val else "off"
    for choice_val, label in meta.get("choices", []):
        if choice_val == val:
            return label
    return str(val)


def run_audit():
    """Inspect all kernel power knobs read-only without changing system state."""
    cfg = load_config()
    adv_enabled = bool(cfg.get("advanced_kernel_tweaks", False))
    exps = _read_experiments()
    items = []

    for spec in AUDIT_SPECS:
        key = spec["key"]
        meta = tweaks.TWEAKS.get(key, {})
        hw = tweaks.hardware_available(key)
        owner = tweaks.managed_by(key)
        cur = tweaks.get(key) if hw else None
        rec = spec["recommended"]
        exp = exps.get(key)

        if not hw or cur is None:
            status = "unsupported"
        elif owner:
            status = "managed"
        elif key == "pcie_aspm" and cur == "powersupersave":
            status = "risky"
        elif cur == rec:
            status = "optimal"
        else:
            status = "suboptimal"

        can_apply = bool(
            hw and not owner and adv_enabled
            and spec["risk"] == "low"
            and tweaks.helper_available()
        )
        items.append({
            "key": key,
            "label": meta.get("label", key),
            "current": cur,
            "current_text": format_val(key, cur),
            "recommended": rec,
            "recommended_text": format_val(key, rec),
            "status": status,
            "expected_impact": spec["impact"],
            "risk": spec["risk"],
            "managed_by": owner,
            "can_apply": can_apply,
            "measured": exp,
            "note": spec["note"],
        })
    return items
