"""Round-trip tests for the native sddsdata conversion routines."""

from enum import IntEnum
import gzip
import math
from pathlib import Path
import tempfile
import unittest

import sdds
from sdds import sddsdata


class TestNativeValues(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.filename = str(Path(folder.name) / "test.sdds")
        self.index = 980

    def start_output(self, mode=sdds.SDDS_BINARY):
        self.assertEqual(sddsdata.InitializeOutput(self.index, mode, 1, "", "", self.filename), 1)
        self.addCleanup(sddsdata.Terminate, self.index)

    def test_active_index_cannot_be_reinitialized(self):
        other = Path(self.filename).with_name("other.sdds")
        other.write_bytes(b"original")
        for index in (-1, 1001):
            with self.assertRaises(IndexError):
                sddsdata.IsDatasetOpen(index)
        self.assertIs(sddsdata.IsDatasetOpen(self.index), False)
        self.start_output()
        self.assertIs(sddsdata.IsDatasetOpen(self.index), True)
        for initializer, args in [
            (sddsdata.InitializeInput, (str(other),)),
            (sddsdata.InitializeOutput, (sdds.SDDS_BINARY, 1, "", "", str(other))),
            (sddsdata.InitializeAppend, (str(other),)),
            (sddsdata.InitializeAppendToPage, (str(other), 1)),
            (sddsdata.InitializeCopy, (self.index, str(other), "w")),
            (sddsdata.InitHeaderlessInput, (str(other),)),
        ]:
            with self.subTest(initializer=initializer), self.assertRaisesRegex(RuntimeError, "already open"):
                initializer(self.index, *args)
        self.assertEqual(other.read_bytes(), b"original")
        self.assertEqual(sddsdata.DefineSimpleColumn(self.index, "a", "", sdds.SDDS_LONG), 1)
        self.assertEqual(sddsdata.WriteLayout(self.index), 1)
        self.assertEqual(sddsdata.StartPage(self.index, 1), 1)
        self.assertEqual(sddsdata.SetColumn(self.index, 0, [42]), 1)
        self.assertEqual(sddsdata.WritePage(self.index), 1)
        self.assertEqual(sddsdata.Terminate(self.index), 1)
        self.assertIs(sddsdata.IsDatasetOpen(self.index), False)
        self.assertEqual(sddsdata.InitializeInput(self.index, str(other)), 0)
        sddsdata.ClearErrors()
        self.assertIs(sddsdata.IsDatasetOpen(self.index), False)
        self.assertEqual(sddsdata.InitializeInput(self.index, self.filename), 1)
        self.assertIs(sddsdata.IsDatasetOpen(self.index), True)
        self.assertEqual(sddsdata.ReadPage(self.index), 1)
        self.assertEqual(sddsdata.GetColumn(self.index, 0), [42])

    def test_layout_arguments_cannot_wrap_to_32_bits(self):
        path = Path(self.filename)
        path.write_bytes(b"original")
        with self.assertRaises(OverflowError):
            sddsdata.InitializeOutput(self.index, sdds.SDDS_ASCII, 2**32, "", "", self.filename)
        self.assertEqual(path.read_bytes(), b"original")
        self.start_output()
        with self.assertRaises(OverflowError):
            sddsdata.DefineSimpleArray(self.index, "a", "", sdds.SDDS_LONG, 2**32 + 1)
        with self.assertRaises(OverflowError):
            sddsdata.DefineSimpleColumn(self.index, "col", "", 2**32 + sdds.SDDS_LONG)

    def test_invalid_fixed_numbers_are_rejected_at_definition(self):
        self.start_output()
        invalid = [
            (sdds.SDDS_SHORT, 32768), (sdds.SDDS_USHORT, "-1"),
            (sdds.SDDS_LONG, "-2147483649"), (sdds.SDDS_ULONG, 2**32),
            (sdds.SDDS_LONG64, 2**63), (sdds.SDDS_ULONG64, str(2**64)),
            (sdds.SDDS_LONG, 1.5), (sdds.SDDS_SHORT, "1_2"),
            (sdds.SDDS_FLOAT, "1e80"), (sdds.SDDS_DOUBLE, "12.5ms"),
        ]
        for kind, value in invalid:
            with self.subTest(value=value), self.assertRaises((ValueError, OverflowError)):
                sddsdata.DefineParameter(self.index, "fixed", "", "", "", "", kind, value)
        self.assertEqual(sddsdata.ParameterCount(self.index), 0)

    def test_fixed_numbers_and_characters(self):
        class Codes(IntEnum):
            active = 1

        values = [
            (sdds.SDDS_LONG, Codes.active),
            (sdds.SDDS_SHORT, -(2**15)), (sdds.SDDS_USHORT, 2**16 - 1),
            (sdds.SDDS_LONG, -(2**31)), (sdds.SDDS_ULONG, 2**32 - 1),
            (sdds.SDDS_LONG64, -(2**63)), (sdds.SDDS_ULONG64, 2**64 - 1),
            (sdds.SDDS_DOUBLE, -1.25), (sdds.SDDS_FLOAT, 0.0),
            (sdds.SDDS_CHARACTER, "é"), (sdds.SDDS_CHARACTER, " "),
            (sdds.SDDS_CHARACTER, '"'), (sdds.SDDS_CHARACTER, "\n"),
        ]
        data = sdds.SDDS()
        for i, (kind, value) in enumerate(values):
            data.defineParameter(f"v{i}", type=kind, fixedValue=value)
        data.defineSimpleColumn("rows", sdds.SDDS_LONG)
        data.setColumnValueList("rows", [1])
        for mode in (sdds.SDDS_BINARY, sdds.SDDS_ASCII):
            data.mode = mode
            data.save(self.filename)
            for _ in range(2):
                loaded = sdds.load(self.filename)
                for i, (_, value) in enumerate(values):
                    self.assertEqual(loaded.getParameterValue(f"v{i}"), value)
                loaded.save(self.filename)

    def test_fixed_parameter_assignment_must_match_decoded_header(self):
        self.start_output(sdds.SDDS_ASCII)
        i = self.index
        cases = [
            # Type, header value, matching assignment, conflicting assignment.
            (sdds.SDDS_SHORT, "-32768", -32768, 0),
            (sdds.SDDS_USHORT, 65535, 65535, 1),
            (sdds.SDDS_LONG, "007", 7, 8),
            (sdds.SDDS_ULONG, 2**32 - 1, 2**32 - 1, 2**32 - 2),
            (sdds.SDDS_LONG64, -(2**63), -(2**63), -(2**63) + 1),
            (sdds.SDDS_ULONG64, 2**64 - 1, 2**64 - 1, 2**64 - 2),
            (sdds.SDDS_CHARACTER, r"\377", "ÿ", "y"),
            (sdds.SDDS_STRING, r"two\nwords", "two\nwords", "two words"),
            (sdds.SDDS_ENUM, 0, "OFF", "ON"),
            (sdds.SDDS_FLOAT, "0.1", 0.1, 0.2),
            (sdds.SDDS_DOUBLE, "-0.0", 0.0, 1.0),
            (sdds.SDDS_LONGDOUBLE, "1.0000000000000000001", 1.0, 1.25),
        ]
        for kind in (sdds.SDDS_FLOAT, sdds.SDDS_DOUBLE, sdds.SDDS_LONGDOUBLE):
            cases.append((kind, "nan", math.nan, 0.0))
        for n, (kind, fixed, _, _) in enumerate(cases):
            mapping = "0:OFF,1:ON" if kind == sdds.SDDS_ENUM else None
            self.assertEqual(sddsdata.DefineParameter(i, f"p{n}", "", "", "", "", kind, fixed, mapping), n)
        self.assertEqual(sddsdata.WriteLayout(i), 1)
        self.assertEqual(sddsdata.StartPage(i, 0), 1)
        for n, (kind, fixed, match, conflict) in enumerate(cases):
            with self.subTest(kind=kind, fixed=fixed):
                self.assertEqual(sddsdata.SetParameter(i, n, match), 1)
                with self.assertRaisesRegex(ValueError, f"fixed.*p{n}"):
                    sddsdata.SetParameter(i, f"p{n}", conflict)
                actual = sddsdata.GetParameter(i, n)
                if fixed == "nan":
                    self.assertTrue(math.isnan(actual))
                elif kind == sdds.SDDS_FLOAT:
                    self.assertAlmostEqual(actual, match)
                else:
                    self.assertEqual(actual, 0 if kind == sdds.SDDS_ENUM else match)

    def test_column_and_array_conversions_snapshot_mutable_lists(self):
        class UpdateNext:
            def __init__(self, target):
                self.target = target

            def __index__(self):
                self.target[1] = 99
                return 1

        self.start_output()
        i = self.index
        self.assertEqual(sddsdata.DefineSimpleColumn(i, "x", "", sdds.SDDS_LONG), 1)
        self.assertEqual(sddsdata.DefineSimpleArray(i, "a", "", sdds.SDDS_LONG, 2), 1)
        self.assertEqual(sddsdata.WriteLayout(i), 1)
        self.assertEqual(sddsdata.StartPage(i, 2), 1)
        column, array, shape = [None, 2], [None, 3], [None, 2]
        for source in (column, array, shape):
            source[0] = UpdateNext(source)
        self.assertEqual(sddsdata.SetColumn(i, "x", column), 1)
        self.assertEqual(sddsdata.SetArray(i, "a", array, shape), 1)
        self.assertEqual(sddsdata.GetColumn(i, "x"), [1, 2])
        self.assertEqual(sddsdata.GetArray(i, "a"), [1, 3])
        self.assertEqual(sddsdata.GetArrayDimensions(i, "a"), [1, 2])
        self.assertEqual([source[1] for source in (column, array, shape)], [99, 99, 99])

    def test_float_overflow_is_not_written_as_infinity(self):
        self.start_output()
        self.assertEqual(sddsdata.DefineSimpleColumn(self.index, "f", "", sdds.SDDS_FLOAT), 1)
        self.assertEqual(sddsdata.WriteLayout(self.index), 1)
        self.assertEqual(sddsdata.StartPage(self.index, 1), 1)
        with self.assertRaises(OverflowError):
            sddsdata.SetColumn(self.index, "f", [1e80])
        self.assertEqual(sddsdata.SetColumn(self.index, "f", [float("inf")]), 1)

    def test_type_indices_and_modes_cannot_wrap(self):
        self.start_output()
        i = self.index
        self.addCleanup(sddsdata.SetAutoCheckMode, sddsdata.SetAutoCheckMode(0))
        for kind in ("Parameter", "Array", "Column"):
            dimensions = (1,) if kind == "Array" else ()
            define = getattr(sddsdata, "DefineSimple" + kind)
            self.assertEqual(define(i, "field", "", sdds.SDDS_LONG, *dimensions), 1)
            get_type = getattr(sddsdata, "Get" + kind + "Type")
            check = getattr(sddsdata, "Check" + kind)
            self.assertEqual(get_type(i, 0), sdds.SDDS_LONG)
            for offset in (2**32, -(2**32)):
                with self.subTest(kind=kind, offset=offset), self.assertRaises(OverflowError):
                    get_type(i, offset)
                with self.subTest(kind=kind, offset=offset), self.assertRaises(OverflowError):
                    check(i, "field", "", offset + sdds.SDDS_LONG)
        for function, args in [
            (sddsdata.GetTypeName, (2**32 + sdds.SDDS_ENUM,)),
            (sddsdata.GetTypeSize, (2**32 + sdds.SDDS_LONG,)),
            (sddsdata.SetDataMode, (i, 2**32 + sdds.SDDS_ASCII)),
            (sddsdata.DeferSavingLayout, (i, 2**32)),
            (sddsdata.SetAutoCheckMode, (2**32,)),
            (sddsdata.SetAutoCheckMode, (-1,)),
        ]:
            with self.subTest(function=function, args=args), self.assertRaises(OverflowError):
                function(*args)
        self.assertEqual(sddsdata.SetAutoCheckMode(2**32 - 1), 0)
        self.assertEqual(sddsdata.SetAutoCheckMode(0), 2**32 - 1)

    def test_fixed_character_escapes(self):
        self.start_output()
        for value in (r"\777", r"\400", r"\08", r"\999", r"\0000", r"\123x", r"\n!", r"\q", "\\雪", "雪"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sddsdata.DefineParameter(self.index, "bad", "", "", "", "", sdds.SDDS_CHARACTER, value)
        self.assertEqual(sddsdata.ParameterCount(self.index), 0)
        self.assertEqual(sddsdata.Terminate(self.index), 1)

        data = sdds.SDDS()
        escapes = {r"\0": "\0", r"\32": "\032", r"\377": "ÿ", r"\n": "\n", r"\\": "\\",
                   r"\!": "!", r'\"': '"', r"\?": "?"}
        for i, text in enumerate(escapes):
            data.defineParameter(f"p{i}", type=sdds.SDDS_CHARACTER, fixedValue=text)
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            data.mode = mode
            data.save(self.filename)
            for _ in range(2):
                loaded = sdds.load(self.filename)
                self.assertEqual(loaded.parameterData, [[c] for c in escapes.values()])
                loaded.save(self.filename)

    def test_invalid_later_row_value_leaves_entire_row_unchanged(self):
        self.start_output()
        i = self.index
        self.assertEqual(sddsdata.DefineSimpleColumn(i, "name", "", sdds.SDDS_STRING), 1)
        self.assertEqual(sddsdata.DefineSimpleColumn(i, "x", "", sdds.SDDS_SHORT), 1)
        self.assertEqual(sddsdata.DefineSimpleColumn(i, "state", "", sdds.SDDS_ENUM, "0:OFF,1:ON"), 1)
        self.assertEqual(sddsdata.WriteLayout(i), 1)
        self.assertEqual(sddsdata.StartPage(i, 2), 1)
        self.assertEqual(sddsdata.SetRowValues(i, 0, ["name", "雪", 1, 9, "state", "ON"]), 1)
        for key, value, error in [("state", 2, ValueError), ("x", 32768, OverflowError),
                                  ("missing", 1, KeyError)]:
            for row in (0, 1):
                with self.subTest(key=key, row=row), self.assertRaises(error):
                    sddsdata.SetRowValues(i, row, ["name", "changed", "x", 11, key, value])
                self.assertEqual(sddsdata.RowCount(i), 1)
                self.assertEqual(sddsdata.GetColumn(i, "name"), ["雪"])
                self.assertEqual(sddsdata.GetColumn(i, "x"), [9])
                self.assertEqual(sddsdata.GetColumn(i, "state"), [1])

    def test_last_rows_without_ascii_row_counts(self):
        content = (b"SDDS6\n&column name=x, type=long &end\n&column name=y, type=string &end\n"
                   b'&column name=z, type=enum, enum_values="0:OFF,1:ON" &end\n'
                   b"&data mode=ascii, no_row_counts=1 &end\n"
                   b"1 a 1\n2 b 0\n3 c 1\n\n4 d 0\n\n5 e 1\n6 f 0\n7 g 1\n8 h 0\n")
        for suffix, source in [("", content), (".gz", gzip.compress(content))]:
            path = Path(self.filename + suffix)
            path.write_bytes(source)
            with self.subTest(suffix=suffix):
                loaded = sdds.loadLastRows(path, 2)
                self.assertEqual(loaded.getColumnValueLists("x"), [[2, 3], [4], [7, 8]])
                self.assertEqual(loaded.getColumnValueLists("y"), [["b", "c"], ["d"], ["g", "h"]])
                self.assertEqual(loaded.getColumnValueLists("z"), [[0, 1], [0], [1, 0]])

    def test_float_underflow_does_not_silently_become_zero(self):
        self.start_output()
        i = self.index
        self.assertEqual(sddsdata.DefineSimpleColumn(i, "f", "", sdds.SDDS_FLOAT), 1)
        self.assertEqual(sddsdata.WriteLayout(i), 1)
        self.assertEqual(sddsdata.StartPage(i, 2), 1)
        for value in (1e-80, -1e-80):
            with self.assertRaises(OverflowError):
                sddsdata.SetColumn(i, "f", [0, value])
        self.assertEqual(sddsdata.SetColumn(i, "f", [0, 2.0**-140]), 1)
        self.assertEqual(sddsdata.GetColumn(i, "f"), [0, 2.0**-140])

    def test_escaped_nul_cannot_truncate_a_fixed_string(self):
        self.start_output()
        self.assertEqual(sddsdata.DefineParameter(self.index, "p", "", "", "", "",
                                                  sdds.SDDS_STRING, r"abc\000def"), 0)
        with self.subTest(api="WriteLayout"), self.assertRaisesRegex(ValueError, "NUL"):
            sddsdata.WriteLayout(self.index)
        self.assertEqual(sddsdata.Terminate(self.index), 1)

        path = Path(self.filename)
        path.write_bytes(b"original")
        # The toolkit accumulates up to three digits in base eight, even
        # accepting 8 and 9, and stores the result in one byte.
        for text in (r"a\0b", r"\00tail", r"abc\000", r"\0000", r"abc\000\377",
                     r"\\\000tail", r"a\400b", r"a\380b"):
            with self.subTest(text=text):
                data = sdds.SDDS()
                data.defineParameter("p", type=sdds.SDDS_STRING, fixedValue=text)
                with self.assertRaisesRegex(ValueError, "NUL"):
                    data.save(path)
                self.assertEqual(path.read_bytes(), b"original")

    def test_valid_fixed_string_escapes_round_trip(self):
        cases = [(r"\0", ""), (r"\00", ""), (r"\000", ""),
                 (r"abc\\000def", r"abc\000def"), (r"\\\012", "\\\n"),
                 (r"\0123", "\n3"), (r"\303\251", "é")]
        data = sdds.SDDS()
        for i, (text, _) in enumerate(cases):
            data.defineParameter(f"p{i}", type=sdds.SDDS_STRING, fixedValue=text)
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            with self.subTest(mode=mode):
                data.mode = mode
                data.save(self.filename)
                for _ in range(2):
                    loaded = sdds.load(self.filename)
                    self.assertEqual(loaded.parameterData, [[value] for _, value in cases])
                    loaded.save(self.filename)
