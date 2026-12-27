"""Tests for importing existing games and moving Bottles between drives."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from core import storage
from core.bottles import BottlesBackendInfo, BottlesManager, BottleUnavailableError
from core.config import ConfigManager
from core.importer import find_importable
from core.installer import scan_game_executables
from core.models import InstalledGame
from core.pipeline import GamePipeline
from core.saves import copy_saves
from core.steam import SteamAccount, SteamManager, replace_path_prefixes
from core.storage import Drive, StorageError, move_bottle
from core.vdf_compat import binary_dumps


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "data" / "bottles"
        self.root.mkdir(parents=True)
        self.bottles = BottlesManager()
        self.bottles._backend_cache = BottlesBackendInfo("native", ("/x/cli",), self.root, self.root.parent)
        self.names = {"G": {}}
        self.bottles.list_bottles = lambda **_k: self.names  # type: ignore[method-assign]
        self.bottles.stop_bottle_wineserver = lambda *a: None  # type: ignore[method-assign]

    def install(self, bottle: Path, folder: str = "Game", name: str = "Game", exes: tuple[str, ...] = ("game.exe",)) -> Path:
        (bottle / "bottle.yml").parent.mkdir(parents=True, exist_ok=True)
        if not (bottle / "bottle.yml").exists():
            (bottle / "bottle.yml").write_text("Custom_Path: false\nName: G\nPath: G\n")
        path = bottle / "drive_c" / folder
        path.mkdir(parents=True)
        for exe in exes:
            (path / exe).write_bytes(b"x" * 1000)
        header = b"Inno Setup Uninstall Log (b)".ljust(64, b"\0") + name.encode().ljust(128, b"\0") * 2
        (path / "unins000.dat").write_bytes(header)
        return path

    def pipeline(self) -> GamePipeline:
        pipeline = GamePipeline(ConfigManager(self.tmp / "c", self.tmp / "d", self.tmp / "s"))
        pipeline.make_bottles_manager = lambda: self.bottles  # type: ignore[method-assign]
        return pipeline


class ImportTests(Base):
    def find(self, shortcuts: list[dict], library: list[InstalledGame] | None = None):
        return find_importable({"G": self.root / "G"}, shortcuts, library or [])

    def test_game_is_found_with_its_real_name(self) -> None:
        self.install(self.root / "G", "Some Folder", "Some: Game")
        found, skipped = self.find([])
        self.assertEqual([(c.title, c.exe_path.name) for c in found], [("Some: Game", "game.exe")])
        self.assertEqual(skipped, [])

    def test_existing_shortcut_is_linked(self) -> None:
        folder = self.install(self.root / "G", exes=("game.exe", "other.exe"))
        shortcut = {"appid": -5, "AppName": "My Name", "Exe": f'"{folder}/other.exe"'}
        found, _ = self.find([shortcut])
        self.assertEqual((found[0].title, found[0].exe_path.name), ("My Name", "other.exe"))
        self.assertIs(found[0].shortcut, shortcut)

    def test_custom_setups_are_left_out(self) -> None:
        self.install(self.root / "G")
        found, skipped = self.find([{"AppName": "Game", "Exe": '"/opt/run.sh"'}])
        self.assertEqual(found, [])
        self.assertIn("run.sh", skipped[0].reason)
        shutil.rmtree(self.root / "G")
        self.install(self.root / "G", exes=("game-a.exe", "game-b.exe", "game-c.exe"))
        self.assertEqual(self.find([])[0], [])

    def test_unfinished_and_already_managed_games_are_left_out(self) -> None:
        folder = self.install(self.root / "G")
        library = [InstalledGame(exe_path=str(folder / "game.exe"))]
        self.assertEqual(self.find([], library), ([], []))
        (folder / "unins000.dat").unlink()
        found, skipped = self.find([])
        self.assertEqual((found, len(skipped)), ([], 1))

    def test_two_games_in_one_bottle(self) -> None:
        one = self.install(self.root / "G", "One", "One")
        two = self.install(self.root / "G", "Two", "Two")
        pipeline = self.pipeline()
        account = SteamAccount("1", "", self.tmp / "userdata")
        shortcuts = [{"appid": i, "AppName": p.name, "Exe": str(p / "game.exe")} for i, p in ((7, one), (8, two))]
        for cand in self.find(shortcuts)[0]:
            pipeline._import_with_own_shortcut(cand, account)
        self.assertEqual({g.title for g in pipeline.config.games}, {"One", "Two"})

        game = next(g for g in pipeline.config.games if g.title == "One")
        self.assertEqual(pipeline.other_games_in_bottle(game), ["Two"])
        pipeline.config.settings.auto_restart_steam = False
        steam = mock.Mock()
        steam.resolve_account.return_value = account
        with mock.patch.object(pipeline, "make_steam_manager", return_value=steam), \
             mock.patch("core.pipeline.SteamControllerConfigurator"):
            pipeline.uninstall_game(game)
        self.assertFalse(one.exists())
        self.assertTrue((two / "game.exe").is_file())

    def test_bottles_that_cannot_be_opened_are_reported(self) -> None:
        self.install(self.tmp / "elsewhere")
        (self.root / "Blocked").symlink_to(self.tmp / "elsewhere")
        (self.root / "Unplugged").symlink_to(self.tmp / "missing")
        self.names = {}
        pipeline = self.pipeline()
        pipeline.make_steam_manager = lambda: mock.Mock(**{"load_shortcuts.return_value": {}})  # type: ignore
        found, skipped = pipeline.find_importable_games()
        self.assertEqual(found, [])
        reasons = {s.name: s.reason for s in skipped}
        self.assertIn("not connected", reasons["Unplugged"])
        self.assertIn("does not have access", reasons["Blocked"])

    def test_scan_works_through_a_link(self) -> None:
        self.install(self.tmp / "elsewhere")
        (self.root / "G").symlink_to(self.tmp / "elsewhere")
        best, _ = scan_game_executables(self.root / "G")
        self.assertEqual(best, self.root / "G" / "drive_c" / "Game" / "game.exe")


class SaveTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.bottle = self.root / "G"
        self.folder = self.install(self.bottle)
        self.users = self.bottle / "drive_c" / "users"
        (self.users / "michael" / "Documents").mkdir(parents=True)
        (self.users / "steamuser").symlink_to("michael")
        self.steam_dir = self.tmp / "Steam"
        self.prefix = self.steam_dir / "steamapps" / "compatdata" / "4294967291" / "pfx"
        self.old = self.prefix / "drive_c" / "users"
        self.write(self.old / "steamuser/Documents/Game/slot1.sav", "steam", 2000)
        self.write(self.old / "Public/Documents/Steam/X/1/save.bin", "public", 2000)
        self.write(self.old / "steamuser/AppData/Local/dxvk/a.bin", "cache", 2000)
        (self.old / "steamuser" / "Saved Games").symlink_to("/etc")

        self.account = SteamAccount("1", "", self.steam_dir / "userdata" / "1")
        self.account.config_dir.mkdir(parents=True)
        self.shortcut = {"appid": -5, "AppName": "Game", "Exe": f'"{self.folder}/game.exe"'}
        self.account.shortcuts_vdf_path.write_bytes(binary_dumps({"shortcuts": {"0": self.shortcut}}))
        self.pipe = self.pipeline()
        self.pipe.config.settings.steam_dir = str(self.steam_dir)
        patcher = mock.patch.object(SteamManager, "is_steam_running", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path: Path, text: str, mtime: int) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (mtime, mtime))
        return path

    def run_import(self, **kwargs: bool) -> tuple[InstalledGame, list[str]]:
        found, _ = self.pipe.find_importable_games()
        with mock.patch("core.launch_wrapper.Path.home", return_value=self.tmp):
            _, errors = self.pipe.import_games(found, **kwargs)
        return self.pipe.config.games[0], errors

    def shortcuts(self) -> list[dict]:
        return list(SteamManager().load_shortcuts(self.account.shortcuts_vdf_path).values())

    def test_artwork_never_replaces_the_users_shortcut(self) -> None:
        game, errors = self.run_import()
        self.assertEqual(errors, [])
        self.assertTrue(game.uses_own_shortcut)
        self.pipe.config.settings.steamgriddb_api_key = "key"
        with mock.patch("core.pipeline.SteamGridDBClient") as client:
            client.return_value.download_all_artwork.return_value = mock.Mock(
                vertical_cover="/v.png", horizontal_grid="", hero_banner="", game_logo=""
            )
            updated = self.pipe.reconfigure_game(game, refresh_artwork=True)
        self.assertEqual(updated.cover_vertical_path, "/v.png")
        self.assertTrue(updated.uses_own_shortcut)
        self.assertEqual(self.shortcuts(), [self.shortcut])
        self.assertFalse((self.users / "michael/Documents/Game").exists())

    def test_switching_to_bottles_brings_saves(self) -> None:
        game, errors = self.run_import(replace_own_shortcuts=True)
        self.assertEqual(errors, [])
        self.assertFalse(game.uses_own_shortcut)
        self.assertEqual((self.users / "michael/Documents/Game/slot1.sav").read_text(), "steam")
        self.assertEqual((self.users / "Public/Documents/Steam/X/1/save.bin").read_text(), "public")
        self.assertFalse((self.users / "michael/AppData/Local/dxvk").exists())
        self.assertTrue((self.old / "steamuser/Documents/Game/slot1.sav").is_file())
        self.assertEqual(len(self.shortcuts()), 1)
        self.assertNotEqual(self.shortcuts()[0]["appid"], -5)

    def test_size_counts_only_the_game_in_a_shared_bottle(self) -> None:
        second = self.install(self.bottle, "Second", "Second")
        (second / "big.bin").write_bytes(b"x" * 50_000)
        game, errors = self.run_import(replace_own_shortcuts=True)
        self.assertEqual(errors, [])
        sizes = {g.title: g.disk_usage_bytes for g in self.pipe.config.games}
        self.assertLess(sizes["Game"], 5_000)
        self.assertGreater(sizes["Second"], 50_000)

    def test_newer_saves_win_and_older_are_backed_up(self) -> None:
        slot = self.write(self.users / "michael/Documents/Game/slot1.sav", "bottle", 1000)
        copy = lambda: copy_saves(self.prefix, self.bottle, self.tmp / "backup", shared_bottle=False)
        copy()
        self.assertEqual(slot.read_text(), "steam")
        self.assertEqual((self.tmp / "backup/michael/Documents/Game/slot1.sav").read_text(), "bottle")
        self.write(slot, "played since", 3000)
        self.assertEqual(copy(), 0)
        self.assertEqual(slot.read_text(), "played since")

    def test_shared_bottle_is_handled_for_any_games(self) -> None:
        # Both in C:\\Games, one without a setup record, as any two games might be
        shutil.rmtree(self.bottle / "drive_c")
        self.users.mkdir(parents=True)
        (self.users / "steamuser").mkdir()
        one = self.install(self.bottle, "Games/One", "One", exes=("one.exe", "one-launcher.exe"))
        two = self.install(self.bottle, "Games/Two", "Two", exes=("two.exe",))
        games = [
            InstalledGame(title=f"{f.name}!", bottle_name="G", bottle_path=str(self.bottle), install_dir=str(f),
                          exe_path=str(f / f"{f.name.lower()}.exe"))
            for f in (one, two)
        ]
        for game in games:
            self.pipe.config.upsert_game(game)
        self.assertEqual(self.pipe.other_games_in_bottle(games[0]), ["Two!"])
        (two / "unins000.dat").unlink()
        self.assertEqual(self.pipe.other_games_in_bottle(games[0]), ["Two!"])

        with mock.patch("core.launch_wrapper.Path.home", return_value=self.tmp):
            updated = self.pipe.reconfigure_game(games[0])
        script = Path(updated.wrapper_script_path).read_text()
        tracked = next(l for l in script.splitlines() if l.startswith("GAME_PATTERN="))
        self.assertIn("one", tracked)
        self.assertNotIn("two", tracked)
        self.assertIn("OTHER_GAMES='two\\.exe'", script)
        self.assertEqual(subprocess.run(["bash", "-n", updated.wrapper_script_path]).returncode, 0)

    def test_another_games_saves_are_never_overwritten(self) -> None:
        self.install(self.bottle, "Second", "Second")
        slot = self.write(self.users / "michael/Documents/Game/slot1.sav", "second game", 1000)
        game, errors = self.run_import(replace_own_shortcuts=True)
        self.assertIn("same names", errors[0])
        self.assertEqual(slot.read_text(), "second game")
        self.assertFalse((self.users / "Public").exists())
        game = next(g for g in self.pipe.config.games if g.install_dir == str(self.folder))
        self.assertTrue(game.uses_own_shortcut)
        self.assertIn(self.shortcut, self.shortcuts())


class MoveTests(Base):
    """`self.tmp/usb` stands in for a second drive, told apart by a fake device number."""

    def setUp(self) -> None:
        super().setUp()
        self.usb = self.tmp / "usb"
        self.usb.mkdir()
        self.drive = Drive("usb", self.usb, 0, 0, -1)
        self.install(self.root / "G")
        (self.root / "G" / "dosdevices").mkdir()
        (self.root / "G" / "dosdevices" / "c:").symlink_to("../drive_c")

    def main_drive(self) -> Drive:
        return Drive("Main drive", None, 0, 0, -2)

    def leftovers(self) -> list[str]:
        return [p.name for d in (self.root, self.root.parent, self.usb / "Bottles") if d.is_dir()
                for p in d.iterdir() if "gamecask" in p.name]

    def test_move_there_and_back(self) -> None:
        link = self.root / "G"
        moved = move_bottle(self.bottles, "G", link, self.drive)
        self.assertEqual(moved.old_paths, [])
        self.assertEqual(moved.delete_original(), [])
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), self.usb / "Bottles" / "G")
        self.assertEqual(os.readlink(link / "dosdevices" / "c:"), "../drive_c")

        move_bottle(self.bottles, "G", link, self.main_drive()).delete_original()
        self.assertFalse(link.is_symlink())
        self.assertTrue((link / "drive_c" / "Game" / "game.exe").is_file())
        self.assertFalse((self.usb / "Bottles" / "G").exists())
        self.assertEqual(self.leftovers(), [])

    def assert_untouched(self) -> None:
        self.assertFalse((self.root / "G").is_symlink())
        self.assertTrue((self.root / "G" / "drive_c" / "Game" / "game.exe").is_file())
        self.assertFalse((self.usb / "Bottles" / "G").exists())
        self.assertEqual(self.leftovers(), [])

    def test_failures_leave_the_original(self) -> None:
        real_copy = storage._copy

        def bad_copy(source: Path, staging: Path, *args: object) -> None:
            real_copy(source, staging, *args)  # type: ignore[arg-type]
            (staging / "drive_c" / "Game" / "game.exe").write_bytes(b"short")

        with mock.patch("core.storage._copy", bad_copy), self.assertRaisesRegex(StorageError, "does not match"):
            move_bottle(self.bottles, "G", self.root / "G", self.drive)
        self.assert_untouched()
        with self.assertRaisesRegex(StorageError, "cancelled"):
            move_bottle(self.bottles, "G", self.root / "G", self.drive, is_cancelled=lambda: True)
        self.assert_untouched()
        answers = iter([{"G": {}}, {}])  # Listed before the switch, but not after it
        self.bottles.list_bottles = lambda **_k: next(answers)  # type: ignore[method-assign]
        with self.assertRaisesRegex(StorageError, "undone"):
            move_bottle(self.bottles, "G", self.root / "G", self.drive)
        self.assert_untouched()

    def test_running_game_blocks_the_move(self) -> None:
        proc = subprocess.Popen(["sleep", "20"], env={**os.environ, "WINEPREFIX": str(self.root / "G")})
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        with self.assertRaisesRegex(StorageError, "in use by sleep"):
            move_bottle(self.bottles, "G", self.root / "G", self.drive)
        self.assert_untouched()

    def test_custom_location_updates_library_script_and_shortcut(self) -> None:
        # How Bottles stores a Bottle in a custom location: a placeholder pointing at it
        custom = self.tmp / "hdd" / "G"
        custom.parent.mkdir()
        shutil.move(self.root / "G", custom)
        (custom / "bottle.yml").write_text(f"Custom_Path: true\nName: G\nPath: {custom}\n")
        (self.root / "G").mkdir()
        (self.root / "G" / "placeholder.yml").write_text(f"Path: {custom}\n")

        steam_dir = self.tmp / "Steam"
        account = SteamAccount("1", "", steam_dir / "userdata" / "1")
        account.config_dir.mkdir(parents=True)
        exe = custom / "drive_c" / "Game" / "game.exe"
        entry = {"appid": -5, "AppName": "Game", "Exe": f'"{exe}"', "StartDir": f"{exe.parent}/"}
        sibling = {"appid": -6, "AppName": "Sibling", "Exe": f"{custom}-2/a.exe"}
        account.shortcuts_vdf_path.write_bytes(binary_dumps({"shortcuts": {"0": entry, "1": sibling}}))
        script = self.tmp / "g-steam-launch.sh"
        script.write_text(f"PREFIX={custom}\nEXE='{exe}'\n")
        script.chmod(0o755)

        pipeline = self.pipeline()
        game = InstalledGame(title="Game", bottle_name="G", bottle_path=str(custom), install_dir=str(exe.parent),
                             exe_path=str(exe), wrapper_script_path=str(script))
        pipeline.config.upsert_game(game)
        steam = SteamManager(str(steam_dir))
        with mock.patch.object(pipeline, "make_steam_manager", return_value=steam), \
             mock.patch.object(SteamManager, "is_steam_running", return_value=False):
            self.assertEqual(pipeline.move_game(game, self.drive), "")

        new = self.root / "G"
        self.assertFalse(custom.exists())
        self.assertTrue(Path(game.exe_path).is_file())
        self.assertEqual(game.bottle_path, str(new))
        self.assertEqual((new / "bottle.yml").read_text(), "Custom_Path: false\nName: G\nPath: G\n")
        self.assertEqual(script.read_text(), f"PREFIX={new}\nEXE='{new}/drive_c/Game/game.exe'\n")
        self.assertTrue(os.access(script, os.X_OK))
        shortcuts = steam.load_shortcuts(account.shortcuts_vdf_path)
        self.assertEqual(shortcuts["0"]["Exe"], f'"{new}/drive_c/Game/game.exe"')
        self.assertEqual(shortcuts["0"]["appid"], -5)
        self.assertEqual(shortcuts["1"], sibling)

    def test_deleting_a_moved_bottle(self) -> None:
        move_bottle(self.bottles, "G", self.root / "G", self.drive).delete_original()
        real = self.usb / "Bottles" / "G"
        away = self.usb / "unplugged"
        real.rename(away)
        with self.assertRaises(BottleUnavailableError):
            self.bottles.delete_bottle("G", self.root / "G")
        away.rename(real)
        with mock.patch.object(Path, "home", return_value=self.tmp):
            self.bottles.delete_bottle("G", self.root / "G")
        self.assertFalse(real.exists())
        self.assertFalse(os.path.lexists(self.root / "G"))

    def test_path_replacement_respects_folder_names(self) -> None:
        self.assertEqual(replace_path_prefixes("'/a/G/x' /a/G-2/x /a/G", {"/a/G": "/b/G"}), "'/b/G/x' /a/G-2/x /b/G")


if __name__ == "__main__":
    unittest.main()
