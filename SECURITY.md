# Security Model & Policy

Vatio keeps privileged access strictly scoped:

1. **Unprivileged by default**: Freezing/throttling user apps (`cgroups v2`), reading `/sys/class/power_supply`, talking to GNOME D-Bus/GSettings, monitoring windows, and pausing Docker (when in the `docker` group) all run as your normal user account inside `vatio.service`.
2. **Closed-allowlist root helper (`vatio-helper`)**: Kernel/hardware tweaks (CPU turbo boost, EPP, max frequency cap, charge threshold `50..100`, Wi-Fi power save, PCI runtime PM, USB autosuspend excluding HID devices, PCIe ASPM, NMI watchdog, disk dirty writeback) execute through a small auditable Python script with `-I` isolated mode and an explicit allowlist via Polkit (`io.github.vatio.helper`).
3. **Volatile runtime changes**: Every hardware tweak lives in sysfs/procfs and resets automatically on reboot.

If you discover a privilege escalation issue or unsafe sysfs handling in `system/vatio-helper` or `system/io.github.vatio.helper.policy.in`, please open a private security advisory on GitHub rather than a public issue.
