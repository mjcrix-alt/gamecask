# GameCask (GTK4 + libadwaita)

A native Fedora Linux desktop application built with **Python 3**, **GTK4**, and **libadwaita** that automates installing, configuring, and managing repacked games through **Bottles** and **Steam** — with automatic SteamGridDB artwork, Steam Controller L4/L5/R4/R5 back-paddle pre-mapping, and automatic keep-alive process tracking so Steam Input never drops out.

---

## Key Features

1. **Isolated Gaming Bottles & Baseline Dependencies (`core/bottles.py`)**
   - Automatically detects both native `bottles-cli` (`/usr/bin/bottles-cli`) and Flatpak Bottles (`flatpak run --command=bottles-cli com.usebottles.bottles`).
   - Creates a dedicated **Gaming Bottle** per game named after the cleaned game title so Wine prefixes never conflict and uninstalling a game later is 100% clean.
   - Pre-installs the Microsoft VC++ 2015-2022 runtime (`vcredist2022`), alongside the `d3dx9`, `d3dcompiler_43` and `d3dcompiler_47` that Bottles adds to Gaming Bottles, and activates Bottles' built-in **DXVK** & **VKD3D** runtimes while blocking bundled VC++/DirectX/.NET redistributable installers.

2. **Two Installation Modes (`core/installer.py`)**
   - **Mode A — Headless / Silent Install (Default)**:
     - Runs `setup.exe` with Inno Setup silent flags (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /NOICONS /DIR="C:\Games\<GameName>" /TASKS="!desktopicon,!quicklaunchicon,!directx,!vcredist,!dotnet,!redist"`).
     - Wraps execution inside an isolated virtual X11 framebuffer (`xvfb-run`) and mutes Wine installer audio via multi-layer guards (temporary Wine null audio driver registry override + PipeWire/PulseAudio `pactl` sink-input muter) so **zero windows pop up** and **zero installer music plays**.
     - **2 GB Safe Unpacker Mode (Prevents 5% `srep` / `xtool` Freeze)**: Automatically patches extracted `Temp/is-*.tmp/CLS.ini` (`Memory=512m`, `MaxMemoryUsage=1024m`, `MaxThreadsUsage=50%`) and `arc.ini` (`t50p`) on startup — applying the 2 GB RAM limiter even in `/VERYSILENT` mode where custom Pascal checkboxes can't be ticked — and temporarily disables Wine `fsync` & `STAGING_SHARED_MEMORY` during unpacking so 32-bit `setup.tmp` / `CLS-srep` never crashes or deadlocks pipes, restoring full `fsync` + `DXVK` + `VKD3D` once `setup.exe` exits.
     - Displays dual progress bars (overall + current step), a 4-stage checklist, active decompressor status (`cls-magic2`, `srep`, `xtool`), and live disk-size growth + unpack speed (`GiB unpacked • MiB/s`).
   - **Mode B — Manual Install (Virtual Desktop)**:
     - Temporarily enables a `1280x720` contained Wine Virtual Desktop so you can manually choose language/bonus packs, then automatically disables Virtual Desktop mode once `setup.exe` exits.

3. **Executable Detection, Steam Shortcut & Keep-Alive Wrapper (`core/launch_wrapper.py`, `core/steam.py`)**
   - Scans `drive_c/Games/<GameName>` for the primary game `.exe` (filtering out `unins000.exe`, `UnityCrashHandler`, `dxsetup.exe`, `vc_redist`, `QuickSFV.exe`, and `_Redist` folders) with UI override support both right after install and anytime from the Library.
   - **Automatic Steam Keep-Alive & Fresh `wineserver` Wrapper**:
     - Detects games where the launched `.exe` hands off to a child binary or launcher (such as Unreal Engine 4/5 root bootstrappers spawning `*-Win64-Shipping.exe` like *Silent Hill 2*, or resident launcher handoffs like *Fortnite*) and automatically generates `~/.local/bin/<slug>-steam-launch.sh`.
     - Restarts any outside-Steam `wineserver` session before launch so Wine's `winebus` driver inherits Steam's `SDL_GAMECONTROLLER_IGNORE_DEVICES` — keeping Steam Input and rear paddles active for the entire session until the real game process exits.
   - Updates `~/.local/share/Steam/userdata/<steam_id>/config/shortcuts.vdf` (always creating `shortcuts.vdf.bak` first) and computes deterministic 32-bit & 64-bit Non-Steam AppIDs.

4. **SteamGridDB Artwork Automation (`core/steamgriddb.py`)**
   - Stores your SteamGridDB API key in Preferences (`chmod 600`) with one-click key verification.
   - Automatically downloads all four Steam Grid assets into `~/.local/share/Steam/userdata/<steam_id>/config/grid/`:
     - Vertical cover: `<appid>p.png`
     - Horizontal grid: `<appid>.png`
     - Hero banner: `<appid>_hero.png`
     - Transparent logo: `<appid>_logo.png`

5. **Steam Controller Back-Paddle Layout (`core/controller.py`)**
   - Generates a custom Steam Input VDF v3 Gamepad (XInput) layout with the four rear paddles pre-mapped:
     - **L4** (`button_back_left_upper`) → **A** (`button_A`)
     - **L5** (`button_back_left`) → **X** (`button_X`)
     - **R4** (`button_back_right_upper`) → **B** (`button_B`)
     - **R5** (`button_back_right`) → **Y** (`button_Y`)
   - Saves templates into `~/.local/share/Steam/controller_base/templates/` and pre-links them to the Non-Steam shortcut in `Steam Controller Configs/<steam_id>/config/` (`configset_controller_*.vdf` + per-app autosave) and `localconfig.vdf` (with `.bak` backups).

6. **Library & Clean Uninstaller (`ui/window.py`, `ui/game_card.py`)**
   - Displays game cover art, title, Bottle name, prefix disk space used, and active wrapper/paddle badges.
   - **Launch** button invokes `steam://rungameid/<64bit_appid>` so Steam Input and Steam Overlay hook properly.
   - **Uninstall** confirmation completely deletes the isolated Gaming Bottle, removes the shortcut from `shortcuts.vdf`, deletes matching artwork from `config/grid/`, and removes generated wrapper/controller files.

7. **Import, Drives & Storage (`core/importer.py`, `core/storage.py`)**
   - **Import** finds finished repack installs already in Bottles. Games you added to Steam yourself keep that shortcut; games started by a custom script are left out. You can choose to start them through Bottles instead, which also copies their saves into the Bottle.
   - **Install To** picks the drive for a new game. Drives need a Linux filesystem such as ext4 or btrfs.
   - **Storage** shows the space used on each drive and by each game, and moves games between drives. A move copies the Bottle, checks the copy, then deletes the original. A link stays in the Bottles folder so existing paths keep working.

---

## Project Structure

```text
gamecask/
├── main.py                      # GTK4 / Adw.Application entry point
├── requirements.txt             # Python package list (PyGObject, vdf, requests)
├── install-fedora-deps.sh       # Fedora dnf + pip setup script
├── gamecask.desktop
├── core/
│   ├── models.py                # Dataclasses & repack title sanitizer
│   ├── config.py                # Persistent settings & library JSON store
│   ├── vdf_compat.py            # Python `vdf` wrapper + pure-Python binary/text VDF fallback
│   ├── bottles.py               # Native & Flatpak bottles-cli manager
│   ├── installer.py             # Mode A (Headless Xvfb + muted audio) & Mode B (Virtual Desktop)
│   ├── launch_wrapper.py        # Automatic Steam process-tracking & fresh wineserver script builder
│   ├── steam.py                 # Steam userdata discovery, AppID math & shortcuts.vdf writer
│   ├── steamgriddb.py           # SteamGridDB v2 API client
│   ├── controller.py            # Steam Input L4/L5/R4/R5 Gamepad VDF generator & linker
│   └── pipeline.py              # End-to-end install, reconfigure & uninstall orchestrator
├── ui/
│   ├── style.css                # libadwaita custom CSS accents
│   ├── window.py                # Main Library window
│   ├── game_card.py             # Game card & .exe override/reconfigure dialog
│   ├── install_dialog.py        # Repack install wizard & real-time disk growth progress UI
│   ├── import_dialog.py         # Import From Bottles dialog
│   ├── storage_dialog.py        # Storage manager & Move dialog
│   ├── messages.py              # Toast & error helpers
│   └── settings_dialog.py       # Preferences dialog
└── tests/
    └── test_core.py             # Automated unit & integration test suite
```

---

## Fedora Linux Dependencies & Setup

### 1. Install System Packages (`dnf`)

```bash
sudo dnf install -y \
    python3 \
    python3-gobject \
    python3-requests \
    gtk4 \
    libadwaita \
    xorg-x11-server-Xvfb \
    pulseaudio-utils \
    bottles
```

*(Note: `xorg-x11-server-Xvfb` provides `xvfb-run` for Mode A's invisible virtual X11 display. Both native `bottles` from Fedora repos and Flatpak `com.usebottles.bottles` from Flathub are supported automatically.)*

### 2. Install Python `vdf` Package

If using system Python (recommended so `python3-gobject` binds directly to system `gtk4` and `libadwaita`):

```bash
python3 -m pip install --user vdf requests
```

*(Or use a virtual environment created with `python3 -m venv --system-site-packages .venv && .venv/bin/pip install -r requirements.txt`.)*

### 3. Run the Application

```bash
cd ~/Projects/gamecask
python3 main.py
```

### 4. Run Tests

```bash
cd ~/Projects/gamecask
python3 -m unittest discover -s tests -v
```
