"""Verify prebuilt libraries against the actual conda-build host before packaging."""
import os
from pathlib import Path
import platform
import subprocess
import sys


def macos_names(binary, option):
    """Read Mach-O install names (-D) or all linked libraries (-L)."""
    output = subprocess.check_output(["otool", "-arch", platform.machine(), option, binary], text=True)
    return [line.strip().split(" (", 1)[0] for line in output.splitlines()[1:]]


def runtime_links(binary):
    """Yield each external link and the Conda package supplying it."""
    if sys.platform == "darwin":
        links = macos_names(binary, "-L")
    else:
        links = subprocess.check_output(["patchelf", "--print-needed", binary], text=True).splitlines()

    for link in links:
        # Apple's system libraries are available on the target Mac.
        if sys.platform == "darwin" and link.startswith("/usr/lib/"):
            continue
        name = Path(link).name
        if name.startswith(("libgsl.", "libgslcblas.")):
            yield link, "gsl"
        elif name.startswith("liblzma."):
            yield link, "xz"
        elif name.startswith("libz."):
            yield link, "zlib"


def prepare_runtime(binary, prefix):
    changes = []
    for link, _ in runtime_links(binary):
        name = Path(link).name
        # Otherwise Conda's import test can pass by loading a system library
        # that is absent on the target machine.
        if not (prefix / "lib" / name).is_file():
            raise FileNotFoundError(
                f"Conda host lacks {name}. Rebuild the extension against matching Conda libraries.")
        if sys.platform == "darwin" and link != f"@rpath/{name}":
            # conda-build adds the relative rpath but ignores absolute
            # MacPorts/Homebrew install names outside its build prefix.
            changes.extend(["-change", link, f"@rpath/{name}"])
        elif sys.platform.startswith("linux") and link != name:
            # An absolute DT_NEEDED bypasses the package's relative rpath.
            subprocess.run(["patchelf", "--replace-needed", link, name, binary], check=True)
    if changes:
        subprocess.run(["install_name_tool", *changes, binary], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", binary], check=True)


if __name__ == "__main__":
    for filename in sys.argv[1:]:
        prepare_runtime(Path("sdds") / filename, Path(os.environ["PREFIX"]))
