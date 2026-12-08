import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tyr_desktop.core import Store, fingerprint, move, scan, transfer, undo


@unittest.skipUnless(os.name == "nt", "Windows filesystem semantics")
class WindowsFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / "Мои документы"
        self.target.mkdir()
        self.source = self.root / "отчёт.txt"
        self.source.write_text("Содержимое", encoding="utf-8")

    def test_move_collision_and_undo(self):
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root)):
            store = Store()
        self.assertEqual(store.path, self.root / "tyr-desktop" / "state.sqlite3")
        occupied = self.target / self.source.name.upper()
        occupied.write_bytes(b"keep")
        result = move(store, store.document(self.source), str(self.target), "batch")
        self.assertEqual(result.name, "отчёт (1).txt")
        self.assertFalse(self.source.exists())
        undo(store, store.history()[0][0])
        self.assertFalse(result.exists())
        self.assertEqual(occupied.read_bytes(), b"keep")
        self.assertEqual(self.source.read_text(encoding="utf-8"), "Содержимое")
        self.assertEqual(store.history()[0][5], "undone")

    def test_staged_copy_and_publication_conflict(self):
        destination = self.target / self.source.name
        rename = Path.rename

        def cross_volume(path, new_path):
            if path == self.source:
                raise OSError(0, "different volume", str(path), 17)
            return rename(path, new_path)

        digest = fingerprint(self.source)
        with patch.object(Path, "rename", cross_volume):
            destination.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                transfer(self.source, destination, digest)
            self.assertEqual(destination.read_bytes(), b"keep")
            self.assertEqual(fingerprint(self.source), digest)
            self.assertEqual(list(self.target.iterdir()), [destination])
            destination.unlink()
            transfer(self.source, destination, digest)
        self.assertFalse(self.source.exists())
        self.assertEqual(fingerprint(destination), digest)

    def test_recursive_scan_skips_directory_junctions(self):
        junction = self.target / "linked"
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(junction), str(self.root)],
                       check=True, capture_output=True)
        store = Store(self.root / "test.sqlite3")
        (self.target / "local.txt").write_text("local", encoding="utf-8")
        docs, errors = scan(store, self.target, recursive=True)
        self.assertEqual(errors, [])
        self.assertEqual([Path(doc.path).name for doc in docs], ["local.txt"])
