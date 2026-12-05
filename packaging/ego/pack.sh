#!/bin/sh
set -eu
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
EXT_DIR="$ROOT/extension/vatio@vatio.github.io"
OUT="$ROOT/dist/vatio@vatio.github.io.shell-extension.zip"
mkdir -p "$ROOT/dist"

python3 - "$EXT_DIR" "$OUT" <<'PY'
import json
import sys
import zipfile
from pathlib import Path

ext_dir, out_zip = Path(sys.argv[1]), Path(sys.argv[2])
meta = json.loads((ext_dir / "metadata.json").read_text())
assert "version" not in meta, "metadata.json must not include numeric 'version' for extensions.gnome.org"
assert meta.get("url", "").startswith("https://github.com/") and len(meta["url"]) > 20, "invalid metadata url"

files = ["extension.js", "metadata.json", "stylesheet.css"] + sorted(
    f"icons/{p.name}" for p in (ext_dir / "icons").glob("*-symbolic.svg")
)
with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for rel in files:
        zf.write(ext_dir / rel, rel)
print(f"Packed {out_zip} ({len(files)} files)")
PY
