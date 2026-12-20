"""End-to-end orchestration pipeline for installing, reconfiguring, and uninstalling games."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import fields
import os
from pathlib import Path
import shutil
import signal
import time
from typing import Callable, Iterator

from core.bottles import BottlesError, BottlesManager, BottleUnavailableError
from core.config import ConfigManager
from core.controller import SteamControllerConfigurator
from core.importer import ImportCandidate, SkippedItem, find_importable, shortcut_field
from core.installer import (
    InstallerError,
    InstallProgress,
    RepackInstaller,
    find_finished_install_dirs,
    scan_game_executables,
)
from core.launch_wrapper import (
    analyze_wrapper_requirement,
    generate_steam_launch_wrapper,
)
from core.models import (
    ExeCandidate,
    InstalledGame,
    InstallRequest,
    LaunchPolicy,
)
from core.saves import copy_saves
from core.steam import SteamManager, replace_path_prefixes
from core.steamgriddb import ArtworkBundle, SteamGridDBClient, delete_grid_artwork, existing_artwork
from core.storage import Drive, StorageError, list_drives, move_bottle, processes_using
from core.vdf_compat import atomic_write_text, to_unsigned_uint32


ProgressCallback = Callable[[InstallProgress], None]


def _report(
    on_progress: ProgressCallback | None, stage: int, title: str, detail: str, fraction: float, step: float
) -> None:
    if on_progress:
        on_progress(InstallProgress(stage, 4, title, detail, fraction, step))


class _SetupProgress:
    """Turns Bottles' messages while it creates a Bottle into progress for stage 2."""

    # (text in the message, progress); later steps never move the bar back
    STEPS = (
        ("generating bottle", 0.15), ("wine config", 0.25), ("windows version", 0.38), ("cmd", 0.38),
        ("font", 0.38), ("dxvk", 0.50), ("vkd3d", 0.60), ("finalizing", 0.98),
    )

    def __init__(self, on_progress: ProgressCallback | None) -> None:
        self.on_progress = on_progress
        self.step = 0.08

    def __call__(self, message: str) -> None:
        low = message.lower()
        self.step = max([self.step, *(value for text, value in self.STEPS if text in low)])
        if "installing" in low:
            self.step = min(0.92, max(self.step + 0.08, 0.68))
        _report(self.on_progress, 2, "Installing Baseline Dependencies", message, 0.10 + 0.23 * self.step, self.step)


class GamePipeline:
    """Coordinates Bottles, RepackInstaller, LaunchWrapper, Steam, SteamGridDB, and Controller setup."""

    def __init__(self, config: ConfigManager) -> None:
        self.config = config
        self._active_installer: RepackInstaller | None = None
        self._active_bottles: BottlesManager | None = None

    def make_bottles_manager(self) -> BottlesManager:
        return BottlesManager(preferred_backend=self.config.settings.bottles_backend)

    def make_steam_manager(self) -> SteamManager:
        return SteamManager(
            configured_steam_dir=self.config.settings.steam_dir,
            configured_user_id=self.config.settings.steam_user_id,
        )

    @contextmanager
    def _steam_closed(self, *, required: bool = False) -> Iterator[None]:
        """Keep Steam closed while its files are edited, then reopen it if it was running.

        With automatic restarts turned off Steam is left alone, unless `required`.
        """
        restart = False
        if SteamManager.is_steam_running():
            if self.config.settings.auto_restart_steam:
                SteamManager.close_steam_gracefully()
                restart = True
            elif required:
                raise StorageError("Steam must be closed for this. Close it and try again.")
        try:
            yield
        finally:
            if restart:
                SteamManager.relaunch_steam()

    def cancel_active_install(self) -> None:
        if self._active_bottles is not None:
            self._active_bottles.cancel_active()
        if self._active_installer is not None:
            self._active_installer.cancel()

    # ------------------------------------------------------------------
    # Phase 1: Bottle Creation, Dependencies, Unpacking & Exe Scan
    # ------------------------------------------------------------------

    def run_unpack_phase(
        self,
        request: InstallRequest,
        on_progress: Callable[[InstallProgress], None] | None = None,
    ) -> tuple[str, Path, Path, Path | None, list[ExeCandidate]]:
        """Execute Stages 1-3 (Bottle creation, baseline dependencies, repack extraction, exe scan).

        Returns `(actual_bottle_name, bottle_path, install_dir, detected_exe, candidates)` so the
        UI can either finalize immediately or let the user override the detected `.exe`.
        """
        settings = self.config.settings
        bottles = self.make_bottles_manager()
        installer = RepackInstaller(bottles)
        self._active_bottles = bottles
        self._active_installer = installer

        actual_bottle_name: str | None = None
        bottle_path: Path | None = None
        folders_before: set[Path] | None = None

        try:
            _report(
                on_progress, 1, "Creating Isolated Gaming Bottle",
                f"Initializing '{request.bottle_name}' via {bottles.get_backend().display_label}…", 0.06, 0.25,
            )

            if bottles.bottle_exists(request.bottle_name):
                raise InstallerError(
                    f"A Bottle named '{request.bottle_name}' already exists. "
                    "Choose a different Bottle name, or delete the old one first."
                )
            bottles_root = bottles.get_backend().bottles_root
            folders_before = set(bottles_root.iterdir()) if bottles_root.is_dir() else set()

            on_status = _SetupProgress(on_progress)
            actual_bottle_name, bottle_path = bottles.create_gaming_bottle(
                request.bottle_name,
                dependencies=settings.baseline_dependencies,
                on_status=on_status,
            )

            if installer.is_cancelled or bottles.is_cancelled:
                raise InstallerError("Installation cancelled by user.")

            if request.drive_root:
                bottle_path = self._place_new_bottle(
                    bottles, actual_bottle_name, bottle_path, request.drive_root,
                    is_cancelled=lambda: installer.is_cancelled, on_status=on_status,
                )

            _report(on_progress, 3, "Extracting Repack", "Starting setup.exe…", 0.35, -1.0)
            install_dir = installer.run_repack_setup(
                request=request,
                bottle_name=actual_bottle_name,
                bottle_path=bottle_path,
                virtual_desktop_res=settings.virtual_desktop_res,
                block_quicksfv=settings.block_quicksfv_headless,
                on_progress=on_progress,
            )

            best_exe, candidates = scan_game_executables(
                bottle_path=bottle_path,
                preferred_game_dir=install_dir,
                game_title=request.game_title,
            )
            if best_exe and not install_dir.exists():
                install_dir = best_exe.parent

            return actual_bottle_name, bottle_path, install_dir, best_exe, candidates
        except Exception:
            if folders_before is not None and (installer.is_cancelled or bottles.is_cancelled):
                name = actual_bottle_name or request.bottle_name
                path = bottle_path or bottles.resolve_bottle_path(name)
                # Only ever clean up a Bottle that this install created
                if path not in folders_before:
                    self._discard_new_bottle(bottles, name, path)
            raise
        finally:
            self._active_bottles = None
            self._active_installer = None

    @staticmethod
    def _discard_new_bottle(bottles: BottlesManager, name: str, path: Path) -> None:
        """Delete a cancelled install's Bottle. Programs still writing to it are stopped, as they
        could make deleting fail or put files back.
        """
        gone = 0
        for _ in range(20):
            for pid, _program in processes_using([path, path.resolve()]):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if os.path.lexists(path):
                gone = 0
                try:
                    bottles.delete_bottle(name, path)
                except (OSError, BottlesError):
                    pass
            else:
                gone += 1
                if gone == 3:
                    return
            time.sleep(0.5)

    # ------------------------------------------------------------------
    # Phase 2: Steam Shortcut, Keep-Alive Wrapper, Artwork & Controller
    # ------------------------------------------------------------------

    def finalize_steam_integration(
        self,
        *,
        request: InstallRequest,
        bottle_name: str,
        bottle_path: Path,
        install_dir: Path,
        selected_exe: Path,
        candidates: list[ExeCandidate],
        existing_game_id: str | None = None,
        replaces_appid: int = 0,
        on_progress: Callable[[InstallProgress], None] | None = None,
    ) -> InstalledGame:
        """Execute Stage 4: generate wrapper script if needed, update `shortcuts.vdf`,
        download SteamGridDB artwork, link L4/L5/R4/R5 controller layout, and save record.
        """
        settings = self.config.settings
        bottles = self.make_bottles_manager()
        backend = bottles.get_backend()
        steam = self.make_steam_manager()
        steam_dir = steam.detect_steam_dir()
        account = steam.resolve_account(steam_dir)

        def report(title: str, detail: str, fraction: float, step: float) -> None:
            _report(on_progress, 4, title, detail, fraction, step)

        report(
            "Configuring Steam, Wrapper & Controller",
            "Analyzing game executable architecture for Steam Input tracking…", 0.87, 0.15,
        )

        # 1. Analyze whether the Steam process-tracking + fresh wineserver wrapper is needed
        analysis = analyze_wrapper_requirement(
            install_dir=install_dir,
            primary_exe=selected_exe,
            candidates=candidates,
            launch_policy=request.launch_policy,
        )

        wrapper_path: Path | None = None
        launch_exe = Path(analysis.launch_exe) if analysis.needs_wrapper else selected_exe
        if analysis.needs_wrapper:
            neighbours = self._other_games(
                InstalledGame(id=existing_game_id or "", bottle_path=str(bottle_path), exe_path=str(selected_exe))
            )
            wrapper_path = generate_steam_launch_wrapper(
                other_game_folders=list(neighbours.values()),
                game_title=request.game_title,
                bottle_name=bottle_name,
                bottle_path=bottle_path,
                launch_exe=launch_exe,
                analysis=analysis,
                backend=backend,
                strip_overlay_preload=request.strip_overlay_preload,
                state_dir=self.config.state_dir,
            )

        # 2. Update Steam while it is closed, so it cannot overwrite the changes
        report("Updating Steam", "Closing Steam if it is open…", 0.90, 0.35)
        art = ArtworkBundle()
        controller_template = ""
        with self._steam_closed():
            launch_spec = steam.build_shortcut_launch_spec(
                app_name=request.game_title,
                bottle_name=bottle_name,
                bottle_path=bottle_path,
                game_exe=selected_exe,
                backend=backend,
                launch_policy=request.launch_policy,
                wrapper_script_path=wrapper_path,
                steam_dir=steam_dir,
            )
            appid_32, appid_64, _ = steam.upsert_non_steam_shortcut(
                account=account,
                app_name=request.game_title,
                launch_spec=launch_spec,
                replaces_appid=replaces_appid,
            )

            # 3. Artwork. Failing to download it must not fail an install.
            if request.download_artwork and settings.steamgriddb_api_key.strip():
                try:
                    art = SteamGridDBClient(settings.steamgriddb_api_key).download_all_artwork(
                        cleaned_title=request.game_title,
                        appid_32=appid_32,
                        grid_dir=account.grid_dir,
                        on_status=lambda msg: report("Downloading SteamGridDB Artwork", msg, 0.93, 0.55),
                    )
                except Exception:
                    pass
            existing = existing_artwork(account.grid_dir, appid_32)
            for field in fields(art):
                setattr(art, field.name, getattr(art, field.name) or getattr(existing, field.name))
            if icon := art.game_logo or art.vertical_cover:
                steam.upsert_non_steam_shortcut(
                    account=account,
                    app_name=request.game_title,
                    launch_spec=launch_spec,
                    icon_path=icon,
                    backup=False,
                )

            # 4. Generate & link Steam Input L4/L5/R4/R5 Gamepad layout
            if request.configure_controller and settings.apply_controller_layout:
                report(
                    "Configuring Steam Input Back Paddles",
                    "Mapping L4→A, L5→X, R4→B, R5→Y and linking to shortcut…", 0.96, 0.78,
                )
                result = SteamControllerConfigurator(steam_dir).assign_layout_to_shortcut(
                    steam_user_id=account.user_id,
                    app_name=request.game_title,
                    appid_32=appid_32,
                    localconfig_path=account.localconfig_vdf_path,
                )
                controller_template = str(result.template_path)

        # 5. Save the game, with its size, in the library
        record = InstalledGame(
            title=request.game_title,
            bottle_name=bottle_name,
            bottle_path=str(bottle_path),
            install_dir=str(install_dir),
            exe_path=str(selected_exe),
            shortcut_exe=launch_spec.exe,
            wrapper_script_path=str(wrapper_path) if wrapper_path else "",
            wrapper_applied=bool(wrapper_path),
            wrapper_reason=analysis.reason,
            strip_overlay_preload=request.strip_overlay_preload,
            launch_policy=request.launch_policy.value,
            appid_32=appid_32,
            appid_64=appid_64,
            steam_user_id=account.user_id,
            cover_vertical_path=art.vertical_cover,
            cover_horizontal_path=art.horizontal_grid,
            hero_path=art.hero_banner,
            logo_path=art.game_logo,
            controller_template_path=controller_template,
        )
        record.disk_usage_bytes = self.game_size(record)
        if existing_game_id:
            record.id = existing_game_id

        self.config.upsert_game(record)

        report("Installation Complete", f"'{request.game_title}' is ready in Steam!", 1.0, 1.0)
        return record

    # ------------------------------------------------------------------
    # Reconfigure / Override Exe / Refresh Artwork on Existing Game
    # ------------------------------------------------------------------

    def reconfigure_game(
        self,
        game: InstalledGame,
        *,
        new_exe_path: Path | None = None,
        launch_policy: LaunchPolicy | None = None,
        strip_overlay_preload: bool | None = None,
        refresh_artwork: bool = False,
        replace_own_shortcut: bool = False,
    ) -> InstalledGame:
        """Update an existing installed game's executable, launch wrapper, controller, or artwork.

        A game with the user's own Steam shortcut only gets new artwork, unless
        `replace_own_shortcut` is set. Then its saves are copied to the Bottle first.
        """
        if game.uses_own_shortcut:
            if not replace_own_shortcut:
                if refresh_artwork:
                    self._refresh_artwork(game)
                return game
            self._bring_saves(game)

        bottle_path = Path(game.bottle_path)
        install_dir = Path(game.install_dir) if game.install_dir else (bottle_path / "drive_c" / "Games")
        exe_path = new_exe_path or Path(game.exe_path)
        policy = launch_policy or LaunchPolicy(game.launch_policy or LaunchPolicy.AUTO_WRAPPER.value)
        strip_overlay = (
            game.strip_overlay_preload if strip_overlay_preload is None else strip_overlay_preload
        )

        # If changing launch method changes the deterministic AppID, clean old shortcut/artwork first
        steam = self.make_steam_manager()
        steam_dir = steam.detect_steam_dir()
        account = steam.resolve_account(steam_dir)

        _, candidates = scan_game_executables(
            bottle_path=bottle_path,
            preferred_game_dir=install_dir if install_dir.is_dir() else None,
            game_title=game.title,
        )

        # In a shared Bottle the scan can also return another game's programs
        candidates = [c for c in candidates if Path(c.path).is_relative_to(install_dir)]

        old_appid = game.appid_32
        old_wrapper = Path(game.wrapper_script_path) if game.wrapper_script_path else None

        req = InstallRequest(
            repack_dir="",
            setup_exe="",
            game_title=game.title,
            bottle_name=game.bottle_name,
            launch_policy=policy,
            download_artwork=refresh_artwork,
            configure_controller=True,
            strip_overlay_preload=strip_overlay,
        )
        updated = self.finalize_steam_integration(
            request=req,
            bottle_name=game.bottle_name,
            bottle_path=bottle_path,
            install_dir=install_dir,
            selected_exe=exe_path,
            candidates=candidates,
            existing_game_id=game.id,
            replaces_appid=game.appid_32,
        )

        # Clean up stale wrapper or artwork if AppID changed
        if old_wrapper and old_wrapper.is_file() and str(old_wrapper) != updated.wrapper_script_path:
            old_wrapper.unlink(missing_ok=True)
        if old_appid and old_appid != updated.appid_32 and not refresh_artwork:
            # Rename existing grid files to the new AppID so cover art persists seamlessly
            for old_name, new_name, attr in (
                (f"{old_appid}p.png", f"{updated.appid_32}p.png", "cover_vertical_path"),
                (f"{old_appid}.png", f"{updated.appid_32}.png", "cover_horizontal_path"),
                (f"{old_appid}_hero.png", f"{updated.appid_32}_hero.png", "hero_path"),
                (f"{old_appid}_logo.png", f"{updated.appid_32}_logo.png", "logo_path"),
            ):
                src = account.grid_dir / old_name
                dst = account.grid_dir / new_name
                if src.is_file() and not dst.is_file():
                    src.replace(dst)
                    setattr(updated, attr, str(dst))
            self.config.upsert_game(updated)

        return updated

    def _refresh_artwork(self, game: InstalledGame) -> None:
        """Download artwork for a game without changing its Steam shortcut."""
        key = self.config.settings.steamgriddb_api_key.strip()
        if not key:
            raise RuntimeError("Add a SteamGridDB API key in Preferences to download artwork.")
        steam = self.make_steam_manager()
        steam.configured_user_id = game.steam_user_id or steam.configured_user_id
        account = steam.resolve_account(steam.detect_steam_dir())
        bundle = SteamGridDBClient(key).download_all_artwork(
            cleaned_title=game.title, appid_32=game.appid_32, grid_dir=account.grid_dir
        )
        game.cover_vertical_path = bundle.vertical_cover or game.cover_vertical_path
        game.cover_horizontal_path = bundle.horizontal_grid or game.cover_horizontal_path
        game.hero_path = bundle.hero_banner or game.hero_path
        game.logo_path = bundle.game_logo or game.logo_path
        self.config.upsert_game(game)

    def _bring_saves(self, game: InstalledGame) -> int:
        """Copy saves from the folder Steam made for the user's shortcut. Steam's copy stays."""
        steam_dir = self.make_steam_manager().detect_steam_dir()
        prefix = steam_dir / "steamapps" / "compatdata" / str(game.appid_32) / "pfx"
        bottle = Path(game.bottle_path)
        if processes_using([prefix, prefix.resolve(), bottle, bottle.resolve()]):
            raise RuntimeError(f"Close '{game.title}' and anything else in its Bottle first.")
        backup = self.config.data_dir / "save-backups" / f"{game.appid_32}-{time.strftime('%Y%m%d-%H%M%S')}"
        return copy_saves(prefix, bottle, backup, shared_bottle=bool(self.other_games_in_bottle(game)))

    # ------------------------------------------------------------------
    # Clean Uninstall (Bottle + Shortcut + Grid Artwork + Wrapper + Controller)
    # ------------------------------------------------------------------

    def uninstall_game(self, game: InstalledGame) -> None:
        """Remove the game's Bottle, Steam shortcut, Grid artwork, wrapper script, and controller links.

        If the Bottle cannot be deleted, this raises and the game stays in the library so the
        user can retry. A Steam cleanup failure is raised after everything else is done.
        """
        # 1. Remove isolated Gaming Bottle & prefix directory
        try:
            bottles = self.make_bottles_manager()
            if self.other_games_in_bottle(game):
                self._delete_one_game(game)
            else:
                bottles.delete_bottle(game.bottle_name, game.bottle_path or None)
        except BottleUnavailableError:
            raise
        except BottlesError:
            # If bottles-cli isn't available, still clean up the tracked bottle directory safely
            bpath = Path(game.bottle_path) if game.bottle_path else None
            if bpath is not None and bpath.exists():
                if not (bpath / "bottle.yml").is_file():
                    raise
                shutil.rmtree(bpath)

        # 2. Remove generated wrapper script & launch log
        if game.wrapper_script_path:
            wpath = Path(game.wrapper_script_path)
            if wpath.is_file() and wpath.name.endswith("-steam-launch.sh"):
                wpath.unlink(missing_ok=True)

        # 3. Remove Steam shortcut, grid artwork, and controller mapping
        steam_error: Exception | None = None
        try:
            steam = self.make_steam_manager()
            steam.configured_user_id = game.steam_user_id or steam.configured_user_id
            steam_dir = steam.detect_steam_dir()
            account = steam.resolve_account(steam_dir)
            with self._steam_closed():
                steam.remove_non_steam_shortcut(
                    account=account, appid_32=game.appid_32, app_name=game.title
                )
                delete_grid_artwork(account.grid_dir, game.appid_32)
                SteamControllerConfigurator(steam_dir).remove_shortcut_layout(
                    steam_user_id=account.user_id,
                    app_name=game.title,
                    appid_32=game.appid_32,
                    localconfig_path=account.localconfig_vdf_path,
                )
        except Exception as exc:
            steam_error = exc

        # 4. Remove from app library database
        self.config.remove_game(game.id)
        if steam_error is not None:
            raise RuntimeError(
                f"'{game.title}' was deleted, but its Steam shortcut may remain: {steam_error}"
            ) from steam_error

    @staticmethod
    def _install_folder(game: InstalledGame) -> Path | None:
        exe = Path(game.exe_path)
        folders = find_finished_install_dirs(Path(game.bottle_path))
        return next((f for f in folders if exe.resolve().is_relative_to(f.resolve())), None)

    def other_games_in_bottle(self, game: InstalledGame) -> list[str]:
        """Names of other games sharing this game's Bottle, whether or not they are in the library."""
        return list(self._other_games(game))

    def _other_games(self, game: InstalledGame) -> dict[str, Path]:
        """Other games in the same Bottle, as `{name: folder}`."""
        if not game.bottle_path:
            return {}
        bottle = Path(game.bottle_path)
        own = self._install_folder(game)
        # One entry per folder, under its library title if GameCask manages it
        folders = [f for f in find_finished_install_dirs(bottle) if f != own]
        others = {f.name: f for f in folders}
        for other in self.config.games:
            if (
                other.id == game.id
                or other.exe_path == game.exe_path
                or not other.bottle_path
                or Path(other.bottle_path).resolve() != bottle.resolve()
            ):
                continue
            exe = Path(other.exe_path)
            folder = next((f for f in folders if exe.is_relative_to(f)), None)
            if folder is not None:
                others.pop(folder.name, None)
            others[other.title] = folder or exe.parent
        return others

    def _delete_one_game(self, game: InstalledGame) -> None:
        folder = self._install_folder(game)
        if folder is None:
            raise RuntimeError(
                f"The Bottle '{game.bottle_name}' holds other games, and the folder for "
                f"'{game.title}' could not be identified, so nothing was deleted."
            )
        shutil.rmtree(folder)

    def game_size(self, game: InstalledGame) -> int:
        """Space a game uses: its whole Bottle, or only its own folder if the Bottle is shared."""
        bottle_path = Path(game.bottle_path)
        folder = self._install_folder(game) if self.other_games_in_bottle(game) else None
        return BottlesManager.compute_directory_size(folder or bottle_path)

    # ------------------------------------------------------------------
    # Import Games Installed Before GameCask
    # ------------------------------------------------------------------

    def find_importable_games(self) -> tuple[list[ImportCandidate], list[SkippedItem]]:
        bottles = self.make_bottles_manager()
        root = bottles.get_backend().bottles_root
        paths = {
            name: root / (data.get("Path") or name.replace(" ", "-"))
            for name, data in bottles.list_bottles(required=True).items()
        }
        # Bottles hides ones it cannot open, so look for those separately
        blocked: list[SkippedItem] = []
        known = {p.resolve() for p in paths.values()}
        for entry in root.iterdir() if root.is_dir() else ():
            target = entry.resolve()
            placeholder = entry / "placeholder.yml"
            if placeholder.is_file():
                target = Path(placeholder.read_text(encoding="utf-8").partition("Path:")[2].strip().strip("'\""))
            if target.resolve() in known:
                continue
            if not target.exists():
                paths[entry.name] = target
            elif (target / "bottle.yml").is_file():
                blocked.append(SkippedItem(entry.name, f"Bottles does not have access to {target}"))
        steam = self.make_steam_manager()
        account = steam.resolve_account(steam.detect_steam_dir())
        shortcuts = list(steam.load_shortcuts(account.shortcuts_vdf_path).values())
        found, skipped = find_importable(paths, shortcuts, self.config.games)
        return found, skipped + blocked

    def import_games(
        self,
        candidates: list[ImportCandidate],
        on_status: Callable[[str], None] | None = None,
        *,
        replace_own_shortcuts: bool = False,
    ) -> tuple[int, list[str]]:
        """Add games to the library. Existing Steam shortcuts are used as they are; games
        without one get a GameCask shortcut. Returns how many were added, and any errors.

        With `replace_own_shortcuts`, games with their own shortcut are switched to start
        through Bottles, and their saves are copied there.
        """
        steam = self.make_steam_manager()
        account = steam.resolve_account(steam.detect_steam_dir())
        added = 0
        errors: list[str] = []
        needs_shortcut = replace_own_shortcuts or any(c.shortcut is None for c in candidates)
        # Close Steam once for the whole batch instead of once per game
        with self._steam_closed() if needs_shortcut else nullcontext():
            for cand in candidates:
                if on_status:
                    on_status(f"Importing {cand.title}…")
                try:
                    if cand.shortcut is None:
                        self._import_with_new_shortcut(cand)
                    else:
                        record = self._import_with_own_shortcut(cand, account)
                    added += 1
                    if cand.shortcut is not None and replace_own_shortcuts and record.uses_own_shortcut:
                        try:
                            self.reconfigure_game(record, replace_own_shortcut=True)
                        except Exception as exc:
                            errors.append(f"{cand.title} was imported, but could not be switched to Bottles: {exc}")
                except Exception as exc:
                    errors.append(f"{cand.title}: {exc}")
        return added, errors

    def _import_with_new_shortcut(self, cand: ImportCandidate) -> None:
        _, exes = scan_game_executables(cand.bottle_path, cand.install_dir, cand.title)
        record = self.finalize_steam_integration(
            request=InstallRequest(
                "", "", cand.title, cand.bottle_name,
                launch_policy=LaunchPolicy(self.config.settings.launch_policy),
            ),
            bottle_name=cand.bottle_name,
            bottle_path=cand.bottle_path,
            install_dir=cand.install_dir,
            selected_exe=cand.exe_path,
            candidates=[c for c in exes if Path(c.path).is_relative_to(cand.install_dir)],
        )
        record.disk_usage_bytes = self.game_size(record)
        self.config.upsert_game(record)

    def _import_with_own_shortcut(self, cand: ImportCandidate, account) -> InstalledGame:
        shortcut = cand.shortcut or {}
        appid = to_unsigned_uint32(int(shortcut.get("appid", 0)))
        if not appid:
            raise RuntimeError("its Steam shortcut has no AppID yet. Restart Steam and try again")

        art = existing_artwork(account.grid_dir, appid)
        exe = shortcut_field(shortcut, "Exe")
        script = exe.strip('"')
        wrapped = script.endswith("-steam-launch.sh")
        record = InstalledGame(
            title=cand.title,
            bottle_name=cand.bottle_name,
            bottle_path=str(cand.bottle_path),
            install_dir=str(cand.install_dir),
            exe_path=str(cand.exe_path),
            shortcut_exe=exe,
            wrapper_script_path=script if wrapped else "",
            wrapper_applied=wrapped,
            appid_32=appid,
            appid_64=(appid << 32) | 0x02000000,
            steam_user_id=account.user_id,
            cover_vertical_path=art.vertical_cover,
            cover_horizontal_path=art.horizontal_grid,
            hero_path=art.hero_banner,
            logo_path=art.game_logo,
            uses_own_shortcut=not wrapped,
        )
        record.disk_usage_bytes = self.game_size(record)
        self.config.upsert_game(record)
        return record

    # ------------------------------------------------------------------
    # Storage: Choosing & Changing a Game's Drive
    # ------------------------------------------------------------------

    def list_drives(self) -> list[Drive]:
        return list_drives(self.make_bottles_manager().get_backend().bottles_root)

    def _place_new_bottle(
        self,
        bottles: BottlesManager,
        name: str,
        path: Path,
        drive_root: str,
        *,
        is_cancelled: Callable[[], bool],
        on_status: Callable[[str], None],
    ) -> Path:
        """Move a just-created Bottle to the chosen drive before the game is unpacked into it."""
        drive = next((d for d in self.list_drives() if d.key == drive_root), None)
        if drive is None:
            raise StorageError(f"The drive at {drive_root} is no longer available.")
        on_status(f"Finalizing on {drive.label}…")
        moved = move_bottle(bottles, name, path, drive, is_cancelled=is_cancelled)
        moved.delete_original()
        return moved.bottle_path

    def move_game(
        self,
        game: InstalledGame,
        drive: Drive,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> str:
        """Move a game's Bottle, and every game in it, to `drive`. Returns a warning or ""."""
        bottles = self.make_bottles_manager()
        steam = self.make_steam_manager()
        accounts = steam.list_accounts(steam.detect_steam_dir())
        old_path = Path(game.bottle_path)
        moved = move_bottle(
            bottles, game.bottle_name, old_path, drive,
            on_progress=on_progress, is_cancelled=is_cancelled,
        )
        paths = {str(old): str(moved.bottle_path) for old in moved.old_paths}
        try:
            outdated = [a for a in accounts if paths and steam.replace_paths(a, paths, dry_run=True)]
            with self._steam_closed(required=True) if outdated else nullcontext():
                for account in outdated:
                    steam.replace_paths(account, paths)
        except BaseException:
            moved.rollback()
            raise

        if paths:
            for other in [g for g in self.config.games if g.bottle_path == str(old_path)]:
                self._update_record_paths(other, paths)
            self.config.save_library()
        leftovers = moved.delete_original()
        if leftovers:
            return f"The game was moved, but some old files could not be deleted: {leftovers[0]}"
        return ""

    @staticmethod
    def _update_record_paths(game: InstalledGame, paths: dict[str, str]) -> None:
        for attr in ("bottle_path", "install_dir", "exe_path", "shortcut_exe"):
            setattr(game, attr, replace_path_prefixes(getattr(game, attr), paths))
        script = Path(game.wrapper_script_path) if game.wrapper_script_path else None
        if script and script.is_file():
            mode = script.stat().st_mode & 0o777
            atomic_write_text(script, replace_path_prefixes(script.read_text(encoding="utf-8"), paths))
            script.chmod(mode)

    def refresh_disk_sizes(self) -> None:
        """Recalculate disk space used by all tracked Bottles."""
        changed = False
        for game in self.config.games:
            bpath = Path(game.bottle_path) if game.bottle_path else None
            if bpath and bpath.is_dir():
                new_size = self.game_size(game)
                if new_size != game.disk_usage_bytes:
                    game.disk_usage_bytes = new_size
                    changed = True
        if changed:
            self.config.save_library()
