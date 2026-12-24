"""The documented steps and claims hold, as written.

- The README's ``send_command.py``: one ``error:`` line at once when a connection setting is
  not set, and within about 5 s when the service is not running (its exchange and queue left on
  the broker, no consumer; a service that starts consuming within those 5 s gets the command);
  the command is published as persistent.
- The README's "Local development" steps are those of the example's "Run it locally".
- How to pin the base image by digest yourself: shown wherever the docs build on the base
  image; no digest of an image that is not yet published is written down.
- What the base image holds (Alpine's ``apk``, BusyBox's ``wget`` and ``nc``; the SDK from the
  release's wheel file) and why ``pydantic`` starts at 2.8.2.
- Every complete program of the README and the API reference passes ``mypy --strict``
  (skipped without mypy unless ``LEDSAS_REQUIRE_MYPY=1``): a block the text names a file for
  ("Save this as `x.py`"), or one that starts with its imports and ends with ``app.run()`` or
  ``asyncio.run(...)``, as the API reference defines its complete programs.
- API reference claims checked against the code: the start error for unset connection
  settings, the body of a health check that returns a falsy value, the replay-safe
  ``upload_stream`` example.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
EXAMPLE = ROOT / "examples" / "hello_world_service"
EXAMPLE_README = (EXAMPLE / "README.md").read_text(encoding="utf-8")
API_REF = (ROOT / "docs" / "SDK_API_REFERENCE.md").read_text(encoding="utf-8")
BASE = "ghcr.io/kebormed/kbm-ledsas-base-direct"


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def flat(text: str) -> str:
    return " ".join(text.split())


def section(text: str, heading: str, level: int = 2) -> str:
    """The body of a Markdown section (lines inside code fences are never headings)."""
    out: list[str] = []
    inside = fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
        depth = len(line) - len(line.lstrip("#")) if not fence and line.startswith("#") else 0
        if depth and line[depth : depth + 1] == " ":
            if inside and depth <= level:
                break
            if depth == level and line[depth + 1 :].startswith(heading):
                inside = True
                continue
        if inside:
            out.append(line)
    assert out, heading
    return "\n".join(out)


def blocks(text: str, lang: str) -> list[str]:
    return re.findall(rf"^ *```{lang}\n(.*?)^ *```", text, re.M | re.S)


# --------------------------------------------------------------------------- #
# The README's send_command.py
# --------------------------------------------------------------------------- #
def send_command_source() -> str:
    send = section(section(README, "Quickstart"), "Send it a command", level=3)
    return blocks(send, "python")[0]


STUB = textwrap.dedent("""
    import enum
    import os
    import types

    from . import exceptions

    QUEUE = os.environ["STUB_QUEUE"]  # "consumed", "idle", "missing" or "late"
    LOOKS = 0  # passive looks at the command queue


    class ExchangeType(str, enum.Enum):
        TOPIC = "topic"


    class DeliveryMode(enum.IntEnum):
        PERSISTENT = 2


    class Message:
        def __init__(self, body, **kwargs):
            self.body = body


    class _Channel:
        is_closed = False

        async def get_exchange(self, name, ensure=True):
            return object()

        async def declare_queue(self, name, passive=False, **kwargs):
            global LOOKS
            assert passive and name == "queue.csv-processor.v1", (name, passive)
            LOOKS += 1
            with open(os.environ["STUB_CONNECTED"] + ".looks", "w") as looks:
                looks.write(str(LOOKS))
            if QUEUE == "missing":
                self.is_closed = True  # a missing queue closes the channel
                raise exceptions.ChannelNotFoundEntity("NOT_FOUND - no queue")
            # "late": the service starts consuming at the third look
            count = 1 if QUEUE == "consumed" or (QUEUE == "late" and LOOKS >= 3) else 0
            return types.SimpleNamespace(declaration_result=types.SimpleNamespace(consumer_count=count))

        async def close(self):
            assert not self.is_closed, "closed twice"
            self.is_closed = True


    class _Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def channel(self):
            return _Channel()


    async def connect(url, timeout=None):
        with open(os.environ["STUB_CONNECTED"], "w") as connected:
            connected.write(url)
        return _Connection()
    """)
STUB_EXCEPTIONS = textwrap.dedent("""
    class AMQPError(Exception):
        pass


    class AMQPConnectionError(AMQPError):
        pass


    class ProbableAuthenticationError(AMQPConnectionError):
        pass


    class ChannelNotFoundEntity(AMQPError):
        pass
    """)
# Storage that cannot be reached and holds no key: send_command.py must stop before it.
STORAGE = "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;BlobEndpoint=http://127.0.0.1:1/devstoreaccount1;"
BROKER = "amqp://guest:guest@127.0.0.1:1/"


def run_send_command(tmp_path: Path, queue: str, **settings: str | None):
    stub = tmp_path / "stub" / "aio_pika"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text(STUB, encoding="utf-8")
    (stub / "exceptions.py").write_text(STUB_EXCEPTIONS, encoding="utf-8")
    script = tmp_path / "send_command.py"
    script.write_text(send_command_source(), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KBM_LEDSAS_")}
    values = {"KBM_LEDSAS_RABBITMQ_URL": BROKER, "KBM_LEDSAS_BLOB_CONN_STRING": STORAGE}
    values.update(settings)
    env.update({k: v for k, v in values.items() if v is not None})
    connected = tmp_path / "connected"
    env.update(
        STUB_QUEUE=queue,
        STUB_CONNECTED=str(connected),
        PYTHONPATH=str(stub.parent),
        PYTHONDONTWRITEBYTECODE="1",
    )
    began = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc, time.monotonic() - began, connected.exists()


def one_error_line(proc: subprocess.CompletedProcess) -> str:
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    assert "Traceback" not in proc.stdout + proc.stderr, proc.stderr
    lines = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(lines) == 1 and lines[0].startswith("error: "), proc.stderr
    return lines[0]


@pytest.mark.parametrize("value", [None, "", "  "], ids=["unset", "empty", "blank"])
@pytest.mark.parametrize("name", ["KBM_LEDSAS_RABBITMQ_URL", "KBM_LEDSAS_BLOB_CONN_STRING"])
def test_send_command_names_a_missing_setting_before_connecting(tmp_path, name, value):
    proc, _, connected = run_send_command(tmp_path, "consumed", **{name: value})
    line = one_error_line(proc)
    assert line.startswith(f"error: {name} is not set"), line
    assert "export" in line and "KeyError" not in line, line
    assert not connected


@pytest.mark.parametrize(
    "queue, expected",
    [
        ("idle", "error: my_service.py is not running"),
        ("missing", "error: no queue queue.csv-processor.v1: start my_service.py first"),
    ],
)
def test_send_command_stops_promptly_when_the_service_is_not_running(tmp_path, queue, expected):
    proc, elapsed, connected = run_send_command(tmp_path, queue)
    line = one_error_line(proc)
    assert connected and line.startswith(expected), line
    assert 4.5 < elapsed < 20, elapsed  # 5 s of grace; it used to wait the whole WAIT (60 s)
    assert "storage" not in line  # stopped before any storage request
    looks = int((tmp_path / "connected.looks").read_text(encoding="utf-8"))
    assert 5 <= looks <= 13, looks  # looked again every 0.5 s


def test_send_command_waits_for_a_service_that_starts_consuming_a_moment_later(tmp_path):
    # my_service.py started just before the sender: its queue is declared, its consumer not yet.
    proc, elapsed, connected = run_send_command(tmp_path, "late")
    line = one_error_line(proc)
    # The third look finds the consumer: the script goes on to storage (here unreachable).
    assert connected and line.startswith("error: storage: "), line
    assert int((tmp_path / "connected.looks").read_text(encoding="utf-8")) == 3


@pytest.mark.parametrize("value", ['"{}"', "'{}'", ' "{}" '], ids=["double", "single", "spaces"])
def test_send_command_reads_a_quoted_url_as_the_sdk_does(tmp_path, value):
    # docker run --env-file passes an env file's quotes on; the SDK removes one matched pair.
    proc, _, connected = run_send_command(
        tmp_path, "idle", KBM_LEDSAS_RABBITMQ_URL=value.format(BROKER)
    )
    line = one_error_line(proc)
    assert connected and line.startswith("error: my_service.py is not running"), line
    assert (tmp_path / "connected").read_text(encoding="utf-8") == BROKER


@pytest.mark.parametrize("value", ['"{}', "\"{}'", "{}'"], ids=["open", "mixed", "close"])
def test_send_command_keeps_an_unmatched_quote(tmp_path, value):
    url = value.format(BROKER)
    proc, _, connected = run_send_command(tmp_path, "idle", KBM_LEDSAS_RABBITMQ_URL=url)
    line = one_error_line(proc)
    if url.startswith('"'):
        assert not connected and "must start with amqp:// or amqps://" in line, line
    else:  # the scheme is read; the quote stays part of the URL, as in the SDK
        assert (tmp_path / "connected").read_text(encoding="utf-8") == url


@pytest.mark.parametrize("name", ["KBM_LEDSAS_RABBITMQ_URL", "KBM_LEDSAS_BLOB_CONN_STRING"])
def test_send_command_takes_an_empty_quoted_setting_as_not_set(tmp_path, name):
    proc, _, connected = run_send_command(tmp_path, "consumed", **{name: '""'})
    assert one_error_line(proc).startswith(f"error: {name} is not set") and not connected


def test_send_command_publishes_a_persistent_command():
    code = send_command_source()
    message = re.search(r"aio_pika\.Message\((.*?)\n\s*\),\n\s*routing_key=", code, re.S).group(1)
    assert "delivery_mode=aio_pika.DeliveryMode.PERSISTENT" in message, message
    example = (EXAMPLE / "scripts" / "send_hello.py").read_text(encoding="utf-8")
    assert "delivery_mode=aio_pika.DeliveryMode.PERSISTENT" in example


def test_send_command_prose_names_the_new_stops():
    send = flat(section(section(README, "Quickstart"), "Send it a command", level=3))
    assert "If an `export` line was not run in this shell, the service is not running" in send
    assert "the script checks that something consumes the queue, for up to 5 seconds" in send


# --------------------------------------------------------------------------- #
# One local-development recipe
# --------------------------------------------------------------------------- #
def commands(block: str) -> list[str]:
    out = []
    for line in block.splitlines():
        line = re.sub(r"\s+#.*$", "", line).strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def test_readme_local_development_is_the_example_recipe():
    local = section(README, "Local development")
    run = section(EXAMPLE_README, "Run it locally")
    example = set(commands("\n".join(blocks(run, "bash"))))
    readme = [c for b in blocks(local, "bash") for c in commands(b)]
    fetch = [c for c in readme if c.startswith(("curl -L ", "cd kbm-ledsas-sdk-"))]
    assert len(fetch) == 2, readme
    steps = [c for c in readme if c not in fetch]
    assert len(steps) >= 7, steps
    assert [c for c in steps if c not in example] == [], (steps, sorted(example))
    assert "/examples/hello_world_service/README.md#run-it-locally" in local
    assert "pip install -e ../.." in flat(local)  # the clone variant


# --------------------------------------------------------------------------- #
# Pinning the base image by digest yourself
# --------------------------------------------------------------------------- #
INSPECT = (
    f"docker buildx imagetools inspect {BASE}:0.3.7-current --format '{{{{.Manifest.Digest}}}}'"
)
PIN_DOCS = [
    "README.md",
    "examples/hello_world_service/README.md",
    "UPGRADING.md",
    "COMPATIBILITY.md",
]


@pytest.mark.parametrize("rel", PIN_DOCS + ["examples/hello_world_service/Dockerfile"])
def test_the_docs_show_how_to_pin_the_base_image_yourself(rel):
    raw = read(rel).replace("\\\n", " ").replace("#   ", "")
    text = flat(raw)
    assert INSPECT in text, rel
    if rel != "COMPATIBILITY.md":
        assert "Renovate" in text and "Dependabot" in text, rel
    # This repository's dependabot.yml has no docker entry: how a bot treats the base
    # image's tags is not shown here, so every mention of a bot carries the same hedge.
    if "Renovate" in text or "Dependabot" in text:
        hedge = flat(re.sub(r"^\s*#", " ", raw, flags=re.M)).lower()
        assert "check what yours proposes for this tag scheme before you rely on it" in hedge, rel
        assert "may also offer the tag of a newer sdk version" in hedge, rel
        assert "review each change like any upgrade" in hedge, rel
    if rel.endswith("README.md"):
        assert f"FROM {BASE}:0.3.7-current@sha256:<digest>" in text, rel


@pytest.mark.parametrize(
    "rel", PIN_DOCS + ["examples/hello_world_service/Dockerfile", "CHANGELOG.md"]
)
def test_no_digest_is_written_down_for_an_unpublished_image(rel):
    # A 0.3.7 image's digest is written down only in COMPATIBILITY.md, once the image is
    # published: the guides build on the tag and pin a digest the reader looks up.
    for m in re.finditer(r"0\.3\.7(?:-current|-r[0-9]+)?@sha256:([0-9a-f]+)", read(rel)):
        pytest.fail(f"{rel}: a digest for a 0.3.7 image: {m.group(0)}")
    rows = re.findall(r"^\| `(0\.3\.7[^`]*)` +\|(.*)$", read("COMPATIBILITY.md"), re.M)
    assert [tag for tag, _ in rows][:2] == ["0.3.7-current", "0.3.7"], rows
    for tag, rest in rows:
        if tag == "0.3.7":
            assert re.findall(r"sha256:[0-9a-f]{64}", rest) == [PUBLISHED_0_3_7], rest
        else:
            assert "sha256:" not in rest, (tag, rest)


# The first 0.3.7 image as published (the multi-platform index); the security rebuilds
# of 0.3.7 are added to COMPATIBILITY.md as each is published.
PUBLISHED_0_3_7 = "sha256:54d1c69500e7e39b0f9355c79f84772b8fc6cb7c17ca4a32311dfba7cb268fa3"


def test_compatibility_says_when_the_0_3_7_rows_come():
    text = flat(read("COMPATIBILITY.md"))
    assert (
        "Each security rebuild of 0.3.7 (`0.3.7-r<N>`) is added to the table above, with its digest,"
        in text
    )


def test_the_inspect_format_reads_the_index_digest():
    # The template the docs give is the one that prints the multi-platform image's digest.
    assert "{{.Manifest.Digest}}" in INSPECT


# --------------------------------------------------------------------------- #
# What the base image holds
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "rel", ["README.md", "examples/hello_world_service/README.md", "COMPATIBILITY.md"]
)
def test_the_docs_name_the_alpine_tools_the_base_image_has(rel):
    text = flat(read(rel))
    assert "the package manager `apk` (it installs only as root)" in text, rel
    assert "BusyBox's tools, `wget` and `nc` among them" in text, rel


def test_compatibility_says_how_the_sdk_is_installed_in_the_base_image():
    text = flat(section(read("COMPATIBILITY.md"), "Container base image"))
    assert "runtime dependencies installed from PyPI, a pip" not in text
    assert "the SDK is installed from the release's wheel file, the one published on PyPI" in text
    assert "after its sha256 is checked" in text and "`direct_url.json`" in text


@pytest.mark.parametrize(
    "rel", ["CHANGELOG.md", "UPGRADING.md", "COMPATIBILITY.md", "pyproject.toml", "README.md"]
)
def test_the_pydantic_floor_reason_matches_the_published_packages(rel):
    # pydantic 2.8.1 already pins pydantic-core 2.20.1, which has the macOS arm64 wheels:
    # only 2.8.0 (pydantic-core 2.20.0) lacks them.
    text = flat(read(rel).replace("#", " "))
    assert "2.8.0 and 2.8.1 need" not in text, rel
    assert "first with Python 3.13 wheels on every platform" not in text, rel
    assert "first pydantic whose pydantic-core has wheels" not in text, rel


def test_the_pydantic_floor_reason_is_stated():
    entry = flat(section(read("CHANGELOG.md"), "[0.3.7]"))
    assert "pydantic 2.8.0 needs pydantic-core 2.20.0, which has no wheel for Python 3.13" in entry
    upgrading = flat(section(read("UPGRADING.md"), "Upgrading to 0.3.7"))
    assert "pydantic 2.8.0 needs pydantic-core 2.20.0" in upgrading
    assert "2.8.0 needs pydantic-core 2.20.0" in read("COMPATIBILITY.md")


# --------------------------------------------------------------------------- #
# Strict typing of the documented programs
# --------------------------------------------------------------------------- #
HAVE_MYPY = (
    subprocess.run([sys.executable, "-m", "mypy", "--version"], capture_output=True).returncode == 0
)


SAVE_AS = re.compile(r"Save (?:this|it) as `([\w.-]+\.py)`")
PROGRAM_END = re.compile(r"(?:app\.run\(\)|asyncio\.run\(.*\))\s*(?:#.*)?")


def documented_programs() -> dict[str, str]:
    """Every complete program of the README and the API reference, by the documents' own
    definitions, keyed ``<document>:<line>:<file name>``."""
    out = {}
    for doc, text in (("README.md", README), ("docs/SDK_API_REFERENCE.md", API_REF)):
        prev = 0
        for m in re.finditer(r"^```(\w*)[^\n]*\n(.*?)^```[ \t]*$", text, re.M | re.S):
            prose, lang, body = text[prev : m.start()], m.group(1), m.group(2)
            prev = m.end()
            if lang != "python":
                continue
            line = text.count("\n", 0, m.start()) + 1
            named = SAVE_AS.findall(prose)
            code = [ln for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            complete = (
                bool(code)
                and re.match(r"(?:import|from)\s", code[0]) is not None
                and PROGRAM_END.fullmatch(code[-1].strip()) is not None
            )
            if named or complete:
                out[f"{doc}:{line}:{named[-1] if named else 'program.py'}"] = body
    return out


PROGRAMS = documented_programs()


def test_the_documented_programs_are_found():
    names = sorted(key.rsplit(":", 1)[1] for key in PROGRAMS)
    for name in ("my_service.py", "send_command.py", "replay_dlq.py"):
        assert name in names, names
    # the API reference's sender, complete example and custom-checks program
    assert names.count("program.py") >= 3, names


@pytest.mark.parametrize("name", sorted(PROGRAMS))
def test_documented_programs_pass_mypy_strict(tmp_path, name):
    if not HAVE_MYPY:
        if os.environ.get("LEDSAS_REQUIRE_MYPY") == "1":
            pytest.fail("mypy is not installed (pip install -e '.[dev]')")
        pytest.skip("mypy not installed (pip install -e '.[dev]')")
    path = tmp_path / f"program_{name.split(':')[1]}.py"
    path.write_text(PROGRAMS[name], encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--follow-imports=silent",
            "--no-incremental",
            "--cache-dir",
            str(tmp_path / ".mypy_cache"),
            str(path),
        ],
        capture_output=True,
        text=True,
        env=dict(os.environ, MYPYPATH=str(ROOT / "src")),
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --------------------------------------------------------------------------- #
# API reference claims, against the code
# --------------------------------------------------------------------------- #
def test_the_start_error_for_unset_settings_is_quoted_as_written():
    from kbm_ledsas_sdk.transport import _build_direct

    text = flat(API_REF)
    quoted = f"Configuration error: {_build_direct._MISSING_RABBITMQ_URL} {_build_direct._MISSING_BLOB_CONN_STRING}"
    assert quoted in text, quoted


def test_a_falsy_health_check_is_shown_as_documented():
    from kbm_ledsas_sdk.health.checks import HealthCheckRegistry

    registry = HealthCheckRegistry()
    registry.register("returns_false", lambda: False)

    def raises() -> bool:
        raise RuntimeError("db down")

    registry.register("raises", raises)
    results = {r.name: r.to_response_value() for r in asyncio.run(registry.run_all())}
    assert results == {"returns_false": "unhealthy", "raises": "unhealthy: RuntimeError: db down"}
    text = flat(API_REF)
    assert 'and as a plain `"unhealthy"` when it returned a falsy value' in text
    assert '`"unhealthy: RuntimeError: db down"`' in text


def test_the_upload_stream_example_is_replay_safe():
    example = [b for b in blocks(API_REF, "python") if "ctx.blob.upload_stream(" in b]
    assert example
    for block in example:
        assert (
            'path=f"large_files/{ctx.idempotency_key}.bin"' in block and "overwrite=True" in block
        )


# --------------------------------------------------------------------------- #
# The skipped numbers: each has its own line
# --------------------------------------------------------------------------- #
# The numbers themselves are named only where the version history is told
# (CHANGELOG, COMPATIBILITY, UPGRADING), so the test finds them there.
SKIP_LINES = (
    "Not released; number skipped, no changes.",
    "Not released; number skipped. Its changes are part of 0.3.6.",
)


def _skipped_entries():
    changelog = read("CHANGELOG.md")
    return {
        m.group(1): m.group(2).strip()
        for m in re.finditer(r"^## \[([0-9.]+)\]\n(.*?)(?=^## \[)", changelog, re.M | re.S)
        if m.group(2).strip().startswith("Not released; number skipped")
    }


def test_each_skipped_number_has_its_own_line():
    skipped = _skipped_entries()
    # one entry per skip line, each line used once, nothing else in the entry
    assert sorted(skipped.values()) == sorted(SKIP_LINES), skipped
    compatibility = read("COMPATIBILITY.md")
    for version, line in skipped.items():
        row = re.search(rf"^\| {re.escape(version)} +\|.*$", compatibility, re.M)
        assert row and row.group(0).rstrip().endswith(f"| {line[:-1]} |"), (version, row)


# --------------------------------------------------------------------------- #
# Upgrade guide: values that get a WARNING now and are refused later
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "line",
    [
        "**A storage connection string with an unmatched quote that the storage client still reads**",
        "**A blob URI or upload path that ends with whitespace**",
        "**The in-memory test double `MockBlobOperations`** is in an internal module",
        "handler returns a result shaped like an error reply",
        "**A wrong-typed argument of an SDK call or an error class raises `errors.ArgumentTypeError`**",
        "`amqp://***:***@<host withheld>`",
        "**The SDK's log formatters write the connection settings as `**redacted**`**",
        "`from kbm_ledsas_sdk import TextValuedEnum` for your own annotations",
    ],
)
def test_the_upgrade_guide_names_the_new_warnings_and_changes(line):
    assert line in flat(section(read("UPGRADING.md"), "Upgrading to 0.3.7")), line


def test_the_upcoming_refusals_stay_warnings_in_this_release():
    warnings = flat(
        section(
            section(read("UPGRADING.md"), "Upgrading to 0.3.7"),
            "WARNINGs for values a future release refuses",
            level=3,
        )
    )
    for line in ("unmatched quote", "ends with whitespace", "MockBlobOperations"):
        assert line in warnings, line


# --------------------------------------------------------------------------- #
# Upgrade guide and README: blob path encodings, command bodies, quotes and inline comments
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "line",
    [
        "**An upload path or blob name that starts with whitespace**",
        "**An upload path or blob name that holds `%2F`, `%5C` or a `%2e%2e` / `%2e` segment**",
        "never percent-decode `BlobRef.path` before using it as a local file path",
        "**A command body with a duplicate key or `NaN` / `Infinity`**",
        "`The command received is not standard JSON: ...`",
        "**A `KBM_LEDSAS_BLOB_CONN_STRING` with an inline `# comment`**",
        "**`BlobRef.copy()` (deprecated)** works as before. pyright in strict mode now flags it",
    ],
)
def test_the_upgrade_guide_names_the_new_upcoming_refusals(line):
    warnings = flat(
        section(
            section(read("UPGRADING.md"), "Upgrading to 0.3.7"),
            "WARNINGs for values a future release refuses",
            level=3,
        )
    )
    assert line in warnings, line


def test_the_upgrade_guide_says_which_unmatched_quote_stops_the_start():
    text = flat(section(read("UPGRADING.md"), "Upgrading to 0.3.7"))
    assert '`"DefaultEndpointsProtocol=https;...` or `...;EndpointSuffix=core.windows.net"`' in text
    assert (
        "One the storage client cannot read with the quote (a quote after the last `;`, as in "
        '`...;"`, a quote after the `AccountKey`, or one in front of a first setting the string '
        'needs, as in `"BlobEndpoint=...`) stops the start, as in 0.3.6;'
    ) in text
    assert "Leading whitespace is already refused" not in text


KEY = (
    "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/" "K1SZFPTOtr/KBHBeksoGMGw=="
)  # the storage emulator's published development key
AZURE = (
    "DefaultEndpointsProtocol=https;AccountName=devstoreaccount1;"
    f"AccountKey={KEY};EndpointSuffix=core.windows.net"
)


@pytest.mark.parametrize(
    "value, starts",
    [
        ('"' + AZURE, True),
        (AZURE + '"', True),
        (AZURE + ';"', False),
        ('"BlobEndpoint=https://a.blob.core.windows.net;SharedAccessSignature=sv=1&sig=abc', False),
    ],
    ids=["leading", "trailing on the last value", "after the last ;", "in front of BlobEndpoint"],
)
def test_an_unmatched_quote_does_what_the_upgrade_guide_says(value, starts, caplog):
    import logging

    from kbm_ledsas_sdk.blob import azure_client

    azure_client._unmatched_quote_warned = False
    if starts:
        with caplog.at_level(logging.WARNING):
            azure_client.AzureBlobClient(value)
        assert azure_client.UNMATCHED_QUOTE_WARNING_TEXT in caplog.text
    else:
        with pytest.raises(ValueError, match="It starts or ends with a quote character"):
            azure_client.AzureBlobClient(value)


def test_the_upgrade_guide_says_formatting_a_setting_writes_its_value():
    text = flat(section(read("UPGRADING.md"), "Upgrading to 0.3.7"))
    assert (
        "Only `repr()` of a setting is redacted: an f-string, a `%s` or `str.format()` of "
        "`config.rabbitmq_url` (or of the storage connection string) writes its value"
    ) in text


def test_the_upgrade_guide_names_the_reply_and_message_changes():
    text = flat(section(read("UPGRADING.md"), "Upgrading to 0.3.7"))
    assert "raised by a handler now replies its `user_message`,** as the API reference says" in text
    assert "(the value holds an inline '#' comment, which is read as part of the value;" in text
    assert "The broker's TLS certificate could not be verified: ..." in text


def test_the_readme_says_which_log_record_carries_the_deployment_id():
    row = next(
        line for line in README.splitlines() if line.startswith("| `KBM_LEDSAS_DEPLOYMENT_ID`")
    )
    assert "and on the start log record (`Starting <service> service`; other records do not" in row


# --------------------------------------------------------------------------- #
# The installation, the quickstart, the notes and the reference (0.3.7 docs)
# --------------------------------------------------------------------------- #
def test_the_installation_makes_a_virtual_environment():
    # A current Python refuses a bare pip install outside a virtual environment (PEP 668).
    block = re.search(r"^```bash\n(.*?)^```", section(README, "Installation"), re.M | re.S)
    assert block and block.group(1).splitlines() == [
        "python3 -m venv .venv",
        ". .venv/bin/activate",
        "pip install kbm-ledsas-sdk",
    ], block
    text = flat(section(README, "Quickstart"))
    assert 'in a shell where the virtual environment of "Installation" is active' in text
    assert "with the virtual environment active (`. .venv/bin/activate`)" in text


def test_the_quickstart_says_what_the_caller_sees_without_a_user_message():
    # With KBM_LEDSAS_GENERIC_ERRORS unset, the first argument reaches the caller.
    service = re.search(r"^```python\n(.*?)^```", section(README, "Quickstart"), re.M | re.S).group(
        1
    )
    comment = flat(" ".join(ln.strip().lstrip("# ") for ln in service.splitlines() if "# " in ln))
    assert (
        "The caller sees user_message, the log the first argument. With no user_message the "
        "caller sees the first argument too, or a generic text if KBM_LEDSAS_GENERIC_ERRORS=true."
    ) in comment
    assert "the internal message goes to logs" not in service


def test_the_upgrade_guide_and_the_notes_open_with_a_short_table():
    # The actions first, the detail after.
    for text in (
        section(read("UPGRADING.md"), "Upgrading to 0.3.7"),
        section(read("CHANGELOG.md"), "[0.3.7]"),
    ):
        head = text.split("###", 1)[0]
        assert "| Change | Who is affected | Action |" in head, head[:300]
        rows = [
            ln for ln in head.splitlines() if ln.startswith("| ") and not ln.startswith("| Change")
        ]
        assert len(rows) >= 6, rows


def test_the_test_double_is_documented_as_internal_without_an_action():
    # The API reference calls kbm_ledsas_sdk.transport.* internal, so the notes ask
    # nothing of code that uses the test double, and its WARNING comes once per process for each
    # method and argument.
    for rel in ("UPGRADING.md", "CHANGELOG.md"):
        text = read(rel)
        if rel == "CHANGELOG.md":
            text = section(text, "[0.3.7]")
        bullets = re.split(r"\n(?=- )", text)
        mock = [b for b in bullets if "MockBlobOperations" in b]
        assert mock, rel
        for b in mock:
            # an Action for ctx.blob that also names the test double, as internal
            assert "**Action:**" not in b or "MockBlobOperations` (internal" in flat(b), (
                rel,
                b[:200],
            )
        joined = flat("\n".join(mock))
        assert "kbm_ledsas_sdk.transport.mock" in joined, rel
        assert "one WARNING per process for each method and argument" in joined, rel
        assert "one WARNING per call and argument" not in flat(text), rel
    notes = section(read("CHANGELOG.md"), "[0.3.7]")
    assert "MockBlobOperations" not in section(notes, "Upgrade notes", level=3)
    assert "`kbm_ledsas_sdk.transport.*`" in API_REF and "may change or go" in flat(API_REF)


def test_the_deprecation_note_names_the_checkers_that_flag_it():
    # mypy --strict alone does not report a deprecated call.
    for text in (flat(read("UPGRADING.md")), flat(read("CHANGELOG.md")), flat(API_REF)):
        assert "--enable-error-code deprecated" in text
    assert "type checkers now flag it (`deprecated`)" not in flat(read("UPGRADING.md"))


def test_the_non_standard_json_warning_is_once_per_command_also_on_a_retry():
    # Once per command and service process, for the 10,000 such commands it saw most recently.
    assert (
        "It comes once per command and service process, also when the command is retried (the "
        "process remembers the 10,000 such commands it saw most recently)."
    ) in flat(read("UPGRADING.md"))
    assert (
        "one per command and service process, also when it is retried, for the 10,000 such "
        "commands the process saw most recently;"
    ) in flat(section(read("CHANGELOG.md"), "[0.3.7]"))
    assert "a retry or another delivery of the same command (the same message id and body)" in flat(
        API_REF
    )


def test_compatibility_names_the_pamqp_release_each_aiormq_needs():
    # aiormq 7.2.5 needs pamqp 5, 7.2.6 pamqp 6: the pamqp cap holds aiormq at 7.2.4.
    text = flat(read("COMPATIBILITY.md"))
    assert "aiormq 7.2.5 needs pamqp 5 and aiormq 7.2.6 needs pamqp 6" in text
    assert "7.2.4 at most while `pamqp` is below 5.0" in text
    assert "aiormq 7.2.5 and later need pamqp 5" not in text


def test_the_reference_has_a_servicapp_section_with_signatures():
    # The constructor, the decorators and run(), with the calling context of run().
    text = section(API_REF, "ServiceApp")
    for heading in (
        "### `ServiceApp(service_name: str)`",
        '### `@app.handler(command_name: str, version: str = "1.0")`',
        "### `@app.liveness_check(name: str, timeout: float | None = None)`",
        "### `@app.readiness_check(name: str, timeout: float | None = None)`",
        "### `run() -> None`",
    ):
        assert heading in text, heading
    assert "it raises `RuntimeError` and starts nothing" in flat(text)


def test_the_generic_error_table_names_the_user_message_exception():
    # An SDKError with a user_message replies the user_message.
    row = next(ln for ln in API_REF.splitlines() if ln.startswith("| `UnexpectedError` |"))
    assert "always sees" not in row
    assert "unless the exception is an `errors.SDKError`" in row and "`user_message`" in row


# --------------------------------------------------------------------------- #
# Upgrade facts, handler types and the example's test settings (0.3.7 docs)
# --------------------------------------------------------------------------- #
def dev_floor(name: str) -> str:
    """The ``>=`` floor of a package of the ``[dev]`` extra, from pyproject.toml."""
    import tomllib

    dev = tomllib.loads(read("pyproject.toml"))["project"]["optional-dependencies"]["dev"]
    spec = next(d for d in dev if re.match(rf"{re.escape(name)}\s*(?:[<>=!~,]|$)", d))
    return re.search(r">=\s*([0-9][0-9.]*)", spec).group(1)


def test_send_command_refuses_a_url_of_another_scheme_before_connecting(tmp_path):
    # It used to say "cannot connect to the broker at x:5672", as if the scheme were amqp.
    proc, _, connected = run_send_command(
        tmp_path, "consumed", KBM_LEDSAS_RABBITMQ_URL="http://127.0.0.1:1/"
    )
    line = one_error_line(proc)
    assert line == (
        "error: KBM_LEDSAS_RABBITMQ_URL must start with amqp:// or amqps:// (any letter case)"
    ), line
    assert not connected


def test_send_command_takes_the_scheme_in_any_letter_case(tmp_path):
    # As its error text says: AMQP:// passes the scheme check and the script connects.
    proc, _, connected = run_send_command(
        tmp_path, "idle", KBM_LEDSAS_RABBITMQ_URL="AMQP://guest:guest@127.0.0.1:1/"
    )
    assert connected and "must start with" not in proc.stderr, proc.stderr


def test_the_upgrade_guide_and_compatibility_name_the_dev_extra_floors():
    floors = {name: dev_floor(name) for name in ("pytest", "pytest-asyncio", "black")}
    upgrading = flat(section(read("UPGRADING.md"), "Upgrading to 0.3.7"))
    row = next(ln for ln in read("COMPATIBILITY.md").splitlines() if ln.startswith("| **0.3.7**"))
    for name, floor in floors.items():
        assert f"`{name}` below {floor}" in upgrading, (name, floor)
        assert f"`{name}` {floor}" in row, (name, floor)
    assert "The `[dev]` extra needs" in upgrading


def test_compatibility_says_which_pydantic_installs_on_newer_python():
    text = flat(read("COMPATIBILITY.md"))
    assert (
        "On 3.14 and newer, `pydantic` must be a release with wheels for that Python: the floor, "
        "2.8.2, does not install there"
    ) in text
    assert "On Python 3.14 or newer, pin `pydantic` (if at all) to a release that has wheels" in (
        flat(read("UPGRADING.md"))
    )
    assert re.search(r'"pydantic>=2\.8\.2,', read("pyproject.toml"))


def test_text_valued_enum_is_documented_by_its_public_name_only():
    # 0.3.6 had only a private name; the public name is new in 0.3.7.
    import kbm_ledsas_sdk

    assert kbm_ledsas_sdk.TextValuedEnum is not None
    for text in (
        read("UPGRADING.md"),
        section(read("CHANGELOG.md"), "[0.3.7]"),
        API_REF,
    ):
        assert "runtime.context.TextValuedEnum" not in text
        assert "`kbm_ledsas_sdk.runtime.context` works too" not in text
        assert "the path of earlier releases" not in text
    assert "`from kbm_ledsas_sdk import TextValuedEnum` (new in 0.3.7)" in flat(API_REF)


def test_the_type_completeness_claim_names_the_checker_version():
    upgrading = flat(read("UPGRADING.md"))
    assert (
        "100% type completeness (`pyright --verifytypes kbm_ledsas_sdk --ignoreexternal`, pyright "
        "1.1.414)"
    ) in upgrading
    assert "--ignoreexternal` (pyright 1.1.414) reports 100% type completeness" in flat(
        section(read("CHANGELOG.md"), "[0.3.7]")
    )


def test_the_notes_tell_readers_to_search_for_future_release():
    intro = flat(section(read("CHANGELOG.md"), "[0.3.7]").split("In short:", 1)[0])
    assert 'each such WARNING holds the words "future release"' in intro
    assert '("a future release will refuse it")' not in intro


def test_the_security_line_of_the_notes_matches_the_table():
    notes = flat(section(read("CHANGELOG.md"), "[0.3.7]"))
    assert "SECURITY.md's table says that only the latest release gets security fixes" in notes
    table = read("SECURITY.md")
    assert "| The latest release | ✅ |" in table and "| Any earlier release | ❌" in table


@pytest.mark.parametrize(
    "rel",
    ["docs/SDK_API_REFERENCE.md", "README.md", "examples/hello_world_service/main.py"],
)
def test_every_documented_handler_is_fully_annotated(rel):
    # As the quickstart: (ctx: ExecutionContext, req: dict[str, Any]) -> ..., no bare dict.
    text = read(rel)
    code = text if rel.endswith(".py") else "\n".join(blocks(text, "python"))
    assert not re.findall(r"^\s*(?:async )?def \w+\(ctx[,)]", code, re.M)
    assert not re.findall(r"\breq: dict\b(?!\[)", code)
    assert not re.findall(r"\) -> dict:", code)


def test_the_example_service_passes_mypy_strict():
    if subprocess.run([sys.executable, "-m", "mypy", "--version"], capture_output=True).returncode:
        if os.environ.get("LEDSAS_REQUIRE_MYPY") == "1":
            pytest.fail("mypy is not installed (pip install -e '.[dev]')")
        pytest.skip("mypy not installed (pip install -e '.[dev]')")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-incremental",
            "--follow-imports=silent",
            "--cache-dir",
            os.devnull,
            "main.py",
            "scripts/send_hello.py",
        ],
        cwd=EXAMPLE,
        env={**os.environ, "MYPYPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_the_example_tests_do_not_load_the_asyncio_plugin():
    # They run their coroutines with asyncio.run(); the plugin of the [dev] extra warned there.
    ini = (EXAMPLE / "pytest.ini").read_text(encoding="utf-8")
    assert re.search(r"^addopts = -p no:asyncio$", ini, re.M)
    tests = "\n".join(p.read_text(encoding="utf-8") for p in (EXAMPLE / "tests").glob("*.py"))
    assert "pytest.mark.asyncio" not in tests and "async def test" not in tests
    assert "cd examples/hello_world_service && pytest -W error tests/" in read("CONTRIBUTING.md")


def test_the_label_step_says_the_labels_are_set_to_empty():
    assert "to empty values (the keys stay" in flat(README)
    assert "to empty values (the keys stay)" in flat(EXAMPLE_README)
    dockerfile = (EXAMPLE / "Dockerfile").read_text(encoding="utf-8")
    assert "They are set to empty values here (the keys" in dockerfile
    assert "They are cleared here" not in dockerfile


def test_the_readme_says_a_warning_level_log_carries_no_deployment_id():
    row = next(
        line for line in README.splitlines() if line.startswith("| `KBM_LEDSAS_DEPLOYMENT_ID`")
    )
    assert "with `KBM_LEDSAS_LOG_LEVEL=WARNING` the log carries none: read it from `/health`" in row
    assert "on the log of such a run" not in row


def test_every_azurite_command_disables_telemetry():
    commands = []
    for rel in (
        "README.md",
        ".github/workflows/ci.yml",
        "examples/hello_world_service/deploy/local/docker-compose.yml",
    ):
        for line in read(rel).replace("\\\n", " ").splitlines():
            if re.search(r"\bazurite(?:-blob)?\s+--", line):
                commands.append(rel)
                assert "--disableTelemetry" in line, (rel, line)
    assert len(commands) == 3, commands


def test_the_installation_says_which_python_refuses_a_bare_pip_install():
    text = flat(section(README, "Installation"))
    assert "a current Python refuses" not in text
    assert "the Python of Homebrew and of current Linux distributions refuses `pip install`" in text
