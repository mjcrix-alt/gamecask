#!/usr/bin/env bash
set -euo pipefail

echo "==> Installing Fedora Linux system packages via dnf..."
sudo dnf install -y \
    python3 \
    python3-gobject \
    python3-requests \
    gtk4 \
    libadwaita \
    xorg-x11-server-Xvfb \
    pulseaudio-utils \
    bottles

echo "==> Installing Python vdf package for user..."
python3 -m pip install --user --upgrade vdf requests

echo "==> Making main.py executable..."
chmod +x "$(dirname "$0")/main.py"

echo "==> Done! Launch the application with:"
echo "    python3 $(dirname "$0")/main.py"
