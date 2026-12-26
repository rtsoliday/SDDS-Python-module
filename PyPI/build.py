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
from packaging_common import VERSION, bundle_linux_gsl, python_minors, python_requires, render_template, stage_package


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
    prefix = python.parent.parent
    search_dirs = [
        prefix / "lib", prefix / "lib64",
        Path("/usr/local/oag/apps/lib/linux-x86_64"), Path("/usr/local/oag/apps/lib"),
        Path("/usr/lib64"), Path("/usr/lib/x86_64-linux-gnu"), Path("/usr/lib"),
    ]
    if "CONDA_PREFIX" in os.environ:
        conda = Path(os.environ["CONDA_PREFIX"])
        search_dirs[:0] = [conda / "lib", conda / "lib64"]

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
        stage = Path(tmp)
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

        render_template(src / "pyproject.toml.template", stage / "pyproject.toml", {
            "PYVERSION": VERSION,
            "PYREQPYVER": python_requires(),
            "PYFILES": json.dumps(files),
        })
        cmd = [python, "-m", "build", "--wheel"]
        if args.no_isolation:
            cmd.append("--no-isolation")
        subprocess.run(cmd, cwd=stage, check=True)
        wheel, = (stage / "dist").glob("*.whl")
        tags = ".".join(f"cp3{minor}" for minor in python_minors())
        abi = "none" if sys.platform == "win32" else tags
        subprocess.run([python, "-m", "wheel", "tags", "--remove", "--python-tag", tags,
                        "--abi-tag", abi, "--platform-tag", tag, wheel], check=True)
        wheel, = (stage / "dist").glob("*.whl")
        wheel = repair_wheel(python, wheel)
        dist = src / "dist"
        dist.mkdir(exist_ok=True)
        output = shutil.copy2(wheel, dist)
    print(f"Built {output}")


if __name__ == "__main__":
    main()
