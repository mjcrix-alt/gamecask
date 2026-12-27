"""Keep GameCask up to date: it is installed as a git checkout, so updates come from its remote."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import subprocess

APP_DIR = Path(__file__).resolve().parent.parent


class UpdateError(RuntimeError):
    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail or message  # All of git's message, for telling causes apart


@dataclass
class UpdateInfo:
    behind: int  # How many new commits there are
    changes: list[str] = field(default_factory=list)  # Their titles, newest first


class Updater:
    def __init__(self, repo: Path = APP_DIR) -> None:
        self.repo = repo

    def _git(self, *args: str, timeout: int = 60) -> str:
        env = dict(os.environ)
        # A check in the background must never stop to ask for a password
        env.update(GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes", LC_ALL="C")
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.repo), *args],
                capture_output=True, text=True, timeout=timeout, env=env, check=False,
            )
        except subprocess.TimeoutExpired:
            raise UpdateError("GitHub took too long to answer.") from None
        if proc.returncode != 0:
            lines = [line for line in proc.stderr.strip().splitlines() if line.strip() and line.strip() != "Aborting"]
            raise UpdateError(lines[-1] if lines else f"git {args[0]} failed", proc.stderr)
        return proc.stdout.strip()

    @property
    def available(self) -> bool:
        """Only a git checkout with a branch to follow can update itself."""
        if shutil.which("git") is None or not (self.repo / ".git").exists():
            return False
        try:
            self._git("rev-parse", "--abbrev-ref", "@{upstream}", timeout=10)
        except UpdateError:
            return False
        return True

    def check(self) -> UpdateInfo | None:
        """Fetch from the remote. Returns what is new, or None if GameCask is up to date."""
        if not self.available:
            return None
        self._git("fetch", "--quiet")
        behind = int(self._git("rev-list", "--count", "HEAD..@{upstream}") or 0)
        if behind == 0:
            return None
        changes = self._git("log", "--format=%s", "-n", "8", "HEAD..@{upstream}").splitlines()
        return UpdateInfo(behind, changes)

    def update(self) -> None:
        """Move to the newest version, only if that needs no merging."""
        try:
            self._git("merge", "--ff-only", "--quiet", "@{upstream}", timeout=120)
        except UpdateError as exc:
            message = exc.detail.lower()
            if "would be overwritten" in message or "local changes" in message:
                raise UpdateError("GameCask's files were changed on this PC, so it can't update itself.") from None
            if "not possible to fast-forward" in message or "diverg" in message:
                raise UpdateError("This copy of GameCask has its own changes, so it can't update itself.") from None
            raise

    def restart_sync_service(self) -> None:
        subprocess.run(["systemctl", "--user", "try-restart", "gamecask-sync.service"], check=False, capture_output=True)
