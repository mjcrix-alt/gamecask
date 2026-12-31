"""Steam Input Controller Layout Generator & AppID Linker (L4/L5/R4/R5 Back Paddles).

Generates a custom Valve Steam Input VDF v3 Gamepad (XInput) configuration with the four
rear grip/paddle buttons pre-mapped:
  - L4 (`button_back_left_upper`)  -> A (`xinput_button A`)
  - L5 (`button_back_left`)        -> X (`xinput_button X`)
  - R4 (`button_back_right_upper`) -> B (`xinput_button B`)
  - R5 (`button_back_right`)       -> Y (`xinput_button Y`)

Installs the template into `~/.local/share/Steam/controller_base/templates/` AND pre-links
it for the Non-Steam shortcut across:
  1. `Steam/steamapps/common/Steam Controller Configs/<steam_id>/config/<app_key>/`
     (Non-Steam games in modern Steam resolve per-game layouts by lowercase `AppName` key as
     well as `<appid_32>`!) A controller with its own `configset_<serial>.vdf` reads
     `<app_key>/<serial>.vdf` instead of the shared `controller_*.vdf` files.
  2. `configset_controller_neptune.vdf`, `configset_controller_triton.vdf`,
     `configset_controller_xboxone.vdf`, and `configset_controller_generic.vdf`
  3. `userdata/<steam_id>/config/localconfig.vdf` (`UseSteamControllerConfig = "1"` + template)
"""

from __future__ import annotations

from dataclasses import dataclass
import glob
from pathlib import Path
import re
import shutil

from core.vdf_compat import (
    atomic_write_text,
    create_bak_backup,
    text_dumps,
    text_loads,
)

TEMPLATE_FILENAME = "controller_neptune_gamecask_paddles.vdf"
GENERIC_TEMPLATE_FILENAME = "gamecask_gamepad_paddles.vdf"

# Back-paddle mapping specification:
#   Steam Input VDF input key -> XInput button binding
REAR_PADDLE_BINDINGS: dict[str, str] = {
    "button_back_left_upper": "xinput_button A",   # L4 -> A (button_A)
    "button_back_left": "xinput_button X",         # L5 -> X (button_X)
    "button_back_right_upper": "xinput_button B",  # R4 -> B (button_B)
    "button_back_right": "xinput_button Y",        # R5 -> Y (button_Y)
}


def _read_vdf_for_update(path: Path, root_key: str) -> dict | None:
    """Read a Steam text VDF that is about to be rewritten.

    Returns `{}` if the file is missing or empty, or None if it has content we cannot fully
    read. Callers must leave the file alone on None: rewriting it would lose the user's data.
    """
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return {}
        data = text_loads(text)
    except Exception:
        return None
    return data if isinstance(data.get(root_key), dict) else None


@dataclass(frozen=True)
class ControllerSetupResult:
    """Paths written during controller layout generation and Steam linking."""

    template_path: Path
    autosave_dir: Path | None
    updated_configsets: list[Path]
    updated_localconfig: Path | None


def sanitize_steam_controller_app_key(app_name: str) -> str:
    """Convert a Non-Steam shortcut `AppName` into the lowercase folder/configset key Steam uses."""
    # Steam lowercases AppName and strips path separators
    cleaned = app_name.strip().lower().replace("/", "").replace("\\", "")
    return cleaned or "nonsteamgame"


def controller_type_for_serial(cfg_root: Path, serial: str) -> str | None:
    """The Steam Input type of the controller with this serial number, or None if unknown.

    Taken from a layout Steam has saved for that controller. Without one, only the Steam
    Controller is recognised, by its serial number.
    """
    for layout in sorted(cfg_root.glob(f"*/{glob.escape(serial)}.vdf")):
        try:
            text = layout.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if match := re.search(r'"controller_type"\s+"(controller_\w+)"', text):
            return match.group(1)
    return "controller_triton" if serial.startswith("FXA") else None


def _dpad(prefix: str, *, upper: bool) -> dict[str, str]:
    names = {"dpad_north": "up", "dpad_south": "down", "dpad_east": "right", "dpad_west": "left"}
    return {
        key: f"xinput_button {(prefix + name).upper() if upper else prefix + name}" for key, name in names.items()
    }


# Each Steam Input group: (id, mode, {input: binding}, activator, settings)
_GAMEPAD_GROUPS: tuple[tuple[str, str, dict[str, str], str, dict[str, str]], ...] = (
    ("0", "four_buttons", {f"button_{b}": f"xinput_button {b.upper()}" for b in "abxy"}, "Full_Press", {}),
    ("1", "dpad", _dpad("dpad_", upper=False), "Full_Press", {}),
    ("2", "joystick_move", {"click": "xinput_button JOYSTICK_RIGHT"}, "Soft_Press", {}),
    (
        "3", "joystick_move", {"click": "xinput_button JOYSTICK_LEFT"}, "Full_Press",
        {"deadzone_inner_radius": "7199"},
    ),
    ("4", "trigger", {}, "Full_Press", {"output_trigger": "1"}),
    ("5", "trigger", {}, "Full_Press", {"output_trigger": "2"}),
    ("8", "joystick_move", {"click": "xinput_button JOYSTICK_RIGHT"}, "Full_Press", {}),
    ("9", "dpad", _dpad("dpad_", upper=True), "Full_Press", {"requires_click": "0"}),
    ("12", "mouse_joystick", {"click": "xinput_button JOYSTICK_RIGHT"}, "Soft_Press", {}),
    (
        "7",
        "switches",
        {
            "button_escape": "xinput_button start",
            "button_menu": "xinput_button select",
            "left_bumper": "xinput_button shoulder_left",
            "right_bumper": "xinput_button shoulder_right",
            **REAR_PADDLE_BINDINGS,
        },
        "Full_Press",
        {},
    ),
)


def _block(name: str, body: str, depth: int) -> str:
    tabs = "\t" * depth
    return f'{tabs}"{name}"\n{tabs}{{\n{body}{tabs}}}\n'


def _group_vdf(
    group_id: str, mode: str, inputs: dict[str, str], activator: str, settings: dict[str, str]
) -> str:
    buttons = ""
    for name, binding in inputs.items():
        body = "\t" * 7 + f'"binding"\t\t"{binding}, , "\n'
        for depth, key in ((6, "bindings"), (5, activator), (4, "activators"), (3, name)):
            body = _block(key, body, depth)
        buttons += body
    body = f'\t\t"id"\t\t"{group_id}"\n\t\t"mode"\t\t"{mode}"\n' + _block("inputs", buttons, 2)
    if settings:
        body += _block("settings", "".join(f'\t\t\t"{k}"\t\t"{v}"\n' for k, v in settings.items()), 2)
    return _block("group", body, 1)


def build_gamepad_paddles_vdf(
    *,
    controller_type: str = "controller_neptune",
    title: str = "Gamepad + Back Paddles (L4=A, L5=X, R4=B, R5=Y)",
    progenitor: str = "",
    autosave_url: str = "",
) -> str:
    """Generate a complete, authentic Steam Input VDF v3 Gamepad (XInput) configuration
    with standard XInput sticks, triggers, bumpers, D-Pad, trackpad joystick/mouse-joystick,
    and L4->A, L5->X, R4->B, R5->Y back grip bindings.
    """
    extra_headers = ""
    if progenitor:
        extra_headers += f'\t"progenitor"\t\t"{progenitor}"\n'
    if autosave_url:
        extra_headers += f'\t"url"\t\t"{autosave_url}"\n'
    if controller_type == "controller_triton":
        extra_headers += '\t"controller_caps"\t\t"1097187327"\n'

    groups = "".join(_group_vdf(*group) for group in _GAMEPAD_GROUPS)
    return f""""controller_mappings"
{{
\t"version"\t\t"3"
\t"revision"\t\t"2"
\t"title"\t\t"{title}"
\t"description"\t\t"Standard XInput Gamepad layout with rear paddles pre-mapped: L4->A, L5->X, R4->B, R5->Y."
\t"controller_type"\t\t"{controller_type}"
{extra_headers}\t"major_revision"\t\t"0"
\t"minor_revision"\t\t"0"
\t"localization"
\t{{
\t\t"english"
\t\t{{
\t\t\t"title"\t\t"{title}"
\t\t\t"description"\t\t"Standard XInput Gamepad with rear grip buttons mapped: L4=button_A, L5=button_X, R4=button_B, R5=button_Y."
\t\t}}
\t}}
{groups}\t"preset"
\t{{
\t\t"id"\t\t"0"
\t\t"name"\t\t"Default"
\t\t"group_source_bindings"
\t\t{{
\t\t\t"7"\t\t"switch active"
\t\t\t"0"\t\t"button_diamond active"
\t\t\t"1"\t\t"left_trackpad active"
\t\t\t"2"\t\t"right_trackpad inactive"
\t\t\t"12"\t\t"right_trackpad active"
\t\t\t"3"\t\t"joystick active"
\t\t\t"4"\t\t"left_trigger active"
\t\t\t"5"\t\t"right_trigger active"
\t\t\t"8"\t\t"right_joystick active"
\t\t\t"9"\t\t"dpad active"
\t\t}}
\t}}
\t"settings"
\t{{
\t\t"left_trackpad_mode"\t\t"0"
\t\t"right_trackpad_mode"\t\t"0"
\t}}
}}
"""


def patch_existing_steam_template_paddles(base_vdf_text: str) -> str:
    """Patch an official Steam `controller_*_gamepad*.vdf` template in-place so all
    original localization and trackpad/flickstick presets are preserved while mapping:
      - L4 (`button_back_left_upper`)  -> `xinput_button A`
      - L5 (`button_back_left`)        -> `xinput_button X`
      - R4 (`button_back_right_upper`) -> `xinput_button B`
      - R5 (`button_back_right`)       -> `xinput_button Y`
    """
    patched = base_vdf_text
    for button_key, xinput_target in REAR_PADDLE_BINDINGS.items():
        # Match `"<button_key>" { "activators" { "Full_Press" { "bindings" { ... } } } }`
        pattern = re.compile(
            rf'("{re.escape(button_key)}"\s*\{{[^{{}}]*?"activators"\s*\{{[^{{}}]*?"Full_Press"\s*\{{[^{{}}]*?"bindings"\s*\{{)([^{{}}]*?)(\}})',
            re.DOTALL,
        )
        if pattern.search(patched):
            patched = pattern.sub(
                rf'\1\n\t\t\t\t\t\t\t"binding"\t\t"{xinput_target}, , "\n\t\t\t\t\t\t\3',
                patched,
                count=1,
            )
    return patched


class SteamControllerConfigurator:
    """Installs the L4/L5/R4/R5 Gamepad template and assigns it to Non-Steam shortcuts."""

    def __init__(self, steam_dir: Path) -> None:
        self.steam_dir = steam_dir

    @property
    def templates_dir(self) -> Path:
        return self.steam_dir / "controller_base" / "templates"

    def controller_configs_root(self, steam_user_id: str) -> Path:
        return (
            self.steam_dir
            / "steamapps"
            / "common"
            / "Steam Controller Configs"
            / steam_user_id
            / "config"
        )

    def install_templates(self) -> Path:
        """Write custom L4/L5/R4/R5 Gamepad `.vdf` templates into `controller_base/templates/`."""
        self.templates_dir.mkdir(parents=True, exist_ok=True)

        # If Valve's official `controller_neptune_gamepad_joystick.vdf` exists locally, enrich it
        # while always guaranteeing all 4 back paddles are present and mapped.
        official_neptune = self.templates_dir / "controller_neptune_gamepad_joystick.vdf"
        if official_neptune.is_file():
            raw = official_neptune.read_text(encoding="utf-8", errors="replace")
            if all(k in raw for k in REAR_PADDLE_BINDINGS):
                neptune_vdf = patch_existing_steam_template_paddles(raw)
            else:
                neptune_vdf = build_gamepad_paddles_vdf(controller_type="controller_neptune")
        else:
            neptune_vdf = build_gamepad_paddles_vdf(controller_type="controller_neptune")

        neptune_dest = self.templates_dir / TEMPLATE_FILENAME
        generic_dest = self.templates_dir / GENERIC_TEMPLATE_FILENAME
        xbox_dest = self.templates_dir / "controller_xboxone_gamecask_paddles.vdf"

        atomic_write_text(neptune_dest, neptune_vdf)
        atomic_write_text(generic_dest, build_gamepad_paddles_vdf(controller_type="controller_generic"))
        atomic_write_text(xbox_dest, build_gamepad_paddles_vdf(controller_type="controller_xboxone"))
        return neptune_dest

    def assign_layout_to_shortcut(
        self,
        *,
        steam_user_id: str,
        app_name: str,
        appid_32: int,
        localconfig_path: Path,
    ) -> ControllerSetupResult:
        """Install template and link it to `app_name` / `appid_32` in Steam's controller configsets
        and `localconfig.vdf` (creating `.bak` backups first).
        """
        template_path = self.install_templates()
        app_key = sanitize_steam_controller_app_key(app_name)
        appid_key = str(appid_32)

        cfg_root = self.controller_configs_root(steam_user_id)
        cfg_root.mkdir(parents=True, exist_ok=True)

        # 1. Write pre-baked autosave layouts for both `<app_key>` (how Steam names Non-Steam
        #    controller directories, e.g. `shproto/controller_neptune.vdf`) and `<appid_32>`.
        app_autosave_dir = cfg_root / app_key
        app_autosave_dir.mkdir(parents=True, exist_ok=True)

        neptune_autosave_file = app_autosave_dir / "controller_neptune.vdf"
        triton_vdf = build_gamepad_paddles_vdf(
            controller_type="controller_triton",
            progenitor=f"default://{app_key}",
            autosave_url=f"autosave://{neptune_autosave_file}",
        )
        atomic_write_text(neptune_autosave_file, triton_vdf)
        atomic_write_text(
            app_autosave_dir / "controller_xboxone.vdf",
            build_gamepad_paddles_vdf(controller_type="controller_xboxone"),
        )
        atomic_write_text(
            app_autosave_dir / "controller_generic.vdf",
            build_gamepad_paddles_vdf(controller_type="controller_generic"),
        )

        # Also mirror under `<appid_32>` folder for AppID-indexed controller lookups
        appid_autosave_dir = cfg_root / appid_key
        appid_autosave_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(appid_autosave_dir / "controller_neptune.vdf", triton_vdf)

        # 2. Link in `configset_controller_*.vdf` files under Steam Controller Configs
        updated_configsets: list[Path] = []
        target_configsets = [
            "configset_controller_neptune.vdf",
            "configset_controller_triton.vdf",
            "configset_controller_xboxone.vdf",
            "configset_controller_generic.vdf",
        ]
        # Also include any hardware-specific serial configsets already present (e.g. configset_FXA*.vdf)
        for existing_cs in sorted(cfg_root.glob("configset_*.vdf")):
            if existing_cs.name not in target_configsets:
                target_configsets.append(existing_cs.name)

        for cs_name in target_configsets:
            cs_path = cfg_root / cs_name
            if not cs_path.is_file() and not cs_name.startswith("configset_controller_"):
                continue
            data = _read_vdf_for_update(cs_path, "controller_config")
            if data is None:
                continue
            if not cs_name.startswith("configset_controller_"):
                # The entry below makes Steam load `<app_key>/<serial>.vdf` for this controller.
                # Without that file it falls back to a layout with no back buttons.
                serial = cs_path.stem.removeprefix("configset_")
                layout = app_autosave_dir / f"{serial}.vdf"
                controller_type = controller_type_for_serial(cfg_root, serial)
                if controller_type and not layout.exists():  # Keep a layout the user has changed
                    atomic_write_text(layout, build_gamepad_paddles_vdf(
                        controller_type=controller_type, autosave_url=f"autosave://{layout}",
                    ))
            create_bak_backup(cs_path)
            root_block = data.setdefault("controller_config", {})
            # Register both lowercase AppName key (Steam's canonical Non-Steam key) and numeric AppID
            for key in (app_key, appid_key):
                root_block[key] = {"autosave": "1", "template": TEMPLATE_FILENAME}
            atomic_write_text(cs_path, text_dumps(data))
            updated_configsets.append(cs_path)

        # 3. Link in `userdata/<steam_id>/config/localconfig.vdf` so Steam Input is explicitly enabled
        localconfig_path.parent.mkdir(parents=True, exist_ok=True)
        lc_data = _read_vdf_for_update(localconfig_path, "UserLocalConfigStore")
        if lc_data is not None:
            create_bak_backup(localconfig_path)
            block = lc_data
            for key in ("UserLocalConfigStore", "apps", appid_key):
                if not isinstance(block.get(key), dict):
                    block[key] = {}
                block = block[key]
            # "1" / "2" enables Steam Input per-app (whereas "0" disables Steam Input)
            block["UseSteamControllerConfig"] = "1"
            block["SteamControllerRumble"] = "-1"
            block["ControllerConfiguration"] = {"template": TEMPLATE_FILENAME}
            atomic_write_text(localconfig_path, text_dumps(lc_data))

        return ControllerSetupResult(
            template_path=template_path,
            autosave_dir=app_autosave_dir,
            updated_configsets=updated_configsets,
            updated_localconfig=None if lc_data is None else localconfig_path,
        )

    def remove_shortcut_layout(
        self,
        *,
        steam_user_id: str,
        app_name: str,
        appid_32: int,
        localconfig_path: Path,
    ) -> None:
        """Clean up per-game controller autosave folders and configset entries on uninstall."""
        app_key = sanitize_steam_controller_app_key(app_name)
        appid_key = str(appid_32)
        cfg_root = self.controller_configs_root(steam_user_id)

        if cfg_root.is_dir():
            for sub in (cfg_root / app_key, cfg_root / appid_key):
                if sub.is_dir():
                    shutil.rmtree(sub, ignore_errors=True)

            for cs_path in sorted(cfg_root.glob("configset_*.vdf")):
                try:
                    data = text_loads(cs_path.read_text(encoding="utf-8"))
                    root_block = data.get("controller_config")
                    if isinstance(root_block, dict) and (
                        app_key in root_block or appid_key in root_block
                    ):
                        create_bak_backup(cs_path)
                        root_block.pop(app_key, None)
                        root_block.pop(appid_key, None)
                        atomic_write_text(cs_path, text_dumps(data))
                except Exception:
                    continue

        if localconfig_path.is_file():
            try:
                lc_data = text_loads(localconfig_path.read_text(encoding="utf-8"))
                store = lc_data.get("UserLocalConfigStore")
                apps_block = store.get("apps") if isinstance(store, dict) else None
                if isinstance(apps_block, dict) and appid_key in apps_block:
                    create_bak_backup(localconfig_path)
                    apps_block.pop(appid_key, None)
                    atomic_write_text(localconfig_path, text_dumps(lc_data))
            except Exception:
                pass
