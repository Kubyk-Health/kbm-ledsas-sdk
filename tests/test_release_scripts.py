"""The scripts the release and CI workflows run on the built files.

- ``.github/scripts/normalize_sdist.py``: the sdist's archive headers name no
  account and no build time, and two builds give the same bytes;
- ``.github/scripts/finish_sbom.py``: the SBOM keeps only the dependency edges
  the packages declare without an extra.
"""

from __future__ import annotations

import gzip
import importlib.util
import io
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EPOCH = 1700000000


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / ".github" / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def as_built(path: Path, order: list[str]) -> None:
    """An sdist the way a build writes it: the builder's account, file times,
    a gzip header with a name and a time, members in directory order."""
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        for i, name in enumerate(order):
            info = tarfile.TarInfo(name)
            info.uid, info.gid, info.uname, info.gname = 501, 20, "someone", "staff"
            info.mtime = 1790000000 + i + 0.25  # a fractional time becomes a pax keyword
            if name.endswith("/"):
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tf.addfile(info)
            else:
                data = name.encode()
                info.size, info.mode = len(data), 0o755 if name.endswith(".sh") else 0o644
                tf.addfile(info, io.BytesIO(data))


@pytest.fixture
def sdists(tmp_path):
    a, b = tmp_path / "a" / "pkg-1.0.tar.gz", tmp_path / "b" / "pkg-1.0.tar.gz"
    a.parent.mkdir()
    b.parent.mkdir()
    as_built(a, ["pkg-1.0/", "pkg-1.0/setup.cfg", "pkg-1.0/PKG-INFO", "pkg-1.0/run.sh"])
    as_built(b, ["pkg-1.0/", "pkg-1.0/run.sh", "pkg-1.0/PKG-INFO", "pkg-1.0/setup.cfg"])
    return a, b


def test_normalized_sdists_name_no_account_and_no_build_time(sdists, monkeypatch):
    a, b = sdists
    monkeypatch.setenv("SOURCE_DATE_EPOCH", str(EPOCH))
    assert load("normalize_sdist").main(["normalize_sdist.py", str(a), str(b)]) == 0
    assert a.read_bytes() == b.read_bytes()  # the member order of the build no longer matters
    raw = a.read_bytes()
    assert raw[3] & 0x08 == 0 and int.from_bytes(raw[4:8], "little") == 0  # gzip: no name, no time
    with tarfile.open(a) as tf:
        members = tf.getmembers()
    assert [m.name for m in members] == sorted(m.name for m in members)
    for m in members:
        assert (m.uid, m.gid, m.uname, m.gname, m.mtime) == (0, 0, "", "", EPOCH), m.name
        assert set(m.pax_headers) <= {"path", "linkpath", "size"}, m.pax_headers
    modes = {m.name: m.mode for m in members}
    assert modes["pkg-1.0/run.sh"] == modes["pkg-1.0"] == 0o755
    assert modes["pkg-1.0/PKG-INFO"] == 0o644
    with tarfile.open(a) as tf:
        assert tf.extractfile("pkg-1.0/PKG-INFO").read() == b"pkg-1.0/PKG-INFO"


def test_normalize_needs_the_epoch(sdists, monkeypatch):
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    assert load("normalize_sdist").main(["normalize_sdist.py", str(sdists[0])]) == 2


def test_the_sbom_drops_edges_that_only_an_extra_declares():
    finish = load("finish_sbom")
    raw = {
        "metadata": {"component": {"bom-ref": "root-component", "name": "kbm-ledsas-sdk"}},
        "components": [
            {"bom-ref": "pamqp==4.0.1", "name": "pamqp"},
            {"bom-ref": "requests==2.0", "name": "requests"},
            {"bom-ref": "azure-core==1.0", "name": "azure-core"},
            {"bom-ref": "aiohttp==3.0", "name": "aiohttp"},
        ],
        "dependencies": [
            {"ref": "pamqp==4.0.1", "dependsOn": ["requests==2.0"]},
            {"ref": "azure-core==1.0", "dependsOn": ["aiohttp==3.0", "requests==2.0"]},
            {"ref": "root-component", "dependsOn": ["aiohttp==3.0", "pamqp==4.0.1"]},
        ],
    }
    report = {
        "install": [
            {"metadata": {"name": "pamqp", "requires_dist": ['requests; extra == "codegen"']}},
            {
                "metadata": {
                    "name": "azure-core",
                    "requires_dist": ["requests>=2.21.0", 'aiohttp>=3.0; extra == "aio"'],
                }
            },
            {
                "metadata": {
                    "name": "kbm-ledsas-sdk",
                    "requires_dist": ["aiohttp>=3.14", "pamqp>=3.3", 'pytest; extra == "dev"'],
                }
            },
        ]
    }
    dropped = finish.prune_edges(raw, report)
    assert dropped == ["pamqp==4.0.1 -> requests==2.0", "azure-core==1.0 -> aiohttp==3.0"]
    deps = {d["ref"]: d.get("dependsOn") for d in raw["dependencies"]}
    assert deps == {
        "pamqp==4.0.1": None,
        "azure-core==1.0": ["requests==2.0"],
        "root-component": ["aiohttp==3.0", "pamqp==4.0.1"],
    }
