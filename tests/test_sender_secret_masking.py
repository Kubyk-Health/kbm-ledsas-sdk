"""The README's ``send_command.py`` and the example's ``send_hello.py``, run as written: no
part of the broker user name or password, and no storage key or signature, ever reaches
their output.

Each sender runs against an unreachable broker (``127.0.0.1:1``) with synthetic passwords
that hold ``@ / # ? \\ %`` unencoded, alone and together, and must end with one ``error:``
line, no traceback and no substring of the password of two characters or more in its output.
A URL whose password would be read in part as the host is refused before connecting, with
how to percent-encode it. ``send_command.py`` also runs with a stand-in ``aio_pika`` (a
broker that accepts the connection) against unreachable storage: it fails within seconds,
in one line that names neither the account key nor the signature.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SEND_HELLO = ROOT / "examples" / "hello_world_service" / "scripts" / "send_hello.py"

# Each character with a meaning in a URL, written unencoded, alone and together.
PASSWORDS = [
    "Jq8/Vx3",
    "4711/Vx3",
    "Jq8@Vx3",
    "Jq8#Vx3",
    "Jq8?Vx3",
    "Jq8\\Vx3",
    "Jq8%Vx3",
    "Jq8%zzVx3",
    "Jq8@Wk5/Vx3#Zr7",
    "Jq8@Wk5/Vx3?Zr7",
    "Jq8/Wk5#Vx3@Zr7",
    "Ym4@Hn6/Jq8#Vx3?Wk5\\Zr7%Gp2",
]
# Random ids a sender prints before connecting: removed before the check, so that a digit
# pair of a password never matches by chance.
RANDOM_IDS = re.compile(r"[0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12}|-[0-9a-f]{6,32}\b")
# Synthetic storage secrets (base64 / URL shapes; not a key of any account). The
# account key is encoded at run time, so the file holds no key-shaped literal.
ACCOUNT_KEY = base64.b64encode(b"SyntheticKeyForTestsOnlyZw9B").decode()
SAS_SIGNATURE = "Zq9SynthSigValueXy7Qm3Kp8%3D"


def password_pieces_in(password: str, text: str) -> list[str]:
    """Every substring of ``password`` of two characters or more found in ``text``,
    compared without letter case (a parser lower-cases a host)."""
    text = RANDOM_IDS.sub("<id>", text).lower()
    password = password.lower()
    pieces = {password[i:j] for i in range(len(password)) for j in range(i + 2, len(password) + 1)}
    return sorted(p for p in pieces if p in text)


def test_the_piece_check_finds_a_leak():
    assert password_pieces_in("Jq8@Wk5/Vx3", "amqp:// to wk5, not this machine") == [
        "k5",
        "wk",
        "wk5",
    ]
    assert password_pieces_in("Jq8/Vx3", "error: cannot connect to the broker at 127.0.0.1:1") == []


def send_command_source() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    after = readme[readme.index("Save this as `send_command.py`") :]
    return re.search(r"^```python\n(.*?)^```", after, re.M | re.S).group(1)


def _run(script: Path, args: list[str], env_extra: dict[str, str], tmp_path: Path, path: str = ""):
    env = {k: v for k, v in os.environ.items() if not k.startswith("KBM_LEDSAS_")}
    env.update(env_extra, PYTHONDONTWRITEBYTECODE="1")
    if path:
        env["PYTHONPATH"] = path
    return subprocess.run(
        [sys.executable, str(script), *args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _storage(endpoint: str = "http://127.0.0.1:1/devstoreaccount1") -> str:
    return (
        "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
        f"AccountKey={ACCOUNT_KEY};BlobEndpoint={endpoint};"
    )


def _senders(tmp_path: Path) -> dict[str, tuple[Path, list[str]]]:
    script = tmp_path / "send_command.py"
    script.write_text(send_command_source(), encoding="utf-8")
    return {
        "send_command.py": (script, []),
        "send_hello.py": (SEND_HELLO, ["Ada", "--timeout", "5"]),
    }


@pytest.mark.parametrize("sender", ["send_command.py", "send_hello.py"])
@pytest.mark.parametrize("password", PASSWORDS)
def test_no_sender_prints_a_piece_of_the_password(sender, password, tmp_path):
    script, args = _senders(tmp_path)[sender]
    url = "amqp://guest:" + password + "@127.0.0.1:1/"
    proc = _run(
        script,
        args,
        {"KBM_LEDSAS_RABBITMQ_URL": url, "KBM_LEDSAS_BLOB_CONN_STRING": _storage()},
        tmp_path,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, output
    assert "Traceback" not in proc.stderr, proc.stderr
    assert password_pieces_in(password, output) == [], output
    errors = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(errors) == 1 and errors[0].startswith("error"), proc.stderr


@pytest.mark.parametrize("sender", ["send_command.py", "send_hello.py"])
def test_an_ambiguous_url_is_refused_with_the_encoding_hint(sender, tmp_path):
    script, args = _senders(tmp_path)[sender]
    url = "amqp://guest:" + "Jq8@Wk5/Vx3#Zr7" + "@127.0.0.1:1/"
    proc = _run(
        script,
        args,
        {"KBM_LEDSAS_RABBITMQ_URL": url, "KBM_LEDSAS_BLOB_CONN_STRING": _storage()},
        tmp_path,
    )
    assert proc.returncode != 0
    assert (
        "%2F" in proc.stderr and "urllib.parse.quote(password, safe='')" in proc.stderr
    ), proc.stderr


# A stand-in aio_pika: the broker accepts the connection and has the command exchange, so
# send_command.py goes on to storage.
FAKE_AIO_PIKA = textwrap.dedent("""
    import enum

    from . import exceptions


    class ExchangeType(str, enum.Enum):
        TOPIC = "topic"


    class Message:
        def __init__(self, body, **kwargs):
            self.body = body


    class _Channel:
        async def get_exchange(self, name, ensure=True):
            return object()


    class _Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def channel(self):
            return _Channel()


    async def connect(url, timeout=None):
        return _Connection()
    """)
FAKE_AIO_PIKA_EXCEPTIONS = textwrap.dedent("""
    class AMQPError(Exception):
        pass


    class AMQPConnectionError(AMQPError):
        pass


    class ProbableAuthenticationError(AMQPConnectionError):
        pass


    class ChannelNotFoundEntity(AMQPError):
        pass
    """)


@pytest.mark.parametrize(
    "conn_string",
    [
        _storage(),
        "BlobEndpoint=http://127.0.0.1:1/devstoreaccount1;SharedAccessSignature="
        f"sv=2024-08-04&ss=b&srt=co&sp=rwl&se=2030-01-01T00:00:00Z&sig={SAS_SIGNATURE}",
    ],
    ids=["account-key", "sas"],
)
def test_unreachable_storage_fails_fast_without_its_secret(conn_string, tmp_path):
    stub = tmp_path / "stub" / "aio_pika"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text(FAKE_AIO_PIKA, encoding="utf-8")
    (stub / "exceptions.py").write_text(FAKE_AIO_PIKA_EXCEPTIONS, encoding="utf-8")
    script, args = _senders(tmp_path)["send_command.py"]
    began = time.monotonic()
    proc = _run(
        script,
        args,
        {
            "KBM_LEDSAS_RABBITMQ_URL": "amqp://guest:guest@127.0.0.1:1/",
            "KBM_LEDSAS_BLOB_CONN_STRING": conn_string,
        },
        tmp_path,
        path=str(stub.parent),
    )
    elapsed = time.monotonic() - began
    output = proc.stdout + proc.stderr
    assert proc.returncode == 1, output
    assert "Traceback" not in proc.stderr, proc.stderr
    assert proc.stderr.strip().splitlines() == [
        "error: storage: ServiceRequestError (is KBM_LEDSAS_BLOB_CONN_STRING right?)"
    ], proc.stderr
    for secret in (ACCOUNT_KEY, ACCOUNT_KEY[:12], SAS_SIGNATURE, SAS_SIGNATURE[:12]):
        assert secret not in output, output
    # with the client's default retries this took about 90 s
    assert elapsed < 30, elapsed
