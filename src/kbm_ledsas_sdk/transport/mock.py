"""
Mock transport for unit testing.

Provides an in-memory implementation of the Transport interface that:
- Stores commands in a queue for testing
- Records acks/nacks for verification
- Captures sent responses and status updates
- Provides a mock BlobOperations implementation

Use this in unit tests to test SDK logic without real infrastructure.
"""

import asyncio
import logging
from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import (
    Any,
)

from ..blob.operations import (
    BlobOperations,
    BytesLike,
    JSONUploadValue,
    JSONValue,
    _check_container,
    _check_overwrite,
    _check_progress_callback,
    _check_stream_chunk,
    _check_upload_data,
    _check_upload_json_root,
    _check_upload_path,
    _check_upload_stream,
    _checked_json_root,
    _ensure_blob_ref,
)
from ..models.blob import BlobRef
from ..models.errors import ArgumentTypeError
from ..models.messages import Command, Response, Status
from ..utils.logging import _safe_repr, masked_logger
from .base import Transport

logger: logging.Logger = masked_logger(__name__)

# The (call, argument) pairs already warned (once per process each) for an
# argument ctx.blob refuses but the test double accepts, as earlier releases
# did (see _accepted_with_warning).
_LENIENT_ARGUMENT_WARNED: set[tuple[str, str]] = set()

# Said once per process for each call and argument: what ctx.blob does, what
# the test double does now, and the upcoming change. The argument is named by
# a constant (never its value: the check's own text may quote it).
LENIENT_ARGUMENT_WARNING_TEXT = (
    "MockBlobOperations.%s accepted an argument that ctx.blob refuses (%s: "
    "%s). The test double accepts it, as earlier releases did, but a future "
    "release of the SDK refuses it there too, as ctx.blob does."
)
# What each argument the test double accepts leniently is, when ctx.blob
# refuses it.
_LENIENT_ARGUMENT_PROBLEMS = {
    "data": "data that is not bytes, bytearray or memoryview",
    "overwrite": "an overwrite that is not True or False",
    "path": "a path that is not a string or that a blob path cannot be",
    "container": "not a valid container name",
}


def _accepted_with_warning(call: str, argument: str, check: Callable[[], Any]) -> bool:
    """Run ``check`` (one of the argument checks of ``ctx.blob``). False when
    it passes; True, with one WARNING per process for ``call`` and
    ``argument`` (``LENIENT_ARGUMENT_WARNING_TEXT``), when it refuses the
    argument: the test double then goes on as earlier releases did."""
    try:
        check()
    except (TypeError, ValueError) as error:
        key = (call, argument)
        if key not in _LENIENT_ARGUMENT_WARNED:
            _LENIENT_ARGUMENT_WARNED.add(key)
            logger.warning(
                LENIENT_ARGUMENT_WARNING_TEXT,
                call,
                type(error).__name__,
                _LENIENT_ARGUMENT_PROBLEMS.get(argument, f"the {argument} argument"),
            )
        return True
    return False


class MockBlobOperations(BlobOperations):
    """
    Mock blob operations for testing.

    Stores uploaded blobs in memory and allows pre-populating blobs for download tests.
    An uploaded blob is stored under one key of ``blobs``: its versioned URI
    (the one the upload returns). A download by the plain
    ``azblob://<container>/<path>`` URI returns the latest version uploaded
    to that path, as with the real storage.

    The uploads check their arguments as ``ctx.blob`` does, before anything
    is stored. An argument earlier releases of the test double accepted
    although ``ctx.blob`` refuses it (a ``path`` that is not a string, an
    ``overwrite`` that is not a bool, ``data`` that is not bytes) is still
    accepted, with one WARNING per process and call naming the argument; a
    future release refuses it, as ``ctx.blob`` does. A container or a path
    that cannot form a blob URI raises the same error as before, now before
    anything is stored.
    """

    def __init__(self) -> None:
        """Initialize mock blob storage."""
        # uri -> data: each upload under its versioned URI; add_blob() under
        # the URI it is given.
        self.blobs: dict[str, bytes] = {}
        self.upload_count: int = 0
        self.download_count: int = 0

    @property
    def _latest(self) -> dict[str, str]:
        """plain URI -> the versioned URI of the latest upload to that path
        (looked up by a download by the plain URI). Made on first use, so a
        subclass whose ``__init__`` does not call this one still works."""
        latest = self.__dict__.get("_latest_uploads")
        if latest is None:
            latest = self.__dict__["_latest_uploads"] = {}
        return latest

    def add_blob(self, uri: str, data: bytes) -> None:
        """
        Pre-populate a blob for download tests.

        Args:
            uri: Blob URI (azblob://...)
            data: Blob data
        """
        self.blobs[uri] = data
        # A blob added under its plain URI is the latest at that path.
        self._latest.pop(uri, None)

    def _stored_key(self, uri: str) -> str:
        """The key of ``blobs`` a download of ``uri`` reads: for a plain URI
        (no ``versionId``) uploaded to since it was last added with
        add_blob(), the versioned URI of the latest upload to that path;
        else ``uri`` itself."""
        latest = self._latest.get(uri)
        if latest is not None and latest in self.blobs:
            return latest
        return uri

    async def download_bytes(self, blob_ref: str | BlobRef) -> bytes:
        """Download blob from mock storage. Takes a ``BlobRef`` or an
        ``azblob://`` URI string, checked as the real blob calls check it."""
        blob_ref = _ensure_blob_ref(blob_ref)
        self.download_count += 1
        key = self._stored_key(blob_ref.uri)
        if key not in self.blobs:
            raise FileNotFoundError(f"Blob not found: {blob_ref.uri}")
        return self.blobs[key]

    async def download_json(self, blob_ref: str | BlobRef) -> JSONValue:
        """Download and parse JSON from mock storage."""
        import json

        blob_ref = _ensure_blob_ref(blob_ref)
        data = await self.download_bytes(blob_ref)
        return _checked_json_root(blob_ref, json.loads(data.decode("utf-8")))

    async def upload_bytes(
        self,
        container: str,
        data: BytesLike,
        path: str | None = None,
        overwrite: bool = False,
    ) -> BlobRef:
        """Upload bytes to mock storage. The arguments are checked as by
        ``ctx.blob`` (see the class docstring), before anything is stored."""
        return await self._upload("upload_bytes", container, data, path, overwrite)

    async def _upload(
        self,
        call: str,
        container: str,
        data: Any,
        path: str | None,
        overwrite: Any,
    ) -> BlobRef:
        """The upload of every ``upload_*`` call, named ``call`` in its
        WARNINGs."""
        if not _accepted_with_warning(call, "data", lambda: _check_upload_data(data)):
            data = _check_upload_data(data)
        _accepted_with_warning(call, "overwrite", lambda: _check_overwrite(overwrite))
        given_path = path
        if isinstance(path, str):
            # One leading '/' is ignored, as by ctx.blob.
            path = path[1:] if path.startswith("/") else path
        elif path is not None:
            _accepted_with_warning(call, "path", lambda: _check_upload_path(given_path))
        self.upload_count += 1
        if path is None or path == "":
            path = f"mock-{self.upload_count}.bin"

        uri = f"azblob://{container}/{path}?versionId=mock-{self.upload_count}"
        # Built before anything is stored: a container or a path a blob URI
        # cannot hold raises here (the error of earlier releases), with
        # nothing stored.
        ref = BlobRef(uri=uri)
        if isinstance(given_path, str):
            _accepted_with_warning(call, "path", lambda: _check_upload_path(given_path))
        _accepted_with_warning(call, "container", lambda: _check_container(container))
        # Mirror Azure semantics: refuse to overwrite when overwrite=False.
        # The version_id changes per upload; the path-only form (the plain
        # URI) names the blob whatever its version.
        path_key = f"azblob://{container}/{path}"
        exists = path_key in self.blobs or any(k.startswith(path_key + "?") for k in self.blobs)
        if not overwrite and exists:
            try:
                from azure.core.exceptions import ResourceExistsError
            except ImportError:  # azure-core not importable: a built-in error stands in
                raise FileExistsError(f"Blob {path_key} already exists") from None
            raise ResourceExistsError(message=f"Blob {path_key} already exists")
        self.blobs[uri] = data
        # The plain URI downloads the latest version (looked up, not stored
        # under a second key).
        self._latest[path_key] = uri
        return ref

    async def upload_json(
        self,
        container: str,
        obj: JSONUploadValue,
        path: str | None = None,
        overwrite: bool = False,
    ) -> BlobRef:
        """Upload JSON to mock storage."""
        import json

        _check_upload_json_root(obj)
        data = json.dumps(obj).encode("utf-8")
        return await self._upload("upload_json", container, data, path, overwrite)

    async def upload_text(
        self,
        container: str,
        text: str,
        path: str | None = None,
        overwrite: bool = False,
    ) -> BlobRef:
        """Upload UTF-8 text to mock storage. Text that is not a ``str``
        raises the error ``ctx.blob`` raises."""
        if not isinstance(text, str):
            raise ArgumentTypeError(
                f"upload_text() requires a string, got {type(text).__name__}. "
                f"For dict or list data, use upload_json() instead."
            )
        data = text.encode("utf-8")
        return await self._upload("upload_text", container, data, path, overwrite)

    async def download_text(self, blob_ref: str | BlobRef) -> str:
        """Download and decode UTF-8 text from mock storage."""
        data = await self.download_bytes(blob_ref)
        return data.decode("utf-8")

    async def upload_stream(
        self,
        container: str,
        stream: AsyncIterable[BytesLike],
        path: str | None = None,
        progress_callback: Callable[[int], None] | None = None,
        overwrite: bool = False,
    ) -> BlobRef:
        """Upload from async stream to mock storage. A ``progress_callback``
        that is neither None nor callable is ignored with one WARNING per
        process, before the stream is read, as by the real blob operations.
        A source that is not an async iterable, and a chunk that is not
        bytes, raise the error ``ctx.blob`` raises."""
        progress_callback = _check_progress_callback(
            progress_callback, "upload_stream", "MockBlobOperations"
        )
        _check_upload_stream(stream)
        chunks = []
        async for chunk in stream:
            chunks.append(_check_stream_chunk(chunk))
        data = b"".join(chunks)
        return await self._upload("upload_stream", container, data, path, overwrite)

    async def download_stream(
        self,
        blob_ref: str | BlobRef,
        chunk_size: int = 4096,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> AsyncIterator[bytes]:
        """Download blob as async stream from mock storage. A
        ``progress_callback`` that is neither None nor callable is ignored
        with one WARNING per process, before anything is read, as by the
        real blob operations."""
        progress_callback = _check_progress_callback(
            progress_callback, "download_stream", "MockBlobOperations"
        )
        if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size < 1:
            # As ctx.blob: a wrong type is an ArgumentTypeError, a value
            # below 1 a ValueError.
            err_class = (
                ValueError
                if isinstance(chunk_size, int) and not isinstance(chunk_size, bool)
                else ArgumentTypeError
            )
            raise err_class(
                f"chunk_size must be a positive integer, got {_safe_repr(chunk_size)[:70]}"
            )
        blob_ref = _ensure_blob_ref(blob_ref)
        data = await self.download_bytes(blob_ref)
        done = 0
        for i in range(0, len(data), chunk_size):
            chunk = data[i : i + chunk_size]
            done += len(chunk)
            if progress_callback is not None:
                progress_callback(done, len(data))
            yield chunk


class MockTransport(Transport):
    """
    Mock transport for unit testing.

    Usage:
        >>> transport = MockTransport()
        >>> transport.add_command(command)
        >>> await transport.start()
        >>> async for cmd in transport.subscribe():
        ...     # Process command
        ...     await transport.ack(cmd.envelope.message_id)
        >>> assert transport.ack_count == 1
        >>> assert len(transport.sent_responses) == 1
    """

    def __init__(self):
        """Initialize mock transport."""
        self.started: bool = False
        self.stopped: bool = False

        # Command queue for subscribe()
        self.command_queue: asyncio.Queue[Command] = asyncio.Queue()
        self.commands_to_deliver: list[Command] = []

        # Tracking acks/nacks
        self.acked_messages: list[str] = []
        self.nacked_messages: list[tuple[str, bool]] = []  # (message_id, requeue)

        # Tracking sent messages
        self.sent_responses: list[Response] = []
        self.sent_statuses: list[Status] = []

        # Blob operations
        self.blob_ops: MockBlobOperations = MockBlobOperations()

    def add_command(self, command: Command) -> None:
        """
        Add a command to be delivered via subscribe().

        Args:
            command: Command to deliver

        Example:
            >>> transport.add_command(cmd1)
            >>> transport.add_command(cmd2)
            >>> async for cmd in transport.subscribe():
            ...     print(cmd.envelope.name)
            # Yields: cmd1, cmd2
        """
        self.commands_to_deliver.append(command)

    async def start(self) -> None:
        """Initialize mock transport."""
        if self.started:
            raise RuntimeError("Transport already started")
        self.started = True

        # Enqueue all commands
        for cmd in self.commands_to_deliver:
            await self.command_queue.put(cmd)

    async def subscribe(self) -> AsyncIterator[Command]:
        """Subscribe to commands from the queue."""
        if not self.started:
            raise RuntimeError("Transport not started (call await transport.start())")

        while True:
            try:
                # Get command with timeout to allow graceful shutdown
                cmd = await asyncio.wait_for(self.command_queue.get(), timeout=0.1)
                yield cmd
            except TimeoutError:
                # Check if stopped
                if self.stopped:
                    break
                # Otherwise keep waiting
                continue

    async def ack(self, message_id: str) -> None:
        """Record message acknowledgment."""
        self.acked_messages.append(message_id)

    async def nack(self, message_id: str, requeue: bool) -> None:
        """Record message negative acknowledgment."""
        self.nacked_messages.append((message_id, requeue))

    async def send_response(self, response: Response) -> bool:
        """Record sent response. Always succeeds in the mock."""
        self.sent_responses.append(response)
        return True

    async def send_status(self, status: Status) -> None:
        """Record sent status update."""
        self.sent_statuses.append(status)

    def get_blob_operations(self) -> BlobOperations:
        """Get mock blob operations."""
        return self.blob_ops

    async def stop(self) -> None:
        """Stop mock transport."""
        self.stopped = True

    def is_ready(self) -> bool:
        """Mock readiness — true between start() and stop()."""
        return self.started and not self.stopped

    @property
    def ack_count(self) -> int:
        """Number of messages acked."""
        return len(self.acked_messages)

    @property
    def nack_count(self) -> int:
        """Number of messages nacked."""
        return len(self.nacked_messages)

    @property
    def response_count(self) -> int:
        """Number of responses sent."""
        return len(self.sent_responses)

    @property
    def status_count(self) -> int:
        """Number of status updates sent."""
        return len(self.sent_statuses)
