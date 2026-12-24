"""Integration doctor (`vatio doctor`): diagnostics for providers, conflicts, hardware, and capabilities."""

import platform

from vatio import __version__, audit, tweaks
from vatio.config import load_config
from vatio.providers import (
    ChargeLimitProvider, ConflictDetector, ContainerProvider, DGPUProvider, DisplayProvider,
    PowerProfilesProvider, RadiosProvider, SystemdAppProvider,
)
from vatio.providers.systemd_apps import ecores_cpus, uclamp_info
from vatio.quirks import match_quirk, read_dmi
from vatio.suspend import SuspendTracker
from vatio.telemetry import read_rapl_uj


def run_doctor():
    """Collect a full, read-only system integration report."""
    cfg = load_config()
    dmi = read_dmi()
    quirk = match_quirk(dmi)

    conflicts = ConflictDetector()
    ppd = PowerProfilesProvider()
    charge = ChargeLimitProvider()
    systemd_apps = SystemdAppProvider()
    display = DisplayProvider()
    dgpu = DGPUProvider()
    radios = RadiosProvider()
    containers = ContainerProvider()

    providers = [
        ppd.probe().to_dict(),
        charge.probe().to_dict(),
        systemd_apps.probe().to_dict(),
        display.probe().to_dict(),
        dgpu.probe().to_dict(),
        radios.probe().to_dict(),
        containers.probe().to_dict(),
    ]
    tools = conflicts.detect_tools()
    oled, oled_src = display.detect_oled(quirk=quirk, cfg=cfg)

    return {
        "vatio_version": __version__,
        "kernel": platform.release(),
        "dmi": dmi,
        "quirk": {"id": quirk["id"], "label": quirk.get("label")} if quirk else None,
        "helper_installed": tweaks.helper_available(),
        "advanced_kernel_tweaks": bool(cfg.get("advanced_kernel_tweaks", False)),
        "tools": tools,
        "recommendations": conflicts.recommendations(tools),
        "providers": providers,
        "capabilities": {
            "uclamp": uclamp_info(),
            "ecores": ecores_cpus(),
            "rapl_readable": read_rapl_uj() is not None,
            "oled": {"detected": oled, "source": oled_src},
            "refresh_rates": display.builtin_refresh_rates(),
            "suspend": SuspendTracker.diagnostics(),
        },
        "audit_summary": [
            {"key": item["key"], "status": item["status"], "current": item["current_text"],
             "recommended": item["recommended_text"], "managed_by": item["managed_by"]}
            for item in audit.run_audit()
        ],
    }


def format_doctor_text(report=None):
    r = report if report is not None else run_doctor()
    lines = [
        f"Vatio {r['vatio_version']} · Kernel {r['kernel']}",
        f"Hardware: {r['dmi'].get('sys_vendor', '')} {r['dmi'].get('product_name', '')}".strip(),
    ]
    if r.get("quirk"):
        lines.append(f"Matched quirk: {r['quirk']['label']} ({r['quirk']['id']})")
    lines.append(f"System helper: {'installed' if r['helper_installed'] else 'not installed'}")
    lines.append(f"Advanced kernel apply opt-in: {'enabled' if r['advanced_kernel_tweaks'] else 'audit-only (default)'}")

    lines.append("\nDetected power tools:")
    if r["tools"]:
        for t in r["tools"]:
            owns = f" · owns: {', '.join(t['owns'])}" if t["owns"] else ""
            lines.append(f"  - {t['label']}: {t['role']}{owns}")
    else:
        lines.append("  - none detected")

    lines.append("\nProviders:")
    for p in r["providers"]:
        st = "ok" if p["available"] else "unavailable"
        ver = f" v{p['version']}" if p.get("version") else ""
        caps = f" [{', '.join(p['capabilities'])}]" if p.get("capabilities") else ""
        lines.append(f"  - {p['domain']:14} {st:11} owner={p['owner']}{ver}{caps}")

    caps = r["capabilities"]
    lines.append("\nCapabilities:")
    lines.append(f"  - uclamp: {caps['uclamp']['note']}")
    lines.append(f"  - Intel E-cores: {len(caps['ecores']) or 'none (homogeneous CPU)'}")
    lines.append(f"  - RAPL energy_uj readable: {'yes' if caps['rapl_readable'] else 'no'}")
    lines.append(f"  - OLED: {caps['oled']['detected']} ({caps['oled']['source']})")
    lines.append(f"  - Refresh rates: {caps['refresh_rates'] or 'unavailable'}")
    sus = caps["suspend"]
    lines.append(f"  - Suspend: mode={sus['mem_sleep']} · swap={sus['swap_gb']} GB / RAM={sus['ram_gb']} GB · {sus['suspend_then_hibernate_note']}")

    if r["recommendations"]:
        lines.append("\nRecommendations:")
        for rec in r["recommendations"]:
            lines.append(f"  * {rec['title']} — {rec['body']}")

    lines.append("\nKernel audit:")
    for a in r["audit_summary"]:
        mgr = f" (managed by {a['managed_by']})" if a["managed_by"] else ""
        lines.append(f"  - {a['key']:18} {a['status']:11} cur={a['current']} rec={a['recommended']}{mgr}")
    return "\n".join(lines)
