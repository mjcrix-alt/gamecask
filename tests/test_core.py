"""Unit and integration tests for GameCask."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from core.bottles import BottlesBackendInfo
from core.config import ConfigManager
from core.controller import (
    REAR_PADDLE_BINDINGS,
    TEMPLATE_FILENAME,
    SteamControllerConfigurator,
    build_gamepad_paddles_vdf,
)
from core.installer import (
    RepackInstaller,
    find_setup_exe,
    parse_windows_lnk,
    patch_cls_and_arc_ini,
    scan_game_executables,
)
from core.launch_wrapper import (
    analyze_wrapper_requirement,
    generate_steam_launch_wrapper,
)
from core.models import (
    InstalledGame,
    LaunchPolicy,
    clean_game_title,
    sanitize_bottle_name,
)
from core.steam import SteamAccount, SteamManager, compute_non_steam_appids
from core.steamgriddb import delete_grid_artwork
from core.vdf_compat import (
    binary_dumps,
    binary_loads,
    text_dumps,
    text_loads,
    to_unsigned_uint32,
)


class CoreLogicTests(unittest.TestCase):
    def test_clean_game_title_and_bottle_sanitization(self) -> None:
        cases = [
            ("Cyberpunk 2077 [Repack]", "Cyberpunk 2077"),
            ("Silent.Hill.2.v1.04.MULTi14-Group.Repack", "Silent Hill 2"),
            (
                "ELDEN RING (v1.12 + DLCs, MULTi14) [Repack, Selective Download - from 47.4 GB]",
                "ELDEN RING",
            ),
            ("God of War: Ragnarok - Group Repack", "God of War: Ragnarok"),
            ("Spider-Man Repack", "Spider-Man"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(clean_game_title(raw), expected)

        self.assertEqual(sanitize_bottle_name("God of War: Ragnarok"), "God of War Ragnarok")

    def test_binary_and_text_vdf_roundtrip_with_high_bit_appid(self) -> None:
        exe = '"/home/michael/.local/bin/sh2-steam-launch.sh"'
        app_name = "Silent Hill 2"
        appid_32, appid_64 = compute_non_steam_appids(exe, app_name)

        self.assertGreaterEqual(appid_32, 0x80000000)
        self.assertLessEqual(appid_32, 0xFFFFFFFF)
        self.assertEqual(appid_64 & 0xFFFFFFFF, 0x02000000)
        self.assertEqual(appid_64 >> 32, appid_32)

        payload = {
            "shortcuts": {
                "0": {
                    "appid": appid_32,
                    "AppName": app_name,
                    "Exe": exe,
                    "AllowOverlay": 1,
                    "tags": {"0": "GameCask", "1": "Bottles"},
                }
            }
        }
        raw = binary_dumps(payload)
        parsed = binary_loads(raw)
        roundtrip_appid = to_unsigned_uint32(parsed["shortcuts"]["0"]["appid"])
        self.assertEqual(roundtrip_appid, appid_32)
        self.assertEqual(parsed["shortcuts"]["0"]["AppName"], app_name)

        txt_obj = {"controller_config": {"silent hill 2": {"autosave": "1", "template": TEMPLATE_FILENAME}}}
        dumped_txt = text_dumps(txt_obj)
        reloaded_txt = text_loads(dumped_txt)
        self.assertEqual(
            reloaded_txt["controller_config"]["silent hill 2"]["template"],
            TEMPLATE_FILENAME,
        )

    def test_executable_scanner_filters_redists_and_detects_unreal_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bottle_path = Path(tmp) / "Silent-Hill-2"
            game_dir = bottle_path / "drive_c" / "Games" / "Silent Hill 2"
            shipping_dir = game_dir / "SHProto" / "Binaries" / "Win64"
            redist_dir = game_dir / "_Redist"
            engine_prereq = game_dir / "Engine" / "Extras" / "Redist" / "en-us"
            for d in (shipping_dir, redist_dir, engine_prereq):
                d.mkdir(parents=True)

            # Noise / redist / crash handler binaries that must be ignored
            (game_dir / "unins000.exe").write_bytes(b"x" * 1_500_000)
            (game_dir / "UnityCrashHandler64.exe").write_bytes(b"x" * 1_000_000)
            (redist_dir / "dxsetup.exe").write_bytes(b"x" * 5_000_000)
            (redist_dir / "VC_redist.x64.exe").write_bytes(b"x" * 24_000_000)
            (redist_dir / "QuickSFV.exe").write_bytes(b"x" * 800_000)
            (engine_prereq / "UEPrereqSetup_x64.exe").write_bytes(b"x" * 40_000_000)

            # Real game root bootstrapper + Unreal Win64 Shipping binary
            root_stub = game_dir / "SHProto.exe"
            shipping_exe = shipping_dir / "SHProto-Win64-Shipping.exe"
            root_stub.write_bytes(b"x" * 450_000)
            shipping_exe.write_bytes(b"x" * 90_000_000)

            best, candidates = scan_game_executables(
                bottle_path=bottle_path,
                preferred_game_dir=game_dir,
                game_title="Silent Hill 2",
            )
            self.assertIsNotNone(best)
            cand_names = {Path(c.path).name for c in candidates}
            self.assertEqual(cand_names, {"SHProto.exe", "SHProto-Win64-Shipping.exe"})

            # Verify automatic Steam Keep-Alive Wrapper analysis
            analysis = analyze_wrapper_requirement(
                install_dir=game_dir,
                primary_exe=best,
                candidates=candidates,
                launch_policy=LaunchPolicy.AUTO_WRAPPER,
            )
            self.assertTrue(analysis.needs_wrapper)
            self.assertTrue(analysis.has_unreal_shipping)
            self.assertEqual(Path(analysis.launch_exe), root_stub.resolve())
            self.assertIn("SHProto\\-Win64\\-Shipping", analysis.game_pattern)
            self.assertIn("SHProto\\.exe", analysis.game_pattern)

            # Generate bash wrapper script and validate bash syntax with `bash -n`
            backend = BottlesBackendInfo(
                kind="native",
                base_cmd=("/usr/bin/bottles-cli",),
                bottles_root=Path(tmp),
                data_root=Path(tmp),
                version="52.0",
            )
            scripts_dir = Path(tmp) / "bin"
            script_path = generate_steam_launch_wrapper(
                game_title="Silent Hill 2",
                bottle_name="Silent Hill 2",
                bottle_path=bottle_path,
                launch_exe=Path(analysis.launch_exe),
                analysis=analysis,
                backend=backend,
                strip_overlay_preload=True,
                scripts_dir=scripts_dir,
                state_dir=Path(tmp) / "state",
            )
            self.assertTrue(script_path.is_file())
            script_text = script_path.read_text(encoding="utf-8")
            self.assertIn("wineserver", script_text)
            self.assertIn("gameoverlayrenderer", script_text)
            syntax_check = subprocess.run(
                ["bash", "-n", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(syntax_check.returncode, 0, syntax_check.stderr)

    def test_steam_shortcuts_backup_upsert_controller_and_uninstall_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            steam_root = Path(tmp) / "Steam"
            userdata_user = steam_root / "userdata" / "123456789"
            (userdata_user / "config" / "grid").mkdir(parents=True)

            steam = SteamManager(
                configured_steam_dir=str(steam_root),
                configured_user_id="123456789",
            )
            account: SteamAccount = steam.resolve_account(steam_root)

            # Seed an initial shortcuts.vdf to verify `.bak` backup creation and preservation
            seed_data = {
                "shortcuts": {
                    "0": {
                        "appid": -123456,
                        "AppName": "Existing Game",
                        "Exe": '"/usr/bin/existing"',
                        "StartDir": '"/usr/bin/"',
                    }
                }
            }
            account.shortcuts_vdf_path.write_bytes(binary_dumps(seed_data))

            backend = BottlesBackendInfo(
                kind="native",
                base_cmd=("/usr/bin/bottles-cli",),
                bottles_root=Path(tmp) / "bottles",
                data_root=Path(tmp),
            )
            spec = steam.build_shortcut_launch_spec(
                app_name="Hollow Knight",
                bottle_name="Hollow Knight",
                bottle_path=Path(tmp) / "bottles" / "Hollow-Knight",
                game_exe=Path(tmp) / "bottles" / "Hollow-Knight" / "drive_c" / "Games" / "Hollow Knight" / "hollow_knight.exe",
                backend=backend,
                launch_policy=LaunchPolicy.BOTTLES_CLI,
                steam_dir=steam_root,
            )
            appid_32, appid_64, vdf_path = steam.upsert_non_steam_shortcut(
                account=account,
                app_name="Hollow Knight",
                launch_spec=spec,
            )
            self.assertTrue(vdf_path.with_name("shortcuts.vdf.bak").is_file())
            loaded = steam.load_shortcuts(vdf_path)
            self.assertEqual(len(loaded), 2)
            self.assertGreater(appid_64, appid_32)

            # Create dummy grid artwork files and test cleanup
            for fname in (
                f"{appid_32}p.png",
                f"{appid_32}.png",
                f"{appid_32}_hero.png",
                f"{appid_32}_logo.png",
            ):
                (account.grid_dir / fname).write_bytes(b"PNG")

            # Configure Steam Input L4/L5/R4/R5 back paddle layout
            ctrl = SteamControllerConfigurator(steam_root)
            res = ctrl.assign_layout_to_shortcut(
                steam_user_id=account.user_id,
                app_name="Hollow Knight",
                appid_32=appid_32,
                localconfig_path=account.localconfig_vdf_path,
            )
            self.assertTrue(res.template_path.is_file())
            vdf_content = res.template_path.read_text(encoding="utf-8")
            for btn_key, xinput_val in REAR_PADDLE_BINDINGS.items():
                self.assertIn(f'"{btn_key}"', vdf_content)
                self.assertIn(xinput_val, vdf_content)

            # Verify localconfig.vdf assignment
            lc_parsed = text_loads(account.localconfig_vdf_path.read_text(encoding="utf-8"))
            app_cfg = lc_parsed["UserLocalConfigStore"]["apps"][str(appid_32)]
            self.assertEqual(app_cfg["UseSteamControllerConfig"], "1")
            self.assertEqual(app_cfg["ControllerConfiguration"]["template"], TEMPLATE_FILENAME)

            # Remove shortcut, artwork, and controller assignment
            self.assertTrue(
                steam.remove_non_steam_shortcut(
                    account=account,
                    appid_32=appid_32,
                    app_name="Hollow Knight",
                )
            )
            removed_art = delete_grid_artwork(account.grid_dir, appid_32)
            self.assertEqual(len(removed_art), 4)
            ctrl.remove_shortcut_layout(
                steam_user_id=account.user_id,
                app_name="Hollow Knight",
                appid_32=appid_32,
                localconfig_path=account.localconfig_vdf_path,
            )
            after_shortcuts = steam.load_shortcuts(vdf_path)
            self.assertEqual(len(after_shortcuts), 1)

    def test_headless_inno_flags_and_config_manager(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repack_dir = Path(tmp) / "repack"
            repack_dir.mkdir()
            (repack_dir / "Setup.exe").write_bytes(b"MZ")
            self.assertIsNotNone(find_setup_exe(repack_dir))

            flags = RepackInstaller(None).build_headless_inno_flags(r"C:\Games\Test Game")  # type: ignore[arg-type]
            self.assertIn("/VERYSILENT", flags)
            self.assertIn("/SUPPRESSMSGBOXES", flags)
            self.assertIn("/NORESTART", flags)
            self.assertIn("/SP-", flags)
            self.assertIn(r"/DIR=C:\Games\Test Game", flags)
            self.assertTrue(any("!desktopicon" in f and "!directx" in f and "!vcredist" in f for f in flags))

            cfg = ConfigManager(
                config_dir=Path(tmp) / "cfg",
                data_dir=Path(tmp) / "data",
                state_dir=Path(tmp) / "state",
            )
            cfg.settings.steamgriddb_api_key = "test-secret"
            cfg.save_settings()
            self.assertEqual(cfg.settings_path.stat().st_mode & 0o777, 0o600)

            g = InstalledGame(title="Test Game", bottle_name="Test Game", appid_32=2500000000)
            cfg.upsert_game(g)
            self.assertEqual(len(cfg.games), 1)
            cfg.remove_game(g.id)
            self.assertEqual(len(cfg.games), 0)

    def test_cls_and_arc_ini_2gb_limiter_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            is_tmp = Path(tmp) / "is-RE3TEST.tmp"
            is_tmp.mkdir()
            cls_file = is_tmp / "CLS.ini"
            arc_file = is_tmp / "arc.ini"
            cls_file.write_text(
                "[Srep]\r\nMemory=60%-2048m\r\n\r\n"
                "[magic2l]\r\nMaxThreadsUsage=100%\r\nMaxMemoryUsage=75%-10m\r\nldmfMaxMemoryUsage=1024m\r\n",
                encoding="utf-8",
            )
            arc_file.write_text(
                "[External compressor:xt]\r\nunpackcmd = xtool.exe d:precomp:t100p - - <stdin> <stdout>\r\n"
                "[External compressor:pzlib]\r\nunpackcmd = pZLib d -t100p - -o - <stdin> <stdout>\r\n",
                encoding="utf-8",
            )

            patched = patch_cls_and_arc_ini(is_tmp)
            self.assertEqual(len(patched), 2)

            cls_after = cls_file.read_text(encoding="utf-8")
            self.assertIn("Memory=512m", cls_after)
            self.assertIn("MaxMemoryUsage=1024m", cls_after)
            self.assertIn("ldmfMaxMemoryUsage=512m", cls_after)
            self.assertIn("MaxThreadsUsage=50%", cls_after)
            self.assertNotIn("60%-2048m", cls_after)
            self.assertNotIn("75%-10m", cls_after)

            arc_after = arc_file.read_text(encoding="utf-8")
            self.assertIn("d:precomp:t50p", arc_after)
            self.assertIn("-t50p", arc_after)
            self.assertNotIn("t100p", arc_after)

            # Second pass should be idempotent (0 newly modified files)
            self.assertEqual(patch_cls_and_arc_ini(is_tmp), [])

    def test_gamepad_paddles_vdf_structure(self) -> None:
        vdf_str = build_gamepad_paddles_vdf()
        self.assertIn('"button_back_left_upper"', vdf_str)
        self.assertIn('"xinput_button A, , "', vdf_str)
        self.assertIn('"button_back_left"', vdf_str)
        self.assertIn('"xinput_button X, , "', vdf_str)
        self.assertIn('"button_back_right_upper"', vdf_str)
        self.assertIn('"xinput_button B, , "', vdf_str)
        self.assertIn('"button_back_right"', vdf_str)
        self.assertIn('"xinput_button Y, , "', vdf_str)

    def test_downloads_proxy_settings_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(
                config_dir=Path(tmp) / "cfg",
                data_dir=Path(tmp) / "data",
                state_dir=Path(tmp) / "state",
            )
            s = cfg.settings
            self.assertTrue(s.downloads_dir)
            self.assertFalse(s.proxy_enabled)
            self.assertEqual(s.proxy_port, 1080)

            s.downloads_dir = str(Path(tmp) / "dl")
            s.proxy_enabled = True
            s.proxy_host = "127.0.0.1"
            s.proxy_port = 9050
            s.proxy_username = "user"
            s.proxy_password = "secret"
            cfg.save_settings()

            cfg2 = ConfigManager(
                config_dir=Path(tmp) / "cfg",
                data_dir=Path(tmp) / "data",
                state_dir=Path(tmp) / "state",
            )
            s2 = cfg2.settings
            self.assertEqual(s2.downloads_dir, str(Path(tmp) / "dl"))
            self.assertTrue(s2.proxy_enabled)
            self.assertEqual(s2.proxy_host, "127.0.0.1")
            self.assertEqual(s2.proxy_port, 9050)
            self.assertEqual(s2.proxy_username, "user")
            self.assertEqual(s2.proxy_password, "secret")

    def test_bad_settings_values_are_normalized(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "old_unknown_setting": "ignored",
                        "proxy_port": "bad",
                        "proxy_host": 42,
                        "downloads_dir": "",
                        "proxy_enabled": "yes",
                    }
                ),
                encoding="utf-8",
            )
            cfg = ConfigManager(
                config_dir=cfg_dir,
                data_dir=Path(tmp) / "data",
                state_dir=Path(tmp) / "state",
            )
            s = cfg.settings
            self.assertEqual(s.proxy_port, 1080)
            self.assertEqual(s.proxy_host, "")
            self.assertTrue(s.downloads_dir)
            self.assertTrue(s.proxy_enabled)

    def test_lnk_shortcut_launch_args_discovered_and_propagated(self) -> None:
        import struct

        def make_lnk(win_target: str, arguments: str) -> bytes:
            flags = 0x02 | 0x20 | 0x80  # HasLinkInfo | HasArguments | IsUnicode
            header = bytearray(0x4C)
            struct.pack_into("<I", header, 0, 0x4C)
            struct.pack_into("<I", header, 0x14, flags)

            target_bytes = win_target.encode("cp1252") + b"\x00"
            suffix_bytes = b"\x00"
            # Minimal LinkInfo header (0x1C bytes) + 16-byte dummy VolumeID
            info_hdr = 0x1C
            vol_id = struct.pack("<IIII", 16, 0, 0, 0)
            lbp_off = info_hdr + len(vol_id)
            cps_off = lbp_off + len(target_bytes)
            info_body = vol_id + target_bytes + suffix_bytes
            info_size = info_hdr + len(info_body)
            link_info = (
                struct.pack("<IIIIIII", info_size, info_hdr, 0x01, info_hdr, lbp_off, 0, cps_off)
                + info_body
            )

            args_u = (arguments + "\x00").encode("utf-16-le")
            str_data = struct.pack("<H", len(arguments) + 1) + args_u
            return bytes(header) + link_info + str_data

        args = "-NoHomeDir -SeekFreeLoadingPCConsole -Subtitles 20 -OVERRIDELANGUAGE=INT"
        with tempfile.TemporaryDirectory() as tmp:
            bottle = Path(tmp) / "GameBottle"
            exe = bottle / "drive_c" / "Games" / "Space RPG" / "Game" / "Binaries" / "Win64" / "SpaceRPG.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ" + b"\x00" * (20 * 1024 * 1024))
            launcher = bottle / "drive_c" / "Games" / "Space RPG" / "Game" / "Launcher" / "SpaceRPGLauncher.exe"
            launcher.parent.mkdir(parents=True)
            launcher.write_bytes(b"MZ" + b"\x00" * (1024 * 1024))

            lnk = bottle / "drive_c" / "users" / "Public" / "Desktop" / "Space RPG.lnk"
            lnk.parent.mkdir(parents=True)
            lnk.write_bytes(
                make_lnk(r"C:\Games\Space RPG\Game\Binaries\Win64\SpaceRPG.exe", args)
            )

            self.assertEqual(
                parse_windows_lnk(lnk),
                (r"C:\Games\Space RPG\Game\Binaries\Win64\SpaceRPG.exe", args),
            )

            best, candidates = scan_game_executables(
                bottle, bottle / "drive_c" / "Games" / "Space RPG", "Space RPG"
            )
            self.assertEqual(best, exe)
            self.assertEqual(candidates[0].launch_args, args)

            analysis = analyze_wrapper_requirement(
                bottle / "drive_c" / "Games" / "Space RPG", exe, candidates
            )
            backend = BottlesBackendInfo(
                kind="native",
                base_cmd=("/usr/bin/bottles-cli",),
                data_root=Path(tmp) / "bottles-data",
                bottles_root=Path(tmp) / "bottles-data" / "bottles",
                version="52.0",
            )
            wrapper = generate_steam_launch_wrapper(
                game_title="Space RPG",
                bottle_name="Space RPG",
                bottle_path=bottle,
                launch_exe=exe,
                analysis=analysis,
                backend=backend,
                launch_args=args,
                scripts_dir=Path(tmp) / "bin",
                state_dir=Path(tmp) / "state",
            )
            content = wrapper.read_text(encoding="utf-8")
            self.assertIn("EXE_ARGS=(-NoHomeDir -SeekFreeLoadingPCConsole -Subtitles 20 -OVERRIDELANGUAGE=INT)", content)
            self.assertIn('-- "${EXE_ARGS[@]}" "$@"', content)
            self.assertEqual(subprocess.run(["bash", "-n", str(wrapper)]).returncode, 0)

            spec = SteamManager().build_shortcut_launch_spec(
                app_name="Space RPG",
                bottle_name="Space RPG",
                bottle_path=bottle,
                game_exe=exe,
                backend=backend,
                launch_policy=LaunchPolicy.BOTTLES_CLI,
                launch_args=args,
            )
            self.assertIn(f" -- {args}", spec.launch_options)


if __name__ == "__main__":
    unittest.main()
