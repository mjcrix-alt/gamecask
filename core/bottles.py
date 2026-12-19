"""Bottles CLI detection, isolated Gaming Bottle creation, dependency & registry management."""

from __future__ import annotations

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
import threading
import time
from typing import Callable
import urllib.request

from core.models import DEFAULT_BASELINE_DEPS

FLATPAK_BOTTLES_ID = "com.usebottles.bottles"

# Executables bundled in repacks that we block during headless setup so they
# never override Bottles' clean dependencies or pop up interactive verification windows.
HEADLESS_BLOCKED_EXES: tuple[str, ...] = (
    "winemenubuilder.exe",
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

    def invalidate_cache(self) -> None:
        self._backend_cache = None

    # ------------------------------------------------------------------
    # Backend Detection
    # ------------------------------------------------------------------

    @staticmethod
    def _probe_native() -> BottlesBackendInfo | None:
        cli = shutil.which("bottles-cli")
        if not cli:
            return None
        try:
            ver_proc = subprocess.run(
                [cli, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            version = (ver_proc.stdout or ver_proc.stderr).strip()
            path_proc = subprocess.run(
                [cli, "info", "bottles-path"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            raw_path = path_proc.stdout.strip()
            bottles_root = (
                Path(raw_path)
                if raw_path
                else Path.home() / ".local" / "share" / "bottles" / "bottles"
            )
            return BottlesBackendInfo(
                kind="native",
                base_cmd=(cli,),
                bottles_root=bottles_root,
                data_root=bottles_root.parent,
                version=version,
            )
        except Exception:
            return None

    @staticmethod
    def _probe_flatpak() -> BottlesBackendInfo | None:
        flatpak = shutil.which("flatpak")
        if not flatpak:
            return None
        try:
            info_proc = subprocess.run(
                [flatpak, "info", FLATPAK_BOTTLES_ID],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if info_proc.returncode != 0:
                return None
            base_cmd = (flatpak, "run", "--command=bottles-cli", FLATPAK_BOTTLES_ID)
            ver_proc = subprocess.run(
                [*base_cmd, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            version = (ver_proc.stdout or ver_proc.stderr).strip()
            path_proc = subprocess.run(
                [*base_cmd, "info", "bottles-path"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            raw_path = path_proc.stdout.strip()
            default_root = (
                Path.home()
                / ".var"
                / "app"
                / FLATPAK_BOTTLES_ID
                / "data"
                / "bottles"
                / "bottles"
            )
            bottles_root = Path(raw_path) if raw_path else default_root
            return BottlesBackendInfo(
                kind="flatpak",
                base_cmd=base_cmd,
                bottles_root=bottles_root,
                data_root=bottles_root.parent,
                version=version,
            )
        except Exception:
            return None

    def detect_all_backends(self) -> dict[str, BottlesBackendInfo]:
        found: dict[str, BottlesBackendInfo] = {}
        native = self._probe_native()
        if native:
            found["native"] = native
        flatpak = self._probe_flatpak()
        if flatpak:
            found["flatpak"] = flatpak
        return found

    def get_backend(self) -> BottlesBackendInfo:
        if self._backend_cache is not None:
            return self._backend_cache

        pref = (self.preferred_backend or "auto").lower()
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
                native_runners = list((native.data_root / "runners").glob("*")) if (native.data_root / "runners").is_dir() else []
                flatpak_runners = list((flatpak.data_root / "runners").glob("*")) if (flatpak.data_root / "runners").is_dir() else []
                backend = flatpak if (flatpak_runners and not native_runners) else native
            else:
                backend = native or flatpak

        if not backend:
            raise BottlesError(
                "Neither native `bottles-cli` nor Flatpak `com.usebottles.bottles` was detected.\n"
                "Install Bottles via `sudo dnf install bottles` or `flatpak install flathub com.usebottles.bottles`."
            )

        self._backend_cache = backend
        return backend

    # ------------------------------------------------------------------
    # Command Construction & Execution
    # ------------------------------------------------------------------

    def build_cli_command(
        self,
        cli_args: list[str],
        *,
        extra_ro_paths: list[Path] | None = None,
        extra_rw_paths: list[Path] | None = None,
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
            target = resolved if resolved.is_dir() else resolved.parent
            cmd.append(f"--filesystem={target}:ro")
        for p in extra_rw_paths or []:
            resolved = p.resolve()
            target = resolved if resolved.is_dir() else resolved.parent
            cmd.append(f"--filesystem={target}:rw")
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
        extra_rw_paths: list[Path] | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self.build_cli_command(
            cli_args,
            extra_ro_paths=extra_ro_paths,
            extra_rw_paths=extra_rw_paths,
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
        extra_rw_paths: list[Path] | None = None,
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
            extra_rw_paths=extra_rw_paths,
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
        self._cancelled = False
        lines: list[str] = []
        buf = ""
        start_time = time.monotonic()
        last_output_time = start_time

        def _emit_line(raw: str) -> None:
            line = raw.strip()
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
            returncode = proc.wait(timeout=10)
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

    def resolve_bottle_path(self, bottle_name: str) -> Path:
        """Resolve the filesystem directory of a named Bottle."""
        backend = self.get_backend()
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

    def resolve_actual_bottle_name(self, requested_name: str) -> str:
        """Return the exact Bottle Name registered in Bottles after creation."""
        bottles = self.list_bottles()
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

    def stop_bottle_wineserver(self, bottle_name: str, bottle_path: Path | None = None) -> None:
        """Cleanly stop any active `wineserver` in the Bottle so future Steam launches start fresh."""
        bpath = bottle_path or self.resolve_bottle_path(bottle_name)
        runner_bin = self.get_bottle_runner_bin_dir(bpath)
        backend = self.get_backend()

        if not backend.is_flatpak and runner_bin and (runner_bin / "wineserver").is_file():
            wineserver = str(runner_bin / "wineserver")
            env = {**os.environ, "WINEPREFIX": str(bpath)}
            subprocess.run([wineserver, "-k"], env=env, capture_output=True, timeout=15, check=False)
            subprocess.run([wineserver, "-w"], env=env, capture_output=True, timeout=15, check=False)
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
                    runner_bin = self.get_bottle_runner_bin_dir(bdir)
                    if not backend.is_flatpak and runner_bin and (runner_bin / "wineserver").is_file():
                        subprocess.run(
                            [str(runner_bin / "wineserver"), "-k"],
                            env={**os.environ, "WINEPREFIX": str(bdir)},
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                            check=False,
                        )
                    elif not backend.is_flatpak:
                        # Try any installed runner's wineserver if bottle.yml isn't written yet
                        runners_dir = backend.data_root / "runners"
                        if runners_dir.is_dir():
                            for ws in runners_dir.glob("*/bin/wineserver"):
                                subprocess.run(
                                    [str(ws), "-k"],
                                    env={**os.environ, "WINEPREFIX": str(bdir)},
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    timeout=10,
                                    check=False,
                                )
                                break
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

        actual_name = self.resolve_actual_bottle_name(bottle_name)
        bottle_path = self.resolve_bottle_path(actual_name)

        # Ensure DXVK, VKD3D, and winemenubuilder suppression are explicitly active
        self._run_cli(
            [
                "edit",
                "-b",
                actual_name,
                "--params",
                "dxvk:true,vkd3d:true,discrete_gpu:true",
            ],
            timeout=60,
            check=False,
        )
        self.set_registry_value(
            actual_name,
            r"HKEY_CURRENT_USER\Software\Wine\DllOverrides",
            "winemenubuilder.exe",
            "",
            "REG_SZ",
        )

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
    # Registry, Virtual Desktop, and Silent Audio / Redist Suppression
    # ------------------------------------------------------------------

    def set_registry_value(
        self,
        bottle_name: str,
        key: str,
        value: str,
        data: str,
        key_type: str = "REG_SZ",
    ) -> None:
        self._run_cli(
            [
                "reg",
                "add",
                "-b",
                bottle_name,
                "-k",
                key,
                "-v",
                value,
                "-d",
                data,
                "-t",
                key_type,
            ],
            timeout=60,
            check=False,
        )

    def delete_registry_value(self, bottle_name: str, key: str, value: str) -> None:
        self._run_cli(
            [
                "reg",
                "del",
                "-b",
                bottle_name,
                "-k",
                key,
                "-v",
                value,
            ],
            timeout=60,
            check=False,
        )

    def set_virtual_desktop(
        self,
        bottle_name: str,
        enabled: bool,
        resolution: str = "1280x720",
    ) -> None:
        """Enable or disable Wine's contained Virtual Desktop mode for Mode B manual installs."""
        if enabled:
            self._run_cli(
                [
                    "edit",
                    "-b",
                    bottle_name,
                    "--params",
                    f"virtual_desktop:true,virtual_desktop_res:{resolution}",
                ],
                timeout=60,
                check=False,
            )
            self.set_registry_value(
                bottle_name,
                r"HKEY_CURRENT_USER\Software\Wine\Explorer",
                "Desktop",
                "Default",
                "REG_SZ",
            )
            self.set_registry_value(
                bottle_name,
                r"HKEY_CURRENT_USER\Software\Wine\Explorer\Desktops",
                "Default",
                resolution,
                "REG_SZ",
            )
        else:
            self._run_cli(
                [
                    "edit",
                    "-b",
                    bottle_name,
                    "--params",
                    "virtual_desktop:false",
                ],
                timeout=60,
                check=False,
            )
            self.delete_registry_value(
                bottle_name,
                r"HKEY_CURRENT_USER\Software\Wine\Explorer",
                "Desktop",
            )

    def set_installer_safe_sync_mode(self, bottle_name: str, enabled: bool) -> None:
        """Temporarily switch a Gaming Bottle to server-side `wine` sync and disable
        DXVK/VKD3D (`STAGING_SHARED_MEMORY=1`) while running the repack's `setup.exe`.

        Prevents 32-bit `setup.tmp` <-> 64-bit `cls-*_x64.exe` / `xtool.exe` pipe & event
        deadlocks under `WINEFSYNC=1` and `STAGING_SHARED_MEMORY=1`, then restores full
        `fsync` + `dxvk` + `vkd3d` immediately after unpacking finishes.
        """
        if enabled:
            self._run_cli(
                [
                    "edit",
                    "-b",
                    bottle_name,
                    "--params",
                    "sync:wine,dxvk:false,vkd3d:false",
                ],
                timeout=60,
                check=False,
            )
        else:
            self._run_cli(
                [
                    "edit",
                    "-b",
                    bottle_name,
                    "--params",
                    "sync:fsync,dxvk:true,vkd3d:true,discrete_gpu:true",
                ],
                timeout=60,
                check=False,
            )

    def apply_headless_installer_guards(
        self,
        bottle_name: str,
        *,
        mute_audio: bool = True,
        block_redists: bool = True,
        block_quicksfv: bool = True,
    ) -> list[tuple[str, str]]:
        """Temporarily disable Wine audio driver & bundled redist installers in registry.

        Because Bottles' `WineCommand` rebuilds `WINEDLLOVERRIDES` internally, setting
        Wine's `Drivers\\Audio = ""` (null audio driver) and `DllOverrides` in the Bottle's
        registry guarantees zero installer music plays even across child `setup.tmp` processes
        and inside Flatpak Bottles.

        Returns a list of `(key, value)` pairs to delete once `setup.exe` exits.
        """
        rollback_entries: list[tuple[str, str]] = []

        if mute_audio:
            # Use Wine's official null audio driver (`Drivers\Audio = ""`).
            # IMPORTANT: Do NOT disable `winmm` or `dsound` in DllOverrides because
            # Inno Setup (`setup.exe`) statically imports `winmm.dll` and will fail to
            # start (STATUS_DLL_NOT_FOUND) if `winmm` is disabled!
            drivers_key = r"HKEY_CURRENT_USER\Software\Wine\Drivers"
            self.set_registry_value(bottle_name, drivers_key, "Audio", "", "REG_SZ")
            rollback_entries.append((drivers_key, "Audio"))

        if block_redists:
            dll_key = r"HKEY_CURRENT_USER\Software\Wine\DllOverrides"
            blocked = list(HEADLESS_BLOCKED_EXES)
            if block_quicksfv:
                blocked.append("QuickSFV.exe")
                blocked.append("quicksfv.exe")
            for exe_name in blocked:
                if exe_name == "winemenubuilder.exe":
                    continue  # Keep winemenubuilder disabled permanently
                self.set_registry_value(bottle_name, dll_key, exe_name, "", "REG_SZ")
                rollback_entries.append((dll_key, exe_name))

        return rollback_entries

    def remove_headless_installer_guards(
        self,
        bottle_name: str,
        rollback_entries: list[tuple[str, str]],
    ) -> None:
        """Restore full Wine audio and normal DLL overrides after headless setup finishes."""
        for key, value in rollback_entries:
            try:
                self.delete_registry_value(bottle_name, key, value)
            except Exception:
                pass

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
            for flag, value in zip(args, args[1:]):
                if flag in ("-b", "--bottle") and value.replace("%%", "%") == bottle_name:
                    return True
        return False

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
        is_valid_bottle = resolved.is_dir() and (
            (resolved / "bottle.yml").is_file()
            or (resolved / "drive_c").is_dir()
            or backend.bottles_root in resolved.parents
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
        shutil.rmtree(resolved.resolve())
        if entry is not None and os.path.lexists(entry):
            if entry.is_symlink():
                entry.unlink()
            else:
                shutil.rmtree(entry)
