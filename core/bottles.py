"""Bottles CLI detection, isolated Gaming Bottle creation, dependency & registry management."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Callable
import urllib.request

from core.models import DEFAULT_BASELINE_DEPS

FLATPAK_BOTTLES_ID = "com.usebottles.bottles"

# Executables bundled with game installers that we block during headless setup so they
# never override Bottles' clean dependencies or pop up interactive verification windows.
HEADLESS_BLOCKED_EXES: tuple[str, ...] = (
    "dxsetup.exe",
    "dxwebsetup.exe",
    "vcredist_x64.exe",
    "vcredist_x86.exe",
    "vc_redist.x64.exe",
    "vc_redist.x86.exe",
    "vcredist2015_2017_2019_2022_x64.exe",
    "vcredist2015_2017_2019_2022_x86.exe",
    "dotnetfx35.exe",
    "dotnetfx35setup.exe",
    "ndp48-x86-x64-allos-enu.exe",
    "oalinst.exe",
    "physx.exe",
)


@dataclass(frozen=True)
class BottlesBackendInfo:
    """Describes the detected `bottles-cli` execution backend."""

    kind: str  # "native" | "flatpak"
    base_cmd: tuple[str, ...]
    bottles_root: Path
    data_root: Path
    version: str = ""

    @property
    def is_flatpak(self) -> bool:
        return self.kind == "flatpak"

    @property
    def display_label(self) -> str:
        if self.is_flatpak:
            return f"Flatpak ({FLATPAK_BOTTLES_ID}) {self.version}".strip()
        return f"Native ({self.base_cmd[0]}) {self.version}".strip()


class BottlesError(RuntimeError):
    """Raised when a Bottles CLI operation fails."""


class BottleUnavailableError(BottlesError):
    """Raised when a Bottle's files are on a drive that is not connected."""


class BottlesManager:
    """High-level wrapper around native or Flatpak `bottles-cli`."""

    # Detecting Bottles takes over a second, so remember the result for the whole session
    _detected: dict[str, BottlesBackendInfo] = {}

    def __init__(self, preferred_backend: str = "auto") -> None:
        self.preferred_backend = preferred_backend
        self._backend_cache: BottlesBackendInfo | None = None
        self._active_cli_proc: subprocess.Popen[str] | None = None
        self._cancelled = False

    def cancel_active(self) -> None:
        """Terminate any active streaming `bottles-cli` subprocess (e.g., `bottles-cli new`)."""
        self._cancelled = True
        proc = self._active_cli_proc
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    # ------------------------------------------------------------------
    # Backend Detection
    # ------------------------------------------------------------------

    @staticmethod
    def _query_cli(base_cmd: tuple[str, ...]) -> tuple[str, str]:
        """The version and Bottles folder that `bottles-cli` reports."""

        def ask(*args: str) -> str:
            proc = subprocess.run([*base_cmd, *args], capture_output=True, text=True, timeout=20, check=False)
            return proc.stdout.strip() or (proc.stderr.strip() if args == ("--version",) else "")

        # Each call takes about half a second, so make them together
        with ThreadPoolExecutor(2) as pool:
            version = pool.submit(ask, "--version")
            folder = pool.submit(ask, "info", "bottles-path")
            return version.result(), folder.result()

    @classmethod
    def _probe(cls, kind: str, base_cmd: tuple[str, ...], default_root: Path) -> BottlesBackendInfo | None:
        try:
            version, folder = cls._query_cli(base_cmd)
        except (OSError, subprocess.SubprocessError):
            return None
        root = Path(folder) if folder else default_root
        return BottlesBackendInfo(kind, base_cmd, bottles_root=root, data_root=root.parent, version=version)

    @classmethod
    def _probe_native(cls) -> BottlesBackendInfo | None:
        cli = shutil.which("bottles-cli")
        if not cli:
            return None
        return cls._probe("native", (cli,), Path.home() / ".local" / "share" / "bottles" / "bottles")

    @classmethod
    def _probe_flatpak(cls) -> BottlesBackendInfo | None:
        flatpak = shutil.which("flatpak")
        if not flatpak:
            return None
        try:
            installed = subprocess.run(
                [flatpak, "info", FLATPAK_BOTTLES_ID], capture_output=True, timeout=10, check=False
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return None
        if not installed:
            return None
        return cls._probe(
            "flatpak",
            (flatpak, "run", "--command=bottles-cli", FLATPAK_BOTTLES_ID),
            Path.home() / ".var" / "app" / FLATPAK_BOTTLES_ID / "data" / "bottles" / "bottles",
        )

    def get_backend(self) -> BottlesBackendInfo:
        if self._backend_cache is not None:
            return self._backend_cache

        pref = (self.preferred_backend or "auto").lower()
        if pref in self._detected:
            self._backend_cache = self._detected[pref]
            return self._backend_cache

        if pref == "native":
            backend = self._probe_native()
            if not backend:
                raise BottlesError(
                    "Native `bottles-cli` was selected in Settings, but `/usr/bin/bottles-cli` was not found."
                )
        elif pref == "flatpak":
            backend = self._probe_flatpak()
            if not backend:
                raise BottlesError(
                    f"Flatpak Bottles ({FLATPAK_BOTTLES_ID}) was selected in Settings, but it is not installed."
                )
        else:
            # Auto-detect: check both; if only one exists use it, if both exist prefer whichever
            # already has configured runners/bottles (defaulting to native on Fedora).
            native = self._probe_native()
            flatpak = self._probe_flatpak()
            if native and flatpak:
                native_runners, flatpak_runners = (
                    any((b.data_root / "runners").glob("*")) for b in (native, flatpak)
                )
                backend = flatpak if (flatpak_runners and not native_runners) else native
            else:
                backend = native or flatpak

        if not backend:
            raise BottlesError(
                "Neither native `bottles-cli` nor Flatpak `com.usebottles.bottles` was detected.\n"
                "Install Bottles via `sudo dnf install bottles` or `flatpak install flathub com.usebottles.bottles`."
            )

        self._backend_cache = self._detected[pref] = backend
        return backend

    # ------------------------------------------------------------------
    # Command Construction & Execution
    # ------------------------------------------------------------------

    def build_cli_command(
        self,
        cli_args: list[str],
        *,
        extra_ro_paths: list[Path] | None = None,
        disable_wayland: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> list[str]:
        """Construct the exact `bottles-cli` or `flatpak run` argv list."""
        backend = self.get_backend()
        if not backend.is_flatpak:
            return [*backend.base_cmd, *cli_args]

        flatpak_bin = backend.base_cmd[0]
        cmd: list[str] = [flatpak_bin, "run"]
        if disable_wayland:
            cmd.extend(["--nosocket=wayland", "--socket=x11"])
        for p in extra_ro_paths or []:
            resolved = p.resolve()
            cmd.append(f"--filesystem={resolved if resolved.is_dir() else resolved.parent}:ro")
        for k, v in (extra_env or {}).items():
            cmd.append(f"--env={k}={v}")
        cmd.extend(["--command=bottles-cli", FLATPAK_BOTTLES_ID, *cli_args])
        return cmd

    def _run_cli(
        self,
        cli_args: list[str],
        *,
        timeout: int | None = 300,
        check: bool = True,
        extra_ro_paths: list[Path] | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self.build_cli_command(
            cli_args,
            extra_ro_paths=extra_ro_paths,
            extra_env=env_overrides,
        )
        env = os.environ.copy()
        if env_overrides:
            env.update(env_overrides)

        # Use temporary files instead of PIPE so daemonized Wine `wineserver`
        # processes inheriting stdout/stderr FDs never block `wait()` for EOF.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as out_f, \
             tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as err_f:
            proc = subprocess.Popen(
                cmd,
                stdout=out_f,
                stderr=err_f,
                env=env,
            )
            returncode = proc.wait(timeout=timeout)
            out_f.seek(0)
            err_f.seek(0)
            stdout_text = out_f.read()
            stderr_text = err_f.read()

        result = subprocess.CompletedProcess(
            args=cmd,
            returncode=returncode,
            stdout=stdout_text,
            stderr=stderr_text,
        )
        if check and result.returncode != 0:
            details = (result.stderr or result.stdout or "").strip()
            raise BottlesError(
                f"Bottles command failed (exit {result.returncode}): {' '.join(cli_args)}\n{details}"
            )
        return result

    def _run_cli_streaming(
        self,
        cli_args: list[str],
        *,
        timeout: int | None = 1800,
        extra_ro_paths: list[Path] | None = None,
        env_overrides: dict[str, str] | None = None,
        on_line: Callable[[str], None] | None = None,
        on_idle_tick: Callable[[float], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run `bottles-cli` while streaming output without ever blocking on inherited
        `wineserver` pipe FDs after `bottles-cli` itself has exited.
        """
        cmd = self.build_cli_command(
            cli_args,
            extra_ro_paths=extra_ro_paths,
            extra_env=env_overrides,
        )
        env = os.environ.copy()
        if env_overrides:
            env.update(env_overrides)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        self._active_cli_proc = proc
        lines: list[str] = []
        buf = ""
        start_time = time.monotonic()
        last_output_time = start_time

        def _emit_line(raw: str) -> None:
            # Drop colours and the "00:00:00 (INFO)" that Bottles puts before its messages
            line = re.sub(r"\x1b\[[0-9;]*m", "", raw)
            line = re.sub(r"^\s*[\d:]+ +\((INFO|WARNING|ERROR)\) *", "", line).strip()
            if not line:
                return
            lines.append(line)
            if on_line and not line.startswith(("(", "WARNING:", "Traceback")):
                on_line(line)

        try:
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            os.set_blocking(fd, False)

            while True:
                if self._cancelled:
                    break
                if timeout is not None and (time.monotonic() - start_time) > timeout:
                    proc.terminate()
                    break

                ready, _, _ = select.select([fd], [], [], 0.35)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        chunk = b""
                    if chunk:
                        last_output_time = time.monotonic()
                        buf += chunk.decode("utf-8", errors="replace")
                        while "\n" in buf:
                            raw_line, buf = buf.split("\n", 1)
                            _emit_line(raw_line)
                    elif proc.poll() is not None:
                        break
                else:
                    if proc.poll() is not None:
                        # Process has exited — do not wait for daemonized wineserver to close pipe
                        break
                    if on_idle_tick is not None:
                        on_idle_tick(time.monotonic() - last_output_time)

            if buf.strip():
                _emit_line(buf)
            try:
                proc.stdout.close()
            except Exception:
                pass
            try:
                returncode = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                returncode = proc.wait()
        finally:
            self._active_cli_proc = None

        return subprocess.CompletedProcess(
            args=cmd,
            returncode=returncode,
            stdout="\n".join(lines),
            stderr="",
        )

    # ------------------------------------------------------------------
    # Bottle Listing & Path Lookup
    # ------------------------------------------------------------------

    def list_bottles(self, *, required: bool = False) -> dict[str, dict]:
        """Return mapping of bottle Name -> bottle metadata dict from `bottles-cli -j list bottles`.

        With `required`, raise if Bottles gives no usable answer instead of returning `{}`.
        """
        proc = self._run_cli(["-j", "list", "bottles"], timeout=60, check=False)
        raw = (proc.stdout or "").strip()
        # Strip any leading GTK warning lines before JSON object
        brace_idx = raw.find("{")
        if brace_idx > 0:
            raw = raw[brace_idx:]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        if required:
            raise BottlesError(f"Bottles could not list its Bottles:\n{(proc.stderr or raw).strip()[-400:]}")
        return {}

    def resolve_bottle_path(self, bottle_name: str, bottles: dict[str, dict] | None = None) -> Path:
        """Resolve the filesystem directory of a named Bottle.

        Pass `bottles` from `list_bottles()` if it is already known, as listing takes a second.
        """
        backend = self.get_backend()
        if bottles is None:
            bottles = self.list_bottles()
        if bottle_name in bottles and isinstance(bottles[bottle_name], dict):
            bdata = bottles[bottle_name]
            rel_or_abs = bdata.get("Path") or bottle_name.replace(" ", "-")
            p = Path(rel_or_abs)
            return p if p.is_absolute() else (backend.bottles_root / p)

        # Fallback filesystem lookup
        candidates = [
            backend.bottles_root / bottle_name.replace(" ", "-"),
            backend.bottles_root / bottle_name,
        ]
        for cand in candidates:
            if cand.is_dir():
                return cand
        # Match `BottleName__123` if Bottles deduplicated the folder
        sanitized = bottle_name.replace(" ", "-")
        if backend.bottles_root.is_dir():
            matches = sorted(backend.bottles_root.glob(f"{sanitized}__*"))
            if matches:
                return matches[-1]
        return candidates[0]

    def bottle_exists(self, bottle_name: str) -> bool:
        """True if a Bottle with this name, or a folder it would use, already exists."""
        lowered = bottle_name.lower()
        if any(name.lower() == lowered for name in self.list_bottles()):
            return True
        root = self.get_backend().bottles_root
        if not root.is_dir():
            return False
        folders = {lowered, lowered.replace(" ", "-")}
        return any(entry.name.lower() in folders for entry in root.iterdir())

    def find_bottle_entry(self, bottle_path: Path) -> Path | None:
        """The item in the Bottles folder for this Bottle: its folder, a link, or a placeholder."""
        root = self.get_backend().bottles_root
        if not root.is_dir():
            return None
        real = bottle_path.resolve()
        for entry in root.iterdir():
            if entry.name.startswith("."):
                continue
            if entry == bottle_path or entry.resolve() == real:
                return entry
            placeholder = entry / "placeholder.yml"
            if placeholder.is_file():
                m = re.search(r"(?m)^Path:\s*(.+?)\s*$", placeholder.read_text(encoding="utf-8"))
                if m and Path(m.group(1).strip("'\"")).resolve() == real:
                    return entry
        return None

    def cli_quotes_run_args(self) -> bool:
        """Whether `bottles-cli run` shell-quotes program arguments itself.

        Newer Bottles releases do; older ones join them with spaces, so the caller must quote.
        Quoting twice would pass literal quote characters to the program.
        """
        backend = self.get_backend()
        try:
            if backend.is_flatpak:
                location = subprocess.run(
                    [backend.base_cmd[0], "info", "--show-location", FLATPAK_BOTTLES_ID],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                ).stdout.strip()
                cli = Path(location) / "files" / "bin" / "bottles-cli"
            else:
                cli = Path(backend.base_cmd[0])
            return "serialize_arguments" in cli.read_text(encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            return backend.is_flatpak

    @staticmethod
    def resolve_actual_bottle_name(requested_name: str, bottles: dict[str, dict]) -> str:
        """Return the exact Bottle Name registered in Bottles after creation."""
        if requested_name in bottles:
            return requested_name
        # Check case-insensitive or `__NNN` deduplicated names
        lower_req = requested_name.lower()
        for name in bottles:
            if name.lower() == lower_req or name.lower().startswith(f"{lower_req}__"):
                return name
        return requested_name

    def get_bottle_runner_bin_dir(self, bottle_path: Path) -> Path | None:
        """Inspect `<bottle_path>/bottle.yml` to locate its Wine runner `bin/` folder."""
        backend = self.get_backend()
        yml_path = bottle_path / "bottle.yml"
        if not yml_path.is_file():
            return None
        try:
            for line in yml_path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^Runner:\s*(.+?)\s*$", line)
                if m:
                    runner_name = m.group(1).strip().strip("'\"")
                    cand = backend.data_root / "runners" / runner_name / "bin"
                    if cand.is_dir():
                        return cand
                    # Proton-style runner dist/bin or files/bin
                    for sub in ("files/bin", "dist/bin"):
                        alt = backend.data_root / "runners" / runner_name / sub
                        if alt.is_dir():
                            return alt
        except Exception:
            pass
        return None

    def _wineserver(self, bottle_path: Path) -> Path | None:
        runner_bin = self.get_bottle_runner_bin_dir(bottle_path)
        wineserver = runner_bin / "wineserver" if runner_bin else None
        return wineserver if wineserver and wineserver.is_file() else None

    @staticmethod
    def _run_wineserver(wineserver: Path, bottle_path: Path, flag: str) -> None:
        subprocess.run(
            [str(wineserver), flag],
            env={**os.environ, "WINEPREFIX": str(bottle_path)}, capture_output=True, timeout=15, check=False,
        )

    def stop_bottle_wineserver(self, bottle_name: str, bottle_path: Path | None = None) -> None:
        """Cleanly stop any active `wineserver` in the Bottle so future Steam launches start fresh."""
        bpath = bottle_path or self.resolve_bottle_path(bottle_name)
        wineserver = None if self.get_backend().is_flatpak else self._wineserver(bpath)
        if wineserver:
            self._run_wineserver(wineserver, bpath, "-k")
            self._run_wineserver(wineserver, bpath, "-w")
            return

        # Fallback via bottles-cli shell
        try:
            self._run_cli(
                ["shell", "-b", bottle_name, "-i", "wineserver -k"],
                timeout=20,
                check=False,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Dedicated Gaming Bottle Creation & Baseline Dependencies
    # ------------------------------------------------------------------

    def _ensure_cached_vcredist(
        self,
        on_status: Callable[[str], None] | None = None,
    ) -> list[Path]:
        """Download & cache official Microsoft VC++ 2015-2022 x64 & x86 redistributables once."""
        cache_dir = (
            Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
            / "gamecask"
            / "cache"
        )
        cache_dir.mkdir(parents=True, exist_ok=True)
        targets = (
            ("vc_redist.x64.exe", "https://aka.ms/vs/17/release/vc_redist.x64.exe"),
            ("vc_redist.x86.exe", "https://aka.ms/vs/17/release/vc_redist.x86.exe"),
        )
        paths: list[Path] = []
        for fname, url in targets:
            dest = cache_dir / fname
            if not dest.is_file() or dest.stat().st_size < 1_000_000:
                if on_status:
                    on_status(f"Downloading {fname} (cached for future games)…")
                tmp = dest.with_suffix(".part")
                try:
                    req = urllib.request.Request(
                        url,
                        headers={"User-Agent": "GameCask/1.0"},
                    )
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        tmp.write_bytes(resp.read())
                    tmp.replace(dest)
                except Exception:
                    tmp.unlink(missing_ok=True)
                    continue
            paths.append(dest)
        return paths

    def create_gaming_bottle(
        self,
        bottle_name: str,
        dependencies: list[str] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> tuple[str, Path]:
        """Create an isolated Gaming Bottle and install baseline dependencies via `bottles-cli`.

        Uses Bottles' built-in `gaming` environment (which leverages Bottles' fast cached
        template and already includes DXVK, VKD3D, d3dx9, d3dcompiler_43, and d3dcompiler_47)
        and then installs Microsoft's unified VC++ 2015-2022 runtime silently.

        Returns `(actual_bottle_name, bottle_path)`.
        """
        deps = list(dependencies) if dependencies is not None else list(DEFAULT_BASELINE_DEPS)

        if on_status:
            on_status(
                f"Creating isolated Gaming Bottle '{bottle_name}' (DXVK, VKD3D, d3dx9, d3dcompiler)…"
            )

        # Workaround for Bottles 52.0 `while wineserver.is_alive(): time.sleep(1)` hang
        # when `soda`'s `winedevice.exe` stays alive after `wineboot.init()`. Once `system.reg`
        # and `user.reg` exist and `bottles-cli` is idle for 6s, gently send `wineserver -k`.
        backend = self.get_backend()
        sanitized_dir = bottle_name.replace(" ", "-")
        last_kick = {"t": 0.0}

        def _kick_stuck_wineserver(idle_seconds: float) -> None:
            now = time.monotonic()
            if idle_seconds < 6.0 or (now - last_kick["t"]) < 8.0:
                return
            candidates = [backend.bottles_root / sanitized_dir]
            if backend.bottles_root.is_dir():
                candidates.extend(sorted(backend.bottles_root.glob(f"{sanitized_dir}__*")))
            for bdir in candidates:
                if (bdir / "system.reg").is_file() and (bdir / "user.reg").is_file():
                    last_kick["t"] = now
                    if not backend.is_flatpak:
                        wineserver = self._wineserver(bdir) or next(
                            # Any will do if bottle.yml has not been written yet
                            (backend.data_root / "runners").glob("*/bin/wineserver"), None
                        )
                        if wineserver:
                            self._run_wineserver(wineserver, bdir, "-k")
                    break

        proc = self._run_cli_streaming(
            [
                "new",
                "--bottle-name",
                bottle_name,
                "--environment",
                "gaming",
                "--arch",
                "win64",
            ],
            timeout=1200,
            on_line=on_status,
            on_idle_tick=_kick_stuck_wineserver,
        )
        if self._cancelled:
            raise BottlesError("Bottle creation cancelled by user.")
        if proc.returncode != 0:
            raise BottlesError(
                f"Failed to create Gaming Bottle '{bottle_name}' (exit {proc.returncode}):\n{proc.stdout}"
            )

        bottles = self.list_bottles()
        actual_name = self.resolve_actual_bottle_name(bottle_name, bottles)
        bottle_path = self.resolve_bottle_path(actual_name, bottles)

        # Install Microsoft VC++ 2015-2022 (x64 & x86) silently if requested
        wants_vcredist = any("vcredist" in d.lower() for d in deps)
        if wants_vcredist and not self._cancelled:
            vc_exes = self._ensure_cached_vcredist(on_status=on_status)
            for vc_exe in vc_exes:
                if self._cancelled:
                    raise BottlesError("Bottle creation cancelled by user.")
                if on_status:
                    on_status(f"Installing {vc_exe.name} (2015-2022 Runtime)…")
                self._run_cli_streaming(
                    [
                        "run",
                        "-b",
                        actual_name,
                        "-e",
                        str(vc_exe),
                        "--",
                        "/install",
                        "/quiet",
                        "/norestart",
                    ],
                    timeout=180,
                    extra_ro_paths=[vc_exe.parent],
                    on_line=None,
                )

        self.stop_bottle_wineserver(actual_name, bottle_path)
        return actual_name, bottle_path

    # ------------------------------------------------------------------
    # Temporary Settings While setup.exe Runs
    # ------------------------------------------------------------------

    def _edit_params(self, bottle_name: str, params: str) -> None:
        self._run_cli(["edit", "-b", bottle_name, "--params", params], timeout=60, check=False)

    def apply_registry(
        self,
        bottle_name: str,
        bottle_path: Path,
        changes: dict[str, dict[str, str | None]],
    ) -> None:
        """Set registry strings (or delete them, if None) in one go.

        Each `bottles-cli reg` call takes seconds, so this imports a `.reg` file instead.
        """

        def quoted(text: str) -> str:
            return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

        lines = ["Windows Registry Editor Version 5.00", ""]
        for key, values in changes.items():
            lines.append(f"[{key}]")
            lines += [f"{quoted(n)}={'-' if v is None else quoted(v)}" for n, v in values.items()]
            lines.append("")
        reg_file = bottle_path / "drive_c" / "gamecask.reg"
        reg_file.write_text("\r\n".join(lines) + "\r\n", encoding="utf-16", newline="")
        try:
            self._run_cli(
                ["shell", "-b", bottle_name, "-i", r"regedit /S 'C:\gamecask.reg'"],
                timeout=120,
                check=False,
            )
        finally:
            reg_file.unlink(missing_ok=True)

    @staticmethod
    def _setup_registry(*, mute_audio: bool, block_quicksfv: bool, desktop_res: str | None) -> dict:
        """Temporary registry values used while a game's `setup.exe` runs."""
        wine = r"HKEY_CURRENT_USER\Software\Wine"
        # Keep bundled redistributables from replacing the Bottle's own runtimes
        blocked = [*HEADLESS_BLOCKED_EXES, *(["QuickSFV.exe"] if block_quicksfv else [])]
        changes: dict[str, dict[str, str | None]] = {rf"{wine}\DllOverrides": dict.fromkeys(blocked, "")}
        if mute_audio:
            # Wine's null audio driver. Disabling `winmm` instead would stop Inno Setup starting.
            changes[rf"{wine}\Drivers"] = {"Audio": ""}
        if desktop_res:
            changes[rf"{wine}\Explorer"] = {"Desktop": "Default"}
            changes[rf"{wine}\Explorer\Desktops"] = {"Default": desktop_res}
        return changes

    @staticmethod
    def _set_bottle_env(bottle_path: Path, env: dict[str, str]) -> None:
        """Replace the environment variables in `bottle.yml`.

        Bottles drops variables that are not on its own list, so ones set on the command line
        never reach Wine. `bottles-cli` can only add them one at a time, and cannot remove them.
        """
        config = bottle_path / "bottle.yml"
        if not config.is_file():
            return
        block = "Environment_Variables:" + (
            "".join(f"\n  {key}: {json.dumps(value)}" for key, value in env.items()) or " {}"
        )
        text = config.read_text(encoding="utf-8")
        config.write_text(
            re.sub(r"(?m)^Environment_Variables:.*(?:\n[ \t]+.*)*", lambda _m: block, text, count=1), encoding="utf-8"
        )

    @staticmethod
    def _yaml_block(bottle_path: Path, name: str) -> dict[str, str]:
        """The `key: value` lines of one top-level block of `bottle.yml`."""
        try:
            text = (bottle_path / "bottle.yml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        m = re.search(rf"(?m)^{name}:[^\n]*((?:\n[ \t]+.*)*)", text)
        values: dict[str, str] = {}
        for line in (m.group(1) if m else "").splitlines():
            if kv := re.match(r"^[ \t]+([^:#\s][^:]*):\s*(.*?)\s*$", line):
                value = kv[2]
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                values[kv[1]] = value
        return values

    def runner_has_wayland(self, bottle_path: Path) -> bool:
        """Whether the Bottle's Wine has the Wayland display driver (Wine 9 and later)."""
        bin_dir = self.get_bottle_runner_bin_dir(bottle_path)
        if bin_dir is None:
            return False
        root = bin_dir.parent
        return any(root.glob("lib*/wine/*-unix/winewayland.so")) or any(root.glob("lib*/wine/winewayland.drv.so"))

    DRIVERS_KEY = r"HKEY_CURRENT_USER\Software\Wine\Drivers"

    @staticmethod
    def _graphics_driver(bottle_path: Path) -> str | None:
        """Wine's `Graphics` driver setting in the Bottle's `user.reg`, or None if unset."""
        try:
            text = (bottle_path / "user.reg").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        m = re.search(r'(?ms)^\[Software\\\\Wine\\\\Drivers\][^\n]*\n(.*?)(?:^\[|\Z)', text)
        value = re.search(r'(?m)^"Graphics"="([^"]*)"', m.group(1)) if m else None
        return value.group(1) if value else None

    def runner_name(self, bottle_path: Path) -> str:
        return self._yaml_block_top(bottle_path, "Runner")

    @staticmethod
    def _yaml_block_top(bottle_path: Path, key: str) -> str:
        try:
            text = (bottle_path / "bottle.yml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        m = re.search(rf"(?m)^{key}:\s*(.*?)\s*$", text)
        return m.group(1).strip("'\"") if m else ""

    def apply_display_plan(self, bottle_name: str, bottle_path: Path, plan) -> bool:
        """Give a Bottle the display settings in `plan` (a `core.display.DisplayPlan`).

        Returns whether anything changed. Wine's Wayland driver is chosen in the Bottle's
        registry, and HDR with DXVK_HDR, rather than with Bottles' own `wayland`/`hdr` options:
        for Proton versions those also drop Steam Input's variables, so controllers stop working.
        The settings apply however the game is started: from Steam, TV Home or Bottles.
        """
        changed = False
        if plan.runner and self.runner_name(bottle_path) != plan.runner:
            self._run_cli(["edit", "-b", bottle_name, "--runner", plan.runner], timeout=120, check=False)
            changed = True
        params = self._yaml_block(bottle_path, "Parameters")
        if any(params.get(key, "false").lower() != "false" for key in ("wayland", "hdr")):
            self._edit_params(bottle_name, "wayland:false,hdr:false")
            changed = True
        driver = "wayland,x11" if plan.wayland else None
        if self._graphics_driver(bottle_path) != driver:
            self.apply_registry(bottle_name, bottle_path, {self.DRIVERS_KEY: {"Graphics": driver}})
            self.stop_bottle_wineserver(bottle_name, bottle_path)
            changed = True
        env = self._yaml_block(bottle_path, "Environment_Variables")
        new_env = {k: v for k, v in env.items() if k not in plan.clear_env} | plan.env
        if new_env != env:
            self._set_bottle_env(bottle_path, new_env)
            changed = True
        return changed

    STEAM_TOOL_DIRS = (
        "~/.local/share/Steam/compatibilitytools.d",
        "~/.steam/root/compatibilitytools.d",
        "~/.var/app/com.valvesoftware.Steam/.local/share/Steam/compatibilitytools.d",
    )

    @staticmethod
    def _version_key(name: str) -> list:
        return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]

    def proton_runner(self, *, copy_from_steam: bool) -> str:
        """The newest GE-Proton in Bottles' runners. If there is none, the newest one Steam has
        is copied in when `copy_from_steam`. Returns "" if there is none to use.
        """
        runners = self.get_backend().data_root / "runners"
        def usable(path: Path) -> bool:
            return (path / "files" / "bin" / "wine").exists() or (path / "dist" / "bin" / "wine").exists()
        installed = sorted((p.name for p in runners.glob("GE-Proton*") if usable(p)), key=self._version_key)
        if installed:
            return installed[-1]
        if not copy_from_steam:
            return ""
        found = [p for d in self.STEAM_TOOL_DIRS for p in Path(os.path.expanduser(d)).glob("GE-Proton*") if usable(p)]
        if not found:
            return ""
        source = max(found, key=lambda p: self._version_key(p.name))
        target = runners / source.name
        partial = runners / f".{source.name}.copying"
        try:
            shutil.rmtree(partial, ignore_errors=True)
            subprocess.run(["cp", "-a", "--reflink=auto", str(source), str(partial)], check=True, timeout=1800)
            partial.rename(target)
        except (OSError, subprocess.SubprocessError):
            shutil.rmtree(partial, ignore_errors=True)
            return ""
        return target.name

    @staticmethod
    def game_sync() -> str:
        """The sync method games run best with: NTSYNC where the kernel has it, else fsync.

        Bottles' `fsync` also sets PROTON_NO_NTSYNC=1, which keeps Wine 11 and GE-Proton off
        NTSYNC even when the kernel has it. Bottles itself falls back to fsync if a Wine
        version can't use NTSYNC.
        """
        return "ntsync" if os.path.exists("/dev/ntsync") else "fsync"

    def prefer_game_sync(self, bottle_name: str, bottle_path: Path) -> bool:
        """Move a game Bottle off fsync when NTSYNC is there. Returns whether it changed."""
        sync = self._yaml_block(bottle_path, "Parameters").get("sync", "")
        if sync == "fsync" and self.game_sync() == "ntsync":
            self._edit_params(bottle_name, "sync:ntsync")
            return True
        return False

    def hdr_layer_ready(self, *, install: bool) -> bool:
        """Whether NVIDIA's missing Wayland HDR support is filled in by the HdrWsi Vulkan layer.

        For Flatpak Bottles the layer is a Flatpak extension, installed from Flathub if `install`.
        """
        from core import display

        if self.get_backend().is_flatpak:
            branch = display.flatpak_layer_branch(FLATPAK_BOTTLES_ID)
            if display.flatpak_hdr_layer_installed(branch):
                return True
            return install and display.install_flatpak_hdr_layer(branch)
        layer_dirs = [Path("/usr/share/vulkan/implicit_layer.d"), Path("/etc/vulkan/implicit_layer.d"),
                      Path.home() / ".local/share/vulkan/implicit_layer.d"]
        return any(any(d.glob("VkLayer_hdr_wsi*.json")) for d in layer_dirs)

    def prepare_for_setup(
        self,
        bottle_name: str,
        bottle_path: Path,
        *,
        mute_audio: bool,
        block_quicksfv: bool,
        desktop_res: str | None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Switch a Bottle to settings that game installers run reliably with.

        fsync and DXVK/VKD3D are turned off because they can deadlock the 32-bit `setup.tmp` and
        its 64-bit unpackers. `desktop_res` shows setup in a contained Wine desktop of that size.
        """
        # Setup runs on X11 (often a hidden one), so Wine's Wayland driver must be off for it
        params = "sync:wine,dxvk:false,vkd3d:false,wayland:false,hdr:false"
        if desktop_res:
            params += f",virtual_desktop:true,virtual_desktop_res:{desktop_res}"
        self._edit_params(bottle_name, params)
        changes = self._setup_registry(
            mute_audio=mute_audio, block_quicksfv=block_quicksfv, desktop_res=desktop_res
        )
        # Stays off afterwards too, so Wine never adds its own menu entries
        changes[r"HKEY_CURRENT_USER\Software\Wine\DllOverrides"]["winemenubuilder.exe"] = ""
        self.apply_registry(bottle_name, bottle_path, changes)
        # The registry import started a wineserver without these, so the next one must be new
        self.stop_bottle_wineserver(bottle_name, bottle_path)
        self._set_bottle_env(bottle_path, env or {})

    def restore_after_setup(
        self,
        bottle_name: str,
        bottle_path: Path,
        *,
        mute_audio: bool,
        block_quicksfv: bool,
        desktop_res: str | None,
    ) -> None:
        """Undo `prepare_for_setup` and turn on the settings games run best with."""
        self._set_bottle_env(bottle_path, {})
        changes = self._setup_registry(
            mute_audio=mute_audio, block_quicksfv=block_quicksfv, desktop_res=desktop_res
        )
        self.apply_registry(
            bottle_name, bottle_path, {key: dict.fromkeys(values) for key, values in changes.items()}
        )
        params = f"sync:{self.game_sync()},dxvk:true,vkd3d:true,discrete_gpu:true"
        if desktop_res:
            params += ",virtual_desktop:false"
        self._edit_params(bottle_name, params)

    # ------------------------------------------------------------------
    # Disk Usage & Clean Bottle Deletion
    # ------------------------------------------------------------------

    @staticmethod
    def compute_directory_size(directory: Path) -> int:
        """Compute total on-disk bytes used by `directory` (without following symlinks)."""
        if not directory.exists():
            return 0
        total = 0
        stack = [str(directory)]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    @staticmethod
    def _desktop_file_targets_bottle(desktop_file: Path, bottle_name: str) -> bool:
        """True only if the launcher runs `bottles-cli ... -b <bottle_name>`."""
        try:
            text = desktop_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        for line in text.splitlines():
            if not line.startswith("Exec="):
                continue
            try:
                args = shlex.split(line[len("Exec="):])
            except ValueError:
                continue
            if not any("bottles" in arg for arg in args):
                continue
            for flag, value in zip(args, args[1:], strict=False):
                if flag in ("-b", "--bottle") and value.replace("%%", "%") == bottle_name:
                    return True
        return False

    @staticmethod
    def _remove_tree(path: Path) -> None:
        """Delete a folder. Wine can write its registry files a few seconds after it is told to
        stop, which makes deleting fail with "Directory not empty", so retry for a while.
        """
        for attempt in range(20):
            try:
                shutil.rmtree(path)
                return
            except FileNotFoundError:
                return
            except OSError:
                if attempt == 19:
                    raise
                time.sleep(0.5)

    def delete_bottle(self, bottle_name: str, bottle_path: str | Path | None = None) -> None:
        """Completely terminate and remove an isolated Gaming Bottle and its prefix."""
        resolved = Path(bottle_path) if bottle_path else self.resolve_bottle_path(bottle_name)
        backend = self.get_backend()

        # Safety guard: only delete inside Bottles root or paths containing `bottle.yml`
        entry = self.find_bottle_entry(resolved)
        if not resolved.exists():
            if entry is not None:
                raise BottleUnavailableError(
                    f"The files for '{bottle_name}' are not available. Connect their drive and try again."
                )
            return
        # `entry` covers what is left of a Bottle whose deletion was interrupted
        is_valid_bottle = resolved.is_dir() and (
            (resolved / "bottle.yml").is_file()
            or (resolved / "drive_c").is_dir()
            or backend.bottles_root in resolved.parents
            or entry is not None
        )
        if not is_valid_bottle:
            raise BottlesError(f"'{resolved}' does not look like a Bottle, so it was not deleted.")

        self.stop_bottle_wineserver(bottle_name, resolved)

        # Clean up any `.desktop` shortcuts Bottles may have written
        apps_dir = Path.home() / ".local" / "share" / "applications"
        if apps_dir.is_dir():
            for desktop_file in apps_dir.glob("*.desktop"):
                if self._desktop_file_targets_bottle(desktop_file, bottle_name):
                    desktop_file.unlink(missing_ok=True)

        # The entry in the Bottles folder may be a link or placeholder for files on another drive
        self._remove_tree(resolved.resolve())
        if entry is not None and os.path.lexists(entry):
            if entry.is_symlink():
                entry.unlink()
            else:
                shutil.rmtree(entry)
