"""Complete and check the release SBOM (run by .github/workflows/release.yml).

``cyclonedx-py environment --pyproject pyproject.toml --mc-type library``
describes the wheel's runtime dependency closure with the SDK itself as
``metadata.component``. This script adds what that leaves out, then checks
the result:

- ``metadata.component.purl`` (``pkg:pypi/kbm-ledsas-sdk@<version>``) and the
  SHA-256 of the released wheel;
- the SHA-256 of every dependency, from the ``pip install --report`` of the
  environment the SBOM describes (the hash of the file pip installed);
- only the dependency edges the packages declare for this environment:
  ``cyclonedx-py environment`` links a package to every installed package its
  metadata names, also through an extra nobody installed (pamqp names
  ``requests`` for its ``codegen`` extra); an edge is kept only when the
  parent's requirement on the child holds without an extra (its marker
  evaluated for this interpreter, extra ``""``), from the pip report's
  ``requires_dist``;
- a component's ``cdx:python:package:required-extra`` property only for an
  extra some package of the environment requires (the requirement's marker
  evaluated the same way): ``cyclonedx-py environment`` records the extras of
  every requirement in the metadata, also one behind an extra nobody
  installed (``azure-storage-blob`` asks for ``azure-core[aio]`` only under
  its own ``aio`` extra);
- who supplies what (the NTIA minimum elements): the SDK's publisher, read
  from the wheel's ``Author`` / ``Author-email`` metadata, as the SBOM's
  author, supplier and manufacturer and as the supplier of
  ``metadata.component``; for every dependency, its supplier and authors from
  its own ``Author`` / ``Author-email`` (else ``Maintainer`` /
  ``Maintainer-email``) metadata, names only (never an e-mail address); a
  dependency whose metadata names nobody is reported and left without;
- the platform the closure was resolved for (``metadata.properties``): the
  component hashes are those of the files pip installed for that Python
  version and platform;
- licences as SPDX ids: ``cyclonedx-py environment`` records a licence a package
  declares only by a trove classifier as that classifier's text
  (``{"license": {"name": "License :: OSI Approved :: Apache Software License"}}``),
  and a package that declares an SPDX id and a classifier twice (certifi,
  requests); each classifier name becomes its SPDX id (``CLASSIFIER_SPDX``; the
  ambiguous "BSD License" is read from the package's licence text in the pip
  report: 3-clause or 2-clause), and the entries that are then the same are
  dropped; a classifier this script cannot map fails the SBOM (add it to
  ``CLASSIFIER_SPDX``);
- no ``file://`` URL (a path on the build machine) anywhere in the document;
- valid CycloneDX 1.6.

usage: python finish_sbom.py <raw sbom> <pip report> <wheel> <version> <output>
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import re
import sys
import zipfile
from email.parser import HeaderParser
from pathlib import Path

PROPERTY_PREFIX = "kbm-ledsas-sdk:resolution:"
RESOLUTION_NOTE = (
    "The component hashes are those of the files pip installed for this Python version and "
    "platform: on another platform or Python version a package with compiled code installs "
    "another file, with another hash."
)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def names_of(*fields: str | None) -> list[str]:
    """The person or organisation names of the first core-metadata field that names any
    (``Author``, then ``Author-email``, ...): display names only, never an address."""
    for value in fields:
        if not value or not value.strip():
            continue
        if "@" not in value:
            return [" ".join(value.split())]
        found = []
        for name, _addr in email.utils.getaddresses([value]):
            name = " ".join(name.strip().strip('"').split())
            if name and "@" not in name:
                found.append(name)
        if found:
            return found
    return []


def wheel_publisher(wheel: Path) -> list[str]:
    """The publisher of the wheel: the names of its METADATA ``Author`` / ``Author-email``."""
    with zipfile.ZipFile(wheel) as zf:
        meta = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        headers = HeaderParser().parsestr(zf.read(meta).decode("utf-8"))
    return names_of(headers.get("Author"), headers.get("Author-email"))


def add_suppliers(raw: dict, report: dict, publisher: list[str]) -> list[str]:
    """Add the supplier and author elements; return the components left without a supplier."""
    people: dict[str, list[str]] = {}
    for item in report.get("install", []):
        meta = item.get("metadata", {})
        if meta.get("name"):
            people[_norm(meta["name"])] = names_of(
                meta.get("author"),
                meta.get("author_email"),
                meta.get("maintainer"),
                meta.get("maintainer_email"),
            )
    metadata = raw.setdefault("metadata", {})
    if publisher:
        entity = {"name": ", ".join(publisher)}
        metadata["authors"] = [{"name": n} for n in publisher]
        metadata["supplier"] = dict(entity)
        metadata["manufacturer"] = dict(entity)
        root = metadata.setdefault("component", {})
        root["supplier"] = dict(entity)
        root["authors"] = [{"name": n} for n in publisher]
    missing = []
    for comp in raw.get("components", []):
        found = people.get(_norm(comp.get("name", "")), [])
        if found:
            comp["supplier"] = {"name": ", ".join(found)}
            comp["authors"] = [{"name": n} for n in found]
        else:
            missing.append(f"{comp.get('name')} {comp.get('version')}")
    return missing


def resolution_properties(report: dict) -> list[dict[str, str]]:
    """The interpreter and platform the install report resolved the closure for."""
    env = report.get("environment", {})
    python = f"{env.get('platform_python_implementation', '')} {env.get('python_full_version', '')}"
    platform = f"{env.get('sys_platform', '')} {env.get('platform_machine', '')}"
    return [
        {"name": PROPERTY_PREFIX + "python", "value": " ".join(python.split())},
        {"name": PROPERTY_PREFIX + "platform", "value": " ".join(platform.split())},
        {"name": PROPERTY_PREFIX + "note", "value": RESOLUTION_NOTE},
    ]


def needs(requires_dist: list[str], child: str) -> bool:
    """True when one of ``requires_dist`` names ``child`` for this environment, no extra."""
    from packaging.markers import default_environment
    from packaging.requirements import Requirement

    env = {**default_environment(), "extra": ""}
    for text in requires_dist:
        req = Requirement(text)
        if _norm(req.name) == child and (req.marker is None or req.marker.evaluate(env)):
            return True
    return False


REQUIRED_EXTRA = "cdx:python:package:required-extra"


def required_extras(report: dict) -> dict[str, set[str]]:
    """The extras of each package that a package of this environment requires, no extra of
    its own (the marker evaluated as in ``needs``): normalised name -> extras, normalised
    like package names (``foo_bar`` and ``foo-bar`` are the same extra)."""
    from packaging.markers import default_environment
    from packaging.requirements import Requirement

    env = {**default_environment(), "extra": ""}
    wanted: dict[str, set[str]] = {}
    for item in report.get("install", []):
        for text in (item.get("metadata") or {}).get("requires_dist") or []:
            req = Requirement(text)
            if req.extras and (req.marker is None or req.marker.evaluate(env)):
                wanted.setdefault(_norm(req.name), set()).update(_norm(e) for e in req.extras)
    return wanted


def prune_required_extras(raw: dict, report: dict) -> list[str]:
    """Drop the ``required-extra`` properties no package of this environment requires (see
    the module docstring); return them as "component[extra]" lines."""
    wanted = required_extras(report)
    dropped = []
    for comp in raw.get("components", []):
        props = comp.get("properties")
        if not props:
            continue
        name = _norm(comp.get("name", ""))
        kept = []
        for prop in props:
            if prop.get("name") == REQUIRED_EXTRA and _norm(str(prop.get("value", ""))) not in (
                wanted.get(name, set())
            ):
                dropped.append(f"{comp.get('bom-ref', name)}[{prop.get('value')}]")
            else:
                kept.append(prop)
        if kept:
            comp["properties"] = kept
        else:
            del comp["properties"]
    return dropped


def prune_edges(raw: dict, report: dict) -> list[str]:
    """Drop the dependency edges no package declares for this environment (see the
    module docstring); return them as "parent -> child" lines."""
    requires: dict[str, list[str]] = {}
    for item in report.get("install", []):
        meta = item.get("metadata", {})
        if meta.get("name"):
            requires[_norm(meta["name"])] = meta.get("requires_dist") or []
    names = {
        c["bom-ref"]: _norm(c.get("name", ""))
        for c in [raw.get("metadata", {}).get("component", {}), *raw.get("components", [])]
        if c.get("bom-ref")
    }
    dropped = []
    for dep in raw.get("dependencies", []):
        parent = names.get(dep.get("ref", ""))
        if parent not in requires or not dep.get("dependsOn"):
            continue
        kept = []
        for ref in dep["dependsOn"]:
            child = names.get(ref)
            if child is None or needs(requires[parent], child):
                kept.append(ref)
            else:
                dropped.append(f"{dep['ref']} -> {ref}")
        if kept:
            dep["dependsOn"] = kept
        else:
            del dep["dependsOn"]
    return dropped


# Trove licence classifiers with one SPDX id. "BSD License" names no single licence: it is read
# from the package's licence text (``bsd_from_text``).
CLASSIFIER_SPDX = {
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: MIT No Attribution License (MIT-0)": "MIT-0",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",
    "License :: OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "License :: OSI Approved :: The Unlicense (Unlicense)": "Unlicense",
    "License :: OSI Approved :: Zero-Clause BSD (0BSD)": "0BSD",
    "License :: OSI Approved :: Boost Software License 1.0 (BSL-1.0)": "BSL-1.0",
    "License :: OSI Approved :: Historical Permission Notice and Disclaimer (HPND)": "HPND",
    "License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "License :: OSI Approved :: GNU Lesser General Public License v3 or later (LGPLv3+)": "LGPL-3.0-or-later",
    "License :: OSI Approved :: GNU Library or Lesser General Public License (LGPL)": None,
    "License :: OSI Approved :: BSD License": None,
}
BSD_CLASSIFIER = "License :: OSI Approved :: BSD License"


def bsd_from_text(text: str | None) -> str | None:
    """BSD-3-Clause or BSD-2-Clause from a BSD licence text; None when the text is not one."""
    flat = " ".join((text or "").split()).lower()
    if "redistribution and use in source and binary forms" not in flat:
        return None
    if "neither the name" in flat or "endorse or promote products" in flat:
        return "BSD-3-Clause"
    return "BSD-2-Clause"


def spdx_licenses(raw: dict, report: dict) -> tuple[list[str], list[str]]:
    """Replace classifier licence names with SPDX ids and drop the entries that are then the same
    (see the module docstring); return (changes, problems) as text lines."""
    texts: dict[str, str] = {}
    for item in report.get("install", []):
        meta = item.get("metadata", {})
        if meta.get("name"):
            texts[_norm(meta["name"])] = meta.get("license") or ""
    changes: list[str] = []
    problems: list[str] = []
    for comp in [raw.get("metadata", {}).get("component", {}), *raw.get("components", [])]:
        entries = comp.get("licenses")
        if not entries or any("expression" in e for e in entries):
            continue  # CycloneDX: one expression, or licence objects; an expression is left as declared
        label = f"{comp.get('name')} {comp.get('version')}"
        kept: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            lic = dict(entry.get("license") or {})
            name = lic.get("name")
            if name and name.startswith("License :: "):
                spdx = CLASSIFIER_SPDX.get(name)
                if name == BSD_CLASSIFIER:
                    spdx = bsd_from_text(texts.get(_norm(comp.get("name", ""))))
                if spdx is None:
                    problems.append(f"{label}: no SPDX id for the licence classifier {name!r}")
                else:
                    del lic["name"]
                    lic["id"] = spdx
                    changes.append(f"{label}: {name!r} -> {spdx}")
            key = ("id", lic["id"]) if "id" in lic else ("name", str(lic.get("name")))
            if key in seen:
                changes.append(f"{label}: dropped a duplicate licence {key[1]}")
                continue
            seen.add(key)
            kept.append({**entry, "license": lic})
        comp["licenses"] = kept
    return changes, problems


def finish(raw: dict, report: dict, wheel: Path, version: str) -> tuple[dict, list[str]]:
    problems: list[str] = []
    hashes: dict[tuple[str, str], str] = {}
    for item in report.get("install", []):
        meta = item.get("metadata", {})
        archive = item.get("download_info", {}).get("archive_info", {})
        digest = archive.get("hashes", {}).get("sha256") or (
            archive.get("hash", "").split("=", 1)[1]
            if archive.get("hash", "").startswith("sha256=")
            else None
        )
        if digest and meta.get("name") and meta.get("version"):
            hashes[(_norm(meta["name"]), meta["version"])] = digest
    root = raw.setdefault("metadata", {}).setdefault("component", {})
    root["purl"] = f"pkg:pypi/kbm-ledsas-sdk@{version}"
    root["hashes"] = [{"alg": "SHA-256", "content": hashlib.sha256(wheel.read_bytes()).hexdigest()}]
    if root.get("name") != "kbm-ledsas-sdk" or root.get("version") != version:
        problems.append(
            f"metadata.component is {root.get('name')} {root.get('version')}, not kbm-ledsas-sdk {version}"
        )
    for comp in raw.get("components", []):
        digest = hashes.get((_norm(comp.get("name", "")), comp.get("version", "")))
        if digest:
            comp["hashes"] = [{"alg": "SHA-256", "content": digest}]
        elif not comp.get("hashes"):
            problems.append(f"no hash for {comp.get('name')} {comp.get('version')}")
    for edge in prune_edges(raw, report):
        print(f"SBOM: dropped the edge {edge} (no requirement for this environment)")
    for extra in prune_required_extras(raw, report):
        print(f"SBOM: dropped the required extra {extra} (no requirement for this environment)")
    changes, licence_problems = spdx_licenses(raw, report)
    for change in changes:
        print(f"SBOM: licence {change}")
    problems += licence_problems
    publisher = wheel_publisher(wheel)
    if not publisher:
        problems.append(
            "the wheel's METADATA names no Author / Author-email: no supplier for the SDK"
        )
    for comp in add_suppliers(raw, report, publisher):
        # not derivable: the package's metadata names nobody (reported, not a failure)
        print(
            f"::warning::SBOM: no supplier for {comp}: its metadata names no author or maintainer"
        )
    properties = resolution_properties(report)
    if any(not p["value"] for p in properties):
        problems.append(
            "the install report does not name the interpreter and platform it resolved for"
        )
    metadata = raw.setdefault("metadata", {})
    metadata["properties"] = [
        p
        for p in metadata.get("properties", [])
        if not p.get("name", "").startswith(PROPERTY_PREFIX)
    ] + properties
    text = json.dumps(raw)
    if "file://" in text:
        problems.append("a file:// URL is left in the SBOM")
    return raw, problems


def main(argv: list[str]) -> int:
    if len(argv) != 6:
        print(__doc__, file=sys.stderr)
        return 2
    raw = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    report = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
    doc, problems = finish(raw, report, Path(argv[3]), argv[4])
    out = json.dumps(doc, indent=2) + "\n"
    from cyclonedx.schema import SchemaVersion
    from cyclonedx.validation.json import JsonStrictValidator

    error = JsonStrictValidator(SchemaVersion.V1_6).validate_str(out)
    if error:
        problems.append(f"not valid CycloneDX 1.6: {str(error)[:300]}")
    for p in problems:
        print(f"::error::SBOM: {p}")
    if problems:
        return 1
    Path(argv[5]).write_text(out, encoding="utf-8")
    print(
        f"SBOM: {argv[5]}: {len(doc.get('components', []))} components, all hashed; "
        f"root {doc['metadata']['component']['purl']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
