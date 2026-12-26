#!/usr/bin/env python3
"""Stage a local recipe for conda-build, using only the selected native libraries."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packaging_common import VERSION, linux_gsl_dependencies, python_minors, python_requires, render_template, stage_package


def main():
    src = Path(__file__).resolve().parent / "src"
    files = stage_package(src)
    if sys.platform.startswith("linux"):
        linux_gsl_dependencies(src / "sdds/sddsdata.so")
    # Each Conda variant ships only its own CPython extension. setup.py
    # selects that file using the interpreter in the Conda host environment.
    files = [name for name in files if not name.endswith(".pyd")]
    replacements = {
        "VERSION": VERSION,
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
