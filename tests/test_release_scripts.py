"""The scripts the release and CI workflows run on the built files.

- ``.github/scripts/normalize_sdist.py``: the sdist's archive headers name no
  account and no build time, and two builds give the same bytes;
- ``.github/scripts/release_checksums.sh``: the source archive of the release and SHA256SUMS over
  every file of it;
- ``.github/scripts/finish_sbom.py``: the SBOM keeps only the dependency edges
  the packages declare without an extra, and a component's required-extra property
  only for an extra a package of the environment requires; it names who supplies the SDK and each
  dependency (names only, no e-mail address) and the platform the closure was
  resolved for (its CycloneDX 1.6 validation runs in the release workflow); and it gives every
  licence as an SPDX id, once (a trove classifier name is mapped, a duplicate dropped).
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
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


def _licence_case() -> tuple[dict, dict]:
    """The 0.3.7 SBOM's licence entries for aiosignal, isodate, certifi and requests, and
    a pip report with isodate's licence text (a 3-clause BSD)."""
    cls = "License :: OSI Approved :: "

    def lic(**kw):
        return {"license": {"acknowledgement": "declared", **kw}}

    raw = {
        "metadata": {
            "component": {
                "bom-ref": "root",
                "name": "kbm-ledsas-sdk",
                "version": "1.0.0",
                "licenses": [lic(id="Apache-2.0")],
            }
        },
        "components": [
            {
                "bom-ref": "aiosignal==1.4.0",
                "name": "aiosignal",
                "version": "1.4.0",
                "licenses": [lic(name=cls + "Apache Software License")],
            },
            {
                "bom-ref": "isodate==0.7.2",
                "name": "isodate",
                "version": "0.7.2",
                "licenses": [lic(name=cls + "BSD License")],
            },
            {
                "bom-ref": "certifi==1",
                "name": "certifi",
                "version": "1",
                "licenses": [
                    lic(id="MPL-2.0"),
                    lic(name=cls + "Mozilla Public License 2.0 (MPL 2.0)"),
                ],
            },
            {
                "bom-ref": "requests==2",
                "name": "requests",
                "version": "2",
                "licenses": [lic(id="Apache-2.0"), lic(name=cls + "Apache Software License")],
            },
            {
                "bom-ref": "aiohttp==3",
                "name": "aiohttp",
                "version": "3",
                "licenses": [{"acknowledgement": "declared", "expression": "Apache-2.0 AND MIT"}],
            },
        ],
    }
    report = {
        "install": [
            {
                "metadata": {
                    "name": "isodate",
                    "version": "0.7.2",
                    "license": (
                        "Copyright (c) 2009, Gerhard Weis\nAll rights reserved.\n\nRedistribution and use in source and "
                        "binary forms, with or without\nmodification, are permitted ...\n  * Neither the name of the authors "
                        "nor the names of its contributors\n    may be used to endorse or promote products ..."
                    ),
                }
            }
        ]
    }
    return raw, report


def test_the_sbom_gives_licences_as_spdx_ids_without_duplicates():
    """In the 0.3.7 SBOM, aiosignal and isodate carried classifier names, certifi and requests an SPDX
    id plus the same licence again as a classifier name."""
    finish = load("finish_sbom")
    raw, report = _licence_case()
    changes, problems = finish.spdx_licenses(raw, report)
    assert problems == []
    got = {c["name"]: c["licenses"] for c in raw["components"]}
    declared = {"acknowledgement": "declared"}
    assert got["aiosignal"] == [{"license": {**declared, "id": "Apache-2.0"}}]
    assert got["isodate"] == [{"license": {**declared, "id": "BSD-3-Clause"}}]
    assert got["certifi"] == [{"license": {**declared, "id": "MPL-2.0"}}]
    assert got["requests"] == [{"license": {**declared, "id": "Apache-2.0"}}]
    assert got["aiohttp"] == [{"acknowledgement": "declared", "expression": "Apache-2.0 AND MIT"}]
    assert raw["metadata"]["component"]["licenses"] == [
        {"license": {**declared, "id": "Apache-2.0"}}
    ]
    assert "License :: " not in json.dumps(raw)
    assert any("dropped a duplicate licence MPL-2.0" in c for c in changes)


def test_the_sbom_reads_a_bsd_classifier_from_the_licence_text():
    finish = load("finish_sbom")
    assert finish.bsd_from_text(
        "Redistribution and use in source and binary forms ... Neither the name"
    ) == ("BSD-3-Clause")
    assert finish.bsd_from_text(
        "Redistribution and use in source and binary\nforms, with or without"
    ) == ("BSD-2-Clause")
    assert finish.bsd_from_text("BSD") is None and finish.bsd_from_text(None) is None


def test_a_licence_classifier_without_an_spdx_id_fails_the_sbom(tmp_path):
    finish = load("finish_sbom")
    raw, report = _licence_case()
    report["install"][0]["metadata"][
        "license"
    ] = "BSD"  # not a licence text: no way to tell 2 from 3
    raw["components"].append(
        {
            "bom-ref": "x==1",
            "name": "x",
            "version": "1",
            "licenses": [{"license": {"name": "License :: OSI Approved :: Some New License"}}],
        }
    )
    _changes, problems = finish.spdx_licenses(raw, report)
    assert any("isodate 0.7.2: no SPDX id" in p for p in problems), problems
    assert any("x 1: no SPDX id for the licence classifier" in p for p in problems), problems
    wheel = _wheel(
        tmp_path / "kbm_ledsas_sdk-1.0.0-py3-none-any.whl", "Pub Lisher <help@example.org>"
    )
    _doc, problems = finish.finish(
        {**_raw_sbom(), "components": raw["components"]}, report, wheel, "1.0.0"
    )
    assert any("no SPDX id" in p for p in problems), problems


# --- which jobs of the Release workflow run -----------------------------------------------------


def _release_jobs(text: str) -> dict[str, tuple[list[str], str]]:
    """Job id -> (the jobs it needs, its condition) of a workflow file."""
    body = text.split("\njobs:\n", 1)[1]
    blocks = re.split(r"(?m)^  ([\w-]+):\n", body)
    jobs = {}
    for name, block in zip(blocks[1::2], blocks[2::2], strict=True):
        needs = re.search(r"(?m)^    needs: \[?([^\]\n]+)\]?$", block)
        condition = re.search(r"(?m)^    if: (?:>-\n((?:      .*\n)+)|(.*)\n)", block)
        text_of = " ".join((condition.group(1) or condition.group(2)).split()) if condition else ""
        jobs[name] = (
            [n.strip() for n in needs.group(1).split(",")] if needs else [],
            re.sub(r"^\$\{\{ | \}\}$", "", text_of),
        )
    return jobs


def _jobs_that_run(jobs: dict[str, tuple[list[str], str]], event: str) -> set[str]:
    """The jobs GitHub runs when every job that starts succeeds. A condition without a status
    function is `success() && (<condition>)`, and `success()` is false when any job before this
    one, however far back, was skipped."""
    results: dict[str, str] = {}

    def before(name: str) -> set[str]:
        direct = jobs[name][0]
        return set(direct).union(*(before(n) for n in direct))

    def result(name: str) -> str:
        if name in results:
            return results[name]
        needs, condition = jobs[name]
        expression = re.sub(
            r"needs\.([\w-]+)\.result", lambda m: repr(result(m.group(1))), condition or "true"
        )
        for old, new in (
            ("github.event_name", repr(event)),
            ("github.ref", repr("refs/heads/main")),
            ("!cancelled()", "True"),
            ("&&", " and "),
            ("||", " or "),
            ("true", "True"),
        ):
            expression = expression.replace(old, new)
        runs = eval(expression, {"__builtins__": {}})  # noqa: S307 - this repository's own file
        if not re.search(r"\b(always|cancelled|failure|success)\(\)", condition):
            runs = runs and all(result(n) == "success" for n in before(name))
        results[name] = "success" if runs else "skipped"
        return results[name]

    return {name for name in jobs if result(name) == "success"}


def test_the_release_assets_are_attached_on_a_release_and_checked_on_a_rehearsal():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    jobs = _release_jobs(text)
    assert _jobs_that_run(jobs, "release") == {
        "build",
        "publish-pypi",
        "sbom",
        "attach-release-assets",
    }
    # the rehearsal runs the same job up to the upload, so its condition is exercised there
    assert _jobs_that_run(jobs, "workflow_dispatch") == {
        "build",
        "publish-testpypi",
        "sbom",
        "attach-release-assets",
    }
    steps = text.split("  attach-release-assets:\n", 1)[1]
    checks, upload = steps.split("- name: Upload the files to the Release\n", 1)
    assert upload.lstrip().startswith("if: github.event_name == 'release'\n")
    # the source archive and the checksums are made in a rehearsal too, and all of it is uploaded
    assert "- name: Add the source archive and SHA256SUMS\n        run: |\n" in checks
    assert ".github/scripts/release_checksums.sh release-files\n" in checks
    assert 'gh release upload "$TAG" release-files/* --clobber' in upload


def _git(cwd: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *arguments], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def release_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A small repository at 1.2.3 with the script, and the three files of a build."""
    repository, files = tmp_path / "repo", tmp_path / "files"
    script = repository / ".github" / "scripts" / "release_checksums.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(ROOT / ".github" / "scripts" / script.name, script)
    (repository / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    (repository / "examples").mkdir()
    (repository / "examples" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    _git(repository, "init", "-q")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "x")
    (repository / "untracked.txt").write_text("not in the commit\n", encoding="utf-8")
    files.mkdir()
    for name in ("sdk-1.2.3-py3-none-any.whl", "sdk-1.2.3.tar.gz", "sdk-1.2.3.cdx.json"):
        (files / name).write_bytes(name.encode())
    return script, files


def test_the_source_archive_and_the_checksums_of_a_release(release_tree):
    script, files = release_tree
    runs = []
    for _ in range(2):  # a second run replaces both files and gives the same bytes
        subprocess.run(
            [str(script), str(files)], cwd=script.parent, check=True, capture_output=True
        )
        runs.append((files / "SHA256SUMS").read_text(encoding="utf-8"))
    assert runs[0] == runs[1]
    sums = dict(reversed(line.split("  ", 1)) for line in runs[0].splitlines())
    archive = "kbm-ledsas-sdk-1.2.3-source.tar.gz"
    assert set(sums) == {p.name for p in files.iterdir()} - {"SHA256SUMS"} and len(sums) == 4
    for name, digest in sums.items():
        assert hashlib.sha256((files / name).read_bytes()).hexdigest() == digest, name
    with tarfile.open(files / archive) as tar:
        names = [m.name for m in tar.getmembers() if m.isfile()]
    assert "kbm-ledsas-sdk-1.2.3/examples/main.py" in names
    assert all(n.startswith("kbm-ledsas-sdk-1.2.3/") for n in names)
    assert not any("untracked" in n for n in names)


@pytest.mark.parametrize("version", ['version = "1.2.3.dev101"', "", 'version = "1.2"'])
def test_the_checksums_need_one_release_version(release_tree, version):
    script, files = release_tree
    (script.parents[2] / "pyproject.toml").write_text(f"[project]\n{version}\n", encoding="utf-8")
    run = subprocess.run(
        [str(script), str(files)], cwd=script.parent, capture_output=True, text=True
    )
    assert run.returncode == 1 and "no single release version" in run.stderr
    assert not (files / "SHA256SUMS").exists()


def test_the_job_model_skips_a_job_behind_a_skipped_one():
    """The 0.3.7 workflow: `if: github.event_name == 'release'` behind the skipped rehearsal job."""
    jobs = {
        "build": ([], ""),
        "publish-testpypi": (["build"], "github.event_name == 'workflow_dispatch'"),
        "sbom": (["build", "publish-testpypi"], "!cancelled() && needs.build.result == 'success'"),
        "attach": (["sbom"], "github.event_name == 'release'"),
    }
    assert _jobs_that_run(jobs, "release") == {"build", "sbom"}
