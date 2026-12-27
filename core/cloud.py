"""Cloud storage for synced saves: Google Drive through rclone, or a plain folder (for tests).

GameCask keeps its own rclone configuration, separate from any the user has, and asks Google
only for access to files GameCask itself creates.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import urllib.request
import zipfile

from core import google_app

REMOTE = "gamecask"
SIGN_IN_PAGE = Path(__file__).with_name("sign_in_page.html")
FOLDER = "GameCask"


class CloudError(RuntimeError):
    """Raised when the cloud cannot be reached or refuses a request."""


class FolderStore:
    """Files kept in a local folder, with the same methods as `DriveStore`."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def list(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.is_dir():
            return []
        return sorted(str(p.relative_to(self.root)) for p in base.rglob("*") if p.is_file())

    def read(self, path: str) -> bytes | None:
        file = self.root / path
        return file.read_bytes() if file.is_file() else None

    def write(self, path: str, data: bytes) -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        partial = file.with_name(file.name + ".part")
        partial.write_bytes(data)
        partial.replace(file)

    def delete(self, path: str) -> None:
        (self.root / path).unlink(missing_ok=True)


RCLONE_DOWNLOADS = "https://downloads.rclone.org"


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "GameCask"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def install_rclone(bin_dir: Path) -> Path:
    """Download the official rclone into `bin_dir` and return its path.

    The download is checked against the SHA-256 sums that rclone publishes with each release.
    """
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    version = _get(f"{RCLONE_DOWNLOADS}/version.txt").decode().split()[-1]
    name = f"rclone-{version}-linux-{arch}.zip"
    sums = _get(f"{RCLONE_DOWNLOADS}/{version}/SHA256SUMS").decode()
    expected = next((line.split()[0] for line in sums.splitlines() if line.endswith(f" {name}")), None)
    if expected is None:
        raise CloudError(f"rclone {version} has no download for this PC ({arch}).")
    archive = _get(f"{RCLONE_DOWNLOADS}/{version}/{name}")
    if hashlib.sha256(archive).hexdigest() != expected:
        raise CloudError("The rclone download did not match its published checksum, so it was not used.")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        member = next(m for m in bundle.namelist() if m.endswith("/rclone"))
        binary = bundle.read(member)
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / "rclone"
    partial = target.with_name("rclone.part")
    partial.write_bytes(binary)
    partial.chmod(0o755)
    partial.replace(target)
    return target


class DriveStore:
    """The `GameCask` folder in the user's Google Drive."""

    def __init__(self, config_dir: Path, data_dir: Path) -> None:
        self.config_file = config_dir / "rclone.conf"
        self.bin_dir = data_dir / "bin"

    def rclone(self) -> str | None:
        """rclone installed on this PC, or the copy GameCask downloaded."""
        own = self.bin_dir / "rclone"
        return shutil.which("rclone") or (str(own) if os.access(own, os.X_OK) else None)

    @property
    def signed_in(self) -> bool:
        """Signed in only if Google gave a token. A sign-in Google refused leaves the remote without one."""
        if not self.config_file.is_file():
            return False
        section = self.config_file.read_text().partition(f"[{REMOTE}]")[2].split("\n[", 1)[0]
        return bool(re.search(r"^token\s*=\s*\S", section, re.MULTILINE))

    def _rclone(self, *args: str, data: bytes | None = None, timeout: int = 120) -> bytes:
        rclone = self.rclone()
        if rclone is None:
            raise CloudError("Sign in to Google Drive first.")
        proc = subprocess.run(
            [rclone, "--config", str(self.config_file), *args],
            input=data, capture_output=True, timeout=timeout, check=False,
        )
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise CloudError(message[-1] if message else f"rclone failed ({proc.returncode})")
        return proc.stdout

    def sign_in(self, client_id: str = "", client_secret: str = "") -> None:
        """Open Google's sign-in page in the browser and wait for the user to finish.

        `client_id` and `client_secret` are the user's own Google app, if they made one.
        Otherwise GameCask's own Google app is used.
        """
        if not client_id.strip():
            client_id, client_secret = google_app.CLIENT_ID, google_app.CLIENT_SECRET
        if self.rclone() is None:
            install_rclone(self.bin_dir)
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.unlink(missing_ok=True)  # Start fresh, without what a failed sign-in left
        self.config_file.touch(mode=0o600)
        os.chmod(self.config_file, 0o600)
        # drive.file: only files that GameCask creates, never the rest of the user's Drive
        args = ["config", "create", REMOTE, "drive", "scope=drive.file",
                f"client_id={client_id.strip()}", f"client_secret={client_secret.strip()}",
                f"config_template_file={SIGN_IN_PAGE}"]  # The page the browser shows afterwards
        self._sign_in_proc = subprocess.Popen(
            [self.rclone(), "--config", str(self.config_file), *args],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
        )
        try:
            _out, err = self._sign_in_proc.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            self._sign_in_proc.kill()
            self._sign_in_proc.communicate()
            raise CloudError("Signing in to Google took too long. Try again.") from None
        finally:
            cancelled, self._sign_in_proc = getattr(self, "_cancelled", False), None
            self._cancelled = False
        if cancelled:
            self.config_file.unlink(missing_ok=True)
            raise CloudError("Sign-in cancelled.")
        if not self.signed_in:
            self.config_file.unlink(missing_ok=True)
            lines = err.decode("utf-8", "replace").strip().splitlines()
            raise CloudError(lines[-1] if lines else "Signing in to Google did not finish.")

    def cancel_sign_in(self) -> None:
        proc = getattr(self, "_sign_in_proc", None)
        if proc is not None and proc.poll() is None:
            self._cancelled = True
            os.killpg(proc.pid, signal.SIGTERM)

    def sign_out(self) -> None:
        self.config_file.unlink(missing_ok=True)

    def _path(self, path: str) -> str:
        return f"{REMOTE}:{FOLDER}/{path}"

    def list(self, prefix: str) -> list[str]:
        try:
            out = self._rclone("lsjson", "--recursive", "--files-only", self._path(prefix))
        except CloudError as exc:
            if "directory not found" in str(exc).lower():
                return []
            raise
        return sorted(f"{prefix.rstrip('/')}/{item['Path']}" for item in json.loads(out or b"[]"))

    def read(self, path: str) -> bytes | None:
        try:
            return self._rclone("cat", self._path(path))
        except CloudError as exc:
            if "not found" in str(exc).lower():
                return None
            raise

    def write(self, path: str, data: bytes) -> None:
        self._rclone("rcat", self._path(path), data=data, timeout=600)

    def delete(self, path: str) -> None:
        try:
            self._rclone("deletefile", self._path(path))
        except CloudError as exc:
            if "not found" not in str(exc).lower():
                raise
