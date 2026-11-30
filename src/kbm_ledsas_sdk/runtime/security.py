"""
Transport-security helpers shared by config and transport layers.

Lives here (rather than under ``transport/``) so ``runtime/config.py``
can call ``check_transport_security`` during config validation —
*before* any blob/AMQP client is constructed. Running the check at
config-load avoids ~7 INFO lines of half-built transport state
preceding the actual ERROR.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import logging
import os
import re
from urllib.parse import parse_qsl, urlparse

from kbm_ledsas_sdk.utils.logging import (
    _userinfo_end,
    host_is_ambiguous,
    mask_url_secrets,
    masked_logger,
    url_fragment_pattern,
)

logger: logging.Logger = masked_logger(__name__)


class RedactedStr(str):
    """A credential-bearing setting (the broker URL, the storage connection
    string): the value itself everywhere a string is used (``str()``,
    comparisons, the client libraries), but ``repr()`` - and so every
    display path built on it: ``vars()`` / ``__dict__`` reprs, ``pprint``,
    rich's ``inspect`` and pretty-printing, debugger variable views - shows
    ``'**redacted**'``."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "'**redacted**'"


def redacted(value: str | None) -> str | None:
    """``value`` as a :class:`RedactedStr` (None stays None)."""
    if value is None or isinstance(value, RedactedStr):
        return value
    return RedactedStr(value)


# Hosts that don't need TLS — credentials never leave the local box.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})

# Operator escape hatch: set to a true value (see parse_bool_env below) to
# downgrade the SDK's refusal of ``amqp://`` to non-loopback hosts from
# a hard error to a WARNING. Used by deployments that terminate TLS in
# an upstream proxy (e.g. an in-cluster service mesh).
ALLOW_INSECURE_AMQP_ENV = "KBM_LEDSAS_ALLOW_INSECURE_AMQP"

# Non-loopback hosts whose cleartext acknowledgment was already logged in
# this process (the check runs at config load and again at connect time).
_insecure_hosts_acknowledged: set[str] = set()


def _strip_surrounding_quotes(value: str | None) -> str | None:
    """Strip a single matched pair of surrounding quotes from a value.

    ``docker run --env-file`` (unlike compose's dotenv parser and the
    shell ``set -a; source .env`` path) performs NO quote stripping, so a
    ``.env`` line written ``KBM_LEDSAS_RABBITMQ_URL="amqp://..."`` — the
    quoting the shell-source path requires — reaches the process with the
    literal double quotes still attached. Left intact, the quoted scheme
    no longer parses as ``amqp://`` (yarl yields ``scheme=''``), which both
    breaks the connection with a confusing late error AND silently bypasses
    the cleartext-AMQP refusal in :func:`check_transport_security`. We
    normalize by removing one matched pair of surrounding ``"`` or ``'``
    so both env-delivery styles behave identically. Only a symmetric pair
    is stripped, so a credential that legitimately contains a quote on one
    side is left untouched.
    """
    if value is None:
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _read_env(name: str, default: str | None = None) -> str | None:
    """Read a ``KBM_LEDSAS_*`` variable the same way however it was set.

    Surrounding whitespace (a trailing carriage return from a Windows
    ``.env`` file, a newline from a secret file) and ONE matched pair of
    surrounding quotes are removed. ``docker run --env-file`` passes quotes
    through verbatim, while the shell ``set -a; . ./.env`` path removes
    them, so ``KBM_LEDSAS_LOG_LEVEL="INFO"`` gives ``INFO`` either way.
    Returns ``default`` when the variable is unset. Every reader of a
    ``KBM_LEDSAS_*`` variable uses this (``SDKConfig.from_env`` through
    ``config._env``, the cleartext-AMQP acknowledgment below, and the
    service's early ``KBM_LEDSAS_DEBUG`` / log-format reads).
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    return _strip_surrounding_quotes(raw.strip()).strip()


# An inline "# comment" in a setting's value: a '#' at the start or after
# whitespace (``KBM_LEDSAS_LOG_LEVEL=INFO  # default`` in an env file read
# by ``docker run --env-file``, which passes the rest of the line through
# verbatim).
_INLINE_COMMENT_IN_VALUE = re.compile(r"(?:^|\s)#")
# Appended to the refusal of a setting whose value looks like it carries
# one (the same words for every setting).
INLINE_COMMENT_HINT = (
    "the value holds an inline '#' comment, which is read as part of the "
    "value; put the comment on a line of its own"
)


def inline_comment_hint(raw: object) -> str:
    """``": " + INLINE_COMMENT_HINT`` when ``raw`` (a setting's value)
    looks like it carries an inline ``# comment``, else ``""``. The value
    itself is never part of the text."""
    if isinstance(raw, str) and _INLINE_COMMENT_IN_VALUE.search(raw):
        return f": {INLINE_COMMENT_HINT}"
    return ""


# The accepted boolean spellings, as (true, false) pairs: the parser and
# its error message are both built from this one table.
_BOOL_SPELLINGS = (
    ("true", "false"),
    ("1", "0"),
    ("yes", "no"),
    ("on", "off"),
    ("t", "f"),
    ("y", "n"),
)
_TRUTHY_BOOL_VALUES = frozenset(true for true, _ in _BOOL_SPELLINGS)
_FALSY_BOOL_VALUES = frozenset(false for _, false in _BOOL_SPELLINGS)
# "1/0, yes/no, on/off, t/f and y/n"
_OTHER_BOOL_SPELLINGS = ", ".join(
    f"{true}/{false}" for true, false in _BOOL_SPELLINGS[1:-1]
) + " and {}/{}".format(*_BOOL_SPELLINGS[-1])


def parse_bool_env(name: str, default: bool = False) -> bool:
    """Read a boolean ``KBM_LEDSAS_*`` setting, refusing any other value.

    ``1``, ``true``, ``yes``, ``on``, ``t``, ``y`` are true and ``0``,
    ``false``, ``no``, ``off``, ``f``, ``n`` false (any letter case; read
    with :func:`_read_env`, so surrounding whitespace and quotes are
    removed). Unset or empty gives ``default``. Any other value (a typo
    such as ``ture``) raises ValueError naming the variable: guessing would
    silently turn a setting off that the operator meant to turn on, or the
    other way round.
    """
    raw = _read_env(name)
    if raw is None or raw == "":
        return default
    value = raw.lower()
    if value in _TRUTHY_BOOL_VALUES:
        return True
    if value in _FALSY_BOOL_VALUES:
        return False
    raise ValueError(
        f"{name}={raw[:40]!r} is not a boolean (use true or false; "
        f"{_OTHER_BOOL_SPELLINGS} are accepted too, in any letter case)"
        f"{inline_comment_hint(raw)}"
    )


def _is_truthy(value: str | None) -> bool:
    """True for one of the true tokens of :func:`parse_bool_env`.

    ``1``, ``true``, ``yes``, ``on``, ``t``, ``y`` (any letter case) give
    True; anything else gives False. It does not check a setting: the
    boolean settings are read with :func:`parse_bool_env`, which refuses a
    value that is not a boolean. This helper only reads a value that was
    already checked, or a built-in default.
    """
    if value is None:
        return False
    return value.strip().lower() in _TRUTHY_BOOL_VALUES


def scrub_url_credentials(url: str) -> str:
    """Return ``url`` as it may be logged: the userinfo (user:password)
    replaced by ``***:***``, every value of the query string by ``***``
    (``amqp://host/?heartbeat=***&password=***``) and the fragment by
    ``***``; the scheme, host, port and path (the virtual host) are kept.

    Used to log connection URLs without leaking credentials. The URL is
    read as text (see ``mask_url_secrets``), so it fails closed: a URL no
    parser accepts (an out-of-range port, unmatched brackets, no scheme)
    is masked the same way, and anything that is not text is replaced by a
    placeholder.
    """
    if not isinstance(url, str):
        return "<unreadable URL>"
    try:
        return mask_url_secrets(url)
    except Exception:  # pragma: no cover - never return the input unmasked
        return "<unreadable URL>"


# The configuration error for a broker URL whose user name, password or
# host holds an unencoded backslash, when the client library installed here
# refuses it (see _client_library_refuses_backslash): names the fix and no
# part of the URL. The SDK refuses it first, with a text that says what to
# do; the outcome is the same (the start fails either way).
BACKSLASH_REFUSED_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL contains an unencoded backslash in its user "
    "name, password or host, which the installed client library refuses. "
    "Percent-encode it in the credentials ('\\' -> %5C), e.g. with "
    "urllib.parse.quote(password, safe='')."
)

# The error when the transport starts with a broker URL the installed AMQP
# client library cannot read (its URL reader refuses it): names the usual
# causes and the fix, and no part of the URL (the library's own error text
# can quote the URL, so it is never passed on). Earlier releases failed at
# the same point, with the library's error.
CLIENT_LIBRARY_REFUSED_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL cannot be read by the AMQP client library, so "
    "no connection can be made. Check the host and the port, and "
    "percent-encode the user name and password, e.g. with "
    "urllib.parse.quote(password, safe='')."
)

_backslash_warned = False
# Said once per process when the installed client library accepts such a
# URL: it connects today, but a future release of the SDK refuses it.
# Names the fix and no part of the URL.
BACKSLASH_IN_AUTHORITY_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL contains an unencoded backslash in its user "
    "name, password or host. The installed client library accepts it, but "
    "a future release of the SDK will refuse it. Percent-encode it in the "
    "credentials ('\\' -> %5C), e.g. with urllib.parse.quote(password, "
    "safe='')."
)

# Synthetic URLs (no part of any configured value) the backslash probe
# gives the client library's URL reader: one with a backslash in the
# password, one with a backslash in the host (built from parts: they are
# not examples of a broker URL).
_BACKSLASH_PROBES = {
    "userinfo": "amqp://u:" + "a\\b" + "@127.0.0.1:5672/",
    "host": "amqp://u:" + "p" + "@a\\b:5672/",
}


def _client_library_refuses_backslash(where: str) -> bool:
    """True when the AMQP client library installed here refuses a broker
    URL with a backslash in the user info (``where="userinfo"``) or in the
    host (``where="host"``): its own URL reader (``make_url``, which its
    connect calls) is given a synthetic URL, never the configured one.
    Recent versions of its URL parser refuse both; some older versions
    accept them. False when the client library is not installed."""
    try:
        from aio_pika.connection import make_url
    except ImportError:
        return False
    try:
        make_url(_BACKSLASH_PROBES[where])
    except (ValueError, TypeError):
        return True
    except Exception:  # pragma: no cover - any other failure: not a refusal
        return False
    return False


def url_authority(url: str) -> str:
    """The part of ``url`` between ``scheme://`` and the first ``/``,
    ``?`` or ``#`` (the user info and the host); ``""`` without ``://``."""
    rest = url.split("://", 1)[1] if "://" in url else ""
    return re.split(r"[/?#]", rest, maxsplit=1)[0]


# The characters that end the user info and host part of a URL.
_AUTHORITY_END = re.compile(r"[/?#]")


def _client_library_installed() -> bool:
    """True when the AMQP client library (the ``aio_pika`` package) is
    installed; False only when it is absent (a wheel that does not use it).
    A failure of the lookup itself counts as installed (fail closed: the
    URL is then judged by the library's reader, and a reader that cannot be
    used reads no host)."""
    try:
        return importlib.util.find_spec("aio_pika") is not None
    except Exception:  # pragma: no cover - a broken import system
        return True


def client_library_host(url: str) -> str | None:
    """The host the AMQP client library connects to for ``url``, as its own
    URL reader (``make_url``, which its connect calls) reads it, in lower
    case and without brackets; None when that reader refuses the URL, finds
    no host, or cannot be imported or called although the library is
    installed (fail closed: no host counts as a host on this machine).
    Every decision the SDK makes about the broker's host (the cleartext
    refusal, the loopback checks, a host a text names, the name lookup
    after a failed connect) uses this host, so a URL whose credentials hold
    an unencoded '@', '/', '?' or '#' can never look like a loopback URL to
    the SDK while the library connects elsewhere. Only when the library is
    not installed at all is the standard library's reading used. Never
    raises, and no text it produces holds any part of the URL."""
    if not isinstance(url, str):
        return None
    try:
        if _client_library_installed():
            try:
                from aio_pika.connection import make_url
            except ImportError:
                return None  # installed, but its reader cannot be imported
            host = make_url(url).host
        else:
            host = urlparse(url).hostname
    except Exception:
        return None
    if not isinstance(host, str) or not host:
        return None
    return host.strip("[]").lower()


def _client_library_refuses(url: str) -> bool:
    """True when the AMQP client library is installed and its URL reader
    finds no host in ``url`` (it refuses the URL, or cannot be used): a
    connection with it would fail, as it did in earlier releases, at the connect."""
    return _client_library_installed() and client_library_host(url) is None


def _standard_library_host(url: str) -> str:
    """The host of ``url`` as the standard library reads it (the reading of
    the start check of earlier releases), lower case; "" when there is
    none. Used only for a URL the client library refuses, which is refused
    when the transport starts."""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def broker_url_is_ambiguous(url: str) -> bool:
    """True when the host of ``url`` cannot be told apart from its
    credentials, decided on the text as written (no parser involved): an
    ``@`` anywhere after the first ``/``, ``?`` or ``#`` that follows
    ``scheme://``, or more than one ``@`` before it.

    That is what a user name or password holding an unencoded ``@``,
    ``/``, ``?`` or ``#`` looks like (``amqp://user:pa@ss/wo#rd@host/``):
    a parser would take part of the password for the host, the virtual
    host, the query or the fragment. A URL whose credentials are
    percent-encoded never matches; an ``@`` in a virtual host or a query
    value matches too, and is written ``%40`` there.

    Such a URL is refused at start where an earlier release refused it too
    (see :func:`_userinfo_holds_url_delimiters`), and as a cleartext
    ``amqp://`` URL to a host that is not on this machine; any other one is
    used as the client library reads it, with one WARNING per process
    (``AMBIGUOUS_URL_WARNING_TEXT``) that says a future release refuses it."""
    if not isinstance(url, str) or "://" not in url:
        return False
    # The rule the masking applies too (a URL it masks as
    # "scheme://***:***@<host withheld>"), so both decide the same.
    return host_is_ambiguous(url.split("://", 1)[1])


# The configuration error for an ambiguous broker URL (see
# broker_url_is_ambiguous) that is refused at start: one whose user info,
# as far as the first '/', holds an '@', '#' or '?' (refused by every
# release; see _userinfo_holds_url_delimiters), or one whose port cannot be
# read. Names the cause and the fix, and no part of the URL (not the host as
# read either: it may be part of the password).
AMBIGUOUS_URL_REFUSED_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL cannot be read safely: it holds an '@' after "
    "a '/', '?' or '#', or more than one '@' before the host. That is what "
    "a user name or password with an unencoded '@', '/', '?' or '#' looks "
    "like, and part of the password would be read as the host. "
    "Percent-encode these characters in the user name and password "
    "('@' -> %40, '/' -> %2F, '?' -> %3F, '#' -> %23, ':' in a user name "
    "-> %3A), e.g. with urllib.parse.quote(password, safe=''); write an "
    "'@' in the virtual host or the query as %40 too."
)

_ambiguous_url_warned = False
# Said once per process for an ambiguous broker URL that is used (see
# broker_url_is_ambiguous): names the cause, the upcoming refusal and the
# fix, and no part of the URL.
AMBIGUOUS_URL_WARNING_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL holds an '@' after a '/', '?' or '#'. That is "
    "what a user name or password with an unencoded '@', '/', '?' or '#' "
    "looks like, and part of the password may be read as the host. The URL "
    "is used as the AMQP client library reads it, but a future release of "
    "the SDK will refuse it at start. Percent-encode these characters in "
    "the user name and password ('@' -> %40, '/' -> %2F, '?' -> %3F, '#' -> "
    "%23, ':' in a user name -> %3A), e.g. with urllib.parse.quote(password, "
    "safe=''); write an '@' in the virtual host or the query as %40 too."
)

# The configuration error for an ambiguous ``amqp://`` URL whose host (as
# the client library reads it) is not on this machine: the cleartext
# refusal, naming no host (the host as read may be part of the password)
# and not suggesting the cleartext acknowledgment.
AMBIGUOUS_CLEARTEXT_REFUSED_TEXT = (
    "amqp:// to a non-loopback host would transmit credentials in "
    "cleartext, and KBM_LEDSAS_RABBITMQ_URL holds an '@' after a '/', '?' "
    "or '#', so part of the password may be read as the host (the host is "
    "not named). Use amqps:// for a remote broker, and percent-encode the "
    "user name and password ('@' -> %40, '/' -> %2F, '?' -> %3F, '#' -> "
    "%23), e.g. with urllib.parse.quote(password, safe='')."
)

_ambiguous_cleartext_acknowledged = False
# The cleartext acknowledgment for such a URL (KBM_LEDSAS_ALLOW_INSECURE_AMQP
# set), once per process: names no host.
AMBIGUOUS_CLEARTEXT_ACKNOWLEDGED_TEXT = (
    "amqp:// to a non-loopback host (not named: the URL's credentials may "
    "hold an unencoded character) — credentials transit in cleartext. "
    "KBM_LEDSAS_ALLOW_INSECURE_AMQP acknowledged; proceeding."
)


def _userinfo_holds_url_delimiters(url: str) -> bool:
    """True when the user info of ``url``, read up to the first ``/`` after
    ``scheme://`` and cut at the last ``@`` before it, holds an ``@``, ``#``
    or ``?``: the rule by which every earlier release refused a broker URL
    whose credentials were written unencoded (``amqp://u:p@q@host/``,
    ``amqp://u:p#q@host/``, ``amqp://u:p@host?x=a@b``). Such a URL stays
    refused at start (``AMBIGUOUS_URL_REFUSED_TEXT``)."""
    rest = url.split("://", 1)[1] if "://" in url else ""
    authority = rest.split("/", 1)[0]
    if "@" not in authority:
        return False
    userinfo = authority.rsplit("@", 1)[0]
    return "@" in userinfo or "#" in userinfo or "?" in userinfo


# Characters a user name or password must not hold unencoded: the ASCII
# control characters that count as whitespace (every release refused those
# at start). Refused (USERINFO_UNSAFE_REFUSED_TEXT).
_USERINFO_UNSAFE = frozenset(chr(i) for i in range(0x20) if chr(i).isspace())
# A square bracket in a user name or password: refused when the transport
# starts (USERINFO_UNSAFE_REFUSED_TEXT, check_client_library_reads) when the
# client library cannot read the URL (it refuses it outright unless the host
# is an IPv6 address in brackets, where it reads it); otherwise used with
# the WARNING below.
_USERINFO_BRACKETS = frozenset("[]")
# Characters a user name or password should not hold unencoded, used with
# one WARNING per process (USERINFO_UNSAFE_WARNING_TEXT): a quote, an angle
# bracket or a square bracket (a text quoting the URL ends it there) and
# the other ASCII control characters. A future release of the SDK refuses
# them.
_USERINFO_UNSAFE_WARNED = (
    frozenset("\"'<>[]") | frozenset(chr(i) for i in range(0x20) if not chr(i).isspace()) | {"\x7f"}
)

_userinfo_unsafe_warned = False
# Said once per process for such a user name or password: names the
# upcoming refusal and the fix, and no part of the URL.
USERINFO_UNSAFE_WARNING_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL holds an unencoded quote, angle bracket, square "
    "bracket or control character in its user name or password. The URL is "
    "used as the AMQP client library reads it, but a future release of the "
    "SDK will refuse it at start. Percent-encode it ('\"' -> %22, \"'\" -> "
    "%27, '<' -> %3C, '>' -> %3E, '[' -> %5B, ']' -> %5D, a control "
    "character -> %00 to %1F, or %7F), e.g. with urllib.parse.quote(password, "
    "safe='')."
)

# The configuration error for a broker URL whose user name or password
# holds a whitespace control character, or a square bracket the client
# library cannot read: names the fix and no part of the URL.
USERINFO_UNSAFE_REFUSED_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL holds an unencoded quote, angle bracket, square "
    "bracket or control character in its user name or password. "
    "Percent-encode it ('\"' -> %22, \"'\" -> %27, '<' -> %3C, '>' -> %3E, "
    "'[' -> %5B, ']' -> %5D), e.g. with urllib.parse.quote(password, safe='')."
)


# The configuration error for a broker URL whose host holds a square
# bracket other than around an IPv6 address ("[::1]", "[::1]:5672"): text
# after the closing bracket that is not a port, a lone bracket, or brackets
# around something that is not an IPv6 address. Some Python versions read
# "[::1]x" as the loopback host "::1" while the client library refuses the
# URL, so the SDK decides on the text. Names no part of the URL.
BRACKETED_HOST_REFUSED_TEXT = (
    "KBM_LEDSAS_RABBITMQ_URL has a host with square brackets that is not an "
    "IPv6 address in brackets, optionally followed by ':' and a port (for "
    "example [::1]:5672). Write an IPv6 host as [address]; a '[' or ']' in "
    "the user name or password is written %5B / %5D."
)


def _bracketed_host_problem(host: str) -> bool:
    """True when ``host`` (the part of a URL's authority after its user info)
    holds a square bracket anywhere except as ``[IPv6 address]`` at its
    start, followed by nothing or by ``:`` (the port, checked later). The
    address may carry a zone (``%25en0``); an IPvFuture literal
    (``[v1.x]``) is accepted as the client library accepts it."""
    if "[" not in host and "]" not in host:
        return False
    if not host.startswith("["):
        return True
    close = host.find("]")
    if close == -1:
        return True
    after = host[close + 1 :]
    if after and not after.startswith(":"):
        return True
    if "[" in host[1:] or "]" in after:
        return True
    literal = host[1:close]
    if re.fullmatch(r"[vV][0-9A-Fa-f]+\.[A-Za-z0-9._~!$&'()*+,;=:-]+", literal):
        return False
    address = literal.split("%", 1)[0]
    try:
        ipaddress.IPv6Address(address)
    except ValueError:
        return True
    return False


def check_url_userinfo_encoding(url: str) -> None:
    """Refuse, when the settings are read, a broker URL whose credentials
    cannot be read, decided on the text as written; the same URLs earlier
    releases refused at that point (a URL only the client library refuses
    is refused when the transport starts, see
    :func:`check_client_library_reads`).

    Refused, each with a constant text that names the fix and no part of
    the URL:

    - a user info (read up to the first ``/``) holding an unencoded ``@``,
      ``#`` or ``?`` (see :func:`_userinfo_holds_url_delimiters`;
      ``AMBIGUOUS_URL_REFUSED_TEXT``): in a URL these characters end the
      user info or start the fragment / query, so the parser would read
      part of the password as the host. Every earlier release refused it;
    - a user name or password holding a whitespace control character
      (``USERINFO_UNSAFE_REFUSED_TEXT``; earlier releases refused any
      whitespace).

    An unencoded backslash in the user name, the password or the host gets
    one WARNING per process (``BACKSLASH_IN_AUTHORITY_TEXT``) when the
    installed client library accepts it; when it refuses it, the transport
    start refuses it (``BACKSLASH_REFUSED_TEXT``). A backslash in the
    virtual host, the query or the fragment is not reported.

    Any other ambiguous URL (an ``@`` after the first ``/``, ``?`` or
    ``#``; see :func:`broker_url_is_ambiguous`) and a user name or password
    holding a quote, an angle bracket, a square bracket the client library
    reads, or another control character are not refused:
    :func:`check_transport_security` uses them, with one WARNING each,
    unless the cleartext check refuses the URL.
    """
    rest = url.split("://", 1)[1] if "://" in url else ""
    if not rest:
        return
    if _userinfo_holds_url_delimiters(url):
        raise ValueError(AMBIGUOUS_URL_REFUSED_TEXT)
    authority = url_authority(url)
    userinfo, at, host = authority.rpartition("@")
    if at and any(c in _USERINFO_UNSAFE for c in userinfo):
        raise ValueError(USERINFO_UNSAFE_REFUSED_TEXT)
    if "\\" not in authority or _backslash_refused_by_library(authority):
        return
    global _backslash_warned
    if not _backslash_warned:
        _backslash_warned = True
        logger.warning(BACKSLASH_IN_AUTHORITY_TEXT)


def _backslash_refused_by_library(authority: str) -> bool:
    """True when ``authority`` (user info and host) holds a backslash where
    the installed client library refuses one (see
    :func:`_client_library_refuses_backslash`)."""
    userinfo, at, host = authority.rpartition("@")
    places = []
    if at and "\\" in userinfo:
        places.append("userinfo")
    if "\\" in host:
        places.append("host")
    return any(_client_library_refuses_backslash(place) for place in places)


def check_client_library_reads(url: str) -> None:
    """Refuse, when the transport starts and before it connects, a broker
    URL the installed AMQP client library cannot read: earlier releases failed at
    that point too, with the library's own error, which can quote the URL.
    The settings accept such a URL, as earlier releases did (a service that never
    connects, such as one with the test transport, behaves as before).
    Each refusal is a constant text that names the fix and no part of the
    URL: a square bracket in the user name or password
    (``USERINFO_UNSAFE_REFUSED_TEXT``), a host with square brackets that are
    not ``[IPv6 address]`` optionally followed by ``:port``
    (``BRACKETED_HOST_REFUSED_TEXT``; where the library reads such a host,
    earlier releases used it, and so does this one: every host decision is the
    library's reading), an unencoded backslash in the user
    name, the password or the host (``BACKSLASH_REFUSED_TEXT``), and any
    other URL the library refuses (``CLIENT_LIBRARY_REFUSED_TEXT``). Does
    nothing when the client library is not installed."""
    if not isinstance(url, str) or "://" not in url or not _client_library_installed():
        return
    authority = url_authority(url)
    userinfo, at, host = authority.rpartition("@")
    refused = _client_library_refuses(url)
    if at and refused and not _USERINFO_BRACKETS.isdisjoint(userinfo):
        raise ValueError(USERINFO_UNSAFE_REFUSED_TEXT)
    if refused and _bracketed_host_problem(host):
        raise ValueError(BRACKETED_HOST_REFUSED_TEXT)
    if "\\" in authority and _backslash_refused_by_library(authority):
        raise ValueError(BACKSLASH_REFUSED_TEXT)
    if refused:
        raise ValueError(CLIENT_LIBRARY_REFUSED_TEXT)


def _userinfo_holds_warned_characters(url: str) -> bool:
    """True when the user name or password of ``url`` (the user info as the
    client library reads it: up to the first ``/``, ``?`` or ``#``, cut at
    its last ``@``) holds an unencoded quote, angle bracket, square bracket
    or a control character that is not whitespace (see
    ``_USERINFO_UNSAFE_WARNED``)."""
    userinfo, at, _host = url_authority(url).rpartition("@")
    return bool(at) and any(c in _USERINFO_UNSAFE_WARNED for c in userinfo)


def _warn_upcoming_refusals(url: str) -> None:
    """The WARNINGs for a broker URL that is used but that a future release
    of the SDK refuses: one per process each for an ambiguous URL
    (``AMBIGUOUS_URL_WARNING_TEXT``) and for a quote, angle bracket, square
    bracket or control character in the user name or password
    (``USERINFO_UNSAFE_WARNING_TEXT``). Constant texts: no part of the URL."""
    global _ambiguous_url_warned, _userinfo_unsafe_warned
    if _client_library_refuses(url):
        return  # refused when the transport starts (check_client_library_reads)
    if not _ambiguous_url_warned and broker_url_is_ambiguous(url):
        _ambiguous_url_warned = True
        logger.warning(AMBIGUOUS_URL_WARNING_TEXT)
    if not _userinfo_unsafe_warned and _userinfo_holds_warned_characters(url):
        _userinfo_unsafe_warned = True
        logger.warning(USERINFO_UNSAFE_WARNING_TEXT)


def _quoted_value_with_inline_comment(value: str) -> bool:
    """True when ``value`` (already stripped) is a quoted value followed by
    whitespace and an inline ``# comment`` (``"amqp://..." # broker``): what
    ``docker run --env-file`` passes for such an env-file line. Linear in
    the length of ``value``."""
    if value[:1] not in ("'", '"'):
        return False
    close = value.find(value[0], 1)
    if close == -1:
        return False
    after = value[close + 1 :]
    return after[:1].isspace() and after.lstrip().startswith("#")


# The schemes a broker URL may use. Any other scheme (http://, a typo, a
# missing scheme) would still be spoken to as plain AMQP by the client
# library, so it is refused instead of slipping past the cleartext check.
BROKER_URL_SCHEMES = ("amqp", "amqps")


def check_broker_url_shape(url: str) -> None:
    """Refuse a broker URL the client library could not use as written.

    Required: the scheme ``amqp://`` or ``amqps://``, a host, and a port
    (if given) between 1 and 65535; no whitespace. Such a URL would
    otherwise reach the client library, which (for a missing scheme or
    host) retries forever and logs the URL, password included, on every
    attempt. The error names the problem without repeating any part of
    the URL. Typical causes are named: surrounding or unmatched quotes,
    and an inline ``# comment`` that ``docker run --env-file`` passes
    through verbatim.
    """
    hint = ""
    stripped = url.strip()
    quoted = stripped[:1] in ("'", '"') or stripped[-1:] in ("'", '"')
    if _quoted_value_with_inline_comment(stripped):
        # KEY="value" # comment in an env file read by docker run
        # --env-file: the comment is the cause, not the quotes.
        hint = (
            " It looks like it carries an inline '# comment' after the "
            "closing quote: docker run --env-file passes the rest of the "
            "line through verbatim (quotes included), so put comments on "
            "their own line."
        )
    elif quoted:
        hint = (
            " It starts or ends with a quote character: quote the whole "
            "value with one matching pair of quotes, or not at all."
        )
    elif "#" in url and any(c.isspace() for c in url):
        hint = (
            " It looks like it carries an inline '# comment': docker run "
            "--env-file passes the rest of the line through verbatim, so "
            "put comments on their own line."
        )
    if any(c.isspace() for c in url):
        raise ValueError(
            "KBM_LEDSAS_RABBITMQ_URL contains whitespace, so it is not a "
            "usable broker URL." + hint
        )
    parse_problem = None
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port  # raises ValueError for a non-numeric / out-of-range port
    except ValueError as exc:
        parse_problem = "NFKC" if "NFKC" in str(exc) else "port"
    if parse_problem is not None:
        # Raised here, outside the except block: the parser's own text
        # quotes the host part (credentials included), so it is never
        # shown, not even as the context of the refusal, which names the
        # problem.
        if broker_url_is_ambiguous(url):
            # "svc:alpha/rest@host": the '/' of an unencoded password ended
            # the host part, so the "port" is a piece of the password. The
            # client library refuses it too; the likely cause is named.
            raise ValueError(AMBIGUOUS_URL_REFUSED_TEXT) from None
        # A square bracket: the texts that name it (earlier releases said
        # "port ... (or brackets that do not match)").
        userinfo, at, authority_host = url_authority(url).rpartition("@")
        if at and not _USERINFO_BRACKETS.isdisjoint(userinfo):
            raise ValueError(USERINFO_UNSAFE_REFUSED_TEXT) from None
        if _bracketed_host_problem(authority_host):
            raise ValueError(BRACKETED_HOST_REFUSED_TEXT) from None
        if parse_problem == "NFKC":
            raise ValueError(
                "KBM_LEDSAS_RABBITMQ_URL holds a character in its user name, "
                "password or host that changes under Unicode normalization "
                "(such as a full-width number sign or slash), so it is not a usable "
                "broker URL. Use plain ASCII for the host and percent-encode "
                "the credentials, e.g. with urllib.parse.quote(password, "
                "safe='')." + hint
            ) from None
        raise ValueError(
            "KBM_LEDSAS_RABBITMQ_URL has a port that is not a number "
            "between 1 and 65535 (or brackets that do not match), so it is "
            "not a usable broker URL." + hint
        ) from None
    if "://" not in url or scheme not in BROKER_URL_SCHEMES:
        raise ValueError(
            "KBM_LEDSAS_RABBITMQ_URL must start with amqp:// (a broker on "
            "this machine) or amqps:// (TLS), e.g. "
            "amqps://broker.example.com:5671/ (put user:password@ before "
            "the host)." + hint
        )
    if not host:
        raise ValueError(
            "KBM_LEDSAS_RABBITMQ_URL names no host after the scheme, e.g. "
            "amqp://127.0.0.1:5672/." + hint
        )
    if port == 0:
        raise ValueError(
            "KBM_LEDSAS_RABBITMQ_URL has port 0; use the broker's port "
            "(5672 for amqp://, 5671 for amqps://)."
        )
    if quoted:
        # A quote left at one end (an unmatched quote; a matched pair is
        # removed when the variable is read) would otherwise reach the
        # broker as part of the virtual host or the password.
        raise ValueError("KBM_LEDSAS_RABBITMQ_URL is not a usable broker URL." + hint)
    check_url_heartbeat(parsed.query)


# The TLS options of a broker URL that name a file (or, capath, a
# directory) the client library opens when it connects.
_TLS_FILE_OPTIONS = ("cafile", "certfile", "keyfile")
_TLS_DIR_OPTIONS = ("capath",)


def check_tls_files(query: str) -> None:
    """Refuse an ``amqps://`` URL whose ``?cafile=`` / ``?certfile=`` /
    ``?keyfile=`` names a file that does not exist or cannot be read (or
    whose ``?capath=`` is not a directory): the connection would otherwise
    fail with a generic error that does not name the option. The path is
    quoted: it is not a secret."""
    seen: set = set()
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key in seen or key not in _TLS_FILE_OPTIONS + _TLS_DIR_OPTIONS:
            continue
        seen.add(key)  # the client library reads the first value of a key
        if key in _TLS_DIR_OPTIONS:
            if not os.path.isdir(value):
                raise ValueError(
                    f"KBM_LEDSAS_RABBITMQ_URL: ?{key}= names a directory that "
                    f"does not exist: {value!r}"
                )
            continue
        if not os.path.isfile(value):
            raise ValueError(
                f"KBM_LEDSAS_RABBITMQ_URL: ?{key}= names a file that does not " f"exist: {value!r}"
            )
        if not os.access(value, os.R_OK):
            raise ValueError(
                f"KBM_LEDSAS_RABBITMQ_URL: ?{key}= names a file this service "
                f"cannot read: {value!r}"
            )


# Largest heartbeat interval, in seconds, the SDK accepts (the same bound
# as KBM_LEDSAS_HEARTBEAT).
HEARTBEAT_MAX_S = 600
_WHOLE_NUMBER = re.compile(r"[0-9]{1,6}")


def url_heartbeat(query: str) -> str | None:
    """The ``heartbeat`` value of a broker URL's query, as the client
    library reads it (the first value of the key spelled exactly
    ``heartbeat``), or None when the key is absent."""
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key == "heartbeat":
            return value
    return None


def check_url_heartbeat(query: str) -> None:
    """Refuse a ``?heartbeat=`` in the broker URL that is not a whole
    number of seconds between 0 and 600. The client library reads any
    other value (``abc``, ``-5``, ``99999``, ``1.5``) as 0, which turns
    heartbeats off without a word. The value is quoted: it is not a
    secret."""
    value = url_heartbeat(query)
    if value is None:
        return
    if _WHOLE_NUMBER.fullmatch(value) and int(value) <= HEARTBEAT_MAX_S:
        return
    # Shown as written in the URL (before "+" / "%xx" decoding).
    written = next(
        (
            item.partition("=")[2]
            for item in re.split("[&;]", query)
            if item.partition("=")[0] == "heartbeat"
        ),
        value,
    )
    raise ValueError(
        f"KBM_LEDSAS_RABBITMQ_URL: ?heartbeat={written[:20]!r} is not a whole "
        f"number of seconds between 0 and {HEARTBEAT_MAX_S} (0 turns "
        f"heartbeats off, so a broker that stops answering is not detected)"
    )


# The broker URL query option of the client library that turns off TLS
# certificate verification. The library reads it as it reads all its
# options: the first value of the key spelled exactly ``no_verify_ssl``
# (letter case counts); verification stays on when that value is "0" or
# the key is absent, and is off for any other value (even "false", or an
# empty value).
_NO_VERIFY_SSL_OPTION = "no_verify_ssl"
_no_verify_acknowledged = False


def _verification_turned_off(query: str) -> bool:
    """True when the client library would not verify the broker's TLS
    certificate for a URL with this query string (the same rule as the
    library's: ``query.get("no_verify_ssl", "0") != "0"``)."""
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key == _NO_VERIFY_SSL_OPTION:
            return value != "0"
    return False


def _check_tls_verification(query: str, allow_insecure: bool) -> None:
    """Refuse a broker URL whose query turns off TLS certificate
    verification (``no_verify_ssl`` with any value except ``0``: the
    client library then accepts any certificate, so a machine in the
    path can read the credentials and the messages), unless
    KBM_LEDSAS_ALLOW_INSECURE_AMQP acknowledges it: then one WARNING per
    process names the option. ``no_verify_ssl=0`` keeps verification on
    and is accepted."""
    global _no_verify_acknowledged
    if not _verification_turned_off(query):
        return
    if not allow_insecure:
        raise ValueError(
            "KBM_LEDSAS_RABBITMQ_URL sets no_verify_ssl to a value other "
            "than 0, which turns off the verification of the broker's TLS "
            "certificate. Remove it (trust a private certificate authority "
            f"with ?cafile=<path> instead), or set {ALLOW_INSECURE_AMQP_ENV}=1 "
            "to accept an unverified broker."
        )
    if not _no_verify_acknowledged:
        _no_verify_acknowledged = True
        logger.warning(
            "KBM_LEDSAS_RABBITMQ_URL sets no_verify_ssl: the broker's TLS "
            "certificate is not verified. %s acknowledged; proceeding.",
            ALLOW_INSECURE_AMQP_ENV,
        )


# The earlier text for a broker URL holding an
# '@' after a '/' (see AMBIGUOUS_URL_WARNING_TEXT and
# AMBIGUOUS_CLEARTEXT_REFUSED_TEXT, which replaced it); kept for callers
# that quote it.
AMBIGUOUS_AT_TEXT = (
    "The broker URL holds an '@' after a '/': if the password holds an "
    "unencoded '/', that '/' ends the host part early and part of the "
    "password is read as the host. Percent-encode the credentials ('/' -> "
    "%2F, '@' -> %40), e.g. with urllib.parse.quote(password, safe='')."
)


def has_at_after_first_slash(url: str) -> bool:
    """True when the host of ``url`` cannot be told apart from its
    credentials: the same rule as :func:`broker_url_is_ambiguous` (an
    ``@`` after the first ``/``, ``?`` or ``#`` that follows
    ``scheme://``, or more than one ``@`` before it). The transport treats
    such a URL as ambiguous: no text names its host."""
    return broker_url_is_ambiguous(url)


# Said in place of the broker's host name when the URL is ambiguous (see
# broker_url_is_ambiguous): the host as read may be part of the password,
# so no record or error message names it.
AMBIGUOUS_HOST_TEXT = (
    "the broker host (not named: the URL's credentials may hold an " "unencoded '/')"
)


def ambiguous_url_fragments(url: str) -> tuple[str, ...]:
    """The parts of ``url`` that may be pieces of its password when it is
    ambiguous (see :func:`broker_url_is_ambiguous`), longest first; ``()``
    for any other URL. They are the user info as the masking reads it
    (everything between ``scheme://`` and the last ``@`` of the URL, the
    same cut as ``mask_url_secrets``), from its first ``:`` on, split at
    ``@``, ``/``, ``?`` and ``#``, and the host as the client library and
    the standard library read it (the user ``svc`` and the password
    ``pa@ss/word`` written into the URL unencoded, then ``@host/``, give
    ``word``, ``pa`` and ``ss``). Pieces of one character are left out.

    The pieces are matched as written (whatever their case): a
    percent-decoded or IDNA-normalised form of a piece is covered only by
    the registration of the whole password (``register_secret``)."""
    if not isinstance(url, str) or not broker_url_is_ambiguous(url):
        return ()
    rest = url.split("://", 1)[1]
    at = _userinfo_end(rest)
    _user, _colon, password = rest[: max(at, 0)].partition(":")
    pieces = {piece for piece in re.split(r"[@/?#]", password) if len(piece) >= 2}
    try:
        hosts = {urlparse(url).hostname, client_library_host(url)}
    except ValueError:
        hosts = {client_library_host(url)}
    pieces.update(host for host in hosts if host and len(host) >= 2)
    return tuple(sorted(pieces, key=lambda piece: (-len(piece), piece)))


def hide_ambiguous_url_fragments(text: str, url: str) -> str:
    """``text`` with every piece of ``url`` that may be part of its
    password (see :func:`ambiguous_url_fragments`) replaced by ``***``,
    whatever its case; ``text`` unchanged for any other URL. A piece of two
    characters is replaced only where no letter or digit adjoins it (the
    rule of the record masking, ``url_fragment_pattern``).

    Used on the texts the transport writes about its broker connection,
    which may quote the host as read or the virtual host as read (a DNS or
    TLS error, the broker's reply naming the virtual host), including the
    errors it raises to the caller, which no record filter sees."""
    if not isinstance(text, str):
        return text
    pattern = url_fragment_pattern(ambiguous_url_fragments(url))
    return text if pattern is None else pattern.sub("***", text)


def check_transport_security(url: str) -> None:
    """Refuse (or warn for) ``amqp://`` against a non-loopback host.

    Cleartext AMQP transmits credentials and message bodies unencrypted.
    Local-dev brokers on loopback are fine; remote brokers must use
    amqps:// unless the operator explicitly opts in via
    KBM_LEDSAS_ALLOW_INSECURE_AMQP=1.

    The credentials are checked first, on the text as written (see
    :func:`check_url_userinfo_encoding`). Then the URL's shape is checked
    (see :func:`check_broker_url_shape`): only ``amqp://`` and ``amqps://``
    with a host are accepted, so no other spelling can bypass this check.
    A URL whose query sets ``no_verify_ssl`` to any value except ``0`` (TLS
    certificate verification off) needs the same acknowledgment (see
    :func:`_check_tls_verification`).

    The host this check decides on is the host the client library connects
    to (see :func:`client_library_host`), not a reading of its own. A URL
    the client library cannot read passes the settings as it did in
    earlier releases and is refused when the transport starts (see
    :func:`check_client_library_reads`). A URL
    whose host cannot be told apart from its credentials (see
    :func:`broker_url_is_ambiguous`) never has its host named: ``amqp://``
    to a host that is not on this machine is refused without it
    (``AMBIGUOUS_CLEARTEXT_REFUSED_TEXT``), or acknowledged without it. A
    URL that is used although a future release refuses it gets one WARNING
    per process (see :func:`_warn_upcoming_refusals`).
    """
    # The acknowledgment is read (and an unrecognized value refused) on
    # every check, not only when it is needed.
    allow_insecure = parse_bool_env(ALLOW_INSECURE_AMQP_ENV)
    check_url_userinfo_encoding(url)
    check_broker_url_shape(url)
    parsed = urlparse(url)
    _check_tls_verification(parsed.query, allow_insecure)
    _check_cleartext(url, parsed.scheme.lower(), allow_insecure)
    _warn_upcoming_refusals(url)


def _check_cleartext(url: str, scheme: str, allow_insecure: bool) -> None:
    """The cleartext part of :func:`check_transport_security`, on the host
    the client library connects to. A URL the client library cannot read
    is refused when the transport starts (:func:`check_client_library_reads`);
    here it is judged as earlier releases judged it (the standard library's
    host), with no acknowledgment: nothing can be sent to it."""
    global _ambiguous_cleartext_acknowledged
    if scheme != "amqp":
        return  # amqps://: TLS
    host = client_library_host(url)
    unreadable = host is None and _client_library_installed()
    if unreadable:
        host = _standard_library_host(url)
    host = host or ""
    if host and host in LOOPBACK_HOSTS:
        return
    if broker_url_is_ambiguous(url):
        # "svc:Xy9@k2/Lm8Qz@host": the host as read ("k2") may be part of a
        # password with an unencoded "/", so it is never named, and the
        # cleartext acknowledgment is not suggested for it.
        if not allow_insecure:
            raise ValueError(AMBIGUOUS_CLEARTEXT_REFUSED_TEXT)
        if not unreadable and not _ambiguous_cleartext_acknowledged:
            _ambiguous_cleartext_acknowledged = True
            logger.warning(AMBIGUOUS_CLEARTEXT_ACKNOWLEDGED_TEXT)
        return
    other_loopback = _other_loopback_address(host)
    if allow_insecure:
        # The check runs at config load and again when the connection is
        # opened; acknowledge each host once per process.
        if not unreadable and host and host not in _insecure_hosts_acknowledged:
            _insecure_hosts_acknowledged.add(host)
            if other_loopback:
                logger.warning(
                    "amqp:// to host %s (only localhost, 127.0.0.1 and ::1 are "
                    "exempt from the cleartext check) — credentials transit in "
                    "cleartext. %s acknowledged; proceeding.",
                    host,
                    ALLOW_INSECURE_AMQP_ENV,
                )
            else:
                logger.warning(
                    "amqp:// to non-loopback host %s — credentials transit in "
                    "cleartext. %s acknowledged; proceeding.",
                    host,
                    ALLOW_INSECURE_AMQP_ENV,
                )
        return
    if other_loopback:
        # 127.0.0.2, ::ffff:127.0.0.1, ...: a loopback address, but not one
        # of the hosts the check exempts (the same refusal as earlier
        # releases, without calling it a non-loopback host).
        raise ValueError(
            f"amqp:// to host {host!r} would transmit credentials in "
            "cleartext: only localhost, 127.0.0.1 and ::1 are exempt from "
            "this check. Use one of them for a broker on this machine, "
            f"amqps://, or set {ALLOW_INSECURE_AMQP_ENV}=1 if TLS is "
            "terminated by an upstream proxy (e.g. an in-cluster service mesh)."
        )
    named = f"non-loopback host {host!r}" if host else "a non-loopback host"
    raise ValueError(
        f"amqp:// to {named} would transmit "
        "credentials in cleartext. Use amqps:// for remote brokers, or "
        f"set {ALLOW_INSECURE_AMQP_ENV}=1 if TLS is terminated by an "
        "upstream proxy (e.g. an in-cluster service mesh)."
    )


def _other_loopback_address(host: str) -> bool:
    """True when ``host`` is a loopback IP address (127.0.0.0/8, ::1 and
    the IPv4-mapped forms of those) other than the hosts the cleartext
    check exempts (``LOOPBACK_HOSTS``)."""
    if not host or host in LOOPBACK_HOSTS:
        return False
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(address.is_loopback or (mapped is not None and mapped.is_loopback))


# AMQP's wire protocol caps exchange and queue
# names at 127 bytes. The SDK builds names by interpolating tenant and
# service_name into fixed prefixes; the worst-case name is
# ``dlq.queue.{tenant}.{service_name}.v1`` — 10 + len(tenant) + 1 +
# len(service_name) + 3 chars. Validate the combined length at
# config-load so the user sees a clean ValueError pointing at the
# overflow before any I/O.
AMQP_NAME_MAX = 127
# Fixed overhead in the worst-case name "dlq.queue.{T}.{S}.v1":
#   "dlq.queue." (10) + "." between T and S (1) + ".v1" (3) = 14
AMQP_TOPOLOGY_FIXED_OVERHEAD_WITH_TENANT = 14
# Without tenant, the name is "dlq.queue.{S}.v1":
#   "dlq.queue." (10) + ".v1" (3) = 13
AMQP_TOPOLOGY_FIXED_OVERHEAD_WITHOUT_TENANT = 13


def check_topology_name_budget(service_name: str, tenant: str | None) -> None:
    """Refuse service_name/tenant combos that overflow AMQP's 127-byte cap.

    The worst case is the DLQ queue name, which adds ``dlq.queue.`` (10),
    a separator dot (1 if tenant set), and ``.v1`` (3) around the user's
    inputs. We compute the worst-case length and reject up front.
    """
    if tenant:
        fixed = AMQP_TOPOLOGY_FIXED_OVERHEAD_WITH_TENANT
        used = len(tenant) + len(service_name) + fixed
        if used > AMQP_NAME_MAX:
            budget = AMQP_NAME_MAX - fixed
            raise ValueError(
                f"KBM_LEDSAS_TENANT ({len(tenant)} chars) + "
                f"service_name ({len(service_name)} chars) overflow the "
                f"AMQP 127-byte limit on the resulting "
                f"'dlq.queue.{{tenant}}.{{service_name}}.v1' queue name "
                f"(would be {used} chars, max {AMQP_NAME_MAX}). "
                f"Combined length of tenant + service_name must be "
                f"≤ {budget}."
            )
    else:
        fixed = AMQP_TOPOLOGY_FIXED_OVERHEAD_WITHOUT_TENANT
        used = len(service_name) + fixed
        if used > AMQP_NAME_MAX:
            budget = AMQP_NAME_MAX - fixed
            raise ValueError(
                f"service_name ({len(service_name)} chars) overflows the "
                f"AMQP 127-byte limit on the resulting "
                f"'dlq.queue.{{service_name}}.v1' queue name "
                f"(would be {used} chars, max {AMQP_NAME_MAX}). "
                f"service_name must be ≤ {budget} chars."
            )
