# GameCask (GTK4 + libadwaita)

A native Linux desktop application built with **Python 3**, **GTK4**, and **libadwaita** that installs Windows games into **Bottles** (from setup programs, `.msi` packages, `.zip` archives or plain game folders), and adds them to **Steam** — with automatic SteamGridDB artwork, Steam Controller L4/L5/R4/R5 back-paddle pre-mapping, and automatic keep-alive process tracking so Steam Input never drops out.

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
     - **2 GB Safe Unpacker Mode (Prevents 5% `srep` / `xtool` Freeze)**: Automatically patches extracted `Temp/is-*.tmp/CLS.ini` (`Memory=512m`, `MaxMemoryUsage=1024m`, `MaxThreadsUsage=50%`) and `arc.ini` (`t50p`) on startup — applying the 2 GB RAM limiter even in `/VERYSILENT` mode where custom Pascal checkboxes can't be ticked — and temporarily disables Wine `fsync`, `ntsync` & `STAGING_SHARED_MEMORY` during unpacking so 32-bit `setup.tmp` / `CLS-srep` never crashes or deadlocks pipes, restoring full `fsync` + `DXVK` + `VKD3D` once `setup.exe` exits.
     - Displays dual progress bars (overall + current step), a 4-stage checklist, active decompressor status (`cls-magic2`, `srep`, `xtool`), and live disk-size growth + unpack speed (`GiB unpacked • MiB/s`).
   - **Keep PC Responsive** limits the installer to the processor cores and memory you choose (2 cores and 6 GB to start with) and runs it at low priority. Installs take longer. **Speed Up** on the progress page removes the limits from an install that is already running.
   - **Failures**: a hidden setup that freezes, crashes or quits early is cleaned up and started again, up to 9 times near the start and once later on. If that fails too, its Bottle is deleted and the installer is kept.
   - **Installer types**: Inno Setup (used by GOG's offline installers and many other games), NSIS and Windows Installer packages (`.msi`) can install hidden. InstallShield and WiX need Mode B.
   - **Games with no installer**: pick the game's own folder, or a folder holding its `.zip` archive, and GameCask copies or unpacks it into the Bottle. The original is never deleted.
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
   - **Import** finds finished game installs already in Bottles: ones made by Inno Setup, games in a Bottle's `Games` folder, and programs you added in Bottles. Games you added to Steam yourself keep that shortcut; games started by a custom script are left out. You can choose to start them through Bottles instead, which also copies their saves into the Bottle.
   - **Install To** picks the drive for a new game. Drives need a Linux filesystem such as ext4 or btrfs.
   - **Storage** shows the space used on each drive and by each game, and moves games between drives. A move copies the Bottle, checks the copy, then deletes the original. A link stays in the Bottles folder so existing paths keep working.

8. **Downloads (`core/downloader.py`)**
   - A built-in torrent client. Paste a magnet link with **Add Magnet Link**, or click one in your browser and choose GameCask. Use it for content you have the right to download, such as DRM-free games you bought, freeware, or your own files.
   - A finished download can install by itself, hidden and limited to 2 cores and 6 GB of memory. Several wait for each other. Turn this on or off in Preferences → Downloads.
   - **Delete Installers After Installing** (off by default) removes a downloaded installer once its game is installed. Folders that may hold anything else are left alone.
   - To open magnet links with GameCask by default, run `xdg-mime default io.github.mjcrix.GameCask.desktop x-scheme-handler/magnet`.

9. **Matching the Monitor (`core/display.py`)**
   - At the end of each install, and when GameCask starts, it asks the desktop (GNOME, GNOME Kiosk or KDE) for the monitor's resolution, refresh rate, scaling and HDR state, and reads the monitor's EDID for HDR10 support. With the monitor switched off it uses GNOME's saved setup, and with nothing known it leaves Bottles alone.
   - Under XWayland a scaled desktop shows games a made-up screen (a 4K monitor at 125% looks like 6144x3456 at 117 Hz) and no HDR. So when scaling isn't 100% or HDR is on, the Bottle uses Wine's Wayland driver (Bottles' `wayland`); with HDR on it also gets DXVK/VKD3D HDR (`hdr`, HDR10 and scRGB). Setups still run on X11.
   - NVIDIA has no Wayland HDR formats of its own, so GameCask installs Flathub's HdrWsi Vulkan layer for Flatpak Bottles and sets `ENABLE_HDR_WSI=1`.
   - The settings live in the Bottle, so they apply however the game is started (Steam, Bottles, TV Home). Turn this off in Preferences → Match Games to the Monitor.

---

## Project Structure

```text
gamecask/
├── main.py                      # GTK4 / Adw.Application entry point
├── requirements.txt             # Python package list
├── install-fedora-deps.sh       # Fedora package setup
├── gamecask.desktop
├── icons/                       # App icon, in colour and one-colour versions
├── core/
│   ├── models.py                # Dataclasses & game title cleaner
│   ├── config.py                # Persistent settings & library JSON store
│   ├── vdf_compat.py            # Safe reading & writing of Steam VDF files
│   ├── bottles.py               # Native & Flatpak bottles-cli manager
│   ├── display.py               # Monitor detection: resolution, refresh, HDR → Bottle settings
│   ├── limits.py                # Processor & memory limits for installers
│   ├── installer.py             # Mode A (Headless Xvfb + muted audio) & Mode B (Virtual Desktop)
│   ├── downloader.py            # Torrent downloads with libtorrent
│   ├── importer.py              # Finds games already installed in Bottles
│   ├── saves.py                 # Copies saves from Steam's folder into a Bottle
│   ├── storage.py               # Drives & moving Bottles
│   ├── launch_wrapper.py        # Automatic Steam process-tracking & fresh wineserver script builder
│   ├── steam.py                 # Steam userdata discovery, AppID math & shortcuts.vdf writer
│   ├── steamgriddb.py           # SteamGridDB v2 API client
│   ├── controller.py            # Steam Input L4/L5/R4/R5 Gamepad VDF generator & linker
│   └── pipeline.py              # End-to-end install, reconfigure & uninstall orchestrator
├── ui/
│   ├── style.css                # libadwaita custom CSS accents
│   ├── window.py                # Main Library window
│   ├── downloads_tab.py         # Running & finished downloads
│   ├── covers.py                # Cover image loading
│   ├── game_card.py             # Game card & .exe override/reconfigure dialog
│   ├── install_dialog.py        # Install wizard & real-time disk growth progress UI
│   ├── import_dialog.py         # Import From Bottles dialog
│   ├── storage_dialog.py        # Storage manager & Move dialog
│   ├── background.py            # Background work & progress bars
│   ├── messages.py              # Toast & error helpers
│   └── settings_dialog.py       # Preferences dialog
└── tests/
    ├── test_core.py             # Titles, VDF files, game detection, controller layout
    ├── test_download_covers.py  # Magnet links, cover lookup, row text
    ├── test_downloader.py       # Torrent states, using a stand-in for libtorrent
    ├── test_installer_types.py  # Whole installs of each kind, using a stand-in for Bottles
    ├── test_install_folder_resolve.py
    ├── test_install_engine.py   # Running setup.exe, limits, and muting
    ├── test_safety.py           # Failures that must not lose data
    └── test_storage_and_import.py
```

---

## Fedora Linux Dependencies & Setup

### 1. Install Packages

```bash
./install-fedora-deps.sh
```

This installs the GTK 4, libadwaita and Python packages from Fedora's repositories, plus `xvfb-run` for hidden installs. It also installs Bottles, unless the Flatpak or Fedora version is already there.

To add GameCask and its icon to your app menu (edit the two paths in `gamecask.desktop` if the project is somewhere else):

```bash
mkdir -p ~/.local/share/applications
cp gamecask.desktop ~/.local/share/applications/io.github.mjcrix.GameCask.desktop
```

### 2. Run the Application

```bash
cd ~/Projects/gamecask
python3 main.py
```

### 3. Run Tests

```bash
cd ~/Projects/gamecask
python3 -m unittest discover -s tests -v
```
