# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Documentation

- COMPATIBILITY.md lists the first 0.3.7 base image, `0.3.7`, with its digest, and the 0.3.6 security
  rebuilds `0.3.6-r5` to `0.3.6-r9`; `0.3.6-current` now names `0.3.6-r9`.
- The 0.3.7 base image installs pip 26.3.1, not 26.3 as the 0.3.7 README, UPGRADING.md, this
  changelog's 0.3.7 entry and the example README say; the setuptools version they give, 84.2.1, is
  right. The README, UPGRADING.md and the example README now say 26.3.1.
- The RabbitMQ image pinned in the README, the example's compose file and CI is the current build
  of `4.1.8-management-alpine` (`sha256:0536ef62227b73fa6930a8533b96f1f957a638010a5e04f3e770ba74c646dbf9`).

## [0.3.7] - 2026-12-16

Hardening release, upgrading from 0.3.6. No public method or parameter was removed or renamed. Where
a value will be refused later, this release logs one WARNING that says so and still accepts it; each
such WARNING holds the words "future release" (the sentence around them varies), so search the log
for them. Read the upgrade notes first: some log records change level or text. The
[API reference](docs/SDK_API_REFERENCE.md) has the full detail.

In short:

| Change | Who is affected | Action |
|---|---|---|
| Some SDK log records change level or text | Log alerts and log searches on those records | Check them against the upgrade notes below |
| New WARNINGs for values a future release refuses (settings, blob URIs and paths, command bodies, AMQP header nesting) | A service that logs one of them after the upgrade | Fix the value the WARNING names |
| A broker user name or password with unencoded `@`, `/`, `?`, `#`, quotes, brackets or control characters gets a WARNING | `KBM_LEDSAS_RABBITMQ_URL` | Percent-encode them: `urllib.parse.quote(value, safe='')` |
| The minimum `pydantic` is 2.8.2 | A project that pins `pydantic` below 2.8.2 | Raise the pin |
| `errors.SDKError` with a `user_message` replies that message | A caller that relied on the generic text for it | None, unless that applies |
| A wrong-typed argument of an SDK call or an error class raises `errors.ArgumentTypeError` (a `TypeError` and a `ValueError`) | Code that checks the exact exception class | None for `except TypeError` / `except ValueError` |
| Part of a broker password with an unencoded `@`, `/`, `?` or `#` could appear in log lines of the previous release (see "Security") | A service that used such a password | Rotate it, and write it percent-encoded |

### Upgrade notes

- **A broker URL whose credentials cannot be told apart from its host gets one WARNING; a future
  release refuses it at start.** If `KBM_LEDSAS_RABBITMQ_URL` holds an `@` after the first `/`, `?`
  or `#` that follows `amqp://` / `amqps://`, the service logs one WARNING per process at start
  (`KBM_LEDSAS_RABBITMQ_URL holds an '@' after a '/', '?' or '#'. ...`). The WARNING says how to
  percent-encode the characters and names no part of the URL. Such a URL is what a user name or
  password with an unencoded `@`, `/`, `?` or `#` looks like; an unencoded `@` in the virtual host
  or in a query value looks the same and gets the same WARNING. The URL is used as in 0.3.6: the
  AMQP client library reads it as before, so part of such a password may be read as the host. No SDK
  log record or error message names that host, and each part of the password between its `@`, `/`,
  `?` and `#` that is two characters or longer is masked wherever an SDK text quotes it (as written;
  a two-character part only where no letter or digit is next to it), as is the whole password, also
  percent-encoded or decoded, when it is six characters or longer. An `amqp://` URL of this shape to
  a host that is not on this machine is refused at start, as in 0.3.6, but the message no longer
  names the host (`Configuration error: amqp:// to a non-loopback host would transmit credentials in
  cleartext, and KBM_LEDSAS_RABBITMQ_URL holds an '@' after a '/', '?' or '#', ...`); with
  `KBM_LEDSAS_ALLOW_INSECURE_AMQP=1` it is used, and its acknowledgment WARNING names no host
  either. A URL whose user info, before the first `/`, holds an unencoded `@`, `#` or `?`, or whose
  port cannot be read, stays refused at start, as in 0.3.6, now with `Configuration error:
  KBM_LEDSAS_RABBITMQ_URL cannot be read safely: ...`, which names no part of the URL. **Action:**
  percent-encode the user name and password (`@` as `%40`, `/` as `%2F`, `?` as `%3F`, `#` as `%23`,
  `:` in a user name as `%3A`; `urllib.parse.quote(password, safe='')` does all of them), and write
  an `@` in the virtual host or in a query value as `%40`.
- **Quotes, angle brackets, square brackets and control characters in the broker user name or
  password get one WARNING; a future release refuses them at start.** If the user name or password
  holds one of these characters unencoded: `"` (write `%22`), `'` (`%27`), `<` (`%3C`), `>` (`%3E`),
  `[` (`%5B`), `]` (`%5D`), or an ASCII control character (`%00`-`%1F`, `%7F`), the service logs one
  WARNING per process at start (`KBM_LEDSAS_RABBITMQ_URL holds an unencoded quote, angle bracket,
  square bracket or control character in its user name or password. The URL is used ...`), which
  names no part of the URL, and uses the URL as 0.3.6 did. A log line or an error message that
  quotes the URL ends it at such a character; the SDK masks the whole user name and password anyway.
  A URL that 0.3.6 refused stays refused at start: a square bracket in the user name or password
  when the host is not an IPv6 address in brackets (0.3.6 said the port was not a number), and a
  control character that counts as whitespace. The message is now `Configuration error:
  KBM_LEDSAS_RABBITMQ_URL holds an unencoded quote, angle bracket, square bracket or control
  character in its user name or password. Percent-encode it ...`. A host in square brackets that is
  not an IPv6 address alone, optionally followed by `:` and a port (for example `[::1]x` or
  `[::1]evil.com`), stops the start with `Configuration error: KBM_LEDSAS_RABBITMQ_URL has a host
  with square brackets that is not an IPv6 address in brackets, ...`; 0.3.6 also stopped there (with
  its port message, or, on a Python that reads such a host, with the client library's error when
  connecting). **Action:** encode the user name and password with `urllib.parse.quote(value,
  safe='')`, which encodes all of these characters.
- **The first shutdown line counts only the commands that are running.** With commands still in
  progress at shutdown, the SDK logs `Waiting for N running command(s) to complete...`. If some
  received commands had not started (all workers busy), the line is `Waiting for N running
  command(s) to complete; M not started are given back...`, with the fields `running_commands` and
  `unstarted_commands`. The old line was `Waiting for N active tasks to complete...`, and its count
  included the commands given back without running. A log search on the old wording stops
  matching. **Action:** match `Waiting for` and read `running_commands`.
- **A blob content error logs one ERROR, not two.** When `download_json` / `download_text` cannot
  decode a blob's content (not JSON, nested too deeply, a scalar root, not UTF-8), the blob call's
  own record is now a WARNING (it was an ERROR); the failure's one ERROR is the handler layer's when
  the error is not caught. A handler that catches the error now sees one WARNING instead of an
  ERROR, so alert rules keyed on that ERROR go silent. **Action:** alert on the handler layer's
  ERROR, or move the rule to the WARNING.
- **Size-limit WARNINGs, one per event.** The SDK logs one WARNING for each reply whose serialized
  result is above 256 KiB, each command received above 10 MiB (envelope and payload together), and
  each blob upload above 256 MiB with `upload_bytes`, `upload_json` or `upload_text`. The value is
  still sent, accepted or stored; the WARNING names the sizes, never the data, and says a future
  release will refuse it. A blob stored with `upload_stream` gets one WARNING when the stream first
  goes over 256 MiB, and it is not refused later: the WARNING says the blob is still stored and
  suggests splitting the data or keeping each blob under 256 MiB where you can. A service that often
  goes over gets one WARNING per oversized reply, command or upload. **Action:** keep large data in
  blobs and pass a reference; split very large data across several blobs.
- **`KBM_LEDSAS_MAX_PAYLOAD_BYTES` above 10 MiB, or `0`, gets one WARNING at start.** A future
  release lets this setting only lower the documented 10 MiB limit of one command and refuses to
  start with a larger value or `0`; this release still applies the value and logs one WARNING at start
  (`KBM_LEDSAS_MAX_PAYLOAD_BYTES=33554432 (32 MiB) lets in commands above the documented limit of
  one command, 10 MiB ...`). The default (the variable left unset) is not warned on: a future
  release lowers the largest accepted command to the documented 10 MiB. **Action:** set it to
  `10485760` or less, and send large data in a blob.
- **The minimum pydantic version is 2.8.2** (was 2.8.0): pydantic 2.8.0 needs pydantic-core
  2.20.0, which has no wheel for Python 3.13 or later on macOS on Apple silicon, so an install of
  the lowest allowed versions there built pydantic-core from source or failed; a
  normal install resolves a newer pydantic and is not affected. **Action:** upgrade pydantic if
  you pin an older 2.x.
- **The closing ERROR line of a failed start names the class by its short name:** `ServiceApp
  exiting (startup failure already reported above). Reason class: TransportUnavailable` (was `...
  Reason class: kbm_ledsas_sdk.transport.base.TransportUnavailable`); likewise
  `HealthServerStartFailure` (was `kbm_ledsas_sdk.health.server.HealthServerStartFailure`). A broker
  that refuses the login ends the same way as any other refused connection: `Reason class:
  TransportUnavailable`. That holds also when the broker refuses it after the connection opened:
  both log the same `AMQP authentication refused by the broker at ...` ERROR. An alert rule or log
  search that matches the full class path in this line stops matching. **Action:** match the short
  class name, or alert on the first ERROR of the failed start and the exit code 1.
- **The health server's start line names all four paths:** `Health server listening on
  http://127.0.0.1:8090 (/health, /ready, /livez, /readyz)` (was `... (/health, /ready)`). A log
  search or startup check anchored on `(/health, /ready)` at the end of the line stops matching.
  **Action:** match `Health server listening on` (or the address) instead.
- **A broker restart or an abrupt loss logs the SDK's one WARNING and one INFO only.** While the SDK
  reports an outage (from its WARNING `Lost the connection to the AMQP broker (...)` to its INFO
  `Reconnected to the AMQP broker; consuming commands again`), the client library's WARNINGs about
  the broker's close of the connection (`Unexpected connection close from remote ...`), about a
  connection it found stuck by the heartbeat (`Server connection ... was stuck. No frames were
  received in N seconds.`) and about each reconnect attempt (`Connection attempt to "..." failed:
  ... Reconnecting after 5 seconds.`,
  also its form with an empty cause, `failed: .`) are DEBUG records, which the library's loggers
  (set to WARNING by the SDK) do not write. Only the records about the service's own broker
  connection are lowered: the library's ERRORs keep their level, and so do its records about any
  other connection (one your code opens, also to the same broker) and its records outside such an
  outage. A connection cut without a close from the broker (the broker killed, the network) is
  handled the same way: the library's `Cancelling cause reader exited abnormally (...)` WARNING
  (aiormq 7.x) is a DEBUG record too; a reader error that is not a lost connection (a malformed
  frame) keeps its WARNING and traceback. The 0.3.6 entry said one WARNING and one INFO; 0.3.6 also
  wrote those library WARNINGs. An alert rule or log search on those library lines stops matching.
  **Action:** alert on the SDK's `Lost the connection to the AMQP broker` WARNING.
- **A storage connection string with an unmatched quote that the storage client still reads gets one
  WARNING; a future release refuses it at start.** `KBM_LEDSAS_BLOB_CONN_STRING` with a quote at its
  start or end that is not part of a matching pair, read into its first or last setting
  (`"DefaultEndpointsProtocol=https;...` or `...;EndpointSuffix=core.windows.net"`), gets one
  WARNING at start (`KBM_LEDSAS_BLOB_CONN_STRING starts or ends with a quote character that is not
  part of a matching pair: ...`), which names no part of the value. Earlier releases started with it
  silently, and every storage call then failed. A value the storage client cannot read with the
  quote (a quote after the last `;`, as in `...;"`, a quote after the `AccountKey`, or one in front
  of a first setting the string needs, as in `"BlobEndpoint=...`) stops the start, as before; the
  message now names the quote, also when it follows the `AccountKey` (`its AccountKey contains a
  quote character, ...`, instead of suggesting that a trailing `=` was cut off); it names the
  `AccountKey` setting, never its value. **Action:** quote the whole value with one matching pair of
  quotes, or not at all.
- **A blob URI or upload path that ends with whitespace gets one WARNING; a future release refuses
  it.** `azblob://data/report.json ` or `path="report "` is accepted as before (the blob name keeps
  it), with one WARNING per process (`A blob URI or upload path ends with whitespace; ...`), which
  names no value. A URI that starts with whitespace is already refused; an upload path or blob name
  that starts with whitespace gets the WARNING of the next note. **Action:** remove it.
- **More values a future release refuses get one WARNING now.** Each is used as before, with one
  WARNING that names no value: an upload path or blob name that starts with whitespace (`A blob
  upload path or blob name starts with whitespace; ...`); an upload path or blob name that holds
  `%2F`, `%5C` or a `%2e%2e` / `%2e` segment (`A blob upload path or blob name holds a
  percent-encoded path separator ...`: the name is literal and is stored as written, so never
  percent-decode `BlobRef.path` before using it as a local file path); a command body with a
  duplicate key or `NaN` / `Infinity` (`The command received is not standard JSON: ...`, one per
  command and service process, also when it is retried, for the 10,000 such commands the process saw
  most recently; a future release dead-letters it on arrival); a `KBM_LEDSAS_BLOB_CONN_STRING` with
  a space then `#` in a setting the storage client still reads (`KBM_LEDSAS_BLOB_CONN_STRING looks
  like it carries an inline '# comment' ...`; a comment after the `AccountKey` or in the
  `BlobEndpoint` stops the start, as before); a command whose AMQP headers nest tables or arrays
  more than 64 levels deep (`AMQP message header headers[<name>] is nested more than 64 levels
  deep. The command is processed; ...`, once per message in each service process: a retry or
  another delivery with the same message id and body (the body compared by its length and first
  256 bytes) is not warned about again while it is among the 10,000 such messages the process saw
  most recently). The path and name WARNINGs come once per
  process, the connection-string WARNING once at start. **Action:** remove the whitespace, the
  encoded separators and the comment; send standard JSON (unique keys, finite numbers); nest header
  values at most 64 levels deep.
- **`BlobRef.copy()` (deprecated) is flagged by pyright in strict mode (and by mypy with
  `--enable-error-code deprecated`) and logs one WARNING per process.**
  The first call logs `BlobRef.copy() is deprecated: use ref.model_copy(update={'uri': ...})
  instead. ...`; it still works as before and emits no `DeprecationWarning`, so `-W error` and
  test settings that turn warnings into errors are not affected. A later release removes it.
  **Action:** call `ref.model_copy(update={"uri": ...})`.
- **A handler result shaped like an error reply gets one WARNING.** A returned `"error"` value with
  the keys `code`, `message` and `retryable` is sent as a successful result, as before, with one
  WARNING per process for each command name and version (`Handler for <name> v<version> returned a
  result whose "error" value has the keys code, message and retryable, ...`): a caller that tells
  an error reply from a result by that shape takes it for a failure. **Action:** raise
  `errors.Permanent` or `errors.Retryable` to reply an error, or name the key otherwise.

### Added

- One WARNING at start when a configured secret is shorter than six characters, because the SDK
  masks shorter values only as part of the setting itself, not where another text quotes them.
  The secrets checked are the broker password in `KBM_LEDSAS_RABBITMQ_URL`, and the `AccountKey` /
  `SharedAccessKey` value or the SAS `sig` in `KBM_LEDSAS_BLOB_CONN_STRING`. The WARNING names the
  setting, never the value. Not reported: RabbitMQ's published default account (`guest` /
  `guest`), and any broker password for a broker on `localhost`, `127.0.0.1` or `::1` (a broker on
  your own machine, such as `admin:admin@localhost`).
- SDK records written while a handler runs carry the command's identity fields (`correlation_id`,
  `message_id`, `command_name`, `trace_id`, `idempotency_key`, `job_id`), the blob call's records and
  those of threads started with `asyncio.to_thread` included; a field the record already carries is
  kept. `json_log_formatter()` adds the service name to records that carry none.
- One WARNING per process when a command's AMQP `reply_to` message property is set to something
  other than `envelope.reply_to` (the reply goes only to `envelope.reply_to`, as before).
- Docs: the API reference has a new section, "Logging rule for your service" (at the end of
  "Logging"): six rules that keep patient health information, secrets and whole objects out of
  your service's logs, the SDK records that carry exception text and blob URIs, and how to tell us
  if a log held such data.
- One WARNING (once per process for each command name) when a handler times out while threads of
  the default executor still run, with their count (field `running_threads`). The count takes in
  every such thread, started with `asyncio.to_thread` or `loop.run_in_executor` by this command or
  by another one. Such threads cannot be cancelled, so a retry may run while they do. When the
  service stops with such threads running, it logs `Waiting for N worker thread(s) ...` before it
  waits for them.
- One WARNING at start when AMQP heartbeats are off (`KBM_LEDSAS_HEARTBEAT=0`, or `?heartbeat=0` in
  `KBM_LEDSAS_RABBITMQ_URL`): a broker or network path that stops answering without closing the
  connection is then not detected. The setting works as before.
- One INFO at start when `KBM_LEDSAS_MAX_PAYLOAD_BYTES` is not set: commands up to 16 MiB are
  accepted (the default), and a future release lowers the default to the documented limit of one
  command, 10 MiB (`set it to 10485760 to apply that limit now`). The default is unchanged.

### Changed

- A refused handler registration (`@app.handler`: a handler written with `def`, or a command name or
  version that is not valid), a refused health-check registration (`@app.liveness_check` /
  `@app.readiness_check`: a name or timeout that is not valid, a duplicate name, a check that takes
  arguments), or a refused `ServiceApp(service_name=...)` is reported as one `Configuration error:
  ...` ERROR line in the SDK log format (`KBM_LEDSAS_LOG_FORMAT`) instead of a Python traceback, if
  nothing catches it. The exit code stays 1.
  `KBM_LEDSAS_DEBUG=1` keeps the traceback. An exception hook the application installed before
  (an error reporter, for example) still receives the error; other uncaught exceptions are not
  changed. The registration still raises `TypeError` / `ValueError` where the module is imported.
  To report a refused registration that nothing catches, the SDK puts its own `sys.excepthook` in
  front of the hook in place when the registration is refused (Python's default hook, or one the
  application installed before). The SDK's hook handles only that one error: it writes the
  `Configuration error: ...` line, then puts back the hook that was there before, which still
  receives the error after the ERROR line. A hook the application installs later replaces the SDK's
  hook or wraps it; the SDK leaves it alone. Any other uncaught exception goes to the previous hook,
  unchanged. The hook is installed also when the application catches the refusal, so code that
  compares `sys.excepthook` with `sys.__excepthook__` after a refused registration sees the SDK's
  hook.
- The health address is checked before the service connects to the broker. A health port in use
  stopped the start before too, but only after connecting; now it stops it before any command is
  received.
- A backslash in the broker URL's user name, password or host: if the installed AMQP client library
  refuses such a URL, the service stops at start with one `Configuration error:
  KBM_LEDSAS_RABBITMQ_URL contains an unencoded backslash ...` message that names the fix (`%5C`)
  and no part of the URL. The client library this release resolves refuses it. The message comes
  when the service connects, before any connection attempt; the settings themselves accept such a
  URL, as in 0.3.6, where the client library's own error stopped the start at the same point. If the
  installed client library accepts such a URL, the service starts and logs one WARNING per process,
  which now says so; a future release will refuse it. A backslash in the virtual host or the query
  (a Windows `cafile` path, for example) is not reported.
- A blob `path` that is not a string (`upload_bytes`, `upload_json`, `upload_text`,
  `upload_stream`) raises `errors.ArgumentTypeError`, which is a `TypeError` and also a
  `ValueError`. It used to raise a plain `ValueError`; an `except ValueError` still catches it. As
  before, the error is not retried: a handler that lets it propagate gets one Permanent reply.
- A `progress_callback` that is neither `None` nor callable (`upload_stream`, `download_stream`)
  is ignored, with one WARNING per process and call, logged before anything is sent to or read
  from storage (`progress_callback of upload_stream is not callable (got str): it is ignored, ...`);
  a future release refuses it with a `TypeError`. Before, the transfer ran and each chunk logged a
  `Progress callback error (ignored)` WARNING. An exception raised inside a valid callback is still
  logged and ignored, and the transfer goes on. The in-memory test double `MockBlobOperations`
  (internal, see below) does the same. **Action:** pass a callable or `None`.
- `BlobRef.from_uri()`, `BlobRef(uri=...)` and `BlobRef.model_validate()` given `bytes` or
  `bytearray` still decode them into the URI (as UTF-8), as before, and now log one WARNING per
  process (`BlobRef: the URI was given as bytes or bytearray; ...`); a future release refuses them
  (a validation error, which is a `ValueError`), as the argument is typed `str`. JSON input is not
  changed. **Action:** pass a `str`.
- Typing: `emit_status()` takes `stage` and `note` as a `str` or an `Enum` member whose value is a
  `str`; a type checker now also rejects an object that only has a `value` attribute (it is refused
  at run time). The `TypeError` for a refused value now ends with "(an Enum member whose value is a
  str is accepted too)". `ContainerNotAllowed.container` is annotated as `str`.
- A broker URL with a character that changes under Unicode normalization (such as a full-width `#`)
  is still refused; the message now names that cause instead of the port, and quotes no part of the
  URL.
- An integer setting written with characters other than the ASCII digits 0-9 (and an optional
  leading `-`) is still read, with one WARNING per setting; a future release will refuse it.
- A storage connection string the client refuses gets a message that also names an inline
  `# comment` or an unmatched quote when the value has one; the value is never quoted.
- After a forced stop (a second signal) or a broker that cannot be reached at shutdown, the closing
  INFO line says how many commands were cancelled ("All active tasks ended; N of them cancelled and
  given back without a reply", field `cancelled_commands`) instead of "All active tasks completed".
- A misspelled setting gets a "did you mean" hint only when the part after `KBM_LEDSAS_` is
  close too.
- Startup-error records carry `service_name` only when it is a valid service name.
- An integer setting whose value holds an inline `# comment` (`KBM_LEDSAS_PREFETCH=10 # per
  worker` in an env file) is still refused, and the message now says so: `... is not a valid
  integer: the value holds an inline '#' comment, which is read as part of the value; put the
  comment on a line of its own`.
- The `[dev]` extra needs `pytest>=9.0.3`, `pytest-asyncio>=1.3` and `black>=26.10.1` (were
  `pytest>=8.0`, `pytest-asyncio>=0.23` and `black>=26.3.1`): the pytest and black floors are the
  first releases with the fixes for CVE-2025-71176 (pytest) and CVE-2026-114134 (black).
- Typing: `ServiceApp.service_name` and the fields of `BlobRef`, `Envelope`, `Command`, `Response`
  and `Status` are read-only for type checkers too (they already were at run time); `upload_json`
  accepts dicts with non-`str` keys, as `json.dumps` writes them.
- One argument type error for every SDK call and error class: a wrong-typed argument of these
  raises `errors.ArgumentTypeError` (the `ctx.blob` uploads' `data`, `overwrite`, `container`,
  `path`, `stream` and its chunks, `upload_json`'s root, `upload_text`'s text, `download_stream`'s
  `chunk_size`, `blob_ref`, `ctx.emit_status`'s `stage`, `progress` and `note`, a health check that
  is not callable, `ServiceApp(service_name=...)`, and the `message` and `user_message` of
  `errors.SDKError`, `Retryable`, `Permanent` and `DeadlineExceeded` and the `message` and
  `container` of `ContainerNotAllowed`, which raised a plain `TypeError`). It is a `TypeError` and a
  `ValueError`, so an `except TypeError` (or, for `chunk_size`, `except ValueError`) written for an
  earlier release still catches it. A value of the right type that is out of range is still a
  `ValueError`, and the models keep pydantic's error: `BlobRef.from_uri` given something other
  than a string raises a pydantic `ValidationError` (a `ValueError`), as before.
- The cleartext refusal no longer calls a loopback address other than `localhost`, `127.0.0.1` or
  `::1` (such as `127.0.0.2`) "non-loopback": `amqp:// to host '127.0.0.2' would transmit
  credentials in cleartext: only localhost, 127.0.0.1 and ::1 are exempt from this check. ...`
  (with `KBM_LEDSAS_ALLOW_INSECURE_AMQP=1`: `amqp:// to host 127.0.0.2 (only localhost, 127.0.0.1
  and ::1 are exempt from the cleartext check) — ...`). The refusal itself is unchanged, and so is
  the text for any other host.
- A broker URL in quotes followed by an inline `# comment` in an env file
  (`KBM_LEDSAS_RABBITMQ_URL="amqp://..." # broker` read by `docker run --env-file`) is refused with
  a message that names the comment (`It looks like it carries an inline '# comment' after the
  closing quote: ...`) instead of the quote hint.
- Typing: `ExecutionContext.emit_status` names a public type, `stage: str | TextValuedEnum` and
  `note: str | TextValuedEnum | None`, new in this release and importable from the package (`from
  kbm_ledsas_sdk import TextValuedEnum`); `pyright --verifytypes kbm_ledsas_sdk --ignoreexternal`
  (pyright 1.1.414) reports 100% type completeness (the module loggers and a few attributes are
  annotated).
- The in-memory test double `MockBlobOperations` is in an internal module
  (`kbm_ledsas_sdk.transport.mock`, which may change in any release; see "Public vs Internal
  modules" in the API reference). It now checks the upload arguments as `ctx.blob` does: a `path`
  that is not a string, an `overwrite` that is not a bool and `data` that is not bytes are still
  accepted, with one WARNING per process for each method and argument, which names the argument and
  never its value (`MockBlobOperations.upload_bytes accepted an argument that ctx.blob refuses
  (...)`); a future release refuses them. It raises its argument errors before anything is stored,
  and raises what `ctx.blob` raises for `upload_text` text that is not a `str`, an `upload_stream`
  source that is not an async iterable or a chunk that is not bytes, and a `download_stream`
  `chunk_size` that is not a positive integer; a path with one leading `/` is accepted, as by
  `ctx.blob`.

- A setting refused at start whose value holds a `#` after a space (a log level, a boolean, a
  service name, the tenant, `KBM_LEDSAS_ALLOWED_CONTAINERS`, ...) now says so in its message:
  `... (the value holds an inline '#' comment, which is read as part of the value; put the comment
  on a line of its own)`, as the integer settings already did.
- A broker whose TLS certificate the service cannot verify (a private certificate authority, a
  self-signed certificate, a host name the certificate does not carry) stops the start with advice
  that names the certificate setting instead of the host, port and virtual host: `... The broker's
  TLS certificate could not be verified: ... name that authority's certificate in
  KBM_LEDSAS_RABBITMQ_URL with ?cafile=<path> ...`.

### Fixed

- A command whose AMQP headers nest deeper than the SDK decodes is dead-lettered once, before its
  body is read, with one ERROR naming the header (`AMQP message header headers[<name>] is nested too
  deeply to decode; dead-lettering`), and consumption goes on. At Python's default recursion limit
  that is a header deeper than 333 levels when it is a chain of tables only, or 499 levels when it
  is a chain of arrays only; a mix of tables and arrays is at or between the two. Earlier releases
  could not decode a header nested that deep: it made the frame decoder raise `RecursionError`, the
  connection closed, the broker delivered the message again on every reconnect, and the service
  consumed nothing more until its queue was purged. The frame decoder now walks tables and arrays
  without recursion; every nesting that decoded before decodes as before (past 64 levels with one
  WARNING, see "Upgrade notes").
- A command whose `timestamp` property or a timestamp in its headers is outside what Python's
  `datetime` can represent, whose `delivery_mode` is not 0, 1 or 2, whose `expiration` is not a
  number, or with a header value of a type AMQP does not define, is dead-lettered once, before its
  body is read, with one ERROR naming the property or header (`AMQP message property timestamp
  cannot be decoded; dead-lettering`), and consumption goes on; a message that also has a header
  nested too deeply to decode gets one ERROR holding both texts. Such a timestamp closed the
  connection on every delivery; such a `delivery_mode` left the delivery unacknowledged, holding a
  prefetch slot until the connection closed.
- The records about AMQP properties and headers that cannot be used name at most five of them
  (then `and N more`), each cut at 128 characters, with control, invisible, direction and line
  separator characters escaped (a byte that is not UTF-8 as `\xNN`) and a backslash doubled, and
  carry the full count
  (`undecodable_count`, `over_deep_count`, `deep_headers_count`); a sender-chosen header name can no
  longer start a new line in a text log.
- A reply the broker refused as larger than its `max_message_size` is no longer kept in memory until
  Python's garbage collector runs: a service sending many such replies (`KBM_LEDSAS_MAX_PAYLOAD_BYTES`
  at `0` or above the broker's limit) no longer grows by the size of each refused reply.
- The docstrings of `download_json` (an example that checks the decoded type before indexing),
  `upload_stream` (`overwrite`, the progress callback, the errors) and `download_stream`
  (`chunk_size`, the errors it raises) are complete.
- A command that used up its retries and whose final error reply cannot be sent (its reply
  exchange is gone) also logs the `Max retries (N) exceeded, sending to DLQ` ERROR, after the
  reply failure's own ERROR `Failed to send response to reply_to exchange ...`; an alert on the
  `Max retries` line now counts it.
- `Envelope`'s optional fields (`deadline`, `priority`, `job_id`) are optional for type checkers
  too: mypy --strict and pyright strict no longer require them as arguments. Nothing changes at run
  time.
- An invalid `KBM_LEDSAS_SERVICE_NAME` is reported with the service-name rule, as for
  `ServiceApp(service_name=...)` (`a service name is 1 to 64 characters: letters, digits, '.', '_'
  and '-', starting with a letter or digit`), instead of the pattern it is checked with.
- The package docstring's example (`help(kbm_ledsas_sdk)`) is fully annotated: it passes mypy
  --strict and pyright strict.
- `@app.handler` given something that is not callable (`app.handler("X")(5)`) raises
  `errors.ArgumentTypeError`, as the other SDK calls do for an argument of the wrong type. It is a
  `TypeError`, as before, and also a `ValueError`, so `except TypeError` still catches it.
- At shutdown, the first line (`Waiting for N running command(s) to complete...`, or its `...; M not
  started are given back...` form) is logged before the service stops receiving from the broker, so
  a broker that does not answer no longer delays it, and a consumer cancel the broker does not
  confirm within 5 s (or cannot receive) is one INFO record: `AMQP consumer cancel not confirmed
  (...); the broker stops delivering to this service when the connection closes`.
- At shutdown, a command waiting to be retried (it already ran) is no longer counted in `Gave back N
  command(s) without running them`: it has its own INFO line, `Gave back N command(s) waiting to be
  retried, without running them again ...` (field `released_retrying_commands`).
- `Handling command <name>` is logged once per run of the handler: a delivery whose attempts were
  all spent with the broker connection lost is not run and logs `Not running command <name> again:
  ...` instead.
- `ServiceApp.run()` called while an event loop is running (inside an `async def` function, or in
  a notebook) is refused as before with a `RuntimeError`, but now before anything starts, with a
  message that says to call it from synchronous code; if nothing catches it, it is one ERROR line
  (`Usage error: ...`) and exit code 1 instead of a `Fatal error in ServiceApp` traceback.
- A reply the broker refuses as larger than its `max_message_size` (possible when
  `KBM_LEDSAS_MAX_PAYLOAD_BYTES` is `0` or above the broker's limit) is replaced by one `Permanent`
  error reply, so the caller is no longer left without a reply; the command is dead-lettered as
  before.
- When the broker cancels the service's command consumer (its queue was deleted, for example), the
  AMQP client library's own WARNING about it is a DEBUG record now; the SDK's ERROR is unchanged.
- `errors.SDKError(..., user_message=...)` (and a subclass of your own) raised by a handler now
  replies its `user_message`, as the reference says; it was replaced by the generic
  `UnexpectedError` text. It is still retried like any uncaught exception.
- A large list or dict logged through `extra=` no longer grows the record: past the masking limit
  (10 000 items of a field) the rest is written as one `<withheld: ...>` item (a 1 MB field made a
  13 MB record).
- A stop of the health server while a probe connection was being accepted could print `Exception
  ignored ... TypeError` at exit on Python 3.12 and later (seen after a second stop signal); the
  health server now closes every connection before it stops.
- macOS: a health probe that gave up while the event loop was blocked (its client timed out and
  closed the connection) no longer leaves an asyncio `Exception in callback
  RequestHandler.connection_made()` ERROR with a traceback. It is one DEBUG line, and the
  connection is closed.
- The in-memory test double `MockBlobOperations`: `download_bytes`, `download_json` and
  `download_text` take an `azblob://` URI string as well as a `BlobRef`, as the `ctx.blob` calls do,
  and refuse an invalid one with the same error (a string raised `AttributeError`); a blob uploaded
  through the test double can be downloaded by its plain `azblob://<container>/<path>` URI, which
  names its latest version (it used to be found only by the versioned URI the upload returns).
  Each upload is still stored under one key of `MockBlobOperations.blobs`, the versioned URI the
  upload returns (`...?versionId=mock-N`), so `len(mock.blobs)` counts as before. An upload with
  `overwrite=False` is refused only when a blob with that exact path is stored (it was refused too
  when a stored path merely started with it: `a` once `ab` was stored).
- Docs: the container base image keeps setuptools, wheel and Python's bundled `ensurepip`. From
  0.3.7, `ensurepip` holds the same pip and setuptools releases the image installs (pip 26.3 and
  setuptools 84.2.1 at this release; the 0.3.6 image bundled pip 24.0 and setuptools 79.0.1, old
  releases with known vulnerabilities). Removing pip in your image removes only the installed copy
  the build uses; a virtual environment gets its own pip, which that removal does not reach. Do not
  create a virtual environment or run `ensurepip` in the image; install everything at build
  time. The example service's README of 0.3.6 said the base image ships without them.
- Docs: the retry count is kept by each service process. With several replicas a failing command
  runs up to `replicas × KBM_LEDSAS_MAX_RETRIES + 1` times before it is dead-lettered, and its one
  reply comes that much later ("Several replicas" under "Retry Mechanism" in the API reference).
- Docs: a sender's AMQP `expiration` is not reset when the SDK requeues a command for a retry. Once
  it has passed, the broker dead-letters the waiting command (`x-death` reason `expired`): the
  remaining attempts do not run, and there is no reply and no `Max retries` ERROR. Set it above the
  retry budget, or leave it unset ("A sender's message expiration").
- Docs: a blob call against storage that refuses the connection takes about 8-10 s of each
  attempt, so the one reply comes after about 40-50 s with the defaults, which a 60 s wait covers.
  A storage host name that stops resolving takes about 100 s, and storage that does not answer
  about 3 minutes. A sender whose wait is also the command's AMQP `expiration` must raise it for
  those cases (for example to 240 s), or the command is dead-lettered between two attempts, with
  no reply. The figures were 7.5 s, 40 s and "allow 30 s or more".
- Docs: the API reference's dead-letter replay recipe has no default service name or broker URL:
  without a service name it stops with one `error:` line and exit code 2, and a name outside the
  service-name rule or an unset `KBM_LEDSAS_RABBITMQ_URL` is one `error:` line before it connects
  (a malformed name printed a traceback, and the defaults could replay another service's dead
  letters on a local broker). The API reference's sender recipe also stops when
  `KBM_LEDSAS_RABBITMQ_URL` is not set. Both recipes read the URL as set (no quotes are removed). "Logging note" names the keys `json_log_formatter()` keeps for itself (`timestamp`,
  `level`, `logger`, `message`: an `extra=` field with one of these names is left out), and "What
  to alert on" says that a final reply that cannot be sent logs its own ERROR before `Max retries`.
- Docs: the dead-letter replay recipe decodes AMQP properties and header names that are not UTF-8
  as the service does, so such a command is replayed instead of stopping the run; the replay and
  sender recipes report a virtual host that does not exist in one `error:` line instead of a
  traceback. The replay recipe works with `pamqp` 3.3 to 6, so a virtual environment of its own
  needs only `pip install aio-pika`.
- Docs: the verbose health example shows one body per endpoint; `BlobRef.path` is documented with
  its leading `/`; the Transport-security refusals are described as never repeating the user name or
  password (the cleartext refusal names the host); the text log format pads the level name to 8
  characters; the `download_json` example reads a missing key with `.get()`; the "Checking Remaining
  Time" example has its imports; `BlobRef.copy()` is documented as a deprecated alias of
  `model_copy()` that emits no `DeprecationWarning`.
- Docs: [UPGRADING.md](UPGRADING.md) "Upgrading to 0.3.6" now carries the corrections of the 0.3.6
  release notes (the exception types of invalid blob-call arguments, the read-only
  `ServiceApp.service_name`, SDK error messages that must be text, with the `SDKError` and
  `DeadlineExceeded` constructor changes, and the pydantic floor in the checklist), and the 0.3.3
  upgrade notes inline. With a digest pin, an upgrade changes the digest as well as the tag.
- Docs: [COMPATIBILITY.md](COMPATIBILITY.md) says where the base image digests are recorded; the
  README's minimal `Dockerfile` has the example's shape (root-owned `/app`, pip removed); the
  README configuration table lists `KBM_LEDSAS_HEALTH_VERBOSE`, `KBM_LEDSAS_MAX_PAYLOAD_BYTES` and
  `KBM_LEDSAS_ALLOW_INSECURE_AMQP`; the quickstart and example senders wait 60 s; SECURITY.md's
  table says that only the latest release gets security fixes.
- Docs: the quickstart's RabbitMQ and Azurite images and the example's compose file are pinned by
  patch tag and digest; the example's containers and volumes take their names from the Compose
  project (`docker compose -p`) and its network from `HELLO_WORLD_NETWORK`; its README makes the
  virtual environment with any Python 3.11 or newer (`PY=python3`), after a version check.
- Docs: the README's `my_service.py` and the example's `main.py` write their own text log records
  in UTC with a `Z`, as the SDK's are (they used the local time without a zone); the example adds
  the correlation id. Other `extra=` fields are written in the JSON format only.
- Docs: the README quickstart sets `KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576`, as the example does;
  its sender reports storage that cannot be reached within seconds, not after about 90 s; its
  minimal `Dockerfile` keeps the base image's labels and `PIP_ROOT_USER_ACTION` out of your image.
- Docs: the AMQP `content_type` of a command is not checked (the body must be JSON); with
  `KBM_LEDSAS_ALLOWED_CONTAINERS` set, a download URI whose container name is not valid raises
  `ValueError`, as without the list; `copy.replace(ref, uri=...)` needs Python 3.13 or later; the
  error constructors are shown as signatures, not as code to run.
- The example's `send_hello.py` prints a reply's text with control characters escaped, so a reply
  cannot send escape sequences to the terminal.
- The example's `send_hello.py` says `Publishing SayHello ...` only once it has connected and
  found the service's command exchange; the example's local Compose file names its project
  `hello-world` (it was named after its directory, `local`), so its containers and volumes cannot
  mix with another project's.
- Docs: the README's `send_command.py` stops at once with one `error:` line when
  `KBM_LEDSAS_RABBITMQ_URL` or `KBM_LEDSAS_BLOB_CONN_STRING` is not set (it printed a
  `KeyError`) and when `my_service.py` is not running (it waited 60 s), and it publishes its
  command as persistent, as the example does. The README's "Local development" follows the
  example's own "Run it locally" steps instead of a second recipe.
- The README's `send_command.py` reads `KBM_LEDSAS_RABBITMQ_URL` and `KBM_LEDSAS_BLOB_CONN_STRING`
  as the SDK does: surrounding spaces and one matched pair of quotes (`"..."` or `'...'`, as
  `docker run --env-file` passes them) are removed. The example's `send_hello.py` stops with one
  `error:` line when nothing consumes the service's command queue for 5 seconds (a service started
  a moment before has that time to consume), instead of waiting for `--timeout`; it still uses its
  local default broker when `KBM_LEDSAS_RABBITMQ_URL` is not set. The README's `send_command.py`
  gives the service the same 5 seconds to start consuming before it reports that `my_service.py`
  is not running.
- Docs: the README, the example and [UPGRADING.md](UPGRADING.md) show how to pin the base image by
  digest yourself (`docker buildx imagetools inspect`, then `FROM ...@sha256:<digest>`) and that a
  dependency bot can move the digest; [COMPATIBILITY.md](COMPATIBILITY.md) says the base image
  installs the SDK from the release's wheel file (the file on PyPI, checked by its sha256), and
  the README names the tools every Alpine image has (`apk`, BusyBox `wget` and `nc`).
- Docs: the API reference's `upload_stream` example is keyed on `ctx.idempotency_key` with
  `overwrite=True`, so a retried command no longer fails with `ResourceExistsError`; the README's
  `my_service.py` and `send_command.py` and the API reference's complete programs, `replay_dlq.py`
  included, pass `mypy --strict` and pyright in strict mode; a health check that returns a falsy
  value shows a plain `unhealthy` (only a check that raised or timed out carries a reason); the
  start error for unset connection settings is quoted as written; the SDK's own argument refusals
  are `Permanent`, the same exception raised by your code is retried; the health endpoints start
  once the broker connection is up (a liveness probe needs an initial delay above
  `KBM_LEDSAS_CONNECT_TIMEOUT`); a process a container orchestrator restarts while a handler blocks
  the event loop runs the command again from its first attempt; a readiness probe sees a broker that
  stops answering only after the heartbeat timeout; never log the settings object or a dict of it.
- Docs: the API reference says which error constructors refuse a message that is not a `str`
  (`Retryable`, `Permanent`, `DeadlineExceeded`, `SDKError`, and `ContainerNotAllowed` also for its
  `container`; `ArgumentTypeError` takes its arguments as `TypeError` does), and that `user_message`,
  `stage` and `note` reach the caller as written, control and bidirectional characters included: a
  caller that displays them must escape them itself.

- Docs: the API reference has a "Size limits" section: the reply (256 KiB), command (10 MiB) and
  upload (256 MiB) limits and the WARNING each one gets, quoted as written; the
  `KBM_LEDSAS_BLOB_CONN_STRING` row says which unmatched quotes get the WARNING and which stop the
  start; an f-string, `%s` or `str.format()` of a connection setting holds its value, like a JSON
  dump of the settings; the start record is the one log record that carries `deployment_id`; a
  dead letter carries no SDK failure reason, so keep the service's log as long as the dead-letter
  queue keeps messages; the time storage that stops resolving takes depends on the resolver; the
  "tell us" paragraph of the logging rule says when it applies.
- The example's `Dockerfile` sets `KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576`, as its `.env.example`
  does, so an image started without the env file accepts commands up to 1 MiB, not 16 MiB; `-e`
  overrides it. The release SBOM names the supplier of the SDK and of each dependency, and the
  Python version and platform its hashes were resolved for.
- Docs: the API reference has a "ServiceApp" section with the signatures of the constructor, the
  decorators and `run()`, which says to call `run()` from synchronous code; its "Generic Error
  Messages" table says the caller of an `errors.SDKError` with a `user_message` sees that message;
  the `BlobRef.copy()` note names the checkers that flag it; the logging rule says when its rules 5
  and 6 apply. The README installs into a virtual environment, its minimal `Dockerfile` sets
  `KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576` as the example's does, and its quickstart says what the
  caller sees without a `user_message`. [COMPATIBILITY.md](COMPATIBILITY.md) names the `pamqp`
  release each `aiormq` 7.2.x needs; `THIRD_PARTY_NOTICES.txt` names the dependencies that ship a
  `NOTICE` file.
- The example's `main.py` replaces a lone surrogate in the name (`"\ud800"` in the command's
  JSON) with `?` before it echoes it, so the reply can be written; its `send_hello.py` prints its
  header lines before an error line also when both go to one pipe; its tests no longer read its
  README (the repository's own tests check it).

### Security

- A broker URL whose password holds an unencoded `@`, `/`, `?` or `#` (in any order) is masked in
  every SDK log record and error message. In every SDK log record and error message that quotes a
  broker URL, the client library's records the SDK writes included, everything between `amqp://` /
  `amqps://` and the last `@` of the URL is masked, even when the text around it holds quotes or
  angle brackets; where the host as read may be part of the password, no text names it, and each
  part of the password between those characters that is two characters or longer is masked wherever
  an SDK text quotes it (as written; a two-character part only where no letter or digit is next to
  it; the whole password, also percent-encoded or decoded, when it is six characters or longer).
  Those parts are not masked inside the SDK's own setting names, which stay readable
  (`KBM_LEDSAS_RABBITMQ_URL`).
  Every decision the SDK takes about the broker's host (the cleartext refusal, the loopback checks)
  uses the host the client library connects to, so such a URL cannot pass the cleartext check by
  looking local. In 0.3.6, a password with an unencoded `@`, then `/`, then `#` or `?` was accepted:
  part of it was read as the host, and a piece of it appeared in the `Connecting to the AMQP broker
  at ...` INFO record and the `Could not connect ...` ERROR. Such a URL now gets the WARNING of the
  first upgrade note, and a future release refuses it. If you used such a password, rotate it. On
  any version, write the password percent-encoded (`@` as `%40`, `/` as `%2F`, `#` as `%23`, `?` as
  `%3F`), and do not set `KBM_LEDSAS_ALLOW_INSECURE_AMQP` to get past a connection error.
- A configured secret (the broker password, the storage `AccountKey` or SAS signature) is also
  masked where an error text, a log record, a `user_message` or a status text splits it across lines
  or with other whitespace, a control or format character, or an escaped `\n`, `\r` or `\t`, and
  in any percent-encoding of it: any of its characters as `%XX`, with upper- or lower-case hex
  digits (for example `urllib.parse.quote(key)`, which keeps `/`), a space also as `+`.
- The sample callers (the example's `send_hello.py`, the README's `send_command.py`, and the
  sender and `replay_dlq.py` recipes of the API reference) no longer print any part of the broker
  user name or password; before, a password with an unencoded `/` could appear in their output.
  They refuse a URL whose user name or password holds an unencoded `@`, `/`, `#`, `?` or `\`
  before connecting, with how to percent-encode it, name the broker only by host and port, and
  name only the class of a storage error. They print the reply's text with control characters
  escaped. **Action:** if you copied one of them, copy it again.
- A broker URL with an `@` after its first `/`, `?` or `#` (an `@` in a query value, the virtual
  host or the fragment, or a password with an unencoded `/`, `?` or `#`) is logged as
  `amqp://***:***@<host withheld>`: the text after the last `@` is no longer shown either, because
  it may be part of a query value, the virtual host or the password rather than the host. Earlier
  releases showed it in the host position, so a query value such as `?connection_name=team@<text>`
  was logged and reported as the host. The URL is still used as the AMQP client library reads it,
  with the WARNING of the first upgrade note. **Action:** none; write an `@` in the virtual host or
  the query as `%40`.
- The SDK's log formatters no longer write the connection settings in clear: `json_log_formatter()`
  and both `KBM_LEDSAS_LOG_FORMAT` formats write the broker URL and the storage connection string of
  the configuration as `**redacted**` when a record carries them as a field (`extra={"config":
  dict(config)}`), inside a nested value, as a message argument or as the message itself, and the
  broker password and the storage account key as `***` in every text of the record (the message,
  every field, an exception's text and the traceback). Code that reads the values gets the
  real ones, as before. **Action:** do not pass `dict(config)` or `vars(config)` to `json.dumps` or
  another serializer: they hold the real values; use `config.model_dump()` (it redacts both
  settings) or `repr(config)`.

## [0.3.6] - 2026-10-20

Security, dependency and reliability release, upgrading from 0.3.3 (0.3.4 and 0.3.5 were not
released: numbers skipped). No public method or parameter was removed or renamed, but some behaviour
changes and input that was never valid is now refused: read the upgrade notes and
[UPGRADING.md](UPGRADING.md). The [API reference](docs/SDK_API_REFERENCE.md) has the full detail.

### Upgrade notes

- **One reply per command.** An attempt that will be retried no longer replies; the one reply is the
  result, a non-retryable error, or the last attempt's error. **Action:** stop at the first reply,
  and allow for the retries in the caller's timeout (the backoff alone is 7 to 10 s with the default
  3 retries).
- **Stricter envelopes.** `sent_at` / `deadline` must be ISO 8601 text, `priority` an integer,
  `schema_version` / `message_version` 1 to 4 ASCII digits on each side of the dot, and `reply_to`
  may not name a `cmd.`, `dlq.` or `amq.` exchange; such a command is dead-lettered before its
  handler runs. `"reply_to": null` now means fire-and-forget. **Action:** fix the sender; a caller
  that used `amq.topic` as its `reply_to` declares a reply exchange of its own.
- **Handlers are checked at registration** (when your module is imported): a name not matching
  `^[A-Za-z][A-Za-z0-9_]*$` (at most 64 characters), a version not like `1.0`, or a function that is
  not `async def` taking `(ctx, payload)` raises `ValueError` / `TypeError`. **Action:** rename the
  command (callers send the new name) or fix the handler.
- **Message models and `BlobRef` are read-only.** Assigning a field of `Envelope`, `Command`,
  `Response`, `Status` or `BlobRef` raises `ValidationError` ("Instance is frozen"; in a handler,
  the command is replied `Permanent`, not retried, with an ERROR naming `model_copy(update=...)`);
  `Command` /
  `Response` / `Status` refuse an envelope of another `type`; `BlobRef(uri=..., version_id=...)`
  raises (`BlobRef` takes only `uri`). **Action:** use `model_copy(update={...})`, and put a version
  in the URI as `?versionId=<version>`.
- **Handler results.** Any returned dict is a successful reply (a top-level `error` key no longer
  fails the command) and `None` replies `{}`. A result with no JSON form, with `bytes` anywhere, or
  larger than `KBM_LEDSAS_MAX_PAYLOAD_BYTES` is replied `Permanent`, not retried. **Action:** raise
  to fail a command; return text (`data.decode()`) or a blob reference.
- **Blob arguments are checked before any I/O.** Malformed blob URIs (a container name storage
  refuses, user info, a port, a query other than `versionId`, a fragment, a backslash, control
  characters, a name over 1024 characters) and invalid upload paths raise `ValueError`; `overwrite`
  must be `True` or `False`, `upload_bytes` data and `upload_stream` chunks bytes-like, and
  `emit_status` `stage` / `note` text (a `str`-valued `Enum` still works). **Action:** parse URIs
  with `BlobRef.from_uri()` and pass text to `upload_text`.
- **`download_json` / `upload_json` take only a JSON object or array.** A scalar root raises
  `ValueError` on download (0.3.3 returned it) and `TypeError` on upload. **Action:** use
  `download_text` / `upload_text` for other JSON values.
- **Configuration is checked at start.** The broker URL must be `amqp://` or `amqps://` with a host
  and percent-encoded credentials; `no_verify_ssl` set to any value except `0` is refused unless
  `KBM_LEDSAS_ALLOW_INSECURE_AMQP=1`; `?heartbeat=` must be a whole number from 0 to 600; boolean
  settings must be booleans; the storage connection string needs a usable credential; a health port
  already in use stops the start. **Action:** fix the setting the one-line `Configuration error`
  names (for a private certificate authority use `?cafile=<path>`), and give each service on a host
  its own `KBM_LEDSAS_HEALTH_PORT`.
- **A redelivery after a lost connection counts as an attempt.** It counts toward
  `KBM_LEDSAS_MAX_RETRIES`, and the command is dead-lettered with one reply once they are spent. A
  handler that blocks the event loop longer than about two heartbeat intervals loses the connection.
  **Action:** run blocking work with `await asyncio.to_thread(...)`.
- **Log changes.** A retried failure logs one WARNING per attempt (a traceback only on the last);
  JSON and text timestamps are UTC ISO 8601 with milliseconds and a `Z`; the text format adds
  `key=value` fields. **Action:** alert on the `Max retries (N) exceeded` ERROR instead of `Uncaught
  exception in handler`, and update log parsers.
- **`/ready` follows the broker.** It answers `503` during a broker outage, after the broker cancels
  the consumer, and while the service stops. **Action:** none, unless a probe expected `200`
  throughout.
- **Long handlers.** RabbitMQ takes back a command unacknowledged for longer than its
  `consumer_timeout` (30 minutes by default). **Action:** have it raised for longer handlers.
- **Deep bodies.** A command body nested more than 256 levels deep is dead-lettered. **Action:**
  flatten it, or send a blob reference.
- **Dependency floors.** A pin of `cryptography` below 50.0.0, `aiohttp` below 3.14.4 or
  `azure-core` below 1.38.0 no longer resolves. **Action:** raise the pin.
- **Numeric container user.** The example `Dockerfile` ends with the numeric `USER 1000:1000` (in
  0.3.3 it ended with the named `USER appuser`), so a pod with `runAsNonRoot: true` and no
  `runAsUser` is admitted. **Action:** end your own `Dockerfile` the same way, or set `runAsUser:
  1000` in the pod.

### Added

- **Container base image** `ghcr.io/kebormed/kbm-ledsas-base-direct:<version>`: Python 3.11 on
  Alpine Linux (`linux/amd64`, `linux/arm64`) with that SDK version installed from PyPI and pinned
  (`PIP_CONSTRAINT`), user `kbmuser` (uid 1000), working directory `/app`. See
  [COMPATIBILITY.md](COMPATIBILITY.md#container-base-image).
- **`KBM_LEDSAS_ALLOWED_CONTAINERS`** (optional): the containers `ctx.blob` may use; any other
  raises `errors.ContainerNotAllowed` (a `PermissionError`, replied `Permanent`) before storage is
  called. Unset, nothing is restricted.
- **`KBM_LEDSAS_HEARTBEAT`** (default 60 s, `0` to `600`, `0` off): the AMQP heartbeat the SDK asks
  for. 0.3.3 set none, so the AMQP client library's default of 60 s applied. A dead broker is
  noticed after `3 × (interval + 1)` seconds plus up to half an interval: 183 s at the default,
  plus up to 30 s. A valid `?heartbeat=` in the URL wins.
- **`KBM_LEDSAS_CONNECT_TIMEOUT`** (default 15 s): one broker connection attempt fails the start
  within it, with one ERROR line.
- **`from kbm_ledsas_sdk import BlobOperations`**, the type of `ctx.blob`.
- **WARNINGs** for a misspelled `KBM_LEDSAS_*` variable, `KBM_LEDSAS_PREFETCH` below
  `KBM_LEDSAS_CONCURRENCY`, no handler registered, a handler timeout above the broker's default
  `consumer_timeout`, a too-small memory limit, cleartext storage on another host, an overriding
  `KBM_LEDSAS_SERVICE_NAME`, and an event loop blocked for 1 s or more.
- **More record fields:** every per-command record carries `message_id`, `command_name`, `trace_id`,
  `idempotency_key` (and `job_id`); records about an unusable message body carry `amqp_message_id`,
  `amqp_correlation_id` and `body_bytes`; the start record carries `sdk_version`.

### Changed

- `aio-pika` 10.x is accepted (`>=9.4.0,<11.0`); `aiormq` (`>=6.8.0,<8.0`) and `pamqp`
  (`>=3.3.0,<5.0`) are declared, since the SDK imports them. `pydantic>=2.8.0` (was `>=2.5.0`),
  the first with Python 3.13 wheels; the `azure-storage-blob` range is unchanged.
- Errors that cannot succeed on a retry (a storage HTTP 4xx other than 408/429, an invalid blob URI,
  content that is not JSON or UTF-8, invalid SDK-call arguments) are replied `Permanent` and
  dead-lettered at once, with one ERROR line. Exception types are unchanged.
- A handler's `CancelledError` or other `BaseException` is a handler failure (retried, then one
  `UnexpectedError` reply); `SystemExit` / `KeyboardInterrupt` in a handler is replied `Permanent`
  instead of ending the process.
- A passed `deadline` replies `DeadlineExceeded` without a retry.
- A reply's `correlation_id` is returned exactly as sent (it was lowercased).
- Reply payload keys are converted as `json.dumps` does, at every level; colliding keys and keys
  with no JSON form are refused, with an error naming where.
- `upload_json` writes `NaN` / `Infinity` as `null`; `upload_json` / `upload_text` set a JSON /
  text content type.
- `download_stream` honours `chunk_size` (one ranged request per chunk, pinned to the blob's ETag)
  and retries a blob that changed mid-download.
- Blob calls give up sooner: about 10 s against a refused connection, about 40 s against storage
  that never answers.
- Every `KBM_LEDSAS_*` value has surrounding whitespace and one pair of matching quotes removed; an
  empty `KBM_LEDSAS_SERVICE_NAME` is read as unset.
- Startup failures (broker refused or unreachable, unknown virtual host, refused credentials, a
  queue declared with other arguments, a bad setting) are one ERROR line naming the cause, then the
  exit line; no traceback.
- Configured secrets (the broker password, the storage `AccountKey` and SAS) are masked in every
  log record and in every text the SDK sends to a caller: error messages, `user_message` and status
  `stage` / `note`; a handler's result is sent as returned. Credentials and tokens are masked in
  handler exceptions and `ctx.logger` records. `repr()` of `SDKConfig.rabbitmq_url` /
  `blob_conn_string` is `'**redacted**'` (`str()` and the value are unchanged).
- A broker outage or restart logs one WARNING and, on recovery, one INFO; no ERROR, no traceback.
- A consumer the broker cancels (its queue deleted, or its node down) is noticed: one ERROR,
  `/ready` answers `503`, and the SDK declares the queue and consumes again.
- Without your own logging setup, other code's warnings also use `KBM_LEDSAS_LOG_FORMAT`.
- Health checks time out after 2 s (`timeout=`, at most 60 s); a failing check is logged once when
  it starts failing, secrets masked; slow and idle health connections are closed.
- On SIGTERM the service stops consuming and gives back commands not yet started at once; a second
  SIGTERM or Ctrl+C cancels the running handlers.

### Fixed

- SIGTERM during a broker outage no longer hangs: each broker operation of the shutdown is bounded
  (5 s), and unconfirmed commands are left for the broker to redeliver.
- A retry backoff no longer delays shutdown, and handlers that can no longer reply are cancelled.
- A broker restart while a command runs no longer dead-letters it: the redelivery is settled by the
  command still in progress, which runs once.
- A refused reply no longer leaves a broker channel open.
- A message with AMQP properties that are not valid UTF-8 is dead-lettered once, instead of
  dropping the connection on every redelivery.
- A `message_id` can be reused as soon as its reply has arrived.
- A stop signal during startup exits cleanly, with code 0.
- `deployment_id` drops a matched pair of surrounding quotes. It is read from
  `KBM_LEDSAS_DEPLOYMENT_ID`, or from its older alias `KBM_LASTCOMMITID` when
  `KBM_LEDSAS_DEPLOYMENT_ID` is unset or blank, as in 0.3.3. The SDK sets neither.
- README: the quickstart reads only from its input container and writes its result to a container
  it chooses (see "Security model" in the API reference); the configuration table lists every
  common setting. `KBM_LEDSAS_CONTAINER` is documented as informational: it never
  selected a container.
- Example service: builds `FROM` the base image, keeps its code read-only, removes pip at the end of
  the build, logs in `KBM_LEDSAS_LOG_FORMAT`; its sender reports an error reply in one line, lets
  the command expire after `--timeout` and cleans up on SIGTERM.

### Security

- `aiohttp>=3.14.4` (was `>=3.8.0`): fixes CVE-2026-69244, CVE-2026-111063, CVE-2026-111064 and GHSA-2g87-pp6c-29x5.
- `cryptography>=50.0.0` (transitive, was `>=48.0.1`): fixes CVE-2026-69247 (GHSA-g6cj-pr64-35w5).
- `azure-core>=1.38.0,<2.0` (no floor before): fixes CVE-2026-21226 (PYSEC-2026-1208); an in-place
  upgrade no longer keeps an older `azure-core`.
- `KBM_LEDSAS_ALLOWED_CONTAINERS` limits what a command can make the service do with its storage
  credential; see "Security model" in the [API reference](docs/SDK_API_REFERENCE.md#security-model).

### Known limitations

- The 256-level nesting limit is checked on the parsed body. A body that Python's own JSON parser
  gives up on first (at about 1000 levels on 3.11), including a repeated key nested that deep, can
  be dead-lettered on 3.11 and processed on 3.13: send standard JSON without repeated keys.

## [0.3.5]

Not released; number skipped. Its changes are part of 0.3.6.

## [0.3.4]

Not released; number skipped, no changes.

## [0.3.3] - 2026-07-10

### Changed

- **Unroutable responses now dead-letter the command instead of vanishing.**
  Responses (and status updates) are published with the AMQP *mandatory*
  flag. Previously, if your `reply_to` exchange existed but had **no queue
  bound** for the `response` routing key, the publish "succeeded", the
  response was silently dropped by the broker, and the command was ACKed as
  if delivered. Now the broker returns the message, `send_response()` reports
  the failure, and the command is NACKed to the dead-letter queue — the same
  path as a missing exchange, with one clean ERROR line and no traceback
  noise. Status updates remain best-effort (a single WARNING, processing
  continues).

  **Action required only if you relied on the old silent behavior:** bind a
  queue to your reply exchange (declare it `durable=True, auto_delete=False`
  — see `examples/hello_world_service/scripts/send_hello.py`), or set
  `reply_to` to `""` for fire-and-forget. Correctly wired reply
  infrastructure is unaffected. See [UPGRADING.md](UPGRADING.md) for the full
  upgrade guide and [COMPATIBILITY.md](COMPATIBILITY.md) for the support matrix.

### Added

- **`reply_unroutable_failures` counter** on the transport, bumped alongside
  `reply_publish_failures` when a reply failed specifically because the
  exchange existed but had no bound queue — so operators can tell "reply
  exchange missing" apart from "reply queue missing/unbound".

### Fixed

- **The per-message retry counter is now size-bounded** (oldest-entry
  eviction at 10,000 tracked messages). In long-running multi-replica
  deployments, a requeued message whose redelivery landed on another replica
  used to leave an orphaned counter slot forever — a slow, unbounded memory
  growth. Eviction only resets that message's local retry budget.

## [0.3.2] - 2026-07-02

First public release of the KeborMed LEDSAS SDK. The SDK connects directly to
RabbitMQ and Azure Blob Storage, and provides the handler-based programming model
for building LEDSAS data-processing services.

### Added
- `ServiceApp` with the `@app.handler(...)` decorator for registering async handlers.
- Azure Blob helpers: `download_bytes`/`text`/`json`/`stream` and
  `upload_bytes`/`text`/`json`, including memory-bounded streaming for large files.
- Typed Pydantic v2 models for blob references and message envelopes.
- Built-in retries and a per-handler timeout, with `Retryable`, `Permanent`, and
  `DeadlineExceeded` error classes.
- Health & readiness HTTP endpoints (`/health`, `/ready`, `/livez`, `/readyz`) with
  pluggable liveness/readiness checks and optional `deployment_id` reporting.
- Structured JSON logging, exposed via `json_log_formatter()`.
- Full type hints (`py.typed`); requires Python 3.11+.

[Unreleased]: https://github.com/Kubyk-Health/kbm-ledsas-sdk/compare/v0.3.7...HEAD
[0.3.7]: https://github.com/Kubyk-Health/kbm-ledsas-sdk/compare/v0.3.6...v0.3.7
[0.3.6]: https://github.com/Kubyk-Health/kbm-ledsas-sdk/compare/v0.3.3...v0.3.6
[0.3.3]: https://github.com/Kubyk-Health/kbm-ledsas-sdk/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/Kubyk-Health/kbm-ledsas-sdk/releases/tag/v0.3.2
