"""Verify the Conda recipe's handling of prebuilt Unix extensions."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    from Anaconda.build import linux_requirements, native_requirements
    from Anaconda.src.prepare_runtime import prepare_runtime


class CondaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prefix = Path(tmp.name)
        (self.prefix / "lib").mkdir()
        self.binary = self.prefix / "sddsdata.so"

    @patch("subprocess.check_output")
    def test_linux_runtime_requirements(self, query):
        query.return_value = (
            "Shared library: [libgomp.so.1]\n"
            "Name: GLIBC_2.9\nName: GLIBC_2.33\nName: GLIBC_2.2.5\n")
        self.assertEqual(linux_requirements(self.binary), ["__glibc >=2.33", "libgomp"])
        query.return_value = ""
        with self.assertRaisesRegex(RuntimeError, "glibc"):
            linux_requirements(self.binary)

    @patch("sys.platform", "linux")
    @patch("subprocess.check_output")
    def test_linux_shared_and_static_dependencies(self, query):
        glibc = "Name: GLIBC_2.28\n"
        query.side_effect = [
            "/usr/lib/libgsl.so.27\nlibgslcblas.so.0\nliblzma.so.5\nlibz.so.1\n", glibc,
            "libc.so.6\n", glibc,
        ]
        host, run = native_requirements([self.binary])
        self.assertEqual(host, ["gsl", "xz", "zlib"])
        self.assertEqual(run, ["{{ pin_compatible('gsl', max_pin='x.x') }}", "xz", "zlib", "__glibc >=2.28"])
        self.assertEqual(native_requirements([self.binary]), ([], ["__glibc >=2.28"]))

    @patch("sys.platform", "linux")
    @patch("subprocess.run")
    @patch("subprocess.check_output", return_value="/usr/lib/liblzma.so.5\n")
    def test_absolute_linux_dependency_uses_conda_library(self, _query, run):
        with self.assertRaisesRegex(FileNotFoundError, "liblzma.so.5"):
            prepare_runtime(self.binary, self.prefix)
        (self.prefix / "lib/liblzma.so.5").touch()
        prepare_runtime(self.binary, self.prefix)
        run.assert_called_once_with(["patchelf", "--replace-needed", "/usr/lib/liblzma.so.5",
                                     "liblzma.so.5", self.binary], check=True)

    @patch("sys.platform", "darwin")
    @patch("platform.machine", return_value="arm64")
    @patch("subprocess.check_output")
    def test_macos_floor_includes_bundled_runtime(self, query, _machine):
        runtime = self.prefix / "libomp.dylib"
        query.side_effect = [
            "sddsdata.so:\n\t@loader_path/libomp.dylib\n\t/usr/lib/libz.1.dylib\n",
            "libomp.dylib:\n\t/usr/lib/libSystem.B.dylib\n",
            "cmd LC_BUILD_VERSION\n  minos 11.9\n  sdk 26.5\n",
            "cmd LC_BUILD_VERSION\n  minos 11.10\n  sdk 26.5\n  version 1267.0\n",
        ]
        self.assertEqual(native_requirements([self.binary, runtime]), ([], ["__osx >=11.10"]))
        query.assert_any_call(["otool", "-arch", "arm64", "-l", runtime], text=True)

    @patch("sys.platform", "darwin")
    @patch("platform.machine", return_value="x86_64")
    @patch("subprocess.check_output")
    def test_macos_intel_target_and_shared_libraries(self, query, _machine):
        query.side_effect = [
            "sddsdata.so:\n\t/opt/local/lib/libgsl.27.dylib\n\t@rpath/liblzma.5.dylib\n"
            "\t/usr/lib/libz.1.dylib\n",
            "cmd LC_VERSION_MIN_MACOSX\n  cmdsize 16\n  version 10.13.6\n  sdk 13.0\n",
        ]
        host, run = native_requirements([self.binary])
        self.assertEqual(host, ["gsl", "xz"])
        self.assertEqual(run, ["{{ pin_compatible('gsl', max_pin='x.x') }}", "xz", "__osx >=10.13.6"])
        query.assert_any_call(["otool", "-arch", "x86_64", "-L", self.binary], text=True)
        query.assert_any_call(["otool", "-arch", "x86_64", "-l", self.binary], text=True)
        query.side_effect = ["sddsdata.so:\n", "cmd LC_BUILD_VERSION\n  sdk 13.0\n"]
        with self.assertRaisesRegex(RuntimeError, "macOS deployment target"):
            native_requirements([self.binary])

    @patch("sys.platform", "win32")
    def test_windows_has_no_external_unix_requirements(self):
        self.assertEqual(native_requirements([]), ([], []))

    @patch("sys.platform", "linux")
    @patch("subprocess.check_output", return_value="libgsl.so.25\nlibc.so.6\n")
    def test_system_gsl_cannot_mask_missing_conda_library(self, _query):
        (self.prefix / "lib/libgsl.so.27").touch()
        with self.assertRaisesRegex(FileNotFoundError, "libgsl.so.25"):
            prepare_runtime(self.binary, self.prefix)
        (self.prefix / "lib/libgsl.so.25").touch()
        prepare_runtime(self.binary, self.prefix)

    @patch("sys.platform", "darwin")
    @patch("subprocess.run")
    @patch("subprocess.check_output")
    def test_macports_reference_uses_conda_rpath(self, query, run):
        query.return_value = (
            "sddsdata.so:\n"
            "\t/opt/local/lib/libgsl.27.dylib (compatibility version 28.0.0)\n"
            "\t/usr/lib/libz.1.dylib (compatibility version 1.0.0)\n"
            "\t@loader_path/libomp.dylib (compatibility version 5.0.0)\n")
        (self.prefix / "lib/libgsl.27.dylib").touch()
        prepare_runtime(self.binary, self.prefix)
        run.assert_any_call(["install_name_tool", "-change", "/opt/local/lib/libgsl.27.dylib",
                             "@rpath/libgsl.27.dylib", self.binary], check=True)
        run.assert_called_with(["codesign", "--force", "--sign", "-", self.binary], check=True)
