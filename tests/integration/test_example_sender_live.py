"""The example's ``scripts/send_hello.py`` against a live RabbitMQ, with a
service that declared its command exchange and queue.

With the service stopped (nothing consumes its queue for 5 s) the sender
stops with one ``error:`` line and publishes nothing. With the service
running but busy (its one consumer holds another command), the command it
sends expires after ``--timeout`` (a service free later never runs it), and
the reply exchange and queue it declares are gone when it ends, after a
timeout and after a SIGTERM. The broker is ``LEDSAS_TEST_RABBITMQ_URL`` when
set, else ``amqp://guest:guest@127.0.0.1:5672/`` (see CONTRIBUTING.md).
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import aio_pika
import pytest

from .test_reply_unroutable_live import RABBITMQ_URL, pytestmark  # noqa: F401 (the skip)

SENDER = Path(__file__).resolve().parents[2] / "examples" / "hello_world_service" / "scripts"


@pytest.fixture
def stopped_service():
    """A command exchange and queue of a service that is not running."""
    service = f"hello-test-{uuid.uuid4().hex[:8]}"
    exchange, queue = f"cmd.{service}.v1", f"queue.{service}.v1"

    async def declare(create: bool) -> None:
        connection = await aio_pika.connect(RABBITMQ_URL, timeout=10)
        async with connection:
            channel = await connection.channel()
            if create:
                ex = await channel.declare_exchange(
                    exchange, aio_pika.ExchangeType.DIRECT, durable=True
                )
                q = await channel.declare_queue(queue, durable=True)
                await q.bind(ex, routing_key="command")
            else:
                await channel.queue_delete(queue)
                await channel.exchange_delete(exchange)

    asyncio.run(declare(True))
    try:
        yield service, queue
    finally:
        asyncio.run(declare(False))


@pytest.fixture
def busy_service(stopped_service):
    """The service running and busy: one consumer of its queue holds a command it never
    acknowledges and takes no other (prefetch 1), so the next command waits in the queue."""
    service, queue = stopped_service
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def consume() -> aio_pika.abc.AbstractConnection:
        connection = await aio_pika.connect(RABBITMQ_URL, timeout=10)
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=1)
        held = asyncio.Event()

        async def hold(message: aio_pika.abc.AbstractIncomingMessage) -> None:
            held.set()  # never acknowledged: the consumer stays busy

        await (await channel.declare_queue(queue, passive=True)).consume(hold)
        exchange = await channel.get_exchange(f"cmd.{service}.v1", ensure=True)
        await exchange.publish(aio_pika.Message(b"{}"), routing_key="command")
        await asyncio.wait_for(held.wait(), timeout=10)
        return connection

    connection = asyncio.run_coroutine_threadsafe(consume(), loop).result(timeout=30)
    try:
        yield service, queue
    finally:
        asyncio.run_coroutine_threadsafe(connection.close(), loop).result(timeout=30)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10)
        loop.close()


def _start(service: str, *args: str) -> subprocess.Popen[str]:
    env = dict(os.environ, KBM_LEDSAS_RABBITMQ_URL=RABBITMQ_URL, KBM_LEDSAS_SERVICE_NAME=service)
    env["PYTHONUNBUFFERED"] = "1"  # the test reads the progress lines as they come
    env.pop("KBM_LEDSAS_TENANT", None)
    return subprocess.Popen(
        [sys.executable, str(SENDER / "send_hello.py"), *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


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


async def _messages(queue: str) -> int:
    connection = await aio_pika.connect(RABBITMQ_URL, timeout=10)
    async with connection:
        channel = await connection.channel()
        declared = await channel.declare_queue(queue, passive=True)
        return declared.declaration_result.message_count


def _reply_names(stdout: str) -> tuple[str, str]:
    match = re.search(r"^Reply to: +(\S+) \(queue (\S+);", stdout, re.M)
    assert match, stdout
    return match.group(1), match.group(2)


def test_a_stopped_service_stops_the_sender_promptly(stopped_service):
    service, command_queue = stopped_service
    began = time.monotonic()
    sender = _start(service, "--timeout", "60")
    out, err = sender.communicate(timeout=30)
    assert sender.returncode == 1, (out, err)
    assert err.strip() == (
        f"error: the service is not running (nothing consumes {command_queue}): "
        "start it first (python main.py)"
    ), err
    assert time.monotonic() - began < 20  # 5 s of grace; it used to wait the whole --timeout
    assert asyncio.run(_messages(command_queue)) == 0  # nothing was published
    exchange, queue = _reply_names(out)
    assert not asyncio.run(_exists("queue", queue))
    assert not asyncio.run(_exists("exchange", exchange))


def test_the_command_expires_and_nothing_is_left(busy_service):
    service, command_queue = busy_service
    sender = _start(service, "--timeout", "2")
    out, err = sender.communicate(timeout=30)
    assert sender.returncode == 1, (out, err)
    assert err.strip().splitlines()[-1].startswith("error: no response within 2s"), err
    time.sleep(1)
    assert asyncio.run(_messages(command_queue)) == 0  # expired: a later start never runs it
    exchange, queue = _reply_names(out)
    assert not asyncio.run(_exists("queue", queue))
    assert not asyncio.run(_exists("exchange", exchange))


def test_sigterm_leaves_nothing_behind(busy_service):
    service, _ = busy_service
    sender = _start(service, "--timeout", "30")
    deadline = time.monotonic() + 15
    lines = []
    while time.monotonic() < deadline:
        line = sender.stdout.readline()
        lines.append(line)
        if line.startswith("Publishing SayHello"):
            break
    time.sleep(1)
    sender.send_signal(signal.SIGTERM)
    out, err = sender.communicate(timeout=30)
    assert sender.returncode == 143, (out, err)
    assert err.strip() == "terminated", err
    exchange, queue = _reply_names("".join(lines))
    assert not asyncio.run(_exists("queue", queue))
    assert not asyncio.run(_exists("exchange", exchange))
