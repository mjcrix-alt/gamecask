"""Matching games to the connected monitor: EDID, desktop reports, the chosen settings, Bottles."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import display
from core.bottles import BottlesManager
from core.display import Display, DisplayPlan, edid_supports_pq, plan_display


def _edid(pq: bool) -> bytes:
    """A base block plus a CTA-861 block whose HDR static metadata lists SDR, and PQ if `pq`."""
    base = bytearray(128)
    base[126] = 1
    cta = bytearray(128)
    cta[0], cta[1] = 0x02, 0x03
    hdr = bytes([0xE0 | 3, 6, 0x01 | (0x04 if pq else 0), 0x01])  # extended tag 6, 3 bytes
    cta[4:4 + len(hdr)] = hdr
    cta[2] = 4 + len(hdr)
    return bytes(base + cta)


MONITOR_4K = Display(connector="DP-3", width=3840, height=2160, refresh=240.0, scale=1.25,
                     hdr_capable=True, hdr_on=True)


class EdidTests(unittest.TestCase):
    def test_pq_found(self) -> None:
        self.assertTrue(edid_supports_pq(_edid(True)))

    def test_sdr_only(self) -> None:
        self.assertFalse(edid_supports_pq(_edid(False)))

    def test_no_extension_or_garbage(self) -> None:
        self.assertFalse(edid_supports_pq(bytes(128)))
        self.assertFalse(edid_supports_pq(b""))
        self.assertFalse(edid_supports_pq(bytes([0x02, 3, 200]) + bytes(253)))

    def test_real_monitor_if_present(self) -> None:
        edid = Path("/sys/class/drm/card1-DP-3/edid")
        if not edid.is_file() or not edid.read_bytes():
            self.skipTest("no monitor on DP-3")
        self.assertIsInstance(edid_supports_pq(edid.read_bytes()), bool)

    def test_connected_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, status in (("card1-DP-3", "connected"), ("card1-HDMI-A-1", "disconnected")):
                (root / name).mkdir()
                (root / name / "status").write_text(status + "\n")
                (root / name / "edid").write_bytes(_edid(True))
                (root / name / "modes").write_text("3840x2160\n1920x1080\n")
            found = display.connected_outputs(root)
            self.assertEqual(list(found), ["DP-3"])
            monitor = display._drm_display("DP-3", found["DP-3"], root)
            self.assertEqual((monitor.width, monitor.height, monitor.hdr_capable), (3840, 2160, True))


class SavedSetupTests(unittest.TestCase):
    XML = """<monitors version="2">
  <configuration><layoutmode>logical</layoutmode>
    <logicalmonitor><x>0</x><y>0</y><scale>1.25</scale><primary>yes</primary>
      <monitor><monitorspec><connector>DP-3</connector><vendor>LEN</vendor><product>P</product><serial>1</serial></monitorspec>
        <mode><width>3840</width><height>2160</height><rate>240.000</rate></mode><colormode>bt2100</colormode></monitor>
    </logicalmonitor></configuration>
  <configuration><logicalmonitor><scale>2</scale><primary>yes</primary>
      <monitor><monitorspec><connector>HDMI-1</connector></monitorspec><mode><width>1920</width><height>1080</height><rate>60</rate></mode></monitor>
  </logicalmonitor></configuration>
</monitors>"""

    def test_first_configuration_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monitors.xml"
            path.write_text(self.XML)
            monitor = display._saved_gnome_display(path)
        self.assertEqual((monitor.width, monitor.height, monitor.refresh, monitor.scale), (3840, 2160, 240.0, 1.25))
        self.assertTrue(monitor.hdr_on)

    def test_missing_or_broken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(display._saved_gnome_display(Path(tmp) / "none.xml"))
            bad = Path(tmp) / "bad.xml"
            bad.write_text("<monitors")
            self.assertIsNone(display._saved_gnome_display(bad))

    def test_monitor_off_uses_saved_setup(self) -> None:
        saved = Display(width=3840, height=2160, source="monitors.xml")
        with mock.patch.object(display, "connected_outputs", return_value={}), \
                mock.patch.object(display, "_mutter_display", return_value=None), \
                mock.patch.object(display, "_kde_display", return_value=None), \
                mock.patch.object(display, "_saved_gnome_display", return_value=saved):
            self.assertIs(display.detect_display(), saved)

    def test_edid_fills_in_hdr(self) -> None:
        reported = Display(connector="DP-3", width=3840, height=2160, source="kde")
        with mock.patch.object(display, "connected_outputs", return_value={"DP-3": _edid(True)}), \
                mock.patch.object(display, "_mutter_display", return_value=None), \
                mock.patch.object(display, "_kde_display", return_value=reported):
            self.assertTrue(display.detect_display().hdr_capable)

    def test_nothing_known(self) -> None:
        with mock.patch.object(display, "connected_outputs", return_value={}), \
                mock.patch.object(display, "_mutter_display", return_value=None), \
                mock.patch.object(display, "_kde_display", return_value=None), \
                mock.patch.object(display, "_saved_gnome_display", return_value=None):
            self.assertIsNone(display.detect_display())


class PlanTests(unittest.TestCase):
    def plan(self, monitor: Display | None = MONITOR_4K, **kw) -> DisplayPlan | None:
        args = dict(wayland_session=True, runner_has_wayland=True, nvidia=True, hdr_layer=True,
                    runner="GE-Proton11-16-x86_64", proton_runner="") | kw
        return plan_display(monitor, **args)

    def test_hdr_monitor_on_nvidia(self) -> None:
        plan = self.plan()
        self.assertTrue(plan.wayland and plan.hdr)
        self.assertEqual(plan.env, {"DXVK_HDR": "1", "ENABLE_HDR_WSI": "1"})
        self.assertEqual(plan.runner, "")
        self.assertIn("Wayland with HDR", plan.summary)

    def test_amd_needs_no_layer(self) -> None:
        plan = self.plan(nvidia=False, hdr_layer=False)
        self.assertTrue(plan.hdr)
        self.assertEqual(plan.env, {"DXVK_HDR": "1"})
        self.assertIn("ENABLE_HDR_WSI", plan.clear_env)

    def test_nvidia_without_layer_keeps_wayland(self) -> None:
        plan = self.plan(hdr_layer=False)
        self.assertTrue(plan.wayland)
        self.assertFalse(plan.hdr)
        self.assertEqual(set(plan.clear_env), {"DXVK_HDR", "ENABLE_HDR_WSI"})
        self.assertTrue(any("HdrWsi" in note for note in plan.notes))

    def test_fractional_scaling_moves_plain_wine_to_ge_proton(self) -> None:
        plan = self.plan(runner="soda-11.0-10", proton_runner="GE-Proton11-16-x86_64")
        self.assertEqual(plan.runner, "GE-Proton11-16-x86_64")
        self.assertTrue(plan.wayland and plan.hdr)

    def test_fractional_scaling_without_ge_proton_stays_on_x11(self) -> None:
        plan = self.plan(runner="soda-11.0-10")
        self.assertFalse(plan.wayland or plan.hdr)
        self.assertEqual(plan.runner, "")
        self.assertTrue(any("GE-Proton" in note for note in plan.notes))

    def test_integer_scaling_keeps_plain_wine(self) -> None:
        plan = self.plan(Display(width=3840, height=2160, scale=2.0), runner="soda-11.0-10")
        self.assertTrue(plan.wayland)
        self.assertEqual(plan.runner, "")

    def test_hdr_off_in_desktop(self) -> None:
        monitor = Display(width=3840, height=2160, refresh=240, scale=1.25, hdr_capable=True, hdr_on=False)
        plan = self.plan(monitor)
        self.assertTrue(plan.wayland)  # Still needed for the right resolution at 125%
        self.assertFalse(plan.hdr)
        self.assertTrue(any("off in the display settings" in note for note in plan.notes))

    def test_plain_monitor_at_100_percent_stays_on_x11(self) -> None:
        plan = self.plan(Display(width=1920, height=1080, refresh=60, scale=1.0), runner="soda-11.0-10")
        self.assertFalse(plan.wayland or plan.hdr)
        self.assertEqual((plan.notes, plan.runner), ([], ""))

    def test_game_chooses_x11(self) -> None:
        plan = self.plan(mode="x11")
        self.assertFalse(plan.wayland or plan.hdr)
        self.assertEqual(plan.env, {})

    def test_game_chooses_wayland_at_100_percent(self) -> None:
        plan = self.plan(Display(width=1920, height=1080, scale=1.0), runner="soda-11.0-10", mode="wayland")
        self.assertTrue(plan.wayland)
        self.assertFalse(plan.hdr)

    def test_x11_session(self) -> None:
        plan = self.plan(wayland_session=False)
        self.assertFalse(plan.wayland or plan.hdr)
        self.assertTrue(plan.notes)

    def test_old_wine(self) -> None:
        plan = self.plan(Display(width=3840, height=2160, scale=2.0), runner="wine-8", runner_has_wayland=False)
        self.assertFalse(plan.wayland or plan.hdr)
        self.assertTrue(any("Wayland driver" in note for note in plan.notes))

    def test_unknown_monitor_leaves_bottle_alone(self) -> None:
        self.assertIsNone(self.plan(None))


class BottleSettingsTests(unittest.TestCase):
    YML = """Arch: win64
Environment_Variables:
  FOO: "bar"
External_Programs: {}
Parameters:
    dxvk: true
    hdr: true
    wayland: true
    vkd3d: true
Runner: soda-11.0-10
"""
    USER_REG = """WINE REGISTRY Version 2

[Software\\Wine\\DllOverrides] 1
"dxgi"="native,builtin"

"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.bottle = Path(self.tmp.name)
        (self.bottle / "bottle.yml").write_text(self.YML)
        (self.bottle / "user.reg").write_text(self.USER_REG)
        self.manager = BottlesManager()
        self.calls: list = []

        def fake_edit(_name: str, params: str) -> None:
            self.calls.append(("params", params))
            text = (self.bottle / "bottle.yml").read_text()
            for pair in params.split(","):
                key, value = pair.split(":")
                text = text.replace(f"    {key}: {'true' if value == 'false' else 'false'}", f"    {key}: {value}")
            (self.bottle / "bottle.yml").write_text(text)

        def fake_registry(_name, _path, changes) -> None:
            self.calls.append(("registry", changes))
            value = changes[BottlesManager.DRIVERS_KEY]["Graphics"]
            text = self.USER_REG + (f'[Software\\\\Wine\\\\Drivers] 1\n"Graphics"="{value}"\n' if value else "")
            (self.bottle / "user.reg").write_text(text)

        def fake_cli(args, **_kw):
            self.calls.append(("cli", args))
            text = (self.bottle / "bottle.yml").read_text().replace("Runner: soda-11.0-10", f"Runner: {args[-1]}")
            (self.bottle / "bottle.yml").write_text(text)

        self.manager._edit_params = fake_edit  # type: ignore[method-assign]
        self.manager.apply_registry = fake_registry  # type: ignore[method-assign]
        self.manager._run_cli = fake_cli  # type: ignore[method-assign]
        self.manager.stop_bottle_wineserver = lambda *_a: None  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_reads_blocks(self) -> None:
        self.assertEqual(BottlesManager._yaml_block(self.bottle, "Environment_Variables"), {"FOO": "bar"})
        self.assertEqual(BottlesManager._yaml_block(self.bottle, "Parameters")["dxvk"], "true")
        self.assertEqual(BottlesManager._yaml_block(self.bottle, "Missing"), {})
        self.assertEqual(self.manager.runner_name(self.bottle), "soda-11.0-10")
        self.assertIsNone(BottlesManager._graphics_driver(self.bottle))

    def test_wayland_through_registry_not_bottles_options(self) -> None:
        plan = DisplayPlan(wayland=True, hdr=True, env={"DXVK_HDR": "1", "ENABLE_HDR_WSI": "1"},
                           runner="GE-Proton11-16-x86_64")
        self.assertTrue(self.manager.apply_display_plan("B", self.bottle, plan))
        params = BottlesManager._yaml_block(self.bottle, "Parameters")
        # Bottles' own options would drop Steam Input's variables for Proton versions
        self.assertEqual((params["wayland"], params["hdr"]), ("false", "false"))
        self.assertEqual(BottlesManager._graphics_driver(self.bottle), "wayland,x11")
        self.assertEqual(self.manager.runner_name(self.bottle), "GE-Proton11-16-x86_64")
        env = BottlesManager._yaml_block(self.bottle, "Environment_Variables")
        self.assertEqual(env, {"FOO": "bar", "DXVK_HDR": "1", "ENABLE_HDR_WSI": "1"})  # The user's own stays
        count = len(self.calls)
        self.assertFalse(self.manager.apply_display_plan("B", self.bottle, plan))
        self.assertEqual(len(self.calls), count)

    def test_back_to_x11(self) -> None:
        self.manager.apply_display_plan("B", self.bottle, DisplayPlan(wayland=True, hdr=True, env={"DXVK_HDR": "1"}))
        self.manager.apply_display_plan("B", self.bottle, DisplayPlan(clear_env=("DXVK_HDR", "ENABLE_HDR_WSI")))
        self.assertEqual(BottlesManager._yaml_block(self.bottle, "Environment_Variables"), {"FOO": "bar"})
        self.assertIsNone(BottlesManager._graphics_driver(self.bottle))

    def test_runner_wayland_driver(self) -> None:
        runner = self.bottle / "runner"
        (runner / "bin").mkdir(parents=True)
        with mock.patch.object(self.manager, "get_bottle_runner_bin_dir", return_value=runner / "bin"):
            self.assertFalse(self.manager.runner_has_wayland(self.bottle))
            (runner / "lib/wine/x86_64-unix").mkdir(parents=True)
            (runner / "lib/wine/x86_64-unix/winewayland.so").write_bytes(b"")
            self.assertTrue(self.manager.runner_has_wayland(self.bottle))

    def test_finds_or_copies_ge_proton(self) -> None:
        data = self.bottle / "data"
        (data / "runners").mkdir(parents=True)
        steam = self.bottle / "steam"
        for name in ("GE-Proton9-27", "GE-Proton11-16-x86_64", "GE-Proton10-3"):
            (steam / name / "files" / "bin").mkdir(parents=True)
            (steam / name / "files" / "bin" / "wine").write_text("")
        backend = mock.Mock(data_root=data)
        with mock.patch.object(self.manager, "get_backend", return_value=backend), \
                mock.patch.object(BottlesManager, "STEAM_TOOL_DIRS", (str(steam),)):
            self.assertEqual(self.manager.proton_runner(copy_from_steam=False), "")
            self.assertEqual(self.manager.proton_runner(copy_from_steam=True), "GE-Proton11-16-x86_64")
            self.assertTrue((data / "runners" / "GE-Proton11-16-x86_64" / "files" / "bin" / "wine").exists())
            self.assertEqual(self.manager.proton_runner(copy_from_steam=False), "GE-Proton11-16-x86_64")


class AllGamesTests(unittest.TestCase):
    """The start-up check over every game in the library."""

    def setUp(self) -> None:
        from core.config import ConfigManager
        from core.models import InstalledGame
        from core.pipeline import GamePipeline

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = ConfigManager(root / "cfg", root / "data", root / "state")
        self.bottles = []
        for name in ("A", "B"):
            path = root / "bottles" / name
            path.mkdir(parents=True)
            (path / "bottle.yml").write_text(BottleSettingsTests.YML)
            self.bottles.append(path)
        # Two games share Bottle A; one game's Bottle is gone
        for title, path in (("One", self.bottles[0]), ("Two", self.bottles[0]), ("Three", self.bottles[1]),
                            ("Gone", root / "bottles" / "Gone")):
            self.config.upsert_game(InstalledGame(title=title, bottle_name=path.name, bottle_path=str(path),
                                                  exe_path=str(path / f"{title}.exe")))
        self.pipeline = GamePipeline(self.config)
        self.manager = BottlesManager()
        self.manager.get_backend = mock.Mock()  # type: ignore[method-assign]
        self.manager.runner_has_wayland = mock.Mock(return_value=True)  # type: ignore[method-assign]
        self.manager.hdr_layer_ready = mock.Mock(return_value=True)  # type: ignore[method-assign]
        self.manager.proton_runner = mock.Mock(return_value="GE-Proton11-16-x86_64")  # type: ignore[method-assign]
        self.applied: list[str] = []
        self.manager.apply_display_plan = lambda name, _path, _plan: self.applied.append(name)  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_check(self, monitor: Display | None = MONITOR_4K):
        with mock.patch.object(self.pipeline, "make_bottles_manager", return_value=self.manager), \
                mock.patch.object(display, "detect_display", return_value=monitor), \
                mock.patch.object(display, "wayland_session", return_value=True), \
                mock.patch.object(display, "has_nvidia_gpu", return_value=True):
            return self.pipeline.match_display_for_all_games()

    def test_each_bottle_once(self) -> None:
        results = self.run_check()
        self.assertEqual(sorted(g.title for g, _ in results), ["One", "Three", "Two"])
        self.assertEqual(sorted(self.applied), ["A", "B"])
        self.assertTrue(all(plan.hdr and plan.runner == "GE-Proton11-16-x86_64" for _, plan in results))
        self.manager.hdr_layer_ready.assert_called_once_with(install=True)

    def test_a_game_choosing_x11_keeps_its_bottle_on_x11(self) -> None:
        game = next(g for g in self.config.games if g.title == "Three")
        game.display_mode = "x11"
        self.config.upsert_game(game)
        plans = {g.title: plan for g, plan in self.run_check()}
        self.assertFalse(plans["Three"].wayland)
        self.assertTrue(plans["One"].wayland)

    def test_running_game_is_left_for_next_time(self) -> None:
        running = str(self.bottles[1])
        with mock.patch("core.pipeline.processes_using",
                        side_effect=lambda paths: [(1, "game.exe")] if str(paths[0]) == running else []):
            results = self.run_check()
        self.assertEqual(sorted(g.title for g, _ in results), ["One", "Two"])
        self.assertEqual(self.applied, ["A"])

    def test_skipped_while_installing(self) -> None:
        self.pipeline._active_installer = object()
        self.assertEqual(self.run_check(), [])
        self.assertEqual(self.applied, [])

    def test_skipped_when_turned_off_or_unknown(self) -> None:
        self.assertEqual(self.run_check(None), [])
        self.config.settings.match_display = False
        self.assertEqual(self.run_check(), [])
        self.assertEqual(self.applied, [])


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.bottle = Path(self.tmp.name)
        (self.bottle / "bottle.yml").write_text("Parameters:\n    sync: fsync\n    dxvk: true\n")
        self.manager = BottlesManager()
        self.edits: list[str] = []
        self.manager._edit_params = lambda _n, params: self.edits.append(params)  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fsync_moves_to_ntsync_when_the_kernel_has_it(self) -> None:
        with mock.patch("core.bottles.os.path.exists", return_value=True):
            self.assertEqual(BottlesManager.game_sync(), "ntsync")
            self.assertTrue(self.manager.prefer_game_sync("B", self.bottle))
        self.assertEqual(self.edits, ["sync:ntsync"])

    def test_no_ntsync_in_kernel_keeps_fsync(self) -> None:
        with mock.patch("core.bottles.os.path.exists", return_value=False):
            self.assertEqual(BottlesManager.game_sync(), "fsync")
            self.assertFalse(self.manager.prefer_game_sync("B", self.bottle))
        self.assertEqual(self.edits, [])

    def test_other_choices_are_left_alone(self) -> None:
        (self.bottle / "bottle.yml").write_text("Parameters:\n    sync: esync\n")
        with mock.patch("core.bottles.os.path.exists", return_value=True):
            self.assertFalse(self.manager.prefer_game_sync("B", self.bottle))
