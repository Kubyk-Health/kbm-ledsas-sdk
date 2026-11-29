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
from collections.abc import AsyncIterable, AsyncIterator, Callable

from ..blob.operations import (
    BlobOperations,
    BytesLike,
    JSONUploadValue,
    JSONValue,
    _check_progress_callback,
    _check_upload_json_root,
    _checked_json_root,
    _ensure_blob_ref,
)
from ..models.blob import BlobRef
from ..models.messages import Command, Response, Status
from .base import Transport


class MockBlobOperations(BlobOperations):
    """
    Mock blob operations for testing.

    Stores uploaded blobs in memory and allows pre-populating blobs for download tests.
    An uploaded blob is stored under one key of ``blobs``: its versioned URI
    (the one the upload returns). A download by the plain
    ``azblob://<container>/<path>`` URI returns the latest version uploaded
    to that path, as with the real storage.
    """

    def __init__(self):
        """Initialize mock blob storage."""
        # uri -> data: each upload under its versioned URI; add_blob() under
        # the URI it is given.
        self.blobs: dict[str, bytes] = {}
        self.upload_count = 0
        self.download_count = 0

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
        """Upload bytes to mock storage."""
        self.upload_count += 1
        if path is None:
            path = f"mock-{self.upload_count}.bin"

        uri = f"azblob://{container}/{path}?versionId=mock-{self.upload_count}"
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
        return BlobRef(uri=uri)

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
        return await self.upload_bytes(container, data, path, overwrite=overwrite)

    async def upload_text(
        self,
        container: str,
        text: str,
        path: str | None = None,
        overwrite: bool = False,
    ) -> BlobRef:
        """Upload UTF-8 text to mock storage."""
        data = text.encode("utf-8")
        return await self.upload_bytes(container, data, path, overwrite=overwrite)

    async def download_text(self, blob_ref: str | BlobRef) -> str:
        """Download and decode UTF-8 text from mock storage."""
        data = await self.download_bytes(blob_ref)
        return data.decode("utf-8")

    async def upload_stream(
        self,
        container: str,
        stream: AsyncIterable[BytesLike],
        path: str | None = None,
        progress_callback=None,
        overwrite: bool = False,
    ) -> BlobRef:
        """Upload from async stream to mock storage. A ``progress_callback``
        that is neither None nor callable is ignored with one WARNING per
        process, before the stream is read, as by the real blob operations."""
        progress_callback = _check_progress_callback(
            progress_callback, "upload_stream", "MockBlobOperations"
        )
        chunks = []
        async for chunk in stream:
            chunks.append(chunk)
        data = b"".join(chunks)
        return await self.upload_bytes(container, data, path, overwrite=overwrite)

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
        self.started = False
        self.stopped = False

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
        self.blob_ops = MockBlobOperations()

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
