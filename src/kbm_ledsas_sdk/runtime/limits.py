"""The documented size limits of a service: one table.

Each row is a limit a service must stay within. In this release a
service that goes above one is told so by one WARNING per occurrence
(the data is still accepted, sent or stored); a future release refuses
it, except where a row says it will not (``refused_later`` False: a
streamed upload is stored however large). The table is the single source of the numbers: the warnings, the
tests and the reference documentation read it from here.

``limit_bytes`` is ``None`` for a row with no fixed limit (the row is
listed so the table names every path a large value can take).
"""

from __future__ import annotations

from dataclasses import dataclass

KIB = 1024
MIB = 1024 * KIB

# A reply's serialized result (the JSON body sent back to the caller).
INLINE_REPLY_MAX_BYTES = 256 * KIB
# One broker message, envelope and payload together (a command received).
MESSAGE_MAX_BYTES = 10 * MIB
# One blob stored with upload_bytes, upload_json, upload_text or
# upload_stream (a streamed upload is warned on, never refused).
UPLOAD_MAX_BYTES = 256 * MIB

# What the future-release warnings say after the numbers.
FUTURE_REFUSAL = "a future release will refuse it"


@dataclass(frozen=True)
class SizeLimit:
    """One row of the limits table."""

    name: str
    limit_bytes: int | None
    applies_to: str
    above_it: str
    # False: the WARNING promises no refusal (the value stays accepted).
    refused_later: bool = True
    # The limit's name in the WARNING text (default: ``name``).
    label: str | None = None


LIMITS: tuple[SizeLimit, ...] = (
    SizeLimit(
        name="reply",
        limit_bytes=INLINE_REPLY_MAX_BYTES,
        applies_to="the serialized result a handler returns, sent as the reply",
        above_it="store the result in blob storage and return its reference",
    ),
    SizeLimit(
        name="message",
        limit_bytes=MESSAGE_MAX_BYTES,
        applies_to="one command received, envelope and payload together",
        above_it="send a blob reference in the command instead of the data",
    ),
    SizeLimit(
        name="upload",
        limit_bytes=UPLOAD_MAX_BYTES,
        applies_to="one blob stored with upload_bytes, upload_json or upload_text",
        above_it="split the data across several blobs",
    ),
    SizeLimit(
        name="upload_stream",
        limit_bytes=UPLOAD_MAX_BYTES,
        applies_to="one blob stored with upload_stream",
        above_it="where you can, split the data across several blobs or keep "
        "each blob under 256 MiB",
        refused_later=False,
        label="upload",
    ),
    SizeLimit(
        name="download",
        limit_bytes=None,
        applies_to="download_bytes, download_json, download_text "
        "(the whole blob is held in memory)",
        above_it="read a large blob with download_stream",
    ),
)


def limit(name: str) -> SizeLimit:
    """The row called ``name`` (``KeyError`` for an unknown name)."""
    for row in LIMITS:
        if row.name == name:
            return row
    raise KeyError(name)


def over_limit_text(what: str, size: int, row: SizeLimit, verb: str = "is") -> str:
    """The warning text for ``what`` (e.g. "The reply") of ``size`` bytes
    above ``row``'s limit. Names sizes only, never the data."""
    assert row.limit_bytes is not None
    head = (
        f"{what} {verb} {size} bytes, above the documented {row.label or row.name} "
        f"limit of {row.limit_bytes} bytes ({_human(row.limit_bytes)})."
    )
    if not row.refused_later:
        return f"{head} It is still stored: {row.above_it}."
    return f"{head} It is accepted in this release, but {FUTURE_REFUSAL}: " f"{row.above_it}."


def _human(n: int) -> str:
    if n % MIB == 0:
        return f"{n // MIB} MiB"
    return f"{n // KIB} KiB"
