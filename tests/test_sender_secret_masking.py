"""The README's ``send_command.py`` and the example's ``send_hello.py``, run as written: no
part of the broker user name or password, and no storage key or signature, ever reaches
their output, and every failure is exactly one ``error:`` line on stderr.

Shapes: the characters with a meaning in a URL written unencoded in the password, alone and
together; specials in the user name; an empty user name; an IPv6 host; ``amqps://``; a
correctly percent-encoded password; non-ASCII text; very long values. A URL whose password
would be read in part as the host is refused before connecting, with how to percent-encode
it. Failures after the connection opens (a broker that closes the handshake, one that
refuses the user name and password) come from a minimal AMQP peer in this file, which the
real aio_pika talks to. ``send_command.py`` also runs with a stand-in ``aio_pika`` (a broker
that accepts the connection) against storage that cannot be reached and against one that
answers 403: it fails within seconds, in one line that names only the error class.
"""

from __future__ import annotations

import base64
import http.server
import os
import re
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from urllib.parse import unquote
from xml.sax.saxutils import escape

# A dependency of the package: without it the environment is broken, and these tests must
# fail at collection, never pass by skipping.
import aio_pika  # noqa: F401
import pytest

ROOT = Path(__file__).resolve().parents[1]
SEND_HELLO = ROOT / "examples" / "hello_world_service" / "scripts" / "send_hello.py"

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
LONG = "Lw7" * 1400  # about 4 KiB


def _shape(scheme: str, user: str, password: str, host: str = "127.0.0.1:1") -> dict:
    return {"scheme": scheme, "user": user, "password": password, "host": host}


# The user name "guest" is RabbitMQ's documented default account and is not checked.
SHAPES = {f"pw {p}": _shape("amqp", "guest", p) for p in PASSWORDS}
SHAPES.update(
    {
        "user slash": _shape("amqp", "Kx9/Zq4", "Jq8Vx3"),
        "user at": _shape("amqp", "Kx9@Zq4", "Jq8Vx3"),
        "user hash": _shape("amqp", "Kx9#Zq4", "Jq8Vx3"),
        "user encoded": _shape("amqp", "Kx9%40Zq4", "Jq8%2FQx3"),
        "empty user": _shape("amqp", "", "Jq8/Vx3"),
        "empty user valid": _shape("amqp", "", "Jq8Vx3"),
        "ipv6": _shape("amqp", "guest", "Jq8/Vx3", "[::1]:1"),
        "ipv6 valid": _shape("amqp", "guest", "Jq8Vx3", "[::1]:1"),
        "amqps": _shape("amqps", "guest", "Jq8/Vx3"),
        "amqps valid": _shape("amqps", "guest", "Jq8Vx3"),
        "percent-encoded valid": _shape("amqp", "guest", "Jq8%2FQx3%40Wk5%23Zr7%3FYm4%25"),
        "unicode": _shape("amqp", "guest", "Jq8ü/Vx3ß"),
        "unicode valid": _shape("amqp", "guest", "Jq8üVx3ßΩ"),
        "long password": _shape("amqp", "guest", "Jq8" + LONG + "/Vx3"),
        "long password valid": _shape("amqp", "guest", "Jq8" + LONG + "Vx3"),
        "long user": _shape("amqp", "Us4" + LONG, "Jq8Vx3"),
    }
)


def url_of(shape: dict, host: str | None = None) -> str:
    return f"{shape['scheme']}://{shape['user']}:{shape['password']}@{host or shape['host']}/"


def secrets_of(shape: dict) -> list[str]:
    texts = [shape["password"], unquote(shape["password"])]
    if shape["user"] not in ("", "guest"):
        texts += [shape["user"], unquote(shape["user"])]
    return texts


# Synthetic storage secrets (base64 / URL shapes; not a key of any account). The
# account key is encoded at run time, so the file holds no key-shaped literal.
ACCOUNT_KEY = base64.b64encode(b"SyntheticKeyForTestsOnlyZw9B").decode()
SAS_SIGNATURE = "Zq9SynthSigValueXy7Qm3Kp8%3D"
# The random ids the senders print, in their exact formats only (UUIDs, send_hello's
# idempotency key, the reply exchange and queue names), so that nothing else is removed.
RANDOM_IDS = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\bhello-[0-9a-f]{32}\b"
    r"|\breply-ex-(?:hello|quickstart)-[0-9a-f]{8}(?:-q)?\b"
)


def pieces_in(secret: str, text: str) -> list[str]:
    """The substrings of ``secret`` found in ``text``, letter case ignored: every one of two
    characters or more for a short secret, every window of eight characters for a long one."""
    text = RANDOM_IDS.sub("<id>", text).lower()
    secret = secret.lower()
    if len(secret) <= 64:
        pieces = {secret[i:j] for i in range(len(secret)) for j in range(i + 2, len(secret) + 1)}
    else:
        pieces = {secret[i : i + 8] for i in range(len(secret) - 7)}
    return sorted(p for p in pieces if p in text)


def leaks(shape: dict, text: str) -> list[str]:
    return sorted({p for s in secrets_of(shape) for p in pieces_in(s, text)})


def test_the_piece_check_finds_a_leak():
    assert pieces_in("Jq8@Wk5/Vx3", "amqp:// to wk5, not this machine") == ["k5", "wk", "wk5"]
    assert pieces_in("Jq8/Vx3", "error: cannot connect to the broker at 127.0.0.1:1") == []
    assert pieces_in("deadbeef/cafe", "error: at reply-ex-hello-deadbeef12 ...")


def send_command_source() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    after = readme[readme.index("Save this as `send_command.py`") :]
    return re.search(r"^```python\n(.*?)^```", after, re.M | re.S).group(1)


def _storage(endpoint: str = "http://127.0.0.1:1/devstoreaccount1") -> str:
    return (
        "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
        f"AccountKey={ACCOUNT_KEY};BlobEndpoint={endpoint};"
    )


def _run(
    script: Path, args: list[str], url: str, tmp_path: Path, storage: str = "", path: str = ""
):
    env = {k: v for k, v in os.environ.items() if not k.startswith("KBM_LEDSAS_")}
    env.update(
        KBM_LEDSAS_RABBITMQ_URL=url,
        KBM_LEDSAS_BLOB_CONN_STRING=storage or _storage(),
        PYTHONDONTWRITEBYTECODE="1",
    )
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


def _senders(tmp_path: Path) -> dict[str, tuple[Path, list[str]]]:
    script = tmp_path / "send_command.py"
    script.write_text(send_command_source(), encoding="utf-8")
    return {
        "send_command.py": (script, []),
        "send_hello.py": (SEND_HELLO, ["Ada", "--timeout", "5"]),
    }


def _one_error_line(proc: subprocess.CompletedProcess, shape: dict | None = None) -> str:
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, output[:2000]
    assert "Traceback" not in output, output[:2000]
    if shape is not None:
        assert leaks(shape, output) == [], output[:2000]
    for secret in (
        ACCOUNT_KEY,
        ACCOUNT_KEY[:12],
        SAS_SIGNATURE,
        SAS_SIGNATURE[:12],
        "sig=",
        "sv=20",
    ):
        assert secret not in output, output[:2000]
    errors = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(errors) == 1 and errors[0].startswith("error"), proc.stderr[:2000]
    return output


@pytest.mark.parametrize("sender", ["send_command.py", "send_hello.py"])
@pytest.mark.parametrize("shape", list(SHAPES.values()), ids=list(SHAPES))
def test_no_sender_prints_a_piece_of_the_user_name_or_password(sender, shape, tmp_path):
    script, args = _senders(tmp_path)[sender]
    _one_error_line(_run(script, args, url_of(shape), tmp_path), shape)


@pytest.mark.parametrize("sender", ["send_command.py", "send_hello.py"])
def test_an_ambiguous_url_is_refused_with_the_encoding_hint(sender, tmp_path):
    script, args = _senders(tmp_path)[sender]
    url = "amqp://guest:" + "Jq8@Wk5/Vx3#Zr7" + "@127.0.0.1:1/"
    proc = _run(script, args, url, tmp_path)
    assert proc.returncode != 0
    assert (
        "%2F" in proc.stderr and "urllib.parse.quote(password, safe='')" in proc.stderr
    ), proc.stderr


def _amqp_peer(mode: str) -> int:
    """A local AMQP peer: "close" closes each connection after the protocol header;
    "refused" answers Connection.Start, reads Start-Ok and closes the connection with 403
    ACCESS_REFUSED, as a broker does for a wrong password."""
    from pamqp import commands, frame

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)

    def run() -> None:
        while True:
            conn, _ = srv.accept()
            try:
                conn.settimeout(10)
                conn.recv(8)
                if mode == "refused":
                    start = commands.Connection.Start(
                        server_properties={"product": "test peer"},
                        mechanisms="PLAIN AMQPLAIN",
                        locales="en_US",
                    )
                    conn.sendall(frame.marshal(start, 0))
                    conn.recv(65536)
                    close = commands.Connection.Close(
                        reply_code=403,
                        class_id=0,
                        method_id=0,
                        reply_text="ACCESS_REFUSED - Login was refused using authentication mechanism PLAIN",
                    )
                    conn.sendall(frame.marshal(close, 0))
                    conn.recv(65536)
            except OSError:
                pass
            finally:
                conn.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


@pytest.fixture(scope="module")
def amqp_peers() -> dict[str, int]:
    return {mode: _amqp_peer(mode) for mode in ("close", "refused")}


POST_CONNECT = [
    "percent-encoded valid",
    "unicode valid",
    "long password valid",
    "user encoded",
    "pw Jq8%Vx3",
]


@pytest.mark.parametrize("mode", ["close", "refused"])
@pytest.mark.parametrize("sender", ["send_command.py", "send_hello.py"])
@pytest.mark.parametrize("shape_id", POST_CONNECT)
def test_a_broker_that_refuses_or_closes_gets_one_line_without_the_password(
    sender, shape_id, mode, amqp_peers, tmp_path
):
    script, args = _senders(tmp_path)[sender]
    shape, port = SHAPES[shape_id], amqp_peers[mode]
    proc = _run(script, args, url_of(shape, f"127.0.0.1:{port}"), tmp_path)
    proc.stdout = proc.stdout.replace(str(port), "<port>")
    proc.stderr = proc.stderr.replace(str(port), "<port>")
    output = _one_error_line(proc, shape)
    if mode == "refused":
        assert "refused the user name or password" in output, output


# A stand-in aio_pika: the broker accepts the connection and has the command exchange and the
# service's queue with a consumer, so send_command.py goes on to storage.
FAKE_AIO_PIKA = textwrap.dedent("""
    import enum
    import types

    from . import exceptions


    class ExchangeType(str, enum.Enum):
        TOPIC = "topic"


    class Message:
        def __init__(self, body, **kwargs):
            self.body = body


    class _Channel:
        is_closed = False

        async def get_exchange(self, name, ensure=True):
            return object()

        async def declare_queue(self, name, passive=False, **kwargs):
            # The service's queue, with the service consuming it.
            return types.SimpleNamespace(
                declaration_result=types.SimpleNamespace(consumer_count=1)
            )

        async def close(self):
            self.is_closed = True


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


class _Storage403(http.server.BaseHTTPRequestHandler):
    def _answer(self) -> None:
        body = (
            b'<?xml version="1.0" encoding="utf-8"?><Error><Code>AuthenticationFailed</Code>'
            b"<Message>Server failed to authenticate the request.\nRequestId:1\nTime:2026-01-01</Message>"
            b"<AuthenticationErrorDetail>Signature did not match. String to sign used was "
            + escape(self.path).encode()  # with the signature, as the service does
            + b"</AuthenticationErrorDetail></Error>"
        )
        self.send_response(403)
        self.send_header("Content-Type", "application/xml")
        self.send_header("x-ms-error-code", "AuthenticationFailed")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_PUT = do_HEAD = do_DELETE = do_POST = _answer

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(scope="module")
def storage_403() -> str:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Storage403)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}/devstoreaccount1"


STORAGE_CASES = {
    "account-key": _storage,
    "sas": lambda ep: f"BlobEndpoint={ep};SharedAccessSignature=sv=2024-08-04&ss=b&srt=co&sp=rwl"
    f"&se=2030-01-01T00:00:00Z&sig={SAS_SIGNATURE}",
    "short-sas": lambda ep: f"BlobEndpoint={ep};SharedAccessSignature=sp=rwl&sig={SAS_SIGNATURE}",
}


@pytest.mark.parametrize("server", ["unreachable", "403"])
@pytest.mark.parametrize("case", sorted(STORAGE_CASES))
def test_storage_errors_name_only_the_class(case, server, storage_403, tmp_path):
    stub = tmp_path / "stub" / "aio_pika"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text(FAKE_AIO_PIKA, encoding="utf-8")
    (stub / "exceptions.py").write_text(FAKE_AIO_PIKA_EXCEPTIONS, encoding="utf-8")
    script, args = _senders(tmp_path)["send_command.py"]
    endpoint = storage_403 if server == "403" else "http://127.0.0.1:1/devstoreaccount1"
    began = time.monotonic()
    proc = _run(
        script,
        args,
        "amqp://guest:guest@127.0.0.1:1/",
        tmp_path,
        storage=STORAGE_CASES[case](endpoint),
        path=str(stub.parent),
    )
    elapsed = time.monotonic() - began
    _one_error_line(proc)
    assert re.fullmatch(
        r"error: storage: [A-Za-z]+Error \(is KBM_LEDSAS_BLOB_CONN_STRING right\?\)",
        proc.stderr.strip(),
    ), proc.stderr
    # with the client's default retries this took about 90 s
    assert elapsed < 30, elapsed
