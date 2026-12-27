"""GameCask updating itself from its git remote."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from core.updater import UpdateError, Updater


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


class UpdaterTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.origin = root / "origin"
        self.dev = root / "dev"  # Where new versions are made
        self.app = root / "app"  # The installed GameCask
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.dev)], check=True, capture_output=True)
        self.commit("main.py", "print(1)\n", "First version")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.app)], check=True)
        self.updater = Updater(self.app)

    def commit(self, name: str, text: str, title: str) -> None:
        (self.dev / name).write_text(text)
        git(self.dev, "add", name)
        git(self.dev, "commit", "-q", "-m", title)

    def release(self, *titles: str) -> None:
        for n, title in enumerate(titles):
            self.commit(f"f{n}.py", title, title)
        git(self.dev, "push", "-q", "origin", "HEAD:main")

    def test_up_to_date(self) -> None:
        self.assertIsNone(self.updater.check())

    def test_finds_and_installs_a_new_version(self) -> None:
        self.release("Add save syncing", "Fix sign-in")
        update = self.updater.check()
        self.assertEqual(update.behind, 2)
        self.assertEqual(update.changes, ["Fix sign-in", "Add save syncing"])
        self.updater.update()
        self.assertTrue((self.app / "f1.py").exists())
        self.assertIsNone(self.updater.check())

    def test_local_edits_to_changed_files_stop_the_update(self) -> None:
        self.commit("main.py", "print(2)\n", "Change main")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        (self.app / "main.py").write_text("print('mine')\n")
        self.assertIsNotNone(self.updater.check())
        with self.assertRaisesRegex(UpdateError, "changed on this PC"):
            self.updater.update()
        self.assertEqual((self.app / "main.py").read_text(), "print('mine')\n")

    def test_own_commits_stop_the_update(self) -> None:
        self.release("Upstream change")
        (self.app / "mine.py").write_text("x")
        git(self.app, "add", "mine.py")
        git(self.app, "commit", "-q", "-m", "Mine")
        self.updater.check()
        with self.assertRaisesRegex(UpdateError, "its own changes"):
            self.updater.update()

    def test_not_a_checkout_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as plain:
            updater = Updater(Path(plain))
            self.assertFalse(updater.available)
            self.assertIsNone(updater.check())


if __name__ == "__main__":
    unittest.main()
