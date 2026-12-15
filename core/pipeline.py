"""End-to-end orchestration pipeline for installing, reconfiguring, and uninstalling games."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from core.bottles import BottlesManager
from core.config import ConfigManager
from core.controller import SteamControllerConfigurator
from core.installer import (
    InstallerError,
    InstallProgress,
    RepackInstaller,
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
from core.steam import SteamManager
from core.steamgriddb import SteamGridDBClient, delete_grid_artwork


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

        try:
            if on_progress:
                on_progress(
                    InstallProgress(
                        stage_index=1,
                        total_stages=4,
                        stage_title="Creating Isolated Gaming Bottle",
                        detail=f"Initializing '{request.bottle_name}' via {bottles.get_backend().display_label}…",
                        fraction=0.06,
                        step_fraction=0.25,
                    )
                )

            dep_progress = {"step": 0.08}

            def _dep_status(msg: str) -> None:
                if not on_progress:
                    return
                low = msg.lower()
                if "generating bottle" in low:
                    dep_progress["step"] = 0.15
                elif "wine config" in low:
                    dep_progress["step"] = 0.25
                elif "windows version" in low or "cmd" in low or "font" in low:
                    dep_progress["step"] = max(dep_progress["step"], 0.38)
                elif "dxvk" in low:
                    dep_progress["step"] = max(dep_progress["step"], 0.50)
                elif "vkd3d" in low:
                    dep_progress["step"] = max(dep_progress["step"], 0.60)
                elif "installing dependency" in low:
                    dep_progress["step"] = min(0.92, max(dep_progress["step"] + 0.08, 0.68))
                elif "finalizing" in low:
                    dep_progress["step"] = 0.98

                step_val = dep_progress["step"]
                overall_val = 0.10 + (0.23 * step_val)
                on_progress(
                    InstallProgress(
                        stage_index=2,
                        total_stages=4,
                        stage_title="Installing Baseline Dependencies",
                        detail=msg,
                        fraction=overall_val,
                        step_fraction=step_val,
                    )
                )

            actual_bottle_name, bottle_path = bottles.create_gaming_bottle(
                request.bottle_name,
                dependencies=settings.baseline_dependencies,
                on_status=_dep_status,
            )

            if installer.is_cancelled or bottles.is_cancelled:
                raise InstallerError("Installation cancelled by user.")

            if on_progress:
                on_progress(
                    InstallProgress(
                        stage_index=3,
                        total_stages=4,
                        stage_title="Extracting Repack",
                        detail="Starting FitGirl setup.exe…",
                        fraction=0.35,
                        step_fraction=-1.0,
                    )
                )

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
            if installer.is_cancelled or bottles.is_cancelled:
                cleanup_name = actual_bottle_name or request.bottle_name
                cleanup_path = bottle_path or bottles.resolve_bottle_path(cleanup_name)
                try:
                    bottles.delete_bottle(cleanup_name, cleanup_path)
                except Exception:
                    pass
            raise
        finally:
            self._active_bottles = None
            self._active_installer = None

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

        if on_progress:
            on_progress(
                InstallProgress(
                    stage_index=4,
                    total_stages=4,
                    stage_title="Configuring Steam, Wrapper & Controller",
                    detail="Analyzing game executable architecture for Steam Input tracking…",
                    fraction=0.87,
                    step_fraction=0.15,
                )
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
            wrapper_path = generate_steam_launch_wrapper(
                game_title=request.game_title,
                bottle_name=bottle_name,
                bottle_path=bottle_path,
                launch_exe=launch_exe,
                analysis=analysis,
                backend=backend,
                strip_overlay_preload=request.strip_overlay_preload,
                state_dir=self.config.state_dir,
            )

        # 2. Close Steam gracefully if running so it doesn't overwrite shortcuts.vdf / localconfig.vdf
        was_steam_running = False
        if settings.auto_restart_steam and SteamManager.is_steam_running():
            if on_progress:
                on_progress(
                    InstallProgress(
                        stage_index=4,
                        total_stages=4,
                        stage_title="Closing Steam to Apply Shortcut",
                        detail="Shutting down Steam gracefully so shortcuts.vdf and controller configs save cleanly…",
                        fraction=0.90,
                        step_fraction=0.35,
                    )
                )
            was_steam_running = SteamManager.close_steam_gracefully()

        try:
            # Build shortcut spec & update Steam's binary `shortcuts.vdf` (creating `.bak` first)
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
            )

            # 3. Download SteamGridDB artwork if API key is configured
            vert_path = ""
            horiz_path = ""
            hero_path = ""
            logo_path = ""
            if request.download_artwork and settings.steamgriddb_api_key.strip():
                try:
                    sgdb = SteamGridDBClient(settings.steamgriddb_api_key)

                    def _art_status(msg: str) -> None:
                        if on_progress:
                            on_progress(
                                InstallProgress(
                                    stage_index=4,
                                    total_stages=4,
                                    stage_title="Downloading SteamGridDB Artwork",
                                    detail=msg,
                                    fraction=0.93,
                                    step_fraction=0.55,
                                )
                            )

                    bundle = sgdb.download_all_artwork(
                        cleaned_title=request.game_title,
                        appid_32=appid_32,
                        grid_dir=account.grid_dir,
                        on_status=_art_status,
                    )
                    vert_path = bundle.vertical_cover
                    horiz_path = bundle.horizontal_grid
                    hero_path = bundle.hero_banner
                    logo_path = bundle.game_logo

                    # Set shortcut icon if vertical cover or logo was downloaded
                    icon_file = logo_path or vert_path
                    if icon_file:
                        steam.upsert_non_steam_shortcut(
                            account=account,
                            app_name=request.game_title,
                            launch_spec=launch_spec,
                            icon_path=icon_file,
                        )
                except Exception:
                    # Artwork errors are non-fatal so an installation never fails on network blips
                    pass
            else:
                # Reuse already-present grid artwork if reconfiguring an existing game
                for suffix, attr in (
                    (f"{appid_32}p.png", "vert"),
                    (f"{appid_32}.png", "horiz"),
                    (f"{appid_32}_hero.png", "hero"),
                    (f"{appid_32}_logo.png", "logo"),
                ):
                    p = account.grid_dir / suffix
                    if p.is_file():
                        if attr == "vert":
                            vert_path = str(p)
                        elif attr == "horiz":
                            horiz_path = str(p)
                        elif attr == "hero":
                            hero_path = str(p)
                        elif attr == "logo":
                            logo_path = str(p)

            # 4. Generate & link Steam Input L4/L5/R4/R5 Gamepad layout
            controller_template_str = ""
            controller_autosave_str = ""
            if request.configure_controller and settings.apply_controller_layout:
                if on_progress:
                    on_progress(
                        InstallProgress(
                            stage_index=4,
                            total_stages=4,
                            stage_title="Configuring Steam Input Back Paddles",
                            detail="Mapping L4→A, L5→X, R4→B, R5→Y and linking to shortcut…",
                            fraction=0.96,
                            step_fraction=0.78,
                        )
                    )
                configurator = SteamControllerConfigurator(steam_dir)
                ctrl_res = configurator.assign_layout_to_shortcut(
                    steam_user_id=account.user_id,
                    app_name=request.game_title,
                    appid_32=appid_32,
                    localconfig_path=account.localconfig_vdf_path,
                )
                controller_template_str = str(ctrl_res.template_path)
                controller_autosave_str = str(ctrl_res.autosave_dir or "")
        finally:
            if was_steam_running:
                if on_progress:
                    on_progress(
                        InstallProgress(
                            stage_index=4,
                            total_stages=4,
                            stage_title="Restarting Steam",
                            detail="Relaunching Steam with new shortcut, artwork & controller layout…",
                            fraction=0.99,
                            step_fraction=0.92,
                        )
                    )
                SteamManager.relaunch_steam()

        # 5. Measure total Bottle prefix disk usage & persist in library
        disk_bytes = bottles.compute_directory_size(bottle_path)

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
            cover_vertical_path=vert_path,
            cover_horizontal_path=horiz_path,
            hero_path=hero_path,
            logo_path=logo_path,
            controller_template_path=controller_template_str,
            controller_autosave_dir=controller_autosave_str,
            disk_usage_bytes=disk_bytes,
        )
        if existing_game_id:
            record.id = existing_game_id

        self.config.upsert_game(record)

        if on_progress:
            on_progress(
                InstallProgress(
                    stage_index=4,
                    total_stages=4,
                    stage_title="Installation Complete",
                    detail=f"'{request.game_title}' is ready in Steam!",
                    fraction=1.0,
                    step_fraction=1.0,
                )
            )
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
    ) -> InstalledGame:
        """Update an existing installed game's executable, launch wrapper, controller, or artwork."""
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

    # ------------------------------------------------------------------
    # Clean Uninstall (Bottle + Shortcut + Grid Artwork + Wrapper + Controller)
    # ------------------------------------------------------------------

    def uninstall_game(self, game: InstalledGame) -> None:
        """Completely remove the game's Bottle, Steam shortcut, Grid artwork, wrapper script, and controller links."""
        # 1. Remove isolated Gaming Bottle & prefix directory
        try:
            bottles = self.make_bottles_manager()
            bottles.delete_bottle(game.bottle_name, game.bottle_path or None)
        except Exception:
            # If bottles-cli isn't available, still clean up the tracked bottle directory safely
            if game.bottle_path:
                bpath = Path(game.bottle_path)
                if bpath.is_dir() and (bpath / "bottle.yml").is_file():
                    import shutil
                    shutil.rmtree(bpath, ignore_errors=True)

        # 2. Remove generated wrapper script & launch log
        if game.wrapper_script_path:
            wpath = Path(game.wrapper_script_path)
            if wpath.is_file() and wpath.name.endswith("-steam-launch.sh"):
                wpath.unlink(missing_ok=True)

        # 3. Remove Steam shortcut, grid artwork, and controller mapping
        was_steam_running = False
        try:
            if self.config.settings.auto_restart_steam and SteamManager.is_steam_running():
                was_steam_running = SteamManager.close_steam_gracefully()

            steam = self.make_steam_manager()
            steam_dir = steam.detect_steam_dir()
            if game.steam_user_id:
                steam.configured_user_id = game.steam_user_id
            account = steam.resolve_account(steam_dir)

            steam.remove_non_steam_shortcut(
                account=account,
                appid_32=game.appid_32,
                app_name=game.title,
            )
            delete_grid_artwork(account.grid_dir, game.appid_32)

            configurator = SteamControllerConfigurator(steam_dir)
            configurator.remove_shortcut_layout(
                steam_user_id=account.user_id,
                app_name=game.title,
                appid_32=game.appid_32,
                localconfig_path=account.localconfig_vdf_path,
            )
        except Exception:
            pass
        finally:
            if was_steam_running:
                SteamManager.relaunch_steam()

        # 4. Remove from app library database
        self.config.remove_game(game.id)

    def refresh_disk_sizes(self) -> None:
        """Recalculate disk space used by all tracked Bottles."""
        changed = False
        for game in self.config.games:
            bpath = Path(game.bottle_path) if game.bottle_path else None
            if bpath and bpath.is_dir():
                new_size = BottlesManager.compute_directory_size(bpath)
                if new_size != game.disk_usage_bytes:
                    game.disk_usage_bytes = new_size
                    changed = True
        if changed:
            self.config.save_library()
