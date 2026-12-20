"""Tests for running setup.exe: temporary Bottle settings, resource limits, and muting."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from core.bottles import BottlesBackendInfo, BottlesError, BottlesManager
from core.installer import RepackInstaller, _PulseAudioMuter
from core.limits import cpu_prefix, physical_cores
from core.models import InstallMode, InstallRequest
from core.steam import SteamError, SteamManager


class InstallEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bottle = self.tmp / "bottles" / "G"
        (self.bottle / "drive_c").mkdir(parents=True)
        self.bottles = BottlesManager()
        self.bottles._backend_cache = BottlesBackendInfo("native", ("/x/cli",), self.bottle.parent, self.tmp)

    def test_registry_changes_are_batched_and_undone(self) -> None:
        calls: list[list[str]] = []
        files: list[str] = []

        def run_cli(args: list[str], **_kwargs: object) -> None:
            calls.append(args)
            if args[0] == "shell":
                files.append((self.bottle / "drive_c" / "gamecask.reg").read_text(encoding="utf-16"))

        options = {"mute_audio": True, "block_quicksfv": True, "desktop_res": "1280x720"}
        with mock.patch.object(self.bottles, "_run_cli", run_cli):
            self.bottles.prepare_for_setup("G", self.bottle, **options)
            self.bottles.restore_after_setup("G", self.bottle, **options)

        self.assertEqual([c[0] for c in calls], ["edit", "shell", "shell", "edit"])
        before, after = files
        self.assertIn('"vc_redist.x64.exe"=""', before)
        self.assertIn('"Audio"=""', before)
        self.assertIn('"Desktop"="Default"', before)
        self.assertIn('"vc_redist.x64.exe"=-', after)
        self.assertNotIn('=""', after)
        self.assertNotIn("winemenubuilder", after)
        self.assertIn("virtual_desktop:false", calls[-1][-1])
        self.assertEqual(list((self.bottle / "drive_c").iterdir()), [])

    def run_setup(self, **request: object) -> tuple[list[str], dict[str, str]]:
        setup = self.tmp / "setup.exe"
        setup.touch()
        installer = RepackInstaller(self.bottles)
        with mock.patch.multiple(
            self.bottles, prepare_for_setup=mock.DEFAULT, restore_after_setup=mock.DEFAULT,
            stop_bottle_wineserver=mock.DEFAULT,
        ), mock.patch.object(installer, "_run_and_monitor_unpack") as run:
            installer.run_repack_setup(
                InstallRequest("", str(setup), "G", "G", mode=InstallMode.MANUAL_VDESKTOP, **request),  # type: ignore[arg-type]
                "G", self.bottle,
            )
        return run.call_args.kwargs["cmd"], run.call_args.kwargs["env"]

    def test_limits_apply_only_when_chosen(self) -> None:
        command, _ = self.run_setup()
        self.assertEqual(command[0], "/x/cli")
        command, env = self.run_setup(max_cores=1, max_memory_gb=6)
        self.assertIn("MemoryHigh=6G", command)
        self.assertTrue(any(part.endswith("taskset") for part in command))
        self.assertTrue(env["WINE_CPU_TOPOLOGY"].startswith(("1:", "2:")))

    def test_cpu_limit_reaches_child_processes(self) -> None:
        cpus = subprocess.run(
            [*cpu_prefix(1), "sh", "-c", "sh -c nproc; nice"], capture_output=True, text=True, check=True
        ).stdout.split()
        self.assertEqual(cpus[0], str(len(physical_cores()[-1])))
        self.assertGreaterEqual(int(cpus[1]), 15)

    def test_only_the_installer_is_muted(self) -> None:
        def stream(number: int, name: str, binary: str) -> str:
            return (
                f'Sink Input #{number}\n\tMute: no\n\tProperties:\n\t\tapplication.name = "{name}"\n'
                f'\t\tapplication.process.binary = "{binary}"\n\t\tmedia.name = "/tmp/a.tmp innovation"\n\n'
            )

        listing = stream(1, "Firefox", "firefox") + stream(22, "setup.tmp", "wine64") + stream(3, "mpv", "mpv")
        self.assertEqual(_PulseAudioMuter.installer_streams(listing), ["22"])

    def test_early_cancel_is_not_forgotten(self) -> None:
        self.bottles._backend_cache = BottlesBackendInfo("native", ("/usr/bin/sleep",), self.bottle.parent, self.tmp)
        self.bottles.cancel_active()
        with self.assertRaisesRegex(BottlesError, "cancelled"):
            self.bottles.create_gaming_bottle("New")
        self.assertTrue(self.bottles.is_cancelled)

    def test_steam_that_stays_open_is_an_error(self) -> None:
        with mock.patch.object(SteamManager, "is_steam_running", return_value=True), \
             mock.patch("core.steam.subprocess"), \
             mock.patch("core.steam.time.sleep"), \
             mock.patch("core.steam.time.monotonic", side_effect=range(0, 1000, 10)):
            with self.assertRaisesRegex(SteamError, "did not close"):
                SteamManager.close_steam_gracefully()


if __name__ == "__main__":
    unittest.main()
