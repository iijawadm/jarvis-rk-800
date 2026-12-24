#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APPDIR="$ROOT/build/AppDir"
DIST="$ROOT/dist"
OUT="$DIST/Jarvis-RK800-x86_64.AppImage"
APPIMAGETOOL="${APPIMAGETOOL:-/tmp/appimagetool}"

if [[ ! -x "$APPIMAGETOOL" ]]; then
    echo "Downloading official appimagetool..."
    curl -fsSL "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage" -o "$APPIMAGETOOL"
    chmod +x "$APPIMAGETOOL"
fi

rm -rf "$APPDIR"
mkdir -p "$DIST" \
    "$APPDIR/usr/share/jarvis-rk-800" \
    "$APPDIR/usr/share/applications" \
    "$APPDIR/usr/share/metainfo" \
    "$APPDIR/usr/share/icons/hicolor/256x256/apps" \
    "$APPDIR/usr/bin" \
    "$APPDIR/usr/lib/python-deps"

# Copy ONLY allowlisted public app assets (ZERO personal data, APKs, memories, or .venv)
SHARE="$APPDIR/usr/share/jarvis-rk-800"
for item in jarvis bin brain skills assets LICENSE NOTICE pyproject.toml config.example.toml .env.example; do
    cp -a "$ROOT/$item" "$SHARE/"
done

# Strip any __pycache__ or *.pyc or stray secrets inside AppDir
find "$SHARE" \( -name "__pycache__" -o -name "*.pyc" -o -name "secrets.env" -o -name "phone_token" \) -exec rm -rf {} + 2>/dev/null || true

# Bundle lean pure-Python runtime deps (host provides GTK4 / Libadwaita / PyGObject / Cairo)
if command -v python3 >/dev/null 2>&1; then
    if python3 -m pip --version >/dev/null 2>&1; then
        python3 -m pip install --quiet --no-deps --target "$APPDIR/usr/lib/python-deps" \
            edge-tts aiohttp multidict yarl frozenlist aiosignal attrs propcache certifi typing_extensions 2>/dev/null || true
    fi
fi

# Launcher & metadata
cp "$ROOT/packaging/AppRun" "$APPDIR/AppRun"
chmod +x "$APPDIR/AppRun"
ln -sf "../../AppRun" "$APPDIR/usr/bin/jarvis-rk-800" 2>/dev/null || cp "$APPDIR/AppRun" "$APPDIR/usr/bin/jarvis-rk-800"

cp "$ROOT/packaging/com.jarvis.rk800.desktop" "$APPDIR/com.jarvis.rk800.desktop"
cp "$ROOT/packaging/com.jarvis.rk800.desktop" "$APPDIR/usr/share/applications/com.jarvis.rk800.desktop"
cp "$ROOT/packaging/com.jarvis.rk800.metainfo.xml" "$APPDIR/usr/share/metainfo/com.jarvis.rk800.metainfo.xml"
cp "$ROOT/assets/icon/jarvis-rk-800-256.png" "$APPDIR/com.jarvis.rk800.png"
cp "$ROOT/assets/icon/jarvis-rk-800-256.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/com.jarvis.rk800.png"
ln -sf "com.jarvis.rk800.png" "$APPDIR/.DirIcon"

# Validate desktop & metainfo
desktop-file-validate "$APPDIR/com.jarvis.rk800.desktop"
appstreamcli validate --no-net "$APPDIR/usr/share/metainfo/com.jarvis.rk800.metainfo.xml"

# Build Type-2 AppImage (extract-and-run works without FUSE2!)
ARCH=x86_64 "$APPIMAGETOOL" --appimage-extract-and-run --no-appstream "$APPDIR" "$OUT"
chmod +x "$OUT"
(cd "$DIST" && sha256sum "$(basename "$OUT")" > "$(basename "$OUT").sha256")
ls -lh "$OUT" "$OUT.sha256"
