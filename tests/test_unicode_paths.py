"""Exercise each native filename entry point with paths outside ANSI code pages."""
from pathlib import Path
import tempfile
import unittest

import sdds
from sdds import sddsdata


class UnicodePathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "測定 β 🔬"
        self.folder.mkdir()
        self.path = self.folder / "試料 🧪.sdds"
        self.data = sdds.SDDS()
        self.data.mode = sdds.SDDS_BINARY
        self.data.defineSimpleColumn("sample", sdds.SDDS_LONG)
        self.data.setColumnValueList("sample", [1, 2])

    def test_plain_and_compressed_paths(self):
        for suffix in ("", ".gz", ".xz", ".lzma"):
            with self.subTest(suffix=suffix):
                path = self.path.with_name(self.path.name + suffix)
                self.data.save(path)
                self.assertTrue(path.is_file())
                self.assertEqual(sdds.load(path).getColumnValueList("sample"), [1, 2])
                self.data.save(path)
                path.unlink()
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_copy_and_append_paths(self):
        self.data.save(self.path)
        copy = self.folder / "複製 Δ.sdds"
        self.assertEqual(sddsdata.InitializeInput(41, str(self.path)), 1)
        try:
            self.assertEqual(sddsdata.InitializeCopy(42, 41, str(copy), "w"), 1)
            try:
                self.assertEqual(sddsdata.WriteLayout(42), 1)
                self.assertEqual(sddsdata.ReadPage(41), 1)
                self.assertEqual(sddsdata.CopyPage(42, 41), 1)
                self.assertEqual(sddsdata.WritePage(42), 1)
            finally:
                sddsdata.Terminate(42)
        finally:
            sddsdata.Terminate(41)
        self.assertEqual(sddsdata.InitializeAppendToPage(42, str(copy), 10), 2)
        try:
            self.assertEqual(sddsdata.SetRowValues(42, 2, ["sample", 3]), 1)
            self.assertEqual(sddsdata.UpdatePage(42, sdds.SDDS_FLUSH_TABLE), 1)
        finally:
            sddsdata.Terminate(42)
        self.assertEqual(sddsdata.InitializeAppend(42, str(copy)), 1)
        try:
            self.assertEqual(sddsdata.StartPage(42, 1), 1)
            self.assertEqual(sddsdata.SetColumn(42, "sample", [4]), 1)
            self.assertEqual(sddsdata.WritePage(42), 1)
        finally:
            sddsdata.Terminate(42)
        self.assertEqual(sdds.load(copy).getColumnValueLists("sample"), [[1, 2, 3], [4]])

    def test_headerless_and_included_files(self):
        included = self.folder / "列名.inc"
        included.write_bytes(b"&column name=sample, type=long &end\n")
        self.assertEqual(sddsdata.InitHeaderlessInput(41, str(included)), 1)
        self.assertEqual(sddsdata.Terminate(41), 1)
        self.path.write_text(f'SDDS1\n&include filename="{included.as_posix()}" &end\n'
                             '&data mode=ascii &end\n1\n99\n', encoding="utf-8")
        self.assertEqual(sdds.load(self.path).getColumnValueList("sample"), [99])
