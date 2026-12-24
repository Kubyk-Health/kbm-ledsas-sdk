# KeborMed LEDSAS SDK (Python)

[![CI](https://github.com/Kubyk-Health/kbm-ledsas-sdk/actions/workflows/ci.yml/badge.svg)](https://github.com/Kubyk-Health/kbm-ledsas-sdk/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/kbm-ledsas-sdk.svg)](https://pypi.org/project/kbm-ledsas-sdk/)
[![Python versions](https://img.shields.io/pypi/pyversions/kbm-ledsas-sdk.svg)](https://pypi.org/project/kbm-ledsas-sdk/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/LICENSE)

A Python SDK for building **LEDSAS** (Local External Data Sources Action Service)
data-processing services. You write async handlers; the SDK consumes command messages from
**RabbitMQ**, runs your handler, reads and writes **Azure Blob Storage**, and replies to the
caller. It handles acknowledgement, retries, timeouts, dead-lettering, structured logging and
health endpoints.

## Features

- **Handlers** registered with `@app.handler`, run with bounded concurrency.
- **Blob helpers**: `download_bytes/text/json/stream`, `upload_bytes/text/json/stream`.
- **Typed models** (Pydantic v2) for envelopes and blob references.
- **Health & readiness** endpoints (`/health`, `/ready`, `/livez`, `/readyz`).
- **Type hints** (`py.typed`) on the public API, Python 3.11+.

## Installation

In a virtual environment (the Python of Homebrew and of current Linux distributions refuses
`pip install` outside one):

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install kbm-ledsas-sdk
```

Requires Python 3.11 or newer (tested on 3.11 to 3.15): if `python3 --version` prints an older
version, use a newer interpreter in the first line (`python3.11 -m venv .venv`, for example). The
quickstart below runs in a shell where this environment is active (`. .venv/bin/activate`). From a
clone: `pip install -e ".[dev]"`.

## Quickstart

Save this as `my_service.py`:

```python
import logging
import os
import time
from typing import Any

import kbm_ledsas_sdk
from kbm_ledsas_sdk import ExecutionContext, ServiceApp, errors
from kbm_ledsas_sdk.models import BlobRef

# Your own records as JSON, like the SDK's (with every extra= field), or as text with
# KBM_LEDSAS_LOG_FORMAT=text: UTC time with a Z, as the SDK's text records (no extra= fields).
handler = logging.StreamHandler()
if os.environ.get("KBM_LEDSAS_LOG_FORMAT", "").strip().strip("\"'").lower() == "text":
    text = logging.Formatter(
        "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S"
    )
    text.converter = time.gmtime
    handler.setFormatter(text)
else:
    handler.setFormatter(kbm_ledsas_sdk.json_log_formatter())
logging.basicConfig(level=logging.INFO, handlers=[handler])

app = ServiceApp(service_name="csv-processor")

# Callers choose the blob URIs: read only from the input container, write only where you decide.
INPUT_CONTAINER = "test-container"
RESULTS_CONTAINER = "results"


@app.handler("ProcessCSV")
async def handle(ctx: ExecutionContext, req: dict[str, Any]) -> dict[str, Any]:
    csv_uri = req.get("csv_uri")
    if not csv_uri:
        # The caller sees user_message, the log the first argument. With no user_message the
        # caller sees the first argument too, or a generic text if KBM_LEDSAS_GENERIC_ERRORS=true.
        raise errors.Permanent(
            "Validation: csv_uri missing",
            user_message="csv_uri is required",
        )
    # Parse with BlobRef, never by hand: a versioned blob's URI ends in ?versionId=...
    if BlobRef.from_uri(csv_uri).container != INPUT_CONTAINER:
        raise errors.Permanent(
            "Validation: csv_uri outside the input container",
            user_message=f"csv_uri must be in the {INPUT_CONTAINER} container",
        )

    text = await ctx.blob.download_text(csv_uri)
    out = await ctx.blob.upload_json(
        container=RESULTS_CONTAINER,
        obj={"rows": max(len(text.splitlines()) - 1, 0)},  # rows below the header line
        # idempotency_key + overwrite=True: a redelivery overwrites the same blob.
        path=f"result-{ctx.idempotency_key}.json",
        overwrite=True,
    )
    return {"result_uri": out.uri}


# Optional extra health check (the SDK has defaults). Do warm-up work before app.run().
@app.liveness_check("worker_alive")
def _() -> bool:
    return True


if __name__ == "__main__":
    app.run()
```

The handler reads only from `INPUT_CONTAINER` and writes only to `RESULTS_CONTAINER`: anyone who
can publish a command chooses the blob URIs in it. To hold every handler to a fixed set of
containers, also set `KBM_LEDSAS_ALLOWED_CONTAINERS` (for example `test-container,results`). It
limits what the service's storage credential is used for; it does not authenticate callers. See
"Security model" in the
[API reference](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/docs/SDK_API_REFERENCE.md#security-model).

Run it against a local RabbitMQ and Azurite (the Azure Blob Storage emulator), from the directory
where you saved `my_service.py`, in a shell where the virtual environment of "Installation" is
active:

```bash
# Both images pinned by tag and digest (Docker uses the digest): the same images on every machine.
docker run -d --name ledsas-quickstart-rabbitmq -p 127.0.0.1:5672:5672 \
  rabbitmq:4.1.8-management-alpine@sha256:0536ef62227b73fa6930a8533b96f1f957a638010a5e04f3e770ba74c646dbf9
docker run -d --name ledsas-quickstart-azurite -p 127.0.0.1:10000:10000 \
  mcr.microsoft.com/azure-storage/azurite:3.34.0@sha256:0a47e12e3693483cef5c71f35468b91d751611f172d2f97414e9c69113b106d9 \
  azurite-blob --blobHost 0.0.0.0 --skipApiVersionCheck --disableTelemetry
# Wait until RabbitMQ has started (at most 2 minutes; stops at once if the container is not running):
for i in $(seq 60); do
  docker logs ledsas-quickstart-rabbitmq 2>&1 | grep -q "Server startup complete" && break
  [ "$(docker inspect -f '{{.State.Running}}' ledsas-quickstart-rabbitmq)" = true ] || break
  sleep 2
done

# Azurite's documented development account (devstoreaccount1) and its
# well-known public key: not a secret, it only works against the emulator.
export KBM_LEDSAS_RABBITMQ_URL="amqp://guest:guest@127.0.0.1:5672/"
export KBM_LEDSAS_BLOB_CONN_STRING="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"
# Commands up to 1 MiB (the default, 16 MiB, lets ten parsed commands take about 4 GiB of memory):
# send large data as blobs.
export KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576
python my_service.py
```

If a `docker run` reports a port already in use, stop what listens on it (or map another host
port and use it in the URL or the `BlobEndpoint`). Remove the two containers afterwards with
`docker rm -f -v ledsas-quickstart-rabbitmq ledsas-quickstart-azurite`. The health endpoints are
at `http://127.0.0.1:8090/health` and `/ready`.

### Send it a command

Save this as `send_command.py` and run it with `python send_command.py` in a second shell, with
the virtual environment active (`. .venv/bin/activate`) and the same `export` lines, while
`my_service.py` runs. It creates the `test-container` and `results` containers, uploads
`test-container/sample.csv`, publishes `ProcessCSV` to the exchange `cmd.csv-processor.v1` with a
reply exchange of its own (bound for routing key `response`), prints the reply and deletes the
reply exchange and queue (also on Ctrl+C or a kill). If an `export` line was not run in this
shell, the service is not running (a stopped service leaves its exchange and queue on the broker:
the script checks that something consumes the queue, for up to 5 seconds), or it replies with an
error, the script prints one `error:` line and exits with status 1. It reads the two settings as
the service does: surrounding spaces and one matched pair of quotes around a value are removed.

```python
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import uuid
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit

import aio_pika
from aio_pika.exceptions import AMQPError, ChannelNotFoundEntity
from azure.core.exceptions import AzureError
from azure.storage.blob import BlobServiceClient

CSV = "name,value\na,1\nb,2\n"
# Seconds to wait for the reply, also the command's expiration, which a retry does not reset.
# 60 covers storage that refuses the connection (the reply after about 40-50 s). A storage host
# that stops resolving takes about 100 s and one that does not answer about 3 minutes: raise it
# for those (for example to 240), or the command is dead-lettered between two attempts, unanswered.
WAIT = 60
logging.getLogger("aiormq").setLevel(logging.CRITICAL)  # errors are reported below
logging.getLogger("aio_pika").setLevel(logging.CRITICAL)


def printable(value: object) -> str:
    """One line of plain text: control characters (a terminal escape sequence) shown escaped."""
    text = " ".join(str(value).split())
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def setting(name: str) -> str:
    """The value as the SDK reads it: surrounding spaces and one matched pair of quotes removed."""
    value = os.environ.get(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def broker_of(url: str) -> str:
    """The broker as host:port, for messages: never a piece of the user name or password."""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.lower() not in ("amqp", "amqps"):
        sys.exit(
            "error: KBM_LEDSAS_RABBITMQ_URL must start with amqp:// or amqps:// (any letter case)"
        )
    credentials, _, host_port = rest.rpartition("@")
    if any(c in credentials for c in "@/#?\\"):  # written as is, part of it would be read as the host
        sys.exit(
            "error: percent-encode the user name and password in KBM_LEDSAS_RABBITMQ_URL ('@' -> %40,"
            " '/' -> %2F, '#' -> %23, '?' -> %3F, '\\' -> %5C): urllib.parse.quote(password, safe='')"
        )
    try:
        parts = urlsplit("//" + host_port)
        port = parts.port or (5671 if url.lower().startswith("amqps:") else 5672)
    except ValueError:
        sys.exit("error: KBM_LEDSAS_RABBITMQ_URL has a host or port that cannot be read")
    if not parts.hostname:
        sys.exit("error: KBM_LEDSAS_RABBITMQ_URL names no host (amqp://user:password@host:5672/)")
    return f"{parts.hostname}:{port}"


async def main() -> None:
    # A kill cleans up like Ctrl+C (not on Windows). The task is always set inside asyncio.run().
    task = asyncio.current_task()
    if task is not None:
        with contextlib.suppress(NotImplementedError):
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    for name in ("KBM_LEDSAS_RABBITMQ_URL", "KBM_LEDSAS_BLOB_CONN_STRING"):
        if not setting(name):
            sys.exit(f"error: {name} is not set: run the export lines of the quickstart in this shell")
    url = setting("KBM_LEDSAS_RABBITMQ_URL")
    broker = broker_of(url)
    try:
        connection = await aio_pika.connect(url, timeout=10)
    except aio_pika.exceptions.ProbableAuthenticationError:
        sys.exit(f"error: the broker at {broker} refused the user name or password")
    except (aio_pika.exceptions.AMQPConnectionError, OSError, TimeoutError) as error:
        sys.exit(f"error: cannot connect to the broker at {broker} ({type(error).__name__})")
    except AMQPError as error:
        sys.exit(
            f"error: the broker closed the connection during the handshake ({type(error).__name__}):"
            " most often a virtual host that does not exist; check KBM_LEDSAS_RABBITMQ_URL"
        )
    except Exception as error:  # the class only: the client library's text can quote the URL
        sys.exit(f"error: cannot connect to the broker at {broker} ({type(error).__name__})")
    async with connection:
        channel = await connection.channel()
        try:
            command_exchange = await channel.get_exchange("cmd.csv-processor.v1", ensure=True)
        except ChannelNotFoundEntity:
            sys.exit("error: no exchange cmd.csv-processor.v1: start my_service.py first")
        # A stopped service leaves its exchange and queue: check that something consumes the queue,
        # for up to 5 s (a service started a moment before), each look on a channel of its own (a
        # missing queue closes the channel it is looked up on).
        loop = asyncio.get_running_loop()
        give_up = loop.time() + 5
        while True:
            check = await connection.channel()
            try:
                queue = await check.declare_queue("queue.csv-processor.v1", passive=True)
                consumers, missing = queue.declaration_result.consumer_count, False
            except ChannelNotFoundEntity:
                consumers, missing = 0, True
            finally:
                if not check.is_closed:
                    await check.close()
            if consumers:
                break
            if loop.time() >= give_up:
                if missing:
                    sys.exit("error: no queue queue.csv-processor.v1: start my_service.py first")
                sys.exit("error: my_service.py is not running (nothing consumes queue.csv-processor.v1)")
            await asyncio.sleep(0.5)
        # One quick retry and short timeouts: storage that cannot be reached fails in seconds.
        blobs = BlobServiceClient.from_connection_string(
            setting("KBM_LEDSAS_BLOB_CONN_STRING"),
            retry_total=1,
            initial_backoff=1,
            connection_timeout=5,
            read_timeout=10,
        )
        for name in ("test-container", "results"):
            container = blobs.get_container_client(name)
            if not container.exists():
                container.create_container()
        blobs.get_blob_client("test-container", "sample.csv").upload_blob(CSV, overwrite=True)

        correlation_id = str(uuid.uuid4())
        reply_exchange = f"reply-ex-quickstart-{uuid.uuid4().hex[:8]}"
        # Should the script be killed outright, the broker deletes the queue WAIT + 60 s
        # after its last use, and the auto_delete exchange with it.
        rq = await channel.declare_queue(
            f"{reply_exchange}-q", durable=True, arguments={"x-expires": (WAIT + 60) * 1000}
        )
        rx = None
        reply: dict[str, Any] | None = None
        try:
            rx = await channel.declare_exchange(
                reply_exchange, aio_pika.ExchangeType.TOPIC, durable=True, auto_delete=True
            )
            await rq.bind(rx, routing_key="response")
            envelope = {
                "schema_version": "1.0",
                "type": "command",
                "name": "ProcessCSV",
                "message_version": "1.0",
                "message_id": str(uuid.uuid4()),
                "correlation_id": correlation_id,
                "idempotency_key": f"quickstart-{uuid.uuid4().hex}",
                "sent_at": datetime.now(UTC).isoformat(),
                "trace_id": str(uuid.uuid4()),
                "reply_to": reply_exchange,
            }
            body = {"envelope": envelope, "payload": {"csv_uri": "azblob://test-container/sample.csv"}}
            await command_exchange.publish(
                aio_pika.Message(
                    json.dumps(body).encode(),
                    content_type="application/json",
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,  # kept over a broker restart
                    expiration=WAIT,
                ),
                routing_key="command",
            )
            try:
                async with rq.iterator(timeout=WAIT) as replies:
                    async for message in replies:
                        async with message.process():
                            received: dict[str, Any] = json.loads(message.body)
                        if received["envelope"].get("correlation_id") == correlation_id:
                            reply = received
                            break
            except TimeoutError:
                sys.exit(
                    f"error: no reply within {WAIT} s (is my_service.py running, and "
                    "are the broker and storage reachable? The command expired with the wait: "
                    "if it was still being retried, it is in the service's dead-letter queue)"
                )
        finally:
            await rq.delete(if_unused=False, if_empty=False)
            if rx is not None:
                await rx.delete()
    if reply is None:  # the reply queue went away before the reply came
        sys.exit("error: the reply queue was closed before the reply arrived")
    failure = reply["payload"].get("error")
    if isinstance(failure, dict) and {"code", "message", "retryable"} <= failure.keys():
        fields = cast(dict[str, object], failure)  # a JSON object: its keys are str
        sys.exit(f"error: {printable(fields['code'])}: {printable(fields['message'])}")
    print(printable(reply["payload"]))  # {'result_uri': 'azblob://results/result-...json'}


try:
    asyncio.run(main())
except AzureError as error:  # the class only: a storage error's text can quote a request URL
    sys.exit(f"error: storage: {type(error).__name__} (is KBM_LEDSAS_BLOB_CONN_STRING right?)")
except (AMQPError, OSError, LookupError, ValueError) as error:
    sys.exit(f"error: {type(error).__name__}: {error}")
except (KeyboardInterrupt, asyncio.CancelledError):
    sys.exit("interrupted")
```

## Local development

The example service in
[`examples/hello_world_service/`](https://github.com/Kubyk-Health/kbm-ledsas-sdk/tree/v0.3.7/examples/hello_world_service) has a handler, a
sender, tests, a `Dockerfile` and a local stack. These are the steps of its README's
["Run it locally"](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/examples/hello_world_service/README.md#run-it-locally),
which also covers the tests, the container image and stopping the stack. The packages on PyPI do
not include the example: take it from the release's source archive, as below.
From a clone of this repository, `cd examples/hello_world_service` instead of the first two lines,
and install the SDK from the clone with `.venv/bin/pip install -e ../..`:

```bash
curl -L https://github.com/Kubyk-Health/kbm-ledsas-sdk/archive/refs/tags/v0.3.7.tar.gz | tar -xz
cd kbm-ledsas-sdk-0.3.7/examples/hello_world_service
cd deploy/local && docker compose up -d --wait && cd ../..      # RabbitMQ + Azurite, healthy
PY=python3                   # a Python 3.11 or newer: python3, python3.12, python3.13, ...
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11) and "error: needs Python 3.11 or newer")'
"$PY" -m venv .venv
.venv/bin/pip install kbm-ledsas-sdk==0.3.7
cp .env.example .env                                            # the local settings
(set -a; . ./.env; set +a; exec .venv/bin/python main.py)       # the service, with .env loaded
```

and, in a second shell in the same directory:

```bash
(set -a; . ./.env; set +a; exec .venv/bin/python scripts/send_hello.py Ada)   # ends with "greeting: hello Ada"
```

## Container base image

[`ghcr.io/kebormed/kbm-ledsas-base-direct`](https://github.com/orgs/KeborMed/packages/container/package/kbm-ledsas-base-direct)
is Python 3.11 on Alpine Linux with `kbm-ledsas-sdk` of the tag's version installed and pinned
(`PIP_CONSTRAINT`), running as `kbmuser` (uid 1000) in `/app`. Build on `<version>-current`, which
moves to each security rebuild of that SDK version; to freeze one image, pin it by digest
(`...:0.3.7-current@sha256:<digest>`); with a digest pin, moving to another SDK version means
changing the digest as well as the tag (Docker uses the digest and ignores the tag, so the old
image and its SDK stay). The minimal shape of an image for the quickstart's `my_service.py`, next
to a `requirements.txt` with your service's own dependencies (empty for the quickstart). It is
the shape of the example's
[`Dockerfile`](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/examples/hello_world_service/Dockerfile),
which explains each step. The `LABEL` step sets the labels the image would inherit from the base
image (they describe the base image) to empty values (the keys stay, with `""`): add your
service's own there.

```dockerfile
FROM ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current
LABEL org.opencontainers.image.title="" \
      org.opencontainers.image.description="" \
      org.opencontainers.image.version="" \
      org.opencontainers.image.revision="" \
      org.opencontainers.image.created="" \
      org.opencontainers.image.licenses="" \
      org.opencontainers.image.url="" \
      org.opencontainers.image.documentation="" \
      org.opencontainers.image.source="" \
      org.opencontainers.image.vendor=""
# Commands up to 1 MiB, as in the quickstart (the default, 16 MiB, lets ten parsed commands take
# about 4 GiB of memory): `docker run -e` or `--env-file` overrides it.
ENV KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576
WORKDIR /app
USER root
# /app and the code stay root's: the service cannot change them.
RUN chown root:root /app && chmod 0755 /app
COPY requirements.txt .
RUN PIP_ROOT_USER_ACTION=ignore pip install --no-cache-dir -r requirements.txt && pip check
COPY my_service.py .
# Remove pip, needed only to build; fail the build if a copy is left.
RUN PIP_ROOT_USER_ACTION=ignore python -m pip uninstall --yes pip \
 && ! python -c "import pip" 2>/dev/null \
 && ! find / -xdev \( -path '*/site-packages/pip' -o -name 'pip-*.dist-info' \) -print | grep .
USER 1000:1000
# The health server's port (KBM_LEDSAS_HEALTH_PORT). EXPOSE does not publish it by itself:
# `docker run -p 8090:8090` publishes it, and so does `-P`. It stays unreachable from outside the
# container while KBM_LEDSAS_HEALTH_HOST is the default 127.0.0.1 (set 0.0.0.0 for such probes).
EXPOSE 8090
CMD ["python", "my_service.py"]
```

- Keep every `pip` command above the step that removes pip, and install into the base image's
  Python, not a virtual environment: a virtual environment gets its own pip, which that step does
  not remove, so its check fails the build. The base image keeps `setuptools`, `wheel` and Python's
  bundled `ensurepip`, which holds the same pip and setuptools releases the image installs
  (pip 26.3.1 or later and setuptools 84.2.1 or later). Like any Alpine image, it also has the
  package manager `apk` (it installs only as root) and BusyBox's tools, `wget` and
  `nc` among them.
- Never list `kbm-ledsas-sdk` in your `requirements.txt`: the image pins its SDK version.
- Alpine uses musl libc: packages without `musllinux` wheels (torch, onnxruntime, ...) do not install.
- In a container, point the broker and storage at reachable hosts, use `amqps://` off loopback
  (or `KBM_LEDSAS_ALLOW_INSECURE_AMQP=1` on a local Docker network), and set
  `KBM_LEDSAS_HEALTH_HOST=0.0.0.0` for probes from outside.
- Set `docker stop -t`, Compose `stop_grace_period` or Kubernetes `terminationGracePeriodSeconds`
  above your longest handler run.
- A failed start (for example the broker not reachable) exits with code 1 and is not retried: run
  the service under a restart policy (`docker run --restart on-failure`, Compose
  `restart: on-failure`, Kubernetes `restartPolicy`).
- Under a memory limit, keep `KBM_LEDSAS_MAX_PAYLOAD_BYTES` low (the image above sets `1048576`;
  send large data as blob references) or lower `KBM_LEDSAS_PREFETCH`: the defaults allow about
  4 GiB of parsed command bodies, and a start under a smaller limit logs a WARNING.

**Pin the base image by digest yourself.** To build the same image every time, ask the registry
which image the tag names now and put its digest in the `FROM` line:

```bash
docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current \
  --format '{{.Manifest.Digest}}'; echo        # prints sha256:<digest>
```

```dockerfile
FROM ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current@sha256:<digest>
```

That digest names the multi-platform image (`linux/amd64` and `linux/arm64`). A pinned build no
longer picks up the security rebuilds by itself: move the digest when one is published. A
dependency bot can propose the new digest: Renovate (its `dockerfile` manager) and Dependabot
(`package-ecosystem: "docker"`) read a `FROM <image>:<tag>@sha256:<digest>` line. Check what yours
proposes for this tag scheme before you rely on it (it may also offer the tag of a newer SDK
version), and review each change like any upgrade: a change of the version in the tag changes the
SDK version.

[COMPATIBILITY.md](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/COMPATIBILITY.md#container-base-image) lists the tags and digests. An image is
published after its release is tagged, so its digest is recorded in COMPATIBILITY.md on the
repository's default branch, and `docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct:<tag>`
shows the digest of any tag.

## Configuration

Environment variables; the
[API reference](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/docs/SDK_API_REFERENCE.md#environment-variables) has the complete
list. A `KBM_LEDSAS_*` variable the SDK does not know is reported at startup.

| Variable | Description | Default |
|----------|-------------|---------|
| `KBM_LEDSAS_RABBITMQ_URL` | Broker URL (`amqp://` or `amqps://`) | *(required)* |
| `KBM_LEDSAS_BLOB_CONN_STRING` | Storage connection string (`AccountKey` or `SharedAccessSignature`) | *(required)* |
| `KBM_LEDSAS_SERVICE_NAME` | Overrides `ServiceApp(service_name=...)`, which names the exchange and queue | *(optional)* |
| `KBM_LEDSAS_TENANT` | Tenant, part of the exchange and queue names | *(optional)* |
| `KBM_LEDSAS_ALLOWED_CONTAINERS` | Containers `ctx.blob` may use; others raise `errors.ContainerNotAllowed` | *(unset: no restriction)* |
| `KBM_LEDSAS_CONTAINER` | Informational only (logged); uploads always take a `container` | `dev` |
| `KBM_LEDSAS_PREFETCH` | AMQP prefetch count | `10` |
| `KBM_LEDSAS_CONCURRENCY` | Maximum concurrent handlers | `4` |
| `KBM_LEDSAS_HANDLER_TIMEOUT` | Per-handler timeout in seconds (`0` off) | `1800` |
| `KBM_LEDSAS_MAX_RETRIES` | Retries before a command is dead-lettered | `3` |
| `KBM_LEDSAS_GENERIC_ERRORS` | `true`: callers get a generic message unless `user_message` is set | `false` |
| `KBM_LEDSAS_CONNECT_TIMEOUT` | Seconds for one broker connection attempt | `15` |
| `KBM_LEDSAS_HEARTBEAT` | AMQP heartbeat in seconds (`0` off); run blocking work with `asyncio.to_thread` | `60` |
| `KBM_LEDSAS_LOG_LEVEL` | Log level | `INFO` |
| `KBM_LEDSAS_LOG_FORMAT` | `json` or `text` | `json` |
| `KBM_LEDSAS_DEBUG` | `1`: a configuration error prints its traceback | `0` |
| `KBM_LEDSAS_HEALTH_HOST` | Health server bind address | `127.0.0.1` |
| `KBM_LEDSAS_HEALTH_PORT` | Health server port (`0` off) | `8090` |
| `KBM_LEDSAS_HEALTH_VERBOSE` | `true`: health bodies name the service, version and each check (for development) | `false` |
| `KBM_LEDSAS_MAX_PAYLOAD_BYTES` | Largest command body accepted and reply sent, in bytes (`0` off) | `16777216` |
| `KBM_LEDSAS_ALLOW_INSECURE_AMQP` | `1`: cleartext `amqp://` to a host other than `localhost`, `127.0.0.1` or `::1`, and `no_verify_ssl`, give a WARNING instead of stopping the start | `0` |
| `KBM_LEDSAS_DEPLOYMENT_ID` | `deployment_id` in `/health` and `/ready` and on the start log record (`Starting <service> service`; other records do not carry it; it is an INFO record, so with `KBM_LEDSAS_LOG_LEVEL=WARNING` the log carries none: read it from `/health`); wins over its older alias `KBM_LASTCOMMITID`. The SDK sets neither | *(optional)* |
| `KBM_LASTCOMMITID` | Older alias of `KBM_LEDSAS_DEPLOYMENT_ID`, read only when that is unset or blank | *(optional)* |

## Documentation

- [Upgrade guide](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/UPGRADING.md): what to do when upgrading (start here)
- [API reference](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/docs/SDK_API_REFERENCE.md), including the
  [security model](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/docs/SDK_API_REFERENCE.md#security-model)
- [Changelog](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/CHANGELOG.md)
- [Compatibility](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/COMPATIBILITY.md)
- [Example service](https://github.com/Kubyk-Health/kbm-ledsas-sdk/tree/v0.3.7/examples/hello_world_service)

These documents and the example service are in the GitHub repository, at this release's tag. The
packages on PyPI do not include them: they carry the SDK's source, this page and the license files.

## Support

Ask questions and report bugs in
[GitHub Issues](https://github.com/Kubyk-Health/kbm-ledsas-sdk/issues). Do not report a security problem there: see the
next section.

## Contributing, security and license

See [CONTRIBUTING.md](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/CONTRIBUTING.md) (commits need a DCO sign-off) and the
[Code of Conduct](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/CODE_OF_CONDUCT.md). Report vulnerabilities privately, never in a
public issue: see [SECURITY.md](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/SECURITY.md).

Licensed under the [Apache License 2.0](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/LICENSE). Copyright © 2025-2026 KeborMed,
which maintains the SDK under the [Kubyk-Health](https://github.com/Kubyk-Health) GitHub
organization. Third-party licenses: [THIRD_PARTY_NOTICES.txt](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/v0.3.7/THIRD_PARTY_NOTICES.txt).
