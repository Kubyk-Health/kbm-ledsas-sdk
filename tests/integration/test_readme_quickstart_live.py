"""The README Quickstart's ``send_command.py``, run as written against a live
RabbitMQ, when the service is not there to answer.

A caller that copies the snippet must get one ``error:`` line and exit
status 1, never a traceback, when the service has never started (its
command exchange or its queue does not exist), when the service has stopped
(its queue is there, nothing consumes it), when the service takes the
command and does not answer in time, and when it answers with an error
reply; a SIGTERM while it waits must leave no reply queue or exchange
behind. A running service is stood in for by a consumer of the command
queue that this test controls. The broker is ``LEDSAS_TEST_RABBITMQ_URL`` when
set, else ``amqp://guest:guest@127.0.0.1:5672/`` (see CONTRIBUTING.md); the
cases that get as far as the upload also need the blob storage emulator
(``LEDSAS_TEST_BLOB_CONN_STRING``, else Azurite on 127.0.0.1:10000) and skip
without it. Each run uses a command exchange and a command queue of its own
(the snippet's ``cmd.csv-processor.v1`` and ``queue.csv-processor.v1``
renamed), so a quickstart service that runs on the same broker changes
nothing.

The README's shell block that starts RabbitMQ must also end when the
container cannot start (its host port taken): checked with Docker, and
skipped without it. The port is taken by a first container that the same
Docker daemon publishes on it, so the check holds wherever the daemon binds
its ports (on this host, or in a virtual machine or on another host). Its two
containers are named ``ledsas-quickstart-test-*``, or ``<prefix>-*`` with
``LEDSAS_TEST_CONTAINER_PREFIX`` set (for a runner whose container names must
start with a prefix of its own).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aio_pika
import pytest

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RABBITMQ_URL = "amqp://guest:guest@127.0.0.1:5672/"
DEFAULT_BLOB_CONN_STRING = (
    "DefaultEndpointsProtocol=http;"
    "AccountName=devstoreaccount1;"
    "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;"
    "BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"
)
RABBITMQ_URL = os.environ.get("LEDSAS_TEST_RABBITMQ_URL") or DEFAULT_RABBITMQ_URL
BLOB_CONN_STRING = os.environ.get("LEDSAS_TEST_BLOB_CONN_STRING") or DEFAULT_BLOB_CONN_STRING
# Docker container names: [A-Za-z0-9][A-Za-z0-9_.-]* (the suffix adds "-<8 hex>-holder").
CONTAINER_PREFIX = os.environ.get("LEDSAS_TEST_CONTAINER_PREFIX") or "ledsas-quickstart-test"
README_EXCHANGE = "cmd.csv-processor.v1"
README_QUEUE = "queue.csv-processor.v1"
README_REPLY_EXCHANGE = 'f"reply-ex-quickstart-{uuid.uuid4().hex[:8]}"'
# The README's RabbitMQ image as it is written, its digest included: Docker then
# runs exactly the image the README pins (by its digest), as CI does.
README_RABBITMQ_IMAGE = re.compile(r"\s(rabbitmq:[0-9][\w.-]*(?:@sha256:[0-9a-f]{64})?)(?=\s|$)")


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _blob_endpoint() -> tuple[str, int]:
    for part in BLOB_CONN_STRING.split(";"):
        key, _, value = part.partition("=")
        if key.strip().lower() == "blobendpoint":
            parts = urlsplit(value.strip())
            return parts.hostname or "127.0.0.1", parts.port or 80
    return "127.0.0.1", 10000


_BROKER = urlsplit(RABBITMQ_URL)
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _port_open(_BROKER.hostname or "127.0.0.1", _BROKER.port or 5672),
        reason=(
            "RabbitMQ not reachable — start the local stack: docker compose -f "
            "examples/hello_world_service/deploy/local/docker-compose.yml up -d --wait "
            "(or point LEDSAS_TEST_RABBITMQ_URL at another local test broker)"
        ),
    ),
]


@pytest.fixture
def command_exchange() -> str:
    """A command exchange name of this test run's own."""
    return f"cmd.csv-processor-{uuid.uuid4().hex[:12]}.v1"


@pytest.fixture
def command_queue(command_exchange: str) -> str:
    """The command queue name that goes with ``command_exchange``."""
    return "queue." + command_exchange.removeprefix("cmd.")


def send_command_source(exchange: str, wait: int | None = None, queue: str | None = None) -> str:
    """The README's second python block (the file it says to save as
    send_command.py), publishing to ``exchange`` and checking ``queue``
    (default: the queue name that goes with ``exchange``)."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    after = readme[readme.index("Save this as `send_command.py`") :]
    source = re.search(r"^```python\n(.*?)^```", after, re.M | re.S).group(1)
    assert README_EXCHANGE in source
    assert README_QUEUE in source
    source = source.replace(README_EXCHANGE, exchange)
    source = source.replace(README_QUEUE, queue or "queue." + exchange.removeprefix("cmd."))
    if wait is not None:
        source, n = re.subn(r"^WAIT = [0-9]+\b", f"WAIT = {wait}", source, flags=re.M)
        assert n == 1, "no 'WAIT = <seconds>' line in send_command.py"
    return source


def sender_env() -> dict[str, str]:
    return dict(
        os.environ,
        KBM_LEDSAS_RABBITMQ_URL=RABBITMQ_URL,
        KBM_LEDSAS_BLOB_CONN_STRING=BLOB_CONN_STRING,
    )


def run_send_command(tmp_path: Path, source: str) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "send_command.py"
    script.write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=sender_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )


Answer = Callable[[aio_pika.abc.AbstractChannel, dict[str, Any]], Awaitable[None]]


async def never_answer(channel: aio_pika.abc.AbstractChannel, envelope: dict[str, Any]) -> None:
    """A service that takes the command and never answers it."""


@contextlib.asynccontextmanager
async def stand_in_service(
    exchange_name: str, queue_name: str, answer: Answer | None
) -> AsyncIterator[None]:
    """The command exchange and queue of a service, as it declares them; with
    ``answer``, a consumer of the queue that takes each command and calls
    ``answer`` (a running service); without it, nothing consumes the queue (a
    service that has stopped). Both are deleted on exit."""
    connection = await aio_pika.connect(RABBITMQ_URL, timeout=10)
    async with connection:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(
            exchange_name, aio_pika.ExchangeType.DIRECT, durable=True
        )
        queue = await channel.declare_queue(queue_name, durable=True)
        await queue.bind(exchange, routing_key="command")

        async def on_command(message: aio_pika.abc.AbstractIncomingMessage) -> None:
            async with message.process():
                envelope = json.loads(message.body)["envelope"]
            assert answer is not None
            await answer(channel, envelope)

        tag = await queue.consume(on_command) if answer is not None else None
        try:
            yield
        finally:
            if tag is not None:
                await queue.cancel(tag)
            await queue.delete(if_unused=False, if_empty=False)
            await channel.exchange_delete(exchange_name)


async def run_sender(tmp_path: Path, source: str, timeout: float = 60) -> tuple[int, str, str]:
    """send_command.py as a child process of the running event loop (so that
    a stand-in service answers while it waits)."""
    script = tmp_path / "send_command.py"
    script.write_text(source, encoding="utf-8")
    sender = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        cwd=tmp_path,
        env=sender_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(sender.communicate(), timeout=timeout)
    assert sender.returncode is not None
    return sender.returncode, out.decode(), err.decode()


def test_no_service_exchange_is_one_line(tmp_path, command_exchange):
    r = run_send_command(tmp_path, send_command_source(command_exchange))
    assert r.returncode == 1, r
    assert "Traceback" not in r.stderr
    assert r.stderr.strip().splitlines() == [
        f"error: no exchange {command_exchange}: start my_service.py first"
    ]


def test_no_queue_is_one_line(tmp_path, command_exchange, command_queue):
    """The service's exchange is there but not its queue."""

    async def scenario() -> tuple[int, str, str]:
        connection = await aio_pika.connect(RABBITMQ_URL, timeout=10)
        async with connection:
            channel = await connection.channel()
            await channel.declare_exchange(
                command_exchange, aio_pika.ExchangeType.DIRECT, durable=True
            )
            try:
                return await run_sender(tmp_path, send_command_source(command_exchange))
            finally:
                await channel.exchange_delete(command_exchange)

    rc, out, err = asyncio.run(scenario())
    assert rc == 1, (rc, out, err)
    assert "Traceback" not in err
    assert err.strip().splitlines() == [
        f"error: no queue {command_queue}: start my_service.py first"
    ], err


def test_a_stopped_service_is_one_line(tmp_path, command_exchange, command_queue):
    """The service declared its exchange and queue, then stopped: nothing
    consumes the queue."""

    async def scenario() -> tuple[int, str, str]:
        async with stand_in_service(command_exchange, command_queue, answer=None):
            return await run_sender(tmp_path, send_command_source(command_exchange))

    rc, out, err = asyncio.run(scenario())
    assert rc == 1, (rc, out, err)
    assert "Traceback" not in err
    assert err.strip().splitlines() == [
        f"error: my_service.py is not running (nothing consumes {command_queue})"
    ], err


def test_no_reply_is_one_line(tmp_path, command_exchange, command_queue):
    """A running service that takes the command and does not answer in time."""
    _needs_blob_storage()

    async def scenario() -> tuple[int, str, str]:
        async with stand_in_service(command_exchange, command_queue, never_answer):
            return await run_sender(tmp_path, send_command_source(command_exchange, wait=2))

    rc, out, err = asyncio.run(scenario())
    assert rc == 1, (rc, out, err)
    assert "Traceback" not in err
    assert err.strip().splitlines() == [
        "error: no reply within 2 s (is my_service.py running, and "
        "are the broker and storage reachable? The command expired with the wait: "
        "if it was still being retried, it is in the service's dead-letter queue)"
    ], err
    assert out == ""


def _docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def test_the_rabbitmq_wait_ends_when_the_port_is_taken(tmp_path):
    """The README's RabbitMQ lines with their host port already in use: the
    ``docker run`` fails and the wait that follows ends at once, instead of
    waiting for a log line that never comes."""
    if not _docker_available():
        pytest.skip("Docker is not available")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,180}", CONTAINER_PREFIX):
        pytest.fail(
            "LEDSAS_TEST_CONTAINER_PREFIX must start with a letter or digit and hold only "
            f"letters, digits, '_', '.' and '-': {CONTAINER_PREFIX!r}"
        )
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    quickstart = readme[readme.index("## Quickstart") : readme.index("### Send it a command")]
    block = re.search(r"^```bash\n(.*?)^```", quickstart, re.M | re.S).group(1)
    lines = block.splitlines()
    start = next(i for i, ln in enumerate(lines) if "--name ledsas-quickstart-rabbitmq" in ln)
    end = next(i for i, ln in enumerate(lines) if ln.startswith("done")) + 1
    rabbit_and_wait = "\n".join(
        [lines[start]] + [ln for ln in lines[start + 1 : end] if "azurite" not in ln]
    )
    image = README_RABBITMQ_IMAGE.search(rabbit_and_wait).group(1)
    name = f"{CONTAINER_PREFIX}-{uuid.uuid4().hex[:8]}"
    holder = f"{name}-holder"
    try:
        # The port is taken through the daemon that runs the README's container: a
        # first container, publishing a port the daemon picks (a socket held by this
        # process is not seen by a daemon in a virtual machine or on another host).
        held = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                holder,
                "-p",
                "127.0.0.1::5672",
                "--entrypoint",
                "sleep",
                image,
                "300",
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert held.returncode == 0, held
        published = subprocess.run(
            ["docker", "port", holder, "5672/tcp"], capture_output=True, text=True, check=True
        ).stdout
        port = int(re.search(r"^127\.0\.0\.1:([0-9]+)$", published, re.M).group(1))
        script = rabbit_and_wait.replace("ledsas-quickstart-rabbitmq", name).replace(
            "127.0.0.1:5672:5672", f"127.0.0.1:{port}:5672"
        )
        assert name in script and f":{port}:5672" in script
        began = time.monotonic()
        r = subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, timeout=180, cwd=tmp_path
        )
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name, holder], capture_output=True)
    assert time.monotonic() - began < 60, r
    assert "address already in use" in r.stderr or "port is already allocated" in r.stderr, r


def _needs_blob_storage() -> None:
    if not _port_open(*_blob_endpoint()):
        pytest.skip(
            "no blob storage at %s:%d (LEDSAS_TEST_BLOB_CONN_STRING, else Azurite)"
            % _blob_endpoint()
        )


def test_an_error_reply_is_one_line(tmp_path, command_exchange, command_queue):
    """A service that answers with an error reply (here: no handler for the
    command): one ``error: <code>: <message>`` line on stderr, exit 1."""
    _needs_blob_storage()

    async def answer(channel: aio_pika.abc.AbstractChannel, envelope: dict[str, Any]) -> None:
        reply = {
            "envelope": {**envelope, "type": "response"},
            "payload": {
                "error": {
                    "code": "HandlerNotFound",
                    "message": "no handler\nfor ProcessCSV",
                    "retryable": False,
                }
            },
        }
        reply_exchange = await channel.get_exchange(envelope["reply_to"], ensure=True)
        await reply_exchange.publish(
            aio_pika.Message(json.dumps(reply).encode()), routing_key="response"
        )

    async def scenario() -> tuple[int, str, str]:
        async with stand_in_service(command_exchange, command_queue, answer):
            return await run_sender(tmp_path, send_command_source(command_exchange, wait=20))

    rc, out, err = asyncio.run(scenario())
    assert rc == 1, (rc, out, err)
    assert "Traceback" not in err
    assert err.strip().splitlines() == ["error: HandlerNotFound: no handler for ProcessCSV"], err
    assert out == ""


async def _exists(kind: str, name: str) -> bool:
    connection = await aio_pika.connect(RABBITMQ_URL, timeout=10)
    async with connection:
        channel = await connection.channel()
        try:
            if kind == "queue":
                await channel.declare_queue(name, passive=True)
            else:
                await channel.get_exchange(name, ensure=True)
            return True
        except aio_pika.exceptions.ChannelNotFoundEntity:
            return False


def test_sigterm_leaves_nothing_behind(tmp_path, command_exchange, command_queue):
    """A SIGTERM while the snippet waits for the reply of a running service
    (one that takes the command and does not answer): it ends, and its reply
    queue and exchange are gone."""
    _needs_blob_storage()
    reply_exchange = f"reply-ex-quickstart-test-{uuid.uuid4().hex[:8]}"
    source = send_command_source(command_exchange)
    assert README_REPLY_EXCHANGE in source
    source = source.replace(README_REPLY_EXCHANGE, repr(reply_exchange))
    script = tmp_path / "send_command.py"
    script.write_text(source, encoding="utf-8")

    async def scenario() -> tuple[int | None, str, str]:
        async with stand_in_service(command_exchange, command_queue, never_answer):
            sender = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script),
                cwd=tmp_path,
                env=sender_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 30
                while not await _exists("exchange", reply_exchange):
                    if sender.returncode is not None or time.monotonic() >= deadline:
                        out, err = await asyncio.wait_for(sender.communicate(), timeout=30)
                        raise AssertionError((sender.returncode, out.decode(), err.decode()))
                    await asyncio.sleep(0.2)
                await asyncio.sleep(1)  # waiting for the reply
                sender.send_signal(signal.SIGTERM)
                out, err = await asyncio.wait_for(sender.communicate(), timeout=30)
            finally:
                if sender.returncode is None:
                    sender.kill()
                    await sender.wait()
            return sender.returncode, out.decode(), err.decode()

    rc, out, err = asyncio.run(scenario())
    assert rc == 1, (rc, out, err)
    assert "Traceback" not in err
    assert err.strip() == "interrupted", err
    assert not asyncio.run(_exists("queue", f"{reply_exchange}-q"))
    assert not asyncio.run(_exists("exchange", reply_exchange))
