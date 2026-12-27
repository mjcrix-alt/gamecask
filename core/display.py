"""Find out what the connected display can do, and pick the Bottle settings that let games use it.

Under XWayland a fractionally scaled desktop shows games a made-up screen (a 4K monitor at 125%
looks like 6144x3456 at 117 Hz) and no HDR. Wine's own Wayland driver sees the real monitor, so
it is used when the X11 picture would be wrong or HDR is on.
"""

from __future__ import annotations

import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

DRM_DIR = Path("/sys/class/drm")
MONITORS_XML = Path(os.path.expanduser("~/.config/monitors.xml"))
HDR_LAYER = "org.freedesktop.Platform.VulkanLayer.HdrWsi"
NVIDIA_VENDOR = "0x10de"


@dataclass
class Display:
    """The monitor games should be shown on, as the desktop has it set up."""

    connector: str = ""
    name: str = ""
    width: int = 0
    height: int = 0
    refresh: float = 0.0
    scale: float = 1.0
    hdr_capable: bool = False  # The monitor takes HDR10 (PQ) signals
    hdr_on: bool = False       # HDR is switched on in the desktop's display settings
    source: str = ""           # Where this came from, for the log

    def describe(self) -> str:
        size = f"{self.width}x{self.height}" if self.width else "unknown size"
        rate = f" at {self.refresh:.0f} Hz" if self.refresh else ""
        hdr = ", HDR on" if self.hdr_on else ", HDR off" if self.hdr_capable else ""
        scale = f", {self.scale * 100:.0f}% scaling" if abs(self.scale - 1) > 0.01 else ""
        return f"{size}{rate}{scale}{hdr}"


@dataclass
class DisplayPlan:
    """The display settings for one Bottle."""

    wayland: bool = False
    hdr: bool = False
    env: dict[str, str] = field(default_factory=dict)  # Set in the Bottle; others are left alone
    clear_env: tuple[str, ...] = ()                     # Removed from the Bottle
    runner: str = ""                                    # Wine version to switch to, if any
    summary: str = ""
    notes: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------
# EDID
# ----------------------------------------------------------------------

def edid_supports_pq(edid: bytes) -> bool:
    """Whether an EDID's CTA-861 HDR static metadata block lists the PQ (HDR10) transfer."""
    for start in range(128, len(edid) - 127, 128):
        block = edid[start:start + 128]
        if block[0] != 0x02:
            continue
        end = min(block[2], 127)
        i = 4
        while 4 <= i < end:
            tag, length = block[i] >> 5, block[i] & 0x1F
            body = block[i + 1:i + 1 + length]
            # Extended tag 6: HDR static metadata. Bit 2 of the first byte is SMPTE ST 2084.
            if tag == 7 and len(body) >= 2 and body[0] == 6 and body[1] & 0x04:
                return True
            i += 1 + length
    return False


def connected_outputs(drm_dir: Path = DRM_DIR) -> dict[str, bytes]:
    """Connected monitors by connector name (e.g. DP-3), with their EDID."""
    found: dict[str, bytes] = {}
    for status in sorted(drm_dir.glob("card*-*/status")):
        try:
            if status.read_text().strip() != "connected":
                continue
            edid = (status.parent / "edid").read_bytes()
        except OSError:
            continue
        connector = status.parent.name.split("-", 1)[1]
        found[connector] = edid
    return found


def _drm_display(connector: str, edid: bytes, drm_dir: Path = DRM_DIR) -> Display:
    width = height = 0
    for modes in drm_dir.glob(f"card*-{connector}/modes"):
        first = modes.read_text().split("\n", 1)[0]
        if m := re.fullmatch(r"(\d+)x(\d+)\w*", first.strip()):
            width, height = int(m[1]), int(m[2])
        break
    return Display(connector=connector, width=width, height=height,
                   hdr_capable=edid_supports_pq(edid), source="drm")


# ----------------------------------------------------------------------
# What the desktop reports
# ----------------------------------------------------------------------

def _mutter_display() -> Display | None:
    """The primary monitor from GNOME (also GNOME Kiosk), with its real mode and HDR state."""
    try:
        from gi.repository import Gio

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync(
            "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
            "org.gnome.Mutter.DisplayConfig", "GetCurrentState",
            None, None, Gio.DBusCallFlags.NONE, 3000, None,
        ).unpack()
    except Exception:
        return None
    _serial, monitors, logical, _props = reply
    primary_spec, scale = None, 1.0
    for _x, _y, lscale, _transform, is_primary, specs, _lprops in logical:
        if is_primary or primary_spec is None:
            primary_spec, scale = (specs[0] if specs else None), lscale
    for spec, modes, props in monitors:
        if primary_spec is not None and tuple(spec) != tuple(primary_spec):
            continue
        current = next((m for m in modes if m[6].get("is-current")), None)
        if current is None:
            return None
        supported = list(props.get("supported-color-modes", []))
        return Display(
            connector=spec[0], name=str(props.get("display-name", "")),
            width=current[1], height=current[2], refresh=float(current[3]), scale=float(scale),
            hdr_capable=any(mode != 0 for mode in supported),
            hdr_on=int(props.get("color-mode", 0)) != 0,
            source="gnome",
        )
    return None


def _kde_display() -> Display | None:
    """The primary monitor from KDE Plasma's kscreen-doctor."""
    try:
        import json

        out = subprocess.run(["kscreen-doctor", "-j"], capture_output=True, text=True, timeout=5, check=True)
        outputs = json.loads(out.stdout).get("outputs", [])
    except Exception:
        return None
    enabled = [o for o in outputs if o.get("enabled") and o.get("connected")]
    enabled.sort(key=lambda o: (o.get("priority", 99) or 99))
    for output in enabled:
        mode = next((m for m in output.get("modes", []) if m.get("id") == output.get("currentModeId")), None)
        if not mode:
            continue
        caps = output.get("capabilities", 0)
        return Display(
            connector=output.get("name", ""), width=mode["size"]["width"], height=mode["size"]["height"],
            refresh=float(mode.get("refreshRate", 0)), scale=float(output.get("scale", 1) or 1),
            hdr_capable=bool(caps & 0x40) or bool(output.get("hdr") is not None and output.get("hdr")),
            hdr_on=bool(output.get("hdr")), source="kde",
        )
    return None


def _saved_gnome_display(path: Path = MONITORS_XML) -> Display | None:
    """GNOME's saved monitor setup: used while the monitor is switched off (no monitor connected)."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    for config in root.findall("configuration"):
        for logical in config.findall("logicalmonitor"):
            if logical.findtext("primary", "no") != "yes":
                continue
            monitor = logical.find("monitor")
            mode = monitor.find("mode") if monitor is not None else None
            if mode is None:
                continue
            color = monitor.findtext("colormode", "default")
            return Display(
                connector=monitor.findtext("monitorspec/connector", ""),
                width=int(mode.findtext("width", "0")), height=int(mode.findtext("height", "0")),
                refresh=float(mode.findtext("rate", "0")), scale=float(logical.findtext("scale", "1")),
                hdr_capable=color != "default", hdr_on=color != "default", source="monitors.xml",
            )
        break  # The first configuration is the most recently used one
    return None


def detect_display() -> Display | None:
    """The monitor games will be shown on, or None if nothing can be found out."""
    outputs = connected_outputs()
    display = _mutter_display() or _kde_display()
    if display is None and not outputs:
        return _saved_gnome_display()
    if display is None:
        connector, edid = next(iter(outputs.items()))
        display = _drm_display(connector, edid)
    # The monitor's own data says whether it takes HDR10, even if the desktop doesn't
    if edid := outputs.get(display.connector):
        display.hdr_capable = display.hdr_capable or edid_supports_pq(edid)
    return display


def wayland_session() -> bool:
    return os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))


def has_nvidia_gpu(drm_dir: Path = DRM_DIR) -> bool:
    for vendor in drm_dir.glob("card[0-9]*/device/vendor"):
        try:
            if vendor.read_text().strip().lower() == NVIDIA_VENDOR:
                return True
        except OSError:
            continue
    return False


# ----------------------------------------------------------------------
# The HDR layer NVIDIA needs on Wayland
# ----------------------------------------------------------------------

def flatpak_layer_branch(app_id: str = "com.usebottles.bottles") -> str:
    """The Vulkan layer branch (e.g. 25.08) that fits a Flatpak app's runtime."""
    try:
        runtime = subprocess.run(["flatpak", "info", "--show-runtime", app_id],
                                 capture_output=True, text=True, timeout=10, check=True).stdout.strip()
        meta = subprocess.run(["flatpak", "info", "-m", runtime],
                              capture_output=True, text=True, timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\[Extension org\.freedesktop\.Platform\.VulkanLayer\]\s*\nversion\s*=\s*(\S+)", meta)
    return m[1] if m else ""


def flatpak_hdr_layer_installed(branch: str) -> bool:
    if not branch:
        return False
    try:
        return subprocess.run(["flatpak", "info", f"{HDR_LAYER}//{branch}"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def install_flatpak_hdr_layer(branch: str) -> bool:
    """Install the HDR layer for this user from Flathub. Returns whether it is installed now."""
    if not branch:
        return False
    for scope in ("--user", "--system"):
        try:
            subprocess.run(["flatpak", "install", scope, "-y", "--noninteractive", "flathub", f"{HDR_LAYER}//{branch}"],
                           capture_output=True, timeout=600)
        except (OSError, subprocess.SubprocessError):
            continue
        if flatpak_hdr_layer_installed(branch):
            return True
    return False


# ----------------------------------------------------------------------
# Choosing the settings
# ----------------------------------------------------------------------

DISPLAY_MODES = ("auto", "wayland", "x11")


def is_proton_runner(name: str) -> bool:
    return "proton" in name.lower()


def plan_display(
    display: Display | None,
    *,
    wayland_session: bool,
    runner_has_wayland: bool,
    nvidia: bool,
    hdr_layer: bool,
    runner: str = "",
    proton_runner: str = "",
    mode: str = "auto",
) -> DisplayPlan | None:
    """The Bottle settings for `display`, or None to leave a Bottle as it is (nothing known).

    `runner` is the Bottle's Wine version, `proton_runner` a GE-Proton one that can be switched to.
    `mode` is the game's own choice: "auto", "wayland" (Wayland, with HDR if the monitor has it on)
    or "x11".
    """
    if display is None:
        return None
    hdr_wanted = display.hdr_capable and display.hdr_on
    scaled = abs(display.scale - 1.0) > 0.01
    # XWayland only shows games the real screen at 100% scaling, and never passes HDR
    wanted = (scaled or hdr_wanted) if mode == "auto" else mode == "wayland"
    plan = DisplayPlan()
    if wanted and not wayland_session:
        plan.notes.append("The desktop isn't a Wayland session, so games see the X11 screen and no HDR.")
        wanted = False
    # At fractional scaling (125%, 150%…) plain Wine shows a game's picture larger than the
    # screen in its Wayland mode. GE-Proton sizes it right.
    fractional = abs(display.scale - round(display.scale)) > 0.01
    if wanted and fractional and not is_proton_runner(runner):
        if proton_runner:
            plan.runner = proton_runner
        else:
            plan.notes.append(
                "At this scaling only GE-Proton shows Wayland games at the right size, and none was found, "
                "so the game stays on X11."
            )
            wanted = False
    elif wanted and not runner_has_wayland:
        plan.notes.append("The Bottle's Wine version has no Wayland driver, so the game stays on X11.")
        wanted = False
    plan.wayland = wanted
    plan.hdr = wanted and hdr_wanted and (hdr_layer or not nvidia)
    if plan.hdr:
        plan.env["DXVK_HDR"] = "1"
        if nvidia:
            plan.env["ENABLE_HDR_WSI"] = "1"
    plan.clear_env = tuple(key for key in ("DXVK_HDR", "ENABLE_HDR_WSI") if key not in plan.env)

    plan.summary = f"{display.describe()}: " + (
        "Wayland with HDR" if plan.hdr else "Wayland" if plan.wayland else "X11"
    ) + (f" (switching to {plan.runner})" if plan.runner else "")
    if display.hdr_capable and not display.hdr_on:
        plan.notes.append("The monitor supports HDR, but it is off in the display settings.")
    if plan.wayland and hdr_wanted and not plan.hdr:
        plan.notes.append("HDR needs the HdrWsi Vulkan layer on NVIDIA, and it couldn't be installed.")
    return plan
