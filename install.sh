#!/bin/sh
# Install Vatio for the current user.
# Flags:
#   --user-only   skip root system helper & Polkit setup (no password prompt)
#   --dev         symlink repository checkout instead of copying files
set -e

USER_ONLY=0
DEV_MODE=0
for arg in "$@"; do
  case "$arg" in
    --user-only) USER_ONLY=1 ;;
    --system) USER_ONLY=0 ;;
    --dev) DEV_MODE=1 ;;
    -h|--help)
      echo "Usage: ./install.sh [--user-only] [--dev]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="/usr/bin/python3"
[ -x "$PY" ] || PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
  echo "Error: Python 3 is required." >&2
  exit 1
fi

if ! "$PY" -c 'import cairo, gi; gi.require_version("Gtk","4.0"); gi.require_version("Adw","1"); gi.require_version("Notify","0.7"); from gi.repository import Gtk, Adw, Notify' >/dev/null 2>&1; then
  echo "Missing runtime dependencies for Python GTK4/Libadwaita UI." >&2
  echo "Install them first:" >&2
  echo "  Debian/Ubuntu: sudo apt install python3-gi python3-gi-cairo python3-cairo gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-notify-0.7" >&2
  echo "  Fedora:        sudo dnf install python3-gobject python3-cairo gtk4 libadwaita libnotify" >&2
  echo "  Arch:          sudo pacman -S python-gobject python-cairo gtk4 libadwaita libnotify" >&2
  exit 1
fi

BIN="$HOME/.local/bin"
SHARE_VATIO="$HOME/.local/share/vatio"
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"
AUTO="$HOME/.config/autostart"
mkdir -p "$BIN" "$APPS" "$ICONS"

if [ "$DEV_MODE" -eq 1 ]; then
  ln -sf "$DIR/bin/vatio" "$BIN/vatio"
else
  rm -rf "$SHARE_VATIO"
  mkdir -p "$SHARE_VATIO"
  cp -r "$DIR/vatio" "$SHARE_VATIO/"
  find "$SHARE_VATIO/vatio" -name "__pycache__" -prune -exec rm -rf {} +
  cat > "$BIN/vatio" <<SH
#!/bin/sh
PYTHONPATH="$SHARE_VATIO\${PYTHONPATH:+:\$PYTHONPATH}" exec "$PY" -m vatio "\$@"
SH
  chmod 755 "$BIN/vatio"
fi

cp "$DIR/data/vatio.svg" "$ICONS/vatio.svg"
rm -f "$APPS/vatio.desktop" "$AUTO/vatio.desktop"
sed "s|@BIN@|$BIN/vatio|g" "$DIR/data/io.github.vatio.Vatio.desktop.in" > "$APPS/io.github.vatio.Vatio.desktop"

# User systemd + D-Bus activation service
UNITS="$HOME/.config/systemd/user"
DBUS="$HOME/.local/share/dbus-1/services"
mkdir -p "$UNITS" "$DBUS"
sed "s|@BIN@|$BIN/vatio|g" "$DIR/data/systemd/vatio.service.in" > "$UNITS/vatio.service"
sed "s|@BIN@|$BIN/vatio|g" "$DIR/data/systemd/io.github.Vatio.service.in" > "$DBUS/io.github.Vatio.service"
systemctl --user daemon-reload 2>/dev/null || true
systemctl --user enable vatio.service >/dev/null 2>&1 || true
systemctl --user restart vatio.service 2>/dev/null || true
gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
update-desktop-database -q "$APPS" 2>/dev/null || true

# GNOME Shell extension
UUID="vatio@vatio.github.io"
EXT="$HOME/.local/share/gnome-shell/extensions/$UUID"
rm -rf "$EXT"
mkdir -p "$(dirname "$EXT")"
if [ "$DEV_MODE" -eq 1 ]; then
  ln -s "$DIR/extension/$UUID" "$EXT"
else
  cp -r "$DIR/extension/$UUID" "$EXT"
fi
gnome-extensions enable "$UUID" 2>/dev/null || "$PY" - "$UUID" <<'PY' 2>/dev/null || true
import ast, subprocess, sys
uuid = sys.argv[1]
cur = subprocess.run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"],
                     capture_output=True, text=True).stdout.strip().removeprefix("@as ")
lst = ast.literal_eval(cur or "[]")
if uuid not in lst:
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", str(lst + [uuid])])
PY

echo "Vatio installed for $USER."
echo "Log out and back in to load the GNOME Shell extension (or on X11: Alt+F2, type r, press Enter)."

if [ "$USER_ONLY" -eq 0 ]; then
  HELPER_DST="/usr/local/libexec/vatio-helper"
  POLICY_DST="/usr/share/polkit-1/actions/io.github.vatio.helper.policy"
  POLICY_TMP="$(mktemp)"
  trap 'rm -f "$POLICY_TMP"' EXIT
  sed "s|@HELPER@|$HELPER_DST|g" "$DIR/system/io.github.vatio.helper.policy.in" > "$POLICY_TMP"
  echo "Installing system helper (Polkit prompt)..."
  pkexec sh -c '
    helper_src="$1"; policy_src="$2"; helper_dst="$3"; policy_dst="$4"
    mkdir -p "$(dirname "$helper_dst")" "$(dirname "$policy_dst")"
    install -o root -g root -m 755 "$helper_src" "$helper_dst"
    install -o root -g root -m 644 "$policy_src" "$policy_dst"
    if ! command -v iw >/dev/null 2>&1; then
      if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y iw >/dev/null || true
      elif command -v dnf >/dev/null 2>&1; then
        dnf install -y iw >/dev/null || true
      elif command -v pacman >/dev/null 2>&1; then
        pacman -S --noconfirm iw >/dev/null || true
      elif command -v zypper >/dev/null 2>&1; then
        zypper install -y iw >/dev/null || true
      fi
    fi
  ' _ "$DIR/system/vatio-helper" "$POLICY_TMP" "$HELPER_DST" "$POLICY_DST"
  echo "System helper installed."
fi
