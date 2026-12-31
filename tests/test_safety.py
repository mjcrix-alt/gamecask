"""Regression tests for failures that used to lose data or be reported as success."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from core.bottles import BottlesBackendInfo, BottlesError, BottlesManager
from core.config import ConfigManager
from core.controller import REAR_PADDLE_BINDINGS, SteamControllerConfigurator
from core.installer import InstallerError, RepackInstaller
from core.launch_wrapper import generate_steam_launch_wrapper
from core.models import InstalledGame, InstallRequest, LaunchPolicy, WrapperAnalysis
from core.pipeline import GamePipeline
from core.steam import ShortcutLaunchSpec, SteamAccount, SteamManager, compute_non_steam_appids


class SafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "bottles"
        self.root.mkdir()

    def manager(self) -> BottlesManager:
        bottles = BottlesManager()
        bottles._backend_cache = BottlesBackendInfo("native", ("/nonexistent/cli",), self.root, self.tmp)
        bottles.list_bottles = lambda **_k: {}  # type: ignore[method-assign]
        bottles.stop_bottle_wineserver = lambda *a: None  # type: ignore[method-assign]
        return bottles

    def config(self) -> ConfigManager:
        return ConfigManager(self.tmp / "cfg", self.tmp / "data", self.tmp / "state")

    def bottle(self, name: str) -> Path:
        path = self.root / name
        (path / "drive_c").mkdir(parents=True)
        (path / "bottle.yml").write_text("Name: x\n")
        return path

    # Steam files -------------------------------------------------------

    def test_unreadable_localconfig_is_left_alone(self) -> None:
        lc = self.tmp / "localconfig.vdf"
        for content in (b'"UserLocalConfigStore"\n{\n "friends" {', b'"UserLocalConfigStore"\n{\n "a" "\xff"\n}\n'):
            lc.write_bytes(content)
            result = SteamControllerConfigurator(self.tmp / "steam").assign_layout_to_shortcut(
                steam_user_id="1", app_name="Game", appid_32=5, localconfig_path=lc
            )
            self.assertEqual(lc.read_bytes(), content)
            self.assertIsNone(result.updated_localconfig)

    def test_controller_with_its_own_configset_gets_a_layout(self) -> None:
        ctrl = SteamControllerConfigurator(self.tmp / "steam")
        root = ctrl.controller_configs_root("1")
        (root / "older game").mkdir(parents=True)
        for serial in ("FXA123", "DSabc", "unknown"):
            (root / f"configset_{serial}.vdf").write_text('"controller_config"\n{\n}\n')
        (root / "older game" / "DSabc.vdf").write_text(
            '"controller_mappings"\n{\n\t"controller_type"\t\t"controller_ps5"\n}\n'
        )

        def assign() -> None:
            ctrl.assign_layout_to_shortcut(
                steam_user_id="1", app_name="New Game", appid_32=5, localconfig_path=self.tmp / "localconfig.vdf"
            )

        assign()
        steam_controller = root / "new game" / "FXA123.vdf"
        for path, kind in ((steam_controller, "controller_triton"), (root / "new game" / "DSabc.vdf", "controller_ps5")):
            text = path.read_text()
            self.assertIn(f'"controller_type"\t\t"{kind}"', text)
            for button, binding in REAR_PADDLE_BINDINGS.items():
                self.assertRegex(text, rf'"{button}"[^"]*"activators"[^"]*"Full_Press"[^"]*"bindings"[^"]*"binding"\s+"{binding}, , "')
        self.assertFalse((root / "new game" / "unknown.vdf").exists())

        steam_controller.write_text("changed by the user")
        assign()
        self.assertEqual(steam_controller.read_text(), "changed by the user")

    def test_shortcut_does_not_start_in_the_games_folder(self) -> None:
        # Steam would read a steam_appid.txt there and track the game as that app instead
        bottle = self.bottle("G")
        exe = bottle / "drive_c" / "Games" / "My Game" / "game.exe"
        exe.parent.mkdir(parents=True)
        (exe.parent / "steam_appid.txt").write_text("480")
        backend = BottlesBackendInfo("native", ("/usr/bin/bottles-cli",), self.root, self.tmp)
        steam = SteamManager()
        for policy in LaunchPolicy:
            with mock.patch("core.steam.shutil.which", return_value="/usr/bin/umu-run"):
                spec = steam.build_shortcut_launch_spec(
                    app_name="G", bottle_name="G", bottle_path=bottle, game_exe=exe, backend=backend,
                    launch_policy=policy, steam_dir=self.tmp,
                )
            self.assertEqual(spec.start_dir, f'"{bottle}/"')
            self.assertEqual(
                spec.launch_options.startswith(f"env -C '{exe.parent}' "), policy == LaunchPolicy.UMU_PROTON
            )

    def test_old_shortcuts_are_moved_out_of_the_games_folder(self) -> None:
        account = SteamAccount("1", "", self.tmp / "userdata")
        steam = SteamManager()
        games = []
        for name, options in (("Cli", "run -b x"), ("Umu", "WINEPREFIX=x %command%"), ("Custom", ""), ("Other", "")):
            exe = self.root / name / "drive_c" / "game.exe"
            start = "/my/own/" if name == "Custom" else f"{exe.parent}/"
            spec = ShortcutLaunchSpec(name, f'"{start}"', options, *compute_non_steam_appids(name, name))
            steam.upsert_non_steam_shortcut(account=account, app_name=name, launch_spec=spec)
            if name != "Other":  # Not GameCask's
                games.append(InstalledGame(
                    title=name, bottle_path=str(self.root / name), exe_path=str(exe), appid_32=spec.appid_32
                ))
        before = {s["AppName"]: s for s in steam.load_shortcuts(account.shortcuts_vdf_path).values()}
        self.assertTrue(steam.fix_start_dirs(account, games))
        after = {s["AppName"]: s for s in steam.load_shortcuts(account.shortcuts_vdf_path).values()}
        for name in ("Cli", "Umu"):
            self.assertEqual(after[name]["StartDir"], f'"{self.root / name}/"')
            self.assertEqual(after[name]["appid"], before[name]["appid"])
        self.assertEqual(after["Cli"]["LaunchOptions"], "run -b x")
        self.assertEqual(after["Umu"]["LaunchOptions"], f"env -C {self.root}/Umu/drive_c WINEPREFIX=x %command%")
        self.assertEqual((after["Custom"], after["Other"]), (before["Custom"], before["Other"]))
        self.assertFalse(steam.fix_start_dirs(account, games))

    def test_follow_up_shortcut_write_keeps_original_backup(self) -> None:
        account = SteamAccount("1", "", self.tmp / "userdata")

        def spec(name: str) -> ShortcutLaunchSpec:
            return ShortcutLaunchSpec(name, "", "", *compute_non_steam_appids(name, name))

        steam = SteamManager()
        steam.upsert_non_steam_shortcut(account=account, app_name="Old", launch_spec=spec("Old"))
        original = account.shortcuts_vdf_path.read_bytes()
        steam.upsert_non_steam_shortcut(account=account, app_name="New", launch_spec=spec("New"))
        steam.upsert_non_steam_shortcut(
            account=account, app_name="New", launch_spec=spec("New"), icon_path="i", backup=False
        )
        self.assertEqual((account.config_dir / "shortcuts.vdf.bak").read_bytes(), original)

    # GameCask's own files ----------------------------------------------

    def test_unreadable_library_is_kept(self) -> None:
        self.config().library_path.write_text('[{"title": "A"},')
        cfg = self.config()
        self.assertEqual(len(cfg.load_warnings), 1)
        cfg.upsert_game(InstalledGame(title="B"))
        copies = list(cfg.data_dir.glob("library.json.unreadable-*"))
        self.assertEqual([c.read_text() for c in copies], ['[{"title": "A"},'])
        self.assertEqual([g["title"] for g in json.loads(cfg.library_path.read_text())], ["B"])

    # Install -----------------------------------------------------------

    def unpack(self, bottle: Path) -> None:
        installer = RepackInstaller(self.manager())
        installer._run_and_monitor_unpack(
            cmd=["true"], env=dict(os.environ), cwd=self.tmp, bottle_path=bottle,
            target_dir=bottle / "drive_c" / "Games" / "G", estimated_bytes=0,
            baseline_bottle_bytes=0, stage_title="", mode_note="", on_progress=None,
        )
        installer._check_finished("inno", self.tmp, bottle, bottle / "drive_c" / "Games" / "G", 0)

    def test_incomplete_install_is_an_error_even_with_exit_code_zero(self) -> None:
        bottle = self.bottle("G")
        game = bottle / "drive_c" / "G"
        game.mkdir()
        (game / "data.bin").write_bytes(b"x" * 6 * 1024 * 1024)
        with self.assertRaises(InstallerError):
            self.unpack(bottle)
        (game / "unins000.dat").write_bytes(b"x")
        self.unpack(bottle)

    def test_existing_bottle_is_refused_and_survives_cancel(self) -> None:
        existing = self.bottle("My-Game")
        pipeline = GamePipeline(self.config())
        bottles = self.manager()
        bottles._cancelled = True
        req = InstallRequest("", "", "My Game", "My Game")
        with mock.patch.object(pipeline, "make_bottles_manager", return_value=bottles), \
             mock.patch.object(bottles, "create_gaming_bottle") as create:
            with self.assertRaisesRegex(InstallerError, "already exists"):
                pipeline.run_unpack_phase(req)
            create.assert_not_called()
        self.assertTrue(existing.is_dir())

    def test_cancel_deletes_only_the_new_bottle(self) -> None:
        setup = self.tmp / "repack" / "setup.exe"
        setup.parent.mkdir()
        setup.touch()
        other = self.bottle("My-Game__123")
        pipeline = GamePipeline(self.config())
        for makes_bottle in (False, True):
            bottles = self.manager()

            def create(*_a: object, **_k: object) -> None:
                if makes_bottle:
                    self.bottle("My-Game")
                bottles._cancelled = True
                raise BottlesError("cancelled")

            with mock.patch.object(pipeline, "make_bottles_manager", return_value=bottles), \
                 mock.patch.object(bottles, "create_gaming_bottle", side_effect=create):
                with self.assertRaises(BottlesError):
                    pipeline.run_unpack_phase(InstallRequest("", str(setup), "My Game", "My Game"))
            self.assertTrue(other.is_dir())
            self.assertFalse((self.root / "My-Game").exists())

    def test_run_args_are_quoted_only_for_older_bottles(self) -> None:
        cli = self.tmp / "bottles-cli"
        bottles = self.manager()
        bottles._backend_cache = BottlesBackendInfo("native", (str(cli),), self.root, self.tmp)
        cli.write_text("args = ' '.join(args)")
        self.assertFalse(bottles.cli_quotes_run_args())
        cli.write_text("from x import serialize_arguments")
        self.assertTrue(bottles.cli_quotes_run_args())

    # Uninstall ---------------------------------------------------------

    def test_failed_bottle_delete_keeps_game_in_library(self) -> None:
        cfg = self.config()
        game = InstalledGame(title="G", bottle_name="G", bottle_path=str(self.bottle("G")))
        cfg.upsert_game(game)
        pipeline = GamePipeline(cfg)
        bottles = self.manager()
        with mock.patch.object(pipeline, "make_bottles_manager", return_value=bottles), \
             mock.patch("core.bottles.shutil.rmtree", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                pipeline.uninstall_game(game)
        self.assertEqual(len(cfg.games), 1)

    def test_steam_cleanup_failure_is_reported(self) -> None:
        cfg = self.config()
        cfg.settings.auto_restart_steam = False
        path = self.bottle("G")
        game = InstalledGame(title="G", bottle_name="G", bottle_path=str(path))
        cfg.upsert_game(game)
        pipeline = GamePipeline(cfg)
        with mock.patch.object(pipeline, "make_bottles_manager", return_value=self.manager()), \
             mock.patch.object(pipeline, "make_steam_manager", side_effect=RuntimeError("no steam")), \
             mock.patch.object(Path, "home", return_value=self.tmp):
            with self.assertRaisesRegex(RuntimeError, "shortcut may remain"):
                pipeline.uninstall_game(game)
        self.assertFalse(path.exists())
        self.assertEqual(cfg.games, [])

    def test_interrupted_uninstall_can_be_finished(self) -> None:
        # A Bottle on another drive, half deleted: only a registry file Wine wrote late is left
        remains = self.tmp / "hdd" / "G"
        remains.mkdir(parents=True)
        (remains / "userlocalservice.reg").write_text("late")
        (self.root / "G").mkdir()
        (self.root / "G" / "placeholder.yml").write_text(f"Path: {remains}\n")
        with mock.patch.object(Path, "home", return_value=self.tmp):
            self.manager().delete_bottle("G", remains)
        self.assertFalse(remains.exists())
        self.assertFalse((self.root / "G").exists())

    def test_files_written_while_deleting_do_not_stop_it(self) -> None:
        bottle = self.bottle("G")
        real_rmtree = shutil.rmtree
        calls = []

        def flaky(path: object, *args: object, **kwargs: object) -> None:
            calls.append(path)
            if len(calls) == 1:
                raise OSError(39, "Directory not empty")
            real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch("core.bottles.shutil.rmtree", flaky), mock.patch("core.bottles.time.sleep"), \
             mock.patch.object(Path, "home", return_value=self.tmp):
            self.manager().delete_bottle("G", bottle)
        self.assertFalse(bottle.exists())

    def test_uninstall_refuses_while_the_game_runs(self) -> None:
        cfg = self.config()
        path = self.bottle("G")
        game = InstalledGame(title="G", bottle_name="G", bottle_path=str(path))
        cfg.upsert_game(game)
        proc = subprocess.Popen(["sleep", "20"], env={**os.environ, "WINEPREFIX": str(path)})
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        with self.assertRaisesRegex(RuntimeError, "in use by sleep"):
            GamePipeline(cfg).uninstall_game(game)
        self.assertTrue(path.is_dir())
        self.assertEqual(len(cfg.games), 1)

    def test_delete_bottle_removes_only_its_own_launchers(self) -> None:
        apps = self.tmp / ".local" / "share" / "applications"
        apps.mkdir(parents=True)
        cmd = "Exec=flatpak run --command=bottles-cli com.usebottles.bottles run -p \"Play\" -b {} -- %u\n"
        (apps / "mine.desktop").write_text("[Desktop Entry]\n" + cmd.format('"Control"'))
        (apps / "Control-2.desktop").write_text("[Desktop Entry]\n" + cmd.format('"Control 2"'))
        (apps / "org.foo.Control-Center.desktop").write_text("[Desktop Entry]\nExec=control-center\n")
        with mock.patch.object(Path, "home", return_value=self.tmp):
            self.manager().delete_bottle("Control", self.bottle("Control"))
        self.assertEqual(
            {p.name for p in apps.iterdir()}, {"Control-2.desktop", "org.foo.Control-Center.desktop"}
        )

    # Launch wrapper ----------------------------------------------------

    def test_wrapper_tracks_the_real_game_in_its_own_prefix(self) -> None:
        prefix = self.bottle("G")
        tag = f"gc{os.getpid()}"
        game_exe = prefix / f"{tag}Game.exe"
        launcher = f"{tag}Launcher.exe"
        ended = self.tmp / "ended"
        cli = self.tmp / "bottles-cli"
        # Like Bottles: the command line names the game before it starts, then exits early.
        cli.write_text(
            "#!/bin/bash\nsleep 3\nexport WINEPREFIX='%s'\n"
            "(exec -a '%s' sleep 30) &\n"
            "(bash -c 'exec -a \"$0\" sleep 5' '%s'; touch '%s') &\n" % (prefix, launcher, game_exe, ended)
        )
        cli.chmod(0o755)
        script = generate_steam_launch_wrapper(
            game_title="G", bottle_name="G", bottle_path=prefix, launch_exe=game_exe,
            analysis=WrapperAnalysis(
                True, "test", str(game_exe), str(game_exe),
                game_pattern=f"{tag}Game\\.exe", launcher_pattern=f"{tag}Launcher\\.exe",
            ),
            backend=BottlesBackendInfo("native", (str(cli),), self.root, self.tmp),
            scripts_dir=self.tmp / "bin", state_dir=self.tmp / "state",
        )
        other = subprocess.Popen(
            [launcher, "30"], executable="/usr/bin/sleep", env={**os.environ, "WINEPREFIX": f"{prefix}-2"}
        )
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        start = time.monotonic()
        subprocess.run([str(script)], check=True, timeout=60, stdout=subprocess.DEVNULL)
        log = (self.tmp / "state" / "g-steam-launch.log").read_text()
        self.assertTrue(ended.exists(), "wrapper exited while the game was still running\n" + log)
        self.assertIn("game process detected", log)
        self.assertIn("closing resident sub-launcher", log)
        self.assertLess(time.monotonic() - start, 30)
        self.assertIsNone(other.poll(), "another prefix's launcher was killed")


if __name__ == "__main__":
    unittest.main()
