"""The scripts the release and CI workflows run on the built files.

- ``.github/scripts/normalize_sdist.py``: the sdist's archive headers name no
  account and no build time, and two builds give the same bytes;
- ``.github/scripts/finish_sbom.py``: the SBOM keeps only the dependency edges
  the packages declare without an extra, and a component's required-extra property
  only for an extra a package of the environment requires; it names who supplies the SDK and each
  dependency (names only, no e-mail address) and the platform the closure was
  resolved for (its CycloneDX 1.6 validation runs in the release workflow).
"""

from __future__ import annotations

import importlib.util
import io
import json
import tarfile
import zipfile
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


def test_the_sbom_keeps_a_required_extra_only_when_a_package_requires_it():
    finish = load("finish_sbom")
    extra = "cdx:python:package:required-extra"
    raw = {
        "components": [
            # azure-storage-blob asks for azure-core[aio] only under its own "aio" extra
            {
                "bom-ref": "azure-core==1.0",
                "name": "azure-core",
                "properties": [{"name": extra, "value": "aio"}, {"name": "other", "value": "kept"}],
            },
            {
                "bom-ref": "uvicorn==1.0",
                "name": "uvicorn",
                "properties": [{"name": extra, "value": "standard"}],
            },
            {
                "bom-ref": "pamqp==4.0.1",
                "name": "pamqp",
                "properties": [{"name": extra, "value": "codegen"}],
            },
            {"bom-ref": "aiormq==7.0", "name": "aiormq"},
        ],
    }
    report = {
        "install": [
            {
                "metadata": {
                    "name": "azure-storage-blob",
                    "requires_dist": ["azure-core>=1.30", 'azure-core[aio]>=1.30; extra == "aio"'],
                }
            },
            {"metadata": {"name": "app", "requires_dist": ["Uvicorn[Standard]>=0.1", "pamqp"]}},
        ]
    }
    dropped = finish.prune_required_extras(raw, report)
    assert dropped == ["azure-core==1.0[aio]", "pamqp==4.0.1[codegen]"]
    props = {c["name"]: c.get("properties") for c in raw["components"]}
    assert props == {
        "azure-core": [{"name": "other", "value": "kept"}],
        "uvicorn": [{"name": extra, "value": "standard"}],
        "pamqp": None,
        "aiormq": None,
    }


def _wheel(path: Path, author_email: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "kbm_ledsas_sdk-1.0.0.dist-info/METADATA",
            "Metadata-Version: 2.4\nName: kbm-ledsas-sdk\nVersion: 1.0.0\n"
            f"Author-email: {author_email}\n\nbody\n",
        )
    return path


SBOM_REPORT = {
    "environment": {
        "platform_python_implementation": "CPython",
        "python_full_version": "3.11.9",
        "sys_platform": "linux",
        "platform_machine": "x86_64",
    },
    "install": [
        {
            "metadata": {"name": "kbm-ledsas-sdk", "version": "1.0.0"},
            "download_info": {"archive_info": {"hashes": {"sha256": "0" * 64}}},
        },
        {
            "metadata": {
                "name": "aio-pika",
                "version": "9.0",
                "author": "Ann Author",
                "author_email": "Ann Author <ann@example.org>",
            },
            "download_info": {"archive_info": {"hashes": {"sha256": "1" * 64}}},
        },
        {
            "metadata": {
                "name": "aiosignal",
                "version": "1.0",
                "maintainer_email": "a team <team@example.org>",
            },
            "download_info": {"archive_info": {"hashes": {"sha256": "2" * 64}}},
        },
        {
            "metadata": {
                "name": "pydantic",
                "version": "2.0",
                "author_email": "Bo One <bo@example.org>, Cy Two <cy@example.org>",
            },
            "download_info": {"archive_info": {"hashes": {"sha256": "3" * 64}}},
        },
        {
            "metadata": {"name": "nobody", "version": "0.1", "author_email": "x@example.org"},
            "download_info": {"archive_info": {"hashes": {"sha256": "4" * 64}}},
        },
    ],
}


def _raw_sbom() -> dict:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "metadata": {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "component": {
                "bom-ref": "root-component",
                "type": "library",
                "name": "kbm-ledsas-sdk",
                "version": "1.0.0",
            },
        },
        "components": [
            {"bom-ref": f"{n}=={v}", "type": "library", "name": n, "version": v}
            for n, v in (
                ("aio-pika", "9.0"),
                ("aiosignal", "1.0"),
                ("pydantic", "2.0"),
                ("nobody", "0.1"),
            )
        ],
    }


def test_the_sbom_names_the_suppliers_and_the_resolution_platform(tmp_path, capsys):
    finish = load("finish_sbom")
    wheel = _wheel(
        tmp_path / "kbm_ledsas_sdk-1.0.0-py3-none-any.whl", "Pub Lisher <help@example.org>"
    )
    doc, problems = finish.finish(_raw_sbom(), SBOM_REPORT, wheel, "1.0.0")
    assert problems == []
    meta = doc["metadata"]
    assert meta["authors"] == [{"name": "Pub Lisher"}]
    assert meta["supplier"] == {"name": "Pub Lisher"} == meta["manufacturer"]
    assert meta["component"]["supplier"] == {"name": "Pub Lisher"}
    assert meta["component"]["authors"] == [{"name": "Pub Lisher"}]
    comps = {c["name"]: c for c in doc["components"]}
    assert comps["aio-pika"]["supplier"] == {"name": "Ann Author"}
    assert comps["aiosignal"]["supplier"] == {"name": "a team"}
    assert comps["pydantic"]["supplier"] == {"name": "Bo One, Cy Two"}
    assert comps["pydantic"]["authors"] == [{"name": "Bo One"}, {"name": "Cy Two"}]
    # a package whose metadata names nobody (an address only): reported, left without
    assert "supplier" not in comps["nobody"]
    assert "no supplier for nobody 0.1" in capsys.readouterr().out
    assert "@" not in json.dumps([meta["authors"], meta["supplier"], doc["components"]])
    props = {p["name"]: p["value"] for p in meta["properties"]}
    assert props["kbm-ledsas-sdk:resolution:python"] == "CPython 3.11.9"
    assert props["kbm-ledsas-sdk:resolution:platform"] == "linux x86_64"
    assert "another platform or Python version" in props["kbm-ledsas-sdk:resolution:note"]


def test_a_wheel_without_a_publisher_fails_the_sbom(tmp_path):
    finish = load("finish_sbom")
    wheel = _wheel(tmp_path / "kbm_ledsas_sdk-1.0.0-py3-none-any.whl", "help@example.org")
    _doc, problems = finish.finish(_raw_sbom(), SBOM_REPORT, wheel, "1.0.0")
    assert any("names no Author" in p for p in problems), problems


def test_the_sbom_compares_extra_names_normalised():
    """``foo_bar``, ``Foo.Bar`` and ``foo-bar`` name the same extra, as for package names."""
    finish = load("finish_sbom")
    extra = "cdx:python:package:required-extra"
    raw = {
        "components": [
            {"bom-ref": "a==1", "name": "a", "properties": [{"name": extra, "value": "foo_bar"}]},
            {"bom-ref": "b==1", "name": "b", "properties": [{"name": extra, "value": "Foo.Bar"}]},
            {"bom-ref": "c==1", "name": "c", "properties": [{"name": extra, "value": "foo_baz"}]},
        ],
    }
    report = {
        "install": [
            {
                "metadata": {
                    "name": "app",
                    "requires_dist": ["a[foo-bar]", "b[foo_bar]", "c[foo-bar]"],
                }
            }
        ]
    }
    assert finish.prune_required_extras(raw, report) == ["c==1[foo_baz]"]
    assert [c.get("properties") for c in raw["components"]] == [
        [{"name": extra, "value": "foo_bar"}],
        [{"name": extra, "value": "Foo.Bar"}],
        None,
    ]
