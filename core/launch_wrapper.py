"""Automatic Steam Process-Tracking & Steam Controller Keep-Alive Wrapper Generator.

Modeled directly on the user's proven `~/.local/bin/sh2-steam-launch.sh` and
`~/.local/bin/fortnite-steam-launch.sh` scripts, generalized for automatic detection across
games running in Bottles:

1. Detects games where the launched executable hands off to a child binary or launcher
   (e.g., Unreal Engine 4/5 root stub `<Game>.exe` -> `<Game>/Binaries/Win64/*-Win64-Shipping.exe`,
   CDPR `REDprelauncher.exe`, Launcher/Bootstrapper pairs, or multi-exe directories) OR where
   `bottles-cli` exits early / reuses an outside-Steam `wineserver`.
2. Resets any stale outside-Steam `wineserver` session in the Bottle before launching so
   Wine's `winebus` driver inherits Steam's `SDL_GAMECONTROLLER_IGNORE_DEVICES` on startup —
   ensuring the game sees the Steam Input virtual pad (with L4/L5/R4/R5 back buttons active)
   instead of raw duplicate controller inputs.
3. Launches the game through `bottles-cli` (native or Flatpak) and stays alive in the
   foreground polling `pgrep -f` for the real game process(es) until the game truly exits,
   so Steam never drops Steam Input prematurely.
4. Optionally terminates resident sub-launchers after the main game exits and optionally
   filters `gameoverlayrenderer` from `LD_PRELOAD` if enabled for games whose renderer hangs
   with the Vulkan overlay hook.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex

from core.bottles import BottlesBackendInfo
from core.models import ExeCandidate, LaunchPolicy, WrapperAnalysis, slugify_game_name

LAUNCHER_NAME_RE = re.compile(
    r"(?:launcher|bootstrapper|prelauncher|start_protected_game|eac_launcher|play_|autorun)",
    re.IGNORECASE,
)
UNREAL_SHIPPING_RE = re.compile(r"-(?:Win64|Win32|WinGDK)-Shipping\.exe$", re.IGNORECASE)


def analyze_wrapper_requirement(
    install_dir: Path,
    primary_exe: Path,
    candidates: list[ExeCandidate],
    launch_policy: LaunchPolicy = LaunchPolicy.AUTO_WRAPPER,
) -> WrapperAnalysis:
    """Inspect discovered executables in `install_dir` to decide if the Steam wrapper is needed
    and construct the exact `GAME_PATTERN` regex for process tracking.
    """
    exe_paths = [Path(c.path) for c in candidates]
    if primary_exe not in exe_paths:
        exe_paths.insert(0, primary_exe)

    shipping_exes = [p for p in exe_paths if UNREAL_SHIPPING_RE.search(p.name)]
    launcher_exes = [p for p in exe_paths if LAUNCHER_NAME_RE.search(p.stem)]
    has_engine_dir = (install_dir / "Engine").is_dir()

    has_unreal_shipping = bool(shipping_exes)
    has_launcher_stub = bool(launcher_exes)

    # Determine which exe should be invoked (`launch_exe`) vs which exe is the heavy binary
    launch_exe = primary_exe
    if has_unreal_shipping:
        # For Unreal games (like Silent Hill 2 `SHProto.exe` -> `SHProto-Win64-Shipping.exe`),
        # if a matching root bootstrapper exists, launch via the root bootstrapper (so UE sets
        # its default project arguments) while tracking BOTH the Shipping binary and root exe!
        root_stubs = [
            p
            for p in exe_paths
            if p.parent == install_dir and p not in shipping_exes
        ]
        if root_stubs and primary_exe in shipping_exes:
            launch_exe = root_stubs[0]

    # Build tracked executable regex tokens (escaped basenames + Shipping stems)
    pattern_parts: list[str] = []

    def _add_exe_to_pattern(p: Path) -> None:
        if UNREAL_SHIPPING_RE.search(p.name):
            stem_tok = re.escape(p.stem)
            if stem_tok not in pattern_parts:
                pattern_parts.append(stem_tok)
        escaped_full = re.escape(p.name)
        if escaped_full not in pattern_parts:
            pattern_parts.append(escaped_full)

    for ship in shipping_exes:
        _add_exe_to_pattern(ship)
    _add_exe_to_pattern(primary_exe)
    _add_exe_to_pattern(launch_exe)

    # Also track other substantial game executables in the folder (excluding resident launchers if separate)
    non_launcher_exes = [p for p in exe_paths if p not in launcher_exes]
    for other in non_launcher_exes[:5]:
        _add_exe_to_pattern(other)

    game_pattern = "|".join(pattern_parts) if pattern_parts else re.escape(primary_exe.name)

    launcher_pattern = ""
    if launcher_exes and non_launcher_exes:
        # Track pure launcher executables separately so we can close resident launchers after game exit
        pure_launchers = [
            re.escape(p.name)
            for p in launcher_exes
            if p not in shipping_exes and p not in non_launcher_exes
        ]
        launcher_pattern = "|".join(pure_launchers)

    reasons: list[str] = []
    if has_unreal_shipping or has_engine_dir:
        ship_names = ", ".join(p.name for p in shipping_exes) or primary_exe.name
        reasons.append(f"Unreal Engine bootstrapper/Shipping binary ({ship_names})")
    if has_launcher_stub:
        lnames = ", ".join(p.name for p in launcher_exes[:2])
        reasons.append(f"Launcher/bootstrapper handoff ({lnames})")
    if len(exe_paths) > 1 and not reasons:
        reasons.append(f"Multi-executable game directory ({len(exe_paths)} executables)")

    if launch_policy == LaunchPolicy.ALWAYS_WRAPPER:
        needs_wrapper = True
        if not reasons:
            reasons.append("Always-on Steam Input fresh wineserver & process tracking policy")
    elif launch_policy == LaunchPolicy.AUTO_WRAPPER:
        # Steam loses track of the game (and drops Steam Input) when the launched exe hands off
        # to another process, so wrap Unreal bootstrappers, launchers, and multi-exe folders.
        needs_wrapper = bool(has_unreal_shipping or has_engine_dir or has_launcher_stub or len(exe_paths) > 1)
    else:
        needs_wrapper = False

    reason_str = "; ".join(reasons) if reasons else "Direct single-process executable"
    return WrapperAnalysis(
        needs_wrapper=needs_wrapper,
        reason=reason_str,
        primary_exe=str(primary_exe),
        launch_exe=str(launch_exe),
        game_pattern=game_pattern,
        has_unreal_shipping=has_unreal_shipping,
        has_launcher_stub=has_launcher_stub,
        launcher_pattern=launcher_pattern,
    )


def generate_steam_launch_wrapper(
    *,
    game_title: str,
    bottle_name: str,
    bottle_path: Path,
    launch_exe: Path,
    analysis: WrapperAnalysis,
    backend: BottlesBackendInfo,
    strip_overlay_preload: bool = False,
    launch_args: str = "",
    scripts_dir: Path | None = None,
    state_dir: Path | None = None,
    other_game_folders: list[Path] | None = None,
) -> Path:
    """Write an executable `~/.local/bin/<slug>-steam-launch.sh` wrapper script and return its Path."""
    slug = slugify_game_name(game_title)
    out_dir = scripts_dir or (Path.home() / ".local" / "bin")
    log_dir = state_dir or (Path.home() / ".local" / "state" / "gamecask")
    out_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    script_path = out_dir / f"{slug}-steam-launch.sh"
    log_path = log_dir / f"{slug}-steam-launch.log"

    quoted_bottle = shlex.quote(bottle_name)
    quoted_exe = shlex.quote(str(launch_exe))
    quoted_prefix = shlex.quote(str(bottle_path))
    quoted_runners_dir = shlex.quote(str(backend.data_root / "runners"))
    quoted_pattern = shlex.quote(analysis.game_pattern)
    quoted_log = shlex.quote(str(log_path))

    raw_args = launch_args.strip()
    if raw_args:
        try:
            arg_tokens = shlex.split(raw_args)
        except ValueError:
            arg_tokens = raw_args.split()
    else:
        arg_tokens = []
    exe_args_decl = (
        f"EXE_ARGS=({' '.join(shlex.quote(tok) for tok in arg_tokens)})\n"
        if arg_tokens
        else ""
    )
    cli_args_suffix = '-- "${EXE_ARGS[@]}" "$@"' if arg_tokens else '"$@"'

    if backend.is_flatpak:
        cli_launch_line = (
            f'flatpak run --filesystem={shlex.quote(str(launch_exe.parent))}:rw '
            f'--command=bottles-cli com.usebottles.bottles run -b "$BOTTLE" -e "$EXE" {cli_args_suffix} >> "$LOG" 2>&1 &'
        )
        wineserver_reset_block = """# Stop any lingering outside-Steam wineserver inside Flatpak Bottles so winebus
# inherits Steam's SDL_GAMECONTROLLER_IGNORE_DEVICES for Steam Controller back paddles.
flatpak run --command=bottles-cli com.usebottles.bottles shell -b "$BOTTLE" -i "wineserver -k" >/dev/null 2>&1 || true
for _ in $(seq 1 20); do game_running || break; sleep 0.5; done"""
    else:
        cli_bin = shlex.quote(backend.base_cmd[0])
        cli_launch_line = f'{cli_bin} run -b "$BOTTLE" -e "$EXE" {cli_args_suffix} >> "$LOG" 2>&1 &'
        wineserver_reset_block = f"""# Wine's input driver (winebus) lives in the bottle's wineserver session and
# reads Steam's SDL_GAMECONTROLLER_IGNORE_DEVICES only when it starts. Restart
# any outside-Steam wineserver session so Steam Input (and L4/L5/R4/R5 paddles) hook cleanly.
RUNNER_NAME=$(sed -n 's/^Runner: //p' "$PREFIX/bottle.yml" | tr -d "'\\"")
RUNNER_DIR={quoted_runners_dir}/"$RUNNER_NAME"
for WS_CAND in "$RUNNER_DIR/bin/wineserver" "$RUNNER_DIR/files/bin/wineserver" "$RUNNER_DIR/dist/bin/wineserver"; do
    if [ -x "$WS_CAND" ]; then
        WINEPREFIX="$PREFIX" "$WS_CAND" -k 2>/dev/null || true
        for _ in $(seq 1 20); do game_running || break; sleep 0.5; done
        WINEPREFIX="$PREFIX" "$WS_CAND" -w 2>/dev/null || true
        break
    fi
done"""

    if other_game_folders:
        # Restarting wineserver would close any other game running in this shared Bottle
        names = sorted(
            {
                re.escape(exe.name)
                for folder in other_game_folders
                for exe in folder.rglob("*")
                if exe.suffix.lower() == ".exe" and not exe.name.lower().startswith("unins")
            }
        )
        if names:
            wineserver_reset_block = f"""# This Bottle holds other games. Restarting its wineserver would close them.
OTHER_GAMES={shlex.quote("|".join(names))}
if [ -n "$(prefix_pids "$OTHER_GAMES" 2>/dev/null)" ]; then
    log "another game is running in this Bottle, so its wineserver was not restarted"
else
{wineserver_reset_block}
fi"""

    overlay_block = ""
    if strip_overlay_preload:
        overlay_block = """# Strip gameoverlayrenderer from LD_PRELOAD while preserving Steam Input env vars
if [ -n "${LD_PRELOAD:-}" ]; then
    LD_PRELOAD=$(printf '%s' "$LD_PRELOAD" | tr ':' '\\n' | grep -v 'gameoverlayrenderer' | paste -sd: -)
    export LD_PRELOAD
    [ -z "$LD_PRELOAD" ] && unset LD_PRELOAD
fi
"""

    launcher_cleanup_block = ""
    if analysis.launcher_pattern:
        quoted_lpat = shlex.quote(analysis.launcher_pattern)
        launcher_cleanup_block = f"""
# Clean up any resident sub-launcher left open after the main game exited
LAUNCHER_PATTERN={quoted_lpat}
if [ -n "$(prefix_pids "$LAUNCHER_PATTERN")" ]; then
    log "closing resident sub-launcher ($LAUNCHER_PATTERN)"
    prefix_pids "$LAUNCHER_PATTERN" | xargs -r kill -TERM 2>/dev/null || true
    sleep 2
    prefix_pids "$LAUNCHER_PATTERN" | xargs -r kill -KILL 2>/dev/null || true
fi
"""

    script_content = f"""#!/bin/bash
# Auto-generated by GameCask for: {game_title}
# Reason: {analysis.reason}
# Keeps Steam tracking active across bootstrapper/Shipping handoffs and ensures a fresh
# wineserver session so Steam Input (L4/L5/R4/R5 back paddles) works seamlessly.

BOTTLE={quoted_bottle}
PREFIX={quoted_prefix}
EXE={quoted_exe}
{exe_args_decl}GAME_PATTERN={quoted_pattern}
LOG={quoted_log}

mkdir -p "$(dirname "$LOG")"
log() {{ echo "$(date '+%F %T') $*" >> "$LOG"; }}

# PIDs matching $1 inside this game's own prefix. bottles-cli is skipped because its
# command line contains the game's path and would look like the game itself.
prefix_pids() {{
    local pid
    for pid in $(pgrep -f -- "$1"); do
        tr '\\0' ' ' 2>/dev/null < "/proc/$pid/cmdline" | grep -qF 'bottles-cli' && continue
        tr '\\0' '\\n' 2>/dev/null < "/proc/$pid/environ" \\
            | grep -qxF -e "WINEPREFIX=$PREFIX" -e "WINEPREFIX=$PREFIX/" && echo "$pid"
    done
}}

game_running() {{ [ -n "$(prefix_pids "$GAME_PATTERN" 2>/dev/null)" ]; }}

{overlay_block}log "start ({game_title})"

{wineserver_reset_block}

cd "$(dirname "$EXE")" || exit 1
{cli_launch_line}
CLI_PID=$!

# Wait for the real game process to appear (up to ~2 minutes), then stay alive until it exits.
seen_game=0
for attempt in $(seq 1 60); do
    if game_running; then
        seen_game=1
        break
    fi
    # If bottles-cli exited and no game process appeared after 20s, stop waiting early
    if [ "$attempt" -gt 10 ] && ! kill -0 "$CLI_PID" 2>/dev/null; then
        break
    fi
    sleep 2
done

if [ "$seen_game" = 1 ]; then
    log "game process detected ($GAME_PATTERN)"
    # Require several misses in a row so a launcher-to-game handoff is not seen as an exit
    misses=0
    while [ "$misses" -lt 3 ]; do
        if game_running; then misses=0; else misses=$((misses + 1)); fi
        sleep 2
    done
    log "game process exited"
else
    log "waiting on direct bottles-cli PID ($CLI_PID)"
    wait "$CLI_PID" 2>/dev/null
fi
{launcher_cleanup_block}
wait "$CLI_PID" 2>/dev/null
log "done"
exit 0
"""
    script_path.write_text(script_content, encoding="utf-8")
    os.chmod(script_path, 0o755)
    return script_path
