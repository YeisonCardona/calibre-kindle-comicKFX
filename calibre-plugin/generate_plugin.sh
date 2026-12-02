#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
VERSION_FILE="${1:-$SCRIPT_DIR/VERSION}"

if [ ! -r "$VERSION_FILE" ]; then
    printf 'Error: VERSION file not found: %s\n' "$VERSION_FILE" >&2
    exit 1
fi

VERSION="$(tr -d '[:space:]' < "$VERSION_FILE")"

if [ -z "$VERSION" ]; then
    printf 'Error: VERSION file is empty: %s\n' "$VERSION_FILE" >&2
    exit 1
fi

# Convert "1.2.4" -> "1, 2, 4"
IFS=. read -r V_MAJOR V_MINOR V_PATCH <<EOF
$VERSION
EOF
V_MAJOR="${V_MAJOR:-0}"
V_MINOR="${V_MINOR:-0}"
V_PATCH="${V_PATCH:-0}"
VERSION_TUPLE="${V_MAJOR}, ${V_MINOR}, ${V_PATCH}"

STAGE_DIR="$SCRIPT_DIR/.build_stage"
ZIP_FILE="../generate_comic_kfx-${VERSION}.zip"

printf 'Version: %s (tuple: (%s))\n' "$VERSION" "$VERSION_TUPLE"

# Clean previous build
rm -rf ./lib "$STAGE_DIR"
rm -f "$ZIP_FILE"

mkdir -p ./lib "$STAGE_DIR"

rm -rf "$HOME/Library/Preferences/calibre/plugins/_comic_kfx_libs"

# 1. Install dependencies requiring Python 3.14 ARM64 binaries
python3.14 -m pip install numpy lxml pillow --target ./lib/ \
    --platform macosx_11_0_arm64 \
    --implementation cp \
    --python-version 3.14 \
    --only-binary=:all: \
    --force-reinstall --no-cache-dir

# 2. Install remaining dependencies
python3.14 -m pip install amazon-ion rarfile --target ./lib/ \
    --force-reinstall --no-cache-dir

# 3. Patch amazon-ion
echo "Applying amazon-ion cache initialization patch..."
python3.14 ./patch_amazon_ion.py

# 4. Copy kckfxgen
cp -r ../kckfxgen/ ./lib/kckfxgen

# 5. Prepare staging files and inject version into __init__.py
cp -r lib/ images/ __init__.py ui.py dialog_ui.py devices.py VERSION plugin-import-name-generate_comic_kfx.txt "$STAGE_DIR/"

python3 - <<'PY' "$STAGE_DIR/__init__.py" "$VERSION_TUPLE"
import sys
from pathlib import Path

init_path = Path(sys.argv[1])
version_tuple = sys.argv[2]

content = init_path.read_text(encoding="utf-8")
placeholder = "{{VERSION_TUPLE}}"
if placeholder not in content:
    raise RuntimeError(f"Placeholder {placeholder} not found in {init_path}")

init_path.write_text(content.replace(placeholder, f"({version_tuple})"), encoding="utf-8")
PY

# 6. Generate plugin ZIP from staging
echo "Generating ${ZIP_FILE}..."
(
    cd "$STAGE_DIR"
    zip -r "$SCRIPT_DIR/$ZIP_FILE" .
)

# 7. Install plugin
/Applications/calibre.app/Contents/MacOS/calibre-customize -a "$ZIP_FILE"

# 8. Cleanup temporary build directories
rm -rf ./lib "$STAGE_DIR"

echo "Plugin installed successfully."