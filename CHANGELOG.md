# Changelog

## [0.2.0] - 2026-12-05

### Changed
- **English by default** across the desktop app, GNOME Shell extension, CLI, notifications, docs, and AI context (with automatic migration of legacy profile levels and preserved user profiles).
- **Quick Settings is now the default GNOME integration**, showing profiles, live preview, active timers/modifiers, Apps, Docker stacks, CPU Turbo & Animations toggles, Turn Off Screen, and Keep Awake.
- **Removed redundant controls** (brightness slider, Bluetooth, keyboard backlight) from the Quick Settings popup — configure them inside profiles without duplicating GNOME's built-in tiles.
- **Clarified Turn Off Screen vs Keep Awake**: instant display blanking (`Turn Off Screen`) is now separated from timed suspend prevention (`Keep Awake` + live countdown + quick re-blank button).
- **Improved Profile Level inheritance**: changing a profile's base Level updates all System rows live, shows `"From level · <val>"`, avoids duplicate `"Unchanged"` entries, and adds per-row reset & `"Reset overrides"` buttons.
- **GNOME Circle UI/UX polish**: added standard primary menu (`Preferences`, `Keyboard Shortcuts`, `About`), clickable Overview profile switcher, card-styled 1-hour wattage chart, compact Profile Editor live preview, `All | Active | Held` filter bar + linked Docker stack controls, and streamlined Automation rules.

### Fixed & Improved
- **Fixed AI assistant launcher** on shells configured with `byobu-launch`, `tmux`, fish, or custom `PATH` locations (`npm-global`, `nvm`, `cargo`, `~/.local/bin`), plus automatic terminal emulator detection (`ptyxis`, `kgx`, `gnome-terminal`, `kitty`, `alacritty`, etc.).
- **Multi-hardware & multi-distro support**: Intel `intel_pstate/no_turbo`, `BAT*`/multi-battery/`charge_*` (µAh) telemetry, ThinkPad charge start+end thresholds, AMD/Intel/NVIDIA switchable dGPUs, Flatpak scope app identification, and Wayland-safe `screen_off()`.
- **Packaging & GitHub release setup**: added `.deb` package builder, Arch `PKGBUILD`, `pyproject.toml`, AppStream metainfo, `extensions.gnome.org` packager, and GitHub Actions CI & Release workflows.

## [0.1.0] - 2026-12-05
- Initial release with cgroup v2 app sleep/throttling, Docker pause, GNOME Shell extension, GTK 4 / Libadwaita UI, CLI, and terminal AI assistant.
