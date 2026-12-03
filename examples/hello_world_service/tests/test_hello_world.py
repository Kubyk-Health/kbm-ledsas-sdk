"""Unit tests for the hello-world service.

Covers the ``say_hello`` handler (mocked ctx), the sender's pure
envelope/exchange helpers, its reply-topology cleanup and its error
reporting (aio_pika faked; runs against a closed local port), and the
example's own files (compose stack, .dockerignore, pytest.ini). The README
is yours to rewrite: nothing here reads it.

No broker, no Azurite, no SDK runtime required.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

EXAMPLE_ROOT = Path(__file__).resolve().parent.parent


def _load_module(path: Path, name: str):
    """Import main.py under a unique module name so it never clashes with
    another module named ``main`` on sys.path (this directory is not a
    package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


hello_main = _load_module(EXAMPLE_ROOT / "main.py", "hello_world_main")
sender = _load_module(EXAMPLE_ROOT / "scripts" / "send_hello.py", "hello_world_sender")


def _run(coro):
    return asyncio.run(coro)


def _ctx(correlation_id: str = "corr-test-1"):
    return SimpleNamespace(correlation_id=correlation_id)


# ---------------------------------------------------------------------------
# say_hello handler
# ---------------------------------------------------------------------------


def test_handler_default_greeting() -> None:
    result = _run(hello_main.say_hello(_ctx(), {}))
    assert result == {"greeting": "hello world"}


def test_handler_named_greeting() -> None:
    result = _run(hello_main.say_hello(_ctx(), {"name": "Ada"}))
    assert result == {"greeting": "hello Ada"}


def test_handler_empty_name_falls_back_to_world() -> None:
    result = _run(hello_main.say_hello(_ctx(), {"name": ""}))
    assert result == {"greeting": "hello world"}


def test_handler_non_string_name_is_coerced() -> None:
    result = _run(hello_main.say_hello(_ctx(), {"name": 42}))
    assert result == {"greeting": "hello 42"}


def test_handler_caps_oversized_name() -> None:
    result = _run(hello_main.say_hello(_ctx(), {"name": "x" * 5000}))
    assert result["greeting"] == "hello " + "x" * 100


@pytest.mark.parametrize("name", ["\ud800", "a\udfffb", "\ud83d"])
def test_handler_replaces_a_lone_surrogate(name) -> None:
    # json.loads('"\\ud800"') gives a lone surrogate: echoed, the reply could not be written.
    result = _run(hello_main.say_hello(_ctx(), {"name": name}))
    assert result["greeting"] == "hello " + name.encode("utf-8", "replace").decode("utf-8")
    result["greeting"].encode("utf-8")  # valid text: the reply can be written
    assert "?" in result["greeting"]


def test_handler_keeps_other_text() -> None:
    result = _run(hello_main.say_hello(_ctx(), {"name": "Zoë \U0001f600"}))
    assert result == {"greeting": "hello Zoë \U0001f600"}


def test_service_name_matches_env_example() -> None:
    # main.py hardcodes the service name; .env.example must agree so the
    # sender computes the same command exchange the service declares.
    env_example = (EXAMPLE_ROOT / ".env.example").read_text()
    assert "KBM_LEDSAS_SERVICE_NAME=hello-world" in env_example
    assert hello_main.app is not None


# ---------------------------------------------------------------------------
# sender pure helpers
# ---------------------------------------------------------------------------


def test_command_exchange_name_matches_the_documented_topology() -> None:
    # The documented names (SDK API reference, "AMQP Topology"):
    # cmd.[{tenant}.]{service}.v1.
    service = "hello-world"
    assert sender.build_command_exchange_name(None, service) == f"cmd.{service}.v1"
    assert sender.build_command_exchange_name("acme", service) == f"cmd.acme.{service}.v1"


def test_tests_use_only_the_public_api() -> None:
    # The example must not lean on SDK internals (the AMQP helpers are not public API).
    files = [
        *EXAMPLE_ROOT.glob("*.py"),
        *EXAMPLE_ROOT.glob("scripts/*.py"),
        *EXAMPLE_ROOT.glob("tests/*.py"),
    ]
    assert len(files) >= 3
    for path in files:
        assert "kbm_ledsas_sdk." + "amqp" not in path.read_text(encoding="utf-8"), path


def test_build_idempotency_key_is_new_for_every_request() -> None:
    keys = {sender.build_idempotency_key() for _ in range(1000)}
    assert len(keys) == 1000
    assert all(re.fullmatch(r"hello-[0-9a-f]{32}", k) for k in keys)


def test_idempotency_key_option_resends_a_request() -> None:
    parser_args = []

    async def fake_run(args):
        parser_args.append(args)
        return 0

    original = sender._run
    sender._run = fake_run
    try:
        assert sender.main(["Ada", "--idempotency-key", "hello-1"]) == 0
        assert sender.main(["Ada"]) == 0
    finally:
        sender._run = original
    assert parser_args[0].idempotency_key == "hello-1"
    assert parser_args[1].idempotency_key is None


def test_idempotency_key_option_is_validated() -> None:
    # A key outside the envelope's pattern would make the command an invalid
    # envelope, dead-lettered without a reply: refused by the option parser.
    parser = sender.build_parser()
    assert (
        parser.parse_args(["--idempotency-key", "hello-0a:b.c_d"]).idempotency_key
        == "hello-0a:b.c_d"
    )
    for bad in ("has space", "x" * 129, "é"):
        with pytest.raises(SystemExit):
            parser.parse_args(["--idempotency-key", bad])


def test_help_states_the_timeout_formula() -> None:
    help_text = sender.build_parser().format_help()
    assert "KBM_LEDSAS_MAX_RETRIES + 1" in " ".join(help_text.split())
    assert "(default 60.0)" in help_text


def test_default_timeout_allows_for_the_retries() -> None:
    # The one reply comes after the last attempt: at least 60 s with the defaults
    # (about 40-50 s when storage is unreachable).
    captured = []

    async def fake_run(args):
        captured.append(args.timeout)
        return 0

    original = sender._run
    sender._run = fake_run
    try:
        sender.main([])
    finally:
        sender._run = original
    assert captured == [sender.DEFAULT_TIMEOUT_S]
    assert sender.DEFAULT_TIMEOUT_S >= 60


# ---------------------------------------------------------------------------
# sender: the reply topology is cleaned up whatever fails (aio_pika faked)
# ---------------------------------------------------------------------------


class _FakeAMQPError(Exception):
    pass


class _FakeAMQPConnectionError(_FakeAMQPError):
    pass


class _FakeAuthError(_FakeAMQPConnectionError):
    pass


class _FakeNotFound(Exception):
    pass


def _fake_aio_pika(monkeypatch, *, get_exchange_error=None, publish_error=None, connect_error=None):
    rx, rq, cmd_ex = MagicMock(), MagicMock(), MagicMock()
    rx.delete = AsyncMock()
    rq.delete, rq.bind, rq.cancel = AsyncMock(), AsyncMock(), AsyncMock()
    rq.consume = AsyncMock(return_value="ctag")
    cmd_ex.publish = AsyncMock(side_effect=publish_error)
    channel = MagicMock()
    channel.get_exchange = AsyncMock(side_effect=get_exchange_error, return_value=cmd_ex)
    channel.declare_exchange = AsyncMock(return_value=rx)
    channel.declare_queue = AsyncMock(return_value=rq)
    connection = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock()
    fake = SimpleNamespace(
        connect=AsyncMock(side_effect=connect_error, return_value=connection),
        exceptions=SimpleNamespace(
            AMQPError=_FakeAMQPError,
            AMQPConnectionError=_FakeAMQPConnectionError,
            ProbableAuthenticationError=_FakeAuthError,
            ChannelNotFoundEntity=_FakeNotFound,
        ),
        ExchangeType=SimpleNamespace(TOPIC="topic"),
        DeliveryMode=SimpleNamespace(PERSISTENT=2),
        Message=lambda **kw: kw,
        abc=SimpleNamespace(AbstractIncomingMessage=object),
    )
    monkeypatch.setitem(sys.modules, "aio_pika", fake)
    return SimpleNamespace(rx=rx, rq=rq, channel=channel, connection=connection)


def _publish_and_wait():
    return sender._publish_and_wait(
        sender.Env(environ={}),
        message={"envelope": {}, "payload": {}},
        reply_exchange="reply-ex-hello-test",
        reply_queue="reply-ex-hello-test-q",
        correlation_id="corr-1",
        timeout=0.01,
    )


def test_missing_service_exchange_creates_no_reply_topology(monkeypatch) -> None:
    fake = _fake_aio_pika(monkeypatch, get_exchange_error=RuntimeError("NOT_FOUND"))
    with pytest.raises(RuntimeError):
        _run(_publish_and_wait())
    fake.channel.declare_exchange.assert_not_called()
    fake.channel.declare_queue.assert_not_called()
    fake.connection.close.assert_awaited()


def test_failed_publish_deletes_the_reply_queue_and_exchange(monkeypatch) -> None:
    fake = _fake_aio_pika(monkeypatch, publish_error=RuntimeError("channel closed"))
    with pytest.raises(RuntimeError):
        _run(_publish_and_wait())
    fake.rq.delete.assert_awaited()
    fake.rx.delete.assert_awaited()
    fake.connection.close.assert_awaited()


def test_timeout_deletes_the_reply_queue_and_exchange(monkeypatch) -> None:
    fake = _fake_aio_pika(monkeypatch)
    with pytest.raises(TimeoutError):
        _run(_publish_and_wait())
    fake.rq.delete.assert_awaited()
    fake.rx.delete.assert_awaited()


async def _never(*args, **kwargs):
    await asyncio.Event().wait()


def test_timeout_bounds_the_whole_run(monkeypatch) -> None:
    # A blackholed broker: the connection attempt never answers.
    fake = _fake_aio_pika(monkeypatch)
    fake_connect = sys.modules["aio_pika"]
    fake_connect.connect = AsyncMock(side_effect=_never)
    args = sender.build_parser().parse_args(["--timeout", "0.2"])
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    assert _run(asyncio.wait_for(sender._run(args), timeout=5)) == 1
    assert fake.connection.close.await_count == 0  # never connected


def test_one_connection_attempt_with_the_timeout(monkeypatch) -> None:
    _fake_aio_pika(monkeypatch)
    with pytest.raises(TimeoutError):
        _run(_publish_and_wait())
    connect = sys.modules["aio_pika"].connect
    assert connect.await_args.kwargs.get("timeout") == 0.01


# Test URLs with a user and password are built from parts, so that secret
# scanners do not report them as credentials.
_USERINFO = ":".join(("guest", "guest"))


@pytest.mark.parametrize(
    "url",
    [
        f"{_USERINFO}@127.0.0.1:25675",
        "not a url",
        "http://" + f"{_USERINFO}@127.0.0.1:5672/",
        "amqp:///",
        "amqp://" + f"{_USERINFO}@127.0.0.1:notaport/",
        "amqp://" + f"{_USERINFO}@127.0.0.1:0/",
        "amqp://" + f"{_USERINFO}@[::1/",
    ],
)
def test_an_invalid_broker_url_is_one_line_and_no_connection(monkeypatch, capsys, url) -> None:
    _fake_aio_pika(monkeypatch)
    monkeypatch.setenv("KBM_LEDSAS_RABBITMQ_URL", url)
    assert sender.main(["--timeout", "5"]) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("error: KBM_LEDSAS_RABBITMQ_URL"), err
    assert "guest:guest" not in err[0]
    sys.modules["aio_pika"].connect.assert_not_called()


def test_a_failure_is_one_line_without_the_password(monkeypatch, capsys) -> None:
    url = "amqp://guest:" + "s3cret-pw@127.0.0.1:5672/"
    fake = _fake_aio_pika(monkeypatch)
    sys.modules["aio_pika"].connect = AsyncMock(
        side_effect=ConnectionError(f"Connect call failed for {url}")
    )
    monkeypatch.setenv("KBM_LEDSAS_RABBITMQ_URL", url)
    assert sender.main(["--timeout", "5"]) == 1
    out = capsys.readouterr()
    err = out.err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("error: "), err
    assert "s3cret-pw" not in out.err + out.out
    assert "Broker:       amqp://***:***@127.0.0.1:5672/" in out.out
    fake.channel.declare_queue.assert_not_called()


def test_a_service_that_never_started_is_named(monkeypatch, capsys) -> None:
    fake = _fake_aio_pika(monkeypatch, get_exchange_error=_FakeNotFound("NOT_FOUND"))
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    assert sender.main(["--timeout", "5"]) == 1
    out = capsys.readouterr()
    assert out.err.strip() == (
        "error: the exchange cmd.hello-world.v1 does not exist: start the service "
        "first (python main.py), and check KBM_LEDSAS_SERVICE_NAME and KBM_LEDSAS_TENANT"
    )
    fake.connection.close.assert_awaited()
    # The broker used is printed when the variable is unset.
    assert "(KBM_LEDSAS_RABBITMQ_URL is unset: the default)" in out.out


def _command_queue(
    fake, *, consumers: int = 0, missing: bool = False, consuming_from: int | None = None
) -> list[str]:
    """The service's command queue as the broker reports it: ``consumers`` consumers, or
    not there; with ``consuming_from`` = n, one consumer from the n-th look on (a service
    that starts consuming a moment later). Returns the names the sender looked up passively."""
    looked_up: list[str] = []

    async def declare_queue(name, passive=False, **kwargs):
        if not passive:
            return fake.rq  # the reply queue
        looked_up.append(name)
        if missing:
            raise _FakeNotFound("NOT_FOUND - no queue")
        count = consumers
        if consuming_from is not None and len(looked_up) >= consuming_from:
            count = 1
        return SimpleNamespace(declaration_result=SimpleNamespace(consumer_count=count))

    fake.channel.declare_queue = AsyncMock(side_effect=declare_queue)
    return looked_up


@pytest.mark.parametrize(
    "missing, expected",
    [
        (
            False,
            "error: the service is not running (nothing consumes queue.hello-world.v1): "
            "start it first (python main.py)",
        ),
        (
            True,
            "error: the queue queue.hello-world.v1 does not exist: start the service first "
            "(python main.py)",
        ),
    ],
    ids=["no-consumer", "no-queue"],
)
def test_a_service_that_is_not_running_stops_the_run(
    monkeypatch, capsys, missing, expected
) -> None:
    # A stopped service leaves its exchange and queue: the sender used to wait --timeout.
    fake = _fake_aio_pika(monkeypatch)
    looked_up = _command_queue(fake, missing=missing)
    monkeypatch.setattr(sender, "CONSUMER_GRACE_S", 0.2)
    monkeypatch.setattr(sender, "CONSUMER_POLL_S", 0.05)
    for name in ("KBM_LEDSAS_RABBITMQ_URL", "KBM_LEDSAS_SERVICE_NAME", "KBM_LEDSAS_TENANT"):
        monkeypatch.delenv(name, raising=False)
    assert sender.main(["--timeout", "60"]) == 1
    out = capsys.readouterr()
    assert out.err.strip() == expected
    assert 2 <= len(looked_up) <= 6 and set(looked_up) == {"queue.hello-world.v1"}, looked_up
    assert "Publishing SayHello" not in out.out
    fake.channel.declare_exchange.assert_not_called()  # no reply topology
    fake.connection.close.assert_awaited()


@pytest.mark.parametrize("consuming_from", [2, 3])
def test_a_service_that_starts_consuming_a_moment_later_gets_the_command(
    monkeypatch, consuming_from
) -> None:
    # main.py started just before the sender: its queue is declared, its consumer not yet.
    fake = _fake_aio_pika(monkeypatch)
    looked_up = _command_queue(fake, consuming_from=consuming_from)
    monkeypatch.setattr(sender, "CONSUMER_POLL_S", 0.01)
    with pytest.raises(TimeoutError):  # the fake never replies; the command was sent
        _run(_publish_and_wait())
    assert len(looked_up) == consuming_from
    fake.channel.declare_exchange.assert_awaited()


def test_the_consumer_grace_is_a_few_seconds() -> None:
    assert sender.CONSUMER_GRACE_S == 5.0 and 0 < sender.CONSUMER_POLL_S <= 1


def test_a_running_service_gets_the_command(monkeypatch) -> None:
    fake = _fake_aio_pika(monkeypatch)
    looked_up = _command_queue(fake, consumers=1)
    with pytest.raises(TimeoutError):  # the fake never replies
        _run(_publish_and_wait())
    assert looked_up == ["queue.hello-world.v1"]
    fake.channel.declare_exchange.assert_awaited()


def test_the_command_queue_follows_the_tenant() -> None:
    env = sender.Env(environ={"KBM_LEDSAS_SERVICE_NAME": "Svc", "KBM_LEDSAS_TENANT": "acme"})
    assert env.command_queue == "queue.acme.Svc.v1"
    assert sender.Env(environ={}).command_queue == "queue.hello-world.v1"


@pytest.mark.parametrize(
    "error, text",
    [
        (
            _FakeAMQPConnectionError("refused amqp://guest:" + "s3cret-pw@host"),
            "cannot connect to the broker at",
        ),
        (_FakeAuthError("ACCESS_REFUSED"), "refused the user name or password"),
        (OSError("Connect call failed"), "cannot connect to the broker at"),
    ],
)
def test_a_failed_connection_is_one_error_line(monkeypatch, capsys, error, text) -> None:
    fake = _fake_aio_pika(monkeypatch, connect_error=error)
    monkeypatch.setenv("KBM_LEDSAS_RABBITMQ_URL", "amqp://guest:" + "s3cret-pw@127.0.0.1:5672/")
    assert sender.main(["--timeout", "30"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ") and text in err and err.count("\n") == 1, err
    assert "s3cret-pw" not in err
    # One attempt, bounded below --timeout (a firewalled host fails sooner).
    assert sys.modules["aio_pika"].connect.await_args.kwargs["timeout"] == sender.CONNECT_TIMEOUT_S
    fake.channel.declare_queue.assert_not_called()


def test_a_broker_that_never_answers_is_named_as_such(monkeypatch, capsys) -> None:
    _fake_aio_pika(monkeypatch)
    sys.modules["aio_pika"].connect = AsyncMock(side_effect=_never)
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    assert sender.main(["--timeout", "0.2"]) == 1
    err = capsys.readouterr().err
    assert (
        err.startswith("error: cannot connect to the broker at") and "no answer within 0.2s" in err
    )
    assert err.count("\n") == 1


def test_an_unknown_virtual_host_is_one_error_line(monkeypatch, capsys) -> None:
    # The broker closes the connection during the handshake: the client library raises a
    # protocol error that is not a connection error, with a raw frame description as its text.
    _fake_aio_pika(monkeypatch)
    sys.modules["aio_pika"].connect = AsyncMock(
        side_effect=_FakeAMQPError("Expected one of ['Connection.OpenOk'], got <Connection.Close>")
    )
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    assert sender.main(["--timeout", "0.2"]) == 1
    err = capsys.readouterr().err
    assert (
        err.startswith("error: the broker at")
        and "closed the connection during the handshake" in err
    )
    assert "a virtual host that does not exist" in err and "Connection.Close" not in err
    assert err.count("\n") == 1


def test_no_reply_in_time_is_one_error_line(monkeypatch, capsys) -> None:
    fake = _fake_aio_pika(monkeypatch)
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    assert sender.main(["--timeout", "0.2"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: no response within") and err.count("\n") == 1, err
    fake.rq.delete.assert_awaited()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"connect_error": _FakeAuthError("ACCESS_REFUSED")},
        {"connect_error": OSError("Connect call failed")},
        {"get_exchange_error": _FakeNotFound("NOT_FOUND")},
    ],
    ids=["refused login", "unreachable broker", "no service exchange"],
)
def test_publishing_is_announced_only_once_it_can_publish(monkeypatch, capsys, kwargs) -> None:
    # A run that cannot connect, or finds no service, must not say that it publishes.
    _fake_aio_pika(monkeypatch, **kwargs)
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    assert sender.main(["--timeout", "5"]) == 1
    assert "Publishing" not in capsys.readouterr().out


def test_publishing_is_announced_before_the_command_is_sent(monkeypatch, capsys) -> None:
    fake = _fake_aio_pika(monkeypatch)
    monkeypatch.delenv("KBM_LEDSAS_RABBITMQ_URL", raising=False)
    seen = []
    fake.channel.get_exchange.return_value.publish.side_effect = (
        lambda *args, **kwargs: seen.append(capsys.readouterr().out)
    )
    assert sender.main(["--timeout", "0.2"]) == 1  # no reply within the wait
    assert len(seen) == 1 and "Publishing SayHello, waiting <= 0s" in seen[0], seen


def test_the_sender_uses_one_plain_connection() -> None:
    source = (EXAMPLE_ROOT / "scripts" / "send_hello.py").read_text(encoding="utf-8")
    assert "connect_robust" not in source
    assert "aio_pika.connect(" in source


def test_an_unreachable_broker_ends_promptly_without_a_traceback(tmp_path) -> None:
    """Run as written against a closed local port: one line, exit 1."""
    pytest.importorskip("aio_pika")
    import os
    import subprocess

    env = dict(os.environ, KBM_LEDSAS_RABBITMQ_URL="amqp://guest:" + "guest@127.0.0.1:1/")
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_ROOT / "scripts" / "send_hello.py"), "--timeout", "5"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=tmp_path,
    )
    assert proc.returncode == 1, proc.stderr
    assert "Traceback" not in proc.stderr
    assert proc.stderr.count("\n") == 1 and proc.stderr.startswith(
        "error: cannot connect"
    ), proc.stderr
    assert "guest:guest" not in proc.stderr


def test_the_banner_comes_before_the_error_line_on_one_pipe(tmp_path) -> None:
    """stdout and stderr captured together (`2>&1 | cat`): the banner first."""
    pytest.importorskip("aio_pika")
    import os
    import subprocess

    env = dict(os.environ, KBM_LEDSAS_RABBITMQ_URL="amqp://guest:" + "guest@127.0.0.1:1/")
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_ROOT / "scripts" / "send_hello.py"), "--timeout", "5"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
        cwd=tmp_path,
    )
    assert proc.returncode == 1, proc.stdout
    lines = proc.stdout.splitlines()
    assert lines[0].startswith("Broker:") and lines[-1].startswith("error: cannot connect"), lines


def test_ctrl_c_is_one_line_and_exit_130(monkeypatch, capsys) -> None:
    async def interrupted(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(sender, "_run", interrupted)
    assert sender.main([]) == 130
    assert capsys.readouterr().err.strip() == "interrupted"


def test_the_amqp_libraries_do_not_log_the_url(monkeypatch) -> None:
    import logging

    async def ok(args):
        return 0

    monkeypatch.setattr(sender, "_run", ok)
    for name in ("aiormq", "aio_pika"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    sender.main([])
    for name in ("aiormq", "aio_pika"):
        assert logging.getLogger(name).level == logging.CRITICAL, name


def test_mask_url() -> None:
    assert sender.mask_url("amqp://u:p@h:5672/v?x=1") == "amqp://***:***@h:5672/v?***"
    assert sender.mask_url("amqps://h/") == "amqps://h/"
    assert sender.mask_url("amqp://u@h/") == "amqp://***:***@h/"
    # The credentials end at the LAST "@" of the URL, whatever comes before it.
    assert sender.mask_url("amqp://u:Jq8/Vx3@h:5672/") == "amqp://***:***@h:5672/"
    assert sender.mask_url("amqp://u:Jq8@Wk5/Vx3#Zr7@h:5672/") == "amqp://***:***@h:5672/"
    assert sender.mask_url("amqp://u:p@h/v#Jq8") == "amqp://***:***@h/v?***"
    assert sender.mask_url("not a url") == "***"


# ---------------------------------------------------------------------------
# sender: no piece of the broker password is ever printed
# ---------------------------------------------------------------------------

# Synthetic passwords holding each character with a meaning in a URL, written
# unencoded, alone and together (including a digits-only first part before a "/",
# and "@" then "/" then "#").
_SYNTHETIC_PASSWORDS = [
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
# The run's own random ids (a new key and reply exchange each run): removed
# before the check, so that a digit pair of a password never matches by chance.
_RANDOM_IDS = re.compile(r"hello-[0-9a-f]{32}|reply-ex-hello-[0-9a-f]{8}")


def assert_no_password_piece(password: str, text: str) -> None:
    """No substring of ``password`` of two characters or more is in ``text``."""
    text = _RANDOM_IDS.sub("<id>", text)
    leaked = sorted(
        {password[i:j] for i in range(len(password)) for j in range(i + 2, len(password) + 1)}
        & {
            text[i:j]
            for i in range(len(text))
            for j in range(i + 2, min(i + len(password), len(text)) + 1)
        }
    )
    assert not leaked, f"password pieces in the output: {leaked}"


def _with_password(password: str, port: int = 5672) -> str:
    return "amqp://guest:" + password + f"@127.0.0.1:{port}/"


def test_the_password_check_finds_a_leak() -> None:
    with pytest.raises(AssertionError):
        assert_no_password_piece("Jq8/Vx3", "error: ... ('Jq8')")
    assert_no_password_piece("Jq8/Vx3", "error: amqp://***:***@127.0.0.1:1/")


@pytest.mark.parametrize("password", _SYNTHETIC_PASSWORDS)
def test_no_password_piece_is_printed_when_the_connection_fails(monkeypatch, capsys, password):
    url = _with_password(password)
    try:
        host = sender.urlsplit(url).hostname
    except ValueError:
        host = None
    # The client library's text quotes the URL and the host as it parses it.
    error = _FakeAMQPConnectionError(f"[Errno 61] Connect call failed ({host!r}, 5672) for {url}")
    _fake_aio_pika(monkeypatch, connect_error=error)
    monkeypatch.setenv("KBM_LEDSAS_RABBITMQ_URL", url)
    assert sender.main(["--timeout", "5"]) == 1
    out = capsys.readouterr()
    assert out.err.startswith("error: ") and out.err.count("\n") == 1, out.err
    assert_no_password_piece(password, out.out + out.err)


@pytest.mark.parametrize("password", _SYNTHETIC_PASSWORDS)
def test_no_password_piece_is_printed_when_a_later_step_fails(monkeypatch, capsys, password):
    url = _with_password(password)
    _fake_aio_pika(
        monkeypatch, publish_error=RuntimeError(f"channel closed while talking to {url}")
    )
    monkeypatch.setenv("KBM_LEDSAS_RABBITMQ_URL", url)
    assert sender.main(["--timeout", "5"]) == 1
    out = capsys.readouterr()
    assert_no_password_piece(password, out.out + out.err)


@pytest.mark.parametrize("password", [p for p in _SYNTHETIC_PASSWORDS if re.search(r"[@/#?\\]", p)])
def test_a_url_that_cannot_be_read_safely_is_refused_before_connecting(
    monkeypatch, capsys, password
):
    _fake_aio_pika(monkeypatch)
    monkeypatch.setenv("KBM_LEDSAS_RABBITMQ_URL", _with_password(password))
    assert sender.main(["--timeout", "5"]) == 1
    out = capsys.readouterr()
    [line] = out.err.strip().splitlines()
    assert line.startswith("error: KBM_LEDSAS_RABBITMQ_URL cannot be read safely"), line
    assert "%2F" in line and "%40" in line and "urllib.parse.quote(password, safe='')" in line
    assert out.out == ""  # not even the masked "Broker:" line
    sys.modules["aio_pika"].connect.assert_not_called()


@pytest.mark.parametrize("password", _SYNTHETIC_PASSWORDS)
def test_no_password_piece_is_printed_against_an_unreachable_broker(tmp_path, password) -> None:
    """Run as written (the real client library) against a closed local port."""
    pytest.importorskip("aio_pika")
    import os
    import subprocess

    env = dict(os.environ, KBM_LEDSAS_RABBITMQ_URL=_with_password(password, port=1))
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_ROOT / "scripts" / "send_hello.py"), "--timeout", "5"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=tmp_path,
    )
    assert proc.returncode == 1, proc.stderr
    assert "Traceback" not in proc.stderr and proc.stderr.count("\n") == 1, proc.stderr
    assert_no_password_piece(password, proc.stdout + proc.stderr)


# ---------------------------------------------------------------------------
# sender: replies, --timeout, expiry of the command, SIGTERM
# ---------------------------------------------------------------------------


def _reply(monkeypatch, payload):
    async def fake(env, **kwargs):
        return {"envelope": {}, "payload": payload}

    monkeypatch.setattr(sender, "_publish_and_wait", fake)


def test_an_error_reply_is_one_error_line_and_exit_1(monkeypatch, capsys) -> None:
    _reply(
        monkeypatch, {"error": {"code": "Permanent", "message": "bad\nname", "retryable": False}}
    )
    assert sender.main(["--timeout", "5"]) == 1
    out = capsys.readouterr()
    assert out.err.strip().splitlines() == ["error: Permanent: bad name"]
    assert "greeting:" not in out.out


def test_a_result_with_its_own_error_key_is_not_an_error_reply() -> None:
    assert sender.reply_error({"error": "field x missing"}) is None
    assert sender.reply_error({"error": {"code": "X"}}) is None
    assert sender.reply_error(None) is None


def test_a_greeting_is_printed_and_exit_0(monkeypatch, capsys) -> None:
    _reply(monkeypatch, {"greeting": "hello Ada"})
    assert sender.main(["Ada", "--timeout", "5"]) == 0
    assert "greeting: hello Ada" in capsys.readouterr().out


def test_a_reply_cannot_drive_the_terminal(monkeypatch, capsys) -> None:
    # A name holding escape sequences comes back in the greeting.
    _reply(monkeypatch, {"greeting": "hello \x1b[2J\x1b]0;title\x07Ada"})
    assert sender.main(["--timeout", "5"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "greeting: hello \\x1b[2J\\x1b]0;title\\x07Ada" in out


def test_an_error_reply_cannot_drive_the_terminal(monkeypatch, capsys) -> None:
    _reply(
        monkeypatch,
        {"error": {"code": "Perm\x1b[31m", "message": "bad \x1b[2J", "retryable": False}},
    )
    assert sender.main(["--timeout", "5"]) == 1
    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert err.strip() == "error: Perm\\x1b[31m: bad \\x1b[2J"


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "1e300", "soon"])
def test_an_invalid_timeout_is_a_usage_error_and_nothing_is_sent(monkeypatch, value) -> None:
    fake = _fake_aio_pika(monkeypatch)
    with pytest.raises(SystemExit) as info:
        sender.main(["--timeout", value])
    assert info.value.code == 2
    sys.modules["aio_pika"].connect.assert_not_called()
    fake.channel.declare_queue.assert_not_called()


def test_the_command_expires_after_the_wait(monkeypatch) -> None:
    fake = _fake_aio_pika(monkeypatch)
    with pytest.raises(TimeoutError):
        _run(_publish_and_wait())
    cmd_ex = fake.channel.get_exchange.return_value
    message = cmd_ex.publish.await_args.args[0]
    assert message["expiration"] == 0.01


def test_the_broker_deletes_a_reply_topology_left_by_a_killed_run(monkeypatch) -> None:
    fake = _fake_aio_pika(monkeypatch)
    with pytest.raises(TimeoutError):
        _run(_publish_and_wait())
    queue_args = fake.channel.declare_queue.await_args.kwargs
    assert queue_args["durable"] is True and queue_args["auto_delete"] is False
    assert queue_args["arguments"] == {"x-expires": int((0.01 + 60) * 1000)}
    assert fake.channel.declare_exchange.await_args.kwargs["auto_delete"] is True


def test_sigterm_cleans_up_and_exits_143(monkeypatch, capsys) -> None:
    import os
    import signal

    cleaned = []

    async def killed(args):
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(5)
        finally:
            await asyncio.sleep(0)  # an await in the cleanup still runs
            cleaned.append(True)
        return 0

    monkeypatch.setattr(sender, "_run", killed)
    before = signal.getsignal(signal.SIGTERM)
    assert sender.main([]) == 143
    assert cleaned == [True]
    assert capsys.readouterr().err.strip() == "terminated"
    assert signal.getsignal(signal.SIGTERM) == before


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_the_service_logs_in_the_configured_format(log_format) -> None:
    import json
    import os
    import subprocess

    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(EXAMPLE_ROOT / 'main.py')!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "m.logger.info('Greeting requested', extra={'correlation_id': 'corr-7'})\n"
        "m.logger.info('No command')\n"
    )
    # A local time zone far from UTC: the records must still be in UTC.
    env = dict(os.environ, KBM_LEDSAS_LOG_FORMAT=log_format, TZ="America/New_York")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    [line] = [ln for ln in r.stderr.splitlines() if "Greeting requested" in ln]
    [plain] = [ln for ln in r.stderr.splitlines() if "No command" in ln]
    if log_format == "json":
        record = json.loads(line)
        assert record["message"] == "Greeting requested"
        assert record["correlation_id"] == "corr-7"
        return
    # UTC ISO time with a Z (as in the SDK's records), the level, the logger,
    # the message, then the correlation id when the record has one.
    stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z"
    assert re.fullmatch(stamp + r" INFO m: Greeting requested \[corr=corr-7\]", line), line
    assert re.fullmatch(stamp + r" INFO m: No command", plain), plain
    from datetime import UTC, datetime

    written = datetime.strptime(line[:23], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=UTC)
    assert abs((datetime.now(UTC) - written).total_seconds()) < 120, line


# ---------------------------------------------------------------------------
# the example's own files
# ---------------------------------------------------------------------------

COMPOSE = EXAMPLE_ROOT / "deploy" / "local" / "docker-compose.yml"


def _compose_services() -> dict[str, str]:
    """service name -> its block of the compose file (two-space indented YAML)."""
    text = COMPOSE.read_text(encoding="utf-8")
    body = re.search(r"^services:\n(.*?)(?=^\S|\Z)", text, re.M | re.S).group(1)
    return dict(re.findall(r"^  ([A-Za-z0-9_-]+):\n((?:^(?:    .*|\s*)\n)*)", body, re.M))


def test_compose_host_ports_are_overridable() -> None:
    published = [
        port
        for block in _compose_services().values()
        for port in re.findall(r'^\s+- "([^"]+)"', block.split("ports:", 1)[1], re.M)
        if "ports:" in block
    ]
    published = [p for p in published if re.match(r"[0-9]|\$", p)]
    assert len(published) >= 3
    for port in published:
        assert re.fullmatch(r"127\.0\.0\.1:\$\{[A-Z_]+:-[0-9]+\}:[0-9]+", port), port


def test_compose_images_are_pinned_by_digest() -> None:
    # A moving tag gives each machine (and each day) another image.
    images = re.findall(r"^\s+image: (\S+)\s*$", COMPOSE.read_text(encoding="utf-8"), re.M)
    assert len(images) >= 2
    for image in images:
        assert re.fullmatch(r"[^@\s]+:[0-9][^@\s]*@sha256:[0-9a-f]{64}", image), image
        assert "-management-alpine@" not in image or re.search(
            r":[0-9]+\.[0-9]+\.[0-9]+-", image
        ), image


def test_compose_names_follow_the_project() -> None:
    # Fixed container and volume names allow one stack per Docker
    # host; "docker compose -p <name>" must be enough for a second one.
    text = COMPOSE.read_text(encoding="utf-8")
    assert "container_name:" not in text
    volumes = re.search(r"^volumes:\n(.*?)(?=^\S|\Z)", text, re.M | re.S).group(1)
    assert "name:" not in volumes, volumes
    networks = re.search(r"^networks:\n(.*?)(?=^\S|\Z)", text, re.M | re.S).group(1)
    for name in re.findall(r"^\s+name: (\S+)\s*$", networks, re.M):
        assert re.fullmatch(r"\$\{HELLO_WORLD_NETWORK:-[a-z0-9-]+\}", name), name


def test_compose_project_has_its_own_name() -> None:
    # Without a top-level name Compose names the project after its directory,
    # "local", which an unrelated project kept in a directory of that name shares.
    names = re.findall(r"^name: (\S+)\s*$", COMPOSE.read_text(encoding="utf-8"), re.M)
    assert names == ["hello-world"], names


def test_azurite_writes_into_its_volume() -> None:
    blocks = [b for b in _compose_services().values() if "azurite" in b]
    assert blocks
    for block in blocks:
        if re.search(r"^\s+- [A-Za-z0-9_-]+:/data\s*$", block, re.M):
            command = re.search(r"^\s+command: (.+)$", block, re.M).group(1)
            assert re.search(r"(?:-l|--location) /data\b", command), command


def test_dockerignore_keeps_local_files_out_of_the_build_context() -> None:
    lines = (EXAMPLE_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for entry in (".env", ".env.*", ".venv/", "!.env.example", "tests/", "scripts/", ".git/"):
        assert entry in lines, entry


def test_build_command_message_shape() -> None:
    msg = sender.build_command_message(
        reply_to="reply-ex-hello-abc123",
        idempotency_key="hello-20260102T030405Z",
        name="Ada",
        correlation_id="corr-123",
    )
    env = msg["envelope"]
    assert env["type"] == "command"
    assert env["name"] == "SayHello"
    assert env["schema_version"] == "1.0"
    assert env["reply_to"] == "reply-ex-hello-abc123"
    assert env["correlation_id"] == "corr-123"
    assert env["idempotency_key"] == "hello-20260102T030405Z"
    # message_id / trace_id auto-filled with UUIDs.
    assert env["message_id"] and env["trace_id"]
    assert msg["payload"] == {"name": "Ada"}


def test_build_command_message_omits_name_when_unset() -> None:
    msg = sender.build_command_message(
        reply_to="reply-ex-hello-abc123",
        idempotency_key="hello-20260102T030405Z",
    )
    assert msg["payload"] == {}


def test_env_defaults() -> None:
    env = sender.Env(environ={})  # no env vars -> documented defaults
    assert env.service_name == "hello-world"
    assert env.tenant is None
    assert env.command_exchange == "cmd.hello-world.v1"


def test_env_overrides() -> None:
    env = sender.Env(
        environ={
            "KBM_LEDSAS_SERVICE_NAME": "Svc",
            "KBM_LEDSAS_TENANT": "acme",
        }
    )
    assert env.command_exchange == "cmd.acme.Svc.v1"


def test_env_blank_tenant_means_no_tenant() -> None:
    env = sender.Env(environ={"KBM_LEDSAS_TENANT": ""})
    assert env.tenant is None
    assert env.command_exchange == "cmd.hello-world.v1"


# ---------------------------------------------------------------------------
# sender envelope drives the real handler (no broker)
# ---------------------------------------------------------------------------


def test_sender_message_drives_real_handler() -> None:
    msg = sender.build_command_message(
        reply_to="reply-ex-hello-test",
        idempotency_key=sender.build_idempotency_key(),
        name="LEDSAS",
    )
    result = _run(hello_main.say_hello(_ctx(), msg["payload"]))
    assert result == {"greeting": "hello LEDSAS"}


def test_compose_header_names_every_port_variable() -> None:
    # The header comment's example command moves every published port.
    compose = COMPOSE.read_text(encoding="utf-8")
    header = compose.split("\nservices:", 1)[0]
    variables = re.findall(r"\$\{([A-Z_]+):-[0-9]+\}", compose)
    assert len(variables) >= 3
    for var in variables:
        assert f"{var}=" in header, var


def test_pytest_ini_makes_the_example_its_own_test_root() -> None:
    import configparser

    ini = configparser.ConfigParser()
    ini.read(EXAMPLE_ROOT / "pytest.ini")
    assert ini.get("pytest", "testpaths").split() == ["tests"]
