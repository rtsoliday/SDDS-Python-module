"""Check installed wheel metadata for the PyPI and Conda builds."""
from email.parser import Parser
from importlib import metadata
from pathlib import Path
import sys
import unittest

from packaging_common import VERSION, WINDOWS_MINORS
from sdds import sddsdata


class WheelTests(unittest.TestCase):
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
        self.assertEqual(dist.version, VERSION)
        wheel = Parser().parsestr(dist.read_text("WHEEL"))
        self.assertEqual(wheel["Root-Is-Purelib"], "false")
        cp = f"cp3{sys.version_info.minor}"
        tags = set(wheel.get_all("Tag"))
        if name == "soliday_sdds" and sys.platform == "win32":
            self.assertEqual(tags, {f"cp3{minor}-none-win_amd64" for minor in WINDOWS_MINORS})
        else:
            platform = {"darwin": "macosx", "win32": "win_amd64",
                        "linux": "manylinux" if name == "soliday_sdds" else "linux"}[sys.platform]
            for tag in tags:
                self.assertTrue(tag.startswith(f"{cp}-{cp}-{platform}"), tag)
