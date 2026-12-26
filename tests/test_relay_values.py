"""End-to-end tests for values read through the installed native extension."""

import gzip
import lzma
import math
import os
import struct
import tempfile
import unittest
from pathlib import Path

import sdds


FORMATS = ((".sdds", bytes), (".sdds.gz", gzip.compress), (".sdds.xz", lzma.compress))


def binary_value(kind, dtype, endian, value, column_major=False):
    order = "<" if endian == "little" else ">"
    header = (f"SDDS5\n&{kind} name=x,type={dtype} &end\n"
              f"&data mode=binary,endian={endian},column_major_order={int(column_major)} &end\n")
    return (header.encode() + struct.pack(order + "i", int(kind == "column"))
            + (struct.pack(order + "i", 1) if kind == "array" else b"") + value)


def x87(significand, power, negative, endian):
    # The SDDS byte swap reverses the first twelve bytes of the padded slot.
    raw = struct.pack("<QH6x", significand, (16383 + power) | (negative << 15))
    return raw if endian == "little" else raw[:12][::-1] + raw[12:]


class TestRelayValues(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "input.sdds"

    def fixtures(self, data):
        for suffix, compress in FORMATS:
            path = self.path.with_suffix(suffix)
            path.write_bytes(compress(data))
            yield path

    def test_complete_numeric_token_and_range(self):
        cases = (
            ("short", "32768"), ("ushort", "-1"), ("long", "2147483648"),
            ("ulong", "4294967296"), ("long64", "-9223372036854775809"),
            ("ulong64", "18446744073709551616"), ("double", "1e400"),
            ("double", "-1e-400"), ("float", "1e80"), ("float", "1e-80"),
        )
        for kind, literal in cases:
            header = f"SDDS5\n&column name=x,type={kind} &end\n&data mode=ascii,fixed_row_count=1 &end\n"
            for path in self.fixtures((header + f"2\n1\n{literal}\n").encode()):
                with self.subTest(kind=kind, literal=literal, path=path):
                    with self.assertRaisesRegex(OverflowError, "SDDS_" + kind.upper()):
                        sdds.read(path)
        for kind, literal in (("long", "1junk"), ("double", "1e-"), ("longdouble", "1e+"), ("float", "1.0x")):
            self.path.write_text(f"SDDS5\n&parameter name=x,type={kind} &end\n&data mode=ascii &end\n{literal}\n")
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                sdds.read(self.path)

    def test_float_and_double_representable_extremes(self):
        self.path.write_bytes(b"SDDS1\n&column name=x,type=float &end\n&column name=y,type=double &end\n"
                              b"&data mode=ascii &end\n4\n-1e-45 5e-324\ninf -inf\nnan nan\n-0 0e-999\n")
        values = sdds.read(self.path).values
        self.assertEqual(values["x"][0][:2], [-2.0**-149, math.inf])
        self.assertEqual(values["y"][0][:2], [5e-324, -math.inf])
        self.assertTrue(all(math.isnan(values[key][0][2]) for key in ("x", "y")))
        self.assertEqual(math.copysign(1, values["x"][0][-1]), -1)
        self.assertEqual(values["y"][0][-1], 0)

    def test_fixed_header_quotes_and_trailing_cr(self):
        for mode in (sdds.SDDS_ASCII, sdds.SDDS_BINARY):
            for text, force_enum in (("abc\r", False), ("abc\r", True), ('"abc" xyz', True),
                                     ('"abc"', True), ('"abc xyz', True)):
                with self.subTest(mode=mode, text=text, force_enum=force_enum):
                    data = sdds.SDDS()
                    data.mode = mode
                    if force_enum:
                        data.defineParameter("e", type=sdds.SDDS_ENUM, fixedValue=0, enum_values={0: "OK"})
                    data.defineParameter("p", type=sdds.SDDS_STRING, fixedValue=text)
                    data.save(self.path)
                    for _ in range(2):
                        loaded = sdds.read(self.path)
                        self.assertEqual(loaded.definitions["p"].fixed_value, text)
                        self.assertEqual(loaded.values["p"], [text])
                        sdds.write(loaded, self.path)

    def test_reject_nul_in_external_strings(self):
        def examples():
            for token in (br"abc\000def", br"abc\0", br"\400x"):
                yield b'SDDS1\n&parameter name=x,type=string,fixed_value="' + token + b'" &end\n&data mode=ascii &end\n'
                for kind in ("parameter", "array", "column"):
                    header = f"SDDS1\n&{kind} name=x,type=string &end\n&data mode=ascii &end\n"
                    yield header.encode() + (b"" if kind == "parameter" else b"1\n") + token + b"\n"
            for endian, order in (("little", "<"), ("big", ">")):
                for kind in ("parameter", "array", "column"):
                    value = struct.pack(order + "i", 7) + b"abc\x00def"
                    yield binary_value(kind, "string", endian, value)
                    if kind == "column":
                        yield binary_value(kind, "string", endian, value, True)

        for wire in examples():
            for path in self.fixtures(wire):
                with self.subTest(wire=wire, path=path):
                    original = path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "NUL"):
                        sdds.read(path)
                    self.assertEqual(path.read_bytes(), original)

    @unittest.skipIf("SDDS_LONGDOUBLE_64BITS" in os.environ, "Requires the padded x87 wire format")
    def test_padded_longdouble_range_and_rounding(self):
        cases = (
            (1 << 63, 3, 8.0), (1 << 63, 1200, None), (1 << 63, -1200, None),
            ((3 << 62) - 1, -1074, 5e-324), ((1 << 63) + 1, -1075, 5e-324),
        )
        for endian in ("little", "big"):
            for kind, major in (("column", False), ("column", True), ("array", False), ("parameter", False)):
                for significand, power, expected in cases:
                    for negative in (False, True):
                        raw = x87(significand, power, negative, endian)
                        for path in self.fixtures(binary_value(kind, "longdouble", endian, raw, major)):
                            with self.subTest(endian=endian, kind=kind, major=major, path=path,
                                              power=power, negative=negative):
                                if expected is None:
                                    with self.assertRaisesRegex(OverflowError, "SDDS_LONGDOUBLE"):
                                        sdds.read(path)
                                else:
                                    value = -expected if negative else expected
                                    self.assertEqual(sdds.read(path).values["x"],
                                                     [value if kind == "parameter" else [value]])
