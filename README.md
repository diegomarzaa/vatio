# Vatio

[![CI](https://github.com/diegomarzaa/vatio/actions/workflows/ci.yml/badge.svg)](https://github.com/diegomarzaa/vatio/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/diegomarzaa/vatio)](https://github.com/diegomarzaa/vatio/releases)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](LICENSE)
[![GNOME](https://img.shields.io/badge/GNOME-46%E2%80%9348-4A86CF)](https://www.gnome.org/)

**Reversible battery-saving profiles for GNOME & Linux laptops.**

Vatio helps you stretch battery life on demand without permanent system edits or heavy background daemons. Everything it applies lives in runtime state (`cgroups v2`, systemd user properties, `sysfs`, D-Bus/GSettings) and restores cleanly when switching back to **Normal** or rebooting.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/overview-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/media/overview-light.png">
    <img alt="Vatio Overview showing live power draw, quick actions, top impact apps, and 1-hour wattage curve" src="docs/media/overview-dark.png" width="840">
  </picture>
</p>

## Tour

<p align="center">
  <img alt="Animated walkthrough of Vatio: Overview, Profiles, Live Profile Preview, Apps & Docker, and Automation" src="docs/media/demo.gif" width="840">
</p>

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/media/profiles-dark.png" alt="Profiles with 30-day average power draw" width="100%"><br>
      <sub><b>Profiles & 30-day wattage stats</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/media/profile-editor-dark.png" alt="Live profile preview chips and level inheritance" width="100%"><br>
      <sub><b>Live preview & level inheritance</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/media/apps-docker-dark.png" alt="3-state app controls and grouped Docker Compose stacks" width="100%"><br>
      <sub><b>Apps, energy impact & Docker Compose groups</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/media/automation-dark.png" alt="Charge limit, unplug rules, minimize-to-sleep, and pulse wake" width="100%"><br>
      <sub><b>Charge threshold & automation rules</b></sub>
    </td>
  </tr>
</table>

> **Reproduce screenshots:** run `./scripts/capture_media.py` (renders directly from GTK 4 using mock data without changing your configuration).

## Highlights

- **Freeze or CPU-throttle apps cleanly**: Put idle apps to sleep (`cgroup.freeze`, 0% CPU, instant memory-preserving wake) or cap them (`CPUQuota`) while automatically sparing apps playing audio, using the webcam, running fullscreen, compiling (`cargo`, `gcc`, `pytest`, `vite`, etc.), or running SSH/AI coding agents.
- **Docker Compose aware**: Groups multi-container stacks (`cvat`, `rss-feed`, etc.) alongside standalone containers so you can pause/resume entire stacks in one click.
- **GNOME Quick Settings integration**: Lives natively in GNOME Quick Settings (or as a dedicated Top Bar icon) with live profile previews, one-click **Charge to 100%** top-up, **Keep Awake** timers, **Turn Off Screen**, per-app 3-state controls, and Vatio-exclusive hardware toggles (**CPU Turbo**, **Animations**).
- **GTK 4 / Libadwaita Desktop App** (`vatio settings`): Live 1-hour power curve, 30-day per-profile wattage comparison, battery health & cycles, peripheral Bluetooth battery levels, searchable **Apps & Docker** manager, rule-based **Automation**, and customizable profiles with **Level** inheritance + override controls.
- **Hardware power tweaks via tiny Polkit helper**: CPU Turbo (AMD & Intel), EPP, CPU max frequency ceiling, battery charge threshold (`50–100%`, including ThinkPad start/end sync), Wi-Fi power saving, PCIe ASPM, PCI runtime PM, USB autosuspend (excluding HID devices), NMI watchdog, and disk writeback batching.
- **Built-in cheap heuristics & optional AI terminal assistant**: Warns on discrete GPU wakeups (NVIDIA/AMD/Intel), abnormal power spikes, low RAM, or app crashes—without touching an LLM until you press **Assistant** (`vatio ask`), which launches Codex CLI, Claude Code, or your custom CLI directly in `~/.local/state/vatio` with `context.json`.

---

## Requirements

- Linux with **cgroups v2** and **systemd**
- **GNOME 46 – 48** (Wayland or X11)
- **GTK 4**, **Libadwaita >= 1.5**, **Python >= 3.10**, `python3-gi`, `python3-cairo`, `libnotify`
- Optional: `iw` (Wi-Fi power save), `pactl` (audio playback guard), `docker`

Install system dependencies if installing from source:

```sh
# Debian / Ubuntu 24.04+
sudo apt install python3-gi python3-gi-cairo python3-cairo gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-notify-0.7 iw

# Fedora 40+
sudo dnf install python3-gobject python3-cairo gtk4 libadwaita libnotify iw

# Arch Linux
sudo pacman -S python-gobject python-cairo gtk4 libadwaita libnotify iw
```

---

## Installation

### 1. Debian / Ubuntu (`.deb` package) — Recommended

Download the latest `vatio_*_all.deb` from [GitHub Releases](https://github.com/diegomarzaa/vatio/releases):

```sh
sudo apt install ./vatio_*_all.deb
gnome-extensions enable vatio@vatio.github.io
```

Then log out and back in (or press `Alt+F2`, type `r`, Enter on X11) to load the GNOME Shell extension.

### 2. From Source (`install.sh`)

Works on Ubuntu, Debian, Fedora, Arch, and openSUSE:

```sh
git clone https://github.com/diegomarzaa/vatio.git
cd vatio
./install.sh              # user app + service + extension + root Polkit helper
# ./install.sh --user-only  # skip root helper (no password prompt; skips kernel tweaks)
# ./install.sh --dev        # symlink checkout instead of copying (for contributors)
```

### 3. Arch Linux (`PKGBUILD`)

```sh
git clone https://github.com/diegomarzaa/vatio.git
cd vatio/packaging/aur
makepkg -si
gnome-extensions enable vatio@vatio.github.io
```

### 4. `pipx` / Python Package + Integration

Because GTK 4 and Libadwaita bindings come from system packages (`python3-gi`), install with `--system-site-packages` (and pair with `./install.sh` or the GNOME extension zip for full desktop integration):

```sh
pipx install --system-site-packages git+https://github.com/diegomarzaa/vatio.git
```

### 5. Build Packages Yourself

```sh
make deb       # creates dist/vatio_<ver>_all.deb
make ego-zip   # creates dist/vatio@vatio.github.io.shell-extension.zip
```

---

## CLI Usage

```text
vatio status [--json]                          Battery, dGPU, apps, and containers summary
vatio apps                                     List running apps & user services with keys
vatio profile <name|id>                        Apply a profile ('normal' restores everything)
vatio restore                                  Undo all active savings
vatio freeze|thaw <app>                        Sleep / wake an app (0% CPU)
vatio throttle|unthrottle <app>                Cap / uncap an app's CPU quota
vatio docker pause|unpause <name>...|--all     Pause / resume Docker containers
vatio tweak <key> <value>                      Change a system tweak (e.g. boost off, charge_limit 80)
vatio top-up [on|off]                          Charge to 100% once; restores limit when unplugged
vatio keep-awake [MINUTES|off] [--screen-on]   Prevent suspend (default 240 min; blanks display unless --screen-on)
vatio pause-rules [MINUTES|off]                Temporarily pause automatic rules
vatio save-current <name>                      Save current live state as a profile
vatio settings [--profile ID] [--page PAGE]    Open the desktop app
vatio ask                                      Launch the terminal AI assistant
```

---

## Uninstall

```sh
# If installed via .deb:
sudo apt remove vatio

# If installed via install.sh:
./uninstall.sh
```

Configuration lives in `~/.config/vatio/config.json`; telemetry logs and snapshots live in `~/.local/state/vatio/`.

## License

[GPL-3.0-or-later](LICENSE)
