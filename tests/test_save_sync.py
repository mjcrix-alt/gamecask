"""Save syncing between two PCs, using a local folder as the cloud."""

from __future__ import annotations

import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

from core.cloud import FolderStore
from core.config import ConfigManager
from core.models import InstalledGame
from core.save_locations import Manifest, learn, snapshot
from core.savesync import SaveConflict, SaveSync, SyncError

HEADER = b"Inno Setup Uninstall Log (b)".ljust(64, b"\0")


class PC:
    """A PC with GameCask and one installed game."""

    def __init__(self, root: Path, name: str, cloud: FolderStore, *, user: str, bottle_dir: str,
                 installer_id: str = "{GAME-1}", title: str = "Some Game") -> None:
        self.config = ConfigManager(root / name / "c", root / name / "d", root / name / "s")
        self.config.settings.pc_name = name
        self.drive_c = root / name / bottle_dir / "drive_c"
        game_dir = self.drive_c / "Games" / title
        game_dir.mkdir(parents=True)
        (game_dir / "game.exe").write_bytes(b"MZ")
        (game_dir / "unins000.dat").write_bytes(HEADER + installer_id.encode().ljust(128, b"\0"))
        (game_dir / "steam_appid.txt").write_text("123456\n")
        (self.drive_c / "users" / user / "Documents").mkdir(parents=True)
        (self.drive_c / "users" / "steamuser").symlink_to(user)
        self.saves = self.drive_c / "users" / "Public" / "Documents" / "Steam" / "Example" / "123456"
        self.game = InstalledGame(title=title, bottle_name="G", bottle_path=str(self.drive_c.parent),
                                  exe_path=str(game_dir / "game.exe"), install_dir=str(game_dir))
        self.config.upsert_game(self.game)
        self.sync = SaveSync(self.config, cloud, manifest=mock.Mock(locations=lambda title: []))
        patcher = mock.patch.object(SaveSync, "is_running", return_value=False)
        patcher.start()

    def save(self, text: str, mtime: float) -> None:
        file = self.saves / "remote" / "slot1.sav"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        os.utime(file, (mtime, mtime))

    def read(self) -> str:
        return (self.saves / "remote" / "slot1.sav").read_text()


class SaveSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(mock.patch.stopall)
        self.tmp = Path(tmp.name)
        self.cloud = FolderStore(self.tmp / "drive")
        # Different usernames and Bottle locations on each PC
        self.desktop = PC(self.tmp, "Desktop", self.cloud, user="michael", bottle_dir="bottles/G")
        self.laptop = PC(self.tmp, "Laptop", self.cloud, user="mike", bottle_dir="hdd/Bottles/Other-Name")

    def test_saves_travel_between_pcs(self) -> None:
        self.desktop.save("level 3", 1000)
        self.assertEqual(self.desktop.sync.sync(self.desktop.game), "uploaded")
        self.assertEqual(self.laptop.sync.sync(self.laptop.game), "downloaded")
        self.assertEqual(self.laptop.read(), "level 3")

        self.laptop.save("level 4", 2000)
        self.assertEqual(self.laptop.sync.sync(self.laptop.game), "uploaded")
        self.assertEqual(self.desktop.sync.sync(self.desktop.game), "downloaded")
        self.assertEqual(self.desktop.read(), "level 4")
        self.assertEqual(self.desktop.sync.sync(self.desktop.game), "up to date")

        entry = next(iter(self.desktop.sync.cloud_games().values()))
        self.assertEqual([v["pc"] for v in entry.index["versions"]], ["Laptop", "Desktop"])
        with tarfile.open(fileobj=io.BytesIO(self.cloud.read(f"saves/{entry.key}/{entry.latest['file']}"))) as tar:
            self.assertEqual(tar.getnames(), ["users/Public/Documents/Steam/Example/123456/remote/slot1.sav"])

    def test_user_folder_is_mapped_between_pcs(self) -> None:
        doc = self.desktop.drive_c / "users/michael/Documents/Studio/Game/save.dat"
        doc.parent.mkdir(parents=True)
        doc.write_text("x")
        self.desktop.sync.add_learned(self.desktop.game, ["users/{user}/Documents/Studio/Game"])
        self.desktop.sync.sync(self.desktop.game)
        self.laptop.sync.sync(self.laptop.game)
        self.assertEqual((self.laptop.drive_c / "users/mike/Documents/Studio/Game/save.dat").read_text(), "x")

    def test_both_changed_newest_wins_and_the_other_is_kept(self) -> None:
        self.desktop.save("start", 1000)
        self.desktop.sync.sync(self.desktop.game)
        self.laptop.sync.sync(self.laptop.game)
        self.desktop.save("desktop progress", 3000)
        self.desktop.sync.sync(self.desktop.game)
        self.laptop.save("older laptop progress", 2000)
        self.assertEqual(self.laptop.sync.status(self.laptop.game, self.laptop.sync.cloud_games()).state, "conflict")
        self.assertEqual(self.laptop.sync.sync(self.laptop.game), "downloaded")
        self.assertEqual(self.laptop.read(), "desktop progress")
        backups = list((self.laptop.config.data_dir / "save-backups").rglob("*.tar.gz"))
        self.assertEqual(len(backups), 1)

    def test_first_sync_with_different_saves_asks(self) -> None:
        self.desktop.save("desktop", 1000)
        self.desktop.sync.sync(self.desktop.game)
        self.laptop.save("laptop", 2000)
        with self.assertRaises(SaveConflict):
            self.laptop.sync.sync(self.laptop.game)
        self.assertEqual(self.laptop.read(), "laptop")
        self.assertEqual(self.laptop.sync.sync(self.laptop.game, prefer="cloud"), "downloaded")
        self.assertEqual(self.laptop.read(), "desktop")

    def test_title_only_match_needs_confirming(self) -> None:
        other = PC(self.tmp, "Third", self.cloud, user="m", bottle_dir="b/G", installer_id="{OTHER}")
        (other.drive_c / "Games/Some Game/steam_appid.txt").unlink()
        self.desktop.save("desktop", 1000)
        self.desktop.sync.sync(self.desktop.game)
        cloud = other.sync.cloud_games()
        self.assertEqual(other.sync.status(other.game, cloud).state, "confirm")
        with self.assertRaises(SaveConflict):
            other.sync.sync(other.game)
        other.sync.confirm_match(other.game, next(iter(cloud)))
        self.assertEqual(other.sync.sync(other.game), "downloaded")

    def test_only_five_versions_are_kept(self) -> None:
        for n in range(7):
            self.desktop.save(f"v{n}", 1000 + n)
            with mock.patch("core.savesync.datetime") as clock:
                clock.now.return_value.strftime.return_value = f"2026010{n}T000000Z"
                self.desktop.sync.sync(self.desktop.game)
        entry = next(iter(self.desktop.sync.cloud_games().values()))
        self.assertEqual(len(entry.index["versions"]), 5)
        self.assertEqual(len([p for p in self.cloud.list("saves") if p.endswith(".tar.gz")]), 5)
        oldest = entry.index["versions"][-1]["file"]
        self.desktop.sync.restore_version(self.desktop.game, entry.key, oldest)
        self.assertEqual(self.desktop.read(), "v2")

    def test_archives_cannot_write_outside_the_bottle(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name in ("../../evil", "/etc/evil", "users/{user}/../../../evil", "windows/system32/x.dll"):
                info = tarfile.TarInfo(name)
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
        self.desktop.save("a", 1000)
        self.desktop.sync.sync(self.desktop.game)
        entry = next(iter(self.desktop.sync.cloud_games().values()))
        self.cloud.write(f"saves/{entry.key}/{entry.latest['file']}", buffer.getvalue())
        self.desktop.sync.restore_version(self.desktop.game, entry.key, entry.latest["file"])
        self.assertFalse((self.tmp / "evil").exists())
        self.assertFalse(any(p.name == "evil" for p in self.tmp.rglob("evil")))
        self.assertFalse((self.desktop.drive_c / "windows/system32/x.dll").exists())

    def test_running_game_is_not_touched(self) -> None:
        self.desktop.save("a", 1000)
        with mock.patch.object(SaveSync, "is_running", return_value=True), self.assertRaises(SyncError):
            self.desktop.sync.sync(self.desktop.game)
        self.assertEqual(self.cloud.list("saves"), [])

    def test_unknown_save_folders_are_guessed(self) -> None:
        sav = self.desktop.drive_c / "users/michael/AppData/Roaming/.1911/Red Dead Redemption/profile/SAVE0.SAV"
        sav.parent.mkdir(parents=True)
        sav.write_text("x")
        (self.desktop.drive_c / "Games/Some Game/steam_appid.txt").unlink()
        self.assertEqual(list(self.desktop.sync.save_files(self.desktop.game)),
                         ["users/{user}/AppData/Roaming/.1911/Red Dead Redemption/profile/SAVE0.SAV"])

    def test_graphics_and_settings_files_are_not_synced(self) -> None:
        folder = self.desktop.drive_c / "users/michael/AppData/Roaming/.1911/Game/profile"
        folder.mkdir(parents=True)
        for name in ("SAVE0.SAV", "graphicsOptions.xml", "settings.dat", "prefs.prop", "achievements.ini", "slot2.sav"):
            (folder / name).write_text("x")
        self.desktop.sync.add_learned(self.desktop.game, ["users/{user}/AppData/Roaming/.1911"])
        names = sorted(Path(n).name for n in self.desktop.sync.save_files(self.desktop.game))
        self.assertEqual(names, ["SAVE0.SAV", "achievements.ini", "slot2.sav"])

    def test_learning_finds_the_folder_a_game_wrote_to(self) -> None:
        drive_c = self.desktop.drive_c
        before = snapshot(drive_c)
        for path in ("users/michael/Documents/My Games/Game/Saves/a.sav",
                     "users/michael/AppData/Local/Game/Logs/run.log",
                     "users/michael/AppData/Local/NVIDIA/cache.bin",
                     "users/michael/Documents/readme.txt"):
            (drive_c / path).parent.mkdir(parents=True, exist_ok=True)
            (drive_c / path).write_text("x")
        self.assertEqual(learn(before, snapshot(drive_c), "michael"), ["users/{user}/Documents/My Games"])


class OwnShortcutTests(unittest.TestCase):
    def test_saves_come_from_steams_folder_for_own_shortcuts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pc = PC(root, "Desktop", FolderStore(root / "drive"), user="michael", bottle_dir="b/G")
            prefix = root / "Steam/steamapps/compatdata/4000000000/pfx/drive_c"
            saves = prefix / "users/steamuser/Documents/Studio/Game/slot.sav"
            saves.parent.mkdir(parents=True)
            saves.write_text("steam")
            pc.game.uses_own_shortcut, pc.game.appid_32 = True, 4000000000
            pc.config.settings.steam_dir = str(root / "Steam")
            (root / "Steam/userdata").mkdir(parents=True)
            pc.sync.add_learned(pc.game, ["users/{user}/Documents/Studio/Game"])
            self.assertEqual(pc.sync.drive_c(pc.game), prefix)
            self.assertEqual(list(pc.sync.save_files(pc.game)), ["users/{user}/Documents/Studio/Game/slot.sav"])
            mock.patch.stopall()


class ManifestTests(unittest.TestCase):
    def test_manifest_paths_become_bottle_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            yaml_text = """
Some Game:
  files:
    <winDocuments>/My Games/Some Game:
      tags: [save]
    <base>/saves:
      tags: [save]
    <winAppData>/Some Game/config.ini:
      tags: [config]
    ~/.local/share/somegame:
      tags: [save]
      when: [{os: linux}]
"""
            manifest = Manifest(Path(tmp))
            with mock.patch("core.save_locations.urllib.request.urlopen") as get:
                get.return_value.__enter__.return_value.read.return_value = yaml_text.encode()
                self.assertEqual(
                    manifest.locations("Some Game!"),
                    ["users/{user}/Documents/My Games/Some Game", "{game}/saves"],
                )


if __name__ == "__main__":
    unittest.main()
