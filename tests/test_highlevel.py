"""High-level SDDS read/write edge cases."""

import gzip
import lzma
import math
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

    def test_long_sdds6_description_survives_rejected_legacy_overwrite(self):
        # Enum-free output would use a legacy header with a 1024-byte line limit.
        description = "x" * 4096
        source = (f'SDDS6\n&column name=x, type=long, description="{description}" &end\n'
                  '&data mode=ascii &end\n1\n42\n').encode("ascii")
        for suffix, original in ((".sdds", source), (".sdds.gz", gzip.compress(source)),
                                 (".sdds.xz", lzma.compress(source))):
            path = self.path.with_suffix(suffix)
            with self.subTest(suffix=suffix):
                path.write_bytes(original)
                data = sdds.load(path)
                self.assertEqual(data.columnDefinition[0][2], description)
                self.assertEqual(data.getColumnValueList("x"), [42])
                with self.assertRaises(ValueError):
                    data.save(path)
                self.assertEqual(path.read_bytes(), original)
                structured = sdds.read(path)
                self.assertEqual(structured.definitions["x"].description, description)
                with self.assertRaises(ValueError):
                    sdds.write(structured, path)
                self.assertEqual(path.read_bytes(), original)

    def test_fixed_empty_string_stays_fixed(self):
        for column in (b"type=long", b'type=enum, enum_values="0:OFF"'):
            self.path.write_bytes(b'SDDS6\n&parameter name=p, type=string, fixed_value="" &end\n'
                                  b'&column name=x, ' + column + b' &end\n&data mode=ascii &end\n1\n0\n')
            data = sdds.read(self.path)
            self.assertEqual(data.values["p"], [""])
            self.assertEqual(data.definitions["p"].fixed_value, r"\000")
            sdds.write(data, self.path)
            self.assertIn(b"fixed_value=", self.path.read_bytes())
            self.assertEqual(sdds.read(self.path).values, data.values)
            data.values["p"] = ["changed"]
            with self.assertRaises(ValueError):
                sdds.write(data, self.path)

    def test_fixed_numeric_conflict_preserves_existing_file(self):
        original = (b"SDDS1\n&parameter name=p, type=long, fixed_value=7 &end\n"
                    b"&column name=x, type=long &end\n&data mode=ascii &end\n1\n10\n1\n20\n")
        self.path.write_bytes(original)
        data = sdds.load(self.path)
        data.setParameterValue("p", 8, page=2)
        with self.assertRaises(ValueError):
            data.save(self.path)
        self.assertEqual(self.path.read_bytes(), original)
        structured = sdds.read(self.path)
        structured.values["p"][1] = 8
        with self.assertRaises(ValueError):
            sdds.write(structured, self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_matching_fixed_values_round_trip(self):
        data = sdds.SDDS()
        for name, kind, value in (("scale", sdds.SDDS_FLOAT, 0.1),
                                  ("count", sdds.SDDS_SHORT, -32768),
                                  ("marker", sdds.SDDS_CHARACTER, "\n"),
                                  ("label", sdds.SDDS_STRING, "two words")):
            data.defineParameter(name, type=kind, fixedValue=value)
            data.setParameterValue(name, value)
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            with self.subTest(mode=mode):
                data.mode = mode
                data.save(self.path)
                structured = sdds.read(self.path)
                self.assertAlmostEqual(structured.values["scale"][0], 0.1)
                self.assertEqual(structured.values["count"], [-32768])
                self.assertEqual(structured.values["marker"], ["\n"])
                self.assertEqual(structured.values["label"], ["two words"])
                sdds.write(structured, self.path)
                again = sdds.read(self.path)
                self.assertEqual(again.values, structured.values)
                self.assertEqual(again.definitions, structured.definitions)

    def test_failed_second_page_preserves_loaded_dataset(self):
        self.path.write_bytes(b"SDDS1\n&column name=x, type=long, units=mm &end\n"
                              b"&data mode=ascii &end\n1\n10\n1\n20\n")
        broken = self.path.with_name("broken.sdds")
        broken.write_bytes(b'SDDS6\n&column name=c, type=enum, enum_values="0:OFF" &end\n'
                           b'&data mode=ascii &end\n1\n0\n2\n0\n42\n')
        data = sdds.load(self.path)
        for reader, args in ((data.load, ()), (data.loadSparse, (2, 0)), (data.loadLastRows, (1,))):
            with self.subTest(reader=reader.__name__):
                with self.assertRaisesRegex(ValueError, "page 2"):
                    reader(broken, *args)
                self.assertEqual(data.pageCount(), 2)
                self.assertEqual(data.getColumnNames(), ["x"])
                self.assertEqual(data.getColumnUnits("x"), "mm")
                self.assertEqual(data.getColumnValueLists("x"), [[10], [20]])

    def test_automatic_index_skips_open_native_dataset(self):
        self.path.write_bytes(b"SDDS1\n&column name=x, type=long &end\n&data mode=ascii &end\n1\n42\n")
        native = sdds.sddsdata
        self.assertEqual(native.InitializeInput(0, str(self.path)), 1)
        try:
            data = sdds.load(self.path)
            self.assertNotEqual(data.index, 0)
            self.assertEqual(data.getColumnValueList("x"), [42])
            self.assertEqual(native.ReadPage(0), 1)
            self.assertEqual(native.GetColumn(0, "x"), [42])
        finally:
            native.Terminate(0)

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

    def test_longdouble_python_float_range(self):
        # Loss can happen during native parsing or later when the extension
        # converts a wider long double to a Python float.
        for kind, prefix in (("parameter", ""), ("fixed", ""), ("array", "1\n"), ("column", "1\n")):
            for literal in ("1e400", "-1e-400"):
                if kind == "fixed":
                    self.path.write_text(f"SDDS4\n&parameter name=x, type=longdouble, fixed_value={literal} &end\n"
                                         "&data mode=ascii &end\n")
                else:
                    self.path.write_text(f"SDDS4\n&{kind} name=x, type=longdouble &end\n"
                                         f"&data mode=ascii &end\n{prefix}{literal}\n")
                for reader, args in ((sdds.read, ()), (sdds.loadSparse, (2, 0)), (sdds.loadLastRows, (1,))):
                    with self.subTest(kind=kind, literal=literal, reader=reader.__name__):
                        with self.assertRaisesRegex(OverflowError, "SDDS_LONGDOUBLE"):
                            reader(self.path, *args)

    def test_longdouble_subnormal_and_explicit_nonfinite_values(self):
        self.path.write_bytes(b"SDDS4\n&column name=x, type=longdouble &end\n"
                              b"&data mode=ascii &end\n5\n5e-324\n0\ninf\n-inf\nnan\n")
        values = sdds.read(self.path).values["x"][0]
        self.assertEqual(values[:4], [5e-324, 0, math.inf, -math.inf])
        self.assertTrue(math.isnan(values[4]))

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

    def test_fixed_values_must_be_readable_before_replacing_file(self):
        for kind, value, error in [(sdds.SDDS_LONGDOUBLE, "1e400", OverflowError),
                                   (sdds.SDDS_LONGDOUBLE, "1e-400", OverflowError),
                                   (sdds.SDDS_STRING, r"\377", UnicodeDecodeError)]:
            with self.subTest(value=value):
                data = sdds.SDDS()
                data.defineParameter("p", type=kind, fixedValue=value)
                self.path.write_bytes(b"original")
                with self.assertRaises(error):
                    data.save(self.path)
                self.assertEqual(self.path.read_bytes(), b"original")
        data = sdds.SDDS()
        data.defineParameter("p", type=sdds.SDDS_STRING, fixedValue=r"\303\251")
        data.save(self.path)
        self.assertEqual(sdds.load(self.path).getParameterValue("p"), "é")

    def test_ascii_quoted_strings_with_backslash_runs(self):
        strings = ["a b" + "\\" * n for n in range(6)] + ['a b' + "\\" * 2 + '"quoted"']
        for suffix in (".sdds", ".sdds.gz"):
            path = self.path.with_suffix(suffix)
            for kind in ("parameter", "array", "column", "single_column", "enum_layout"):
                with self.subTest(suffix=suffix, kind=kind):
                    data = sdds.SDDS()
                    data.mode = sdds.SDDS_BINARY
                    if kind == "enum_layout":
                        data.defineParameter("e", type=sdds.SDDS_ENUM, fixedValue=0, enum_values={0: "OK"})
                    if kind == "parameter":
                        data.defineSimpleParameter("s", sdds.SDDS_STRING)
                        data.setParameterValue("s", strings[2])
                    elif kind == "array":
                        data.defineSimpleArray("s", sdds.SDDS_STRING, 1)
                        data.setArrayValueList("s", strings, [len(strings)])
                    else:
                        data.defineSimpleColumn("s", sdds.SDDS_STRING)
                        data.setColumnValueList("s", strings)
                    if kind != "single_column":
                        data.defineSimpleColumn("id", sdds.SDDS_LONG)
                        data.setColumnValueList("id", list(range(len(strings))))
                    data.save(path)
                    saved = sdds.read(path)
                    saved.binary = False
                    sdds.write(saved, path)
                    actual = sdds.read(path)
                    self.assertFalse(actual.binary)
                    self.assertEqual(actual.values, saved.values)

    def test_lossy_legacy_quotes_preserve_original(self):
        for field in (b'&description text="Sample \\"A\\"" &end\n',
                      b'&parameter name=p,type=string,fixed_value="\\"abc\\"" &end\n',
                      b'&column name=y,type=string,description="Sample \\"A\\"" &end\n'):
            original = (b"SDDS6\n" + field + b"&column name=x,type=long &end\n&data mode=ascii &end\n1\n"
                        + (b"sample " if field.startswith(b"&column") else b"") + b"42\n")
            for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
                with self.subTest(field=field, mode=mode):
                    self.path.write_bytes(original)
                    data = sdds.read(self.path)
                    data.binary = mode == sdds.SDDS_BINARY
                    with self.assertRaisesRegex(ValueError, "quotes"):
                        sdds.write(data, self.path)
                    self.assertEqual(self.path.read_bytes(), original)

    def test_representable_header_quotes_round_trip(self):
        for with_enum in (False, True):
            data = sdds.SDDS()
            if with_enum:
                data.defineParameter("e", type=sdds.SDDS_ENUM, fixedValue=0, enum_values={0: "OK"})
            text = 'Sample "A"' if with_enum else r'Sample \"A\"'
            data.setDescription(text, "")
            data.defineParameter("p", type=sdds.SDDS_STRING, fixedValue=r"\042abc\042")
            data.save(self.path)
            for _ in range(2):
                loaded = sdds.read(self.path)
                self.assertEqual(loaded.description.text, text)
                self.assertEqual(loaded.values["p"], ['"abc"'])
                sdds.write(loaded, self.path)

    def test_legacy_header_does_not_silently_fold_newlines(self):
        for mode in (sdds.SDDS_BINARY, sdds.SDDS_ASCII):
            for fixed in (True, False):
                with self.subTest(mode=mode, fixed=fixed):
                    data = sdds.SDDS()
                    data.mode = mode
                    data.defineParameter("p", type=sdds.SDDS_STRING,
                                         fixedValue="one\ntwo" if fixed else r"one\012two")
                    data.setParameterValue("p", "one\ntwo")
                    if not fixed:
                        data.setDescription("one\ntwo", "")
                    self.path.write_bytes(b"original")
                    with self.assertRaisesRegex(ValueError, "newlines"):
                        data.save(self.path)
                    self.assertEqual(self.path.read_bytes(), b"original")
                    if fixed:
                        data.defineParameter("e", type=sdds.SDDS_ENUM, enum_values={0: "OK"}, fixedValue=0)
                    else:
                        data.setDescription("", "")
                    data.save(self.path)
                    self.assertEqual(sdds.load(self.path).getParameterValue("p"), "one\ntwo")

    @unittest.skipIf(os.name == "nt", "POSIX symbolic links")
    def test_dangling_directory_link_does_not_create_a_regular_file(self):
        target = self.path.with_name("missing")
        for suffix in ("/", "/."):
            os.symlink(target.name + suffix, self.path)
            with self.assertRaises(FileNotFoundError):
                sdds.SDDS().save(self.path)
            self.assertFalse(target.exists())
            self.path.unlink()

    def test_gzip_end_of_input(self):
        path = self.path.with_suffix(".gz")
        for counted in (False, True):
            header = (b"SDDS1\n&column name=x, type=long &end\n"
                      + (b"&data mode=ascii &end\n2\n" if counted else
                         b"&data mode=ascii, no_row_counts=1 &end\n"))
            for ending in (b"\n", b""):
                content = gzip.compress(header + b"1\n2" + ending)
                for reader, args, expected in ((sdds.load, (), [1, 2]), (sdds.loadSparse, (2, 0), [1]),
                                               (sdds.loadLastRows, (1,), [2])):
                    with self.subTest(counted=counted, ending=ending, reader=reader.__name__):
                        path.write_bytes(content)
                        self.assertEqual(reader(path, *args).getColumnValueLists("x"), [expected])
                        path.write_bytes(content[:-4])
                        with self.assertRaises(ValueError):
                            reader(path, *args)
