"""Shared inputs for the PyPI and Conda builds."""
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig

ROOT = Path(__file__).resolve().parent
VERSION = "6.0.0"
# PyPI stores the first upload's metadata for the entire release.
# Keep the post-release specific to PyPI. Conda uses VERSION.
PYPI_VERSION = "6.0.0.post1"
PYPI_MINORS = range(8, 16)
PYPI_REQUIRES_PYTHON = f">=3.{PYPI_MINORS.start},<3.{PYPI_MINORS.stop}"
WINDOWS_MINORS = PYPI_MINORS
WINDOWS_DLLS = ("SDDS1.dll", "rpnlib.dll", "mdbmth.dll", "mdblib.dll", "lzma.dll")


def python_minors():
    if platform.system() == "Windows":
        return WINDOWS_MINORS
    # Make runs these scripts with the interpreter used to compile the
    # extension. It uses CPython's full API, not the stable ABI.
    major, minor = sys.version_info[:2]
    if (sys.implementation.name != "cpython" or major != 3 or minor < 8
            or sysconfig.get_config_var("Py_GIL_DISABLED")):
        raise RuntimeError("Select a regular CPython 3.8+ interpreter with make PYTHON=...")
    return [minor]


def python_requires():
    minors = python_minors()
    return f">=3.{minors[0]},<3.{minors[-1] + 1}"


def windows_openmp():
    # mdbmth.dll depends on the x64 Visual C++ OpenMP runtime. Prefer
    # the compiler's redistributable copy when running inside vcvars64.
    redist = os.environ.get("VCToolsRedistDir")
    if redist:
        for dll in Path(redist).glob("x64/Microsoft.VC*.OpenMP/vcomp140.dll"):
            return dll
    for prefix in (os.environ.get("CONDA_PREFIX"), Path.home() / "miniconda3"):
        if prefix:
            dll = Path(prefix) / "Library/bin/vcomp140.dll"
            if dll.is_file():
                return dll
    system_dll = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/vcomp140.dll"
    if system_dll.is_file():
        return system_dll
    raise FileNotFoundError("vcomp140.dll required by mdbmth.dll. Run from a VS x64 developer prompt.")


def copy_binary(source, destination):
    if not source.is_file():
        raise FileNotFoundError(f"Missing build input: {source}")
    shutil.copy2(source, destination)


def linux_gsl_dependencies(binary):
    """Remove absolute link paths without changing the requested GSL ABI."""
    needed = subprocess.check_output(["patchelf", "--print-needed", binary], text=True)
    names = []
    for dependency in needed.splitlines():
        name = Path(dependency).name
        if name.startswith(("libgsl.so.", "libgslcblas.so.")):
            if dependency != name:
                subprocess.run(["patchelf", "--replace-needed", dependency, name, binary], check=True)
            names.append(Path(dependency))
    return names


def bundle_linux_gsl(package, search_dirs):
    """Copy matching shared libraries, including GSL's indirect CBLAS dependency."""
    binaries = [(package / "sddsdata.so", None)]
    files = []
    while binaries:
        binary, source_dir = binaries.pop()
        dependencies = linux_gsl_dependencies(binary)
        if dependencies:
            subprocess.run(["patchelf", "--set-rpath", "$ORIGIN", binary], check=True)
        for dependency in dependencies:
            name = dependency.name
            if name in files:
                continue
            # Prefer the native linker's exact input, even when an unrelated
            # packaging interpreter provides a library with the same SONAME.
            candidates = [directory / name for directory in search_dirs]
            # An indirect CBLAS dependency may name only its SONAME. Look
            # beside the original GSL library before the general search.
            if source_dir is not None:
                candidates.insert(0, source_dir / name)
            if dependency.is_absolute():
                candidates.insert(0, dependency)
            for candidate in dict.fromkeys(candidates):
                if not candidate.is_file():
                    continue
                soname = subprocess.check_output(["patchelf", "--print-soname", candidate], text=True)
                if soname.strip() == name:
                    shutil.copy(candidate, package / name)
                    files.append(name)
                    binaries.append((package / name, candidate.parent))
                    break
            else:
                raise FileNotFoundError(f"Missing {name}. Install that version or rebuild with the available GSL.")
    return files


def stage_package(destination):
    """Copy the wrapper and its native dependencies, returning package data names."""
    package = destination / "sdds"
    package.mkdir(parents=True, exist_ok=True)
    for name in ("README.md", "LICENSE"):
        shutil.copy2(ROOT / name, destination)
    shutil.copy2(ROOT / "sdds/sdds.py", package)
    system = platform.system()
    if system == "Windows":
        extensions = []
        # Require every advertised minor. Never use a different Python ABI
        # as a fallback or pick up a stale binary from a previous release.
        for minor in WINDOWS_MINORS:
            stem = f"sddsdata{minor}"
            copy_binary(ROOT / f"bin/Windows-x86_64/{stem}.dll", package / f"{stem}.pyd")
            extensions.append(f"{stem}.pyd")
        for name in WINDOWS_DLLS:
            copy_binary(ROOT.parent / "SDDS/bin/Windows-x86_64" / name, package)
        shutil.copy2(windows_openmp(), package / "vcomp140.dll")
        return [*extensions, *WINDOWS_DLLS, "vcomp140.dll"]

    arch = platform.machine()
    if (system, arch) not in {("Linux", "x86_64"), ("Darwin", "x86_64"), ("Darwin", "arm64")}:
        raise RuntimeError(f"Unsupported platform: {system} {arch}")
    lib = ROOT / "lib" / f"{system}-{arch}"
    extension = package / "sddsdata.so"
    minor, = python_minors()
    copy_binary(lib / f"libsddsdata-3.{minor}.so", extension)
    files = [extension.name]
    if system == "Darwin" and (lib / "libomp.dylib").is_file():
        for name in ("libomp.dylib", "LICENSE.libomp.txt"):
            copy_binary(lib / name, package)
            files.append(name)
        # The Makefile's @rpath points to the build tree after installation.
        subprocess.run(["install_name_tool", "-change", "@rpath/libomp.dylib",
                        "@loader_path/libomp.dylib", extension], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", extension], check=True)
    return files


def render_template(template, destination, replacements):
    contents = template.read_text(encoding="utf-8")
    for key, value in replacements.items():
        contents = contents.replace(f"<{key}>", value)
    destination.write_text(contents, encoding="utf-8")
