"""Tolerant decoding of AMQP short strings and table keys.

The AMQP frame decoder the client library uses (``pamqp``) decodes every
short string of a frame (a message's ``message_id``, ``correlation_id``,
``reply_to``, ``type`` ... properties, and the keys of its ``headers``
table) as strict UTF-8. A sender that puts bytes that are not UTF-8 in
one of them (``message_id=b"\\xff\\xfe"``) makes the decoder raise on the
frame, the client drops the connection, and the broker delivers the same
message again on the next connection: consumption stalls on that one
message for good.

:func:`install` replaces those two decoders with versions that, only when
strict UTF-8 fails, decode with ``surrogateescape`` (each byte that is not
UTF-8 becomes one lone surrogate, ``\\udcff``). The frame then decodes,
and the consumer dead-letters the message once, naming the property (see
:func:`undecodable_properties`). Valid UTF-8 decodes exactly as before.

The table and array decoders it installs also bound how deep tables and
arrays nest. ``pamqp`` decodes a nested table or array by calling itself
once per level, so a header nested a few hundred levels deep raised
``RecursionError`` at the frame reader: the same stall as above. The
installed decoders walk tables and arrays with a list of open containers
instead of the call stack (no stack frame per level). Levels: the table
being decoded (a message's ``headers``) is level 1, a table or array
inside it level 2, and so on.

- Up to :data:`MAX_HEADER_NESTING_DEPTH` (64) levels: decoded as before.
- Deeper, as long as the decoder used before could decode it: decoded
  whole, exactly as before; the consumer processes the message with one
  WARNING naming the header (see :func:`deep_headers`), and a future
  release dead-letters it.
- Deeper than the decoder used before could decode (see
  :func:`_frames_needed`): the table or array that goes past that point is
  skipped by its length prefix, without reading what it holds, and decodes
  to the marker :data:`NESTED_TOO_DEEP`. The frame decodes, and the
  consumer dead-letters the message once with one ERROR naming the header
  (see :func:`over_deep_headers`) instead of losing the connection to it
  over and over. No message that decoded before is refused.

The timestamp decoder it installs decodes a timestamp the standard library
cannot represent as a ``datetime`` (``0xffffffffffffffff``: year 584556019)
to the marker :data:`UNDECODABLE_TIMESTAMP` instead of raising ``ValueError``
out of the frame (the same stall again): in the ``timestamp`` property and
in a header table or array. A header field of a type AMQP does not define
decodes, with the rest of its table or array, to :data:`UNDECODABLE_VALUE`
(its size is unknown). And a ``delivery_mode`` property other than 0, 1 or
2 (a broker may relay one), or an ``expiration`` that is not a number, no
longer makes the client library fail to build the message (the delivery
then stayed unacknowledged): the value is dropped, and the message's
``cluster_id`` (a property AMQP 0-9-1 reserves, always empty) carries
:class:`UndecodableProperties` naming it. The consumer dead-letters such a
message once with one ERROR naming the property or header (see
:func:`undecodable_values`).

Works with pamqp 3.x and 4.x, which look the decoders up at call time in
``pamqp.decode.METHODS`` (frame fields) and ``pamqp.decode.TABLE_MAPPING``
(nested tables and arrays). Without pamqp installed, :func:`install` does
nothing.

The decoders are process-wide: the SDK installs them when a service's
transport starts (``DirectTransport.start``), not when the package is
imported, so importing ``kbm_ledsas_sdk`` leaves them as they are.
"""

from __future__ import annotations

import re
import struct
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

# The AMQP basic-class properties that are short strings.
SHORT_STRING_PROPERTIES = (
    "message_id",
    "correlation_id",
    "reply_to",
    "content_type",
    "content_encoding",
    "type",
    "user_id",
    "app_id",
    "expiration",
    "cluster_id",
)

# The documented nesting limit of a message's headers, in levels (the
# headers table is level 1). Real headers nest a few levels (the broker's
# ``x-death``: an array of tables holding arrays, level 4). 64 is far above
# that and far below the depth at which code that walks a decoded value by
# recursion fails (Python's default recursion limit is 1000 frames, and a
# recursive walker such as ``copy.deepcopy``, ``repr`` or ``json.dumps``
# spends one to three frames per level); it is also below the SDK's
# 256-level limit for JSON bodies. A deeper header that still decodes gets
# one WARNING (such messages were processed before); a future release
# dead-letters it.
MAX_HEADER_NESTING_DEPTH = 64

# The stack frames the decoder used before (pamqp's, with the SDK's
# tolerant table decoder in front of it) spent per level: a table three
# (the tolerant decoder, pamqp's ``field_table`` and ``embedded_value``),
# an array two (``field_array`` and ``embedded_value``); the outermost
# table two, an outermost array one. It raised RecursionError once the
# frames reached Python's recursion limit, before counting the frames
# already on the stack below the frame reader: a nesting that needs that
# many frames never decoded.
_TABLE_FRAMES = 3
_ARRAY_FRAMES = 2


class NestedTooDeep(str):
    """The decoded value of a table or array nested too deeply to decode
    (see :data:`NESTED_TOO_DEEP`)."""

    __slots__ = ()


# What a table or array too deep to decode decodes to. Recognised by its
# type (``isinstance(value, NestedTooDeep)``), never by its text, so a
# header value that happens to hold the same text is not taken for it.
NESTED_TOO_DEEP = NestedTooDeep("<not decoded: nested too deeply>")


class UndecodableValue(str):
    """The decoded value of a header table or array entry whose type the
    decoder does not know (see :data:`UNDECODABLE_VALUE`)."""

    __slots__ = ()


# What such an entry (and the rest of its table or array) decodes to.
UNDECODABLE_VALUE = UndecodableValue("<not decoded: unknown field type>")


class UndecodableTimestamp(datetime):
    """The decoded value of a timestamp the standard library cannot
    represent (see :data:`UNDECODABLE_TIMESTAMP`)."""

    __slots__ = ()


# What such a timestamp decodes to: a ``datetime`` (so the client library
# takes it as a timestamp), recognised by its type, never by its value.
UNDECODABLE_TIMESTAMP = UndecodableTimestamp(1970, 1, 1, tzinfo=UTC)


class UndecodableProperties(str):
    """The ``cluster_id`` of a message whose other properties could not be
    taken as they were sent: their names, separated by commas."""

    __slots__ = ()

    @property
    def names(self) -> list[str]:
        return [name for name in str(self).split(",") if name]


# The delivery modes the client library accepts (0 / absent: not persistent).
_DELIVERY_MODES = (0, 1, 2)

# At most this many names in one record (then "and N more"), each at most
# this many characters: the names come from the sender.
MAX_NAMES_LOGGED = 5
_MAX_NAME_CHARS = 128

_installed = False


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(c) <= 0xDFFF for c in text)


# Characters a sender-chosen name must not carry into a record as written:
# control characters (a line break would start a forged line in a text
# log), DEL, the control characters 0x80 to 0x9f, the characters a viewer
# shows as nothing or uses to reorder or join text (so that two different
# names cannot look alike): the soft hyphen (U+00AD), the Arabic letter
# mark (U+061C), the Mongolian vowel separator (U+180E), the zero-width and
# direction marks (U+200B to U+200F), the Unicode line / paragraph
# separators, the bidirectional embedding, override and isolate controls
# (U+202A to U+202E, U+2066 to U+2069), the word joiner and invisible
# operators (U+2060 to U+2065), the byte order mark, the interlinear
# annotation characters (U+FFF9 to U+FFFB), the tag characters (U+E0000 to
# U+E007F), lone surrogates, and the backslash itself (written twice, so
# that a sender's own text ``\\x0a`` cannot pass for an escaped line break).
_SHOWN_ESCAPED = re.compile(
    "[\\\\\x00-\x1f\x7f-\x9f\xad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff"
    "\ufff9-\ufffb\ud800-\udfff\U000e0000-\U000e007f]"
)


def _escaped(match: re.Match[str]) -> str:
    char = match.group()
    if char == "\\":
        return "\\\\"
    code = ord(char)
    if 0xDC80 <= code <= 0xDCFF:
        # A byte that was not UTF-8, kept by the tolerant decode.
        return f"\\x{code - 0xDC00:02x}"
    if code < 0x100:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}"


def shown(text: str) -> str:
    """``text`` as it can be logged, in one pass (nothing is escaped twice):
    each byte a tolerant decode kept as a lone surrogate is written as a
    ``\\xNN`` escape, each character listed above as ``\\xNN`` /
    ``\\uNNNN`` / ``\\UNNNNNNNN``, and a backslash as two backslashes."""
    return _SHOWN_ESCAPED.sub(_escaped, text)


def named(names: list[str]) -> tuple[str, list[str]]:
    """The names for a record: the text (at most :data:`MAX_NAMES_LOGGED`
    names, then ``and N more``) and the list for its field (those names);
    a name longer than 128 characters is cut, ending in ``...``."""
    kept = [
        name if len(name) <= _MAX_NAME_CHARS else name[: _MAX_NAME_CHARS - 3] + "..."
        for name in names[:MAX_NAMES_LOGGED]
    ]
    text = ", ".join(kept)
    if len(names) > MAX_NAMES_LOGGED:
        text += f" and {len(names) - MAX_NAMES_LOGGED} more"
    return text, kept


def undecodable_properties(message: Any) -> list[str]:
    """The names of the short-string properties of ``message`` (and
    ``headers[<key>]`` for the keys of its headers table) whose bytes were
    not UTF-8 (the tolerant decode kept them as lone surrogates); empty for
    an ordinary message. A key of a table inside a header's value is not
    checked: it is kept as decoded and the message is processed, as in
    earlier releases (which decoded such a key the same way)."""
    found = []
    for name in SHORT_STRING_PROPERTIES:
        value = getattr(message, name, None)
        if isinstance(value, str) and _has_lone_surrogate(value):
            found.append(name)
    headers = getattr(message, "headers", None)
    if isinstance(headers, dict):
        for key in headers:
            if isinstance(key, str) and _has_lone_surrogate(key):
                found.append(_header_name(key))
    return found


def _header_name(key: Any) -> str:
    return f"headers[{shown(key) if isinstance(key, str) else repr(key)}]"


def over_deep_headers(message: Any) -> list[str]:
    """``headers[<key>]`` for each header of ``message`` whose value holds a
    table or array nested too deeply to decode (decoded as
    :data:`NESTED_TOO_DEEP`); empty for an ordinary message. The key is
    written as :func:`shown` writes it; no value is returned."""
    headers = getattr(message, "headers", None)
    if not isinstance(headers, dict):
        return []
    found = []
    for key, value in headers.items():
        # The decoder bounds the depth, so this walk is bounded too; it
        # keeps its own list rather than recursing all the same.
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, NestedTooDeep):
                found.append(_header_name(key))
                break
            if isinstance(item, dict):
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
    return found


def deep_headers(message: Any, limit: int = MAX_HEADER_NESTING_DEPTH) -> list[str]:
    """``headers[<key>]`` for each header of ``message`` that nests tables
    or arrays more than ``limit`` levels deep (the headers table is level
    1, so a header whose value is a table is level 2); empty for an
    ordinary message. Walked with a list, not by recursion. The key is
    written as :func:`shown` writes it; no value is returned."""
    headers = getattr(message, "headers", None)
    if not isinstance(headers, dict):
        return []
    found = []
    for key, value in headers.items():
        pending = [(value, 2)]
        while pending:
            item, level = pending.pop()
            if not isinstance(item, (dict, list)):
                continue
            if level > limit:
                found.append(_header_name(key))
                break
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, level + 1) for child in children)
    return found


def undecodable_values(message: Any) -> list[str]:
    """The properties (``property timestamp``, ``property delivery_mode``,
    ``property expiration``) and headers (``header headers[<key>]``: a
    timestamp out of range, or a field type the decoder does not know) of
    ``message`` whose values could not be decoded as sent (see the module
    docstring); empty for an ordinary message. No value is returned."""
    found = []
    if isinstance(getattr(message, "timestamp", None), UndecodableTimestamp):
        found.append("property timestamp")
    carrier = getattr(message, "cluster_id", None)
    if isinstance(carrier, UndecodableProperties):
        found.extend(f"property {name}" for name in carrier.names)
    headers = getattr(message, "headers", None)
    if isinstance(headers, dict):
        for key, value in headers.items():
            pending = [value]
            while pending:
                item = pending.pop()
                if isinstance(item, (UndecodableTimestamp, UndecodableValue)):
                    found.append(f"header {_header_name(key)}")
                    break
                if isinstance(item, dict):
                    pending.extend(item.values())
                elif isinstance(item, list):
                    pending.extend(item)
    return found


def _tolerant_short_str(
    original: Callable[[bytes], tuple[int, str]],
) -> Callable[[bytes], tuple[int, str]]:
    def short_str(value: bytes) -> tuple[int, str]:
        try:
            return original(value)
        except UnicodeDecodeError:
            length = value[0]
            return length + 1, bytes(value[1 : length + 1]).decode("utf-8", "surrogateescape")

    short_str.__wrapped__ = original  # type: ignore[attr-defined]
    return short_str


def _tolerant_timestamp(
    original: Callable[[bytes], tuple[int, Any]],
) -> Callable[[bytes], tuple[int, Any]]:
    def timestamp(value: bytes) -> tuple[int, Any]:
        if len(value) < 8:
            return original(value)  # too short: raises as before
        try:
            return original(value)
        except (ValueError, OverflowError, OSError):
            # Eight bytes the standard library cannot represent as a time.
            return 8, UNDECODABLE_TIMESTAMP

    timestamp.__wrapped__ = original  # type: ignore[attr-defined]
    return timestamp


def carrier_survives() -> bool | None:
    """Whether the installed client library keeps a message's
    ``cluster_id`` as the decoder left it (the :class:`UndecodableProperties`
    carrier of a dropped ``delivery_mode`` / ``expiration``): True or
    False; None when it cannot be checked (no client library, or another
    layout)."""
    try:
        from aio_pika.message import IncomingMessage
        from aiormq.abc import DeliveredMessage
        from pamqp import commands, header
    except ImportError:
        return None
    try:
        properties = commands.Basic.Properties()
        properties.cluster_id = UndecodableProperties("delivery_mode")
        deliver = commands.Basic.Deliver(
            consumer_tag="check", delivery_tag=1, redelivered=False, exchange="", routing_key=""
        )
        no_channel: Any = None  # the message is only built, never settled
        delivered = DeliveredMessage(
            delivery=deliver,
            header=header.ContentHeader(0, 0, properties),
            body=b"",
            channel=no_channel,
        )
        message = IncomingMessage(delivered, no_ack=True)
    except Exception:  # noqa: BLE001 - another layout: cannot be checked
        return None
    return isinstance(getattr(message, "cluster_id", None), UndecodableProperties)


def _is_number(text: Any) -> bool:
    try:
        float(text)
    except (TypeError, ValueError):
        return False
    return True


def _checked_properties(original: Callable[..., Any]) -> Callable[..., None]:
    def unmarshal(self: Any, flags: int, data: bytes) -> None:
        original(self, flags, data)
        problems = []
        mode = getattr(self, "delivery_mode", None)
        if mode is not None and mode not in _DELIVERY_MODES:
            # The client library builds the message with DeliveryMode(mode)
            # and fails on any other value.
            self.delivery_mode = None
            problems.append("delivery_mode")
        expiration = getattr(self, "expiration", None)
        if expiration is not None and not _is_number(expiration):
            # The client library reads it with float() (RabbitMQ refuses a
            # publish whose expiration is not a whole number: defence in
            # depth).
            self.expiration = None
            problems.append("expiration")
        if problems:
            self.cluster_id = UndecodableProperties(",".join(problems))

    unmarshal.__wrapped__ = original  # type: ignore[attr-defined]
    return unmarshal


_U32 = struct.Struct(">I")
_OCTET = struct.Struct("B")

# The number of bytes each scalar field type of a table or array takes
# (pamqp's ``TABLE_MAPPING`` codes). The value's own decoder is given
# exactly those bytes (``S`` and ``x``: the 4-byte length and what it
# counts), which are the bytes it reads; any other code gets the rest of
# the frame, as ``pamqp`` gives it.
_FIXED_SIZE = {
    b"t": 1,
    b"b": 1,
    b"B": 1,
    b"s": 2,
    b"u": 2,
    b"I": 4,
    b"i": 4,
    b"f": 4,
    b"l": 8,
    b"L": 8,
    b"d": 8,
    b"T": 8,
    b"D": 5,
    b"V": 0,
    b"\x00": 0,
}
_LENGTH_PREFIXED = (b"S", b"x")
_TABLE = b"F"
_ARRAY = b"A"


def _table_key(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "surrogateescape")


def _frames_needed(parent: int, kind: bytes) -> int:
    """The stack frames the decoder used before needed for a table
    (``kind`` ``b"F"``) or array (``b"A"``) inside a container that needed
    ``parent`` (see ``_TABLE_FRAMES``)."""
    return parent + (_TABLE_FRAMES if kind == _TABLE else _ARRAY_FRAMES)


def _decode_nested(
    value: bytes,
    kind: bytes,
    mapping: dict[bytes, Callable[..., tuple[int, Any]]],
    own: dict[bytes, Callable[..., tuple[int, Any]]],
) -> tuple[int, Any]:
    """:func:`_decode_walk`, raising ``ValueError`` for data too short to
    unpack (as for every other malformed table or array)."""
    try:
        return _decode_walk(value, kind, mapping, own)
    except struct.error as err:
        raise ValueError("Could not unpack data") from err


def _decode_walk(
    value: bytes,
    kind: bytes,
    mapping: dict[bytes, Callable[..., tuple[int, Any]]],
    own: dict[bytes, Callable[..., tuple[int, Any]]],
) -> tuple[int, Any]:
    """Decode the table (``kind`` ``b"F"``) or array (``b"A"``) at the
    start of ``value`` as ``pamqp``'s ``field_table`` / ``field_array``
    do, without recursion; a table or array nested more deeply than the
    decoder used before could decode decodes to :data:`NESTED_TOO_DEEP`
    (see the module docstring). ``own`` maps ``b"F"`` and ``b"A"`` to the
    decoders :func:`install` put in ``mapping``: a nested table or array
    is opened in place only while ``mapping`` still holds them (else the
    decoder ``mapping`` holds decodes it, as in ``pamqp``).

    Returns what ``pamqp`` returns: a table consumes the 4 bytes of its
    length plus that length, an array the bytes its values took.
    """
    # Read once per decode, so a service that raised its recursion limit
    # (and so decoded deeper before) keeps decoding as deep.
    ceiling = sys.getrecursionlimit()
    (length,) = _U32.unpack(value[0:4])
    # One entry per open container: [is_table, end, data, key of the open
    # child (tables), frames the decoder used before needed for it]. The
    # innermost is last.
    stack: list[list[Any]] = [
        [
            kind == _TABLE,
            4 + length,
            {} if kind == _TABLE else [],
            None,
            _TABLE_FRAMES - 1 if kind == _TABLE else _ARRAY_FRAMES - 1,
        ]
    ]
    pos = 4
    while True:
        frame = stack[-1]
        is_table, end, data = frame[0], frame[1], frame[2]
        if pos >= end:
            stack.pop()
            if is_table:
                pos = end
            if not stack:
                return pos, data
            parent = stack[-1]
            if parent[0]:
                parent[2][parent[3]] = data
            else:
                parent[2].append(data)
            continue
        key: str | None = None
        if is_table:
            (key_length,) = _OCTET.unpack_from(value, pos)
            pos += 1
            key = _table_key(bytes(value[pos : pos + key_length]))
            pos += key_length
        code = bytes(value[pos : pos + 1])
        if not code:
            # The container claims more bytes than the frame holds.
            raise ValueError("Could not unpack data")
        pos += 1
        decoder = mapping.get(code)
        item: Any
        if decoder is None:
            # A type code AMQP does not define (RabbitMQ refuses such a
            # publish, so this is defence in depth): its size is unknown,
            # so the rest of this table or array cannot be read. It decodes
            # to the marker and the decoding goes on after the container.
            if end > len(value):
                raise ValueError(f"Unknown type: {code!r}")
            pos = end
            item = UNDECODABLE_VALUE
            if is_table:
                data[key] = item
            else:
                data.append(item)
            continue
        if (code == _TABLE or code == _ARRAY) and decoder is own.get(code):
            frames = _frames_needed(frame[4], code)
            if frames >= ceiling:
                # Too deep for the decoder used before: skipped by its
                # length prefix.
                (child_length,) = _U32.unpack(value[pos : pos + 4])
                pos += 4 + child_length
                if pos > len(value):
                    # It claims more bytes than the frame holds.
                    raise ValueError("Could not unpack data")
                item = NESTED_TOO_DEEP
            else:
                (child_length,) = _U32.unpack(value[pos : pos + 4])
                frame[3] = key
                stack.append(
                    [
                        code == _TABLE,
                        pos + 4 + child_length,
                        {} if code == _TABLE else [],
                        None,
                        frames,
                    ]
                )
                pos += 4
                continue
        else:
            size = _FIXED_SIZE.get(code)
            if size is None and code in _LENGTH_PREFIXED and pos + 4 <= len(value):
                size = 4 + _U32.unpack_from(value, pos)[0]
            chunk = value[pos : pos + size] if size is not None else value[pos:]
            consumed, item = decoder(chunk)
            pos += consumed
        if is_table:
            data[key] = item
        else:
            data.append(item)


def _bounded_decoders(
    decode: Any,
    original_table: Callable[[bytes], tuple[int, Any]],
    original_array: Callable[[bytes], tuple[int, Any]] | None,
) -> tuple[Callable[[bytes], tuple[int, Any]], Callable[[bytes], tuple[int, Any]]]:
    """The table and array decoders :func:`install` puts in place of
    ``pamqp``'s: iterative, bounded in depth, and tolerant of table keys
    that are not UTF-8 (see the module docstring)."""
    own: dict[bytes, Callable[..., tuple[int, Any]]] = {}

    def field_table(value: bytes) -> tuple[int, Any]:
        return _decode_nested(value, _TABLE, decode.TABLE_MAPPING, own)

    def field_array(value: bytes) -> tuple[int, Any]:
        return _decode_nested(value, _ARRAY, decode.TABLE_MAPPING, own)

    field_table.__wrapped__ = original_table  # type: ignore[attr-defined]
    if original_array is not None:
        field_array.__wrapped__ = original_array  # type: ignore[attr-defined]
    own[_TABLE] = field_table
    own[_ARRAY] = field_array
    return field_table, field_array


def install() -> bool:
    """Install the tolerant, depth-bounded decoders and the property check
    (once per process).
    Returns True when they are installed (now or before); False, with
    nothing installed, without pamqp or with a pamqp of another layout (its
    basic-property decoder included: a partial install would leave such a
    message unsettled instead of dead-lettered)."""
    global _installed
    if _installed:
        return True
    try:
        from pamqp import decode
    except ImportError:
        return False
    methods = getattr(decode, "METHODS", None)
    mapping = getattr(decode, "TABLE_MAPPING", None)
    if not isinstance(methods, dict) or not isinstance(mapping, dict):
        return False
    original_short = methods.get("shortstr", getattr(decode, "short_str", None))
    original_table = methods.get("table", getattr(decode, "field_table", None))
    original_array = methods.get("array", getattr(decode, "field_array", None))
    original_timestamp = methods.get("timestamp", getattr(decode, "timestamp", None))
    if (
        original_short is None
        or original_table is None
        or original_array is None
        or original_timestamp is None
    ):
        return False
    properties = _basic_properties()
    if properties is None:
        return False
    short_str = _tolerant_short_str(original_short)
    field_table, field_array = _bounded_decoders(decode, original_table, original_array)
    timestamp = _tolerant_timestamp(original_timestamp)
    methods["shortstr"] = short_str
    methods["table"] = field_table
    methods["array"] = field_array
    methods["timestamp"] = timestamp
    for key, function in list(mapping.items()):
        if function is original_table:
            mapping[key] = field_table
        elif function is original_array:
            mapping[key] = field_array
        elif function is original_timestamp:
            mapping[key] = timestamp
    decode.short_str = short_str
    decode.field_table = field_table
    decode.field_array = field_array  # type: ignore[assignment]
    decode.timestamp = timestamp  # type: ignore[assignment]
    properties.unmarshal = _checked_properties(properties.unmarshal)
    _installed = True
    return True


def _basic_properties() -> Any:
    """``pamqp``'s basic-class properties, whose decoder :func:`install`
    checks (see ``_checked_properties``); None when the installed pamqp has
    another layout."""
    try:
        from pamqp import commands
    except ImportError:  # pragma: no cover - pamqp present (install checked)
        return None
    properties = getattr(getattr(commands, "Basic", None), "Properties", None)
    if properties is None or not callable(getattr(properties, "unmarshal", None)):
        return None
    return properties
