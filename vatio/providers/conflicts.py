"""Detect external Linux power daemons and map setting ownership to prevent conflicts."""

import os

from vatio.providers.base import Provider, ProviderStatus, dbus_name_owner, systemd_unit_active

# Tools Vatio checks for.
# `owns_direct`: direct sysfs/helper tweak keys that Vatio MUST NOT touch while the tool runs.
# `delegated`: True when Vatio talks to the tool's API rather than writing hardware knobs directly.
POWER_TOOLS = [
    {
        "id": "power-profiles-daemon",
        "label": "power-profiles-daemon",
        "units": ("power-profiles-daemon.service",),
        "dbus": ("org.freedesktop.UPower.PowerProfiles", "net.hadess.PowerProfiles"),
        "delegated": True,
        "owns_direct": ("epp", "boost"),
        "role": "CPU & platform power profiles (delegated via D-Bus)",
    },
    {
        "id": "tuned-ppd",
        "label": "tuned-ppd",
        "units": ("tuned-ppd.service",),
        "dbus": (),
        "delegated": True,
        "owns_direct": ("epp", "boost"),
        "role": "TuneD PowerProfiles D-Bus bridge (delegated via D-Bus)",
    },
    {
        "id": "tlp-pd",
        "label": "tlp-pd",
        "units": ("tlp-pd.service",),
        "dbus": (),
        "delegated": True,
        "owns_direct": ("epp", "boost"),
        "role": "TLP PowerProfiles D-Bus bridge (delegated via D-Bus)",
    },
    {
        "id": "tlp",
        "label": "TLP",
        "units": ("tlp.service",),
        "dbus": (),
        "delegated": False,
        "owns_direct": (
            "epp", "boost", "max_freq_pct", "wifi_powersave", "audio_powersave",
            "pci_runtime_pm", "usb_autosuspend", "pcie_aspm", "nmi_watchdog",
            "dirty_writeback", "charge_limit",
        ),
        "role": "Permanent kernel, PCI/USB, CPU & charge-limit policy",
    },
    {
        "id": "tuned",
        "label": "TuneD",
        "units": ("tuned.service",),
        "dbus": ("com.redhat.tuned",),
        "delegated": False,
        "owns_direct": (
            "epp", "pcie_aspm", "dirty_writeback", "audio_powersave",
            "pci_runtime_pm", "usb_autosuspend", "nmi_watchdog",
        ),
        "role": "Adaptive kernel & hardware profile daemon",
    },
    {
        "id": "auto-cpufreq",
        "label": "auto-cpufreq",
        "units": ("auto-cpufreq.service",),
        "dbus": (),
        "delegated": False,
        "owns_direct": ("epp", "boost", "max_freq_pct", "power_profile"),
        "role": "Automatic CPU frequency & turbo controller",
    },
    {
        "id": "laptop-mode-tools",
        "label": "laptop-mode-tools",
        "units": ("laptop-mode.service", "laptop-mode-tools.service"),
        "dbus": (),
        "delegated": False,
        "owns_direct": (
            "dirty_writeback", "audio_powersave", "pci_runtime_pm",
            "usb_autosuspend", "wifi_powersave",
        ),
        "role": "Laptop kernel & disk power management scripts",
    },
    {
        "id": "asusd",
        "label": "asusd",
        "units": ("asusd.service",),
        "dbus": ("xyz.ljones.Asusd", "org.asuslinux.Daemon"),
        "delegated": True,
        "owns_direct": (),
        "role": "ASUS platform profile & charge threshold daemon (delegated via D-Bus)",
    },
    {
        "id": "supergfxd",
        "label": "supergfxd",
        "units": ("supergfxd.service",),
        "dbus": ("org.supergfxctl.Daemon",),
        "delegated": True,
        "owns_direct": (),
        "role": "Hybrid / MUX dGPU mode switching daemon",
    },
    {
        "id": "intel-lpmd",
        "label": "intel-lpmd",
        "units": ("intel_lpmd.service", "intel-lpmd.service"),
        "dbus": ("org.freedesktop.intel_lpmd",),
        "delegated": True,
        "owns_direct": (),
        "role": "Intel hybrid low-power island / E-core parking daemon",
    },
    {
        "id": "system76-scheduler",
        "label": "system76-scheduler",
        "units": ("com.system76.Scheduler.service", "system76-scheduler.service"),
        "dbus": ("com.system76.Scheduler",),
        "delegated": True,
        "owns_direct": (),
        "role": "Automatic process nice / CFS latency scheduler",
    },
]


def _tool_active(spec):
    for unit in spec["units"]:
        if systemd_unit_active(unit, system=True):
            return True
    # Only check D-Bus name directly when tool doesn't share the generic PowerProfiles name
    # (PPD / tuned-ppd / tlp-pd share org.freedesktop.UPower.PowerProfiles and are distinguished by unit).
    if spec["id"] not in ("power-profiles-daemon", "tuned-ppd", "tlp-pd"):
        for bus_name in spec["dbus"]:
            if dbus_name_owner(bus_name, system=True):
                return True
    elif spec["id"] == "power-profiles-daemon":
        # Fallback if a PPD-compatible service owns the bus without systemd unit lookup
        has_ppd = any(dbus_name_owner(b, system=True) for b in spec["dbus"])
        if has_ppd and not (
            systemd_unit_active("tuned-ppd.service", system=True)
            or systemd_unit_active("tlp-pd.service", system=True)
        ):
            return True
    return False


class ConflictDetector(Provider):
    """Probes active Linux power tools and resolves who owns each setting."""

    domain = "conflicts"

    def detect_tools(self):
        active = []
        for spec in POWER_TOOLS:
            if _tool_active(spec):
                active.append({
                    "id": spec["id"],
                    "label": spec["label"],
                    "delegated": spec["delegated"],
                    "owns": list(spec["owns_direct"]),
                    "role": spec["role"],
                })
        return active

    def ownership_map(self):
        """Return dict tweak_key -> owner_label for every externally owned direct knob."""
        owners = {}
        for tool in self.detect_tools():
            for key in tool["owns"]:
                owners.setdefault(key, tool["label"])
        return owners

    def owner_of(self, key):
        return self.ownership_map().get(key)

    def is_conflicting(self, key):
        return self.owner_of(key) is not None

    def recommendations(self, tools=None):
        """Return hardware/ecosystem recommendations without reimplementing existing daemons."""
        tools = tools if tools is not None else self.detect_tools()
        active_ids = {t["id"] for t in tools}
        recs = []

        # Intel hybrid CPU without intel-lpmd
        if os.path.exists("/sys/devices/cpu_atom/cpus") and "intel-lpmd" not in active_ids:
            recs.append({
                "id": "intel-lpmd",
                "title": "Install intel-lpmd for hybrid core parking",
                "body": "Hybrid P/E-core Intel CPU detected. intel-lpmd keeps background loads on E/LP-cores automatically.",
            })

        # No permanent kernel tuner installed
        if not ({"tlp", "tuned", "laptop-mode-tools"} & active_ids):
            recs.append({
                "id": "tlp",
                "title": "For permanent kernel power tuning, consider TLP + tlp-pd",
                "body": "Vatio handles apps, containers, and temporary profiles; TLP owns persistent PCI/USB/SATA/ASPM policies safely.",
            })

        # Direct PPD + auto-cpufreq collision warning
        if "auto-cpufreq" in active_ids and ({"power-profiles-daemon", "tuned-ppd", "tlp-pd"} & active_ids):
            recs.append({
                "id": "ppd-auto-cpufreq",
                "title": "auto-cpufreq is running alongside PowerProfiles",
                "body": "Both daemons adjust CPU EPP/governor. Vatio steps aside for direct CPU knobs to avoid tug-of-war.",
            })
        return recs

    def probe(self) -> ProviderStatus:
        tools = self.detect_tools()
        recs = self.recommendations(tools)
        owners = {}
        for t in tools:
            for k in t["owns"]:
                owners.setdefault(k, t["label"])
        return ProviderStatus(
            name="ConflictDetector",
            domain=self.domain,
            available=True,
            owner=", ".join(t["label"] for t in tools) or "none",
            capabilities=sorted(owners.keys()),
            conflicts=[f"{k} -> {v}" for k, v in sorted(owners.items())],
            notes=[r["title"] for r in recs],
        )

    def get(self):
        return self.detect_tools()

    def conflicts(self):
        return [f"{k} -> {v}" for k, v in sorted(self.ownership_map().items())]
