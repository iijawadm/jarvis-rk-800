#!/usr/bin/env bash
# Jarvis RK 800 – user-space installer (no sudo required)
# Installs the orb, main window, engine, CLI wrapper, tray, desktop entry, and systemd user unit.

set -euo pipefail

PROJ_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJ_DIR"

echo "=== Jarvis RK 800 installer ==="
echo "Project dir: $PROJ_DIR"

# ---------------------------------------------------------------------------
# 1. Ensure virtual environment exists and dependencies are installed
# ---------------------------------------------------------------------------
if [[ ! -d ".venv" ]]; then
    echo "Creating virtual environment..."
    python3 -m venv .venv --system-site-packages
fi

echo "Installing/updating Python dependencies..."
.venv/bin/pip install -q -U pip
.venv/bin/pip install -q \
    faster-whisper openwakeword vosk sounddevice numpy scipy onnxruntime \
    jeepney pycairo cairosvg pillow edge-tts \
    piper-tts

# ---------------------------------------------------------------------------
# 2. Generate icons from SVG (if not already present)
# ---------------------------------------------------------------------------
echo "Generating icon assets..."
.venv/bin/python -c "
import cairosvg, shutil
from PIL import Image
for sz in (256, 128, 64, 32, 16):
    cairosvg.svg2png(url='assets/icon/jarvis-rk-800.svg',
                     write_to=f'assets/icon/jarvis-rk-800-{sz}.png',
                     output_width=sz, output_height=sz)
imgs = [Image.open(f'assets/icon/jarvis-rk-800-{s}.png') for s in (256, 128, 64, 32, 16)]
imgs[0].save('assets/icon/jarvis-rk-800.ico', format='ICO', sizes=[(i.width, i.height) for i in imgs])
shutil.copy('assets/icon/jarvis-rk-800-256.png', 'assets/icon/jarvis-rk-800.icns')
print('Icons ready')
"

# ---------------------------------------------------------------------------
# 3. Install icon into user icon theme
# ---------------------------------------------------------------------------
ICON_DIR="$HOME/.local/share/icons/hicolor"
for sz in 16 32 64 128 256; do
    mkdir -p "$ICON_DIR/${sz}x${sz}/apps"
    cp "assets/icon/jarvis-rk-800-${sz}.png" "$ICON_DIR/${sz}x${sz}/apps/com.jarvis.rk800.png"
done
mkdir -p "$ICON_DIR/scalable/apps"
cp "assets/icon/jarvis-rk-800.svg" "$ICON_DIR/scalable/apps/com.jarvis.rk800.svg"
gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

# ---------------------------------------------------------------------------
# 4. Install CLI wrappers in ~/.local/bin
# ---------------------------------------------------------------------------
BIN_DIR="$HOME/.local/bin"
mkdir -p "$BIN_DIR"
for cmd in jarvis-rk-800 jarvis-tray jarvis-close; do
    cp "$PROJ_DIR/bin/$cmd" "$BIN_DIR/$cmd"
    chmod +x "$BIN_DIR/$cmd"
done

# ---------------------------------------------------------------------------
# 5. Install desktop entry (opens GUI and ensures engine is running)
# ---------------------------------------------------------------------------
DESKTOP_DIR="$HOME/.local/share/applications"
mkdir -p "$DESKTOP_DIR"
cat > "$DESKTOP_DIR/com.jarvis.rk800.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Jarvis RK 800
GenericName=Desktop AI Assistant
Comment=Voice-controlled desktop assistant with neural voice and OpenCode + local AI routing
Exec=$BIN_DIR/jarvis-rk-800 gui
Icon=com.jarvis.rk800
Terminal=false
Categories=Utility;System;
StartupNotify=true
StartupWMClass=com.jarvis.rk800
Keywords=assistant;voice;ai;jarvis;
EOF
update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

# ---------------------------------------------------------------------------
# 6. Install systemd user unit (starts engine on login, low idle CPU)
# ---------------------------------------------------------------------------
SYSTEMD_DIR="$HOME/.config/systemd/user"
mkdir -p "$SYSTEMD_DIR"
cat > "$SYSTEMD_DIR/jarvis-rk-800.service" <<'EOF'
[Unit]
Description=Jarvis RK 800 Engine
After=graphical-session.target pipewire.service
Wants=pipewire.service

[Service]
Type=simple
Environment=JARVIS_RK800_DIR=%h/jarvis-rk-800
Environment=PYTHONPATH=%h/jarvis-rk-800
Environment=OPENBLAS_NUM_THREADS=1
Environment=OMP_NUM_THREADS=1
Environment=MKL_NUM_THREADS=1
EnvironmentFile=-%h/.config/jarvis-rk-800/secrets.env
WorkingDirectory=%h/jarvis-rk-800
ExecStart=%h/jarvis-rk-800/.venv/bin/python -m jarvis.engine.daemon
Restart=on-failure
RestartSec=3
StandardOutput=journal
StandardError=journal

# Resource limits
MemoryMax=2G
CPUQuota=400%

[Install]
WantedBy=default.target
EOF

# ---------------------------------------------------------------------------
# 7. Reload and enable the systemd user service
# ---------------------------------------------------------------------------
echo "Reloading systemd user service..."
systemctl --user daemon-reload
systemctl --user enable jarvis-rk-800.service

# ---------------------------------------------------------------------------
# 8. Download Vosk model if not present (for "OK JARVIS")
# ---------------------------------------------------------------------------
if [[ ! -d "$HOME/.local/share/jarvis-rk-800/models/vosk-model-small-en-us-0.15" ]]; then
    echo "Downloading Vosk wake-word model..."
    "$PROJ_DIR/.venv/bin/python" -c "
from jarvis.engine.wake import install_vosk
ok, msg = install_vosk(progress=lambda m: print('  ', m))
print(msg)
"
fi

echo ""
echo "=== Installation complete ==="
echo "  jarvis-rk-800 gui       # Open main window + floating orb"
echo "  jarvis-rk-800 tray      # Open GNOME top-bar tray"
echo "  jarvis-rk-800 talk      # One-shot voice activation"
echo "  jarvis-rk-800 ask \"hi\"  # Typed query"
echo "  jarvis-rk-800 status    # Engine status"
echo "  jarvis-rk-800 close     # Stop everything cleanly"
