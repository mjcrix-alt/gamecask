"""Run whole installs of different kinds, with a stand-in for `bottles-cli` that acts them out."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from core import installer as installer_module
from core.bottles import BottlesBackendInfo, BottlesManager
from core.config import ConfigManager
from core.installer import InstallerError, SetupFailedError, can_install_silently, find_setup_exe, installer_kind
from core.limits import limit_memory
from core.models import InstalledGame, InstallMode, InstallRequest
from core.pipeline import GamePipeline
from ui.install_dialog import resolve_repack_folder

FAKE_CLI = '''#!{python}
# Newer releases have serialize_arguments, so they quote arguments themselves
import json, os, subprocess, sys
from pathlib import Path
root = Path(__file__).parent / "bottles"
args = sys.argv[1:]
with open(Path(__file__).parent / "calls", "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if "list" in args:
    print(json.dumps({{p.name: {{"Path": p.name}} for p in root.iterdir()}}))
elif args[0] == "new":
    bottle = root / args[2]
    (bottle / "drive_c" / "users").mkdir(parents=True)
    (bottle / "bottle.yml").write_text("Name: x\\nEnvironment_Variables: {{}}\\nRunner: none\\n")
elif args[0] == "run":
    bottle = root / args[2]
    subprocess.run(
        [sys.executable, str(Path(__file__).parent / "setup.tmp"), args[4], str(bottle), *args[6:]],
        env={{**os.environ, "WINEPREFIX": str(bottle)}},
    )
'''

FAKE_SETUP = '''
import os, subprocess, sys, time
from pathlib import Path
setup, bottle, flags = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]
content = setup.read_bytes().decode("latin-1")
mode = content.rpartition("MODE=")[2]
drive = bottle / "drive_c"
(setup.parent.parent / "env").write_text((bottle / "bottle.yml").read_text())
target = next((f for f in flags if f.upper().startswith(("/DIR=", "/D="))), "/DIR=C:\\\\Games\\\\Manual")
target = drive / target.partition("=")[2].strip('"')[3:].replace("\\\\", "/")
target.mkdir(parents=True, exist_ok=True)
tries = bottle / "tries"
tries.write_text(tries.read_text() + "x" if tries.exists() else "x")
(drive / "users" / "me" / "Temp" / f"is-{len(tries.read_text())}.tmp").mkdir(parents=True)
(target / "part.bin").write_bytes(b"x" * 1000)
if mode == "freeze" or mode == "freeze-once" and tries.read_text() == "x":
    time.sleep(600)
if mode == "helper":
    # Setup itself waits, while a program GameCask does not know does the work
    subprocess.run([sys.executable, "-c", "import time; e = time.time() + 6\\nwhile time.time() < e: pass"])
if mode == "until-fast":
    while len(os.sched_getaffinity(0)) < os.cpu_count():
        time.sleep(0.05)
if mode == "crash":
    sys.exit(1)
if mode == "nothing":
    sys.exit(0)
(target / "Game.exe").write_bytes(b"MZ" * 1000)
if mode == "quit-once" and tries.read_text() == "xx":
    (target / "data.pak").write_bytes(b"x" * 150_000)
if "NullsoftInst" not in content:
    (target / "unins000.dat").write_bytes(b"x")
'''


class InstallerTypeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "bottles"
        self.root.mkdir()
        cli = self.tmp / "cli"
        cli.write_text(FAKE_CLI.format(python=sys.executable))
        cli.chmod(0o755)
        (self.tmp / "setup.tmp").write_text(FAKE_SETUP)
        config = ConfigManager(self.tmp / "cfg", self.tmp / "data", self.tmp / "state")
        config.settings.baseline_dependencies = []
        config.settings.downloads_dir = str(self.tmp / "Downloads")
        self.pipeline = GamePipeline(config)
        bottles = BottlesManager()
        bottles._backend_cache = BottlesBackendInfo("native", (str(cli),), self.root, self.tmp)
        patches = (
            mock.patch.object(self.pipeline, "make_bottles_manager", return_value=bottles),
            mock.patch.object(installer_module, "EARLY_FREEZE_SECONDS", 2.5),
            mock.patch.object(installer_module, "EARLY_TRIES", 3),
            # The hidden display takes seconds to start, and nothing here opens a window
            mock.patch.object(
                installer_module.shutil, "which",
                side_effect=lambda tool, which=shutil.which: None if tool in ("xvfb-run", "pactl") else which(tool),
            ),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def install(self, act: str, mark: bytes = b"Inno Setup", name: str = "My Game", **options: object):
        repack = self.tmp / "Downloads" / name
        repack.mkdir(parents=True, exist_ok=True)
        setup = repack / "setup.exe"
        setup.write_bytes(b"MZ" + mark + b"MODE=" + act.encode())
        request = InstallRequest(str(repack), str(setup), "My Game", "My-Game", **options)  # type: ignore[arg-type]
        return self.pipeline.run_unpack_phase(request)

    def tries(self) -> int:
        return len((self.root / "My-Game" / "tries").read_text())

    def test_inno_setup(self) -> None:
        _, bottle, folder, exe, _ = self.install("ok")
        self.assertEqual(folder, bottle / "drive_c" / "Games" / "My Game")
        self.assertEqual(exe, folder / "Game.exe")
        self.assertEqual(self.tries(), 1)
        # Settings for setup were in place while it ran, and are gone again
        self.assertIn('PROTON_NO_NTSYNC: "1"', (self.tmp / "Downloads" / "env").read_text())
        self.assertIn("Environment_Variables: {}", (bottle / "bottle.yml").read_text())
        self.assertFalse(self.pipeline.is_installing)

    def test_unknown_installer_is_tried_like_inno_setup(self) -> None:
        self.assertIsNotNone(self.install("ok", mark=b"who knows")[3])

    def test_awkward_folder_names(self) -> None:
        for name in ("Marvel's Game – v1 [Repack]", 'A "quoted" & $HOME; 100%, #1', "ゲーム (été)"):
            with self.subTest(name=name):
                self.install("ok", name=name)
                self.pipeline._discard_new_bottle(
                    self.pipeline.make_bottles_manager(), "My-Game", self.root / "My-Game"
                )

    def test_nsis(self) -> None:
        _, bottle, folder, exe, _ = self.install("ok", mark=b"NullsoftInst")
        self.assertEqual(exe, bottle / "drive_c" / "Games" / "My-Game" / "Game.exe")
        self.assertEqual(folder, exe.parent)
        calls = (self.tmp / "calls").read_text()
        self.assertIn("/S", calls)
        self.assertNotIn("VERYSILENT", calls)

    def test_nsis_that_installs_nothing_is_an_error(self) -> None:
        with self.assertRaisesRegex(InstallerError, "before it finished"):
            self.install("nothing", mark=b"NullsoftInst")

    def test_kinds_that_cannot_run_hidden_are_refused_before_making_a_bottle(self) -> None:
        for mark in (b"InstallShield", b".wixburn"):
            with self.subTest(mark=mark), self.assertRaisesRegex(InstallerError, "Manual Install"):
                self.install("ok", mark=mark)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_manual_install_of_another_kind(self) -> None:
        exe = self.install("ok", mark=b"InstallShield NullsoftInst", mode=InstallMode.MANUAL_VDESKTOP)[3]
        self.assertIsNotNone(exe)

    def test_crash_is_an_error_and_the_name_can_be_used_again(self) -> None:
        with self.assertRaisesRegex(SetupFailedError, "before it finished"):
            self.install("crash")
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIsNotNone(self.install("ok")[3])

    def test_finished_marker_without_the_game_is_retried(self) -> None:
        archives = self.tmp / "Downloads" / "My Game"
        archives.mkdir(parents=True)
        (archives / "fg-01.bin").write_bytes(b"x" * 100_000)
        (archives / "fg-optional-bonus.bin").write_bytes(b"x" * 900_000)
        _, _, folder, _, _ = self.install("quit-once")
        self.assertEqual((folder / "data.pak").stat().st_size, 150_000)
        self.assertEqual(self.tries(), 2)

    def test_unknown_helper_program_counts_as_work(self) -> None:
        self.assertIsNotNone(self.install("helper")[3])
        self.assertEqual(self.tries(), 1)

    def test_freeze_is_retried(self) -> None:
        _, bottle, _, exe, _ = self.install("freeze-once")
        self.assertIsNotNone(exe)
        self.assertEqual(self.tries(), 2)
        self.assertEqual([p.name for p in bottle.glob("drive_c/users/me/Temp/*")], ["is-2.tmp"])

    def test_late_failures_are_retried_only_once(self) -> None:
        with mock.patch.object(installer_module, "EARLY_SECONDS", 0), \
             mock.patch.object(GamePipeline, "_discard_new_bottle"), self.assertRaises(SetupFailedError):
            self.install("crash")
        self.assertEqual(self.tries(), installer_module.LATE_TRIES)

    def test_early_failures_are_retried_more(self) -> None:
        with mock.patch.object(GamePipeline, "_discard_new_bottle"), self.assertRaises(SetupFailedError):
            self.install("crash")
        self.assertEqual(self.tries(), installer_module.EARLY_TRIES)

    def test_permanent_freeze_is_an_error_and_leaves_nothing(self) -> None:
        with self.assertRaises(SetupFailedError):
            self.install("freeze")
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue((self.tmp / "Downloads" / "My Game" / "setup.exe").exists())

    def test_manual_install_may_wait_for_the_user(self) -> None:
        thread = threading.Timer(4, self.pipeline.cancel_active_install)
        thread.start()
        with self.assertRaisesRegex(InstallerError, "cancelled"):
            self.install("freeze", mode=InstallMode.MANUAL_VDESKTOP)
        thread.join()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_speeding_up_a_running_install(self) -> None:
        if (os.cpu_count() or 1) < 3:
            self.skipTest("needs more cores")

        def speed_up() -> None:
            while not list(self.root.glob("*/tries")):
                time.sleep(0.05)
            time.sleep(0.3)
            self.pipeline.speed_up_active_install()

        threading.Thread(target=speed_up, daemon=True).start()
        with mock.patch.object(installer_module, "EARLY_FREEZE_SECONDS", 30):
            self.assertIsNotNone(self.install("until-fast", max_cores=1)[3])
        self.assertEqual(self.tries(), 1)

    def test_not_enough_space(self) -> None:
        with mock.patch("core.pipeline.shutil.disk_usage", return_value=mock.Mock(free=1)), \
             self.assertRaisesRegex(InstallerError, "free space"):
            self.install("ok")
        self.assertEqual(list(self.root.iterdir()), [])


class SetupDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def file(self, path: str, size: int = 1) -> Path:
        full = self.tmp / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(b"x" * size)
        return full

    def test_setup_names(self) -> None:
        self.file("autorun.exe")
        self.file("setup_notes.txt")
        self.file("setuptools.exe")
        self.assertIsNone(find_setup_exe(self.tmp))
        self.file("setup_game_dlc_1.0.exe", 50)
        game = self.file("setup_game_1.0_(64bit).exe", 10)
        self.file("setup_game_1.0_(64bit)-1.bin", 100)
        self.assertEqual(find_setup_exe(self.tmp), game)
        exact = self.file("SETUP.EXE")
        self.assertEqual(find_setup_exe(self.tmp), exact)

    def test_setup_in_nested_folders(self) -> None:
        setup = self.file("Title/Repack [X]/setup.exe")
        self.file("Title/Extras/readme.txt")
        self.assertEqual(resolve_repack_folder(self.tmp), setup.parent)
        self.file("Title/Other/setup.exe")
        self.assertEqual(resolve_repack_folder(self.tmp), self.tmp)

    def test_kinds(self) -> None:
        setup = self.tmp / "setup.exe"
        for content, kind in (
            (b"Inno Setup InstallShield", "inno"), ("Inno Setup".encode("utf-16-le"), "inno"),
            (b"NullsoftInst", "nsis"), (b"InstallShield", "InstallShield"), (b".wixburn", "WiX"), (b"", ""),
        ):
            setup.write_bytes(content)
            self.assertEqual(installer_kind(setup), kind)
        self.assertTrue(can_install_silently(""))


class DeleteRepackTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.downloads = self.home / "Downloads" / "GameCask"
        config = ConfigManager(self.home / "cfg", self.home / "data", self.home / "state")
        config.settings.downloads_dir = str(self.downloads)
        self.pipeline = GamePipeline(config)
        patch = mock.patch.object(Path, "home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)

    def repack(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "setup.exe").touch()
        (folder / "fg-01.bin").touch()
        return folder

    def test_download_and_its_wrapper_folder_are_deleted(self) -> None:
        self.pipeline.delete_repack(self.repack(self.downloads / "Title" / "Repack"))
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_other_downloads_stay(self) -> None:
        self.repack(self.downloads / "Title" / "Repack")
        (self.downloads / "Title" / "notes.txt").touch()
        self.pipeline.delete_repack(self.downloads / "Title" / "Repack")
        self.assertTrue((self.downloads / "Title" / "notes.txt").exists())

    def test_folders_that_may_hold_other_files_are_never_deleted(self) -> None:
        bottle = self.home / "big" / "repack" / "bottle"
        bottle.mkdir(parents=True)
        self.pipeline.config.upsert_game(InstalledGame(title="A", bottle_path=str(bottle)))
        several = self.repack(self.home / "big" / "several")
        self.repack(several / "another")
        no_setup = self.home / "big" / "photos"
        no_setup.mkdir()
        for folder in (
            self.repack(self.home), self.repack(self.home / "Downloads"), self.repack(self.downloads),
            self.repack(bottle.parent), several, no_setup,
        ):
            with self.subTest(folder=folder), self.assertRaisesRegex(RuntimeError, "not deleted"):
                self.pipeline.delete_repack(folder)
            self.assertTrue(folder.exists())


class MemoryLimitTests(unittest.TestCase):
    def test_only_an_installs_own_scope_is_changed(self) -> None:
        ours = ("app-flatpak-com.usebottles.bottles-12.scope", "gamecask-install-0a1b.scope")
        others = ("app-flatpak-org.mozilla.firefox-12.scope", "session-2.scope", "user.slice")
        for scope in (*ours, *others):
            with mock.patch("core.limits.Path.read_text", return_value=f"0::/user.slice/{scope}\n"), \
                 mock.patch("core.limits.subprocess.run", return_value=mock.Mock(returncode=0)) as run:
                self.assertEqual(limit_memory(1, "infinity"), scope in ours)
                self.assertEqual(run.called, scope in ours)


if __name__ == "__main__":
    unittest.main()
