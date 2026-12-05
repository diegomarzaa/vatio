#!/bin/sh
# Restore everything Vatio changed and remove user & optional system installation.
BIN="$HOME/.local/bin/vatio"
if [ -x "$BIN" ]; then
  "$BIN" restore 2>/dev/null || true
fi
pkill -f "python3 -m vatio" 2>/dev/null || true
systemctl --user disable --now vatio.service 2>/dev/null || true
systemctl --user stop app-vatio-daemon app-vatio-indicator 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/vatio.service" \
      "$HOME/.local/share/dbus-1/services/io.github.Vatio.service"
systemctl --user daemon-reload 2>/dev/null || true

gnome-extensions disable vatio@vatio.github.io 2>/dev/null || true
rm -rf "$HOME/.local/share/gnome-shell/extensions/vatio@vatio.github.io" \
       "$HOME/.local/share/vatio"
rm -f "$HOME/.local/bin/vatio" \
      "$HOME/.local/share/applications/vatio.desktop" \
      "$HOME/.local/share/applications/io.github.vatio.Vatio.desktop" \
      "$HOME/.config/autostart/vatio.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/vatio.svg"

if [ -e /usr/local/libexec/vatio-helper ] || [ -e /usr/share/polkit-1/actions/io.github.vatio.helper.policy ]; then
  pkexec rm -f /usr/local/libexec/vatio-helper /usr/share/polkit-1/actions/io.github.vatio.helper.policy || true
fi
echo "Vatio removed. Your config remains in ~/.config/vatio (delete it if you want a clean slate)."
