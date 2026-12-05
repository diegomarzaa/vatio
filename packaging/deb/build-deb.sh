#!/bin/sh
set -eu
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
VER="$(sed -n 's/^__version__ = "\([^"]*\)"/\1/p' "$ROOT/vatio/__init__.py")"
STAGE="$ROOT/build/deb/vatio_${VER}_all"
OUT="$ROOT/dist/vatio_${VER}_all.deb"

rm -rf "$STAGE"
mkdir -p "$ROOT/dist" \
  "$STAGE/DEBIAN" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/lib/python3/dist-packages" \
  "$STAGE/usr/libexec" \
  "$STAGE/usr/share/polkit-1/actions" \
  "$STAGE/usr/lib/systemd/user" \
  "$STAGE/usr/lib/systemd/user-preset" \
  "$STAGE/usr/share/dbus-1/services" \
  "$STAGE/usr/share/applications" \
  "$STAGE/usr/share/metainfo" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps" \
  "$STAGE/usr/share/gnome-shell/extensions" \
  "$STAGE/usr/share/doc/vatio"

cp -r "$ROOT/vatio" "$STAGE/usr/lib/python3/dist-packages/"
find "$STAGE/usr/lib/python3/dist-packages/vatio" -name "__pycache__" -prune -exec rm -rf {} +

cat > "$STAGE/usr/bin/vatio" <<'SH'
#!/bin/sh
exec /usr/bin/python3 -m vatio "$@"
SH
chmod 755 "$STAGE/usr/bin/vatio"

install -m 755 "$ROOT/system/vatio-helper" "$STAGE/usr/libexec/vatio-helper"
sed "s|@HELPER@|/usr/libexec/vatio-helper|g" "$ROOT/system/io.github.vatio.helper.policy.in" \
  > "$STAGE/usr/share/polkit-1/actions/io.github.vatio.helper.policy"
chmod 644 "$STAGE/usr/share/polkit-1/actions/io.github.vatio.helper.policy"

sed "s|@BIN@|/usr/bin/vatio|g" "$ROOT/data/systemd/vatio.service.in" > "$STAGE/usr/lib/systemd/user/vatio.service"
sed "s|@BIN@|/usr/bin/vatio|g" "$ROOT/data/systemd/io.github.Vatio.service.in" > "$STAGE/usr/share/dbus-1/services/io.github.Vatio.service"
install -m 644 "$ROOT/data/systemd/90-vatio.preset" "$STAGE/usr/lib/systemd/user-preset/90-vatio.preset"

sed "s|@BIN@|/usr/bin/vatio|g" "$ROOT/data/io.github.vatio.Vatio.desktop.in" > "$STAGE/usr/share/applications/io.github.vatio.Vatio.desktop"
chmod 644 "$STAGE/usr/share/applications/io.github.vatio.Vatio.desktop"
install -m 644 "$ROOT/data/io.github.vatio.Vatio.metainfo.xml" "$STAGE/usr/share/metainfo/io.github.vatio.Vatio.metainfo.xml"
install -m 644 "$ROOT/data/vatio.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/vatio.svg"
cp -r "$ROOT/extension/vatio@vatio.github.io" "$STAGE/usr/share/gnome-shell/extensions/"
chmod 644 "$STAGE/usr/share/gnome-shell/extensions/vatio@vatio.github.io/"*.js \
          "$STAGE/usr/share/gnome-shell/extensions/vatio@vatio.github.io/"*.json \
          "$STAGE/usr/share/gnome-shell/extensions/vatio@vatio.github.io/"*.css
chmod 644 "$STAGE/usr/share/gnome-shell/extensions/vatio@vatio.github.io/icons/"*.svg

install -m 644 "$ROOT/packaging/deb/copyright" "$STAGE/usr/share/doc/vatio/copyright"

sed "s|@VERSION@|$VER|g" "$ROOT/packaging/deb/control.in" > "$STAGE/DEBIAN/control"
install -m 755 "$ROOT/packaging/deb/postinst" "$STAGE/DEBIAN/postinst"
install -m 755 "$ROOT/packaging/deb/prerm" "$STAGE/DEBIAN/prerm"
find "$STAGE" -type d -exec chmod 755 {} +

dpkg-deb --root-owner-group --build "$STAGE" "$OUT"
rm -rf "$ROOT/build"
echo "Built $OUT"
