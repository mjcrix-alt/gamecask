"""Installing from .msi packages, zip archives and games that need no installer, and importing them."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from core.config import ConfigManager
from core.importer import find_importable
from core.installer import (
    RepackInstaller,
    common_install_dir,
    find_installer,
    installer_kind,
    list_programs,
)
from core.models import InstalledGame
from core.pipeline import GamePipeline
from ui.install_dialog import resolve_repack_folder


def touch(path: Path, data: bytes = b"MZ") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class FindInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_each_kind_is_recognised(self) -> None:
        setup = touch(self.root / "a" / "setup.exe")
        msi = touch(self.root / "b" / "Game.msi", b"x" * 100)
        touch(self.root / "b" / "small.msi")
        touch(self.root / "c" / "bin" / "x64" / "Game.exe")
        archive = self.root / "d" / "game.zip"
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("Game/Game.exe", "MZ")
        touch(self.root / "e" / "readme.txt", b"hi")
        self.assertEqual(find_installer(self.root / "a"), setup)
        self.assertEqual(find_installer(self.root / "b"), msi)
        self.assertEqual(find_installer(self.root / "c"), self.root / "c")
        self.assertEqual(find_installer(self.root / "d"), archive)
        self.assertIsNone(find_installer(self.root / "e"))
        self.assertEqual(
            [installer_kind(p) for p in (msi, self.root / "c", archive)], ["msi", "folder", "zip"]
        )

    def test_helper_programs_alone_are_not_a_game(self) -> None:
        touch(self.root / "redist" / "vc_redist.x64.exe")
        touch(self.root / "redist" / "unins000.exe")
        self.assertIsNone(find_installer(self.root / "redist"))

    def test_a_game_folder_is_installed_whole_not_from_a_folder_inside_it(self) -> None:
        touch(self.root / "Game" / "bin" / "x64" / "Game.exe")
        self.assertEqual(resolve_repack_folder(self.root / "Game"), self.root / "Game")

    def test_a_wrapper_folder_still_leads_to_the_installer_inside(self) -> None:
        touch(self.root / "Download" / "Game Installer" / "Game.msi")
        self.assertEqual(resolve_repack_folder(self.root / "Download"), self.root / "Download" / "Game Installer")


class CopyGameTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.installer = RepackInstaller(mock.Mock())
        self.target = self.root / "bottle" / "drive_c" / "Games" / "Game"
        self.progress = []

    def test_folder_is_copied_and_original_kept(self) -> None:
        source = self.root / "Game"
        touch(source / "Game.exe")
        touch(source / "data" / "level1.pak", b"x" * 5000)
        self.installer._copy_game(source, "folder", self.target, self.progress.append)
        self.assertEqual((self.target / "data" / "level1.pak").read_bytes(), b"x" * 5000)
        self.assertTrue((source / "Game.exe").exists())
        self.assertEqual(self.progress[-1].step_fraction, 1.0)

    def test_zip_with_one_folder_is_unpacked_into_the_game_folder(self) -> None:
        archive = self.root / "game.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("Game v1.2/Game.exe", "MZ")
            z.writestr("Game v1.2/data/a.pak", "data")
        self.installer._copy_game(archive, "zip", self.target, None)
        self.assertEqual(sorted(p.relative_to(self.target).as_posix() for p in self.target.rglob("*") if p.is_file()),
                         ["Game.exe", "data/a.pak"])

    def test_zip_cannot_write_outside_the_game_folder(self) -> None:
        archive = self.root / "evil.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("../../escaped.txt", "x")
            z.writestr("Game.exe", "MZ")
        self.installer._copy_game(archive, "zip", self.target, None)
        self.assertTrue((self.target / "Game.exe").exists())
        self.assertFalse(any(p.name == "escaped.txt" for p in self.root.rglob("*")))

    def test_cancelling_stops_the_copy(self) -> None:
        source = self.root / "Game"
        for n in range(5):
            touch(source / f"{n}.exe")
        self.installer.cancel()
        self.installer._copy_game(source, "folder", self.target, None)
        self.assertLess(len(list(self.target.glob("*.exe"))), 5)


class InstallStepTests(unittest.TestCase):
    def test_game_folder_goes_into_the_bottle_without_running_anything(self) -> None:
        from core.models import InstallMode, InstallRequest

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = touch(root / "Hollow Pines" / "HollowPines.exe").parent
            bottles = mock.Mock()
            request = InstallRequest(
                repack_dir=str(source), setup_exe=str(source), game_title="Hollow Pines",
                bottle_name="Hollow-Pines", mode=InstallMode.HEADLESS,
            )
            target = RepackInstaller(bottles).run_repack_setup(request, "Hollow-Pines", root / "bottle")
            self.assertEqual(target, root / "bottle" / "drive_c" / "Games" / "Hollow Pines")
            self.assertTrue((target / "HollowPines.exe").exists())
            bottles.build_cli_command.assert_not_called()


class MsiTests(unittest.TestCase):
    def test_silent_options_set_the_folder(self) -> None:
        flags = RepackInstaller.build_headless_msi_flags("C:\\Games\\My-Game")
        self.assertEqual(flags[:2], ["/qn", "/norestart"])
        self.assertIn("INSTALLDIR=C:\\Games\\My-Game", flags)
        self.assertIn("TARGETDIR=C:\\Games\\My-Game", flags)

    def test_finds_where_a_package_installed_when_it_ignored_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drive_c = Path(tmp) / "drive_c"
            touch(drive_c / "windows" / "system32" / "notepad.exe")
            touch(drive_c / "Program Files" / "Common Files" / "x.exe")
            before = list_programs(drive_c)
            touch(drive_c / "Program Files" / "Studio" / "Game" / "Game.exe", b"x" * 100)
            touch(drive_c / "Program Files" / "Studio" / "Game" / "tools" / "Editor.exe")
            new = list_programs(drive_c) - before
            self.assertEqual(common_install_dir(new, drive_c), drive_c / "Program Files" / "Studio" / "Game")
            self.assertNotIn(drive_c / "windows" / "system32" / "notepad.exe", list_programs(drive_c))


class DeleteInstallerTests(unittest.TestCase):
    def test_a_game_without_an_installer_is_never_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            downloads = home / "Downloads" / "GameCask"
            config = ConfigManager(home / "cfg", home / "data", home / "state")
            config.settings.downloads_dir = str(downloads)
            pipeline = GamePipeline(config)
            game = touch(downloads / "Game" / "Game.exe").parent
            msi = touch(downloads / "Other" / "Other.msi").parent
            with mock.patch.object(Path, "home", return_value=home):
                with self.assertRaisesRegex(RuntimeError, "not deleted"):
                    pipeline.delete_repack(game)
                pipeline.delete_repack(msi)
            self.assertTrue(game.exists())
            self.assertFalse(msi.exists())


class ImportOtherGamesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bottle = Path(tmp.name) / "Bottle"
        self.drive_c = self.bottle / "drive_c"
        self.drive_c.mkdir(parents=True)

    def titles(self, library: list[InstalledGame] | None = None) -> dict[str, Path]:
        found, _ = find_importable({"Bottle": self.bottle}, [], library or [])
        return {c.title: c.exe_path for c in found}

    def test_game_copied_into_games_folder(self) -> None:
        exe = touch(self.drive_c / "Games" / "Hollow Pines" / "HollowPines.exe", b"x" * 1000)
        self.assertEqual(self.titles(), {"Hollow Pines": exe})

    def test_program_listed_in_bottles(self) -> None:
        exe = touch(self.drive_c / "Program Files" / "Studio" / "Neon Drift" / "NeonDrift.exe")
        touch(self.drive_c / "Program Files" / "Studio" / "Neon Drift" / "Other.exe")
        (self.bottle / "bottle.yml").write_text(
            "External_Programs:\n"
            "  a1:\n"
            f"    executable: NeonDrift.exe\n    folder: {exe.parent}\n    name: NeonDrift\n"
        )
        self.assertEqual(self.titles(), {"Neon Drift": exe})

    def test_programs_outside_the_bottle_are_ignored(self) -> None:
        outside = touch(self.bottle.parent / "elsewhere" / "Game.exe").parent
        (self.bottle / "bottle.yml").write_text(
            f"External_Programs:\n  a1:\n    executable: Game.exe\n    folder: {outside}\n"
        )
        self.assertEqual(self.titles(), {})

    def test_games_already_in_the_library_are_left_out(self) -> None:
        exe = touch(self.drive_c / "Games" / "Hollow Pines" / "HollowPines.exe")
        self.assertEqual(self.titles([InstalledGame(title="Hollow Pines", exe_path=str(exe))]), {})


if __name__ == "__main__":
    unittest.main()
