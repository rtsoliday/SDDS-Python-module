"""Exercise the installed package, including its native SDDS library."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

import sdds
from sdds import sddsdata


TOOLKIT = Path(os.environ.get("SDDS_ROOT", Path(__file__).resolve().parents[2] / "SDDS"))
FIXTURES = TOOLKIT / "SDDSlib" / "testdata" / "enums"
STATES = {0: "OFF", 10: "ON", -1: "FAULT"}


class TestSDDS(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sdds"

    def test_public_api(self):
        from sdds.sddsdata import ParseEnumValues
        self.assertIs(ParseEnumValues, sddsdata.ParseEnumValues)
        self.assertEqual(sdds.SDDS_ENUM, 12)
        self.assertEqual(sdds.SDDS_NUM_TYPES, 12)
        self.assertEqual(sdds.sdds_data_type_to_string(12), "SDDS_ENUM")
        self.assertEqual(sdds.sdds_data_type_to_short_string(12), "enum")
        self.assertEqual(sdds.sdds_short_string_to_data_type("enum"), 12)
        self.assertEqual(sddsdata.IdentifyType("enum"), 12)
        self.assertEqual(sddsdata.GetTypeName(12), "enum")
        self.assertEqual(sddsdata.GetTypeSize(12), 4)
        if sys.platform == "win32":
            self.assertEqual(Path(sddsdata.__file__).name, f"sddsdata{sys.version_info.minor}.pyd")

    def test_enum_round_trip(self):
        labels = {-2**31: 'a,b:c\\d"e\n\r\t雪 ', 2**31 - 1: "max"}
        data = sdds.SDDS()
        data.defineParameter("fixed", type=sdds.SDDS_ENUM, fixedValue=0, enum_values=STATES)
        data.defineSimpleParameter("mode", sdds.SDDS_ENUM, "0:Auto,1:Manual")
        data.defineSimpleArray("grid", sdds.SDDS_ENUM, 2, STATES)
        data.defineColumn("state", type=sdds.SDDS_ENUM, enum_values=STATES)
        data.defineSimpleColumn("quality", sdds.SDDS_ENUM, labels)
        data.setParameterValueList("mode", ["Manual", 0])
        data.setArrayValueLists("grid", [[10, "OFF", -1, 10], ["ON"]], [[2, 2], [1, 1]])
        data.setColumnValueLists("state", [["FAULT", 10], [0]])
        data.setColumnValueLists("quality", [list(labels.values()), [-2**31]])
        for mode in [sdds.SDDS_ASCII, sdds.SDDS_BINARY]:
            for suffix in [".sdds", ".sdds.gz", ".sdds.xz"]:
                with self.subTest(mode=mode, suffix=suffix):
                    path = self.path.with_suffix(suffix)
                    data.mode = mode
                    data.save(path)
                    if suffix == ".sdds":
                        self.assertTrue(path.read_bytes().startswith(b"SDDS6"))
                    loaded = sdds.load(path)
                    # SDDS_InitializeOutput forces XZ output to binary.
                    self.assertEqual(loaded.mode, sdds.SDDS_BINARY if suffix.endswith(".xz") else mode)
                    self.assertEqual(loaded.getParameterValueList("fixed"), [0, 0])
                    self.assertEqual(loaded.getParameterValueList("mode"), [1, 0])
                    self.assertEqual(loaded.getParameterEnumValues("mode"), {0: "Auto", 1: "Manual"})
                    self.assertEqual(loaded.getArrayDatatype("grid"), sdds.SDDS_ENUM)
                    self.assertEqual(loaded.getArrayEnumValues("grid"), STATES)
                    self.assertEqual(loaded.getArrayValueLists("grid"), [[10, 0, -1, 10], [10]])
                    self.assertEqual(loaded.getArrayDimensionLists("grid"), [[2, 2], [1, 1]])
                    self.assertEqual(loaded.getColumnDatatype("state"), sdds.SDDS_ENUM)
                    self.assertEqual(loaded.getColumnValueLists("state"), [[-1, 10], [0]])
                    self.assertEqual(loaded.getColumnEnumValues("state"), STATES)
                    self.assertEqual(list(loaded.getColumnEnumValues("quality").items()), list(labels.items()))
                    self.assertEqual(loaded.getColumnValueLists("quality"), [list(labels), [-2**31]])
                    structured = sdds.read(path)
                    self.assertEqual(structured.pages, 2)
                    self.assertEqual(structured.definitions["fixed"].fixed_value, "0")
                    self.assertEqual(sdds.parse_enum_values(structured.definitions["grid"].enum_values), STATES)
                    copy = self.path.with_name("copy.sdds")
                    sdds.write(structured, copy)
                    reread = sdds.read(copy)
                    self.assertEqual(reread.definitions, structured.definitions)
                    self.assertEqual(reread.values, structured.values)
                    self.assertEqual(reread.array_dims, structured.array_dims)

    def test_native_rows_in_column_major_file(self):
        index = 1000
        mapping = "0:OFF,10:ON,-1:FAULT"
        self.assertEqual(sddsdata.InitializeOutput(index, sdds.SDDS_BINARY, 1, "", "", str(self.path)), 1)
        try:
            sddsdata.SetColumnMajorOrder(index)
            self.assertEqual(sddsdata.DefineSimpleParameter(index, "p", "", 12, mapping), 1)
            self.assertEqual(sddsdata.DefineSimpleArray(index, "a", "", 12, 1, mapping), 1)
            self.assertEqual(sddsdata.DefineSimpleColumn(index, "c", "", 12, mapping), 1)
            self.assertEqual(sddsdata.DefineSimpleColumn(index, "d", "", sdds.SDDS_LONG), 1)
            self.assertEqual(sddsdata.WriteLayout(index), 1)
            self.assertEqual(sddsdata.StartPage(index, 2), 1)
            self.assertEqual(sddsdata.SetParameter(index, "p", "ON"), 1)
            self.assertEqual(sddsdata.SetArray(index, "a", ["FAULT"], [1]), 1)
            self.assertEqual(sddsdata.SetRowValues(index, 0, ["c", "OFF", "d", 123]), 1)
            self.assertEqual(sddsdata.SetRowValues(index, 1, [0, -1, 1, 456]), 1)
            self.assertEqual(sddsdata.WritePage(index), 1)
        finally:
            sddsdata.Terminate(index)
        result = sdds.read(self.path)
        self.assertEqual(result.values, {"p": [10], "a": [[-1]], "c": [[0, -1]], "d": [[123, 456]]})
        for index in [-1, 1001]:
            with self.assertRaises(IndexError):
                sddsdata.GetMode(index)

    def test_bad_inputs(self):
        data = sdds.SDDS()
        for mapping in [None, "", "0:ON,0:OFF", "0:a,1:a", "2147483648:x", r"1:a\q", "0:a\0b"]:
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                data.defineSimpleColumn("c", sdds.SDDS_ENUM, mapping)
        with self.assertRaises(ValueError):
            data.defineSimpleParameter("p", sdds.SDDS_LONG, STATES)
        with self.assertRaises(ValueError):
            data.defineParameter("p", type=12, fixedValue=99, enum_values=STATES)
        with self.assertRaises(ValueError):
            data.defineArray("a", type=12, fieldLength=2, enum_values=STATES)
        with self.assertRaises(ValueError):
            data.defineColumn("c", type=12, formatString="%d", enum_values=STATES)
        data.defineSimpleColumn("c", 12, STATES)
        for value in [3, "on", 10.5, 2**31, -(2**31) - 1]:
            data.setColumnValueList("c", [value])
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError, OverflowError)):
                data.save(self.path)
        data.setColumnValueList("c", ["ON"])
        data.save(self.path)
        self.assertEqual(sdds.load(self.path).getColumnValue("c"), 10)

    def test_native_copy_and_append(self):
        data = sdds.SDDS()
        data.defineSimpleColumn("state", sdds.SDDS_ENUM, STATES)
        data.setColumnValueList("state", [0, 10, -1])
        copy = self.path.with_name("copy.sdds")
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            data.mode = mode
            data.save(self.path)
            self.assertEqual(sddsdata.InitializeInput(21, str(self.path)), 1)
            try:
                self.assertEqual(sddsdata.InitializeCopy(22, 21, str(copy), "w"), 1)
                try:
                    self.assertEqual(sddsdata.WriteLayout(22), 1)
                    self.assertEqual(sddsdata.ReadPage(21), 1)
                    self.assertEqual(sddsdata.CopyPage(22, 21), 1)
                    self.assertEqual(sddsdata.WritePage(22), 1)
                finally:
                    sddsdata.Terminate(22)
            finally:
                sddsdata.Terminate(21)
            self.assertEqual(sddsdata.InitializeAppend(22, str(copy)), 1)
            try:
                self.assertEqual(sddsdata.StartPage(22, 2), 1)
                self.assertEqual(sddsdata.SetColumn(22, "state", ["ON", "FAULT"]), 1)
                self.assertEqual(sddsdata.WritePage(22), 1)
            finally:
                sddsdata.Terminate(22)
            result = sdds.load(copy)
            self.assertEqual(result.getColumnEnumValues("state"), STATES)
            self.assertEqual(result.getColumnValueLists("state"), [[0, 10, -1], [10, -1]])

    def test_later_page_errors_and_cleanup(self):
        self.path.write_bytes(b"SDDS6\n&column name=c, type=enum, enum_values=\"0:OFF\" &end\n"
                              b"&data mode=ascii &end\n1\n0\n2\n0\n42\n")
        for reader in (sdds.load, lambda path: sdds.loadSparse(path, 2, 0)):
            with self.assertRaisesRegex(ValueError, "page 2"):
                reader(self.path)
        self.path.unlink()
        self.path.write_bytes(b"SDDS6\n&column name=c, type=enum &end\n&data mode=ascii &end\n")
        with self.assertRaises(ValueError):
            sdds.load(self.path)
        self.path.unlink()

    def test_array_shape_validation_precedes_writing(self):
        data = sdds.SDDS()
        data.defineSimpleArray("a", sdds.SDDS_LONG, 2)
        self.path.write_bytes(b"original")
        for shape in [[2], [2, 2], [-1, -2]]:
            data.setArrayValueList("a", [1, 2], shape)
            with self.assertRaises(ValueError):
                data.save(self.path)
            self.assertEqual(self.path.read_bytes(), b"original")

    def test_structured_read_rejects_name_collisions(self):
        data = sdds.SDDS()
        data.defineSimpleColumn("x", sdds.SDDS_LONG)
        data.defineSimpleParameter("x", sdds.SDDS_ENUM, STATES)
        data.setParameterValue("x", 10)
        data.setColumnValueList("x", [42])
        data.save(self.path)
        with self.assertRaisesRegex(ValueError, "sdds.load"):
            sdds.read(self.path)
        result = sdds.load(self.path)
        self.assertEqual(result.getColumnValue("x"), 42)
        self.assertEqual(result.getParameterValue("x"), 10)

    def test_partial_and_repeated_load(self):
        data = sdds.SDDS()
        data.defineSimpleColumn("state", 12, STATES)
        data.setColumnValueLists("state", [[0, -1, 10, 0], [10, 0], []])
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            data.mode = mode
            data.save(self.path)
            result = sdds.load(self.path)
            result.load(self.path)
            self.assertEqual(result.pageCount(), 3)
            result.loadSparse(self.path, 2, 1)
            self.assertEqual(result.pageCount(), 3)
            self.assertEqual(result.getColumnValueLists("state"), [[-1, 0], [0], []])
            result.loadLastRows(self.path, 1)
            self.assertEqual(result.pageCount(), 3)
            self.assertEqual(result.getColumnValueLists("state"), [[0], [0], []])
            with self.assertRaises(ValueError):
                result.getColumnValue("state", 1, 2)
            with self.assertRaises(ValueError):
                result.getColumnValueList("state", 4)

    def test_legacy_types_and_integer_limits(self):
        samples = [(sdds.SDDS_SHORT, -2**15), (sdds.SDDS_USHORT, 2**16 - 1),
                   (sdds.SDDS_LONG, -2**31), (sdds.SDDS_ULONG, 2**32 - 1),
                   (sdds.SDDS_LONG64, -2**63), (sdds.SDDS_ULONG64, 2**64 - 1),
                   (sdds.SDDS_FLOAT, 1.5), (sdds.SDDS_DOUBLE, -2.25),
                   (sdds.SDDS_CHARACTER, "X"), (sdds.SDDS_STRING, "two words")]
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            data = sdds.SDDS()
            data.mode = mode
            for kind, value in samples:
                data.defineSimpleParameter(f"p{kind}", kind)
                data.defineColumn(f"c{kind}", units="u", type=kind)
                data.defineArray(f"a{kind}", units="v", type=kind)
                data.setParameterValue(f"p{kind}", value)
                data.setColumnValueList(f"c{kind}", [value])
                data.setArrayValueList(f"a{kind}", [value], [1])
            data.save(self.path)
            self.assertFalse(self.path.read_bytes().startswith(b"SDDS6"))
            loaded = sdds.load(self.path)
            self.assertEqual(len(loaded.parameterDefinition[0]), 6)
            self.assertEqual(len(loaded.columnDefinition[0]), 6)
            self.assertEqual(len(loaded.arrayDefinition[0]), 8)
            for kind, value in samples:
                self.assertEqual(loaded.getParameterValue(f"p{kind}"), value)
                self.assertEqual(loaded.getColumnValue(f"c{kind}"), value)
                self.assertEqual(loaded.getArrayValueList(f"a{kind}"), [value])
                self.assertEqual(loaded.getColumnUnits(f"c{kind}"), "u")
                self.assertEqual(loaded.getArrayUnits(f"a{kind}"), "v")
                self.assertIsNone(loaded.getColumnEnumValues(f"c{kind}"))

    def test_legacy_example(self):
        example = Path(__file__).resolve().parents[1] / "demo" / "pythonReadExample.sdds"
        legacy = sdds.read(example)
        self.assertEqual(legacy.pages, 2)
        sdds.write(legacy, self.path)
        self.assertTrue(self.path.read_bytes().startswith(b"SDDS1"))
        again = sdds.read(self.path)
        self.assertEqual(again.values, legacy.values)
        self.assertEqual(again.definitions, legacy.definitions)
        self.assertEqual(again.array_dims, legacy.array_dims)

    @unittest.skipUnless((FIXTURES / "manifest.txt").is_file(), "SDDS 6 toolkit fixtures unavailable")
    def test_toolkit_fixtures(self):
        for line in (FIXTURES / "manifest.txt").read_text().splitlines():
            valid, name = line.split()
            with self.subTest(name=name):
                if valid == "1":
                    self.assertEqual(sdds.load(FIXTURES / name).pageCount(), 1)
                else:
                    with self.assertRaises(ValueError):
                        sdds.load(FIXTURES / name)


if __name__ == "__main__":
    unittest.main()
