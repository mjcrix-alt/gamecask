#!/usr/bin/env bash
# Install what GameCask needs on Fedora.
set -euo pipefail

packages=(python3-gobject python3-requests python3-vdf python3-pyyaml gtk4 libadwaita xorg-x11-server-Xvfb pulseaudio-utils)

# Either the Flatpak or the Fedora package of Bottles works; keep the one already installed
if ! command -v bottles-cli >/dev/null && ! flatpak info com.usebottles.bottles >/dev/null 2>&1; then
    packages+=(bottles)
fi

sudo dnf install -y "${packages[@]}"
echo "Done. Start GameCask with: python3 $(cd "$(dirname "$0")" && pwd)/main.py"
