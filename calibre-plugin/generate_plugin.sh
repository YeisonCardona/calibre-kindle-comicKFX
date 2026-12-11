#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PARENT_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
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
LIB_DIR="$SCRIPT_DIR/lib"
ZIP_FILE="$PARENT_DIR/generate_comic_kfx-${VERSION}.zip"

cleanup() {
    rm -rf "$LIB_DIR" "$STAGE_DIR"
}
trap cleanup EXIT

printf 'Version: %s (tuple: (%s))\n' "$VERSION" "$VERSION_TUPLE"

# Clean previous build
rm -rf "$LIB_DIR" "$STAGE_DIR" "$ZIP_FILE"
mkdir -p "$LIB_DIR" "$STAGE_DIR"

rm -rf "$HOME/Library/Preferences/calibre/plugins/_comic_kfx_libs"

# 1. Install dependencies requiring Python 3.14 ARM64 binaries
python3.14 -m pip install numpy lxml pillow --target "$LIB_DIR/" \
    --platform macosx_11_0_arm64 \
    --implementation cp \
    --python-version 3.14 \
    --only-binary=:all: \
    --force-reinstall --no-cache-dir

# 2. Install remaining dependencies
python3.14 -m pip install amazon-ion rarfile --target "$LIB_DIR/" \
    --force-reinstall --no-cache-dir

# 3. Patch amazon-ion
echo "Applying amazon-ion cache initialization patch..."
python3.14 "$SCRIPT_DIR/patch_amazon_ion.py"

# 4. Copy kckfxgen
cp -r "$PARENT_DIR/kckfxgen/" "$LIB_DIR/kckfxgen"

# 5. Prepare staging files and inject version into __init__.py
cp -r "$LIB_DIR" "$SCRIPT_DIR/images" "$SCRIPT_DIR/__init__.py" \
    "$SCRIPT_DIR/ui.py" "$SCRIPT_DIR/dialog_ui.py" "$SCRIPT_DIR/devices.py" \
    "$VERSION_FILE" "$SCRIPT_DIR/plugin-import-name-generate_comic_kfx.txt" \
    "$STAGE_DIR/"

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

python3 - <<'PY' "$STAGE_DIR/ui.py" "$VERSION_TUPLE"
import sys
from pathlib import Path

init_path = Path(sys.argv[1])
version_tuple = sys.argv[2].replace(", ", ".")

content = init_path.read_text(encoding="utf-8")
placeholder = "{{VERSION}}"
if placeholder not in content:
    raise RuntimeError(f"Placeholder {placeholder} not found in {init_path}")

init_path.write_text(content.replace(placeholder, f"{version_tuple}"), encoding="utf-8")
PY


# 6. Generate plugin ZIP from staging
echo "Generating ${ZIP_FILE}..."
(
    cd "$STAGE_DIR"
    zip -r "$ZIP_FILE" .
)

# 7. Install plugin
/Applications/calibre.app/Contents/MacOS/calibre-customize -a "$ZIP_FILE"

echo "Plugin installed successfully."