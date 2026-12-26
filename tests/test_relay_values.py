"""End-to-end tests for values read through the installed native extension."""

import gzip
import lzma
import math
import tempfile
import unittest
from pathlib import Path

import sdds


FORMATS = ((".sdds", bytes), (".sdds.gz", gzip.compress), (".sdds.xz", lzma.compress))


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
