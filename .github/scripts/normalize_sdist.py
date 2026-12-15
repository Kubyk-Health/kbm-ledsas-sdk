"""Normalise the archive headers of an sdist (run by the CI and release workflows).

``python -m build`` writes each sdist member with the build account's user and
group (names and ids), the time of the file on disk, and a gzip header that
holds the file name and the build time. This script rewrites each sdist given
in place, with the same members and the same contents:

- members in name order;
- owner and group 0, with empty user and group names;
- every modification time ``SOURCE_DATE_EPOCH``;
- modes 0644, or 0755 for directories and executable files;
- a gzip header without a file name and with time 0.

Two builds of the same commit with the same ``SOURCE_DATE_EPOCH`` and
``umask 022`` then give byte-identical sdists, and the published sdist names
no account of the machine that built it.

usage: SOURCE_DATE_EPOCH=<seconds> python normalize_sdist.py <sdist.tar.gz> [...]
"""

from __future__ import annotations

import gzip
import io
import os
import sys
import tarfile
from pathlib import Path


def normalize(path: Path, epoch: int) -> int:
    """Rewrite ``path`` with normalised headers; return the member count."""
    members: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(path, "r:gz") as src:
        for member in src.getmembers():
            if not (member.isfile() or member.isdir() or member.issym()):
                raise SystemExit(f"{path}: unexpected member type for {member.name}")
            data = src.extractfile(member).read() if member.isfile() else None
            members.append((member, data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst:
            for member, data in sorted(members, key=lambda item: item[0].name):
                info = tarfile.TarInfo(member.name)
                info.type = member.type
                info.linkname = member.linkname
                info.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = epoch
                if data is None:
                    dst.addfile(info)
                else:
                    info.size = len(data)
                    dst.addfile(info, io.BytesIO(data))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(out.getvalue())
    os.replace(tmp, path)
    return len(members)


def main(argv: list[str]) -> int:
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "")
    if len(argv) < 2 or not epoch.isdigit():
        print(__doc__, file=sys.stderr)
        return 2
    for name in argv[1:]:
        path = Path(name)
        if not name.endswith(".tar.gz") or not path.is_file():
            print(f"error: {name}: not an sdist (.tar.gz)", file=sys.stderr)
            return 2
        count = normalize(path, int(epoch))
        print(f"{path.name}: {count} members normalised (owner 0/0, time {epoch})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
