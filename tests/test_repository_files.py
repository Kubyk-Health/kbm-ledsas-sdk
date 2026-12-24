"""The repository's documents and workflows say what the package does.

These checks read files of the repository (README, upgrade and compatibility
guides, workflows, packaging files), not the package: they run from a clone,
and the sdist does not carry them (MANIFEST.in prunes tests/).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def section(text: str, heading: str, level: int = 2) -> str:
    """The body of a Markdown section, up to the next heading of the same or a
    higher level (lines inside code fences are never headings)."""
    out: list[str] = []
    inside, fence = False, False
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
        heading_level = (
            len(line) - len(line.lstrip("#")) if not fence and line.startswith("#") else 0
        )
        if heading_level and line[heading_level : heading_level + 1] == " ":
            if inside and heading_level <= level:
                break
            if heading_level == level and line[heading_level + 1 :].startswith(heading):
                inside = True
                continue
        if inside:
            out.append(line)
    assert inside, heading
    return "\n".join(out) + "\n"


# Directories a repository scan skips: git's own, virtual environments and
# build output (a clone that followed the example README has a .venv in it).
SKIPPED_DIRS = {".git", ".venv", "venv", "build", "dist", ".tox", "node_modules", "__pycache__"}


def repository_files(base: Path, pattern: str = "*", root: Path = ROOT) -> list[Path]:
    """Files under ``base`` matching ``pattern``, outside ``SKIPPED_DIRS``."""
    return sorted(
        path
        for path in base.rglob(pattern)
        if path.is_file() and not set(path.relative_to(root).parts) & SKIPPED_DIRS
    )


def steps(workflow: str) -> list[str]:
    """The text of each step of a workflow (split on the step list items)."""
    return re.split(r"\n(?=      - (?:name|uses): )", read(f".github/workflows/{workflow}"))[1:]


# --------------------------------------------------------------------------- #
# README
# --------------------------------------------------------------------------- #
README = read("README.md")


def test_readme_lists_both_deployment_id_variables():
    rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| `([A-Z_]+)` \|.*$", README, re.M)}
    assert "KBM_LEDSAS_DEPLOYMENT_ID" in rows
    assert "KBM_LASTCOMMITID" in rows
    assert "KBM_LASTCOMMITID" in rows["KBM_LEDSAS_DEPLOYMENT_ID"]  # the precedence is stated
    assert "Older alias of `KBM_LEDSAS_DEPLOYMENT_ID`" in rows["KBM_LASTCOMMITID"]
    assert "The SDK sets neither" in rows["KBM_LEDSAS_DEPLOYMENT_ID"]


# Wording that says or implies that something other than the user sets a
# deployment-id variable (nothing does: the SDK only reads them).
PLATFORM_SETS = re.compile(
    r"platforms?\b|\bset (?:it|them) for you\b|\b(?:is|are|gets?) set by\b|\binject(?:s|ed)?\b|"
    r"\b(?:Kubernetes|the orchestrator|your orchestrator|CI|the CI)\s+sets?\b",
    re.I,
)


@pytest.mark.parametrize("rel", ["README.md", "UPGRADING.md", "CHANGELOG.md", "COMPATIBILITY.md"])
def test_deployment_id_variables_are_never_said_to_be_set_by_a_platform(rel):
    # Every sentence (or table row) that names either variable: the older name
    # is called an alias, and nothing says a platform (or anything but the
    # user) sets them.
    for unit in text_units(read(rel)):
        if "KBM_LASTCOMMITID" in unit or "KBM_LEDSAS_DEPLOYMENT_ID" in unit:
            assert not PLATFORM_SETS.search(unit), (rel, unit[:300])
        if "KBM_LASTCOMMITID" in unit:
            assert "alias" in unit, (rel, unit[:300])


def text_units(text: str) -> list[str]:
    """Sentences of the prose, and each Markdown table row as one unit."""
    out: list[str] = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.splitlines()
        out += [" ".join(ln.split()) for ln in lines if ln.lstrip().startswith("|")]
        prose = " ".join(" ".join(ln for ln in lines if not ln.lstrip().startswith("|")).split())
        out += [u for u in re.split(r"(?<=[.;])\s", prose) if u]
    return out


def test_platform_wording_check_catches_the_old_readme_row():
    # The row as the README had it (split so that this file does not say it).
    old = (
        "Read for `deployment_id` when `KBM_LEDSAS_DEPLOYMENT_ID` is unset or blank "
        "(some deployment plat" + "forms set it)"
    )
    assert PLATFORM_SETS.search(old)
    row = f"| `KBM_LASTCOMMITID` | {old} | *(optional)* |"
    assert [u for u in text_units(row) if PLATFORM_SETS.search(u)] == [row]
    assert not PLATFORM_SETS.search("The SDK sets neither; set one at deploy time, for example")


def test_readme_does_not_overclaim_typing():
    assert "Fully " + "type-hinted" not in README
    assert "**Type hints** (`py.typed`) on the public API" in README


def test_readme_quickstart_names_the_file_and_a_working_connection_string():
    quickstart = section(README, "Quickstart")
    assert quickstart.index("my_service.py") < quickstart.index("```python")
    assert "AccountKey=..." not in quickstart and "AccountName=..." not in quickstart
    assert "AccountName=devstoreaccount1;AccountKey=" in quickstart
    assert "### Send it a command" in quickstart
    send = section(quickstart, "Send it a command", level=3)
    for needed in ("upload_blob", 'routing_key="response"', "reply_to", "cmd.csv-processor.v1"):
        assert needed in send, needed


def test_readme_quickstart_writes_only_where_the_service_decides():
    quickstart = section(README, "Quickstart")
    service = re.search(r"^```python\n(.*?)^```", quickstart, re.M | re.S).group(1)
    upload = re.search(r"upload_json\((.*?)\n    \)", service, re.S).group(1)
    # The output container is the service's constant, never one the command names.
    assert "container=RESULTS_CONTAINER" in upload, upload
    assert "from_uri(csv_uri).container != INPUT_CONTAINER" in service
    assert "#security-model" in quickstart


def test_readme_send_command_reports_failures_in_one_line():
    send = section(section(README, "Quickstart"), "Send it a command", level=3)
    code = re.search(r"^```python\n(.*?)^```", send, re.M | re.S).group(1)
    compile(code, "send_command.py", "exec")
    for needed in (
        "except ChannelNotFoundEntity:",
        "except TimeoutError:",
        "except (KeyboardInterrupt, asyncio.CancelledError):",
        "add_signal_handler(signal.SIGTERM, task.cancel)",
        "expiration=WAIT",
        "aio_pika.connect(",
        '{"code", "message", "retryable"} <= failure.keys()',  # an error reply: one line, exit 1
        '"x-expires": (WAIT + 60) * 1000',  # a killed run: the broker removes the queue
        "auto_delete=True",
    ):
        assert needed in code, needed
    assert "connect_robust" not in code  # one attempt: an unreachable broker fails at once


def test_readme_features_name_every_blob_method():
    import inspect

    from kbm_ledsas_sdk.blob.operations import BlobOperations

    features = section(README, "Features")
    named = set()
    for group in re.findall(r"`((?:download|upload)_[a-z]+(?:/[a-z]+)*)`", features):
        verb, _, rest = group.partition("_")
        named |= {f"{verb}_{kind}" for kind in rest.split("/")}
    methods = {
        n
        for n, _ in inspect.getmembers(BlobOperations, inspect.isfunction)
        if re.match(r"(?:download|upload)_", n)
    }
    assert methods and methods <= named, sorted(methods - named)


def test_readme_local_development_uses_the_archive_of_this_release():
    """The archive, the directory it unpacks to and the installed version are one release, the
    one the README documents."""
    body = section(read("README.md"), "Local development")
    archives = re.findall(r"kbm-ledsas-sdk/archive/\S+", body)
    assert archives == [f"kbm-ledsas-sdk/archive/refs/tags/v{VERSION}.tar.gz"], archives
    assert f"cd kbm-ledsas-sdk-{VERSION}/examples/hello_world_service" in body
    assert f"pip install kbm-ledsas-sdk=={VERSION}" in body


def test_readme_local_development_loads_the_env_file_from_a_clone():
    local = section(README, "Local development")
    assert "From a clone of this repository" in local
    assert "cp .env.example .env" in local
    for command in (".venv/bin/python main.py", ".venv/bin/python scripts/send_hello.py"):
        assert re.search(
            rf"\(set -a; \. \./\.env; set \+a; exec {re.escape(command)}", local
        ), command
    assert f"pip install kbm-ledsas-sdk=={VERSION}" in local  # the no-clone alternative


def test_readme_container_section():
    container = section(README, "Container base image")
    assert "minimal shape" in container.lower()
    dockerfile = re.search(r"^```dockerfile\n(.*?)^```", container, re.M | re.S).group(1)
    # Nothing of the build reaches the image's configuration: pip's setting is per RUN, and
    # the labels the base image would pass on are cleared, as in the example's Dockerfile.
    assert "ENV PIP_ROOT_USER_ACTION" not in dockerfile
    assert "RUN PIP_ROOT_USER_ACTION=ignore pip install " in dockerfile
    assert "RUN PIP_ROOT_USER_ACTION=ignore python -m pip uninstall --yes pip" in dockerfile
    example = read("examples/hello_world_service/Dockerfile")
    cleared = set(re.findall(r'(org\.opencontainers\.image\.[a-z]+)=""', example))
    assert len(cleared) >= 10
    assert set(re.findall(r'(org\.opencontainers\.image\.[a-z]+)=""', dockerfile)) == cleared
    for setting in (
        "KBM_LEDSAS_ALLOW_INSECURE_AMQP",
        "KBM_LEDSAS_HEALTH_HOST=0.0.0.0",
        "PIP_CONSTRAINT",
    ):
        assert setting in container, setting
    assert "terminationGracePeriodSeconds" in container
    assert f"FROM ghcr.io/kebormed/kbm-ledsas-base-direct:{VERSION}-current\n" in container
    assert f"{VERSION}-current@sha256:<digest>" in container  # how to freeze one image


@pytest.mark.parametrize("rel", ["README.md", "examples/hello_world_service/README.md"])
def test_no_unqualified_shutdown_time(rel):
    assert not re.search(r"<\s?1\s?s\b", read(rel))


def test_readme_points_upgraders_at_the_upgrade_guide_first():
    docs = section(README, "Documentation")
    first = docs.strip().splitlines()[0]
    assert "UPGRADING.md" in first and "start here" in first


# --------------------------------------------------------------------------- #
# COMPATIBILITY, UPGRADING, CONTRIBUTING, SECURITY
# --------------------------------------------------------------------------- #
# The 0.3.6 changes stay in the 0.3.6 sections ("Upgrading to 0.3.6", "Exception in
# 0.3.6"): these tests name that release, not the current one.
def test_compatibility_exception_paragraph_lists_the_wire_changes():
    text = read("COMPATIBILITY.md")
    match = re.search(r"\*\*Exception in 0\.3\.6:\*\*(.*?)(?=^## )", text, re.M | re.S)
    assert match, "no 'Exception in 0.3.6' paragraph"
    para = match.group(1)
    # COMPATIBILITY names the change classes and links the upgrade guide, which has the detail
    for change in ("one reply per command", "envelope types", "reply_to", "health port"):
        assert change in para, change
    assert "UPGRADING.md" in para


def test_compatibility_describes_the_base_image():
    base = section(read("COMPATIBILITY.md"), "Container base image")
    for fact in (
        "Python 3.11",
        "Alpine",
        "PIP_CONSTRAINT=/etc/kbm-ledsas-pip-constraints.txt",
        "uid 1000",
    ):
        assert fact in base, fact


def test_compatibility_says_how_to_verify_the_base_image_without_its_recipe():
    """The text names no recipe a reader could rebuild from, makes no claim about
    where the recipe lives, and points to what each release lists (the digest; the
    SBOM attestation only where the table says the image carries one)."""
    base = " ".join(section(read("COMPATIBILITY.md"), "Container base image").split())
    assert "same recipe" not in base
    assert "not published" not in base
    assert "carries no `org.opencontainers.image.source` label" in base
    assert "Verify an image by its digest: the table above lists each image's digest" in base
    # where a digest published after the release tag is recorded
    assert "a digest is added to this file on the repository's default branch" in base
    assert "where the table says the image carries an SBOM attestation" in base
    # every published tag row gives its digest and says whether the image carries an SBOM
    # attestation; the moving pointers (`latest`, `<version>-current`) have no fixed digest
    rows = [
        line
        for line in section(read("COMPATIBILITY.md"), "Container base image").splitlines()
        if line.startswith("| `")
        and not line.startswith("| `latest`")
        and not re.match(r"\| `[0-9]+\.[0-9]+\.[0-9]+-current`", line)
    ]
    assert rows
    for row in rows:
        assert re.search(r"`sha256:[0-9a-f]{64}`", row), row
        assert re.search(r"SBOM (?:and build provenance )?attestation", row), row
    # a row that names the build provenance attestation needs the command that reads it
    if any("build provenance" in row for row in rows):
        assert "--format '{{json .Provenance}}'" in base
    else:
        assert "provenance attestation" not in base


def _base_image_rows() -> dict[str, str]:
    rows = {}
    for line in section(read("COMPATIBILITY.md"), "Container base image").splitlines():
        match = re.match(r"\| `([^`]+)`", line)
        if match:
            rows[match.group(1)] = line
    return rows


def test_compatibility_lists_the_current_pointer_and_the_superseded_tags():
    rows = _base_image_rows()
    current = rows[f"{VERSION}-current"]
    assert "sha256:" not in current  # it moves: no fixed digest
    assert "security rebuild" in current
    # the current release's rebuild tags (if any yet) follow -r<N> and say what they are
    rebuilds = [tag for tag in rows if re.fullmatch(rf"{re.escape(VERSION)}-r[1-9][0-9]*", tag)]
    for tag in rebuilds:
        row = rows[tag]
        assert "superseded" in row or "security rebuild" in row, row


def test_compatibility_marks_the_retired_0_3_6_images():
    # fixed facts about 0.3.6's images, whatever the current release is
    rows = _base_image_rows()
    # every 0.3.6 image except the current one points readers to 0.3.6-current
    for tag in ("0.3.6", "0.3.6-r1", "0.3.6-r2", "0.3.6-r3"):
        assert "superseded: use `0.3.6-current`" in rows[tag], tag
    assert "same content as `0.3.6-r4`" in rows["0.3.6-r3"]


def test_compatibility_states_the_tag_scheme():
    base = " ".join(section(read("COMPATIBILITY.md"), "Container base image").split())
    assert "keeps the tag" not in base  # a rebuild gets a new tag
    for fact in (
        "`<version>` is the first image of an SDK release and never changes",
        "under a new tag `<version>-r<N>`, which never changes either",
        "`<version>-current` always names the newest checked rebuild of that SDK version",
        "`<version>-current@sha256:<digest>` to freeze one image",
        "never build on it",
    ):
        assert fact in base, fact


def test_upgrading_shows_the_handler_registration_errors():
    text = read("UPGRADING.md")
    for message in (
        "ValueError: Invalid command name",
        "TypeError: Handler for",
        "must be an async function",
    ):
        assert message in text, message
    assert "when your module is imported" in text
    assert "--upgrade-strategy eager" in text


def test_the_live_test_runs_the_readme_rabbitmq_image_with_its_digest():
    from tests.integration.test_readme_quickstart_live import README_RABBITMQ_IMAGE

    quickstart = README[README.index("## Quickstart") : README.index("### Send it a command")]
    found = README_RABBITMQ_IMAGE.search(quickstart)
    assert found, "no RabbitMQ image in the README quickstart"
    image = found.group(1)
    assert re.fullmatch(r"rabbitmq:[0-9][\w.-]*@sha256:[0-9a-f]{64}", image), image
    ci = read(".github/workflows/ci.yml")
    assert re.search(rf"^\s+image: {re.escape(image)}$", ci, re.M), image  # the image CI runs
    # A tag without a digest is still read whole; a digest that is cut short is not taken.
    assert README_RABBITMQ_IMAGE.search(" rabbitmq:4.1.8-management-alpine\n").group(1) == (
        "rabbitmq:4.1.8-management-alpine"
    )
    assert not README_RABBITMQ_IMAGE.search(" rabbitmq:4.1.8@sha256:0536ef62 ")


def test_contributing_creates_the_environment_with_python3():
    # Before a virtual environment exists, `python` is missing on many systems
    # (macOS, Debian and Ubuntu install `python3` only).
    setup = section(read("CONTRIBUTING.md"), "Development setup")
    assert "python3 -m venv .venv" in setup
    assert not re.search(r"^python -m venv", setup, re.M)


def test_contributing_commands_start_with_python3():
    """`python` is missing on many systems until an environment is active."""
    assert not re.findall(r"(?<![\w/.-])python -m venv", read("CONTRIBUTING.md"))


def test_contributing_documents_the_integration_tests():
    text = read("CONTRIBUTING.md")
    assert "pytest -m integration" in text
    assert "self-contained" not in text
    assert "don't add new type errors" not in text
    marker = tomllib.loads(read("pyproject.toml"))["tool"]["pytest"]["ini_options"]["markers"]
    [integration] = [m for m in marker if m.startswith("integration:")]
    for needed in ("LEDSAS_TEST_RABBITMQ_URL", "LEDSAS_TEST_BLOB_CONN_STRING", "Azurite"):
        assert needed in integration, needed


def test_security_policy_has_one_private_channel_and_targets():
    text = read("SECURITY.md")
    assert "Private Vulnerability Reporting" in text
    assert "on request" not in text and "PGP" not in text
    assert "90 days" in text


# --------------------------------------------------------------------------- #
# Workflows
# --------------------------------------------------------------------------- #
ALL_WORKFLOWS = sorted(p.name for p in WORKFLOWS.glob("*.yml"))


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_checkouts_do_not_keep_credentials(workflow):
    for step in steps(workflow):
        if "actions/checkout@" in step:
            assert "persist-credentials: false" in step, step


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_container_images_are_pinned_by_digest(workflow):
    text = read(f".github/workflows/{workflow}")
    images = re.findall(r"(?:image:|_IMAGE:)\s*(\S+)", text)
    images += re.findall(
        r"docker run [^\n]*?\b((?:ghcr\.io|docker\.io|mcr\.microsoft\.com)/\S+)", text
    )
    for image in images:
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), image


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_run_blocks_take_event_values_from_env(workflow):
    # ${{ ... }} expanded inside a shell script is an injection risk: pass values via env:.
    for step in steps(workflow):
        run = re.search(r"\n        run: (\|\n(?:(?: {10}.*)?\n)*|.*)", step + "\n")
        if run:
            assert "${{" not in run.group(1), step


def test_release_installs_only_hash_pinned_tools():
    for line in read(".github/workflows/release.yml").splitlines():
        if re.search(r"\bpip install\b", line) and "--require-hashes" not in line:
            # The one exception: the environment the SBOM describes (the wheel's
            # dependency closure as a user gets it).
            assert '"$WHEEL"' in line and "--report" in line, line


def test_release_checks_the_tag_and_tests_before_building():
    text = read(".github/workflows/release.yml")
    for needed in (
        "git merge-base --is-ancestor",
        "kbm_ledsas_sdk.__version__",
        "python -m pytest",
    ):
        assert needed in text, needed
    assert text.index("python -m pytest") < text.index("python -m build")


def test_pypi_check_compares_the_build_digests():
    # The publish action adds *.publish.attestation files to dist/ during the upload,
    # so the post-upload check takes the built files from the build job's digests.
    jobs = _jobs("release.yml")
    check = jobs["publish-pypi"].split("Check that PyPI holds exactly these files", 1)[1]
    assert "DIGESTS: ${{ needs.build.outputs.digests }}" in check
    assert 'base64.b64decode(os.environ["DIGESTS"])' in check
    assert 'pathlib.Path("dist")' not in check


def test_release_uploads_carry_attestations_and_contributing_says_how_to_check_them():
    # PEP 740: each file is uploaded with an attestation of this workflow's Trusted
    # Publishing identity. The action's default is on; the workflow states it, so a
    # change of default (or an edit of the step) cannot drop it unnoticed.
    jobs = _jobs("release.yml")
    for name in ("publish-pypi", "publish-testpypi"):
        publish = jobs[name].split("pypa/gh-action-pypi-publish@", 1)[1].split("\n      - ", 1)[0]
        assert re.search(r"^          attestations: true$", publish, re.M), name
        assert "password:" not in publish, name  # Trusted Publishing, no token
    assert "attestations: false" not in read(".github/workflows/release.yml")
    releases = section(read("CONTRIBUTING.md"), "Releases (maintainers)").replace("\\\n", " ")
    releases = " ".join(releases.split())
    assert (
        "pypi-attestations verify pypi --repository https://github.com/Kubyk-Health/kbm-ledsas-sdk"
        in releases
    )
    assert "https://pypi.org/integrity/kbm-ledsas-sdk/" in releases


def test_release_publish_is_checked_against_pypi():
    publish = "\n".join(s for s in steps("release.yml") if "pypi" in s.lower())
    if "skip-existing: true" in publish:
        after = publish.split("skip-existing: true", 1)[1]
        assert "pypi.org/pypi/" in after and "sha256" in after


def test_builds_are_reproducible_and_release_links_are_pinned():
    release, ci = read(".github/workflows/release.yml"), read(".github/workflows/ci.yml")
    assert "SOURCE_DATE_EPOCH" in release and "SOURCE_DATE_EPOCH" in ci
    assert "a second build" in ci and "cmp " in ci
    # The tagged commit is built as it is: no rewrite of the tree before the build.
    # (A rehearsal changes only the version, in its own step.)
    after_rehearsal = release.split("Rehearsal version", 1)[1].split("\n      - name:", 1)[1]
    assert "sed -i" not in after_rehearsal
    assert "'/blob/main/" in release  # the guard that fails on a link to main
    for step in steps("release.yml") + steps("ci.yml"):
        if "python -m build" in step:
            assert "umask 022" in step, step


def test_the_package_page_and_the_source_link_this_release():
    for rel in ("README.md", "pyproject.toml"):
        text = read(rel)
        assert "/blob/main/" not in text and "/tree/main/" not in text, rel
        links = re.findall(r"kbm-ledsas-sdk/(?:blob|tree)/([^/\s)]+)/", text)
        assert links and set(links) == {f"v{VERSION}"}, (rel, sorted(set(links)))


def test_release_sbom_has_a_root_component_and_hashes():
    release = read(".github/workflows/release.yml")
    assert "--pyproject /tmp/pyproject.toml --mc-type library" in release
    # ... whose version is the wheel's (a rehearsal's <version>.devN too).
    assert 'version = \\"${VERSION}\\"/" pyproject.toml > /tmp/pyproject.toml' in release
    assert ".github/scripts/finish_sbom.py" in release
    finish = read(".github/scripts/finish_sbom.py")
    assert "pkg:pypi/kbm-ledsas-sdk@" in finish and "file://" in finish


def test_release_tests_run_before_the_rehearsal_version():
    # The tests check that the documents name the release version, so they run on
    # the tree as committed: after the .devN rewrite they would fail every rehearsal.
    release = read(".github/workflows/release.yml")
    assert release.index("python -m pytest") < release.index("- name: Rehearsal version")


def test_testpypi_rehearsal_is_repeatable_and_main_only():
    release = read(".github/workflows/release.yml")
    assert ".dev$((" in release
    testpypi = [
        s
        for s in re.split(r"\n(?=  [a-z-]+:\n)", release)
        if s.lstrip().startswith("publish-testpypi")
    ]
    assert testpypi and "github.ref == 'refs/heads/main'" in testpypi[0]


def test_ci_blocks_on_the_typed_consumer_and_runs_the_example_tests():
    ci_steps = steps("ci.yml")
    typed = [s for s in ci_steps if "tests/typing/typed_consumer.py" in s]
    assert (
        typed
        and "continue-on-error" not in typed[0]
        and "--config-file tests/typing/mypy.ini" in typed[0]
    )
    example = [s for s in ci_steps if "examples/hello_world_service" in s]
    # -W error, as the repository's tests (a warning fails the run)
    assert example and re.search(r"run: pytest -q -W error tests/$", example[0], re.M)
    assert "pytest -q -m integration" in read(".github/workflows/ci.yml")
    assert (ROOT / "tests" / "typing" / "typed_consumer.py").is_file()


def test_dco_requires_the_authors_sign_off():
    dco = read(".github/workflows/dco.yml")
    assert 'grep -Fqx "Signed-off-by: $author" <<<"$trailers"' in dco
    # Merge commits ("Update branch") carry no authored change: not checked.
    assert 'git rev-list --no-merges "$BASE".."$HEAD"' in dco


def test_release_tag_must_be_a_v_version():
    release = read(".github/workflows/release.yml")
    assert '[[ "$TAG" =~ ^v[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in release
    assert "${TAG#v}" not in release


def _jobs(workflow: str) -> dict[str, str]:
    text = read(f".github/workflows/{workflow}")
    body = text.split("\njobs:\n", 1)[1]
    return dict(re.findall(r"^  ([a-z-]+):\n((?:^(?:    .*|\s*)\n)*)", body + "\n", re.M))


def test_publish_checks_the_build_digests_and_runs_no_unpinned_code_first():
    jobs = _jobs("release.yml")
    assert "digests: ${{ steps.build.outputs.digests }}" in jobs["build"]
    for name in ("publish-pypi", "publish-testpypi"):
        job = jobs[name]
        assert re.search(r"^    needs: build$", job, re.M), name  # not the SBOM job
        check = job.index("needs.build.outputs.digests")
        assert "sha256sum --check --strict" in job
        assert check < job.index("pypa/gh-action-pypi-publish"), name
    # The SBOM job (unpinned dependency closure) runs after the upload.
    assert "publish-pypi" in jobs["sbom"].split("needs:", 1)[1].splitlines()[0]
    assert re.search(
        r"^    needs: \[publish-pypi, publish-testpypi, sbom\]$",
        jobs["attach-release-assets"],
        re.M,
    )


def test_release_and_ci_normalise_the_sdist_before_its_digest():
    # python -m build writes the runner's account and the build time into the
    # sdist's archive headers; the digest and the upload take the normalised file.
    for workflow in ("release.yml", "ci.yml"):
        [build] = [s for s in steps(workflow) if "python -m build" in s]
        normalise = build.index("python .github/scripts/normalize_sdist.py dist/*.tar.gz")
        assert build.index("python -m build") < normalise < build.index("sha256sum"), workflow
    ci_build = [s for s in steps("ci.yml") if "python -m build" in s][0]
    assert "normalize_sdist.py dist2/*.tar.gz" in ci_build
    assert "for f in dist/*.whl dist/*.tar.gz; do" in ci_build  # both files compared


def test_release_refuses_a_commit_without_its_authors_sign_off():
    check = [s for s in steps("release.yml") if "Check the tag" in s][0]
    assert "git show -s --format='%an <%ae>' \"$GITHUB_SHA\"" in check
    assert 'grep -Fqx "Signed-off-by: $AUTHOR" <<<"$TRAILERS"' in check


def _code_lines(workflow: str) -> list[str]:
    """The workflow's lines without comment lines and trailing comments."""
    out = []
    for line in read(f".github/workflows/{workflow}").splitlines():
        if not line.lstrip().startswith("#"):
            out.append(re.sub(r"(?<=\s)#(?:\s.*)?$", "", line))
    return out


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_no_pipe_into_a_quiet_grep_under_pipefail(workflow):
    # grep -q exits at its first match; the command writing into the pipe can then die
    # of SIGPIPE and, under pipefail, fail the step although the line was found.
    if "pipefail" not in read(f".github/workflows/{workflow}"):
        return
    for line in _code_lines(workflow):
        assert not re.search(r"\|\s*e?grep\b[^|]*?\s(?:-[A-Za-z]*q[A-Za-z]*|--quiet)\b", line), line


UPGRADE_FLAG = re.compile(r"(?:^|\s)(?:-[A-Za-z]*U[A-Za-z]*|--upgrade)(?=\s|$)")
PIP_REQUIREMENT = re.compile(r"(?:^|\s)[\"']?pip(?:\[[^\]]*\])?(?!\s*==)(?=[\"'<>~!=\s]|$)")


def unpinned_pip_upgrades(text: str) -> list[str]:
    found = []
    for command in re.split(r"&&|\|\||;|\|", text):
        install = re.search(r"\bpip(?:3(?:\.[0-9]+)?)?\s+install\b", command)
        if not install or "--require-hashes" in command:
            continue
        args = command[install.end() :]
        if UPGRADE_FLAG.search(args) and PIP_REQUIREMENT.search(args):
            found.append(command.strip())
    return found


def test_unpinned_pip_upgrade_forms_are_found():
    for bad in (
        "python -m pip install --upgrade pip",
        "pip install pip -U",
        "pip3 install -qU pip",
        "python -m pip install --upgrade --user 'pip>=24'",
        'pip install -U "pip"',
    ):
        assert unpinned_pip_upgrades(bad), bad
    for ok in (
        "pip install -U pip==24.2",
        "python -m pip install --require-hashes -U -r r.txt",
        'pip install -e ".[dev]"',
        "pip install --upgrade setuptools",
        "pip list",
    ):
        assert not unpinned_pip_upgrades(ok), ok


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_no_unpinned_pip_upgrade(workflow):
    text = re.sub(r"\\\n\s*", " ", "\n".join(_code_lines(workflow)))
    for line in text.splitlines():
        assert not unpinned_pip_upgrades(line), line


def test_contributing_commit_commands_need_the_main_of_this_repository():
    text = read("CONTRIBUTING.md")
    # A clone without a local "main" made "main.." an error and the scans' "main"
    # ranges empty (0 commits scanned, exit 0).
    assert not re.search(r"(?<![/\w])main\.\.|--since-commit main\b|log-opts=\"main", text)
    blocks = [b for b in bash_blocks(text) if "$BASE..HEAD" in b]
    assert len(blocks) == 2, blocks
    for block in blocks:
        assert "BASE=origin/main" in block
        guard = block.index('if git rev-parse --verify --quiet "$BASE^{commit}"')
        assert guard < block.index("$BASE..HEAD") and "else" in block
        # A missing base fails (status 1) in a subshell: a pasted block never closes the
        # terminal, and "nothing was checked" is never a pass.
        head = block[: block.index("BASE=origin/main")]
        assert head.rstrip(" ").endswith("(\n") and block.rstrip().endswith(")"), block
        assert "exit 1" in block.split("else", 1)[1], block
    scans = section(text, "Secret scans", level=3)
    assert '--since-commit "$BASE"' in scans and '--log-opts="$BASE..HEAD"' in scans


def _dco_block() -> str:
    blocks = [b for b in bash_blocks(read("CONTRIBUTING.md")) if "rev-list --no-merges" in b]
    assert len(blocks) == 1, blocks
    return blocks[0]


def test_contributing_dco_command_compares_author_and_sign_off_as_ci_does():
    block = _dco_block()
    dco = read(".github/workflows/dco.yml")
    for line in (
        'author="$(git show -s --format=\'%an <%ae>\' "$sha")"',
        'trailers="$(git show -s --format=\'%(trailers:key=Signed-off-by)\' "$sha")"',
        'grep -Fqx "Signed-off-by: $author" <<<"$trailers"',
    ):
        assert line in block and line in dco, line


@pytest.mark.skipif(
    not shutil.which("git") or not shutil.which("bash"), reason="needs git and bash"
)
def test_contributing_dco_command_gives_the_ci_verdict(tmp_path):
    script = tmp_path / "dco.sh"
    script.write_text(_dco_block(), encoding="utf-8")
    repo = tmp_path / "repo"
    ident = {"GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.org"}
    env = {
        **os.environ,
        **ident,
        "GIT_COMMITTER_NAME": "Ada",
        "GIT_COMMITTER_EMAIL": "ada@example.org",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(script)], cwd=repo, capture_output=True, text=True, env=env, timeout=60
        )

    repo.mkdir()
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-s", "-m", "Initial")
    r = run()  # no origin/main: nothing was checked, and that is a failure
    assert r.returncode == 1 and "nothing was checked" in r.stderr, r
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("commit", "-q", "--allow-empty", "-s", "-m", "Signed off by its author")
    r = run()
    assert r.returncode == 0 and "signed off by their authors" in r.stdout, r
    git(
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "Other sign-off\n\nSigned-off-by: Bob <bob@example.org>",
    )
    r = run()  # a sign-off that is not the author's, as dco.yml refuses it
    assert r.returncode == 1 and "no Signed-off-by line for its author" in r.stderr, r


def test_contributing_names_no_commit_of_the_history():
    # The release text describes the rules, not individual commits of the history.
    text = read("CONTRIBUTING.md")
    hits = [
        word
        for word in re.findall(r"`([0-9a-f]{7,40})`", text)
        if re.search(r"[a-f]", word) and re.search(r"[0-9]", word)
    ]
    assert hits == []


def test_contributing_scan_clone_is_one_docker_can_mount():
    scans = section(read("CONTRIBUTING.md"), "Secret scans", level=3)
    assert "/tmp/" not in scans.split("```bash", 1)[1]
    assert "git clone <your clone> ~/ledsas-scan" in scans


def test_contributing_names_both_merge_methods():
    process = " ".join(section(read("CONTRIBUTING.md"), "Pull request process").split())
    assert "squash-merged" in process and "merged with a merge commit" in process
    releases = " ".join(section(read("CONTRIBUTING.md"), "Releases (maintainers)").split())
    assert "never squash-merged" in releases
    # The merge messages are written from the prepared text, never GitHub's default.
    assert (
        "writes the squash commit's message from the pull request's title and description"
        in process
    )
    assert "never GitHub's default message" in process
    assert "merge commit takes the message prepared with the release" in releases


def test_contributing_says_the_integration_tests_drive_docker():
    text = " ".join(read("CONTRIBUTING.md").split())
    assert "ledsas-quickstart-test-*" in text and "docker info" in text


def test_gitleaks_allowlist_entries_name_their_scanner():
    text = read(".gitleaks.toml")
    blocks = text.split("[[allowlists]]")[1:]
    assert any("WITHOUT --only-verified" in b for b in blocks)


def test_secret_scans_cover_the_commits():
    text = read(".github/workflows/secret-scan.yml")
    assert "git /repo" in text and "git file:///repo" in text
    assert "pull_request.base.sha" in text


# --------------------------------------------------------------------------- #
# Packaging and repository settings files
# --------------------------------------------------------------------------- #
def test_sdist_leaves_out_the_tests():
    assert re.search(r"^prune tests$", read("MANIFEST.in"), re.M)


def test_dependabot_covers_what_it_can_update():
    text = read(".github/dependabot.yml")
    entries = re.findall(r"package-ecosystem: (\S+)\n\s+directory: \"([^\"]+)\"", text)
    assert ("docker", "/examples/hello_world_service") not in entries
    assert ("docker-compose", "/examples/hello_world_service/deploy/local") in entries
    assert ("pip", "/.github") in entries
    assert ("pip", "/examples/hello_world_service") in entries


def test_gitleaks_allowlist_regexes_are_anchored():
    text = read(".gitleaks.toml")
    block = re.search(r"regexes = \[(.*?)\n\]", text, re.S).group(1)
    regexes = re.findall(r"'''(.*?)'''", block)
    assert regexes
    for rx in regexes:
        assert rx.startswith("^") and rx.endswith("$"), rx


def test_dev_toolchain_floor_skips_the_yanked_build_release():
    dev = tomllib.loads(read("pyproject.toml"))["project"]["optional-dependencies"]["dev"]
    assert "build>=1.2.1" in dev


def test_every_dev_tool_behind_a_blocking_check_is_bounded():
    from packaging.requirements import Requirement

    dev = {
        Requirement(r).name: Requirement(r).specifier
        for r in tomllib.loads(read("pyproject.toml"))["project"]["optional-dependencies"]["dev"]
    }
    # ruff, black and mypy back blocking CI checks; twine backs the metadata check.
    for tool in ("ruff", "black", "mypy", "twine"):
        assert tool in dev, tool
        assert any(spec.operator == "<" for spec in dev[tool]), (tool, str(dev[tool]))


def test_the_build_backend_pins_are_the_release_toolchain_pins():
    backend = tomllib.loads(read("pyproject.toml"))["build-system"]["requires"]
    lock_in = read(".github/release-requirements.in").splitlines()
    for pin in backend:
        assert pin in lock_in, pin
    assert [ln for ln in lock_in if re.match(r"(?:setuptools|wheel)\b", ln)] == backend


@pytest.mark.parametrize("workflow", ALL_WORKFLOWS)
def test_every_job_runs_on_a_pinned_runner_image(workflow):
    # ubuntu-latest moves to a new image on GitHub's schedule; every job names one.
    labels = re.findall(r"^\s+runs-on: (.+)$", read(f".github/workflows/{workflow}"), re.M)
    assert labels, workflow
    for label in labels:
        assert re.fullmatch(r"ubuntu-\d\d\.04", label.strip()), (workflow, label)


CI_LOCKS = {
    ".github/ci-requirements.txt": [".github/ci-requirements.in"],
    ".github/ci-aio-pika9-requirements.txt": [
        ".github/ci-requirements.in",
        ".github/ci-aio-pika9-requirements.in",
    ],
}


def lock_pins(rel: str) -> list[tuple[str, str, str, int]]:
    """(name, version, marker, number of hashes) of each pin of a hash-pinned lock."""
    from packaging.utils import canonicalize_name

    text = read(rel)
    pins = []
    for block in re.split(r"\n(?=[A-Za-z0-9])", text):
        head = re.match(r"([A-Za-z0-9_.-]+)==([^\s;\\]+)(?:\s*;\s*([^\\\n]+?))?\s*\\?\n", block)
        if head:
            name, version, marker = head.groups()
            pins.append(
                (canonicalize_name(name), version, marker or "", block.count("--hash=sha256:"))
            )
    return pins


def ci_pythons() -> list[str]:
    ci = read(".github/workflows/ci.yml")
    return json.loads(re.search(r"^\s+python-version: (\[.*\])$", ci, re.M).group(1))


@pytest.mark.parametrize("lock", sorted(CI_LOCKS))
def test_ci_lock_pins_what_the_package_and_its_dev_extra_require(lock):
    """The hash-pinned CI lock holds, for every Python of the CI matrix on Linux, a
    version inside each range of pyproject.toml (dependencies, the dev extra, the
    build backend) and of its .in files: regenerate it (the command is in its header)
    when one of them changes."""
    from packaging.markers import Marker, default_environment
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version

    pins = lock_pins(lock)
    assert pins, lock
    for name, version, _marker, hashes in pins:
        assert hashes >= 1, (lock, name)
    project = tomllib.loads(read("pyproject.toml"))
    wanted = list(project["project"]["dependencies"])
    wanted += project["project"]["optional-dependencies"]["dev"]
    wanted += project["build-system"]["requires"]
    for rel in CI_LOCKS[lock]:
        wanted += [
            ln.strip() for ln in read(rel).splitlines() if ln.strip() and not ln.startswith("#")
        ]
    pythons = ci_pythons() if lock == ".github/ci-requirements.txt" else ["3.11"]
    for python in pythons:
        env = default_environment()
        env.update(
            python_version=python,
            python_full_version=f"{python}.0",
            sys_platform="linux",
            platform_system="Linux",
            platform_machine="x86_64",
            os_name="posix",
            implementation_name="cpython",
            platform_python_implementation="CPython",
        )
        here = {
            name: Version(version)
            for name, version, marker, _ in pins
            if not marker or Marker(marker).evaluate(env)
        }
        for line in wanted:
            req = Requirement(line)
            if req.marker and not req.marker.evaluate(env):
                continue
            name = canonicalize_name(req.name)
            assert name in here, (lock, python, line)
            assert req.specifier.contains(here[name], prereleases=True), (
                lock,
                python,
                line,
                str(here[name]),
            )


def test_ci_lock_build_backend_is_the_build_system_pins():
    backend = tomllib.loads(read("pyproject.toml"))["build-system"]["requires"]
    lock_in = [ln for ln in read(".github/ci-requirements.in").splitlines() if ln[:1].isalpha()]
    assert lock_in == backend


def test_ci_installs_its_toolchain_from_the_hash_pinned_lock():
    ci = read(".github/workflows/ci.yml")
    installs = [ln.strip() for ln in _code_lines("ci.yml") if re.search(r"\bpip install\b", ln)]
    assert installs
    for line in installs:
        if "--require-hashes" in line:
            # The test jobs' lock, or the release toolchain lock (the build job).
            assert re.search(
                r'-r (?:"\$LOCK"|\.github/(?:ci|release)-requirements\.txt)$', line
            ), line
        else:
            # The package itself: no dependency and no build backend from outside the lock.
            assert line == "pip install --no-deps --no-build-isolation -e .", line
    for lock in CI_LOCKS:
        assert lock in ci, lock
    # pip check after each install: the lock holds what the installed package requires.
    for job in ("test", "integration"):
        install = _jobs("ci.yml")[job].split("- name: Install", 1)[1].split("\n      - ", 1)[0]
        assert "pip install --no-deps --no-build-isolation -e ." in install, job
        lines = [ln.strip() for ln in install.splitlines()]
        assert "pip check" in lines, job
        assert lines.index("pip check") > lines.index(
            "pip install --no-deps --no-build-isolation -e ."
        ), job


def test_contributing_names_the_pins_updated_by_hand():
    text = " ".join(read("CONTRIBUTING.md").split())
    assert "Pins that Dependabot does not update" in text
    for name in ("GITLEAKS_IMAGE", "TRUFFLEHOG_IMAGE", "RabbitMQ service image", "[build-system]"):
        assert name in text, name
    scan = read(".github/workflows/secret-scan.yml")
    for var in ("GITLEAKS_IMAGE", "TRUFFLEHOG_IMAGE"):
        pinned = re.search(rf"^  {var}: (\S+)$", scan, re.M).group(1)
        assert f"{var}={pinned}" in read("CONTRIBUTING.md"), var  # the local commands match CI


def test_contributing_build_command_runs_without_git():
    text = read("CONTRIBUTING.md")
    build = section(text, "Reproducible build", level=3)
    assert "umask 022" in build and "|| echo 315532800" in build
    assert "twine check dist/*" in build
    dev = tomllib.loads(read("pyproject.toml"))["project"]["optional-dependencies"]["dev"]
    assert any(r.startswith("twine") for r in dev)  # the dev extra installs it
    assert "python .github/scripts/normalize_sdist.py dist/*.tar.gz" in build
    assert "identical sdists once `normalize_sdist.py`" in " ".join(build.split())


def test_dependencies_name_the_security_floors_and_the_libraries_used_directly():
    deps = tomllib.loads(read("pyproject.toml"))["project"]["dependencies"]
    for needed in ("azure-core>=1.38.0,<2.0", "aiormq>=6.8.0,<8.0", "pamqp>=3.3.0,<5.0"):
        assert needed in deps, needed
    compat = section(read("COMPATIBILITY.md"), "Runtime dependencies")
    rows = dict(re.findall(r"^\| `([a-z0-9-]+)` \| `([^`]+)`", compat, re.M))
    for dep in deps:
        name, spec = re.match(r"([A-Za-z0-9_.-]+)(.*)", dep).groups()
        assert name in rows, name
        assert set(rows[name].split(",")) == set(spec.split(",")), (name, rows[name], spec)


def test_contributing_names_the_pythons_of_the_ci_matrix():
    row = re.search(
        r"^\| Unit tests on Python ([0-9., ]+), and on 3\.11 with", read("CONTRIBUTING.md"), re.M
    )
    assert row and row.group(1).split(", ") == ci_pythons(), row and row.group(1)


def test_readme_names_the_tested_pythons():
    classifiers = tomllib.loads(read("pyproject.toml"))["project"]["classifiers"]
    declared = [c.rsplit(" ", 1)[1] for c in classifiers if re.search(r"Python :: 3\.\d+$", c)]
    installation = " ".join(section(README, "Installation").split())
    assert f"Requires Python 3.11 or newer (tested on 3.11 to {declared[-1]})" in installation


def test_compatibility_names_every_python_release_as_tested_or_untested():
    """Every Python the classifiers declare has a CI cell and a row; the next one is
    "not yet tested". CI may test a Python before it is declared (a new cell goes
    green first, the classifier follows), never the other way round."""
    table = section(read("COMPATIBILITY.md"), "Python")
    classifiers = tomllib.loads(read("pyproject.toml"))["project"]["classifiers"]
    declared = [c.rsplit(" ", 1)[1] for c in classifiers if re.search(r"Python :: 3\.\d+$", c)]
    minors = sorted(int(v.split(".")[1]) for v in declared)
    assert minors == list(range(11, minors[-1] + 1)), declared  # from 3.11, no gap
    for minor in minors:
        assert re.search(rf"^\| 3\.{minor} +\| ✅ \|$", table, re.M), minor
    nxt = minors[-1] + 1
    assert re.search(rf"^\| 3\.{nxt} and newer \| Installs, not yet tested \|$", table, re.M)
    ci = ci_pythons()
    assert ci == sorted(ci, key=lambda v: int(v.split(".")[1])), ci
    assert ci[: len(minors)] == [f"3.{m}" for m in minors], (ci, declared)
    assert f"CI tests 3.11 to 3.{minors[-1]}" in " ".join(table.split())


# --------------------------------------------------------------------------- #
# Settings, upgrade notes and links (the changes a 0.3.3 user must know about)
# --------------------------------------------------------------------------- #
def _api_reference_env_rows() -> set[str]:
    text = read("docs/SDK_API_REFERENCE.md")
    env = section(text, "Environment Variables")
    return set(re.findall(r"^\| `(KBM_[A-Z0-9_]+)` \|", env, re.M))


def test_api_reference_has_a_row_for_every_setting():
    from kbm_ledsas_sdk.runtime.env_vars import ENV_VAR_REGISTRY

    rows = _api_reference_env_rows()
    missing = [spec.name for spec in ENV_VAR_REGISTRY if spec.name not in rows]
    assert missing == [], missing


def heartbeat_default() -> int:
    """The KBM_LEDSAS_HEARTBEAT default of the SDK source (the value it reads
    when the variable is unset)."""
    config = read("src/kbm_ledsas_sdk/runtime/config.py")
    m = re.search(r'_int_env\(\s*"KBM_LEDSAS_HEARTBEAT",\s*(?:"([0-9]+)"|str\((\w+)\))', config)
    assert m, "no KBM_LEDSAS_HEARTBEAT default in runtime/config.py"
    if m.group(1):
        return int(m.group(1))
    const = re.search(rf"^{m.group(2)}(?::\s*int)?\s*=\s*([0-9]+)\b", config, re.M)
    assert const, m.group(2)
    return int(const.group(1))


def test_readme_configuration_lists_the_heartbeat():
    config = section(README, "Configuration")
    row = re.search(rf"^\| `KBM_LEDSAS_HEARTBEAT` \|.*\| `{heartbeat_default()}` \|$", config, re.M)
    assert row, f"no KBM_LEDSAS_HEARTBEAT row with the SDK's default ({heartbeat_default()})"
    assert "asyncio.to_thread" in row.group(0)


def test_upgrading_tells_the_changes_that_can_break_a_deployment():
    text = " ".join(section(read("UPGRADING.md"), "Upgrading to 0.3.6").split())
    for needed in (
        "`amq.",  # reply_to naming a reserved broker exchange is refused
        "no_verify_ssl",
        "?cafile=",
        "KBM_LEDSAS_HEARTBEAT",
        f"default `{heartbeat_default()}` seconds",
        "counts toward `KBM_LEDSAS_MAX_RETRIES`",
        "invalid `?heartbeat=`",
        "asyncio.to_thread",
        "Message models and `BlobRef` are read-only",
        "BlobRef(uri=..., version_id=...)",
        "model_copy(update=",
        "ASCII digits",
    ):
        assert needed in text, needed
    assert "send_response()" not in read("UPGRADING.md")


def test_upgrade_guide_lists_the_other_changes():
    # The list lives in the upgrade guide only (COMPATIBILITY links to it).
    para = section(read("UPGRADING.md"), "Upgrading to 0.3.6")
    for change in ("`amq.…`", "no_verify_ssl", "KBM_LEDSAS_HEARTBEAT", "read-only", "ASCII digits"):
        assert change in para, change
    flat = " ".join(para.split())
    assert "`BlobRef` are read-only" in flat and "BlobRef(uri=..., version_id=...)" in flat
    assert "counts toward `KBM_LEDSAS_MAX_RETRIES`" in flat
    assert "like `BlobRef` " + "already was" not in " ".join(read("UPGRADING.md").split())


def test_readme_quickstart_runs_from_an_empty_directory():
    quickstart = section(README, "Quickstart")
    shell = "\n".join(
        m.group(1) for m in re.finditer(r"^```bash\n(.*?)^```", quickstart, re.M | re.S)
    )
    assert "examples/" not in shell  # no file of a clone is needed
    assert shell.count("docker run -d --name ledsas-quickstart-") == 2
    assert "Server startup complete" in shell  # waits until the broker has started
    assert "docker rm -f -v ledsas-quickstart-rabbitmq ledsas-quickstart-azurite" in quickstart


@pytest.mark.parametrize(
    "form", sorted((ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yml")), ids=lambda p: p.name
)
def test_issue_form_links_are_absolute(form):
    # An issue form renders at /issues/new: a relative link resolves outside the repository.
    links = re.findall(r"\]\(([^)]+)\)", form.read_text(encoding="utf-8"))
    assert [link for link in links if not link.startswith(("https://", "mailto:"))] == []


PUBLIC_TYPED_MODULES = (
    "src/kbm_ledsas_sdk/models",
    "src/kbm_ledsas_sdk/runtime/context.py",
    "src/kbm_ledsas_sdk/blob/operations.py",
    "src/kbm_ledsas_sdk/blob/direct_operations.py",
    "src/kbm_ledsas_sdk/utils/logging.py",
    "src/kbm_ledsas_sdk/app.py",
)


def test_ci_blocks_on_strict_typing_of_the_public_modules():
    typed = [s for s in steps("ci.yml") if "Type check the public modules" in s]
    assert typed and "continue-on-error" not in typed[0], typed
    step = " ".join(typed[0].split())
    assert "mypy --strict --follow-imports=silent" in step
    for module in PUBLIC_TYPED_MODULES:
        assert module in step, module
        assert (ROOT / module).exists(), module
    assert " ".join(PUBLIC_TYPED_MODULES) in read("CONTRIBUTING.md")


def test_ci_runs_the_typed_consumer_test_and_requires_mypy():
    typed = [s for s in steps("ci.yml") if "tests/test_typed_consumer.py" in s]
    assert typed and "continue-on-error" not in typed[0]
    assert 'LEDSAS_REQUIRE_MYPY: "1"' in typed[0]


def test_configuration_error_points_at_a_reachable_reference():
    from kbm_ledsas_sdk.runtime.config import SDKConfig
    from kbm_ledsas_sdk.transport._build_direct import missing_connection_settings
    from kbm_ledsas_sdk.utils.logging import redact_secrets

    problems = missing_connection_settings(SDKConfig(service_name="svc"))
    pointer = problems[-1]
    assert (
        f"https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v{VERSION}/docs/SDK_API_REFERENCE.md"
        in pointer
    )
    assert pointer.endswith("#environment-variables).")
    assert "***" not in redact_secrets(" ".join(problems))


def bash_blocks(text: str) -> list[str]:
    return re.findall(r"^```bash\n(.*?)^```", text, re.M | re.S)


def waits_for_the_stack(block: str) -> bool:
    """`docker compose ... up -d` is followed by a wait for the broker: `--wait`
    (the compose file's healthchecks) or an `until` loop."""
    for line in block.splitlines():
        if re.search(r"docker compose\b.*\bup\b.*\s-d\b", line):
            return "--wait" in line or "until " in block[block.index(line) :]
    return True


def test_upgrading_and_compatibility_state_the_old_heartbeat_as_the_library_default():
    # 0.3.3 asked for no heartbeat, and the AMQP client library sent its own
    # default (60 s) whatever the broker proposed: not "the broker's interval".
    changelog = read("CHANGELOG.md")
    assert "client library's default" in changelog
    for rel in ("UPGRADING.md", "COMPATIBILITY.md"):
        text = " ".join(read(rel).split())
        assert "broker's interval " + "applied" not in text, rel
    # stated in the upgrade guide (COMPATIBILITY only links to it)
    assert "AMQP client library's default of 60 seconds applied" in " ".join(
        read("UPGRADING.md").split()
    )


def test_upgrading_states_the_heartbeat_detection_time():
    # The client library gives up after 3 * (interval + 1) s and checks every
    # interval // 2 s: 183 to 213 s at the default 60.
    interval = heartbeat_default()
    low, high = 3 * (interval + 1), 3 * (interval + 1) + max(1, interval // 2)
    text = " ".join(section(read("UPGRADING.md"), "Upgrading to 0.3.6").split())
    assert f"{low} to {high}" in text
    assert "noticed within about " + "30 seconds" not in text


def test_upgrading_source_install_runs_the_tests_it_installs():
    blocks = [b for b in bash_blocks(read("UPGRADING.md")) if "pytest" in b]
    assert blocks
    for block in blocks:
        assert 'pip install -e ".[dev]"' in block, block
        assert 'pytest -m "not integration"' in block, block


def test_contributing_integration_block_waits_for_the_broker():
    blocks = [b for b in bash_blocks(read("CONTRIBUTING.md")) if "-m integration" in b]
    assert blocks
    for block in blocks:
        assert "docker compose" in block and waits_for_the_stack(block), block


def test_readme_local_development_waits_for_the_stack_before_the_service():
    local = section(README, "Local development")
    blocks = [b for b in bash_blocks(local) if "docker compose" in b]
    assert blocks
    for block in blocks:
        assert waits_for_the_stack(block), block
        assert block.index("docker compose") < block.index("python main.py")


def test_waits_for_the_stack_refuses_a_bare_up():
    assert not waits_for_the_stack("docker compose -f x.yml up -d\npython main.py\n")
    assert waits_for_the_stack("docker compose -f x.yml up -d --wait\npython main.py\n")


def test_contributing_documents_the_live_test_broker_variable():
    text = read("CONTRIBUTING.md")
    assert "LEDSAS_TEST_RABBITMQ_URL" in text and "HELLO_WORLD_AMQP_PORT" in text
    live = read("tests/integration/test_reply_unroutable_live.py")
    assert "LEDSAS_TEST_RABBITMQ_URL" in live
    assert "--wait" in live  # the skip message starts the stack the way that works
    # The broker address is read from the environment; 127.0.0.1:5672 only as the default.
    assert re.search(
        r'^DEFAULT_RABBITMQ_URL = "amqp://guest:guest@127\.0\.0\.1:5672/"$', live, re.M
    )
    assert re.search(r"^RABBITMQ_URL = live_rabbitmq_url\(\)$", live, re.M)
    assert not re.search(r'^RABBITMQ_(?:HOST|PORT) = ["0-9]', live, re.M)  # derived from the URL


def test_every_compose_up_in_the_documents_waits_for_the_stack():
    for path in repository_files(ROOT, "*.md") + repository_files(ROOT, "docker-compose*.yml"):
        text = path.read_text(encoding="utf-8")
        for no, line in enumerate(text.splitlines(), 1):
            if re.search(r"docker compose\b.*\bup\b.*\s-d\b", line):
                assert (
                    "--wait" in line or "until " in text
                ), f"{path.relative_to(ROOT)}:{no}: {line}"


# --------------------------------------------------------------------------- #
# The example's README (its wording is checked here, not by the example's own
# tests, so that a copy of the example can rewrite its README freely)
# --------------------------------------------------------------------------- #
EXAMPLE_README = read("examples/hello_world_service/README.md")


def test_example_readme_container_section_runs_against_the_local_stack():
    container = section(EXAMPLE_README, "Container image")
    assert "docker run" in container
    for setting in (
        "KBM_LEDSAS_ALLOW_INSECURE_AMQP",
        "KBM_LEDSAS_HEALTH_HOST=0.0.0.0",
        "--network",
    ):
        assert setting in container, setting
    assert "stop_grace_period" in container or "docker stop -t" in container


def test_example_readme_names_the_port_variables_and_the_handler_timeout():
    run = section(EXAMPLE_README, "Run it locally")
    for var in ("HELLO_WORLD_AMQP_PORT", "HELLO_WORLD_MGMT_PORT", "HELLO_WORLD_BLOB_PORT"):
        assert var in run, var
    assert "KBM_LEDSAS_HANDLER_TIMEOUT" in run


def test_example_readme_venv_command_needs_no_particular_minor_version():
    # "python3.11 -m venv" fails on a host that has only a later Python 3; the README
    # names the interpreter once (PY) and checks its version before it makes the
    # virtual environment. (Moved from the example's own tests: they never read its README.)
    assert not re.search(r"python3(?:\.1[0-9]+)? -m venv", EXAMPLE_README)
    assert re.search(r"^PY=python3 ", EXAMPLE_README, re.M)
    assert '"$PY" -m venv .venv' in EXAMPLE_README
    check = re.search(r"""^"\$PY" -c '(.+)'$""", EXAMPLE_README, re.M)
    assert check and "(3, 11)" in check.group(1), EXAMPLE_README
    for version, expect_ok in (((3, 11), True), ((3, 15), True), ((3, 10), False)):
        code = check.group(1).replace("sys.version_info", repr(version))
        try:
            exec(code, {"sys": sys})  # noqa: S102 - the README's own one-liner
            ok = True
        except SystemExit as e:
            ok = not e.code
        assert ok is expect_ok, (version, code)


def test_example_readme_docker_run_uses_the_compose_network_variable():
    # The compose file names its network from HELLO_WORLD_NETWORK; a `docker run
    # --network` in the README must name the same one. (Moved from the example's tests.)
    networks = re.findall(r"docker run [^\n]*--network (\S+)", EXAMPLE_README)
    for network in networks:
        assert network == '"${HELLO_WORLD_NETWORK:-hello-world-net}"', network


def test_the_example_tests_never_read_its_readme():
    # A copy of the example rewrites its README: its own tests must pass with any README.
    tests = read("examples/hello_world_service/tests/test_hello_world.py")
    assert "README" not in tests.replace(
        "The README\nis yours to rewrite: nothing here reads it.", ""
    )


def test_example_readme_states_what_the_base_image_ships():
    """The base image keeps setuptools, wheel and ensurepip; removing pip does not
    remove every way to install, so the README says to install at build time and
    never claims the opposite."""
    text = " ".join(EXAMPLE_README.split())
    assert "stays in the image" not in text and "may still carry" not in text
    assert "ships without" not in text and "nothing can install" not in text
    assert "The base image keeps `setuptools`, `wheel` and Python's bundled `ensurepip`" in text
    # 0.3.7: the bundle holds the image's own pip and setuptools, not old releases
    assert "the same pip and setuptools releases the image installs" in text
    assert (
        "brings back pip 24.0" not in text and "old releases with known vulnerabilities" not in text
    )
    assert "a pip of its own" in text
    assert "must not create a virtual environment or run `ensurepip`" in text
    assert "Install everything at build time" in text


@pytest.mark.parametrize("rel", ["README.md", "UPGRADING.md"])
def test_the_base_image_bundle_is_described_as_it_is_in_0_3_7(rel):
    # The 0.3.7 image's ensurepip holds the pip and setuptools it installs; a virtual
    # environment still gets a pip of its own, which the pip-removal step does not take out.
    text = " ".join(read(rel).split())
    if rel == "UPGRADING.md":
        text = text.split("## Upgrading to 0.3.6", 1)[0]
    assert "the same pip and setuptools releases the image installs" in text, rel
    if rel == "UPGRADING.md":  # the released 0.3.7 section, kept as released
        assert "pip 26.3.1 and setuptools 84.2.1" in text, rel
    else:  # the current docs: floors, never the exact release of a moving channel
        assert "pip 26.3.1 or later and setuptools 84.2.1 or later" in text, rel
        assert "pip 26.3.1 and setuptools 84.2.1" not in text, rel
    assert not re.search(
        r"whose pip and setuptools are old releases|brings back old pip", text
    ), rel
    assert re.search(r"virtual environment[^.]{0,80}its own pip|a pip of its own", text), rel


@pytest.mark.parametrize(
    "rel",
    ["README.md", "UPGRADING.md", "COMPATIBILITY.md", "THIRD_PARTY_NOTICES.txt", "CONTRIBUTING.md"],
)
def test_no_document_claims_the_base_image_lacks_build_tools(rel):
    text = " ".join(read(rel).split())
    assert not re.search(r"without `?(?:setuptools|wheel|ensurepip)", text), rel


def test_notices_name_every_packaging_tool_the_base_image_keeps():
    # The base image keeps pip's companions setuptools and wheel; a notice that lists
    # only "pip and packaging" understates what an image redistributes.
    text = " ".join(read("THIRD_PARTY_NOTICES.txt").split())
    assert "the Python packaging tools pip, setuptools, wheel and packaging" in text
    assert "tools pip and packaging" not in text


def test_example_wording_names_no_indirect_path():
    for rel in ("examples/hello_world_service/README.md", "examples/hello_world_service/main.py"):
        assert "straight to" not in read(rel), rel


def test_example_readme_makes_no_dependency_bot_promise_for_the_base_image():
    # No docker entry in this repository's dependabot.yml shows how a bot treats the
    # base image's tags: the README names the bots that read a digest-pinned FROM line
    # and tells the reader to check what theirs proposes, without a configuration to copy.
    assert "package-ecosystem: docker\n" not in EXAMPLE_README
    text = " ".join(EXAMPLE_README.split())
    assert "Check what yours proposes for this tag scheme before you rely on it" in text
    assert not re.search(
        r"(?:Renovate|Dependabot)[^.]*\b(?:proposes the next|keeps? .* up to date)", text
    )


def test_example_readme_lists_every_place_that_names_the_sdk_version():
    # Every place the example names the SDK version is listed in "Updating the SDK version".
    update = " ".join(section(EXAMPLE_README, "Updating the SDK version").split())
    pins = {
        "Dockerfile": f"kbm-ledsas-base-direct:{VERSION}-current"
        in read("examples/hello_world_service/Dockerfile"),
        "main.py": f"kbm-ledsas-sdk=={VERSION}" in read("examples/hello_world_service/main.py"),
        "Run it locally": f"kbm-ledsas-sdk=={VERSION}" in section(EXAMPLE_README, "Run it locally"),
    }
    for where, present in pins.items():
        if present:
            assert where in update, where


HEALTHCHECK_RX = re.compile(r"^HEALTHCHECK [^\n]*\\\n\s*CMD (\[.*\])$", re.M)


def test_example_healthcheck_reports_a_503_in_one_line(tmp_path):
    import json
    import subprocess
    import sys
    import textwrap
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    blocks = re.findall(r"```dockerfile\n(.*?)^\s*```", EXAMPLE_README, re.S | re.M)
    block = next(textwrap.dedent(b) for b in blocks if "HEALTHCHECK" in b)
    cmd = json.loads(HEALTHCHECK_RX.search(block).group(1))
    assert cmd[:2] == ["python", "-c"]

    class Unavailable(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the http.server API
            self.send_response(503)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Unavailable)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        code = cmd[2].replace(":8090/", f":{server.server_port}/")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert r.returncode == 1
    assert "Traceback" not in r.stderr
    assert r.stderr.strip().splitlines() == ["not ready: HTTP Error 503: Service Unavailable"]
    assert "KBM_LEDSAS_HEALTH_PORT" in block or "KBM_LEDSAS_HEALTH_PORT" in EXAMPLE_README


def test_example_env_says_the_container_setting_is_informational():
    env = read("examples/hello_world_service/.env.example")
    assert "Informational only" in env
    assert "required at startup" not in env and "Default blob container" not in env


def test_upgrading_and_compatibility_keep_no_verify_ssl_zero_apart():
    # The client library verifies the certificate when no_verify_ssl is "0" (or
    # absent), and the SDK accepts that value: only other values are refused.
    for rel in ("UPGRADING.md", "COMPATIBILITY.md"):
        assert "whatever its " + "value" not in " ".join(read(rel).split()), rel
    assert "any value except `0`" in " ".join(read("UPGRADING.md").split())


def test_the_0_3_6_behaviour_changes_are_in_the_upgrade_and_compatibility_guides():
    upgrading = " ".join(section(read("UPGRADING.md"), "Upgrading to 0.3.6").split())
    for needed in (
        "New, optional `KBM_LEDSAS_ALLOWED_CONTAINERS`",
        "`errors.ContainerNotAllowed` (`from kbm_ledsas_sdk import errors`;",
        "`download_json` and `upload_json` take only a JSON object or array",
        "`Command`, `Response` and `Status` check their envelope's `type`",
        "A consumer the broker cancels is noticed",
        "Configured secrets are masked",
        "`'**redacted**'`",
    ):
        assert needed in upgrading, needed
    compat = " ".join(read("COMPATIBILITY.md").split("**Exception in 0.3.6:**", 1)[1].split())
    assert "UPGRADING.md#upgrading-to-036-from-033" in compat  # the list is in the upgrade guide


def test_the_0_3_7_upgrade_notes_are_in_the_upgrade_and_compatibility_guides():
    upgrading = " ".join(section(read("UPGRADING.md"), "Upgrading to 0.3.7").split())
    for needed in (
        "kbm-ledsas-sdk==0.3.7",
        "`pydantic` below 2.8.2",
        "kbm-ledsas-base-direct:0.3.7-current",
        "Reason class: TransportUnavailable",
        "(/health, /ready, /livez, /readyz)",
        "Lost the connection to the AMQP broker",
        "Reconnected to the AMQP broker; consuming commands again",
        "`Configuration error: ...`",
        "`KBM_LEDSAS_DEBUG=1` keeps the traceback",
        "`cancelled_commands`",
        "above 256 KiB",
        "above 10 MiB",
        "above 256 MiB",
        "`10485760` or less",
        "`%5C`",
        "`/` as `%2F`",
        "`model_copy(update={...})`",
    ):
        assert needed in upgrading, needed
    # the quoted log texts are the source's own
    health = read("src/kbm_ledsas_sdk/health/server.py")
    assert "Health server listening on http://%s (/health, /ready, /livez, /readyz)" in health
    app = read("src/kbm_ledsas_sdk/app.py")
    assert "All active tasks ended; %d of them cancelled and " in app
    assert "reported above). Reason class: %s" in app and "type(e).__name__" in app
    assert 'logger.error(f"Configuration error: {error_text}")' in app
    direct = read("src/kbm_ledsas_sdk/transport/direct.py")
    for text in (
        "Lost the connection to the AMQP broker (%s)",
        "Reconnected to the AMQP broker; consuming commands again",
        "AMQP authentication refused by the broker at ",
    ):
        assert text in direct, text
    row = next(
        line for line in read("COMPATIBILITY.md").splitlines() if line.startswith("| **0.3.7**")
    )
    assert "UPGRADING.md#upgrading-to-037-from-036" in row
    assert re.search(r"^## Upgrading to 0\.3\.7 \(from 0\.3\.6\)$", read("UPGRADING.md"), re.M)


def test_readme_documents_the_container_allowlist():
    config = section(README, "Configuration")
    row = re.search(r"^\| `KBM_LEDSAS_ALLOWED_CONTAINERS` \|.*\|$", config, re.M)
    assert row and "ContainerNotAllowed" in row.group(0) and "no restriction" in row.group(0)
    quickstart = " ".join(section(README, "Quickstart").split())
    assert "KBM_LEDSAS_ALLOWED_CONTAINERS" in quickstart
    assert "does not authenticate callers" in quickstart


# --------------------------------------------------------------------------- #
# Test and example URLs
# --------------------------------------------------------------------------- #
_USERINFO_URL = re.compile(r"\b([a-z][a-z0-9+.-]*)://[^\s/@:'\"]+:[^\s/@'\"]+@")
_SCANNED_SUFFIXES = {".py", ".md", ".yml", ".yaml", ".toml", ".ini", ".txt", ".example", ".cfg"}


def test_no_test_or_example_writes_a_password_url_other_than_amqp():
    """Secret scanners report a URL that carries a user and a password as a
    credential. Tests and examples build such URLs from parts; only an
    ``amqp://`` URL with the broker's local default user stays literal."""
    hits = []
    for base in ("tests", "examples"):
        for path in repository_files(ROOT / base):
            if path.suffix not in _SCANNED_SUFFIXES and not path.name.startswith(".env"):
                continue
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), 1):
                for match in _USERINFO_URL.finditer(line):
                    if match.group(1) not in ("amqp", "amqps"):
                        hits.append(f"{path.relative_to(ROOT)}:{number}: {match.group(0)}")
    assert hits == []


def test_repository_scans_skip_virtual_environments(tmp_path):
    example = tmp_path / "examples" / "hello_world_service"
    (example / ".venv" / "lib").mkdir(parents=True)
    url = "https://" + ":".join(("u", "p")) + "@h/"  # built from parts (secret scanners)
    (example / ".venv" / "lib" / "dep.py").write_text(f"URL = {url!r}\n")
    (example / "main.py").write_text("print()\n")
    found = repository_files(tmp_path / "examples", root=tmp_path)
    assert found == [example / "main.py"]


def test_the_release_notes_name_the_numeric_example_user():
    """The example ends with ``USER 1000:1000``; the upgrade guide and the
    changelog say why (``runAsNonRoot`` without ``runAsUser``)."""
    upgrading = " ".join(section(read("UPGRADING.md"), "Upgrading to 0.3.6").split())
    assert "End your `Dockerfile` with the numeric `USER 1000:1000`" in upgrading
    assert "`runAsNonRoot: true` and no `runAsUser`" in upgrading
    entry = " ".join(read("CHANGELOG.md").split("## [0.3.6]", 1)[1].split("\n## [", 1)[0].split())
    assert "ends with the numeric `USER 1000:1000`" in entry
    assert "`runAsNonRoot: true` and no `runAsUser` is admitted" in entry


# --------------------------------------------------------------------------- #
# Texts and names the documents quote are the package's own
# --------------------------------------------------------------------------- #
def _logged_text(source: str, prefix: str) -> str:
    """The concatenated string literal of the call in ``source`` whose text
    starts with ``prefix`` (up to its first ``%s``)."""
    import ast

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith(prefix):
                return node.value
    raise AssertionError(f"no string starting with {prefix!r}")


def test_upgrading_quotes_the_consumer_cancel_records_of_the_source():
    source = read("src/kbm_ledsas_sdk/transport/direct.py")
    error = _logged_text(source, "The AMQP broker cancelled the command consumer")
    info = _logged_text(source, "Consuming commands from")
    upgrading = " ".join(read("UPGRADING.md").split())
    quoted_error = error.split("%s", 1)[0] + "<queue> ..."
    quoted_info = info.replace("%s", "<queue>")
    assert f"one ERROR (`{quoted_error}`)" in upgrading, quoted_error
    assert f"one INFO `{quoted_info}`" in upgrading, quoted_info


_DOTTED = re.compile(r"\bkbm_ledsas_sdk(?:\.[A-Za-z_][A-Za-z0-9_]*)+")


def resolves_as_written(dotted: str) -> bool:
    """True when ``dotted`` names a module, or an attribute of the module its
    longest importable prefix names (``kbm_ledsas_sdk.errors.X`` passes only
    when ``kbm_ledsas_sdk.errors`` is a module)."""
    import importlib

    parts = dotted.split(".")
    for cut in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:cut]))
        except ImportError:
            continue
        rest = parts[cut:]
        if len(rest) > 1:
            return False  # a dotted path through a non-module
        return not rest or hasattr(obj, rest[0])
    return False


@pytest.mark.parametrize("rel", ["README.md", "UPGRADING.md", "COMPATIBILITY.md"])
def test_every_dotted_package_name_in_the_guides_resolves(rel):
    text = read(rel)
    names = set(_DOTTED.findall(text))
    # a logger name is no import path
    names -= set(re.findall(r"\blogger name\s+`(kbm_ledsas_sdk\.[\w.]+)`", text))
    assert [n for n in sorted(names) if not resolves_as_written(n)] == []


def test_resolves_as_written_refuses_a_path_through_an_attribute():
    assert resolves_as_written("kbm_ledsas_sdk.models.errors.ContainerNotAllowed")
    assert resolves_as_written("kbm_ledsas_sdk.json_log_formatter")
    assert not resolves_as_written("kbm_ledsas_sdk.models.BlobRef.from_uri")
    assert not resolves_as_written("kbm_ledsas_sdk.no_such_name")


def test_upgrading_quotes_the_registration_errors_of_the_package():
    from kbm_ledsas_sdk import ServiceApp

    handlers = section(read("UPGRADING.md"), "Handlers", level=3)
    block = re.search(r"```text\n(.*?)```", handlers, re.S).group(1)
    quoted = [line.strip() for line in block.splitlines() if line.strip()]

    async def one(ctx):
        return None

    def not_async(ctx, payload):
        return None

    raised = []
    for name, version, handler in (
        ("Process-CSV", "1.0", one),
        ("ProcessCSV", "1", one),
        ("ProcessCSV", "1.0", not_async),
        ("ProcessCSV", "1.0", one),
    ):
        with pytest.raises((TypeError, ValueError)) as info:
            ServiceApp(service_name="svc").handler(name, version=version)(handler)
        raised.append(info.value)
    assert len(quoted) == len(raised)
    for line, actual in zip(quoted, raised, strict=True):
        # the section is a release's history: the class it quotes stays a base of what is raised
        class_name, expected = line.removesuffix("...").rstrip().split(": ", 1)
        assert class_name in {c.__name__ for c in type(actual).__mro__}, (line, type(actual))
        assert str(actual).startswith(expected), (line, actual)


def test_upgrading_tells_how_a_handler_that_assigns_a_model_field_ends():
    text = " ".join(read("UPGRADING.md").split())
    assert "in a handler the command is then replied `Permanent` (not retried)" in text
    assert "naming `model_copy(update=...)`" in text


def test_upgrading_names_what_is_masked_and_what_is_not():
    text = " ".join(read("UPGRADING.md").split())
    for needed in ("error messages", "`user_message`", "status `stage` / `note`"):
        assert needed in text, needed
    assert "a handler's result is sent as returned" in text
    assert "wherever they appear" not in text and "reply texts" not in text
    # Only the SDK's own records and the client library's are masked, and a
    # configured value only from 6 characters on.
    assert "each when it is 6 characters or longer, in the SDK's own log records" in text
    assert "Records of your own loggers are not masked" in text
    assert "never in `user_message`, `stage` or `note`" in text
    assert "in log records and in the texts" not in text


def test_waits_cover_a_storage_outage():
    callers = " ".join(section(read("UPGRADING.md"), "Callers", level=3).split())
    assert "Unreachable storage adds about 8 to 10 seconds per attempt" in callers
    assert "Wait at least 60 seconds" in callers
    # a sender's expiration is not reset by a retry
    assert "A per-message AMQP `expiration` is not reset when a command is retried" in callers
    assert "\nWAIT = 60\n" in section(README, "Quickstart")
    send = section(section(README, "Quickstart"), "Send it a command", level=3)
    assert "are the broker and storage reachable?" in send
    assert "(is my_service.py running?)" not in send


# --------------------------------------------------------------------------- #
# The README quickstart and container section run as written
# --------------------------------------------------------------------------- #
def test_readme_rabbitmq_wait_is_bounded_and_stops_on_a_dead_container():
    shell = bash_blocks(section(README, "Quickstart"))[0]
    assert not re.search(r"^\s*until ", shell, re.M)  # an unbounded wait
    loop = re.search(r"^for i in \$\(seq ([0-9]+)\); do\n(.*?)^done$", shell, re.M | re.S)
    assert loop, shell
    assert int(loop.group(1)) * 2 <= 300
    assert "{{.State.Running}}" in loop.group(2) and "|| break" in loop.group(2)


def test_readme_dockerfile_copies_only_files_the_quickstart_names():
    container = section(README, "Container base image")
    dockerfile = re.search(r"```dockerfile\n(.*?)```", container, re.S).group(1)
    named = " ".join(section(README, "Quickstart").split()) + " " + " ".join(container.split())
    sources = [
        src
        for line in dockerfile.splitlines()
        if line.startswith("COPY ")
        for src in line.split()[1:-1]
    ]
    assert sources and "my_service.py" in sources
    for src in sources:
        assert f"`{src}`" in named, src
    assert 'CMD ["python", "my_service.py"]' in dockerfile


def test_readme_quickstart_logs_in_the_configured_format():
    service = re.search(r"^```python\n(.*?)^```", section(README, "Quickstart"), re.M | re.S).group(
        1
    )
    assert "KBM_LEDSAS_LOG_FORMAT" in service and '== "text"' in service
    assert "json_log_formatter()" in service


def test_container_guidance_names_the_memory_setting_and_a_restart_policy():
    container = " ".join(section(README, "Container base image").split())
    example = " ".join(section(EXAMPLE_README, "Container image").split())
    for text in (container, example):
        assert "KBM_LEDSAS_MAX_PAYLOAD_BYTES" in text
        assert "restart policy" in text and "--restart on-failure" in text
        assert "exits with code 1" in text
    env = read("examples/hello_world_service/.env.example")
    assert re.search(r"^KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576$", env, re.M)


# --------------------------------------------------------------------------- #
# Contributor flow, workflows and pins
# --------------------------------------------------------------------------- #
# Words for a process outside this repository ("mono" + "repo": the scans of
# this file's own text must not find the word either).
_INTERNAL_PROCESS = re.compile(
    r"\b(?:sync(?:ed|ing)?|mirror(?:ed)?|upstream|" + "mono" + r"repo)\b", re.I
)


def test_contributor_files_describe_only_processes_of_this_repository():
    files = [ROOT / "CONTRIBUTING.md", *repository_files(ROOT / ".github")]
    hits = [
        f"{path.relative_to(ROOT)}:{no}: {line.strip()}"
        for path in files
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _INTERNAL_PROCESS.search(line)
    ]
    assert hits == []


def test_contributing_names_the_release_link_step():
    releases = " ".join(section(read("CONTRIBUTING.md"), "Releases (maintainers)").split())
    assert "Change every `blob/v<previous>/` and `tree/v<previous>/` link" in releases
    release = read(".github/workflows/release.yml")
    assert 'grep -v "/v${VERSION}/$"' in release  # a link to another tag fails


def test_every_variable_the_integration_tests_read_is_documented():
    contributing = read("CONTRIBUTING.md")
    names = set()
    for path in repository_files(ROOT / "tests" / "integration", "*.py"):
        names |= set(
            re.findall(
                r"""environ(?:\.get\(|\[)\s*["']([A-Z][A-Z0-9_]+)["']""",
                path.read_text(encoding="utf-8"),
            )
        )
    names -= {"KBM_LEDSAS_RABBITMQ_URL", "KBM_LEDSAS_BLOB_CONN_STRING", "KBM_LEDSAS_TENANT"}
    assert {"LEDSAS_TEST_RABBITMQ_URL", "LEDSAS_TEST_BLOB_CONN_STRING"} <= names
    assert [n for n in sorted(names) if n not in contributing] == []


def test_ci_runs_the_integration_tests_with_azurite_and_no_skip():
    jobs = _jobs("ci.yml")
    integration = jobs["integration"]
    assert "AZURITE_IMAGE: mcr.microsoft.com/azure-storage/azurite:" in integration
    assert '"$AZURITE_IMAGE"' in integration and "--skipApiVersionCheck" in integration
    assert "skipped' integration.out" in integration and "exit 1" in integration


def test_ci_unit_tests_fail_on_a_warning_and_cover_aio_pika_9():
    unit = [s for s in steps("ci.yml") if '-m "not integration"' in s]
    assert unit and all("-W error" in s for s in unit), unit
    test_job = _jobs("ci.yml")["test"]
    assert 'aio-pika: "9"' in test_job and ".github/ci-aio-pika9-requirements.txt" in test_job
    assert "aio-pika>=9.4.0,<10" in read(".github/ci-aio-pika9-requirements.in").splitlines()
    pinned = {n: v for n, v, _, _ in lock_pins(".github/ci-aio-pika9-requirements.txt")}
    assert pinned["aio-pika"].startswith("9."), pinned["aio-pika"]


def test_every_tool_table_in_pyproject_is_a_tool_the_repository_installs():
    data = tomllib.loads(read("pyproject.toml"))
    installed = {
        re.match(r"[A-Za-z0-9_.-]+", r).group(0).lower()
        for r in data["project"]["optional-dependencies"]["dev"] + data["build-system"]["requires"]
    }
    for tool in data["tool"]:
        assert tool.lower() in installed, tool


def _image(ref: str) -> str:
    return ref.split("@", 1)[0]


def test_the_quickstart_images_are_the_compose_and_ci_images():
    compose = read("examples/hello_world_service/deploy/local/docker-compose.yml")
    compose_images = set(re.findall(r"^\s+image: (\S+)$", compose, re.M))
    quickstart = "\n".join(bash_blocks(section(README, "Quickstart")))
    assert len(compose_images) == 2
    # the same tag and digest in the quickstart and the example's compose file
    readme_refs = set(
        re.findall(
            r"((?:mcr\.microsoft\.com/\S+|rabbitmq):[0-9][\w.-]*@sha256:[0-9a-f]{64})", quickstart
        )
    )
    assert readme_refs == compose_images, (readme_refs, compose_images)


def test_the_ci_images_are_the_compose_images():
    compose = read("examples/hello_world_service/deploy/local/docker-compose.yml")
    compose_images = set(re.findall(r"^\s+image: (\S+)$", compose, re.M))
    ci = read(".github/workflows/ci.yml")
    ci_images = set(re.findall(r"(?:image:|AZURITE_IMAGE:)\s*(\S+)", ci))
    assert ci_images == compose_images, (ci_images, compose_images)


def test_requirements_headers_name_the_workflows_that_install_them():
    workflows = {p.name: p.read_text(encoding="utf-8") for p in WORKFLOWS.glob("*.yml")}
    for req in sorted((ROOT / ".github").glob("*-requirements.txt")):
        header = " ".join(
            ln.lstrip("# ")
            for ln in req.read_text(encoding="utf-8").splitlines()
            if ln.startswith("#")
        )
        users = {name for name, text in workflows.items() if f".github/{req.name}" in text}
        named = set(re.findall(r"\.github/workflows/([a-z-]+\.yml)", header))
        if "CI build job" in header:
            named.add("ci.yml")
        assert users and named == users, (req.name, named, users)


def test_upgrading_and_the_changelog_name_the_security_floors_of_pyproject():
    deps = tomllib.loads(read("pyproject.toml"))["project"]["dependencies"]
    raw = read("pyproject.toml")
    floors = {
        re.match(r"[a-z-]+", d).group(0)
        for d in deps
        if re.search(rf'Security floor[^\n]*\n(?:\s*#[^\n]*\n)*\s*"{re.escape(d)}"', raw)
    }
    assert floors == {"azure-core", "aiohttp", "cryptography"}, floors
    checklist = section(read("UPGRADING.md"), "Checklist", level=3).split("\n2.", 1)[0]
    for name in floors:
        assert f"`{name}` below" in checklist, name


# --------------------------------------------------------------------------- #
# 0.3.7 documents: images pinned, log time zone, memory limit, backslash
# wording, [dev] floors
# --------------------------------------------------------------------------- #
DOCUMENTS = ["README.md", "UPGRADING.md", "COMPATIBILITY.md", "docs/SDK_API_REFERENCE.md"] + [
    str(p.relative_to(ROOT))
    for p in repository_files(ROOT / "examples" / "hello_world_service")
    if p.suffix in (".md", ".yml", ".yaml") or p.name == "Dockerfile"
]
THIRD_PARTY_IMAGE = re.compile(
    r"(?<![\w./@-])((?:docker\.io/|mcr\.microsoft\.com/|ghcr\.io/|quay\.io/)?"
    r"(?:library/)?(?:rabbitmq|azure-storage/azurite|python|alpine|redis|postgres)"
    r":[A-Za-z0-9._-]+(?:@sha256:[0-9a-f]+)?)"
)


@pytest.mark.parametrize("rel", DOCUMENTS)
def test_documented_third_party_images_are_pinned_by_tag_and_digest(rel):
    # A moving tag gives each machine (and each day) another image. The LEDSAS base
    # image follows its own tag scheme (COMPATIBILITY.md).
    found = THIRD_PARTY_IMAGE.findall(read(rel))
    for image in found:
        if image.startswith("python:3.11") and "@" not in image and rel.endswith(".md"):
            continue  # prose naming the base image's upstream (`python:3.11-alpine`)
        assert re.search(r":[0-9]+\.[0-9]+(?:\.[0-9]+)?[^@]*@sha256:[0-9a-f]{64}$", image), (
            rel,
            image,
        )


def test_the_digest_check_catches_a_moving_tag():
    assert THIRD_PARTY_IMAGE.findall("docker run -d rabbitmq:4.1-management-alpine") == [
        "rabbitmq:4.1-management-alpine"
    ]
    assert not re.search(r"@sha256:[0-9a-f]{64}$", "rabbitmq:4.1-management-alpine")


def test_readme_quickstart_text_logs_are_in_utc_and_limit_the_command_size():
    quickstart = section(README, "Quickstart")
    service = re.search(r"^```python\n(.*?)^```", quickstart, re.M | re.S).group(1)
    assert "converter = time.gmtime" in service
    assert '"%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s: %(message)s"' in service
    assert '"%Y-%m-%dT%H:%M:%S"' in service
    assert 'Formatter("%(asctime)s %(levelname)s' not in service  # local time, no zone
    shell = "\n".join(re.findall(r"^```bash\n(.*?)^```", quickstart, re.M | re.S))
    assert re.search(r"^export KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576$", shell, re.M)


def test_readme_quickstart_text_formatter_writes_utc():
    import logging
    import time

    quickstart = section(README, "Quickstart")
    service = re.search(r"^```python\n(.*?)^```", quickstart, re.M | re.S).group(1)
    block = service[service.index("handler = logging.StreamHandler()") :]
    block = block[: block.index("logging.basicConfig")]
    lines = block.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("if ")) + 1
    end = next(i for i, line in enumerate(lines) if line.startswith("else:"))
    scope: dict = {"logging": logging, "time": time, "handler": logging.NullHandler()}
    exec(textwrap.dedent("\n".join(lines[start:end])), scope)  # noqa: S102 - the README's own lines
    formatter = scope["text"]
    record = logging.LogRecord("svc", logging.INFO, __file__, 1, "hello", None, None)
    record.created, record.msecs = 0.0, 0.0
    assert formatter.format(record) == "1970-01-01T00:00:00.000Z INFO svc: hello"


def test_a_backslash_in_the_broker_url_is_not_said_to_be_refused_only_later():
    # 0.3.7: refused at start when the installed client library refuses such a URL (the one the
    # release resolves does), else one WARNING per process; never "the URL still works".
    upgrading = read("UPGRADING.md").split("\n## Upgrading to 0.3.7", 1)[1].split("\n## ", 1)[0]
    future = upgrading.split("### WARNINGs for values a future release refuses", 1)[1].split(
        "\n### ", 1
    )[0]
    assert "backslash" not in future  # not listed as a value that still works
    changelog = read("CHANGELOG.md").split("\n## [0.3.7]", 1)[1].split("\n## [", 1)[0]
    for rel, text in (("UPGRADING.md", upgrading), ("CHANGELOG.md", changelog)):
        bullets = [b for b in re.split(r"(?m)^- ", text) if "backslash in the broker URL" in b]
        assert bullets, rel
        for bullet in bullets:
            flat = " ".join(bullet.split())
            assert "the URL is still used" not in flat, (rel, flat)
            assert "gets one WARNING that names the fix" not in flat, (rel, flat)
            assert "library refuses such a URL" in flat and "%5C" in flat, (rel, flat)
            assert "contains an unencoded backslash" in flat, (rel, flat)


def test_readme_send_command_prints_reply_texts_escaped():
    send = section(section(README, "Quickstart"), "Send it a command", level=3)
    code = re.search(r"^```python\n(.*?)^```", send, re.M | re.S).group(1)
    assert (
        "sys.exit(f\"error: {printable(fields['code'])}: {printable(fields['message'])}\")" in code
    )
    assert 'print(printable(reply["payload"]))' in code
    # no reply field reaches the terminal unescaped
    for m in re.finditer(
        r"\{([^{}]*\b(?:error|failure|fields|reply|payload)(?:\.get\(|\[)[^{}]*)\}", code
    ):
        assert m.group(1).startswith("printable("), m.group(0)
    start = code.index("def printable(")
    scope: dict = {}
    exec(code[start : code.index("\n\n\n", start)], scope)  # noqa: S102 - the README's own function
    assert scope["printable"]("\x1b[2J\x1b]0;x\x07ok\x9b") == "\\x1b[2J\\x1b]0;x\\x07ok\\x9b"


def test_the_release_notes_name_the_dev_extra_floors():
    dev = tomllib.loads(read("pyproject.toml"))["project"]["optional-dependencies"]["dev"]
    entry = read("CHANGELOG.md").split(f"\n## [{VERSION}]", 1)[1].split("\n## [", 1)[0]
    for name in ("pytest", "pytest-asyncio"):
        [floor] = [d for d in dev if re.fullmatch(rf"{re.escape(name)}>=[0-9.]+", d)]
        assert f"`{floor}`" in entry, floor


# --------------------------------------------------------------------------- #
# Workflow timeouts, the example's tests, the live Docker test's container names
# --------------------------------------------------------------------------- #
def _workflow_jobs(text: str) -> dict[str, str]:
    """{job id: its block} of a workflow's top-level ``jobs:`` mapping."""
    body = re.search(r"^jobs:\n(.*?)(?=^\S|\Z)", text, re.M | re.S).group(1)
    parts = re.split(r"^  ([A-Za-z0-9_-]+):[ \t]*\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_every_workflow_job_has_a_timeout():
    # A hung step (a broker that never answers, a stuck download) must not hold a runner
    # for GitHub's 6-hour default.
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert len(workflows) >= 6
    for path in workflows:
        jobs = _workflow_jobs(path.read_text(encoding="utf-8"))
        assert jobs, path.name
        for job, block in jobs.items():
            m = re.search(r"^    timeout-minutes: ([0-9]+)\s*$", block, re.M)
            assert m and 0 < int(m.group(1)) <= 60, (path.name, job)


def test_the_example_tests_have_no_two_identical_tests():
    import ast

    source = read("examples/hello_world_service/tests/test_hello_world.py")
    bodies: dict[str, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            body = ast.dump(ast.Module(body=node.body, type_ignores=[]))
            assert body not in bodies, (node.name, bodies.get(body))
            bodies[body] = node.name


def test_the_live_docker_test_takes_its_container_prefix_from_the_environment():
    # A runner whose container names must start with its own prefix sets one variable
    # instead of deselecting the test.
    live = read("tests/integration/test_readme_quickstart_live.py")
    assert (
        'CONTAINER_PREFIX = os.environ.get("LEDSAS_TEST_CONTAINER_PREFIX") or '
        '"ledsas-quickstart-test"'
    ) in live
    assert 'name = f"{CONTAINER_PREFIX}-{uuid.uuid4().hex[:8]}"' in live
    assert "ledsas-quickstart-test-{" not in live
    text = " ".join(read("CONTRIBUTING.md").split())
    assert (
        "set `LEDSAS_TEST_CONTAINER_PREFIX`" in text and "the names are then `<prefix>-*`" in text
    )


def test_both_dockerfiles_expose_the_health_port():
    """The README's and the example's Dockerfile record the health server's default port with
    EXPOSE, and say that it does not publish the port by itself (`-p` does, and so does `-P`)
    and that the default bind address keeps it unreachable from outside the container."""
    readme = section(read("README.md"), "Container base image")
    readme_dockerfile = re.search(r"^```dockerfile\n(.*?)^```", readme, re.M | re.S).group(1)
    example = read("examples/hello_world_service/Dockerfile")
    default_port = re.search(
        r"^\| `KBM_LEDSAS_HEALTH_PORT` \|[^|]*\| `(\d+)` \|$", read("README.md"), re.M
    )
    assert default_port and default_port.group(1) == "8090"
    for text in (readme_dockerfile, example):
        lines = [line for line in text.splitlines() if line and not line.startswith("#")]
        assert "EXPOSE 8090" in lines
        assert lines.index("EXPOSE 8090") == len(lines) - 2  # just before CMD, after USER
        assert lines[-1].startswith("CMD ")
        flat = " ".join(line.lstrip("# ") for line in text.splitlines())
        # EXPOSE alone publishes nothing, but `docker run -P` does: say both, and the bind address
        assert "does not publish it by itself" in flat
        assert "-p 8090:8090` publishes it, and so does `" in flat and "-P`" in flat
        assert "KBM_LEDSAS_HEALTH_HOST is the default 127.0.0.1" in flat and "0.0.0.0" in flat
        assert "publishes nothing" not in flat


def test_the_readme_sender_comment_says_where_the_greeting_is():
    local = section(read("README.md"), "Local development")
    line = next(line for line in local.splitlines() if "scripts/send_hello.py Ada" in line)
    assert line.endswith('# ends with "greeting: hello Ada"')
    sender = read("examples/hello_world_service/scripts/send_hello.py")
    assert 'print("=== Response ===")' in sender or "=== Response ===" in sender


def test_contributing_lists_the_checks_a_release_pull_request_adds():
    releases = section(read("CONTRIBUTING.md"), "Releases (maintainers)")
    assert "three checks that no pull-request workflow runs" in releases
    assert "`actionlint .github/workflows/*.yml`" in releases
    assert "pip install dist/*.whl" in releases and "import kbm_ledsas_sdk" in releases
    assert "`Generate SBOM` job of `.github/workflows/release.yml`" in releases
    release_yml = read(".github/workflows/release.yml")
    assert "name: Generate SBOM" in release_yml
    assert ".github/scripts/finish_sbom.py" in release_yml
    for workflow in ("ci.yml", "dco.yml", "secret-scan.yml", "codeql.yml"):
        assert "actionlint" not in read(f".github/workflows/{workflow}")


def test_upgrading_says_the_thread_warning_counts_every_default_executor_thread():
    flat = " ".join(read("UPGRADING.md").split())
    assert "when a handler times out while threads of the default executor still run" in flat
    assert (
        "started with `asyncio.to_thread` or `loop.run_in_executor` by this command or by another one"
        in flat
    )
    assert "times out while threads it started" not in flat


def test_the_payload_setting_action_does_not_suggest_leaving_it_unset():
    for rel in ("UPGRADING.md", "CHANGELOG.md"):
        flat = " ".join(read(rel).split())
        entry = flat.split("`KBM_LEDSAS_MAX_PAYLOAD_BYTES` above 10 MiB, or `0`", 1)[1]
        action = entry.split("**Action:**", 1)[1].split(" - ", 1)[0]
        assert "set it to `10485760` or less, and send large data in a blob." in action, rel
        assert "leave it unset" not in action, rel


def test_upgrading_names_the_heartbeat_warning_and_the_refused_url_case():
    flat = " ".join(read("UPGRADING.md").split())
    assert "one WARNING at start when AMQP heartbeats are off (`KBM_LEDSAS_HEARTBEAT=0`" in flat
    assert "the setting works as before" in flat
    assert (
        "A broker URL the start refuses (for example an unencoded backslash in the user name) gets only "
        "that refusal: no short-password WARNING before it."
    ) in flat


def test_the_pull_request_checklist_names_every_blocking_check():
    # CONTRIBUTING's "Pull request checks" table lists the integration tests and the secret
    # scans as blocking; the template's checklist and "Pull request process" name them too.
    template = " ".join(read(".github/PULL_REQUEST_TEMPLATE.md").split())
    process = " ".join(section(read("CONTRIBUTING.md"), "Pull request process").split())
    for text in (template, process):
        assert "the integration tests" in text and "none skipped" in text, text
        assert "the secret scans" in text, text
    table = section(read("CONTRIBUTING.md"), "Pull request checks")
    assert "Integration tests against RabbitMQ and Azurite, none skipped" in table
    assert "Secret scans of the tree and the PR's commits" in table


@pytest.mark.parametrize("workflow", ["release.yml", "ci.yml"])
def test_the_release_and_ci_jobs_run_on_a_pinned_runner(workflow):
    # The release builds and publishes on a named runner image, and CI checks on the same one.
    jobs = _workflow_jobs(read(f".github/workflows/{workflow}"))
    assert jobs
    for job, block in jobs.items():
        assert re.search(r"^    runs-on: ubuntu-24\.04\s*$", block, re.M), (workflow, job)
        assert "ubuntu-latest" not in block, (workflow, job)


def test_the_argument_type_rule_names_the_calls_it_covers():
    from kbm_ledsas_sdk import errors
    from kbm_ledsas_sdk.models import BlobRef

    for rel in ("CHANGELOG.md", "UPGRADING.md"):
        flat = " ".join(read(rel).split())
        assert "`errors.ArgumentTypeError` everywhere" not in flat, rel
        assert "Every wrong-typed argument raises" not in flat, rel
        assert (
            "the models keep pydantic's error: `BlobRef.from_uri` given something other than a "
            "string raises a pydantic `ValidationError` (a `ValueError`)"
        ) in flat, rel
    with pytest.raises(ValueError) as raised:
        BlobRef.from_uri(123)  # type: ignore[arg-type]
    assert not isinstance(raised.value, TypeError)
    assert issubclass(errors.ArgumentTypeError, TypeError)


def test_upgrading_names_the_header_nesting_and_undecodable_value_records():
    flat = " ".join(read("UPGRADING.md").split())
    assert (
        "`AMQP message header headers[<name>] is nested more than 64 levels deep. The command is processed; "
        "a future release dead-letters such a message. Nest header values at most 64 levels deep.`"
    ) in flat
    assert (
        "`AMQP message header headers[<name>] is nested too deeply to decode; dead-lettering`"
        in flat
    )
    assert "`AMQP message property timestamp cannot be decoded; dead-lettering`" in flat
    reference = " ".join(read("docs/SDK_API_REFERENCE.md").split())
    assert "**AMQP headers nest at most 64 levels deep.**" in reference
    assert "**AMQP values that cannot be decoded are dead-lettered too.**" in reference


def _ceiling_claimed_for_earlier_releases(text: str) -> list[str]:
    """The sentences that give 333 / 499 and name 0.3.6 or earlier releases (in any case)."""
    return [
        sentence
        for sentence in re.split(r"(?<=[.;])\s", text)
        if ("333" in sentence or "499 levels" in sentence or "499 of arrays" in sentence)
        and ("0.3.6" in sentence or "earlier release" in sentence.lower())
    ]


def test_the_earlier_release_check_ignores_case():
    claim = "Earlier releases decoded at most 333 levels of tables."
    assert _ceiling_claimed_for_earlier_releases(claim)
    arrays = "Earlier releases decoded at most 499 levels of arrays."
    assert _ceiling_claimed_for_earlier_releases(arrays)
    assert _ceiling_claimed_for_earlier_releases("Up to 499 of arrays decoded in earlier releases.")
    assert not _ceiling_claimed_for_earlier_releases(
        "This SDK decodes 333 levels. Earlier releases did not."
    )


def test_header_nesting_ceiling_is_this_sdks_not_an_exact_one_for_earlier_releases():
    changelog = " ".join(read("CHANGELOG.md").split("## [0.3.6]", 1)[0].split())
    for name, text in (
        ("UPGRADING.md", " ".join(read("UPGRADING.md").split())),
        ("docs/SDK_API_REFERENCE.md", " ".join(read("docs/SDK_API_REFERENCE.md").split())),
        ("CHANGELOG.md", changelog),
    ):
        assert (
            "a chain of tables only, or 499 levels when it is a chain of arrays only" in text
        ), name
        assert "a mix of tables and arrays is at or between the two" in text, name
        assert _ceiling_claimed_for_earlier_releases(text) == [], name


def test_header_nesting_warning_and_error_records_as_documented():
    upgrading = " ".join(read("UPGRADING.md").split())
    assert (
        "the header does not stop the message, which goes on to the usual checks, with one WARNING"
        in upgrading
    )
    assert (
        "The WARNING comes once per message in each service process: a retry or another delivery "
        "with the same message id and body (the body compared by its length and first 256 bytes) "
        "is not warned about again while it is among the 10,000 such messages the process saw "
        "most recently."
    ) in upgrading
    assert "a message with both gets one ERROR holding both texts" in upgrading
    assert "(the not-UTF-8 record stays a WARNING, as in 0.3.6)" in upgrading
    assert "an alert on ERROR records sees them." not in upgrading
    reference = " ".join(read("docs/SDK_API_REFERENCE.md").split())
    escapes = (
        "with control characters and the soft hyphen written as `\\xNN` escapes, each byte that "
        "is not UTF-8 as a `\\xNN` escape of that byte, zero-width, invisible, direction, "
        "annotation and line or paragraph separator characters (and any other lone surrogate) "
        "as `\\uNNNN` escapes (tag characters as `\\UNNNNNNNN`), and a backslash doubled"
    )
    assert escapes in reference
    assert "such a `delivery_mode` or `expiration` as `None`" in reference
    assert "`undecodable_properties`, `undecodable_values`, `over_deep_headers`" in reference


def test_upgrading_names_the_escapes_of_names_in_records():
    upgrading = " ".join(read("UPGRADING.md").split())
    assert (
        "with control, invisible, direction and line separator characters escaped (a byte that "
        "is not UTF-8 as `\\xNN`) and a backslash doubled"
    ) in upgrading


def test_a_name_that_is_not_utf8_counts_only_in_the_headers_table_itself():
    reference = " ".join(read("docs/SDK_API_REFERENCE.md").split())
    assert (
        "or a name in its `headers` table (the table itself; a name inside a header's value is "
        "kept as decoded and the message processed) holds invalid UTF-8"
    ) in reference
    assert (
        "| an AMQP property value (such as `message_id`) or a top-level header name that is not "
        "UTF-8 (a WARNING)"
    ) in reference
    upgrading = " ".join(read("UPGRADING.md").split())
    assert (
        "the WARNING for a property value or a top-level header name that is not UTF-8 (a name "
        "inside a header's value is kept as decoded and the message processed, as in 0.3.6)"
    ) in upgrading
    for text in (reference, upgrading):
        assert "property or header name that is not UTF-8" not in text


def test_setting_names_stay_readable_is_part_of_the_masking_entry():
    changelog = " ".join(read("CHANGELOG.md").split("## [0.3.6]", 1)[0].split())
    assert "KBM_LEDSAS_***_URL" not in changelog
    assert (
        "Those parts are not masked inside the SDK's own setting names, which stay readable "
        "(`KBM_LEDSAS_RABBITMQ_URL`)."
    ) in changelog
