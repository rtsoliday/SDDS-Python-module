"""Verify prebuilt libraries against the actual conda-build host before packaging."""
import os
from pathlib import Path
import subprocess
import sys


def prepare_runtime(binary, prefix):
    if sys.platform == "darwin":
        output = subprocess.check_output(["otool", "-L", binary], text=True)
        links = [line.strip().split(" (", 1)[0] for line in output.splitlines()[1:]]
    else:
        links = subprocess.check_output(["patchelf", "--print-needed", binary], text=True).splitlines()

    changes = []
    for link in links:
        name = Path(link).name
        if link.startswith("/usr/lib/") or not name.startswith(("libgsl.", "libgslcblas.", "liblzma.", "libz.")):
            continue
        # Otherwise Conda's import test can pass by loading a system library
        # that is absent on the target machine.
        if not (prefix / "lib" / name).is_file():
            raise FileNotFoundError(
                f"Conda host lacks {name}. Rebuild the extension against matching Conda libraries.")
        if sys.platform == "darwin" and link != f"@rpath/{name}":
            # conda-build adds the relative rpath but ignores absolute
            # MacPorts/Homebrew install names outside its build prefix.
            changes.extend(["-change", link, f"@rpath/{name}"])
    if changes:
        subprocess.run(["install_name_tool", *changes, binary], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", binary], check=True)


if __name__ == "__main__":
    prepare_runtime(Path("sdds/sddsdata.so"), Path(os.environ["PREFIX"]))
