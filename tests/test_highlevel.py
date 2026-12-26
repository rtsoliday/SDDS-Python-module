"""High-level SDDS read/write edge cases."""

import tempfile
import unittest
from enum import IntEnum
from pathlib import Path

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
