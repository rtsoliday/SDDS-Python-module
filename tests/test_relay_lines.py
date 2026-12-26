"""ASCII line boundaries, comment escapes, and legacy metadata round trips."""

import gzip
import lzma
import tempfile
import unittest
from pathlib import Path

import sdds


class TestAsciiLines(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def fixtures(self, wire):
        for suffix, encode in ((".sdds", bytes), (".sdds.gz", gzip.compress), (".sdds.xz", lzma.compress)):
            path = self.directory / ("data" + suffix)
            path.write_bytes(encode(wire))
            yield path

    def test_comments_across_all_page_sections(self):
        header = (b"SDDS1\n&parameter name=p, type=string &end\n&array name=a, type=string &end\n"
                  b"&column name=c, type=string &end\n&data mode=ascii &end\n")
        comment = b"!" + b"x" * 3068 + b"19\n"
        page = b"".join(comment + value + b"\n" for value in (
            br"abc\!!ignored", b"1", br"abc\\!ignored", b"2", br"abc\\\!!ignored", br'"a!b"!ignored'))
        for path in self.fixtures(header + page * 2 + comment.rstrip(b"\n")):
            with self.subTest(path=path):
                data = sdds.read(path)
                self.assertEqual(data.pages, 2)
                self.assertEqual(data.values, {"p": ["abc!"] * 2, "a": [["abc\\"]] * 2,
                                               "c": [["abc\\!", "a!b"]] * 2})
                sdds.write(data, path)
                self.assertEqual(sdds.read(path).values, data.values)

    def test_long_comments_do_not_change_the_layout_or_consume_header_lines(self):
        prefix = b"!" + b"x" * 1022
        wire = (b"SDDS1\n" + prefix + b"&column name=ghost, type=long &end\n"
                b"&column name=x, type=long &end\n&data mode=ascii, additional_header_lines=1 &end\n"
                + prefix + b"ignored\n" + b"z" * 2048 + b"\n1\n42\n")
        for path in self.fixtures(wire):
            with self.subTest(path=path):
                self.assertEqual(sdds.read(path).values, {"x": [[42]]})

    def test_unterminated_final_value_at_buffer_boundary(self):
        for kind in ("parameter", "array", "column"):
            header = f"SDDS1\n&{kind} name=s, type=string &end\n&data mode=ascii &end\n".encode()
            for size in (1022, 1023, 1024, 2046, 2047, 4093, 8188):
                value = "x" * size
                wire = header + (b"" if kind == "parameter" else b"1\n") + value.encode()
                for path in self.fixtures(wire):
                    with self.subTest(kind=kind, size=size, path=path):
                        self.assertEqual(sdds.read(path).values["s"], [value if kind == "parameter" else [value]])

    def test_uncounted_comment_tail_and_final_value(self):
        header = b"SDDS1\n&column name=s, type=string &end\n&data mode=ascii,no_row_counts=1 &end\n"
        for length in (1023, 2046, 4093, 8188):
            value = b"x" * length
            wire = header + b"first\n!" + b"x" * 1022 + b"777\n" + value
            for path in self.fixtures(wire):
                with self.subTest(path=path, length=length):
                    self.assertEqual(sdds.read(path).values["s"], [["first", value.decode()]])

    def test_raw_nul_does_not_merge_lines_or_hide_pages(self):
        for layout, payload in (
            ("parameter", b"abc\x00def\nnext\n"),
            ("parameter", b"\x00"),
            ("parameter", b"abc\x00tail"),
            ("array", b"1\nabc\x00def\nnext\n"),
            ("column", b"1\x00tail\nabc\n"),
            ("column", b"1\nabc\x00def\nnext\n"),
        ):
            wire = f"SDDS1\n&{layout} name=s, type=string &end\n&data mode=ascii &end\n".encode() + payload
            for path in self.fixtures(wire):
                with self.subTest(layout=layout, payload=payload, path=path):
                    original = path.read_bytes()
                    with self.assertRaises(ValueError):
                        sdds.read(path)
                    self.assertEqual(path.read_bytes(), original)

    def test_whitespace_survives_legacy_rewrite(self):
        metadata = b', symbol=" ", units="\t", description=" \t "'
        wire = (b'SDDS6\n&description text=" ", contents="   " &end\n'
                b'&parameter name=p, type=long' + metadata + b' &end\n'
                b'&array name=a, type=long' + metadata + b', group_name="  " &end\n'
                b'&column name=c, type=long' + metadata + b' &end\n'
                b'&data mode=ascii &end\n11\n1\n22\n1\n33\n')
        for path in self.fixtures(wire):
            with self.subTest(path=path):
                original = sdds.read(path)
                self.assertEqual(original.description.text, " ")
                self.assertEqual(original.description.contents, "   ")
                for field in original.definitions.values():
                    self.assertEqual((field.symbol, field.units, field.description), (" ", "\t", " \t "))
                self.assertEqual(original.definitions["a"].group_name, "  ")
                sdds.write(original, path)
                saved = sdds.read(path)
                self.assertEqual(saved.description, original.description)
                self.assertEqual(saved.definitions, original.definitions)
                self.assertEqual(saved.values, original.values)
