#!/usr/bin/env python3
"""Stage a local recipe for conda-build, using only the selected native libraries."""
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packaging_common import VERSION, linux_gsl_dependencies, python_minors, python_requires, render_template, stage_package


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
    return "\n".join(f"    - {requirement}" for requirement in requirements)


def main():
    src = Path(__file__).resolve().parent / "src"
    files = stage_package(src)
    linux_deps = ""
    if sys.platform.startswith("linux"):
        binary = src / "sdds/sddsdata.so"
        linux_gsl_dependencies(binary)
        linux_deps = linux_requirements(binary)
    # Each Conda variant ships only its own CPython extension. setup.py
    # selects that file using the interpreter in the Conda host environment.
    files = [name for name in files if not name.endswith(".pyd")]
    replacements = {
        "VERSION": VERSION,
        "LINUX_DEPS": linux_deps,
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
