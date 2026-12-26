"""Adapt pip's installation metadata for the files distributed by Conda."""
import csv
import os
from pathlib import Path
import sys


def finalize_metadata(dist_info, relocated_files):
    # pip installed a temporary local source. Its URL would make pip freeze
    # reference a directory that conda-build deletes after packaging.
    direct_url = dist_info / "direct_url.json"
    direct_url.unlink(missing_ok=True)
    record = dist_info / "RECORD"
    with record.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    with record.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        for name, digest, size in rows:
            path = dist_info.parent / name
            if path == direct_url:
                continue
            # conda-build rewrites INSTALLER and may relocate Unix binaries
            # after this script. Leave their optional RECORD fields empty.
            # Conda records the final hashes and sizes in info/paths.json.
            if path == dist_info / "INSTALLER" or path.name in relocated_files:
                digest = size = ""
            writer.writerow((name, digest, size))


if __name__ == "__main__":
    finalize_metadata(Path(os.environ["SP_DIR"]) / f"sdds-{sys.argv[1]}.dist-info", sys.argv[2:])
