"""
Structured logging for LEDSAS SDK.

Provides JSON-formatted logging (default) and human-readable text logging,
with W3C trace context integration.
"""

import bisect
import json
import logging
import math
import re
import sys
import weakref
from collections.abc import MutableMapping
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote as _url_quote
from urllib.parse import quote_plus as _url_quote_plus
from urllib.parse import unquote as _url_unquote

# The datefmt older releases passed for the JSON ``timestamp`` (local time,
# whole seconds, no offset). Treated like "no datefmt": the timestamp is
# then UTC ISO 8601 with milliseconds.
_LEGACY_JSON_DATEFMT = "%Y-%m-%dT%H:%M:%S"


def _safe_repr(value: Any) -> str:
    """``repr(value)``, or ``<TypeName (repr failed)>`` when the value's
    own ``__repr__`` raises: a log record is never lost to a broken
    ``__repr__`` (an ORM object detached from its session, say)."""
    try:
        return repr(value)
    except Exception:
        try:
            name = type(value).__name__
        except Exception:  # pragma: no cover - a broken class object
            name = "object"
        return f"<{name} (repr failed)>"


def _safe_str(value: Any) -> str:
    """``str(value)``, falling back to ``_safe_repr`` when it raises."""
    try:
        return str(value)
    except Exception:
        return _safe_repr(value)


def utc_timestamp(created: float) -> str:
    """``created`` (seconds since the epoch) as UTC ISO 8601 with
    milliseconds and a ``Z`` suffix, e.g. ``2026-10-14T05:43:15.123Z``."""
    stamp = datetime.fromtimestamp(created, UTC)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# The service name the SDK's own records carry (set by setup_logging), for
# the formatters json_log_formatter() returns.
_process_service_name: str | None = None


class JSONFormatter(logging.Formatter):
    """
    JSON formatter for structured logging.

    Emits one JSON object per record with:
    - ``timestamp`` / ``level`` / ``logger`` / ``message`` (always)
    - ``exception`` (when ``exc_info`` is set)
    - every ``extra={...}`` key the caller attached (dynamic; not a
      hardcoded whitelist — caller fields go straight through so
      structured context like ``correlation_id``, ``trace_id``,
      ``exchange``, ``routing_key``, business identifiers, etc. all
      end up in the output without the formatter needing to know
      about them in advance).

    Non-JSON-serialisable values fall back to ``repr()`` so a stray
    object never breaks logging: every record is one valid JSON line
    (RFC 8259). NaN and Infinity become the strings ``"NaN"``,
    ``"Infinity"`` and ``"-Infinity"``; a field that still cannot be
    written (a dict with tuple keys, a container that contains itself) is
    written as its ``repr()``, and a value whose own ``__repr__`` raises
    as ``"<TypeName (repr failed)>"``. A message whose ``%`` arguments
    cannot be formatted is written as its template.

    The broker URL and the storage connection string of the configuration
    (``config.rabbitmq_url`` / ``config.blob_conn_string``, also inside
    ``dict(config)`` or ``vars(config)``) are written ``**redacted**``
    wherever a record carries them (a field, an item of a field, a message
    argument), and the secrets the SDK is configured with (the broker
    password, the storage account key) are written ``***`` in every text
    of the record.

    ``timestamp`` is UTC ISO 8601 with milliseconds and a ``Z`` suffix
    (``2026-10-14T05:43:15.123Z``), so records from hosts in different
    time zones line up and records within the same second keep their
    order. A formatter built with an explicit ``datefmt`` uses that
    format instead (local time, as ``logging.Formatter`` does).
    """

    # Attributes the stdlib already sets on every LogRecord. Anything
    # NOT in this set was added by the caller via ``extra={...}`` and
    # should appear in the output.
    _STANDARD_RECORD_ATTRS = frozenset(
        {
            "name",
            "msg",
            "args",
            "levelname",
            "levelno",
            "pathname",
            "filename",
            "module",
            "exc_info",
            "exc_text",
            "stack_info",
            "lineno",
            "funcName",
            "created",
            "msecs",
            "relativeCreated",
            "thread",
            "threadName",
            "processName",
            "process",
            "message",
            "asctime",
            "taskName",
        }
    )

    # Set on the formatter json_log_formatter() returns (the application's
    # own handlers): records without a service_name get this process's.
    _stamp_service_name = False

    def format(self, record: logging.LogRecord) -> str:
        if self.datefmt in (None, _LEGACY_JSON_DATEFMT):
            timestamp = utc_timestamp(record.created)
        else:
            timestamp = self.formatTime(record, self.datefmt)
        log_data: dict[str, Any] = {
            "timestamp": timestamp,
            "level": record.levelname,
            "logger": record.name,
            "message": _record_message(record),
        }

        # Surface every caller-supplied extra= field.
        for key, value in record.__dict__.items():
            if key in self._STANDARD_RECORD_ATTRS:
                continue
            if key in log_data:
                # Don't let an extra= key overwrite our own canonical keys.
                continue
            # A credential-bearing setting is written "**redacted**" and a
            # configured secret "***" (see _for_output).
            log_data[key] = _for_output(value)

        if self._stamp_service_name and "service_name" not in log_data:
            # A record of another library (the broker client's connection
            # WARNINGs) carries no service name: the one this process
            # runs as is added, so a filter on it keeps the record.
            if _process_service_name is not None:
                log_data["service_name"] = _process_service_name

        if record.exc_info:
            # A traceback already rendered for the record (exc_text: the
            # masked one of a handler failure, see SecretMaskFilter) is used
            # as it is.
            log_data["exception"] = mask_configured_secrets(
                record.exc_text or self.formatException(record.exc_info)
            )

        try:
            line = json.dumps(log_data, default=_safe_repr, allow_nan=False)
        except Exception:
            # A field has no JSON form (NaN / Infinity, tuple keys, a
            # container that contains itself, a value that raises while
            # it is written): rewrite only the fields that fail, so the
            # record is still one valid JSON line.
            log_data = {key: _json_safe_field(value) for key, value in log_data.items()}
            line = json.dumps(log_data, default=_safe_repr, allow_nan=False)
        if "\\ud" in line:
            # A lone surrogate (a "\ud800" escape a JSON request can carry,
            # quoted into a message or a field) would be written as an
            # escape that strict JSON readers refuse and that has no UTF-8
            # form. Python text holds a character outside the BMP as one
            # code point, so every surrogate here is lone: each becomes
            # U+FFFD, as in error replies. "\ud" also starts the escapes of
            # characters outside the BMP, which pass through unchanged.
            line = json.dumps(
                _without_surrogates(log_data),
                default=lambda value: _without_surrogates(_safe_repr(value)),
                allow_nan=False,
            )
        return line


# A UTF-16 surrogate code point: in Python text always a lone one.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _without_surrogates(value: Any, depth: int = 0) -> Any:
    """``value`` with every lone surrogate in its text (strings, dict keys,
    list and tuple items, at any depth up to 100) replaced by U+FFFD."""
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if depth > 100:
        return value
    if isinstance(value, dict):
        return {
            _without_surrogates(k, depth + 1): _without_surrogates(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_without_surrogates(v, depth + 1) for v in value]
    return value


def _record_message(record: logging.LogRecord) -> str:
    """The record's message as the formatters write it (see
    :func:`_for_output`: a credential-bearing setting is written
    ``**redacted**``, a configured secret ``***``); its template when the
    ``%`` arguments cannot be formatted (a wrong placeholder, an argument
    whose ``__str__`` raises), as the text format does. The record itself
    is not changed (another handler writes it as it is)."""
    try:
        redacted_type = _redacted_str_type()
        if redacted_type is not None and isinstance(record.msg, redacted_type):
            # logger.info(config.rabbitmq_url): the setting is the message.
            return _REDACTED_TEXT
        args = record.args
        if args:
            redacted_args = _for_output(args)
            # (an argument that contains itself makes the whole args its
            # repr(): the message is then formatted as usual, masked)
            if redacted_args is not args and type(redacted_args) is type(args):
                msg = str(record.msg)
                return mask_configured_secrets(msg % redacted_args)
        return mask_configured_secrets(record.getMessage())
    except Exception:
        return mask_configured_secrets(_safe_str(record.msg))


# Written in place of a credential-bearing setting (the broker URL or the
# storage connection string of the configuration) by the SDK's formatters.
_REDACTED_TEXT = "**redacted**"
# runtime.security.RedactedStr, looked up when first needed (that module
# imports this one).
_redacted_str_class: "type | None" = None


def _redacted_str_type() -> "type | None":
    global _redacted_str_class
    if _redacted_str_class is None:
        try:
            from ..runtime.security import RedactedStr
        except Exception:  # pragma: no cover - not importable yet: nothing to redact
            return None
        _redacted_str_class = RedactedStr
    return _redacted_str_class


def _for_output(
    value: Any,
    depth: int = 0,
    budget: "_MaskBudget | None" = None,
    active: "set[int] | None" = None,
) -> Any:
    """``value`` as the SDK's formatters write it: a credential-bearing
    setting of the configuration (a ``RedactedStr``: the broker URL, the
    storage connection string, as ``dict(config)`` or ``vars(config)`` give
    them) becomes ``**redacted**`` and every other text has the secrets the
    SDK is configured with masked (see :func:`mask_configured_secrets`):
    a string itself, the keys and items of dicts, lists, tuples and sets
    (as a copy; the caller's object is never changed), and the text any
    other value is written as (its ``repr()``, which the formatters write in
    its place: an exception, ``bytes``, a mapping that is not a dict,
    another object) when that text holds a configured secret. The value
    itself when nothing changes. A field holding a container that contains
    itself is written as its ``repr()``, as the formatters write such a field
    (it has no JSON form), with the configured secrets masked. A part deeper
    than ``_MASK_MAX_DEPTH`` levels becomes a placeholder, and once
    ``_MASK_MAX_ITEMS`` items in all are walked the walk stops: the rest of
    each open container becomes ONE placeholder (fails closed, as the record
    masking does, and the output stays bounded by the input)."""
    if budget is None:
        try:
            return _for_output(value, depth, _MaskBudget(), active)
        except _ContainsItself:
            return mask_configured_secrets(_safe_repr(value))
    if active is None:
        active = set()
    budget.left -= 1
    if budget.left < 0 or depth > _MASK_MAX_DEPTH:
        return _WITHHELD_NESTED
    if isinstance(value, str):
        redacted_type = _redacted_str_type()
        if redacted_type is not None and isinstance(value, redacted_type):
            return _REDACTED_TEXT
        masked = mask_configured_secrets(value)
        return value if masked == value else masked
    if isinstance(value, (int, float, bool, type(None))):
        return value
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        if id(value) in active:
            # The field is written as its (masked) repr(): see the top call.
            raise _ContainsItself
        active.add(id(value))
        try:
            return _container_for_output(value, depth, budget, active)
        finally:
            active.discard(id(value))
    # Another value (bytes, an exception, a mapping that is not a dict, any
    # object): the formatters write its repr(); mask that when it holds a
    # configured secret (only looked at when the SDK has one registered).
    if not _REGISTERED_SECRETS:
        return value
    text = _safe_repr(value)
    masked = mask_configured_secrets(text)
    return value if masked == text else masked


class _ContainsItself(Exception):
    """A container inside a field contains itself (see :func:`_for_output`)."""


def _container_for_output(value: Any, depth: int, budget: "_MaskBudget", active: "set[int]") -> Any:
    """The dict / list / tuple / set part of :func:`_for_output`."""
    if isinstance(value, dict):
        out = {}
        changed = False
        for key, item in list(value.items()):
            if budget.left <= 0:
                # The budget is spent: one placeholder for the rest.
                out[_WITHHELD_NESTED] = _WITHHELD_NESTED
                changed = True
                break
            new_key = _for_output(key, depth + 1, budget, active)
            new_item = _for_output(item, depth + 1, budget, active)
            changed = changed or new_key is not key or new_item is not item
            out[new_key] = new_item
        return out if changed else value
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        new_items = _walk_items(
            items, lambda item: _for_output(item, depth + 1, budget, active), budget
        )
        if len(new_items) == len(items) and all(
            new is old for new, old in zip(new_items, items, strict=True)
        ):
            return value
        if isinstance(value, frozenset):
            return frozenset(new_items)
        if isinstance(value, set):
            return set(new_items)
        if isinstance(value, tuple):
            return tuple(new_items)
        return new_items
    return value


def _non_finite_as_text(value: Any, depth: int = 0) -> Any:
    """``value`` with NaN / Infinity floats (at any depth) as the strings
    ``"NaN"``, ``"Infinity"``, ``"-Infinity"``."""
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if value != value else ("Infinity" if value > 0 else "-Infinity")
    if depth > 100:
        return value
    if isinstance(value, dict):
        return {k: _non_finite_as_text(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_non_finite_as_text(v, depth + 1) for v in value]
    return value


def _json_safe_field(value: Any) -> Any:
    """One log field in a form ``json.dumps(..., allow_nan=False)``
    accepts: unchanged when it can be written, NaN / Infinity as text,
    otherwise its ``repr()``."""
    try:
        json.dumps(value, default=_safe_repr, allow_nan=False)
        return value
    except Exception:
        pass
    try:
        converted = _non_finite_as_text(value)
        json.dumps(converted, default=_safe_repr, allow_nan=False)
        return converted
    except Exception:
        pass
    return _safe_repr(value)


# The datefmt older releases passed for the text format (local time, whole
# seconds, no zone). Treated like "no datefmt": the timestamp is then UTC
# ISO 8601 with milliseconds, as in the JSON format.
_LEGACY_TEXT_DATEFMT = "%Y-%m-%d %H:%M:%S"

# Unicode format characters (category Cf, as of Unicode 15.1): bidirectional
# overrides and isolates (U+202A-U+202E, U+2066-U+2069), zero-width
# characters (U+200B-U+200F), the byte order mark, ... They are invisible,
# and a bidirectional override makes a terminal show the rest of the line in
# another order, so a value could disguise what a record says. The same set
# BlobRef refuses in a blob name.
_FORMAT_CHARS = (
    "\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2\u180e"
    "\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb"
    "\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3"
    "\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f"
)
# C0 control characters, DEL and the C1 range (\x9b is a one-byte terminal
# escape introducer), the Unicode line and paragraph separators and the
# format characters above.
_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029" + _FORMAT_CHARS + "]")
# The same, except the newline (kept between the lines of a traceback).
_CONTROL_CHARS_BUT_NEWLINE = re.compile(
    "[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029" + _FORMAT_CHARS + "]"
)
# Plain values that need no quotes in a key=value pair.
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.:/@+-]+")  # used with fullmatch


def _escape_control(match: "re.Match[str]") -> str:
    ch = match.group(0)
    named = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
    if ch in named:
        return named[ch]
    code = ord(ch)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def _escape_text(text: str) -> str:
    """``text`` with control characters written as escapes (``\\x1b``,
    ``\\n``), so a value can neither drive the terminal nor start a new,
    forged log line."""
    return _CONTROL_CHARS.sub(_escape_control, text)


def _format_value(value: Any) -> str:
    """One key=value value: plain tokens as they are, anything else quoted
    as a JSON string (which escapes quotes and control characters)."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, default=_safe_repr)
        except Exception:
            text = _safe_repr(value)
    if _PLAIN_VALUE.fullmatch(text):
        return text
    return json.dumps(text)


class TextFormatter(logging.Formatter):
    """
    Human-readable text formatter for development.

    One line per record: ``<UTC timestamp> <LEVEL> <logger>: <message>``,
    followed by ``[corr=...]`` / ``[trace=...]`` and every other
    ``extra={...}`` field as ``key=value`` (the same fields the JSON format
    carries, e.g. ``error_message``, ``error_class``, ``amqp_message_id``,
    ``body_bytes``). The timestamp is UTC ISO 8601 with milliseconds and a
    ``Z`` suffix, as in the JSON format. Control characters in the message,
    the field values and an exception's text are escaped, so no value can
    move the cursor, recolor the terminal or forge a line; a traceback
    follows the line, each of its lines indented by ``  | ``. The level
    name is colored when stderr is a terminal. The connection settings and
    the configured secrets are written as in the JSON format
    (``**redacted**`` / ``***``).
    """

    # ANSI color codes
    COLORS = {
        "DEBUG": "\033[36m",  # Cyan
        "INFO": "\033[32m",  # Green
        "WARNING": "\033[33m",  # Yellow
        "ERROR": "\033[31m",  # Red
        "CRITICAL": "\033[35m",  # Magenta
        "RESET": "\033[0m",
    }

    # Extras rendered in their own bracket (correlation_id, trace_id).
    # service_name is a key=value pair like every other field, as in the
    # JSON format.
    _NOT_AS_PAIRS = frozenset({"correlation_id", "trace_id"})

    def format(self, record: logging.LogRecord) -> str:
        """Format log record as one escaped line (plus any traceback)."""
        if self.datefmt in (None, _LEGACY_TEXT_DATEFMT):
            timestamp = utc_timestamp(record.created)
        else:
            timestamp = self.formatTime(record, self.datefmt)

        levelname = record.levelname
        if sys.stderr.isatty():
            color = self.COLORS.get(levelname, "")
            reset = self.COLORS["RESET"]
            shown_level = f"{color}{levelname:8s}{reset}"
        else:
            shown_level = f"{levelname:8s}"

        message = _record_message(record)
        line = f"{timestamp} {shown_level} {record.name}: {_escape_text(message)}"

        correlation_id = getattr(record, "correlation_id", None)
        if correlation_id is not None:
            line += f" [corr={_escape_text(_safe_str(correlation_id))}]"
        trace_id = getattr(record, "trace_id", None)
        if trace_id is not None:
            line += f" [trace={_escape_text(_safe_str(trace_id))[:16]}]"

        pairs = []
        for key, value in record.__dict__.items():
            if key in JSONFormatter._STANDARD_RECORD_ATTRS or key in self._NOT_AS_PAIRS:
                continue
            pairs.append(f"{_escape_text(str(key))}={_format_value(_for_output(value))}")
        if pairs:
            line += " " + " ".join(pairs)

        extra_lines = []
        if record.exc_text:
            # Already rendered (the masked traceback of a handler failure,
            # see SecretMaskFilter).
            extra_lines.append(record.exc_text)
        elif record.exc_info:
            extra_lines.append(self.formatException(record.exc_info))
        if record.stack_info:
            extra_lines.append(self.formatStack(record.stack_info))
        for block in extra_lines:
            escaped = _CONTROL_CHARS_BUT_NEWLINE.sub(
                _escape_control, mask_configured_secrets(block)
            )
            line += "".join(f"\n  | {ln}" for ln in escaped.splitlines())
        return line


# Secrets that exception texts commonly quote: the user info of a URL
# ("amqp://user:password@host"), and the credential parts of a storage
# connection string or SAS URL ("AccountKey=...", "SharedAccessSignature=...",
# "sig=..."). Masked by redact_secrets().
# A user info already masked ("***@", "***:***@") is left as it is.
# Any URL quoted in a text (up to a space, a quote or an angle bracket);
# its user info is found like a broker URL's (see _userinfo_end_any).
# The scheme is bounded (64 characters): an unbounded one made the search
# quadratic on a long run of scheme characters with no "://" after it
# ("a.a.a.a..."); a longer scheme is still matched from a later word
# boundary within its last 64 characters, so its user info is still masked.
_ANY_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]{0,63}://)([^\s'\"<>]+)")
# A value already masked ("password=***" in a broker URL's query, possibly
# followed by its masked fragment "#***" and by the punctuation that ends
# the sentence, as in "...?password=***)." ) is left as it is: it is not
# taken for the start of a value running to the next ";", which would drop
# that punctuation.
_ALREADY_MASKED_VALUE = r"(?!\*\*\*(?:#\*\*\*)?[.,:!?)\]}]*(?:[&;\s'\"<>]|$))"
_SECRET_KEYS = (
    r"AccountKey|SharedAccessSignature|SharedAccessKey|Password|Pwd|account_key"
    r"|client_secret|api_key"
)
# KEY=value, with optional spaces around "=" or a ":" in its place
# ("AccountKey = x", "AccountKey:x").
_CONNECTION_STRING_SECRET = re.compile(
    r"(?i)\b(" + _SECRET_KEYS + r")(\s*[=:]\s*)" + _ALREADY_MASKED_VALUE + r"[^;\s'\"]+"
)
# The same keys with a quoted value, in any of the forms a configuration
# dump or a repr shows them: AccountKey="...", 'account_key': '...',
# "AccountKey": "...".
_QUOTED_SECRET = re.compile(
    r"(?i)\b(" + _SECRET_KEYS + r")([\"']?\s*[=:]\s*)([\"'])(?!\*\*\*\3)[^\"'\n]*\3"
)
# A bearer token: any token after an "Authorization:" header's "Bearer"
# ("Authorization: Bearer eyJ..."), and elsewhere a "Bearer" followed by
# something shaped like a token (at least 16 token characters, or a JWT's
# dotted form), so prose ("the bearer of bad news") is left alone.
_BEARER_TOKEN_CHARS = r"[A-Za-z0-9\-._~+/]+=*"
_BEARER_HEADER_TOKEN = re.compile(
    r"(?i)\b(Authorization[\"']?\s*[:=]\s*[\"']?Bearer\s+)(?!\*\*\*)" + _BEARER_TOKEN_CHARS
)
_BEARER_TOKEN = re.compile(
    r"(?i)\b(Bearer\s+)(?!\*\*\*)"
    r"(?=[A-Za-z0-9\-._~+/]{16}|[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.)" + _BEARER_TOKEN_CHARS
)
# Query parameters that carry a credential in a URL of any scheme: a SAS
# signature, an OAuth code or token.
_SAS_SIGNATURE = re.compile(
    r"(?i)((?:[?&]|&amp;|%26|%3F)(?:sig|code|access_token|token)(?:=|%3D))"
    + _ALREADY_MASKED_VALUE
    + r"(?:(?!%26|&amp;)[^&\s'\"])+"
)
# A broker URL written with one slash after the scheme ("amqps:/u:p@h"):
# its user info.
_BROKER_URL_ONE_SLASH = re.compile(r"(?i)\b(amqps?:/)(?!/)([^\s/'\"<>@]+)@")
# Secret values the SDK itself was configured with (the broker password,
# the storage account key, a SAS signature), masked wherever they appear,
# whatever form the text quotes them in (see register_secret).
_REGISTERED_SECRETS: "set[str]" = set()
# Shorter values are not registered: masking every occurrence of a
# two-letter password would garble unrelated text.
_REGISTERED_SECRET_MIN_LENGTH = 6
# The pieces of the configured broker URL that may be part of its password
# when the URL holds an '@' after a '/' (a password with an unencoded '/':
# the parser reads part of it as the host and the virtual host; see
# runtime.security.ambiguous_url_fragments), masked in every text
# redact_secrets masks (see register_url_fragments). Empty for any other URL.
_REGISTERED_URL_FRAGMENTS: "set[str]" = set()
_url_fragment_pattern: "re.Pattern[str] | None" = None


def url_fragment_pattern(pieces: Any) -> "re.Pattern[str] | None":
    """One pattern matching each of ``pieces`` as written, whatever its
    case, longest first; a piece of two characters only where no letter or
    digit adjoins it, a piece of one character never. None without a
    piece. Shared by the record masking and the transport's own texts
    (runtime.security.hide_ambiguous_url_fragments), so both apply the same
    rule."""
    parts = []
    for piece in sorted(
        {p for p in pieces if isinstance(p, str) and len(p) >= 2}, key=lambda p: (-len(p), p)
    ):
        pattern = re.escape(piece)
        if len(piece) < 3:
            pattern = rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])"
        parts.append(pattern)
    if not parts:
        return None
    return re.compile("|".join(parts), re.IGNORECASE)


# The SDK's own setting names. A URL piece the masking hides (see
# register_url_fragments) is left as written where it lies wholly inside
# one of these names (the host ``rabbitmq`` inside
# ``KBM_LEDSAS_RABBITMQ_URL``): the name is the SDK's fixed text, so it
# shows nothing of the password, and masking inside it renamed the setting
# a message tells the operator to check. Exact names only, matched as
# written and as whole words; a piece that also reaches outside a name is
# masked whole. Holds every name of runtime.config._FIELD_ENV_VARS (a test
# keeps them in step) and the SDK's other settings.
_SDK_SETTING_NAMES = (
    "KBM_LEDSAS_SERVICE_NAME",
    "KBM_LEDSAS_TENANT",
    "KBM_LEDSAS_RABBITMQ_URL",
    "KBM_LEDSAS_BLOB_CONN_STRING",
    "KBM_LEDSAS_CONTAINER",
    "KBM_LEDSAS_PREFETCH",
    "KBM_LEDSAS_CONCURRENCY",
    "KBM_LEDSAS_LOG_LEVEL",
    "KBM_LEDSAS_LOG_FORMAT",
    "KBM_LEDSAS_HANDLER_TIMEOUT",
    "KBM_LEDSAS_MAX_RETRIES",
    "KBM_LEDSAS_GENERIC_ERRORS",
    "KBM_LEDSAS_MAX_PAYLOAD_BYTES",
    "KBM_LEDSAS_HEALTH_PORT",
    "KBM_LEDSAS_HEALTH_HOST",
    "KBM_LEDSAS_HEALTH_VERBOSE",
    "KBM_LEDSAS_CONNECT_TIMEOUT",
    "KBM_LEDSAS_HEARTBEAT",
    "KBM_LEDSAS_ALLOWED_CONTAINERS",
    "KBM_LEDSAS_ALLOW_INSECURE_AMQP",
    "KBM_LEDSAS_DEBUG",
    "KBM_LEDSAS_DEPLOYMENT_ID",
)
_SDK_SETTING_NAME = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    + "|".join(re.escape(name) for name in sorted(_SDK_SETTING_NAMES, key=len, reverse=True))
    + r")(?![A-Za-z0-9_])"
)


def mask_url_fragments(pattern: "re.Pattern[str] | None", text: str) -> str:
    """``text`` with every match of ``pattern`` (a :func:`url_fragment_pattern`)
    replaced by ``***``, except a match that lies wholly inside one of the
    SDK's own setting names (``KBM_LEDSAS_RABBITMQ_URL`` stays as written
    for the piece ``rabbitmq``). Where the text holds such a name, every
    occurrence of every piece is found, overlapping ones included, so that
    leaving one inside a name never hides another that reaches outside it;
    overlapping occurrences are masked together as one ``***``. Linear in
    the length of the text for a given set of pieces."""
    if pattern is None or not isinstance(text, str):
        return text
    if pattern.search(text) is None:
        return text
    names = [(m.start(), m.end()) for m in _SDK_SETTING_NAME.finditer(text)]
    if not names:
        return pattern.sub("***", text)
    name_starts = [start for start, _end in names]
    spans: list[list[int]] = []
    for match in _overlapping(pattern.pattern, pattern.flags).finditer(text):
        start = match.start()
        end = start + len(match.group(1))
        if end == start:
            continue
        i = bisect.bisect_right(name_starts, start) - 1
        if i >= 0 and end <= names[i][1]:
            continue  # wholly inside one of the SDK's setting names
        if spans and start < spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    if not spans:
        return text
    out = []
    last = 0
    for start, end in spans:
        out.append(text[last:start])
        out.append("***")
        last = end
    out.append(text[last:])
    return "".join(out)


_OVERLAPPING_CACHE: "dict[tuple[str, int], re.Pattern[str]]" = {}


def _overlapping(source: str, flags: int) -> "re.Pattern[str]":
    """``source`` as a pattern that reports, at every position, the
    occurrence starting there (its text in group 1), so occurrences that
    overlap are all reported."""
    key = (source, flags)
    compiled = _OVERLAPPING_CACHE.get(key)
    if compiled is None:
        if len(_OVERLAPPING_CACHE) >= 32:
            _OVERLAPPING_CACHE.clear()
        compiled = _OVERLAPPING_CACHE[key] = re.compile(f"(?=({source}))", flags)
    return compiled


def register_url_fragments(pieces: Any) -> None:
    """Mask each of ``pieces`` (see :func:`url_fragment_pattern`) in every
    text :func:`redact_secrets` masks: every record of every logger the SDK
    masks (its own, and the client libraries' through
    :func:`masked_logger` and the SDK's library filter) and every error
    text the SDK masks before it reaches the caller. Registered by
    :func:`register_connection_secrets` for a broker URL that holds an '@'
    after a '/'. The pieces are matched as written: a percent-decoded or
    IDNA-normalised form of a piece is covered only by the registration of
    the whole password (:func:`register_secret`)."""
    global _url_fragment_pattern
    added = {p for p in pieces if isinstance(p, str) and len(p) >= 2} - _REGISTERED_URL_FRAGMENTS
    if not added:
        return
    _REGISTERED_URL_FRAGMENTS.update(added)
    _url_fragment_pattern = url_fragment_pattern(_REGISTERED_URL_FRAGMENTS)


def reset_url_fragments() -> None:
    """Forget the registered URL pieces (for tests: the registration is
    process-wide)."""
    global _url_fragment_pattern
    _REGISTERED_URL_FRAGMENTS.clear()
    _url_fragment_pattern = None


# A broker URL quoted in a text (up to a space, a quote or an angle bracket).
_BROKER_URL = re.compile(r"(?i)\bamqps?://[^\s'\"<>]+")
# A broker URL in a text whose run of non-space characters holds a quote or
# an angle bracket with an '@' after it (a user info holding one, which the
# settings refuse, as a client library or the application may quote it):
# everything from scheme:// to the LAST '@' of that run is masked as the
# user info, although _BROKER_URL would stop at the quote (fails closed: a
# quote after the host followed by another '@' masks the host as well). A
# quote only after the last '@' (a quoted URL) is left to _BROKER_URL.
# Linear in the text: the pattern only finds the runs (one pass, no nested
# quantifier and no lookahead), and _mask_quoted_userinfo decides with one
# rfind and one scan of the run.
_BROKER_URL_RUN = re.compile(r"(?i)\b(amqps?://)(\S+)")
_USERINFO_QUOTES = frozenset("'\"<>")


def _mask_quoted_userinfo(match: "re.Match[str]") -> str:
    scheme, run = match.group(1), match.group(2)
    at = run.rfind("@")
    if at <= 0 or _USERINFO_QUOTES.isdisjoint(run[:at]):
        return match.group(0)
    if at_after_authority(run):
        # The text after the last '@' may be a piece of the password, of
        # the virtual host or of a query value (see mask_url_secrets).
        return f"{scheme}***:***@{HOST_WITHHELD}"
    return f"{scheme}***:***@{run[at + 1:]}"


# Punctuation that ends a sentence rather than the URL it follows.
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}"
# A query parameter name shown as it is; any other name is masked too.
_PLAIN_QUERY_KEY = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_QUERY_ITEM = re.compile(r"[^&;]+")


def _mask_query(query: str) -> str:
    """The query string ``query`` (without its ``?``) with every value
    masked (``name=***``), separators kept; an item without ``=`` or whose
    name is not a plain token is masked whole (``***``)."""

    def item(match: "re.Match[str]") -> str:
        key, eq, _value = match.group(0).partition("=")
        if eq and _PLAIN_QUERY_KEY.fullmatch(key):
            return f"{key}=***"
        return "***"

    return _QUERY_ITEM.sub(item, query)


def _masked_userinfo(userinfo: str) -> str:
    """``***:***``, or the user info as it is when it is already masked
    (``***`` or ``***:***``)."""
    return userinfo if userinfo in ("***", "***:***") else "***:***"


def _query_or_fragment_start(text: str) -> int:
    """The index of the first ``?`` or ``#`` of ``text`` (its length when
    there is none)."""
    cut = len(text)
    for char in "?#":
        index = text.find(char)
        if index != -1:
            cut = min(cut, index)
    return cut


def _userinfo_end(rest: str) -> int:
    """The index of the ``@`` that ends the user info of ``rest`` (a broker
    URL after its ``scheme://``), or -1: the LAST ``@`` of ``rest``. It
    fails closed (masks more rather than less): a password may hold an
    unencoded ``@``, ``/``, ``?`` or ``#`` in any order
    (``amqp://user:pa@ss/wo#rd@host/`` masks ``user:pa@ss/wo#rd``), so no
    ``/``, ``?`` or ``#`` is taken for the end of the user info; an ``@``
    in the virtual host or the query (written ``%40`` in a URL the SDK
    accepts) masks the host and the path as well; the text after it is
    then not shown either (see :func:`at_after_authority`)."""
    return rest.rfind("@")


# Written in place of everything after the last '@' of a broker URL that
# holds an '@' after its first '/', '?' or '#' (see at_after_authority):
# the text there may be a piece of the password, of the virtual host or of
# a query value, not the host.
HOST_WITHHELD = "<host withheld>"


def _authority_end(rest: str) -> int:
    """The index of the first ``/``, ``?`` or ``#`` of ``rest`` (its length
    when there is none)."""
    end = len(rest)
    for char in "/?#":
        index = rest.find(char, 0, end)
        if index != -1:
            end = index
    return end


def at_after_authority(rest: str) -> bool:
    """True when ``rest`` (a broker URL after its ``scheme://``) holds an
    ``@`` after its first ``/``, ``?`` or ``#``: the text after the last
    ``@`` may then be a piece of the password (one with an unencoded ``/``,
    ``?`` or ``#``), of the virtual host or of a query value
    (``u:pw@host/?name=a@tail``) rather than the host, so the masking does
    not show it. Linear in the length of ``rest``."""
    return rest.find("@", _authority_end(rest)) != -1


def host_is_ambiguous(rest: str) -> bool:
    """True when the host of ``rest`` (a broker URL after its
    ``scheme://``) cannot be told apart from its credentials: an ``@``
    after its first ``/``, ``?`` or ``#`` (see :func:`at_after_authority`),
    or more than one ``@`` before it. The rule of
    ``runtime.security.broker_url_is_ambiguous``, on the text as written;
    linear in the length of ``rest``."""
    end = _authority_end(rest)
    return rest.count("@", 0, end) > 1 or rest.find("@", end) != -1


# A host and port ("127.0.0.1:10000", "acct.blob.core.windows.net:443",
# "[::1]:10000"): the authority of a URL without user info.
_HOST_AND_PORT = re.compile(r"(?:\[[0-9A-Fa-f:.]*\]|[A-Za-z0-9.\-]+):\d*")


def _userinfo_end_any(rest: str) -> int:
    """The index of the ``@`` that ends the user info of ``rest`` (a URL
    of any scheme after its ``scheme://``), or -1: the last ``@`` before
    the first ``/``; else, when the text before the first ``/`` holds a
    ``:`` (a password with an unencoded ``/``: ``https://svc:pa/ss@host/``),
    the last ``@`` before the query and the fragment. A ``@`` in the path
    of a URL without user info (``https://host/a@b``) is left alone, as is
    one in the path of a URL with a port (``http://host:10000/c/a@b``):
    when the text before the first ``/`` is a host and a port, the ``@`` is
    taken for the end of a user info only when no other ``/`` comes
    between (``https://svc:12/34@host/``)."""
    slash = rest.find("/")
    at = rest.rfind("@", 0, len(rest) if slash == -1 else slash)
    if at == -1 and slash != -1 and ":" in rest[:slash]:
        at = rest.rfind("@", 0, _query_or_fragment_start(rest))
        if at != -1 and _HOST_AND_PORT.fullmatch(rest[:slash]) and "/" in rest[slash + 1 : at]:
            at = -1
    return at


def _mask_any_url_userinfo(match: "re.Match[str]") -> str:
    scheme, rest = match.group(1), match.group(2)
    at = _userinfo_end_any(rest)
    if at <= 0:
        return match.group(0)
    return f"{scheme}{_masked_userinfo(rest[:at])}@{rest[at + 1:]}"


def mask_url_secrets(url: str) -> str:
    """``url`` with what may carry a secret masked, read as text (it works
    on a URL no parser accepts):

    - the user info: everything between ``scheme://`` and the last ``@``
      of the URL becomes ``***:***`` (a password with an unencoded ``@``,
      ``/``, ``?`` or ``#``, in any order, is masked whole; it fails
      closed, so an ``@`` in the path or the query masks the host too);
    - every value of the query string (``?name=***&other=***``; an item
      without ``=`` or with an unusual name becomes ``***``);
    - the fragment (``#***``).

    The scheme, the host, the port and the path are kept. A broker URL has
    no secret in its query by design, but the client library reads some
    settings from it and an operator may put anything there.

    When an ``@`` follows the first ``/``, ``?`` or ``#`` (see
    :func:`at_after_authority`), nothing after the last ``@`` is shown
    either: the URL is written ``scheme://***:***@<host withheld>``,
    since that text may be a piece of the password, of the virtual host or
    of a query value rather than the host."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        scheme, rest = "", url
    userinfo = ""
    at = _userinfo_end(rest)
    if at != -1:
        userinfo = _masked_userinfo(rest[:at]) + "@"
        if at_after_authority(rest):
            return f"{scheme}{sep}***:***@{HOST_WITHHELD}"
        rest = rest[at + 1 :]
    cut = _query_or_fragment_start(rest)
    head, tail = rest[:cut], rest[cut:]
    if tail.startswith("?"):
        query, hash_, fragment = tail[1:].partition("#")
        tail = "?" + _mask_query(query) + (hash_ + "***" if hash_ else "")
    elif tail.startswith("#"):
        tail = "#***"
    return f"{scheme}{sep}{userinfo}{head}{tail}"


def _mask_broker_url(match: "re.Match[str]") -> str:
    url = match.group(0)
    # The punctuation that ends the sentence, cut in one pass (linear in
    # the length: a run of a million dots is cut at once).
    stripped = url.rstrip(_URL_TRAILING_PUNCTUATION)
    return mask_url_secrets(stripped) + url[len(stripped) :]


def redact_secrets(text: str) -> str:
    """``text`` with the secrets it may quote masked: the user name and
    password of a URL (``amqp://***:***@host``), the query values and the
    fragment of a broker URL (``amqp://host/?password=***``, see
    :func:`mask_url_secrets`), the user info of a URL of any other scheme
    (up to the last ``@`` before the host, so a password holding ``@`` or
    ``/`` is masked whole), the values of ``AccountKey=``,
    ``SharedAccessSignature=``, ``SharedAccessKey=``, ``Password=`` /
    ``Pwd=`` and ``account_key=`` (quoted or not), of a ``Bearer`` token
    and of the ``sig=``, ``code=``, ``access_token=`` and ``token=`` query
    parameters (``***``), and the pieces of a broker URL with an '@' after a
    '/' that may be part of its password (see :func:`register_url_fragments`).
    Used on texts the
    SDK logs or serves that come from code it does not control, such as the
    exception a health check raised."""
    if not isinstance(text, str):
        return text
    if "://" in text:
        text = _BROKER_URL_RUN.sub(_mask_quoted_userinfo, text)
        text = _BROKER_URL.sub(_mask_broker_url, text)
    if "://" in text:
        text = _ANY_URL.sub(_mask_any_url_userinfo, text)
    if ":/" in text:
        text = _BROKER_URL_ONE_SLASH.sub(r"\1***:***@", text)
    text = _QUOTED_SECRET.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}***{m.group(3)}", text
    )
    text = _CONNECTION_STRING_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    text = _BEARER_HEADER_TOKEN.sub(r"\1***", text)
    text = _BEARER_TOKEN.sub(r"\1***", text)
    text = _SAS_SIGNATURE.sub(r"\1***", text)
    for secret in tuple(_REGISTERED_SECRETS):
        if secret in text:
            text = text.replace(secret, "***")
    text = _mask_split_secrets(text)
    pattern = _url_fragment_pattern
    if pattern is not None:
        text = mask_url_fragments(pattern, text)
    return text


def mask_configured_secrets(text: str) -> str:
    """``text`` with only the secrets the SDK is configured with masked
    (``***``, also where the text splits one with a line break or
    percent-encodes any of its characters; see :func:`register_secret`),
    and no pattern-based masking:
    for texts a handler wrote for the caller (a ``user_message``, a status
    ``stage`` / ``note``), which reach the caller as written otherwise."""
    if not isinstance(text, str) or not _REGISTERED_SECRETS:
        return text
    # Longest first, so a secret that contains another is masked whole.
    for secret in sorted(_REGISTERED_SECRETS, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, "***")
    return _mask_split_secrets(text)


# What may split a configured secret where a text quotes it: whitespace
# (a line break or a wrapped line's indentation), control and format
# characters (invisible), and the escaped forms of a line break or a tab as
# a repr() or a JSON text writes them (a backslash then n, r or t). A
# configured secret is also masked with any run of these between its
# characters (see _mask_split_secrets).
_SECRET_SPLIT_PATTERN = "(?:[\\s\x00-\x1f\x7f-\x9f  " + _FORMAT_CHARS + "]|\\\\[nrt])+"
_SECRET_SPLIT = re.compile(_SECRET_SPLIT_PATTERN)
# One pass over a text for its searchable view (see _searchable_view): a run
# of separators (group 1, dropped) or a run of percent escapes, upper- or
# lower-case hex (group 2, decoded).
_SECRET_VIEW_TOKEN = re.compile("(" + _SECRET_SPLIT_PATTERN + ")|((?:%[0-9A-Fa-f]{2})+)")
# The separators inside the decoded text of a run of escapes (an encoded
# line break splits a secret as a raw one does).
_DECODED_SPLIT = re.compile(_SECRET_SPLIT_PATTERN)
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


# The skeletons of the configured secrets (the searchable view of each
# registered form, 6+ characters), with the characters each needs (as
# written or as a percent escape), rebuilt only when the registry changes
# (see _split_secret_skeletons).
_skeleton_cache: "tuple[frozenset[str], tuple[tuple[str, tuple[tuple[str, ...], ...]], ...]]" = (
    frozenset(),
    (),
)
# At most this many characters of a skeleton are looked up in a text before
# its searchable view is built (the rarest kinds first).
_SKELETON_PROBE_CHARS = 16


def _probe_order(char: str) -> "tuple[int, str]":
    # Punctuation and symbols first, then digits, upper case, lower case: the
    # kinds least likely to be in ordinary text are looked up first.
    if char.isalpha():
        return (3 if char.islower() else 2, char)
    return (1 if char.isdigit() else 0, char)


def _probe_forms(char: str) -> "tuple[str, ...]":
    """How a text can hold ``char`` of a skeleton: as written, or as the
    percent escape of its first UTF-8 byte (each hex digit in either
    case)."""
    code = ord(char)
    if 0xDC80 <= code <= 0xDCFF:  # an escaped byte that is not UTF-8
        first = code - 0xDC00
    else:
        first = char.encode("utf-8", "surrogatepass")[0]
    hexed = f"{first:02X}"
    forms = {char}
    for high in {hexed[0], hexed[0].lower()}:
        for low in {hexed[1], hexed[1].lower()}:
            forms.add(f"%{high}{low}")
    return tuple(sorted(forms))


def _decode_escapes(run: str, origin: int, piece: Any) -> None:
    """Hand ``piece(chunk, origin, width)`` the decoded text of ``run`` (one
    or more ``%XX`` escapes starting at ``origin`` in the text), without the
    separators it decodes to: a UTF-8 sequence becomes its character, any
    other byte a stand-in character of its own (U+DC80-U+DCFF, as Python's
    surrogateescape writes it); ``width`` is the number of text characters
    each decoded character stands for."""
    data = bytes.fromhex(run.replace("%", ""))
    if data.isascii():
        _decoded_pieces(data.decode("ascii"), origin, 3, piece)
        return
    index = 0
    plain = 0  # where the current run of ASCII bytes started
    while index < len(data):
        byte = data[index]
        if byte < 0x80:
            index += 1
            continue
        if index > plain:
            _decoded_pieces(data[plain:index].decode("ascii"), origin + 3 * plain, 3, piece)
        size = (
            2
            if 0xC2 <= byte <= 0xDF
            else 3 if 0xE0 <= byte <= 0xEF else 4 if 0xF0 <= byte <= 0xF4 else 1
        )
        char = ""
        if size > 1:
            try:
                char = data[index : index + size].decode("utf-8")
            except UnicodeDecodeError:
                char = ""
        if len(char) != 1:
            char, size = chr(0xDC00 + byte), 1
        if not _DECODED_SPLIT.fullmatch(char):
            piece(char, origin + 3 * index, 3 * size)
        index += size
        plain = index
    if plain < len(data):
        _decoded_pieces(data[plain:].decode("ascii"), origin + 3 * plain, 3, piece)


def _decoded_pieces(decoded: str, origin: int, width: int, piece: Any) -> None:
    position = 0
    for match in _DECODED_SPLIT.finditer(decoded):
        if match.start() > position:
            piece(decoded[position : match.start()], origin + width * position, width)
        position = match.end()
    if position < len(decoded):
        piece(decoded[position:], origin + width * position, width)


def _searchable_view(text: str) -> "tuple[str, list[int], list[int], list[int]]":
    """``(view, starts, origins, widths)``: ``text`` without its separators
    (``_SECRET_SPLIT``) and with each percent escape (``%XX``, upper- or
    lower-case hex) decoded, in one pass; piece ``i`` of the view starts at
    ``starts[i]`` and comes from ``text[origins[i]:]``, each of its
    characters standing for ``widths[i]`` characters of the text (1 as
    written, 3 for an escape, 3 per byte for an encoded UTF-8 sequence).
    Linear in the length of the text."""
    parts: list[str] = []
    starts: list[int] = []
    origins: list[int] = []
    widths: list[int] = []
    length = 0

    def piece(chunk: str, origin: int, width: int) -> None:
        nonlocal length
        parts.append(chunk)
        starts.append(length)
        origins.append(origin)
        widths.append(width)
        length += len(chunk)

    position = 0
    for match in _SECRET_VIEW_TOKEN.finditer(text):
        if match.start() > position:
            piece(text[position : match.start()], position, 1)
        escapes = match.group(2)
        if escapes is not None:
            _decode_escapes(escapes, match.start(), piece)
        position = match.end()
    if position < len(text):
        piece(text[position:], position, 1)
    return "".join(parts), starts, origins, widths


def _split_secret_skeletons() -> "tuple[tuple[str, tuple[tuple[str, ...], ...]], ...]":
    """``((skeleton, probe), ...)`` for the configured secrets, from a
    snapshot of the registry: each registered form's searchable view (see
    :func:`_searchable_view`), with the forms a text can hold each of its
    probe characters in; recomputed only when the registry holds other
    values than at the last call."""
    global _skeleton_cache
    snapshot = frozenset(tuple(_REGISTERED_SECRETS))
    if snapshot == _skeleton_cache[0]:
        return _skeleton_cache[1]
    skeletons = set()
    for secret in snapshot:
        skeleton = _searchable_view(_SECRET_SPLIT.sub("", secret))[0]
        if len(skeleton) >= _REGISTERED_SECRET_MIN_LENGTH and skeleton != "***":
            skeletons.add(skeleton)
    built = tuple(
        (
            skeleton,
            tuple(
                _probe_forms(c)
                for c in sorted(set(skeleton), key=_probe_order)[:_SKELETON_PROBE_CHARS]
            ),
        )
        for skeleton in sorted(skeletons)
    )
    _skeleton_cache = (snapshot, built)
    return built


def _mask_split_secrets(text: str) -> str:
    """``text`` with each configured secret (see :func:`register_secret`)
    masked (``***``) also where the text splits it with whitespace, a line
    break, a control or format character, or an escaped line break or tab
    (``_SECRET_SPLIT``) between its characters, and where it percent-encodes
    any of its characters (``%2F`` or ``%2f`` for ``/``, as
    ``urllib.parse.quote`` writes it with or without ``safe=''``, or any
    other choice of characters): from its first character to its last,
    whatever lies between. Runs after the exact masking.

    Linear in the length of the text: a secret can only match where the
    text holds each of its characters (as written or as an escape) and is
    at least as long (checked first, with ``in`` and ``len``; this never
    skips a real match); only then is the searchable view built once (see
    :func:`_searchable_view`), each candidate secret is searched in it with
    ``str.find``, and a match is mapped back to the text through the start
    and the width of each piece, so the masked span covers every character
    of the text the match came from. A ``%`` right before a secret whose
    first characters are hex digits (``%`` then ``ab12...``) is read as an
    escape by the view; such a secret is also found from its third (or
    second) character on where the text holds its first characters as
    written right before. The registry is read from a snapshot. Raises
    nothing of its own; an error propagates to the caller's fail-closed
    handling."""
    if not _REGISTERED_SECRETS:
        return text
    skeletons = _split_secret_skeletons()
    candidates = [
        skeleton
        for skeleton, probe in skeletons
        if len(skeleton) <= len(text)
        and all(any(form in text for form in forms) for forms in probe)
    ]
    if not candidates or not _SECRET_VIEW_TOKEN.search(text):
        return text
    view, piece_starts, piece_origins, piece_widths = _searchable_view(text)

    def piece_of(index: int) -> int:
        return bisect.bisect_right(piece_starts, index) - 1

    def origin(index: int) -> int:
        piece = piece_of(index)
        return piece_origins[piece] + (index - piece_starts[piece]) * piece_widths[piece]

    def after(index: int) -> int:
        # Just past the text characters view character ``index`` came from.
        piece = piece_of(index)
        return piece_origins[piece] + (index - piece_starts[piece] + 1) * piece_widths[piece]

    spans = []
    for skeleton in candidates:
        start = view.find(skeleton)
        while start != -1:
            spans.append((origin(start), after(start + len(skeleton) - 1)))
            start = view.find(skeleton, start + len(skeleton))
        if "%" not in text:
            continue
        # A '%' before the secret took its first one or two characters
        # into an escape: find the rest, with those characters as written
        # right before it in the text.
        for cut in (1, 2):
            head, tail = skeleton[:cut], skeleton[cut:]
            if not all(c in _HEX_DIGITS for c in head):
                break
            start = view.find(tail)
            while start != -1:
                at = origin(start)
                if at >= cut and text[at - cut : at] == head:
                    spans.append((at - cut, after(start + len(tail) - 1)))
                start = view.find(tail, start + 1)
    if not spans:
        return text
    spans.sort()
    out = []
    end = 0
    for first, last in spans:
        if first < end:  # overlaps the span just masked: extend it
            end = max(end, last)
            continue
        out.append(text[end:first])
        out.append("***")
        end = last
    out.append(text[end:])
    return "".join(out)


def register_secret(value: Any) -> None:
    """Mask ``value`` (and its percent-encoded and percent-decoded forms)
    wherever a record or a reply text quotes it, also split by whitespace,
    a line break, a control or format character, or an escaped line break
    or tab between its characters, and with any of its characters
    percent-encoded (upper- or lower-case hex; a space also as ``+``) (see
    :func:`_mask_split_secrets`), in addition to the
    pattern-based masking (see :func:`redact_secrets`). The SDK registers
    the secrets it is configured with (the broker password, the storage
    account key or SAS signature) when its configuration is read; values
    shorter than six characters are not registered."""
    if not isinstance(value, str):
        return
    forms = {value}
    try:
        forms.add(_url_quote(value, safe=""))
        forms.add(_url_quote_plus(value, safe=""))
        forms.add(_url_unquote(value))
    except Exception:  # pragma: no cover - quote/unquote do not fail on text
        pass
    for form in forms:
        if len(form) >= _REGISTERED_SECRET_MIN_LENGTH and form != "***":
            _REGISTERED_SECRETS.add(form)


# The settings already reported (once per process each) for holding a
# secret too short to be masked (see _report_short_secret).
_SHORT_SECRET_REPORTED: "set[str]" = set()
# RabbitMQ's published default account: not a secret, not reported.
_WELL_KNOWN_BROKER_ACCOUNT = ("guest", "guest")


def _report_short_secret(setting: str, what: str, value: Any) -> None:
    """One WARNING per process and setting when ``value`` (a configured
    secret; ``what`` names it, e.g. "broker password") is shorter than the
    masking threshold, so it is not masked where a text quotes it (see
    :func:`register_secret`). Names the setting, never the value; an empty
    value is not reported."""
    if not isinstance(value, str) or not value or setting in _SHORT_SECRET_REPORTED:
        return
    try:
        decoded = _url_unquote(value)
    except Exception:  # pragma: no cover - unquote does not fail on text
        decoded = value
    if min(len(value), len(decoded)) >= _REGISTERED_SECRET_MIN_LENGTH:
        return
    _SHORT_SECRET_REPORTED.add(setting)
    logging.getLogger(__name__).warning(
        "%s: the %s is shorter than %d characters, so the SDK does not mask "
        "it where a log record or an error text quotes it (it is masked "
        "only as part of the setting itself). Use a longer %s.",
        setting,
        what,
        _REGISTERED_SECRET_MIN_LENGTH,
        what,
    )


def _is_loopback(host: "str | None", loopback_hosts: Any) -> bool:
    """True for a host (as the client library reads it) on this machine; an
    unknown or empty host is not."""
    return bool(host) and host in loopback_hosts


def register_connection_secrets(rabbitmq_url: Any, blob_conn_string: Any) -> None:
    """Register (see :func:`register_secret`) the password of the broker
    URL and the AccountKey / SharedAccessSignature / sig values of the
    storage connection string.

    A configured password, account key or SAS signature shorter than the
    masking threshold (six characters) is reported by one WARNING per
    setting that names the setting and not the value. Not reported: RabbitMQ's
    published default account (``guest`` / ``guest``), and a broker password
    for a loopback host (``localhost``, ``127.0.0.1``, ``::1``: a broker on
    the developer's own machine, such as ``admin:admin@localhost``). The
    host is the one the client library connects to
    (runtime.security.client_library_host). A broker URL that library
    cannot read is not reported: the transport start refuses it.

    The password is taken both up to the ``@`` that ends the user info as
    the masking reads it (:func:`_userinfo_end`: a password holding an
    unencoded ``/`` and ``@`` is registered whole) and up to the first
    ``@`` (a valid virtual host holding ``@``, ``amqps://u:p@host/vh@x``,
    where the first reading runs past the host): both are registered.

    A broker URL whose host cannot be told apart from its credentials (an
    '@' after the first '/', '?' or '#', or more than one '@' before it; see
    runtime.security.broker_url_is_ambiguous) also has its pieces that may
    be part of the password registered (see :func:`register_url_fragments`):
    the host and the virtual host as the parser reads them may be such
    pieces, and they are shorter than a registered secret may be."""
    if isinstance(rabbitmq_url, str) and "://" in rabbitmq_url:
        rest = rabbitmq_url.split("://", 1)[1]
        for at in {_userinfo_end(rest), rest.find("@")}:
            if at > 0:
                _user, colon, password = rest[:at].partition(":")
                if colon:
                    register_secret(password)
        # Imported here: runtime.security imports this module.
        from kbm_ledsas_sdk.runtime.security import (
            LOOPBACK_HOSTS,
            _client_library_refuses,
            ambiguous_url_fragments,
            client_library_host,
        )

        at = _userinfo_end(rest)
        if at > 0:
            user, colon, password = rest[:at].partition(":")
            # Not for a URL the client library refuses: the transport start
            # refuses it (runtime.security.check_client_library_reads), and
            # the library reads no host from it, so a loopback URL would
            # look remote here.
            if (
                colon
                and (user, password) != _WELL_KNOWN_BROKER_ACCOUNT
                and not _client_library_refuses(rabbitmq_url)
                and not _is_loopback(client_library_host(rabbitmq_url), LOOPBACK_HOSTS)
            ):
                _report_short_secret("KBM_LEDSAS_RABBITMQ_URL", "broker password", password)

        register_url_fragments(ambiguous_url_fragments(rabbitmq_url))
    if isinstance(blob_conn_string, str):
        for part in blob_conn_string.split(";"):
            key, eq, val = part.strip().partition("=")
            if not eq:
                continue
            if key.strip().lower() in ("accountkey", "sharedaccesssignature", "sharedaccesskey"):
                register_secret(val.strip())
                if key.strip().lower() != "sharedaccesssignature":
                    _report_short_secret(
                        "KBM_LEDSAS_BLOB_CONN_STRING", f"{key.strip()} value", val.strip()
                    )
                if key.strip().lower() == "sharedaccesssignature":
                    for item in val.split("&"):
                        name, eq2, sig = item.partition("=")
                        if eq2 and name.strip().lower() == "sig":
                            register_secret(sig)
                            _report_short_secret(
                                "KBM_LEDSAS_BLOB_CONN_STRING", "SAS signature (sig)", sig
                            )


# What a record carries in place of a text that could not be masked: the
# masking fails closed, so the text itself is never written.
_WITHHELD_TEXT = "<withheld: secret masking failed>"
_WITHHELD_MESSAGE = "<record text withheld: secret masking failed>"
_WITHHELD_TRACEBACK = "<traceback withheld: secret masking failed>"
# What a field value nested deeper, or holding more items, than the masking
# walks carries in place of the part it could not walk.
_WITHHELD_NESTED = "<withheld: too deeply nested or too large to mask>"
# Bounds of the walk through a field value's dicts, lists, tuples and sets.
_MASK_MAX_DEPTH = 32
_MASK_MAX_ITEMS = 10_000
# Values written as they are (no text to mask).
_UNMASKED_SCALARS = (int, float, bool, type(None), bytes)


class _MaskBudget:
    """How many more items a field's masking walk may visit."""

    __slots__ = ("left",)

    def __init__(self) -> None:
        self.left = _MASK_MAX_ITEMS


def _walk_items(items: "list[Any]", walk: Any, budget: _MaskBudget) -> "list[Any]":
    """``walk(item)`` for each of ``items`` while the budget lasts. Once it
    is spent the walk stops: the items not walked are written as ONE
    placeholder, so a field's output stays bounded by its input (not one
    placeholder per item left)."""
    out: list[Any] = []
    for item in items:
        if budget.left <= 0:
            out.append(_WITHHELD_NESTED)
            break
        out.append(walk(item))
    return out


def _mask_value(value: Any, depth: int, budget: _MaskBudget) -> Any:
    """``value`` with every text inside it masked (see redact_secrets): a
    string itself, the keys and values of a dict and the items of a list,
    tuple or set (nested ones too, as a copy: the caller's object is never
    changed), and the text another object is written as (its repr, which
    the formatters write in its place). A part deeper than
    ``_MASK_MAX_DEPTH`` levels becomes a placeholder (also a structure that
    contains itself); once ``_MASK_MAX_ITEMS`` items in all are walked the
    walk stops and the rest of each open container becomes ONE placeholder
    (not one per item left: the output stays bounded by the input)."""
    budget.left -= 1
    if budget.left < 0 or depth > _MASK_MAX_DEPTH:
        return _WITHHELD_NESTED
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, _UNMASKED_SCALARS):
        return value
    if isinstance(value, dict):
        masked_dict = {}
        changed = False
        for key, item in list(value.items()):
            if budget.left <= 0:
                # The budget is spent: one placeholder for the rest.
                masked_dict[_WITHHELD_NESTED] = _WITHHELD_NESTED
                changed = True
                break
            new_key = _mask_value(key, depth + 1, budget) if isinstance(key, str) else key
            new_item = _mask_value(item, depth + 1, budget)
            changed = changed or new_key is not key or new_item is not item
            masked_dict[new_key] = new_item
        return masked_dict if changed else value
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        new_items = _walk_items(items, lambda item: _mask_value(item, depth + 1, budget), budget)
        if len(new_items) == len(items) and all(
            new is old for new, old in zip(new_items, items, strict=True)
        ):
            return value
        # A copy of the built-in type (a subclass, such as a namedtuple, is
        # written as a list or set either way).
        if isinstance(value, frozenset):
            return frozenset(new_items)
        if isinstance(value, set):
            return set(new_items)
        if isinstance(value, tuple):
            return tuple(new_items)
        return new_items
    # Another object: the formatters write its repr; mask that.
    text = _safe_repr(value)
    masked = redact_secrets(text)
    return value if masked == text else masked


class SecretMaskFilter(logging.Filter):
    """Masks the secrets (see :func:`redact_secrets`) in the text a record
    may quote from code the SDK does not control: its message, every
    field (``extra={...}``: ``error``, ``error_message``,
    ``internal_message``, ``reason``, ``uri``, ...), including the texts
    inside a dict, list, tuple or set value (nested ones too; the masked
    value is a copy) and the text another object is written as, its
    traceback and its stack. Numbers, booleans and None are kept as they
    are.

    Attached to the logger of every SDK module (:func:`masked_logger`; a
    logger's filter only sees the records created at that logger, not those
    of its children) and to the handlers the SDK installs
    (:func:`setup_logging`, :func:`install_root_handler`): an exception text
    that quotes a connection URL or a storage key is logged masked, by
    default, in every log format.

    It fails closed: a field that cannot be masked is replaced by
    ``<withheld: secret masking failed>``, and when the message or the
    traceback cannot be masked, the record keeps its level, logger and
    fields, with ``<record text withheld: secret masking failed>`` as its
    message (and ``<traceback withheld: ...>`` as its traceback). The record
    itself is never dropped."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._mask(record)
        except Exception:
            self._withhold(record)
        return True

    @staticmethod
    def _text_fields(record: logging.LogRecord) -> "list[tuple[str, Any]]":
        """The record's own fields (``extra={...}``) that may hold text:
        everything except numbers, booleans and None."""
        return [
            (name, value)
            for name, value in list(record.__dict__.items())
            if name not in JSONFormatter._STANDARD_RECORD_ATTRS
            and not isinstance(value, _UNMASKED_SCALARS)
        ]

    def _mask(self, record: logging.LogRecord) -> None:
        for name, value in self._text_fields(record):
            try:
                masked = _mask_value(value, 0, _MaskBudget())
            except Exception:
                masked = _WITHHELD_TEXT
            if masked is not value:
                record.__dict__[name] = masked
        try:
            message = record.getMessage()
        except Exception:
            # The formatters then write the template: mask that.
            message = _safe_str(record.msg)
        masked = redact_secrets(message)
        if masked != message:
            record.msg = masked
            record.args = None
        if record.exc_info and record.exc_info[1] is not None:
            text = record.exc_text or logging.Formatter().formatException(record.exc_info)
            masked = redact_secrets(text)
            if masked != text:
                # Rendered once, masked; the formatters use it as it is.
                record.exc_text = masked
        if isinstance(record.stack_info, str):
            masked = redact_secrets(record.stack_info)
            if masked != record.stack_info:
                record.stack_info = masked

    @classmethod
    def _withhold(cls, record: logging.LogRecord) -> None:
        """Fail closed: replace every text of ``record`` that may quote a
        secret by a placeholder."""
        record.msg = _WITHHELD_MESSAGE
        record.args = None
        if record.exc_info:
            record.exc_text = _WITHHELD_TRACEBACK
        record.stack_info = None
        try:
            for name, _value in cls._text_fields(record):
                record.__dict__[name] = _WITHHELD_TEXT
        except Exception:  # pragma: no cover - a record whose __dict__ fails
            pass


def masked_logger(name: str) -> logging.Logger:
    """``logging.getLogger(name)`` with a :class:`SecretMaskFilter` attached
    (once). Every SDK module takes its logger from here, so the secrets in
    its records are masked whichever handler writes them (the SDK's own or
    one the application configured)."""
    logger = logging.getLogger(name)
    if not any(isinstance(f, SecretMaskFilter) for f in logger.filters):
        logger.addFilter(SecretMaskFilter())
    return logger


def _command_fields(envelope: Any) -> "dict[str, Any]":
    """The fields that identify a command in every per-command record:
    ``correlation_id``, ``message_id`` (the key of the dead-letter queue
    message and of a log search across services), ``command_name``,
    ``trace_id`` (shown as ``[trace=...]`` in the text format),
    ``idempotency_key`` and, when the command carries one, ``job_id``. The
    envelope of a reply or a status update carries the same values as its
    command's."""
    fields = {
        "correlation_id": getattr(envelope, "correlation_id", None),
        "message_id": getattr(envelope, "message_id", None),
        "command_name": getattr(envelope, "name", None),
        "trace_id": getattr(envelope, "trace_id", None),
        "idempotency_key": getattr(envelope, "idempotency_key", None),
    }
    job_id = getattr(envelope, "job_id", None)
    if job_id is not None:
        fields["job_id"] = job_id
    return fields


# The identity of the command whose handler is running in this task (and
# in the threads it starts with asyncio.to_thread, which copy the context):
# the fields of _command_fields, set by the handler registry around each
# handler run. None outside a command.
_current_command: "ContextVar[dict[str, Any] | None]" = ContextVar(
    "kbm_ledsas_sdk_current_command", default=None
)


def bind_command_fields(fields: "dict[str, Any]") -> "Token[dict[str, Any] | None]":
    """Make ``fields`` the command identity of the SDK records written in
    this context until :func:`reset_command_fields` is called with the
    returned token."""
    return _current_command.set(dict(fields))


def reset_command_fields(token: "Token[dict[str, Any] | None]") -> None:
    """Undo :func:`bind_command_fields`.

    Never raises: a token made in another context (a coroutine finalized
    elsewhere) or already used is left alone, so the exception the handler
    run is ending with is not replaced by this one."""
    try:
        _current_command.reset(token)
    except (ValueError, RuntimeError):
        pass


# The broker connections whose outages the SDK reports itself (one WARNING
# when the connection is lost, one INFO when it is back). Each watcher has
# ``reports_broker_record(kind, connection) -> bool``; see
# ``broker_record_reported``. Weak: a transport that is gone drops out.
_broker_outage_watchers: "weakref.WeakSet[Any]" = weakref.WeakSet()


def watch_broker_outages(watcher: Any) -> None:
    """Register a transport that reports the outages of its broker
    connection in the SDK log."""
    _broker_outage_watchers.add(watcher)


def unwatch_broker_outages(watcher: Any) -> None:
    """Remove a transport registered with :func:`watch_broker_outages`."""
    _broker_outage_watchers.discard(watcher)


def broker_record_reported(kind: str, connection: Any) -> bool:
    """True when a transport reports, in the SDK's own records, the event a
    client-library record about ``connection`` describes: ``"close"`` (the
    broker closed the connection; the SDK logs its own WARNING for it),
    ``"reconnect"`` (a reconnect attempt during an outage the SDK has
    reported and not yet reported as over) or ``"consumer_cancel"`` (the
    broker cancelled a consumer; ``connection`` is then the record's
    ``(consumer tag, channel)`` pair, and the SDK logs its own ERROR for a
    cancel of its command consumer). Never raises."""
    try:
        watchers = list(_broker_outage_watchers)
    except Exception:  # pragma: no cover - a set changed while copied
        return False
    for watcher in watchers:
        try:
            if watcher.reports_broker_record(kind, connection):
                return True
        except Exception:
            continue
    return False


class CommandContextFilter(logging.Filter):
    """Adds the running command's identity (``correlation_id``,
    ``message_id``, ``command_name``, ``trace_id``, ``idempotency_key``,
    ``job_id``) to a record written while its handler runs, so a record of
    a lower layer (a blob call's ``Blob not found``) can be tied to its
    command. A field the record already carries is kept."""

    def filter(self, record: logging.LogRecord) -> bool:
        fields = _current_command.get()
        if fields:
            for key, value in fields.items():
                if key not in record.__dict__:
                    setattr(record, key, value)
        return True


def setup_logging(
    log_level: str = "INFO",
    log_format: str = "json",
    service_name: str | None = None,
) -> None:
    """
    Configure structured logging for the SDK.

    Args:
        log_level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        log_format: Format (json or text)
        service_name: Service name to add to all logs

    Example:
        setup_logging(log_level="DEBUG", log_format="text", service_name="my_service")
    """
    # Get root logger for kbm_ledsas_sdk
    logger = logging.getLogger("kbm_ledsas_sdk")
    logger.setLevel(getattr(logging, log_level.upper()))

    # Remove existing handlers
    logger.handlers.clear()

    # Create console handler
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(getattr(logging, log_level.upper()))

    # Set formatter based on format
    formatter: logging.Formatter
    if log_format == "json":
        formatter = JSONFormatter()
    else:
        formatter = TextFormatter()

    # Secrets are masked on the way out as well (handler-level, so it
    # covers the records of every child logger, including one that has no
    # filter of its own); the SDK modules' loggers mask them already.
    handler.addFilter(SecretMaskFilter())
    # The running command's identity on every SDK record written inside
    # its handler (the blob layer's records included).
    handler.addFilter(CommandContextFilter())

    # Attach the service-name filter to the HANDLER (not the logger).
    # Logger-level filters only fire on records originated at that exact
    # logger; handler-level filters fire on every record that reaches
    # the handler, including those propagated up from child loggers
    # (``kbm_ledsas_sdk.amqp.consumer``, ``kbm_ledsas_sdk.blob.azure_client``,
    # etc.). That's the behaviour callers expect from "tag every SDK
    # log with my service name."
    if service_name:
        handler.addFilter(ServiceNameFilter(service_name))
    global _process_service_name
    _process_service_name = service_name or None

    handler.setFormatter(formatter)
    logger.addHandler(handler)

    # Don't propagate to root logger
    logger.propagate = False


# Marks the last-resort handler install_root_handler sets.
_LAST_RESORT_MARK = "_kbm_ledsas_last_resort"


class _StderrHandler(logging.Handler):
    """Writes each record as one line to the ``sys.stderr`` of the moment
    (looked up for each record, as Python's own last-resort handler does),
    so a later redirection of stderr is followed."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = sys.stderr
            stream.write(self.format(record) + "\n")
            stream.flush()
        except RecursionError:  # pragma: no cover - as logging.StreamHandler
            raise
        except Exception:
            self.handleError(record)


class _WarningsFallback(logging.Handler):
    """On the ``py.warnings`` logger: hands the record of a Python warning
    to the last-resort handler when no handler of the application takes it.

    ``logging.captureWarnings(True)`` gives ``py.warnings`` a ``NullHandler``
    when it has none, so Python never hands a warning to its last resort.
    This handler stands in for that ``NullHandler``; a handler the
    application adds (to ``py.warnings``, a parent or the root logger, at
    any time) takes the record instead, so it is never written twice."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        logger: logging.Logger | None = logging.getLogger(record.name)
        while logger is not None:
            for handler in logger.handlers:
                if handler is self or isinstance(handler, (logging.NullHandler, _WarningsFallback)):
                    continue
                return  # the application's own handler takes the record
            if not logger.propagate:
                break
            logger = logger.parent
        last = logging.lastResort
        if last is not None and record.levelno >= last.level:
            last.handle(record)


def _is_python_last_resort(handler: object) -> bool:
    """True when ``handler`` is Python's own last-resort handler (the one
    that writes the bare message), or one ``install_root_handler`` set."""
    if getattr(handler, _LAST_RESORT_MARK, False):
        return True
    default = getattr(logging, "_defaultLastResort", None)
    if default is not None and handler is default:
        return True
    stdlib_class = getattr(logging, "_StderrHandler", None)
    return isinstance(stdlib_class, type) and type(handler) is stdlib_class


def install_root_handler(
    log_format: str = "json",
    service_name: str | None = None,
) -> bool:
    """Write the records no handler takes, and Python warnings, in the SDK's
    log format, when the application has not configured logging itself.

    When the root logger has no handler (the application did not call
    ``logging.basicConfig`` or add a handler to the root logger), Python's
    last-resort handler (``logging.lastResort``, which writes only the
    message of a WARNING or higher record that no handler takes) is
    replaced with one that writes in the SDK's format (``log_format``: json
    or text) to stderr, and Python warnings are routed through logging
    (``logging.captureWarnings(True)``; ``py.warnings`` gets a handler
    that passes a warning on to that last resort when no handler of the
    application takes it, see ``_WarningsFallback``). The records of the
    asyncio event loop ("Task exception was never retrieved", with its
    traceback in the record), of the client libraries, of the application's
    loggers that have no handler and of warnings then go out in that format,
    one per line, instead of as plain multi-line text.

    Which records come out is unchanged: those at WARNING or higher that
    their logger's level lets through and that no handler takes. A logger
    the application gave a handler of its own is written by that handler
    only, so no record is written twice; INFO records still need a logging
    configuration of the application's own. A ``logging.basicConfig(...)``
    called later still configures the root logger, and from then on the
    last resort is not used. Nothing is changed when the root logger
    already has a handler, or when the application replaced
    ``logging.lastResort`` itself.

    Returns:
        True when the SDK's handler is now the last resort.
    """
    if logging.getLogger().handlers:
        return False
    if not _is_python_last_resort(logging.lastResort):
        return False
    handler = _StderrHandler(logging.WARNING)
    handler.setFormatter(JSONFormatter() if log_format == "json" else TextFormatter())
    # The records it writes come from other code (the event loop, the
    # client libraries): the secrets they quote are masked.
    handler.addFilter(SecretMaskFilter())
    if service_name:
        handler.addFilter(ServiceNameFilter(service_name))
    setattr(handler, _LAST_RESORT_MARK, True)
    logging.lastResort = handler
    warnings_logger = logging.getLogger("py.warnings")
    if not any(isinstance(h, _WarningsFallback) for h in warnings_logger.handlers):
        # Before captureWarnings, which adds a NullHandler only when the
        # logger has no handler.
        warnings_logger.addHandler(_WarningsFallback())
    logging.captureWarnings(True)
    return True


class ServiceNameFilter(logging.Filter):
    """
    Logging filter that adds service_name to all log records.
    """

    def __init__(self, service_name: str):
        """Initialize with service name."""
        super().__init__()
        self.service_name = service_name

    def filter(self, record: logging.LogRecord) -> bool:
        """Add service_name to record."""
        record.service_name = self.service_name
        return True


def json_log_formatter(datefmt: str | None = None) -> logging.Formatter:
    """Return the SDK's JSON log formatter for use on YOUR OWN handlers.

    The canonical handler-logging guidance — put structured fields in
    ``extra={...}``, never interpolate caller-controlled values into the
    message string — is invisible under ``logging.basicConfig``'s percent
    format, which never renders ``extra=`` fields. Attach this formatter
    to your own handler to see them, in the same output shape as the
    SDK's own loggers in ``KBM_LEDSAS_LOG_FORMAT=json`` mode:

        import logging
        import kbm_ledsas_sdk

        handler = logging.StreamHandler()
        handler.setFormatter(kbm_ledsas_sdk.json_log_formatter())
        logging.basicConfig(level=logging.INFO, handlers=[handler])

    Args:
        datefmt: Optional strftime format for the ``timestamp`` field.
            It overrides the default UTC ISO 8601 format with
            milliseconds and a ``Z`` suffix (``2026-10-14T05:43:15.123Z``):
            the timestamp is then formatted by ``logging.Formatter``
            (local time, no milliseconds unless the format asks for
            them). Leave it unset to keep UTC timestamps.

    Returns:
        A ``logging.Formatter`` that emits one JSON object per record,
        including every caller-supplied ``extra={...}`` key. The broker
        URL and the storage connection string of the configuration are
        written ``**redacted**`` (in a field, inside ``dict(config)``, or
        as a message argument) and the configured secrets ``***``. Once a
        ``ServiceApp`` runs, a record without a ``service_name`` field (a
        client library's, your own) gets the service's name, as the SDK's
        own records do.

    Raises:
        TypeError: ``datefmt`` is not a ``str`` (or None). Every record
            would otherwise fail to format and be dropped.
    """
    if datefmt is not None and not isinstance(datefmt, str):
        from ..models.errors import ArgumentTypeError

        raise ArgumentTypeError(
            "json_log_formatter(datefmt=...): datefmt is a strftime format "
            f"string (or None), got {type(datefmt).__name__}"
        )
    formatter = JSONFormatter(datefmt=datefmt)
    formatter._stamp_service_name = True
    return formatter


def get_logger(name: str) -> logging.Logger:
    """
    Get logger with SDK namespace.

    Args:
        name: Logger name (will be prefixed with kbm_ledsas_sdk.)

    Returns:
        Logger instance

    Example:
        logger = get_logger("handler.ProcessDataset")
        # Creates logger: kbm_ledsas_sdk.handler.ProcessDataset
    """
    return logging.getLogger(f"kbm_ledsas_sdk.{name}")


class ContextAdapter(logging.LoggerAdapter[logging.Logger]):
    """
    Logger adapter that adds context fields to all log records.

    Useful for adding correlation_id, trace_id, etc. to all logs within a scope.

    Example:
        logger = get_logger("handler")
        ctx_logger = ContextAdapter(logger, {"correlation_id": "abc-123"})
        ctx_logger.info("Processing command")
        # Logs will include correlation_id field
    """

    def process(
        self, msg: Any, kwargs: MutableMapping[str, Any]
    ) -> "tuple[Any, MutableMapping[str, Any]]":
        """Add context to log record."""
        # Add context fields to 'extra'
        extra = kwargs.get("extra", {})
        extra.update(self.extra or {})
        kwargs["extra"] = extra
        return msg, kwargs
