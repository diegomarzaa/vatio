# Contributing to Vatio

Contributions, hardware compatibility reports, and UX refinements are welcome!

## Compatibility Targets
- **GTK4 & Libadwaita >= 1.5** (Ubuntu 24.04 baseline — avoid Libadwaita 1.6+ APIs such as `Adw.ToggleGroup`, `Adw.BottomSheet`, `Adw.WrapBox`, or CSS `color-mix()`).
- **GNOME Shell 46, 47, 48** (Wayland and X11).
- **Python >= 3.10** with system PyGObject bindings (`python3-gi`).

## Development Setup

Install editable symlinks for your user (no root needed unless testing `vatio-helper`):

```sh
./install.sh --user-only --dev
```

Logs and live debugging:

```sh
journalctl --user -u vatio.service -f
vatio status --json
```

Before opening a PR, run:

```sh
make test
make lint
```
