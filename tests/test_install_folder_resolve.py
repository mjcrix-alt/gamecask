"""Tests for `resolve_repack_folder` in ui.install_dialog."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ui.install_dialog import resolve_repack_folder


class ResolveRepackFolderTests(unittest.TestCase):
    def test_folder_with_setup_exe_returns_itself(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "setup.exe").write_bytes(b"MZ")
            self.assertEqual(resolve_repack_folder(folder), folder)

    def test_single_subdirectory_with_setup_exe_returns_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            sub = folder / "Game"
            sub.mkdir()
            (sub / "setup.exe").write_bytes(b"MZ")
            self.assertEqual(resolve_repack_folder(folder), sub)

    def test_multiple_subdirectories_returns_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for name in ("GameA", "GameB"):
                sub = folder / name
                sub.mkdir()
                (sub / "setup.exe").write_bytes(b"MZ")
            self.assertEqual(resolve_repack_folder(folder), folder)

    def test_no_setup_exe_returns_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            sub = folder / "Empty"
            sub.mkdir()
            self.assertEqual(resolve_repack_folder(folder), folder)


if __name__ == "__main__":
    unittest.main()