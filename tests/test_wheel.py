"""Check the installed extension and metadata for the PyPI and Conda builds."""
import base64
from email.parser import Parser
import hashlib
from importlib import metadata
from pathlib import Path
from platform import machine
import subprocess
import sys
import unittest

from packaging_common import PYPI_VERSION, VERSION
from sdds import sddsdata


class WheelTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "Mach-O extension")
    def test_macos_two_level_namespace(self):
        # Check the binary even when Python's zlib masks the pipe regression.
        header = subprocess.check_output(
            ["otool", "-arch", machine(), "-hv", sddsdata.__file__], text=True)
        flags = header.splitlines()[-1].split()
        self.assertIn("TWOLEVEL", flags)
        self.assertNotIn("FORCE_FLAT", flags)

    def check_conda_metadata(self, dist):
        self.assertIsNone(dist.read_text("direct_url.json"))
        self.assertTrue(dist.files)
        for entry in dist.files:
            with self.subTest(entry=entry):
                self.assertNotEqual(entry.name, "direct_url.json")
                path = entry.locate()
                if entry.size is not None:
                    self.assertEqual(entry.size, path.stat().st_size)
                if entry.hash is not None:
                    digest = hashlib.new(entry.hash.mode, path.read_bytes()).digest()
                    encoded = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
                    self.assertEqual(entry.hash.value, encoded)

    def test_installed_binary_distribution(self):
        binary = Path(sddsdata.__file__).resolve()
        # Older importlib.metadata needs the normalized PyPI name.
        for name in ("soliday_sdds", "sdds"):
            try:
                dist = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                continue
            if dist.locate_file("sdds/" + binary.name).resolve() == binary:
                break
        else:
            self.skipTest("Running directly from a staged package")
        if name == "sdds":
            self.assertEqual(dist.version, VERSION)
            self.check_conda_metadata(dist)
        else:
            self.assertEqual(dist.version, PYPI_VERSION)
            self.assertEqual(set(dist.metadata["Requires-Python"].split(",")),
                             {">=3.8", "<3.16"})
        wheel = Parser().parsestr(dist.read_text("WHEEL"))
        self.assertEqual(wheel["Root-Is-Purelib"], "false")
        cp = f"cp3{sys.version_info.minor}"
        tags = set(wheel.get_all("Tag"))
        self.assertTrue(tags)
        if name == "soliday_sdds" and sys.platform == "win32":
            minor = sys.version_info.minor
            self.assertEqual(tags, {f"{cp}-{cp}-win_amd64"})
            self.assertEqual([p.as_posix() for p in dist.files if p.suffix == ".pyd"],
                             [f"sdds/sddsdata{minor}.pyd"])
        else:
            platform = {"darwin": "macosx", "win32": "win_amd64",
                        "linux": "manylinux" if name == "soliday_sdds" else "linux"}[sys.platform]
            for tag in tags:
                self.assertTrue(tag.startswith(f"{cp}-{cp}-{platform}"), tag)
