"""End-to-end tests for values read through the installed native extension."""

import gzip
import lzma
import math
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

import sdds


FORMATS = ((".sdds", bytes), (".sdds.gz", gzip.compress), (".sdds.xz", lzma.compress))
LONG_HEADER = b"SDDS1\n!# little-endian\n&column name=x,type=long &end\n&data mode=binary &end\n"


def long_page(rows):
    return struct.pack("<i", rows) + struct.pack("<i", 3) * rows


def gzip_pages(counts):
    """Cut a gzip member between complete pages, before its final page and trailer."""
    compressor = zlib.compressobj(wbits=31)
    payload = LONG_HEADER + b"".join(map(long_page, counts))
    prefix = compressor.compress(payload) + compressor.flush(zlib.Z_SYNC_FLUSH)
    whole = prefix + compressor.compress(struct.pack("<iii", 2, 4, 5)) + compressor.flush()
    return prefix, whole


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

    def test_fixed_row_xz_decoder_errors(self):
        path = self.path.with_suffix(".sdds.xz")
        header = (b"SDDS5\n&column name=x,type=long &end\n"
                  b"&data mode=binary,endian=little,fixed_row_count=1 &end\n")
        # The row count and first 65,535 values fill the 256 KiB read buffer.
        # Only a clean stream ending between rows permits short-page recovery.
        rows = 65536
        page = long_page(rows)[:-4] + struct.pack("<i", 99)
        whole = lzma.compress(header + page)
        path.write_bytes(whole)
        self.assertEqual(sdds.read(path).values["x"], [[3] * (rows - 1) + [99]])
        path.write_bytes(lzma.compress(header + page[:-4]))
        self.assertEqual(sdds.read(path).values["x"], [[3] * (rows - 1)])

        bad_crc = bytearray(whole)
        bad_crc[-12] ^= 1
        for damage, wire in (("truncated", whole[:-1]), ("footer CRC", bad_crc)):
            path.write_bytes(wire)
            for reader, args in ((sdds.read, ()), (sdds.loadLastRows, (1,)),
                                 (sdds.loadSparse, (2, 0)), (sdds.loadSparse, (1, rows))):
                with self.subTest(damage=damage, reader=reader.__name__, args=args):
                    with self.assertRaisesRegex(ValueError, "LZMA decoding failed"):
                        reader(path, *args)

    def test_last_rows_use_recovered_count(self):
        def page(mode, rows, count):
            if mode == "ascii":
                return (f"{count}\n" + "".join(f"{x} {s}\n" for x, s in rows)).encode()
            data = struct.pack("<i", count)
            for x, label in rows:
                encoded = label.encode()
                data += struct.pack("<ii", x, len(encoded)) + encoded
            return data

        columns = b"&column name=x,type=long &end\n&column name=s,type=string &end\n"
        pages = ([(1, "a"), (2, "b")], [(11, "first"), (22, "middle"), (33, "last")])
        for mode in ("ascii", "binary"):
            header = b"SDDS5\n" + columns + f"&data mode={mode},endian=little,fixed_row_count=1 &end\n".encode()
            legacy = b"SDDS1\n!# fixed-rowcount\n!# little-endian\n" + columns + f"&data mode={mode} &end\n".encode()
            # A complete first page precedes the final page with a placeholder count.
            for layout, count in ((header, 3), (header, 4), (header, 500), (legacy, 4)):
                wire = layout + page(mode, pages[0], 2) + page(mode, pages[1], count)
                for path in self.fixtures(wire):
                    for n in (1, 2, 5):
                        with self.subTest(mode=mode, version=layout[:5], count=count, path=path, n=n):
                            tail = sdds.loadLastRows(path, n)
                            for i, name in enumerate(("x", "s")):
                                expected = [[row[i] for row in rows[-n:]] for rows in pages]
                                self.assertEqual(tail.getColumnValueLists(name), expected)

    def test_incomplete_row_does_not_replace_a_complete_tail_row(self):
        # Read enough rows to compact the tail several times. The last row
        # has a string but no number, so neither field should be retained.
        columns = b"&column name=s,type=string &end\n&column name=x,type=long &end\n"
        for mode in ("ascii", "binary"):
            header = b"SDDS5\n" + columns + f"&data mode={mode},endian=big,fixed_row_count=1 &end\n".encode()
            if mode == "ascii":
                page = b"100\n" + b"".join(f"r{i} {i}\n".encode() for i in range(13)) + b"partial"
            else:
                page = struct.pack(">i", 100)
                for i in range(13):
                    label = f"r{i}".encode()
                    page += struct.pack(">i", len(label)) + label + struct.pack(">i", i)
                page += struct.pack(">i", 7) + b"partial"
            for path in self.fixtures(header + page):
                with self.subTest(mode=mode, path=path):
                    tail = sdds.loadLastRows(path, 2)
                    self.assertEqual(tail.getColumnValueList("s"), ["r11", "r12"])
                    self.assertEqual(tail.getColumnValueList("x"), [11, 12])

    def test_binary_gzip_trailer_and_crc(self):
        path = self.path.with_suffix(".sdds.gz")
        for rows in (1, 65534, 65535, 65536, 131071):
            whole = gzip.compress(LONG_HEADER + long_page(rows))
            path.write_bytes(whole)
            self.assertEqual(sdds.read(path).values["x"], [[3] * rows])
            for cut in (1, 4, 8):
                path.write_bytes(whole[:-cut])
                with self.subTest(rows=rows, cut=cut), self.assertRaises(ValueError):
                    sdds.read(path)
            path.write_bytes(whole[:-8] + bytes([whole[-8] ^ 1]) + whole[-7:])
            with self.subTest(rows=rows, crc=True), self.assertRaises(ValueError):
                sdds.read(path)

    @unittest.skipUnless(sys.platform == "darwin", "macOS extension linking")
    def test_binary_gzip_truncated_pipe(self):
        # A regular file can be checked by seeking. A pipe must expose a
        # missing gzip trailer even when the last available page is complete.
        path = self.path.with_suffix(".sdds.gz")
        prefix, whole = gzip_pages((1,))

        def read_pipe(wire, reader, args):
            # Preload this tiny stream and close the writer before entering C.
            # The symlink gives the nonseekable descriptor SDDS's gzip suffix.
            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as pipe:
                with os.fdopen(write_fd, "wb") as writer:
                    writer.write(wire)
                path.symlink_to(f"/dev/fd/{pipe.fileno()}")
                try:
                    return reader(path, *args)
                finally:
                    path.unlink()

        for reader, args in ((sdds.read, ()), (sdds.load, ()), (sdds.loadSparse, (1, 0)),
                             (sdds.loadLastRows, (1,))):
            with self.subTest(reader=reader.__name__):
                data = read_pipe(whole, reader, args)
                values = data.values["x"] if reader is sdds.read else data.columnData[0]
                self.assertEqual(values, [[3], [5] if reader is sdds.loadLastRows else [4, 5]])
                with self.assertRaisesRegex(ValueError, "gzip"):
                    read_pipe(prefix, reader, args)

    def test_binary_gzip_missing_page_at_buffer_boundary(self):
        path = self.path.with_suffix(".sdds.gz")
        for counts in ((1,), (65535,), (131071,), (32766, 32767), (32767, 32767), (32767, 32768)):
            # Include every four-byte row count when aligning to the 256 KiB buffer.
            prefix, whole = gzip_pages(counts)
            path.write_bytes(whole)
            self.assertEqual(sdds.read(path).values["x"], [[3] * n for n in counts] + [[4, 5]])
            path.write_bytes(prefix)
            for reader, args in ((sdds.read, ()), (sdds.loadSparse, (1000, 0)), (sdds.loadLastRows, (1,))):
                with self.subTest(counts=counts, reader=reader.__name__), self.assertRaises(ValueError):
                    reader(path, *args)
            native = sdds.sddsdata
            native.ClearErrors()
            # A decoder can reject a partial member while opening the header.
            if not native.InitializeInput(4, str(path)):
                self.assertTrue(native.GetErrorMessages())
                self.assertFalse(native.IsDatasetOpen(4))
                native.ClearErrors()
                continue
            try:
                for _ in range(len(counts) + 1):
                    page = native.ReadPage(4)
                    if page <= 0:
                        break
                self.assertEqual(page, 0, "truncation must not be reported as clean EOF")
                self.assertTrue(native.GetErrorMessages())
            finally:
                native.Terminate(4)
                native.ClearErrors()
