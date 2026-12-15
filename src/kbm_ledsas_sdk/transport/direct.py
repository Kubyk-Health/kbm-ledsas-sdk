"""
Direct transport implementation using RabbitMQ and Azure Blob Storage.

The SDK connects to RabbitMQ for command/response messaging and to Azure
Blob Storage for blob operations.
"""

import asyncio
import inspect
import logging
import re
import socket
import ssl
from collections.abc import AsyncIterator
from typing import NoReturn
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import aio_pika
import aiormq.exceptions

from kbm_ledsas_sdk.amqp.consumer import (
    BROKER_UNREACHABLE_ERRORS,
    AMQPConsumer,
    BrokerNotReachable,
    BrokerShutdownGuard,
    await_bounded,
    is_broker_unreachable,
)
from kbm_ledsas_sdk.amqp.publisher import AMQPPublisher, _is_unroutable_return
from kbm_ledsas_sdk.amqp.topology import declare_topology
from kbm_ledsas_sdk.blob.azure_client import AzureBlobClient
from kbm_ledsas_sdk.blob.direct_operations import DirectBlobOperations
from kbm_ledsas_sdk.blob.operations import BlobOperations
from kbm_ledsas_sdk.models.messages import Command, Response, Status
from kbm_ledsas_sdk.runtime.limits import INLINE_REPLY_MAX_BYTES
from kbm_ledsas_sdk.runtime.security import (
    AMBIGUOUS_HOST_TEXT,
    CLIENT_LIBRARY_REFUSED_TEXT,
    check_client_library_reads,
    check_tls_files,
    client_library_host,
    has_at_after_first_slash,
    hide_ambiguous_url_fragments,
    redacted,
)
from kbm_ledsas_sdk.runtime.security import (
    check_transport_security as _check_transport_security,
)
from kbm_ledsas_sdk.runtime.security import (
    scrub_url_credentials as _scrub_url_credentials,
)
from kbm_ledsas_sdk.runtime.security import (
    url_heartbeat as _url_heartbeat,
)
from kbm_ledsas_sdk.transport.base import (
    ERROR_REPLY_SENT,
    DeliveryLost,
    Transport,
    TransportUnavailable,
)
from kbm_ledsas_sdk.utils import amqp_text as _amqp_text
from kbm_ledsas_sdk.utils.logging import (
    _command_fields,
    masked_logger,
    register_connection_secrets,
    unwatch_broker_outages,
    watch_broker_outages,
)

logger: logging.Logger = masked_logger(__name__)

# The URL-security check and credential scrubber
# now live in ``kbm_ledsas_sdk.runtime.security`` so SDKConfig's
# model_validator can call them at config-load time — well before the
# AzureBlobClient is constructed. Re-exported here under the private
# underscore names so any external test code that imported
# ``_check_transport_security`` / ``_scrub_url_credentials`` from this
# module keeps working unchanged.

_URL_USERINFO = re.compile(r"(\w+://)[^/\s@]+@")


# An object repr a client library quotes in an exception's text, for
# example aiormq's RuntimeError('<Connection: "amqp://user:******@host:5672/"
# at 0x10a7d9860> closed') when a publish meets a closed connection: it
# holds the broker URL (user name included) and a memory address.
_OBJECT_REPR = re.compile(r"<([A-Za-z_][\w.]*)(?::[^<>]*?)?\s+at\s+0x[0-9a-fA-F]+>")


def url_with_heartbeat(url: str, heartbeat: int | None) -> str:
    """``url`` with ``heartbeat=<heartbeat>`` added to its query, unless
    the URL sets ``heartbeat`` itself (the URL wins) or ``heartbeat`` is
    None. The rest of the URL (credentials included) is kept as written.

    The client library reads its connection options from the URL's query
    only, by the exact key (letter case counts): a key spelled otherwise
    (``HEARTBEAT=``) is ignored by it, so the setting is added then too,
    rather than leaving the library's own default in force.
    """
    if heartbeat is None:
        return url
    parts = urlsplit(url)
    if any(key == "heartbeat" for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        return url
    query = (
        f"{parts.query}&heartbeat={int(heartbeat)}"
        if parts.query
        else f"heartbeat={int(heartbeat)}"
    )
    return urlunsplit(parts._replace(query=query))


# getaddrinfo errors that mean "this host name does not resolve" (no such
# name, a temporary or permanent name-server failure; musl reports a
# missing name as EAI_AGAIN, "Try again").
_UNRESOLVED_ERRNOS = frozenset(
    code
    for code in (
        getattr(socket, "EAI_NONAME", None),
        getattr(socket, "EAI_AGAIN", None),
        getattr(socket, "EAI_FAIL", None),
        getattr(socket, "EAI_NODATA", None),
    )
    if code is not None
)


def _unresolved_host_subject(host: str | None, host_hidden: bool) -> str:
    """How a 'does not resolve' reason names the broker's host: by name,
    without a name, or (``host_hidden``: the URL holds an '@' after a '/',
    so the host as read may be part of the password) by the neutral
    placeholder."""
    if host_hidden:
        return AMBIGUOUS_HOST_TEXT
    return f"the host name {host!r}" if host else "the host name"


def _unresolved_host_advice(host_hidden: bool) -> str:
    """What to check after a 'does not resolve' reason."""
    if host_hidden:
        return (
            "percent-encode the credentials in KBM_LEDSAS_RABBITMQ_URL "
            "('/' -> %2F, '@' -> %40), then check its host and the DNS of "
            "the network the service runs in"
        )
    return (
        "check the host in KBM_LEDSAS_RABBITMQ_URL and the DNS of the "
        "network the service runs in"
    )


def _unresolved_host_error(
    error: BaseException, host: str | None = None, host_hidden: bool = False
) -> str | None:
    """The 'host name does not resolve' reason when ``error`` (or an error
    it was raised from) is such a name-lookup failure, else None. With
    ``host_hidden`` the reason never names the host (see
    :func:`_unresolved_host_subject`)."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        candidates = [
            current,
            *(a for a in getattr(current, "args", ()) if isinstance(a, BaseException)),
        ]
        for candidate in candidates:
            if isinstance(candidate, socket.gaierror) and candidate.errno in _UNRESOLVED_ERRNOS:
                return (
                    f"{_unresolved_host_subject(host, host_hidden)} does not "
                    f"resolve ({candidate.strerror or candidate}); "
                    f"{_unresolved_host_advice(host_hidden)}"
                )
        current = current.__cause__ or current.__context__
    return None


def _publish_error_text(error: BaseException) -> str:
    """``str(error)`` for a reply- or status-publish failure record: an
    object repr becomes ``<ClassName>`` and a URL's user name and password
    become ``***:***``, as in every other record that names the broker."""
    text = _OBJECT_REPR.sub(r"<\1>", str(error))
    return _URL_USERINFO.sub(r"\1***:***@", text)[:300]


def _broker_refused_message_size(error: BaseException) -> bool:
    """The broker refused a publish as larger than its max_message_size
    (PRECONDITION_FAILED, which closes only that publish's channel)."""
    return type(error).__name__ == "ChannelPreconditionFailed" and "message size" in str(error)


# Whether the check below has run in this process (it runs once).
_property_carrier_checked = False


def _warn_if_property_carrier_lost() -> None:
    """Once per process: one WARNING when the installed aio-pika does not
    keep the decoder's marker for a dropped ``delivery_mode`` /
    ``expiration`` (see kbm_ledsas_sdk.utils.amqp_text.carrier_survives):
    such a message is then processed instead of being dead-lettered."""
    global _property_carrier_checked
    if _property_carrier_checked:
        return
    _property_carrier_checked = True
    if _amqp_text.carrier_survives() is False:
        logger.warning(
            "The installed aio-pika does not keep the marker the SDK sets on a "
            "message whose delivery_mode is not 1 or 2 (or whose expiration is "
            "not a number): such a message is processed, as not persistent and "
            "without its expiration, instead of being dead-lettered. Install an "
            "aio-pika version this SDK release supports."
        )


def _release_frames(error: BaseException) -> None:
    """Drop the tracebacks of ``error`` and of the exceptions chained to it.

    A publish the broker refused fails with an exception that the client
    library also keeps (on the closed channel and its futures), and the
    exception's traceback holds the frames of the publish, whose locals
    hold the reply and its encoded body: a reference cycle that only
    Python's cyclic garbage collector frees, which may run much later. A
    service whose replies the broker keeps refusing then held every such
    reply in memory until it ran. Called once the failure has been
    handled (its records are logged as text, never with the traceback)."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        current.__traceback__ = None
        current = current.__cause__ or current.__context__


def _describe_error(error: BaseException) -> str:
    """Short, credential-free text for an exception (no traceback)."""
    text = _URL_USERINFO.sub(r"\1***@", str(error))
    return text[:300]


def _is_connect_failure(error: BaseException) -> bool:
    """True for errors that mean the broker could not be reached or refused
    the connection during the AMQP handshake. Covers the protocol library's
    own exceptions (raised for a handshake ``Connection.Close`` on some
    versions) by class name, so it is not imported here."""
    if isinstance(error, (aiormq.exceptions.AMQPError, OSError, asyncio.TimeoutError)):
        return True
    return any(
        cls.__name__ == "PAMQPException" and cls.__module__.startswith("pamqp")
        for cls in type(error).__mro__
    )


def _describe_connect_error(error: BaseException) -> str:
    """Operator-facing reason a connection attempt failed, without a
    traceback. When the broker refused the connection with a
    Connection.Close (unknown virtual host, access refused, ...), its reply
    code and text are the useful part, so they are surfaced instead of the
    client library's generic "Expected Connection.OpenOk" message."""
    seen: set[int] = set()
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        for arg in getattr(current, "args", ()):
            reply_text = getattr(arg, "reply_text", None)
            if reply_text:
                code = getattr(arg, "reply_code", None)
                return f"broker refused the connection: {code} {reply_text}".replace("None ", "")
        current = current.__cause__ or current.__context__
    # Some client-library versions report the broker's Connection.Close
    # during the handshake without its reply text. Name the usual causes.
    if any("Connection.Close" in str(e) for e in chain):
        return (
            "the broker closed the connection during the handshake "
            "(Connection.Close; the client library does not report the "
            "broker's reason). The usual cause is a virtual host that does "
            "not exist, or a user without access to it: check the path after "
            "the port in the URL"
        )
    return _describe_cause(error)


_INEQUIVALENT_ARG = re.compile(
    r"PRECONDITION_FAILED - inequivalent arg '([^']+)' for (queue|exchange) '([^']+)'"
)


def _setup_refusal_hint(reason: str) -> str:
    """Remedy for a known setup refusal, or "" when none applies.

    ``PRECONDITION_FAILED - inequivalent arg ...`` means a queue or
    exchange the service declares already exists on the broker with other
    settings (typically declared by hand or by another tool, or
    left in a reused local broker volume). Re-declaring cannot change
    them; deleting the object once lets the service re-create it.
    """
    m = _INEQUIVALENT_ARG.search(reason)
    if not m:
        return ""
    _arg, kind, name = m.groups()
    hint = (
        f"The {kind} '{name}' already exists on the broker with different "
        f"settings than this SDK declares. Delete it once (move or drain "
        f"any messages in it first if you need them); the service re-creates "
        f"it at startup"
    )
    if kind == "queue" and name.startswith("dlq.queue."):
        hint += " with the current settings (7-day message TTL, 100,000-message cap)"
    return hint + "."


def _tls_verification_failed(error: BaseException) -> bool:
    """True when the broker's TLS certificate could not be verified (an
    ``ssl.SSLCertVerificationError`` anywhere in the error's chain: a
    certificate from a private certificate authority, a self-signed one, or
    a host name the certificate does not carry)."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        current = current.__cause__ or current.__context__
    return False


# What to check after a TLS verification failure at connect: the
# certificate authority the service trusts, not the host / port / vhost.
TLS_VERIFY_FAILED_HINT = (
    "The broker's TLS certificate could not be verified: for a certificate "
    "issued by a private certificate authority (or a self-signed one), name "
    "that authority's certificate in KBM_LEDSAS_RABBITMQ_URL with "
    "?cafile=<path> (read inside the service's container), and use a host "
    "name the certificate carries."
)


def _describe_cause(error: BaseException | None) -> str:
    """Operator-facing cause of an unreachable broker: the error class and
    its message, so an unexpected error that was classified as an outage can
    still be told apart from a real one (no traceback)."""
    if error is None:
        return "unknown"
    text = _describe_error(error)
    if isinstance(error, BrokerNotReachable):
        return text
    name = type(error).__name__
    return f"{name} ({text})" if text else name


def _recorded_connection_class(created: list) -> type:
    """A ``RobustConnection`` subclass that appends each instance to
    ``created`` (``connect_robust`` gives the caller no reference to the
    connection until its first attempt succeeds)."""

    class _RecordedRobustConnection(aio_pika.RobustConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    return _RecordedRobustConnection


class DirectTransport(Transport):
    """
    Direct transport using RabbitMQ and Azure Blob SDK.

    Connects to RabbitMQ for command/response messaging and to Azure
    Blob Storage for blob operations.

    Attributes:
        rabbitmq_url: RabbitMQ connection URL
        blob_conn_string: Azure Blob connection string
        service_name: Service name for topology naming
        tenant: Optional tenant ID
        prefetch_count: RabbitMQ prefetch count
        default_container: Default blob container
        connection: RabbitMQ connection
        channel: RabbitMQ channel
        consumer: AMQP consumer
        publisher: AMQP publisher
        azure_client: Azure Blob client
        blob_ops: Blob operations interface
    """

    # Replies above the documented reply limit are sent with a WARNING
    # (a future release refuses them).
    reply_size_warn_bytes: "int | None" = INLINE_REPLY_MAX_BYTES

    #: Upper bound, in seconds, for each broker round trip made once
    #: shutdown has begun: the reply/status publishes of commands still in
    #: flight (channel open, exchange check, publish + confirm, channel
    #: close) and, in stop(), the consumer cancel, channel close and
    #: connection close. A healthy broker answers in milliseconds; the
    #: bound only matters when the broker is unreachable or stalled. Once
    #: one round trip finds the broker unreachable, the remaining ones are
    #: skipped (only the local connection close is still attempted), so at
    #: most two waits can run to the bound (10 s with the default), well
    #: inside a 30-60 s termination grace period. An ACK / NACK / reject
    #: sent after shutdown began has the same bound but is not a round
    #: trip: it only waits if the connection cannot take the frame at all
    #: (with the broker stopped it fails at once; with a frozen broker it
    #: is buffered). Handler run time itself is never bounded here.
    SHUTDOWN_STEP_TIMEOUT_S: float = 5.0

    #: How often, in seconds, the transport checks that the broker still
    #: delivers to its command consumer (see ``_watch_consumer``), and the
    #: longest wait between two attempts to consume again after the broker
    #: cancelled it.
    CONSUMER_CHECK_INTERVAL_S: float = 2.0

    #: An attempt whose reply or settlement was lost with the broker
    #: connection counts toward KBM_LEDSAS_MAX_RETRIES (see
    #: ``AMQPConsumer.count_lost_attempt``): read by ServiceApp, which
    #: dead-letters such a command once its retries are spent.
    counts_lost_attempts: bool = True
    CONSUMER_RETRY_MAX_S: float = 30.0

    def __init__(
        self,
        rabbitmq_url: str,
        blob_conn_string: str,
        service_name: str,
        tenant: str | None = None,
        prefetch_count: int = 10,
        default_container: str = "dev",
        max_payload_bytes: int = 16 * 1024 * 1024,
        connect_timeout: float = 15.0,
        heartbeat: int | None = 60,
        publish_channels: int = 4,
        generic_errors: bool = False,
    ):
        """
        Initialize Direct transport.

        Args:
            rabbitmq_url: RabbitMQ connection URL (amqp://...)
            blob_conn_string: Azure Blob Storage connection string
            service_name: Service name for queue/exchange naming
            tenant: Optional tenant ID for multi-tenancy
            prefetch_count: Number of messages to prefetch
            default_container: Default blob container for uploads
            max_payload_bytes: Reject inbound messages whose body
                exceeds this size. Forwarded to AMQPConsumer.
            connect_timeout: Seconds one connection attempt to the broker
                may take (KBM_LEDSAS_CONNECT_TIMEOUT). A broker that does
                not answer (a firewall dropping the packets) then fails the
                start within this time, with one clean ERROR line, instead
                of after the operating system's own connect timeout (75 s
                to over 2 minutes), which an orchestrator's liveness probe
                may not wait for.
            heartbeat: AMQP heartbeat interval in seconds requested from
                the broker (KBM_LEDSAS_HEARTBEAT, default 60; 0 turns
                heartbeats off), used unless ``rabbitmq_url`` sets
                ``?heartbeat=`` itself. A broker that stops answering
                (frozen, or a network path that silently drops packets) is
                then detected within about 3 x (this interval + 1) s, the
                client library's bound. A handler that blocks the event
                loop for longer than about two heartbeat intervals loses the
                connection (the broker stops hearing from this service):
                run blocking work with ``asyncio.to_thread``. ``None``
                leaves the URL unchanged (the client library's own default
                applies).
            publish_channels: How many open channels the publisher keeps
                for replies and status updates (the handler concurrency,
                KBM_LEDSAS_CONCURRENCY; at least 1).
            generic_errors: KBM_LEDSAS_GENERIC_ERRORS: the error reply sent
                in place of a reply the broker refused as too large (see
                ``send_response``) carries the generic Permanent text.
        """
        # Held so that no display path (repr of the transport's attributes,
        # pprint, rich.inspect) shows the credentials; see RedactedStr.
        register_connection_secrets(rabbitmq_url, blob_conn_string)
        self.rabbitmq_url: str | None = redacted(rabbitmq_url)
        self.heartbeat = heartbeat
        self.blob_conn_string: str | None = redacted(blob_conn_string)
        self.service_name = service_name
        self.tenant = tenant
        self.prefetch_count = prefetch_count
        self.default_container = default_container
        self.max_payload_bytes = max_payload_bytes
        self.connect_timeout = connect_timeout
        self.publish_channels: int = max(1, int(publish_channels))
        self.generic_errors: bool = generic_errors is True

        # AMQP components (initialized in start())
        self.connection: aio_pika.Connection | None = None
        # Consumer/topology channel. The publisher uses its own channels
        # (a small pool, one per publish at a time; see AMQPPublisher) so a
        # publish-side channel error (e.g. missing reply exchange) cannot
        # interfere with the consumer's ack flow.
        self.channel: aio_pika.Channel | None = None
        self.consumer: AMQPConsumer | None = None
        self.publisher: AMQPPublisher | None = None

        # Operational counters, split into two so an ops dashboard
        # can tell apart "the caller's reply infrastructure is
        # broken" (response path, every failure dead-letters a command)
        # from "the caller isn't listening to status updates"
        # (status path, best-effort and benign). Both are exposed for
        # logging and tests; not currently wired into a metrics backend.
        self.reply_publish_failures: int = 0
        self.status_publish_failures: int = 0
        # Subset of reply_publish_failures: the reply exchange EXISTS but
        # the mandatory publish came back unroutable (Basic.Return — no
        # queue bound for the routing key; see publisher's
        # _is_unroutable_return). Distinguishes "the caller never
        # declared its reply exchange" from "declared it but the reply
        # queue is missing/unbound". Statuses stay best-effort with the
        # single status_publish_failures counter.
        self.reply_unroutable_failures: int = 0
        # Replies whose publish could not be confirmed because the broker was
        # unreachable (or did not answer) after shutdown began. The command
        # is then left unacknowledged (the broker redelivers it); reported
        # once by stop(). A stalled broker may still deliver such a reply
        # late, so the caller can receive it twice (at-least-once).
        self.replies_undelivered_at_shutdown: int = 0
        # Replies not sent because the broker connection was lost while the
        # command ran (outside shutdown). The command is redelivered.
        self.replies_lost_with_connection: int = 0

        # Bounds broker round trips once shutdown begins (shared with the
        # publisher). See begin_shutdown().
        self._shutdown_guard = BrokerShutdownGuard(self.SHUTDOWN_STEP_TIMEOUT_S)

        # True between a lost broker connection and the client's automatic
        # reconnect: one WARNING when it is lost, one INFO when it is back.
        self._broker_connection_lost: bool = False
        # The error the broker connection was lost with (None while it is
        # up): the cause reported when a shutdown begins during the outage.
        self._broker_connection_lost_error: BaseException | None = None
        # The protocol-level connection under the robust connection, as last
        # seen (at start and after each reconnect): the object the client
        # library names in its records about a close (see
        # reports_broker_record).
        self._protocol_connection: object = None

        # True from the moment the broker cancelled the command consumer
        # (its queue was deleted, or the queue's node is down) until the
        # service consumes again: /ready answers 503 meanwhile.
        self._consumer_cancelled: bool = False
        self._consumer_watch: asyncio.Task[None] | None = None
        # The consumer channel's protocol-level channel, read through the
        # client library's get_underlay_channel() (refreshed by the watch
        # and on every reopen of the channel); the client library's cancel
        # callback (where it has one) is registered on it.
        self._consumer_underlay: object | None = None
        self._cancel_callback_on: object | None = None
        # The task that waits for the consumer to be back after a cancel.
        self._consumer_recovery: asyncio.Task[None] | None = None
        # One WARNING the first time the consumer check cannot run.
        self._consumer_check_warned: bool = False

        # Blob components
        self.azure_client: AzureBlobClient = AzureBlobClient(
            blob_conn_string if blob_conn_string is None else str(blob_conn_string),
            default_container,
        )
        self.blob_ops: DirectBlobOperations = DirectBlobOperations(
            self.azure_client, default_container
        )

        logger.info(
            "DirectTransport initialized",
            extra={
                "service_name": service_name,
                "tenant": tenant,
                "prefetch": prefetch_count,
            },
        )

    def _broker_host_hidden(self) -> bool:
        """True when no text may name the broker's host as read: the URL
        holds an '@' after a '/', so that host (and the virtual host) may be
        part of a password with an unencoded '/'."""
        return has_at_after_first_slash(str(self.rabbitmq_url))

    def _broker_text(self, text: str) -> str:
        """``text`` (a record or error message about the broker connection)
        with the pieces of the URL that may be part of its password hidden
        when the URL holds an '@' after a '/' (the host and the virtual host
        as read, quoted by a DNS or TLS error or by the broker's reply);
        unchanged for any other URL."""
        return hide_ambiguous_url_fragments(text, str(self.rabbitmq_url))

    def _authentication_refused(self, error: BaseException) -> TransportUnavailable:
        """The error for credentials the broker refused: names the broker
        (user name and password masked) and the broker's reply."""
        return TransportUnavailable(
            self._broker_text(
                "AMQP authentication refused by the broker at "
                f"{_scrub_url_credentials(self.rabbitmq_url)}: check the "
                "user name and password in KBM_LEDSAS_RABBITMQ_URL and "
                "the user's access to the virtual host. Broker reply: "
                f"{_describe_error(error) or type(error).__name__}"
            )
        )

    async def start(self) -> None:
        """
        Initialize transport and connect to RabbitMQ.

        Connects to RabbitMQ, declares topology, starts consumer and publisher.

        Raises:
            Exception: If connection or topology declaration fails
        """
        logger.info("Starting DirectTransport")

        # The setup step running when the broker refuses one (named in the
        # error record).
        step = "connecting"
        try:
            # Refuse cleartext AMQP to non-loopback hosts unless
            # explicitly opted in. Raises ValueError on misuse.
            _check_transport_security(self.rabbitmq_url)
            # A URL the installed client library cannot read: one constant
            # configuration error before any connection attempt (the
            # settings accept it, as earlier releases did; they failed
            # here, at the connect, with the library's own error).
            check_client_library_reads(str(self.rabbitmq_url))
            # A TLS file named in the URL that is missing or unreadable:
            # one configuration error naming the option, before any
            # connection attempt (checked here, where the files are opened,
            # not when the settings are read).
            parsed_url = urlsplit(str(self.rabbitmq_url))
            if parsed_url.scheme.lower() == "amqps":
                check_tls_files(parsed_url.query)
            # Scrub user:password from the URL before logging.
            # KBM_LEDSAS_LOG_LEVEL=DEBUG is exactly the level a stuck
            # user turns on; the URL in plaintext would put their
            # broker credentials in their log aggregator.
            self._warn_heartbeat_off()
            logger.info(
                "Connecting to the AMQP broker at %s (timeout %gs, heartbeat %s)",
                _scrub_url_credentials(self.rabbitmq_url),
                self.connect_timeout,
                self._heartbeat_text(),
            )
            # A message property that is not UTF-8 must not stop the
            # consumer (see kbm_ledsas_sdk.utils.amqp_text): the tolerant
            # decoders go in when the service starts, before its first
            # frame is decoded, not when the package is imported.
            if not _amqp_text.install():
                # The installed AMQP protocol library has another layout:
                # a message property that is not UTF-8 then drops the
                # connection instead of dead-lettering that one message.
                logger.warning(
                    "Could not make the AMQP protocol decoder tolerant of "
                    "message properties that are not UTF-8 (the installed "
                    "pamqp has another layout): such a message drops the "
                    "connection instead of being dead-lettered once. Install "
                    "a pamqp version this SDK release supports (3.3 to 4.x)."
                )
            else:
                _warn_if_property_carrier_lost()
            # The connection object being made, so a start that is given
            # up while it connects can close it (see below).
            connecting: list = []
            library_refused_url: str | None = None
            # The only AMQP connect of the package (a test pins it). It is
            # reached only after check_client_library_reads above: the
            # settings accept a URL the client library cannot read, as
            # earlier releases did (a service that never connects behaves
            # as before), so that check is what refuses it before any
            # connection attempt.
            try:
                # The timeout bounds each connection attempt, including
                # later reconnects; a first attempt that times out fails
                # the start (TransportUnavailable below).
                self.connection = await aio_pika.connect_robust(
                    url_with_heartbeat(str(self.rabbitmq_url), self.heartbeat),
                    timeout=self.connect_timeout,
                    connection_class=_recorded_connection_class(connecting),
                )
            except asyncio.CancelledError:
                # A stop signal while connecting (ServiceApp cancels the
                # start). The client's automatic reconnect runs in a task
                # of its own that survives the cancellation and would keep
                # trying (and keep the process alive) unless the
                # connection is closed.
                await self._close_unstarted(connecting)
                raise
            except aiormq.exceptions.ProbableAuthenticationError as e:
                # The broker refused the credentials (wrong password, a user
                # without access to the virtual host): one clean line naming
                # the broker, raised as TransportUnavailable like every other
                # refusal of the connection.
                raise self._authentication_refused(e) from e
            except Exception as e:
                # Broker unreachable (connection refused, DNS, timeout) or
                # it refused the connection during setup (unknown virtual
                # host, ...): an expected operator-facing condition. One
                # clean line below, no traceback. Anything else (a
                # malformed URL is a ValueError) keeps its own handling.
                if not _is_connect_failure(e):
                    if not isinstance(e, ValueError):
                        raise
                    # The client library refused the URL itself (its error
                    # text can quote the URL): raised below, outside this
                    # block, as one constant configuration error. Only the
                    # exception's class is kept (a DEBUG record below), so a
                    # cause that is not the URL stays findable.
                    library_refused_url = type(e).__name__
                else:
                    # A URL with an '@' after a '/' (a password with an
                    # unencoded '/'?): the host as read may be part of the
                    # password, so no text names it, and the texts below are
                    # cleared of every piece that may be (see _broker_text).
                    unresolved = _unresolved_host_error(
                        e,
                        client_library_host(str(self.rabbitmq_url)),
                        host_hidden=self._broker_host_hidden(),
                    )
                    if unresolved is None and isinstance(e, asyncio.TimeoutError):
                        # A slow or failing name lookup counts in the connect
                        # timeout: tell it apart from a host that does not
                        # answer before blaming a firewall.
                        unresolved = await self._host_lookup_failure()
                    if unresolved is not None:
                        # The reason names the host and what to check: no
                        # generic advice after it.
                        raise TransportUnavailable(
                            self._broker_text(
                                "Could not connect to the AMQP broker at "
                                f"{_scrub_url_credentials(self.rabbitmq_url)}: "
                                f"{unresolved}."
                            )
                        ) from e
                    if isinstance(e, asyncio.TimeoutError):
                        reason = (
                            f"no answer within {self.connect_timeout:g}s "
                            "(KBM_LEDSAS_CONNECT_TIMEOUT); a firewall may be "
                            "dropping the connection, or the host or port is wrong"
                        )
                    else:
                        reason = _describe_connect_error(e)
                    if _tls_verification_failed(e):
                        advice = TLS_VERIFY_FAILED_HINT
                    else:
                        advice = (
                            "Check KBM_LEDSAS_RABBITMQ_URL (host, port, virtual "
                            "host) and that the broker is running."
                        )
                    raise TransportUnavailable(
                        self._broker_text(
                            "Could not connect to the AMQP broker at "
                            f"{_scrub_url_credentials(self.rabbitmq_url)}: "
                            f"{reason}. {advice}"
                        )
                    ) from e
            if library_refused_url is not None:
                logger.debug(
                    "The AMQP client library refused the connection settings "
                    "(%s; its text is not shown: it can quote the URL)",
                    library_refused_url,
                )
                raise ValueError(CLIENT_LIBRARY_REFUSED_TEXT) from None

            # Report broker outages / recoveries as SDK log events.
            self._watch_connection_state(self.connection)

            # Create the consumer/topology channel.
            step = "opening a channel"
            self.channel = await self.connection.channel()
            logger.debug("RabbitMQ consumer channel created")
            # Name a close of it by the broker at its consumer_timeout.
            self._watch_consumer_channel(self.channel)

            # Declare topology (exchanges, queues) on the consumer channel
            step = "declaring the service's exchanges and queues"
            topology = await declare_topology(
                channel=self.channel,
                service_name=self.service_name,
                tenant=self.tenant,
            )
            logger.info(
                "Topology declared",
                extra={
                    "cmd_exchange": topology.cmd_exchange,
                    "cmd_queue": topology.cmd_queue,
                },
            )

            # Initialize publisher on the shared connection; each publish
            # checks out one of its channels. The guard bounds its broker
            # round trips once shutdown begins.
            self.publisher = AMQPPublisher(
                self.connection,
                shutdown_guard=self._shutdown_guard,
                pool_size=self.publish_channels,
            )
            step = "enabling publisher confirms"
            await self.publisher.enable_confirms()
            logger.debug("Publisher initialized (%d channels)", self.publish_channels)

            # Initialize consumer
            step = f"starting to consume from {topology.cmd_queue}"
            self.consumer = AMQPConsumer(
                topology.cmd_queue_obj,
                self.prefetch_count,
                max_payload_bytes=self.max_payload_bytes,
                shutdown_guard=self._shutdown_guard,
            )
            await self.consumer.start()
            logger.debug("Consumer started")
            # Notice a cancel of the consumer by the broker (the client
            # library only logs it): see _watch_consumer.
            await self._refresh_consumer_underlay()
            self._consumer_watch = asyncio.create_task(
                self._watch_consumer(), name="sdk-consumer-watch"
            )

            logger.info("DirectTransport started successfully")

        except asyncio.CancelledError:
            # The start was given up (a stop signal) after the connection
            # was made: close what was opened, bounded like any stop.
            logger.info("DirectTransport start cancelled; stopping")
            await self.stop()
            raise
        except ValueError as e:
            # Intentional config-policy refusals (cleartext-AMQP
            # rejection, etc.) raise plain ValueError. app.py's
            # configuration-error path will log a single clean
            # "Configuration error: ..." line with the actionable
            # message; we just need to clean up and re-raise. Suppress
            # the 25-line traceback here — the user doesn't need
            # the SDK's call stack to know the URL is misconfigured.
            logger.debug(
                "DirectTransport.start refused by config-policy check: %s",
                e,
            )
            await self.stop()
            raise
        except TransportUnavailable as e:
            logger.error("%s", e)
            await self.stop()
            raise
        except aiormq.exceptions.ProbableAuthenticationError as e:
            # The same refusal raised by a later setup step (not by the
            # connect call above): the same line, the same class, so the
            # exit line is the same (Reason class: TransportUnavailable).
            refused = self._authentication_refused(e)
            logger.error("%s", refused)
            await self.stop()
            raise refused from e
        except aiormq.exceptions.AMQPError as e:
            # The broker refused a setup step after connecting (e.g. the
            # user has no permission on the virtual host's exchanges or
            # queues, or a queue exists with different arguments): one
            # clean line with the broker's reason, no traceback.
            reason = _describe_connect_error(e)
            hint = _setup_refusal_hint(reason)
            if hint:
                reason = f"{reason}. {hint}"
            # The broker's reply may name the virtual host as read.
            reason = self._broker_text(reason)
            logger.error(
                "AMQP broker refused the startup sequence (%s): %s",
                step,
                reason,
                extra={"error": reason, "startup_step": step},
            )
            await self.stop()
            raise TransportUnavailable(f"AMQP broker refused the startup sequence: {reason}") from e
        except Exception as e:
            logger.error("Failed to start DirectTransport", exc_info=True, extra={"error": str(e)})
            # Cleanup on failure
            await self.stop()
            raise

    async def _close_unstarted(self, connecting: list) -> None:
        """Close a connection whose first attempt was cancelled (its
        reconnect task ends with it). Bounded like every stop step."""
        for connection in connecting:
            try:
                await await_bounded(connection.close(), self.SHUTDOWN_STEP_TIMEOUT_S)
            except BaseException as e:  # noqa: BLE001 - never block the stop
                if isinstance(e, asyncio.CancelledError):
                    raise
                logger.debug("Closing the unstarted connection failed: %s", e)

    async def subscribe(self) -> AsyncIterator[Command]:
        """
        Subscribe to incoming commands.

        Yields commands from RabbitMQ queue as they arrive.

        Yields:
            Command: Incoming command messages

        Raises:
            RuntimeError: If transport not started
        """
        if not self.consumer:
            raise RuntimeError("Transport not started. Call start() first.")

        logger.info("Subscribing to commands")

        try:
            # Consume commands indefinitely
            while True:
                command = await self.consumer.consume()
                logger.debug(
                    "Yielding command",
                    extra={
                        **_command_fields(command.envelope),
                    },
                )
                yield command

        except Exception as e:
            logger.error("Error in subscribe loop", exc_info=True, extra={"error": str(e)})
            raise

    async def ack(self, message_id: str) -> None:
        """
        Acknowledge successful command processing.

        Args:
            message_id: Message ID from command envelope

        Raises:
            RuntimeError: If transport not started
            ValueError: If message_id unknown
        """
        if not self.consumer:
            raise RuntimeError("Transport not started. Call start() first.")

        logger.debug("ACK: %s", message_id, extra=self._held_command_fields(message_id))
        await self.consumer.ack(message_id)

    async def nack(self, message_id: str, requeue: bool) -> None:
        """
        Negative acknowledge - command processing failed.

        Args:
            message_id: Message ID from command envelope
            requeue: True to retry, False to send to DLQ

        Raises:
            RuntimeError: If transport not started
            ValueError: If message_id unknown
        """
        if not self.consumer:
            raise RuntimeError("Transport not started. Call start() first.")

        logger.debug(
            "NACK: %s (requeue=%s)",
            message_id,
            requeue,
            extra=self._held_command_fields(message_id),
        )
        await self.consumer.nack(message_id, requeue)

    def _held_command_fields(self, message_id: str) -> dict:
        """The identity fields of the command ``message_id`` the consumer
        holds (see ``AMQPConsumer.command_fields``); only ``message_id``
        when the consumer is not an ``AMQPConsumer`` (a test double)."""
        if isinstance(self.consumer, AMQPConsumer):
            return self.consumer.command_fields(message_id)
        return dict(message_id=message_id)  # noqa: C408

    async def send_response(self, response: Response) -> bool:
        """
        Send the response message to the caller (its reply_to exchange).

        Returns True on success (or when there is no reply_to), False when
        the publish was attempted but failed (e.g. the caller's reply
        exchange does not exist, or a channel error occurred). The caller
        should treat a False return as a Permanent failure and NACK the
        command with requeue=False — retrying the handler will produce the
        same failure and would otherwise loop until DLQ.

        Args:
            response: Response message with envelope and payload

        Returns:
            bool: True if published (or skipped), False on publish failure.
            ``ERROR_REPLY_SENT`` (falsy) when the broker refused the reply
            as larger than its max_message_size and one Permanent error
            reply was sent in its place: the caller has its one reply, and
            the command is dead-lettered.

        Raises:
            RuntimeError: If transport not started
            DeliveryLost: The broker connection was lost while the command
                ran, so neither the reply nor the command's ACK / NACK can
                be sent. Logged once (WARNING); the broker delivers the
                command again.
        """
        if not self.publisher:
            raise RuntimeError("Transport not started. Call start() first.")

        # The command has finished: from here its caller can have the
        # reply before the ACK reaches the broker, so a command that reuses
        # its message_id right away waits for the settlement instead of
        # being dead-lettered as a duplicate (AMQPConsumer.mark_finishing).
        mark_finishing = getattr(self.consumer, "mark_finishing", None)
        if callable(mark_finishing):
            mark_finishing(response.envelope.message_id)

        # Extract exchange name from reply_to field. reply_to is an
        # arbitrary caller-owned exchange name — the caller declares (and
        # binds a queue to) whatever exchange it wants replies on; the SDK
        # does not impose a naming convention here.
        exchange_name = response.envelope.reply_to

        # Skip if no reply_to specified
        if not exchange_name:
            logger.info(
                "Skipping response send (no reply_to specified)",
                extra={
                    **_command_fields(response.envelope),
                },
            )
            return True

        logger.debug(
            "Sending response",
            extra={
                **_command_fields(response.envelope),
                "exchange": exchange_name,
            },
        )

        try:
            await self.publisher.publish_response(
                response=response,
                exchange_name=exchange_name,
                routing_key="response",
            )
            return True
        except asyncio.CancelledError as e:
            await self._reply_cancelled(response, exchange_name, e)
        except Exception as e:
            if self._unreachable_at_shutdown(e):
                # Shutdown in progress and the broker cannot be reached (or
                # does not answer): not a reply-infrastructure problem, and
                # the command can be neither ACKed nor dead-lettered. It
                # stays unacknowledged and the broker redelivers it; stop()
                # reports the outage once (WARNING). "Not confirmed" rather
                # than "not delivered": a broker that stalled (e.g. blocked
                # publishers on a resource alarm) may already hold the
                # publish and deliver it once it recovers, so the caller can
                # receive this reply twice (at-least-once).
                self.replies_undelivered_at_shutdown += 1
                logger.info(
                    "Reply to exchange '%s' not confirmed: AMQP broker not "
                    "reachable during shutdown (%s). The command stays "
                    "unacknowledged and the broker redelivers it; the reply "
                    "may still arrive late, so the caller can receive it "
                    "twice.",
                    exchange_name,
                    type(e).__name__,
                    extra={
                        **_command_fields(response.envelope),
                        "exchange": exchange_name,
                        "error_class": type(e).__name__,
                    },
                )
                return False
            if self._reply_lost_with_connection(e, response.envelope.message_id):
                await self._reply_lost(response, exchange_name, e)
            if _broker_refused_message_size(e) and await self._reply_error_in_place(
                response, exchange_name, e
            ):
                # The broker refused the reply as larger than its
                # max_message_size: one Permanent error reply went in its
                # place (logged once, ERROR), so the caller has its one
                # reply; the command is dead-lettered, as for a result over
                # KBM_LEDSAS_MAX_PAYLOAD_BYTES. (Transport.send_response
                # documents this falsy sentinel next to its bool results.)
                _release_frames(e)
                return ERROR_REPLY_SENT  # type: ignore[return-value]
            self.reply_publish_failures += 1
            # Point the operator at the actual cause:
            # - unroutable return (Basic.Return): the exchange exists but
            #   no queue is bound — bump the distinguishing sub-counter.
            # - bare DeliveryError (Basic.Nack): the broker refused to
            #   confirm the publish (e.g. reject-publish overflow policy).
            # - pamqp 127-byte ValueError: the exchange name itself was
            #   rejected on protocol grounds. The envelope schema caps
            #   reply_to at 127, so reaching this branch means the value
            #   bypassed the SDK validator.
            # - anything else: exchange missing / channel error.
            # A DeliveryError's args can embed the returned message, body
            # bytes included — never format the exception itself into the
            # log line; use a short static description instead.
            if isinstance(e, aio_pika.exceptions.DeliveryError):
                if _is_unroutable_return(e):
                    self.reply_unroutable_failures += 1
                    error_text = "message returned unroutable (Basic.Return)"
                    action_hint = (
                        "the exchange exists but has no queue bound for "
                        "routing key 'response' — verify the caller declared "
                        "AND bound its reply queue (durable, not auto-delete)."
                    )
                else:
                    error_text = "broker did not confirm the publish (Basic.Nack)"
                    action_hint = (
                        "the broker rejected the reply publish — check the "
                        "reply queue's policies (e.g. x-overflow: "
                        "reject-publish) and broker health."
                    )
            elif isinstance(e, ValueError) and "Max length exceeded" in str(e):
                error_text = _publish_error_text(e)
                action_hint = (
                    "the exchange name is longer than AMQP's 127-byte "
                    "protocol limit. Use a shorter reply_to."
                )
            elif type(e).__name__ == "ChannelAccessRefused":
                error_text = _publish_error_text(e)
                action_hint = (
                    "the broker user in KBM_LEDSAS_RABBITMQ_URL may not "
                    "publish to this exchange (no write permission), or it "
                    "is an internal exchange; reply_to must name the "
                    "caller's own reply exchange."
                )
            elif type(e).__name__ == "ChannelPreconditionFailed" and "message size" in str(e):
                error_text = _publish_error_text(e)
                action_hint = (
                    "the reply is larger than the broker accepts "
                    "(max_message_size); return a large result as a blob "
                    "reference instead."
                )
            elif type(e).__name__ == "ChannelNotFoundEntity":
                error_text = _publish_error_text(e)
                action_hint = (
                    "verify the caller declared this exchange and bound a "
                    "queue to it for routing key 'response'."
                )
            else:
                error_text = _publish_error_text(e)
                action_hint = (
                    "the broker or the connection refused the publish (see "
                    "the error); verify the reply exchange exists and "
                    "accepts this service's publishes."
                )
            logger.error(
                "Failed to send response to reply_to exchange '%s': %s "
                "(failures so far: %d). Command will be NACKed to DLQ; "
                "%s",
                exchange_name,
                error_text,
                self.reply_publish_failures,
                action_hint,
                extra={
                    **_command_fields(response.envelope),
                    "exchange": exchange_name,
                    "error": error_text,
                    "reply_publish_failures": self.reply_publish_failures,
                    "reply_unroutable_failures": self.reply_unroutable_failures,
                },
            )
            _release_frames(e)
            return False

    async def _reply_error_in_place(
        self, response: Response, exchange_name: str, refusal: BaseException
    ) -> bool:
        """The broker refused ``response`` as larger than its
        max_message_size (``KBM_LEDSAS_MAX_PAYLOAD_BYTES`` is 0 or above the
        broker's limit, so the SDK's own check let it through): publish one
        small Permanent error reply in its place, as for a result over
        ``KBM_LEDSAS_MAX_PAYLOAD_BYTES``, and log that once (ERROR). True
        when it was published; False when it could not be published either
        (the refusal is then reported as a failed reply publish, as before).
        Raises ``DeliveryLost`` when the connection was lost meanwhile."""
        envelope = response.envelope
        detail = (
            "returned a result too large to send as a reply (the AMQP broker "
            "refused it as larger than its max_message_size). Store a large "
            "result in blob storage and return its reference"
        )
        message = f"Handler for {envelope.name} {detail}"
        if self.generic_errors:
            from kbm_ledsas_sdk.runtime.handler import GENERIC_ERROR_MESSAGES

            message = GENERIC_ERROR_MESSAGES.get("Permanent", message)
        error_reply = Response(
            envelope=envelope,
            payload={"error": {"code": "Permanent", "message": message, "retryable": False}},
        )
        publisher = self.publisher
        if publisher is None:  # pragma: no cover - checked by send_response
            return False
        try:
            await publisher.publish_response(
                response=error_reply,
                exchange_name=exchange_name,
                routing_key="response",
            )
        except asyncio.CancelledError as e:
            # As for the first publish: a cancel by the client library while
            # the connection closes is a reply lost with the connection
            # (DeliveryLost); a cancel of this task propagates.
            await self._reply_cancelled(response, exchange_name, e)
        except Exception as e:  # noqa: BLE001 - reported by the caller
            if self._reply_lost_with_connection(e, envelope.message_id):
                await self._reply_lost(response, exchange_name, e)
            logger.debug(
                "The error reply in place of a reply the broker refused as "
                "too large was not sent either (%s)",
                type(e).__name__,
                extra=_command_fields(envelope),
            )
            _release_frames(e)
            return False
        refusal_text = _publish_error_text(refusal)
        logger.error(
            "Handler for %s %s %s: replied Permanent instead; the command is "
            "dead-lettered (broker: %s)",
            envelope.name,
            envelope.message_id,
            detail,
            refusal_text,
            extra={
                **_command_fields(envelope),
                "exchange": exchange_name,
                "error": refusal_text,
            },
        )
        return True

    async def _reply_cancelled(
        self, response: Response, exchange_name: str, error: asyncio.CancelledError
    ) -> NoReturn:
        """A reply publish ended with ``CancelledError``. The client library
        cancels a publish still waiting for the broker when the connection
        is closed under it (a heartbeat timeout while the broker was
        frozen): unless this task itself is being cancelled, that is a reply
        lost with the connection (``_reply_lost`` raises ``DeliveryLost``).
        Otherwise ``error`` propagates. Always raises."""
        task = asyncio.current_task()
        if (task is not None and task.cancelling()) or not (
            self._broker_connection_lost or self._connection_down()
        ):
            raise error
        await self._reply_lost(response, exchange_name, error)
        raise error  # pragma: no cover - _reply_lost always raises

    async def _reply_lost(
        self, response: Response, exchange_name: str, error: BaseException
    ) -> None:
        """The broker connection was lost while the command ran (e.g. a
        broker restart, or a heartbeat timeout): not a reply-infrastructure
        problem. The command's delivery belongs to the lost connection, so
        the broker returns it to the queue and delivers it again; give it
        back here, say so once (WARNING) and raise ``DeliveryLost``."""
        self.replies_lost_with_connection += 1
        error_class = (
            "ConnectionLost" if isinstance(error, asyncio.CancelledError) else type(error).__name__
        )
        logger.warning(
            "Reply to exchange '%s' not sent: the connection to the "
            "AMQP broker was lost (%s). The command was not "
            "acknowledged; the broker delivers it again, so it runs "
            "again (after a broker restart, only if it was published "
            "persistent).",
            exchange_name,
            error_class,
            extra={
                **_command_fields(response.envelope),
                "exchange": exchange_name,
                "error_class": error_class,
            },
        )
        if self.consumer is not None:
            # The attempt counts toward KBM_LEDSAS_MAX_RETRIES: a command
            # whose every run loses the connection is dead-lettered once its
            # retries are spent (see ServiceApp), instead of running forever.
            await self.consumer.release(response.envelope.message_id, count_attempt=True)
        raise DeliveryLost("reply not sent: broker connection lost") from error

    async def send_status(self, status: Status) -> None:
        """
        Send a status update to the caller (its reply_to exchange).

        Statuses are best-effort: if the reply_to exchange does not exist
        (or the publish fails for another reason), the failure is logged as
        one WARNING and the command continues (no exception).

        Args:
            status: Status message with envelope and payload

        Raises:
            RuntimeError: If transport not started
        """
        if not self.publisher:
            raise RuntimeError("Transport not started. Call start() first.")

        # Extract exchange name from reply_to field
        exchange_name = status.envelope.reply_to

        # Skip if no reply_to specified
        if not exchange_name:
            logger.info(
                "Skipping status send (no reply_to specified)",
                extra={
                    **_command_fields(status.envelope),
                },
            )
            return

        logger.debug(
            "Sending status",
            extra={
                **_command_fields(status.envelope),
                "exchange": exchange_name,
            },
        )

        try:
            await self.publisher.publish_status(
                status=status,
                exchange_name=exchange_name,
                routing_key="status",
            )
        except Exception as e:
            if self._unreachable_at_shutdown(e):
                # Best-effort status during shutdown with the broker gone:
                # INFO only; stop() reports the outage once (WARNING).
                logger.info(
                    "Status to exchange '%s' not confirmed: AMQP broker not "
                    "reachable during shutdown (%s). Continuing.",
                    exchange_name,
                    type(e).__name__,
                    extra={
                        **_command_fields(status.envelope),
                        "exchange": exchange_name,
                        "error_class": type(e).__name__,
                    },
                )
                return
            # Status is informational and best-effort: log and continue.
            # Bump the *status* failure counter (not the response
            # one) so an ops dashboard can distinguish "the caller's
            # reply infra is broken" from "the caller isn't listening
            # to status updates."
            self.status_publish_failures += 1
            # A DeliveryError's args can embed the returned message, body
            # bytes included — never format the exception itself into the
            # log line; use a short static description instead.
            if isinstance(e, aio_pika.exceptions.DeliveryError):
                error_text = (
                    "message returned unroutable (Basic.Return)"
                    if _is_unroutable_return(e)
                    else "broker did not confirm the publish (Basic.Nack)"
                )
            else:
                error_text = _publish_error_text(e)
            logger.warning(
                "Failed to send status to reply_to exchange '%s': %s "
                "(status failures so far: %d). Continuing.",
                exchange_name,
                error_text,
                self.status_publish_failures,
                extra={
                    **_command_fields(status.envelope),
                    "exchange": exchange_name,
                    "error": error_text,
                    "status_publish_failures": self.status_publish_failures,
                },
            )

    def _watch_connection_state(self, connection: object) -> None:
        """Log broker outages and recoveries as SDK events.

        The client reconnects by itself (``/ready`` answers 503 meanwhile),
        but only the client library's own log lines showed it. Register on
        the connection's close and reconnect callbacks so the SDK log
        (``KBM_LEDSAS_LOG_FORMAT``) carries one WARNING when the
        connection is lost and one INFO once it is restored.
        """
        close_callbacks = getattr(connection, "close_callbacks", None)
        reconnect_callbacks = getattr(connection, "reconnect_callbacks", None)
        if close_callbacks is None or reconnect_callbacks is None:
            return
        try:
            close_callbacks.add(self._on_broker_connection_closed)
            reconnect_callbacks.add(self._on_broker_reconnected)
        except Exception:  # pragma: no cover - never block startup on logging
            logger.debug("Could not watch the broker connection state", exc_info=True)
            return
        # The SDK now reports this connection's outages itself: the client
        # library's own WARNINGs about the same events go to DEBUG (see
        # reports_broker_record).
        self._note_protocol_connection(connection)
        watch_broker_outages(self)

    def _note_protocol_connection(self, connection: object) -> None:
        """Remember the protocol-level connection under ``connection``
        (``connection.transport.connection``) while it has one."""
        current = getattr(getattr(connection, "transport", None), "connection", None)
        if current is not None:
            self._protocol_connection = current

    def reports_broker_record(self, kind: str, connection: object) -> bool:
        """True when a client-library record about ``connection`` (the
        broker connection object the record names) describes an event this
        transport reports in its own records:

        - ``"close"``: the broker closed the connection. The close callback
          logs the outage WARNING for it (or already has, during an outage),
          unless the service is stopping, when the record keeps its level.
        - ``"reconnect"``: a reconnect attempt while the outage WARNING has
          been logged and the recovery INFO has not.

        - ``"consumer_cancel"``: ``connection`` is the record's
          ``(consumer tag, channel)`` pair. True when the tag is this
          transport's command consumer and the channel is the one its cancel
          callback is registered on: that callback logs the SDK's ERROR for
          the cancel right after the record (or the cancel was already
          reported), unless the service is stopping.

        Matched by identity only: the robust connection itself (the
        reconnect records name it) or the protocol-level connection under it
        (the close records name that one), never another connection, also
        one of the application's own to the same broker URL."""
        if kind == "consumer_cancel":
            return self._reports_consumer_cancel(connection)
        mine = self.connection
        if mine is None or connection is None:
            return False
        if connection is not mine:
            under = getattr(getattr(mine, "transport", None), "connection", None)
            if connection is not under and connection is not self._protocol_connection:
                return False
        if kind == "close":
            # Ordering: the library logs its close record (the broker's
            # Connection.Close, or aiormq 7.x's "reader exited abnormally")
            # about 1 ms BEFORE the close callback that logs the SDK's own
            # outage WARNING for that same close, so the record is matched
            # here while the service is running, not only once the WARNING
            # is out. If the close callback never fired (callbacks not
            # registered: then this transport never registered as a watcher
            # either, see _watch_connection_state), no record would be
            # lowered; if it fires but logs nothing because the outage is
            # already reported, the record belongs to that outage.
            return not self._shutdown_guard.stopping
        if kind == "reconnect":
            return self._broker_connection_lost
        return False

    def _reports_consumer_cancel(self, subject: object) -> bool:
        """See ``reports_broker_record`` (``"consumer_cancel"``)."""
        if not isinstance(subject, tuple) or len(subject) != 2:
            return False
        tag, channel = subject
        on = self._cancel_callback_on
        if on is None or channel is not on:
            return False
        consumer = self.consumer
        mine = getattr(consumer, "consumer_tag", None)
        if not isinstance(mine, str) or not mine or tag != mine:
            return False
        if self._shutdown_guard.stopping or getattr(consumer, "consuming_stopped", False) is True:
            return False
        return True

    def _watch_consumer_channel(self, channel: object) -> None:
        """Register on the consumer channel's close callbacks, so that a
        close by the broker at its consumer_timeout (a command held
        unacknowledged too long) is reported as such (see
        ``AMQPConsumer.note_channel_closed``). The connection stays up and
        the channel is reopened by the client; only the client library's own
        records showed the close, and the commands whose delivery the broker
        took back were later reported as if the connection had been lost."""
        close_callbacks = getattr(channel, "close_callbacks", None)
        add = getattr(close_callbacks, "add", None)
        # A real channel's add() is a plain method; a coroutine function
        # here is a test double, whose call would never run.
        if add is None or inspect.iscoroutinefunction(add):
            return
        try:
            add(self._on_consumer_channel_closed)
            reopen = getattr(getattr(channel, "reopen_callbacks", None), "add", None)
            if reopen is not None and not inspect.iscoroutinefunction(reopen):
                # A reopened channel has a new protocol-level channel: the
                # cancel callback goes on it at once (see
                # _refresh_consumer_underlay).
                reopen(self._on_consumer_channel_reopened)
        except Exception:  # pragma: no cover - never block startup on logging
            logger.debug("Could not watch the consumer channel", exc_info=True)

    def _on_consumer_channel_reopened(self, *_args: object) -> None:
        """Reopen callback of the consumer channel. Never raises."""
        try:
            asyncio.get_running_loop().create_task(self._refresh_consumer_underlay())
        except Exception:  # pragma: no cover - a callback must not raise
            logger.debug("Consumer channel reopen not handled", exc_info=True)

    def _on_consumer_channel_closed(
        self, _sender: object, error: BaseException | None = None
    ) -> None:
        """Close callback of the consumer channel (see
        ``_watch_consumer_channel``). Never raises."""
        consumer = self.consumer
        if consumer is None:
            return
        try:
            consumer.note_channel_closed(error)
        except Exception:  # pragma: no cover - a callback must not raise
            logger.debug("Consumer channel close not classified", exc_info=True)

    def _on_broker_connection_closed(
        self, _sender: object, error: BaseException | None = None
    ) -> None:
        """Close callback: one WARNING per outage (not on our own close).

        The service closes the connection itself only in ``stop()``, after
        shutdown began; any other close is a lost connection, also one
        without an error: the client library closes the connection with
        no error (or a cancellation) when no frame came from the broker
        within its heartbeat timeout (a frozen broker, a network path that
        drops packets, or this service's event loop blocked too long)."""
        if self._shutdown_guard.stopping or self._broker_connection_lost:
            return
        if error is None or isinstance(error, asyncio.CancelledError):
            cause = (
                "no frames from the broker within the heartbeat timeout, "
                f"about {self._heartbeat_timeout_text()}"
            )
            error_class = "HeartbeatTimeout"
        else:
            cause = self._broker_text(_describe_error(error) or type(error).__name__)
            error_class = type(error).__name__
        self._broker_connection_lost = True
        self._broker_connection_lost_error = (
            error
            if error is not None and not isinstance(error, asyncio.CancelledError)
            else BrokerNotReachable(cause)
        )
        logger.warning(
            "Lost the connection to the AMQP broker (%s); reconnecting "
            "automatically. Commands not yet acknowledged are redelivered "
            "by the broker; /ready answers 503 until the connection is back.",
            cause,
            extra={"error_class": error_class},
        )

    def _effective_heartbeat(self) -> int | None:
        """The heartbeat interval requested from the broker: the URL's
        ``?heartbeat=`` when it sets one, else ``heartbeat`` (None: the
        client library's default, 60)."""
        from_url = _url_heartbeat(urlsplit(str(self.rabbitmq_url)).query)
        if from_url is not None:
            try:
                return int(from_url)
            except ValueError:
                return None
        return 60 if self.heartbeat is None else int(self.heartbeat)

    def _heartbeat_text(self) -> str:
        """``60s`` / ``off`` for the connect record."""
        value = self._effective_heartbeat()
        return "off" if value == 0 else f"{value}s"

    def _warn_heartbeat_off(self) -> None:
        """One WARNING when heartbeats are off (``KBM_LEDSAS_HEARTBEAT=0``,
        or ``heartbeat=0`` in the broker URL's query): the service then
        does not notice a broker that stops answering without closing the
        connection. Names the setting, no part of the URL. The value is
        used, as before."""
        if self._effective_heartbeat() != 0:
            return
        from_url = _url_heartbeat(urlsplit(str(self.rabbitmq_url)).query) is not None
        logger.warning(
            "AMQP heartbeats are off (%s): a broker or network path that "
            "stops answering without closing the connection is not "
            "detected, so the SDK does not reconnect and /ready keeps "
            "answering 200. Set a heartbeat interval from 1 to 600 seconds "
            "(KBM_LEDSAS_HEARTBEAT, 60 by default).",
            "KBM_LEDSAS_RABBITMQ_URL sets heartbeat=0" if from_url else "KBM_LEDSAS_HEARTBEAT=0",
            extra={"heartbeat": 0},
        )

    def _heartbeat_timeout_text(self) -> str:
        """How long the client library waits for a frame before it closes
        the connection (3 x (interval + 1) s)."""
        value = self._effective_heartbeat() or 60
        return f"{3 * (value + 1)} s"

    async def _host_lookup_failure(self) -> str | None:
        """After a connect timeout: the 'does not resolve' reason when the
        broker's host name cannot be looked up (within a few seconds),
        else None. The host is not named when the URL holds an '@' after a
        '/' (see _broker_host_hidden). The host is the one the client
        library connects to (security.client_library_host)."""
        host = client_library_host(str(self.rabbitmq_url))
        if not host:
            return None
        hidden = self._broker_host_hidden()
        try:
            await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(host, None),
                timeout=min(5.0, float(self.connect_timeout)),
            )
        except TimeoutError:
            return (
                f"{_unresolved_host_subject(host, hidden)} did not resolve "
                f"within {min(5.0, float(self.connect_timeout)):g}s (no answer "
                f"from the name server); {_unresolved_host_advice(hidden)}"
            )
        except OSError as e:
            return _unresolved_host_error(e, host, host_hidden=hidden)
        except Exception:  # pragma: no cover - never mask the real failure
            return None
        return None

    def _on_broker_reconnected(self, _sender: object, *_args: object) -> None:
        """Reconnect callback: one INFO once the connection is back."""
        try:
            self._note_protocol_connection(self.connection)
        except Exception:  # pragma: no cover - a callback must not raise
            pass
        if not self._broker_connection_lost:
            return
        self._broker_connection_lost = False
        self._broker_connection_lost_error = None
        logger.info("Reconnected to the AMQP broker; consuming commands again")

    def begin_shutdown(self) -> None:
        """Start shutting down: bound every broker round trip from now on.

        Called by the service when it stops taking new work, before the
        commands still in flight are drained (and again, idempotently, by
        stop()). Their reply and status publishes then get at most
        ``SHUTDOWN_STEP_TIMEOUT_S`` per broker round trip, including one
        already waiting, so a stopped or stalled broker cannot hold the
        drain until the platform kills the process; their ACK / NACK /
        reject gets the same bound. A reply that cannot be confirmed, or a
        settlement that cannot be sent, leaves its command unacknowledged
        for redelivery (see ``broker_unreachable_at_shutdown``). Handler
        run time is not bounded, and with a healthy broker nothing changes.
        """
        self._shutdown_guard.step_timeout = self.SHUTDOWN_STEP_TIMEOUT_S
        self._shutdown_guard.begin_shutdown()
        # The connection was already lost when the shutdown began (the
        # client is still reconnecting): the broker counts as unreachable
        # from the start, so the service cancels its running handlers at
        # once (their reply and acknowledgement cannot be sent on the lost
        # connection, and the broker delivers the commands again) and stop()
        # skips the round trips, instead of waiting for handlers to finish
        # and for a reconnection.
        if self._connection_down():
            # Latched without a cause unless the outage's error is known:
            # the first round trip that fails names it, else the report
            # says the connection was already lost (see stop()).
            self._shutdown_guard.mark_unreachable(self._broker_connection_lost_error)

    def take_slow_body_reads(self) -> "list[tuple[float, int]]":
        """The ``(seconds, body bytes)`` of each command body whose reading
        held the event loop at least 0.05 s since the last call (decoding,
        parsing and checking it run on the event loop), and forget them.
        The event-loop watchdog names them when the loop was blocked."""
        if self.consumer is None:
            return []
        return self.consumer.take_slow_body_reads()

    @property
    def broker_unreachable_at_shutdown(self) -> bool:
        """True once shutdown has begun and the broker was found unreachable.

        While True, a command whose reply could not be confirmed, or whose
        ACK / requeue / dead-letter could not be sent (the consumer then
        raises ``BrokerNotReachable``, a ``ConnectionError``), must be left
        unacknowledged rather than dead-lettered: neither an ACK nor a
        reject can reach the broker reliably, and the broker redelivers
        every unacknowledged message once this connection is gone.
        """
        return self._shutdown_guard.fail_fast

    def _reply_lost_with_connection(self, error: BaseException, message_id: str) -> bool:
        """True when a reply publish failed because the broker connection
        is gone, outside shutdown.

        Requires both a connection-level error and evidence that the
        connection really dropped (the connection is down or reconnecting,
        or the command arrived on a channel that has closed since). A
        failure while the connection is healthy keeps the existing
        handling (the command is dead-lettered), so a defect can never
        requeue a command over and over.
        """
        if not is_broker_unreachable(error):
            return False
        if self._broker_connection_lost or not self.is_ready():
            return True
        consumer = self.consumer
        return consumer is not None and consumer.delivery_is_stale(message_id)

    def _unreachable_at_shutdown(self, error: BaseException) -> bool:
        """Classify a publish failure as "broker unreachable during shutdown"
        (latching the guard), as opposed to a broker refusal or a failure in
        normal operation, both of which keep their existing handling."""
        guard = self._shutdown_guard
        if guard.stopping and is_broker_unreachable(error):
            guard.mark_unreachable(error)
            return True
        return False

    async def stop_consuming(self) -> list[Command]:
        """Stop receiving new commands at shutdown (called by the service
        when it stops taking commands, before the drain).

        The consumer is cancelled (one broker round trip, bounded by
        ``SHUTDOWN_STEP_TIMEOUT_S``; skipped once the broker is known to be
        unreachable) while the channel stays open, so the commands still
        running reply and are acknowledged as usual, and the broker sends
        the commands this service gives back to the other replicas instead
        of to this one. The commands received but not yet handed to the
        service are given back at once and returned. Never raises.
        """
        if self.consumer is None:
            return []
        return await self.consumer.stop_consuming(
            timeout=self.SHUTDOWN_STEP_TIMEOUT_S,
            skip_cancel=self._shutdown_guard.broker_unreachable,
        )

    async def release(self, message_id: str) -> None:
        """Give a command's delivery back to the broker without counting a
        retry and without replying (for example a command that got a worker
        only after shutdown began). Dropped if its channel has closed (the
        broker already has it back). Never raises."""
        if self.consumer is not None:
            await self.consumer.release(message_id)

    def get_blob_operations(self) -> BlobOperations:
        """
        Get blob operations interface.

        Returns:
            DirectBlobOperations instance
        """
        return self.blob_ops

    async def stop(self) -> None:
        """
        Graceful shutdown of transport.

        Stops consumer, closes connections, and cleans up resources.

        Every step that needs a broker round trip (consumer cancel,
        channel close, connection close) is bounded by
        ``SHUTDOWN_STEP_TIMEOUT_S``, like the reply/status publishes of
        commands drained after ``begin_shutdown()``. If the broker is
        unreachable or does not answer (an outage while the client is
        reconnecting, or a stalled broker), shutdown stops waiting for it:
        the remaining round trips are skipped and the connection is closed
        locally, which also ends the client's reconnect loop. A single
        WARNING reports this, with the cause (error class and message, no
        traceback); unacknowledged messages, including commands whose reply
        could not be confirmed or whose ACK / requeue / dead-letter could
        not be sent, are redelivered by the broker, so nothing is lost (a
        finished command runs again, at-least-once). Without these bounds a
        SIGTERM during a broker outage would wait for a reconnection that
        never comes, until the platform kills the process.
        """
        logger.info("Stopping DirectTransport")

        for name in ("_consumer_watch", "_consumer_recovery"):
            task = getattr(self, name)
            setattr(self, name, None)
            if task is not None and not task.done():
                task.cancel()

        step_timeout = self.SHUTDOWN_STEP_TIMEOUT_S
        guard = self._shutdown_guard
        self.begin_shutdown()
        # Read before consumer.stop() clears them; reported if the broker
        # turns out to be unreachable.
        pending_at_stop = self.consumer.pending_count if self.consumer else 0
        if not isinstance(pending_at_stop, int):
            pending_at_stop = 0
        unsettled = getattr(self.consumer, "unsettled_at_shutdown", 0)
        if not isinstance(unsettled, int):
            unsettled = 0
        # False when stop() runs because start() failed before the consumer
        # was subscribed: start() already logged the failure as one line.
        was_consuming = bool(
            self.consumer is not None and getattr(self.consumer, "consumer_tag", None)
        )

        # Stop consumer. Once the broker is known unreachable (e.g. a reply
        # publish of a drained command already found it gone), the cancel
        # round trip is skipped altogether.
        if self.consumer:
            try:
                if guard.broker_unreachable:
                    stopped = await self.consumer.stop(timeout=step_timeout, skip_cancel=True)
                else:
                    stopped = await self.consumer.stop(timeout=step_timeout)
                # Only an explicit False means "broker not reachable".
                if stopped is False:
                    cause = getattr(self.consumer, "stop_error", None)
                    guard.mark_unreachable(
                        cause
                        if isinstance(cause, BaseException)
                        else BrokerNotReachable("connection to the broker already lost")
                    )
                logger.debug("Consumer stopped")
            except Exception:
                logger.error("Error stopping consumer", exc_info=True)

        # Close the publisher's idle channels, then the consumer/topology
        # channel. Skipped when the broker is unreachable: closing the
        # connection below releases the channels locally without a round
        # trip.
        if not guard.broker_unreachable and self.publisher is not None:
            try:
                await await_bounded(self.publisher.close(), step_timeout)
            except BROKER_UNREACHABLE_ERRORS as e:
                guard.mark_unreachable(e)
            except Exception:
                logger.debug("Closing the publisher's channels failed", exc_info=True)
        if not guard.broker_unreachable and self.channel and not self.channel.is_closed:
            try:
                await await_bounded(self.channel.close(), step_timeout)
                logger.debug("Channel closed")
            except BROKER_UNREACHABLE_ERRORS as e:
                guard.mark_unreachable(e)
            except Exception:
                logger.error("Error closing channel", exc_info=True)

        # Close connection. Always attempted: on a robust connection this
        # also stops the reconnect loop, and with the broker gone it
        # completes locally.
        if self.connection and not self.connection.is_closed:
            try:
                await await_bounded(self.connection.close(), step_timeout)
                logger.debug("Connection closed")
            except BROKER_UNREACHABLE_ERRORS as e:
                guard.mark_unreachable(e)
            except Exception:
                logger.error("Error closing connection", exc_info=True)
        # The connection is closed: no record of it is this transport's to
        # report any more.
        unwatch_broker_outages(self)

        if guard.broker_unreachable:
            cause = guard.cause or BrokerNotReachable("connection to the broker already lost")
            undelivered = self.replies_undelivered_at_shutdown
            message = (
                "AMQP broker not reachable during shutdown (connection lost, "
                "or no answer within %g s); stopped without waiting for it "
                "(connection closed locally). Unacknowledged messages (%d "
                "held by this consumer) are redelivered by the broker."
            )
            args: list = [step_timeout, pending_at_stop]
            if undelivered:
                message += (
                    " %d finished command(s) could not confirm their reply "
                    "and run again on redelivery; a reply may still arrive "
                    "late, so the caller can receive it twice."
                )
                args.append(undelivered)
            if unsettled:
                message += (
                    " %d finished command(s) could not be acknowledged, "
                    "requeued or dead-lettered and run again on redelivery."
                )
                args.append(unsettled)
            # Read after the consumer stopped: a settlement can still be
            # written while it stops.
            settled = getattr(self.consumer, "settled_while_stopping", 0)
            if not isinstance(settled, int):
                settled = 0
            if settled:
                message += (
                    " %d acknowledgement(s), requeue(s) or dead-letter(s) "
                    "were sent after the stop signal; the broker does not "
                    "answer them, so they may not have reached it, and "
                    "those commands may be delivered and run again."
                )
                args.append(settled)
            message += " Cause: %s."
            args.append(self._broker_text(_describe_cause(cause)))
            # One WARNING for a real shutdown. When stop() runs because
            # start() failed, start() already logged the failure as one
            # clean line; this is detail for it, so INFO.
            logger.log(
                logging.WARNING if was_consuming else logging.INFO,
                message,
                *args,
                extra={
                    "pending_messages": pending_at_stop,
                    "replies_undelivered": undelivered,
                    "commands_unsettled": unsettled,
                    "settlements_unconfirmed": settled,
                    "shutdown_step_timeout_s": step_timeout,
                    "cause_error_class": (type(cause).__name__ if cause else None),
                    "cause_error": (self._broker_text(_describe_error(cause)) if cause else None),
                },
            )

        # Close Azure Blob client. Don't re-log "Azure Blob client
        # closed" here — AzureBlobClient.close() already logs an INFO
        # record from kbm_ledsas_sdk.blob.azure_client; a second DEBUG
        # line from this layer duplicates the lifecycle event without
        # adding information.
        try:
            await self.azure_client.close()
        except Exception:
            logger.error("Error closing Azure client", exc_info=True)

    def _connection_down(self) -> bool:
        """True when the broker connection is lost (closed, or the client is
        reconnecting). A transport that never connected is not "down"."""
        connection = self.connection
        if connection is None:
            return False
        if self._broker_connection_lost or connection.is_closed:
            return True
        connected = getattr(connection, "connected", None)
        if connected is not None and hasattr(connected, "is_set"):
            return not connected.is_set()
        return False

    def is_ready(self) -> bool:
        """True while the broker connection is actually up.

        A robust connection that lost the broker and is reconnecting is
        not "closed" (only an explicit close() closes it), so
        ``is_closed`` alone kept /ready at 200 through a whole broker
        outage. Readiness also requires the connection's ``connected``
        state (cleared while reconnecting) and an open consumer channel.
        """
        connection = self.connection
        if connection is None or connection.is_closed:
            return False
        connected = getattr(connection, "connected", None)
        if connected is not None and hasattr(connected, "is_set"):
            if not connected.is_set():
                return False
        transport = getattr(connection, "transport", None)
        if transport is None:
            return False
        channel = self.channel
        if channel is None or getattr(channel, "is_closed", False) is True:
            return False
        if self._consumer_cancelled or self._consumer_registered() is False:
            # The broker cancelled the command consumer: the connection is
            # up but no command arrives.
            return False
        return True

    def _consumer_registered(self) -> bool | None:
        """Whether the broker still delivers to the command consumer: True
        while its consumer tag is registered on the consumer channel,
        False once the broker cancelled it (Basic.Cancel: the queue was
        deleted, or the queue's node is down), None when it cannot be
        told (not consuming yet, shutting down, the connection or the
        channel is down, the channel not read yet, or a test double).
        Reads the protocol-level channel cached by
        ``_refresh_consumer_underlay``."""
        consumer = self.consumer
        tag = getattr(consumer, "consumer_tag", None)
        if not isinstance(tag, str) or not tag:
            return None
        if self._shutdown_guard.stopping or getattr(consumer, "consuming_stopped", False) is True:
            return None
        if self._connection_down():
            return None
        channel = self.channel
        if channel is None or getattr(channel, "is_closed", True) is not False:
            return None
        underlay = self._consumer_underlay
        if underlay is None or getattr(underlay, "is_closed", False) is True:
            return None
        consumers = getattr(underlay, "consumers", None)
        if not isinstance(consumers, dict):
            return None
        return tag in consumers

    def _warn_consumer_check_once(self, why: str) -> None:
        if self._consumer_check_warned:
            return
        self._consumer_check_warned = True
        logger.warning(
            "Cannot check whether the AMQP broker still delivers commands to "
            "this service (%s): a cancel of the command consumer by the "
            "broker may go unnoticed.",
            why,
        )

    async def _refresh_consumer_underlay(self) -> object | None:
        """Read the consumer channel's protocol-level channel (cached for
        ``_consumer_registered``) and register the cancel callback on it
        where the client library has one. None while it cannot be read (the
        connection or the channel is down). Never raises."""
        channel = self.channel
        if channel is None or self._connection_down():
            return None
        if getattr(channel, "is_closed", True) is not False:
            return None
        get = getattr(channel, "get_underlay_channel", None)
        if get is None:
            self._warn_consumer_check_once("the AMQP client library has no get_underlay_channel()")
            return None
        try:
            underlay = await asyncio.wait_for(
                get(), timeout=max(0.1, float(self.CONSUMER_CHECK_INTERVAL_S))
            )
        except asyncio.CancelledError:
            raise
        except (TimeoutError, aiormq.exceptions.AMQPError, ConnectionError):
            return None  # the channel is being reopened
        except Exception as e:  # noqa: BLE001 - never crash the watch
            self._warn_consumer_check_once(self._broker_text(_describe_cause(e)))
            return None
        if not isinstance(getattr(underlay, "consumers", None), dict):
            self._warn_consumer_check_once(
                "the AMQP client library's channel has no consumer table"
            )
            return None
        self._consumer_underlay = underlay
        if underlay is not self._cancel_callback_on:
            callbacks = getattr(underlay, "on_consumer_cancel_callbacks", None)
            if callbacks is not None and hasattr(callbacks, "add"):
                try:
                    callbacks.add(self._on_consumer_cancel_frame)
                    self._cancel_callback_on = underlay
                except Exception:  # pragma: no cover - keep the poll
                    logger.debug("Cancel callback not registered", exc_info=True)
        return underlay

    def _on_consumer_cancel_frame(self, frame: object) -> None:
        """The client library's consumer-cancel callback (aiormq 7 and
        later): a Basic.Cancel from the broker. Reports a cancel of the
        command consumer at once and waits for it to be back (see
        ``_recover_consumer``). Never raises."""
        try:
            consumer = self.consumer
            tag = getattr(consumer, "consumer_tag", None)
            if (
                not tag
                or getattr(frame, "consumer_tag", None) != tag
                or self._shutdown_guard.stopping
                or getattr(consumer, "consuming_stopped", False) is True
                or self._consumer_cancelled
            ):
                return
            self._report_consumer_cancelled()
            self._consumer_recovery = asyncio.get_running_loop().create_task(
                self._recover_consumer(), name="sdk-consumer-recovery"
            )
        except Exception:  # pragma: no cover - a callback must not raise
            logger.debug("Consumer cancel not handled", exc_info=True)

    def _queue_name(self) -> str:
        return getattr(getattr(self.consumer, "queue", None), "name", "the command queue")

    def _report_consumer_cancelled(self) -> None:
        """One ERROR, and /ready answers 503 until consuming again."""
        queue_name = self._queue_name()
        self._consumer_cancelled = True
        logger.error(
            "The AMQP broker cancelled the command consumer on %s (the queue "
            "was deleted, or the node that holds it is down): no command "
            "arrives, and /ready answers 503. Declaring the queue again and "
            "consuming again.",
            queue_name,
            extra={"queue": queue_name},
        )

    def _report_consuming_again(self) -> None:
        self._consumer_cancelled = False
        queue_name = self._queue_name()
        logger.info(
            "Consuming commands from %s again",
            queue_name,
            extra={"queue": queue_name},
        )

    def _library_restores_consumers(self) -> bool:
        """True when the client library restores a consumer the broker
        cancelled by itself (aio-pika 10's robust channel, once the queue
        exists again)."""
        return callable(getattr(self.channel, "_restore_missing_consumers", None))

    async def _recover_consumer(self) -> None:
        """After a cancel reported by the client library's callback, wait
        for the consumer to be back, counting only the time the connection
        is up.

        Where the client library restores the consumer itself (aio-pika
        10, under the same tag, retrying until the queue exists), the
        service does not consume a second time: after
        2 x ``CONSUMER_CHECK_INTERVAL_S`` it declares its exchanges and
        queues again, so that the library's restore can succeed, and waits
        for it (consuming itself only if the consumer is still not back
        ``CONSUMER_RETRY_MAX_S`` later). Otherwise it declares and consumes
        again itself (``_consume_again``). One INFO once consuming again."""
        try:
            waited = 0.0
            declared_at: float | None = None
            delay = float(self.CONSUMER_CHECK_INTERVAL_S)
            next_declare = 2 * float(self.CONSUMER_CHECK_INTERVAL_S)
            step = max(0.01, min(0.25, float(self.CONSUMER_CHECK_INTERVAL_S) / 4))
            while not self._shutdown_guard.stopping:
                await asyncio.sleep(step)
                if self._connection_down():
                    continue  # the client library is reconnecting
                # The cached channel first: the library restores the
                # consumer on the same channel, and reading the channel
                # again can wait on the library's own recovery.
                registered = self._consumer_registered()
                if registered is not True:
                    await self._refresh_consumer_underlay()
                    registered = self._consumer_registered()
                if registered is True:
                    self._report_consuming_again()
                    return
                if registered is None:
                    continue
                waited += step
                if not self._library_restores_consumers():
                    if waited >= 2 * float(self.CONSUMER_CHECK_INTERVAL_S):
                        await self._consume_again(report=False)
                        return
                    continue
                if declared_at is None and waited >= next_declare:
                    try:
                        await declare_topology(
                            channel=self.channel,
                            service_name=self.service_name,
                            tenant=self.tenant,
                        )
                        declared_at = waited
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.warning(
                            "Could not declare %s again (%s); retrying in %g s",
                            self._queue_name(),
                            self._broker_text(_describe_cause(e)),
                            delay,
                            extra={"queue": self._queue_name(), "error_class": type(e).__name__},
                        )
                        next_declare = waited + delay
                        delay = min(delay * 2, self.CONSUMER_RETRY_MAX_S)
                elif declared_at is not None and waited - declared_at >= float(
                    self.CONSUMER_RETRY_MAX_S
                ):
                    await self._consume_again(report=False)
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - never crash the service
            logger.debug("The consumer recovery stopped", exc_info=True)

    async def _watch_consumer(self) -> None:
        """Notice a cancel of the command consumer by the broker.

        The broker cancels a consumer when its queue is deleted (another
        client deleted it, even if it re-created it at once) or the node
        holding a classic queue goes down. Where the client library calls
        back on a cancel (aiormq 7 and later) the callback reports it at
        once (see ``_on_consumer_cancel_frame``). As a fallback on every
        version, the consumer's tag is checked every
        ``CONSUMER_CHECK_INTERVAL_S`` (twice in a row, so a reconnect in
        progress is not mistaken for it): one ERROR, ``/ready`` answers
        503, and the service declares its exchanges and queues again and
        consumes again, retrying with a growing delay (at most
        ``CONSUMER_RETRY_MAX_S``) until it succeeds; one INFO then."""
        misses = 0
        try:
            while not self._shutdown_guard.stopping:
                await asyncio.sleep(self.CONSUMER_CHECK_INTERVAL_S)
                await self._refresh_consumer_underlay()
                recovery = self._consumer_recovery
                if self._consumer_cancelled and recovery is not None and not recovery.done():
                    misses = 0
                    continue  # the callback path handles this cancel
                registered = self._consumer_registered()
                if registered is False:
                    misses += 1
                else:
                    misses = 0
                if misses >= 2:
                    misses = 0
                    await self._consume_again()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - the watch must never crash the service
            logger.debug("The consumer watch stopped", exc_info=True)

    async def _consume_again(self, report: bool = True) -> None:
        """After the broker cancelled the command consumer: declare the
        topology again and consume again (see ``_watch_consumer``).
        ``report=False``: the cancel was already reported."""
        consumer = self.consumer
        if consumer is None or self.channel is None:
            return
        queue_name = self._queue_name()
        if report:
            self._report_consumer_cancelled()
        self._consumer_cancelled = True
        delay = self.CONSUMER_CHECK_INTERVAL_S
        while not self._shutdown_guard.stopping:
            try:
                await declare_topology(
                    channel=self.channel,
                    service_name=self.service_name,
                    tenant=self.tenant,
                )
                # The client library may have restored the consumer
                # meanwhile: never consume twice under one tag.
                await self._refresh_consumer_underlay()
                if self._consumer_registered() is not True:
                    await consumer.consume_again()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    "Could not consume from %s again (%s); retrying in %g s",
                    queue_name,
                    self._broker_text(_describe_cause(e)),
                    delay,
                    extra={"queue": queue_name, "error_class": type(e).__name__},
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.CONSUMER_RETRY_MAX_S)
                continue
            self._report_consuming_again()
            return

    def get_retry_count(self, message_id: str) -> int:
        """Forward to the consumer's in-process retry tracker.

        app.py reads this before deciding whether to requeue or DLQ a
        Retryable failure, enforcing KBM_LEDSAS_MAX_RETRIES. Returns 0
        when the transport hasn't started or the id is unknown.
        """
        if self.consumer is None:
            return 0
        return self.consumer.get_retry_count(message_id)
