"""Check native package selection without compiling or installing an extension."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    import packaging_common as build
    from PyPI.build import build_python, build_wheel, stage_linux_gsl


class PackagingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "module"
        self.stage = self.root / "stage"
        (self.root / "sdds").mkdir(parents=True)
        for name in ("README.md", "LICENSE", "sdds/sdds.py"):
            (self.root / name).touch()
        root_patch = patch.object(build, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    @patch("platform.system", return_value="Windows")
    def test_windows_requires_all_advertised_extensions_and_openmp(self, _system):
        binaries = self.root / "bin/Windows-x86_64"
        toolkit = self.root.parent / "SDDS/bin/Windows-x86_64"
        redist = self.root / "redist/x64/Microsoft.VC143.OpenMP"
        for folder in (binaries, toolkit, redist):
            folder.mkdir(parents=True)
        for name in build.WINDOWS_DLLS:
            (toolkit / name).touch()
        (redist / "vcomp140.dll").write_bytes(b"runtime")
        # Leave a gap and include an unrelated build from another interpreter.
        for minor in range(8, 17):
            if minor != 15:
                (binaries / f"sddsdata{minor}.dll").touch()
        with self.assertRaisesRegex(FileNotFoundError, "sddsdata15.dll"):
            build.stage_package(self.stage)
        (binaries / "sddsdata15.dll").write_bytes(b"3.15")
        with patch.dict("os.environ", VCToolsRedistDir=str(self.root / "redist")):
            files = build.stage_package(self.stage)
        self.assertEqual(build.python_requires(), ">=3.8,<3.16")
        self.assertCountEqual([f for f in files if f.endswith(".pyd")],
                              [f"sddsdata{minor}.pyd" for minor in range(8, 16)])
        self.assertIn("vcomp140.dll", files)
        self.assertEqual((self.stage / "sdds/vcomp140.dll").read_bytes(), b"runtime")
        self.assertEqual((self.stage / "sdds/sddsdata15.pyd").read_bytes(), b"3.15")

    @patch("PyPI.build.sys", platform="win32")
    @patch("subprocess.run")
    def test_windows_wheel_per_cpython_abi(self, run, _windows_sys):
        package = self.stage / "sdds"
        package.mkdir(parents=True)
        extensions = [f"sddsdata{minor}.pyd" for minor in build.WINDOWS_MINORS]
        files = [*extensions, *build.WINDOWS_DLLS, "vcomp140.dll"]
        for name in files:
            (package / name).touch()

        def simulate_build(command, *, cwd=None, check):
            if command[2] == "build":
                (cwd / "dist").mkdir()
                (cwd / "dist/test.whl").touch()

        run.side_effect = simulate_build
        for minor in build.WINDOWS_MINORS:
            with self.subTest(minor=minor):
                wheel = build_wheel(sys.executable, ROOT / "PyPI/src", self.stage, files,
                                    minor, "win_amd64", no_isolation=True)
                stage = wheel.parent.parent
                expected = f"sddsdata{minor}.pyd"
                self.assertEqual([p.name for p in (stage / "sdds").glob("*.pyd")], [expected])
                project = (stage / "pyproject.toml").read_text(encoding="utf-8")
                self.assertIn('requires-python = ">=3.8,<3.16"', project)
                self.assertIn(f'version = "{build.PYPI_VERSION}"', project)
                self.assertEqual([name for name in extensions if name in project], [expected])
                self.assertIn("vcomp140.dll", project)
                cp = f"cp3{minor}"
                run.assert_called_with([sys.executable, "-m", "wheel", "tags", "--remove",
                                        "--python-tag", cp, "--abi-tag", cp, "--platform-tag",
                                        "win_amd64", wheel], check=True)

    def test_pypi_rejects_wheels_outside_release_range(self):
        for minor in (7, 16):
            with self.subTest(minor=minor), self.assertRaisesRegex(ValueError, "PyPI range"):
                build_wheel(sys.executable, ROOT / "PyPI/src", self.stage, [],
                            minor, "linux_x86_64", no_isolation=True)

    def test_unix_requires_the_build_interpreter_abi(self):
        for system, arch in (("Linux", "x86_64"), ("Darwin", "x86_64"), ("Darwin", "arm64")):
            with self.subTest(system=system, arch=arch), patch("platform.system", return_value=system), \
                    patch("platform.machine", return_value=arch), patch("sys.version_info", (3, 12)), \
                    patch("sysconfig.get_config_var", return_value=None):
                lib = self.root / f"lib/{system}-{arch}"
                lib.mkdir(parents=True)
                (lib / "libsddsdata.so").touch()
                (lib / "libsddsdata-3.11.so").touch()
                with self.assertRaisesRegex(FileNotFoundError, "libsddsdata-3.12.so"):
                    build.stage_package(self.stage)
                (lib / "libsddsdata-3.12.so").write_bytes(b"3.12")
                self.assertEqual(build.stage_package(self.stage), ["sddsdata.so"])
                self.assertEqual(build.python_requires(), ">=3.12,<3.13")
                self.assertEqual((self.stage / "sdds/sddsdata.so").read_bytes(), b"3.12")

    def test_conda_and_wheel_export_the_same_api(self):
        self.assertEqual((ROOT / "Anaconda/src/sdds/__init__.py").read_bytes(),
                         (ROOT / "PyPI/src/sdds/__init__.py").read_bytes())

    @patch("subprocess.run")
    @patch("subprocess.check_output")
    def test_gsl_uses_native_interpreter_before_conda_and_packaging(self, query, _run):
        native, base, conda, tools = [self.root / d for d in ("venv", "base", "conda", "tools")]
        names = ["libgsl.so.27", "libgslcblas.so.0"]
        libraries = [native / "lib", base / "lib64", conda / "lib", tools / "lib64"]
        for directory in libraries:
            directory.mkdir(parents=True)
            for name in names:
                (directory / name).write_bytes(directory.parent.name.encode())

        def patchelf(command, *, text):
            _, option, binary = command
            if option == "--print-needed":
                return "\n".join(names) if binary.name == "sddsdata.so" else "libc.so.6"
            self.assertEqual(option, "--print-soname")
            return binary.name

        query.side_effect = patchelf
        with patch.object(sys, "prefix", str(native)), patch.object(sys, "base_prefix", str(base)), \
                patch.dict("os.environ", PYPI_PYTHON=str(tools / "bin/python"), CONDA_PREFIX=str(conda)):
            for directory in libraries:
                # Remove each candidate in turn to exercise all fallbacks.
                with self.subTest(source=directory):
                    stage = self.stage / directory.parent.name
                    stage.mkdir(parents=True)
                    (stage / "sddsdata.so").touch()
                    self.assertEqual(stage_linux_gsl(stage, build_python()), names)
                    for name in names:
                        self.assertEqual((stage / name).read_bytes(), directory.parent.name.encode())
                        (directory / name).unlink()

    @patch("subprocess.run")
    @patch("subprocess.check_output")
    def test_gsl_prefers_absolute_link(self, query, run):
        self.stage.mkdir()
        (self.stage / "sddsdata.so").touch()
        native = self.root / "libgsl.so.27"
        native.write_bytes(b"native")
        packaging = self.root / "packaging"
        packaging.mkdir()
        (packaging / native.name).write_bytes(b"packaging")
        query.side_effect = [str(native) + "\n", native.name + "\n", "libc.so.6\n"]
        self.assertEqual(build.bundle_linux_gsl(self.stage, [packaging]), [native.name])
        self.assertEqual((self.stage / native.name).read_bytes(), b"native")

    @patch("subprocess.run")
    @patch("subprocess.check_output")
    def test_indirect_cblas_search_order(self, query, _run):
        gsl = self.root / "libgsl.so.27"
        gsl.write_bytes(b"native GSL")
        cblas = self.root / "libgslcblas.so.0"
        fallback = self.root / "packaging" / cblas.name
        absolute = self.root / "other" / cblas.name
        for path in (fallback, absolute):
            path.parent.mkdir()
        fallback.write_bytes(b"fallback")
        absolute.write_bytes(b"absolute")

        def patchelf(command, *, text):
            _, option, binary = command
            if option == "--print-needed":
                return {"sddsdata.so": str(gsl), gsl.name: link, cblas.name: "libc.so.6"}[binary.name]
            self.assertEqual(option, "--print-soname")
            return sibling_soname if binary == cblas else binary.name

        query.side_effect = patchelf
        for case, link, sibling_soname, expected in (
            ("missing", cblas.name, None, b"fallback"),
            ("sibling", cblas.name, cblas.name, b"sibling"),
            ("wrong-soname", cblas.name, "libgslcblas.so.1", b"fallback"),
            ("absolute", str(absolute), cblas.name, b"absolute"),
        ):
            with self.subTest(case=case):
                stage = self.stage / case
                stage.mkdir(parents=True)
                (stage / "sddsdata.so").touch()
                if sibling_soname:
                    cblas.write_bytes(b"sibling")
                self.assertEqual(build.bundle_linux_gsl(stage, [fallback.parent]), [gsl.name, cblas.name])
                self.assertEqual((stage / cblas.name).read_bytes(), expected)

    @patch("subprocess.run")
    @patch("subprocess.check_output")
    def test_gsl_requires_matching_soname(self, query, run):
        self.stage.mkdir()
        ext = self.stage / "sddsdata.so"
        ext.touch()
        (self.root / "libgsl.so.23").touch()
        (self.root / "libgslcblas.so.0").touch()
        missing = str(self.root / "missing/libgsl.so.23")
        query.side_effect = [missing + "\n", "libgsl.so.27\n"]
        with self.assertRaisesRegex(FileNotFoundError, "libgsl.so.23"):
            build.bundle_linux_gsl(self.stage, [self.root])
        run.assert_any_call(["patchelf", "--replace-needed", missing,
                             "libgsl.so.23", ext], check=True)
        self.assertFalse((self.stage / "libgsl.so.23").exists())
        query.side_effect = ["libgsl.so.23\nlibc.so.6\n", "libgsl.so.23\n",
                             "libgslcblas.so.0\n", "libgslcblas.so.0\n", "libm.so.6\n"]
        self.assertEqual(build.bundle_linux_gsl(self.stage, [self.root]),
                         ["libgsl.so.23", "libgslcblas.so.0"])


if __name__ == "__main__":
    unittest.main()
