"""High-level SDDS read/write edge cases."""

import os
import stat
import struct
import tempfile
import unittest
from enum import IntEnum
from pathlib import Path
from unittest.mock import patch

import sdds


class TestHighLevel(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "data.sdds"

    def test_fixed_enum_code_whitespace(self):
        self.path.write_bytes(b'SDDS6\n&parameter name=p, type=enum, enum_values="-1:DOWN", '
                              b'fixed_value=" -1 " &end\n&data mode=ascii &end\n')
        data = sdds.read(self.path)
        self.assertEqual(data.values["p"], [-1])
        sdds.write(data, self.path)
        self.assertEqual(sdds.read(self.path).definitions, data.definitions)
        for invalid in ["+1", "-1x", "1.0", "1_0"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                sdds.SDDS().defineParameter("p", type=sdds.SDDS_ENUM, fixedValue=invalid,
                                            enum_values={1: "UP", -1: "DOWN", 10: "OTHER"})

    def test_int_enum_fixed_code(self):
        class State(IntEnum):
            OFF = 0

            def __str__(self):
                return "OFF"

        data = sdds.SDDS()
        data.defineParameter("p", type=sdds.SDDS_ENUM, fixedValue=State.OFF,
                             enum_values={State.OFF: "OFF"})
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            data.mode = mode
            data.save(self.path)
            self.assertEqual(sdds.read(self.path).values, {"p": [0]})

    def test_header_only_and_incomplete_pages(self):
        data = sdds.SDDS()
        data.defineSimpleColumn("c", sdds.SDDS_ENUM, {0: "OFF"})
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            data.mode = mode
            data.save(self.path)
            for reader in (sdds.load, lambda p: sdds.loadSparse(p, 2, 1),
                           lambda p: sdds.loadLastRows(p, 1)):
                result = reader(self.path)
                self.assertEqual(result.pageCount(), 0)
                self.assertEqual(result.getColumnEnumValues("c"), {0: "OFF"})
                self.assertEqual(result.getColumnValueLists("c"), [])
            with self.path.open("ab") as stream:
                stream.write(b"1\n" if mode == sdds.SDDS_ASCII else b"\x01")
            with self.assertRaisesRegex(ValueError, "page 1"):
                sdds.load(self.path)

    def test_invalid_overwrite_preserves_existing_data(self):
        for field in ("parameter", "array", "column"):
            data = sdds.SDDS()
            if field == "parameter":
                data.defineSimpleParameter("p", sdds.SDDS_ENUM, {0: "OK"})
                data.setParameterValueList("p", [0, 1])
            elif field == "array":
                data.defineSimpleArray("a", sdds.SDDS_ENUM, 1, {0: "OK"})
                data.setArrayValueList("a", [0, "invalid"], [2])
            else:
                data.defineSimpleColumn("c", sdds.SDDS_ENUM, {0: "OK"})
                data.setColumnValueLists("c", [[0], ["invalid"]])
            self.path.write_bytes(b"original")
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    data.save(self.path)
                self.assertEqual(self.path.read_bytes(), b"original")

    def test_duplicate_names_within_kind(self):
        data = sdds.SDDS()
        for _ in range(2):
            data.defineSimpleColumn("c", sdds.SDDS_LONG)
        self.path.write_bytes(b"original")
        with self.assertRaises(ValueError):
            data.save(self.path)
        self.assertEqual(self.path.read_bytes(), b"original")

    def test_failed_save_never_publishes_partial_data(self):
        for suffix in (".sdds", ".sdds.gz", ".sdds.xz", ".sdds.lzma"):
            path = self.path.with_suffix(suffix)
            for field in ("fixed", "parameter", "array", "column"):
                data = sdds.SDDS()
                if field == "fixed":
                    data.defineParameter("p", type=sdds.SDDS_SHORT, fixedValue=32768)
                elif field == "parameter":
                    data.defineSimpleParameter("p", sdds.SDDS_CHARACTER)
                    data.setParameterValueList("p", ["A", "too long"])
                elif field == "array":
                    data.defineSimpleArray("a", sdds.SDDS_STRING, 1)
                    data.setArrayValueLists("a", [["first"], ["x\0y"]], [[1], [1]])
                else:
                    data.defineSimpleColumn("c", sdds.SDDS_SHORT)
                    data.setColumnValueLists("c", [[1], [32768]])
                with self.subTest(suffix=suffix, field=field):
                    path.write_bytes(b"original")
                    with self.assertRaises((ValueError, OverflowError)):
                        data.save(path)
                    self.assertEqual(path.read_bytes(), b"original")
                    path.unlink()
                    with self.assertRaises((ValueError, OverflowError)):
                        data.save(path)
                    self.assertEqual(list(path.parent.iterdir()), [])
            data = sdds.SDDS()
            data.defineSimpleColumn("c", sdds.SDDS_SHORT)
            data.setColumnValueList("c", [42])
            path.write_bytes(b"original")
            data.save(path)
            self.assertEqual(sdds.load(path).getColumnValueList("c"), [42])
            path.unlink()

    def test_close_failure_preserves_original(self):
        data = sdds.SDDS()
        data.defineSimpleColumn("x", sdds.SDDS_LONG)
        data.setColumnValueList("x", [7])
        self.path.write_bytes(b"original")
        terminate = sdds.sddsdata.Terminate

        def failed_close(i):
            self.assertEqual(terminate(i), 1)
            return 0

        with patch.object(sdds.sddsdata, "Terminate", failed_close):
            with self.assertRaisesRegex(ValueError, "close"):
                data.save(self.path)
        self.assertEqual(self.path.read_bytes(), b"original")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_failed_replace_cleans_up(self):
        self.path.write_bytes(b"original")
        with patch("os.replace", side_effect=PermissionError("destination in use")):
            with self.assertRaises(PermissionError):
                sdds.SDDS().save(self.path)
        self.assertEqual(self.path.read_bytes(), b"original")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipIf(os.name == "nt", "POSIX permissions and symbolic links")
    def test_save_follows_link_and_preserves_mode(self):
        target = self.path.with_name("target")
        target.write_bytes(b"original")
        target.chmod(0o640)
        link = self.path.with_suffix(".gz")
        link.symlink_to(target.name)
        data = sdds.SDDS()
        data.defineSimpleColumn("x", sdds.SDDS_LONG)
        data.setColumnValueList("x", [123])
        data.save(link)
        self.assertTrue(link.is_symlink())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertTrue(target.read_bytes().startswith(b"\x1f\x8b"))
        self.assertEqual(sdds.load(link).getColumnValueList("x"), [123])

    @unittest.skipIf(os.name == "nt", "POSIX path resolution and symbolic links")
    def test_save_requires_valid_parent_directories(self):
        self.path.write_bytes(b"original")
        invalid = self.path.parent / "missing" / ".." / self.path.name
        link = self.path.with_name("link")
        link.symlink_to(invalid)
        for path in (invalid, link):
            with self.subTest(path=path):
                with self.assertRaises(FileNotFoundError):
                    sdds.SDDS().save(path)
                self.assertEqual(self.path.read_bytes(), b"original")
        link.unlink()
        target = self.path.with_name("new.sdds")
        link.symlink_to(target.name)
        sdds.SDDS().save(link)
        self.assertTrue(link.is_symlink())
        self.assertTrue(target.read_bytes().startswith(b"SDDS"))

    def test_binary_page_count_without_page_data(self):
        for layout, count in [
            (b"SDDS1\n&parameter name=p, type=long, fixed_value=7 &end\n", 0),
            (b'SDDS6\n&parameter name=p, type=enum, enum_values="7:ON", fixed_value=7 &end\n', 0),
            (b"SDDS1\n", 2),
        ]:
            with self.subTest(layout=layout):
                self.path.write_bytes(layout + b"&data mode=binary &end\n" + bytes(4 * count))
                loaded = sdds.load(self.path)
                self.assertEqual(loaded.pageCount(), count)
                copy = self.path.with_name("copy.sdds")
                loaded.save(copy)
                self.assertEqual(sdds.load(copy).pageCount(), count)
                structured = sdds.read(self.path)
                sdds.write(structured, copy)
                self.assertEqual(sdds.read(copy).pages, count)
                self.assertEqual(sdds.read(copy).values, structured.values)
        # A newly defined fixed parameter still supplies a page by default.
        data = sdds.SDDS()
        data.mode = sdds.SDDS_BINARY
        data.defineParameter("p", type=sdds.SDDS_LONG, fixedValue=7)
        data.save(self.path)
        self.assertEqual(sdds.read(self.path).values, {"p": [7]})
        structured = sdds.SddsFile()
        structured.binary = True
        structured.definitions["p"] = sdds.Parameter("p", "long", fixed_value="7")
        sdds.write(structured, self.path)
        self.assertEqual(sdds.read(self.path).values, {"p": [7]})
        structured.pages = 3
        sdds.write(structured, self.path)
        self.assertEqual(sdds.read(self.path).values, {"p": [7, 7, 7]})

    def test_longdouble_on_platforms_without_extended_precision(self):
        data = sdds.SDDS()
        data.defineSimpleColumn("x", sdds.SDDS_LONGDOUBLE)
        data.setColumnValueList("x", [1.25])
        data.save(self.path)
        self.assertEqual(sdds.load(self.path).getColumnValueList("x"), [1.25])
        if (sdds.sddsdata.GetTypeSize(sdds.SDDS_LONGDOUBLE) == 8 and
                "SDDS_LONGDOUBLE_64BITS" not in os.environ):
            data.mode = sdds.SDDS_BINARY
            with self.assertRaisesRegex(ValueError, "SDDS_LONGDOUBLE"):
                data.save(self.path)
            self.assertEqual(sdds.load(self.path).mode, sdds.SDDS_ASCII)

    def test_fixed_enum_page_values_must_match_header(self):
        data = sdds.SDDS()
        data.defineParameter("p", type=sdds.SDDS_ENUM, fixedValue=1, enum_values={0: "OFF", 1: "ON"})
        for value, error in (("OFF", ValueError), (0, ValueError), (2**32 + 1, OverflowError)):
            data.setParameterValue("p", value)
            with self.subTest(value=value), self.assertRaises(error):
                data.save(self.path)
        self.assertFalse(self.path.exists())

    def test_binary_utf8_string_lengths(self):
        data = sdds.SDDS()
        data.mode = sdds.SDDS_BINARY
        data.defineSimpleParameter("unit", sdds.SDDS_STRING)
        data.defineSimpleArray("labels", sdds.SDDS_STRING, 1)
        data.defineSimpleColumn("sites", sdds.SDDS_STRING)
        labels = ["β", "", "BPM.1"]
        sites = ["漢字", "🌱", ""]
        data.setParameterValue("unit", "µrad")
        data.setArrayValueList("labels", labels, [len(labels)])
        data.setColumnValueList("sites", sites)
        for order, fmt in (("big", ">i"), ("little", "<i")):
            with self.subTest(order=order), patch.dict(os.environ, SDDS_OUTPUT_ENDIANESS=order):
                data.save(self.path)
                raw = self.path.read_bytes()
                # Row count, parameter, array dimension, array entries and column cells.
                expected = struct.pack(fmt, 3) + struct.pack(fmt, 5) + "µrad".encode()
                expected += struct.pack(fmt, 3)
                for size, text in zip((2, 0, 5, 6, 4, 0), labels + sites):
                    expected += struct.pack(fmt, size) + text.encode()
                self.assertEqual(raw[raw.index(b"&data"):].split(b"\n", 1)[1], expected)
                self.assertEqual(sdds.read(self.path).values,
                                 {"unit": ["µrad"], "labels": [labels], "sites": [sites]})

    def test_fixed_only_multiple_pages(self):
        data = sdds.SDDS()
        data.defineParameter("p", type=sdds.SDDS_ENUM, fixedValue=0, enum_values={0: "OFF"})
        data.setParameterValueList("p", ["OFF", 0])
        with self.assertRaisesRegex(ValueError, "ASCII"):
            data.save(self.path)
        for mode, suffix in ((sdds.SDDS_BINARY, ".sdds"), (sdds.SDDS_ASCII, ".sdds.xz")):
            data.mode = mode
            path = self.path.with_suffix(suffix)
            data.save(path)
            self.assertEqual(sdds.read(path).values, {"p": [0, 0]})
