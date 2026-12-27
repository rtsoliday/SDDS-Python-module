#!/usr/bin/env python3
"""Build the platform-specific SDDS wheel from precompiled extension modules."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packaging_common import (
    PYPI_MINORS, PYPI_REQUIRES_PYTHON, PYPI_VERSION, bundle_linux_gsl,
    python_minors, render_template, stage_package,
)


def build_python():
    if "PYPI_PYTHON" in os.environ:
        return Path(shutil.which(os.environ["PYPI_PYTHON"]) or os.environ["PYPI_PYTHON"]).absolute()
    miniconda = Path.home() / "miniconda3"
    if sys.platform == "win32":
        preferred = miniconda / "python.exe"
    elif sys.platform == "darwin":
        preferred = miniconda / "bin/python3"
    else:
        preferred = Path("/home/oxygen/SOLIDAY/miniconda3/bin/python")
    return preferred if preferred.is_file() else Path(sys.executable)


def stage_linux_gsl(package, python):
    # A bare SONAME does not identify the linker's source directory. Prefer
    # the interpreter used to build the extension, including a venv's base,
    # before the active Conda environment and the wheel tooling interpreter.
    prefixes = [Path(sys.prefix), Path(sys.base_prefix)]
    if os.environ.get("CONDA_PREFIX"):
        prefixes.append(Path(os.environ["CONDA_PREFIX"]))
    prefixes.append(python.parent.parent)
    search_dirs = [
        prefix / lib for prefix in dict.fromkeys(prefixes) for lib in ("lib", "lib64")
    ]
    search_dirs.extend([
        Path("/usr/local/oag/apps/lib/linux-x86_64"), Path("/usr/local/oag/apps/lib"),
        Path("/usr/lib64"), Path("/usr/lib/x86_64-linux-gnu"), Path("/lib64"),
        Path("/usr/lib"), Path("/lib"), Path("/opt/local/lib"), Path("/usr/local/lib"),
    ])

    return bundle_linux_gsl(package, search_dirs)


def repair_wheel(python, wheel):
    """Bundle non-system dependencies and derive the platform from the binaries."""
    if sys.platform.startswith("linux"):
        command = [python, "-m", "auditwheel", "repair", "--plat", "auto"]
    elif sys.platform == "darwin":
        command = [python, "-m", "delocate.cmd.delocate_wheel", "--require-archs", platform.machine()]
    else:
        return wheel
    repaired = wheel.parent / "repaired"
    repaired.mkdir()
    subprocess.run([*command, "-w", repaired, wheel], check=True)
    result, = repaired.glob("*.whl")
    return result


def build_wheel(python, src, stage, files, minor, tag, no_isolation):
    if minor not in PYPI_MINORS:
        raise ValueError(f"CPython 3.{minor} is outside the PyPI range {PYPI_REQUIRES_PYTHON}")
    cp = f"cp3{minor}"
    if sys.platform == "win32":
        # Each .pyd links to its own CPython DLL. Keep setuptools' build
        # directories separate to avoid reusing a different minor's .pyd.
        unused = {name for name in files if name.endswith(".pyd") and name != f"sddsdata{minor}.pyd"}
        stage = shutil.copytree(stage, stage.parent / cp, ignore=shutil.ignore_patterns(*unused))
        files = [name for name in files if name not in unused]

    render_template(src / "pyproject.toml.template", stage / "pyproject.toml", {
        "PYVERSION": PYPI_VERSION,
        "PYREQPYVER": PYPI_REQUIRES_PYTHON,
        "PYFILES": json.dumps(files),
    })
    cmd = [python, "-m", "build", "--wheel"]
    if no_isolation:
        cmd.append("--no-isolation")
    subprocess.run(cmd, cwd=stage, check=True)
    wheel, = (stage / "dist").glob("*.whl")
    # An ABI of "none" also matches free-threaded CPython, which cannot
    # load these extensions. Use the exact CPython ABI on every platform.
    subprocess.run([python, "-m", "wheel", "tags", "--remove", "--python-tag", cp,
                    "--abi-tag", cp, "--platform-tag", tag, wheel], check=True)
    wheel, = (stage / "dist").glob("*.whl")
    return repair_wheel(python, wheel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-isolation", action="store_true",
                        help="use the build interpreter's installed setuptools and wheel")
    args = parser.parse_args()
    python = build_python()
    src = Path(__file__).resolve().parent / "src"

    # A binary sdist or a generic py3-none-any wheel would allow pip to
    # install this platform's native extensions on incompatible platforms.
    with tempfile.TemporaryDirectory() as tmp:
        # Validate all advertised Windows extensions before building any wheel.
        stage = Path(tmp) / "package"
        files = stage_package(stage)
        shutil.copy2(src / "setup.py", stage)
        shutil.copy2(src / "sdds/__init__.py", stage / "sdds")
        if sys.platform.startswith("linux"):
            files.extend(stage_linux_gsl(stage / "sdds", python))
            tag = "linux_x86_64"
        elif sys.platform == "darwin":
            tag = f"macosx_11_0_{platform.machine()}"
        else:
            tag = "win_amd64"

        dist = src / "dist"
        dist.mkdir(exist_ok=True)
        for minor in python_minors():
            wheel = build_wheel(python, src, stage, files, minor, tag, args.no_isolation)
            output = shutil.copy2(wheel, dist)
            print(f"Built {output}")


if __name__ == "__main__":
    main()
