#!/usr/bin/env python3
"""Stage a local recipe for conda-build, using only the selected native libraries."""
from pathlib import Path
import platform
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packaging_common import VERSION, python_minors, python_requires, render_template, stage_package
from Anaconda.src.prepare_runtime import runtime_links


def linux_requirements(binary):
    """Pin the glibc floor of the prebuilt extension, not the Conda host."""
    info = subprocess.check_output(["readelf", "-d", "-V", binary], text=True)
    versions = re.findall(r"\bGLIBC_([0-9]+(?:\.[0-9]+)+)", info)
    if not versions:
        raise RuntimeError(f"Cannot determine the glibc requirement for {binary}")
    floor = max(versions, key=lambda version: tuple(map(int, version.split("."))))
    requirements = [f"__glibc >={floor}"]
    for soname, package in (("libgcc_s.so.1", "libgcc"), ("libstdc++.so.6", "libstdcxx"),
                            ("libgomp.so.1", "libgomp")):
        if f"[{soname}]" in info:
            requirements.append(package)
    return requirements


def macos_version(binary):
    """Read the deployment target for the native slice of a Mach-O file."""
    info = subprocess.check_output(["otool", "-arch", platform.machine(), "-l", binary], text=True)
    # Older Intel builds use LC_VERSION_MIN_MACOSX. LC_BUILD_VERSION also
    # lists the SDK and linker versions, which are not deployment targets.
    match = re.search(r"\b(?:minos|LC_VERSION_MIN_MACOSX\s+cmdsize\s+\d+\s+version)\s+(\d+(?:\.\d+)+)", info)
    if not match:
        raise RuntimeError(f"Cannot determine the macOS deployment target for {binary}")
    return tuple(map(int, match.group(1).split(".")))


def native_requirements(binaries):
    """Select Conda dependencies from the files that will actually ship."""
    host = sorted({package for binary in binaries for _, package in runtime_links(binary)})
    run = ["{{ pin_compatible('gsl', max_pin='x.x') }}" if name == "gsl" else name for name in host]
    if sys.platform.startswith("linux"):
        run.extend(linux_requirements(binaries[0]))
    elif sys.platform == "darwin":
        floor = max(macos_version(binary) for binary in binaries)
        run.append("__osx >=" + ".".join(map(str, floor)))
    return host, run


def main():
    src = Path(__file__).resolve().parent / "src"
    files = stage_package(src)
    binaries = [src / "sdds" / name for name in files if name.endswith((".so", ".dylib"))]
    host, run = native_requirements(binaries)
    # Each Conda variant ships only its own CPython extension. setup.py
    # selects that file using the interpreter in the Conda host environment.
    files = [name for name in files if not name.endswith(".pyd")]
    replacements = {
        "VERSION": VERSION,
        "RUNTIME_BINARIES": " ".join(binary.name for binary in binaries),
        "HOST_DEPS": "\n".join(f"    - {name}" for name in host),
        "RUN_DEPS": "\n".join(f"    - {name}" for name in run),
        "PYFILES": repr(files),
        "PYREQPYVER": python_requires(),
        "PYTHONS": "\n".join(f'  - "3.{minor}"' for minor in reversed(python_minors())),
    }
    for name in ("setup.py", "meta.yaml", "conda_build_config.yaml"):
        render_template(src / f"{name}.template", src / name, replacements)

    print("With Conda activated, run from the Anaconda directory:")
    print("conda-build src --package-format=.conda")


if __name__ == "__main__":
    main()
