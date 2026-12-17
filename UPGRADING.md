# Upgrading

What to check or change when you upgrade `kbm-ledsas-sdk`. Each change is described in full in
[CHANGELOG.md](CHANGELOG.md) and the [API reference](docs/SDK_API_REFERENCE.md).

## Upgrading to 0.3.7 (from 0.3.6)

A hardening release. No public method or parameter was removed or renamed, and the AMQP envelope
(schema `1.0`) and the topology are unchanged, and no setting was added, removed or renamed. What
changes is mostly in the logs: some records change level or text, and the SDK now logs one WARNING for a value a future release will
refuse (this release still accepts it). Each change is listed below with what to do; the
[CHANGELOG](CHANGELOG.md) has the full list.

In short:

| Change | Who is affected | Action |
|---|---|---|
| Some SDK log records change level or text | Log alerts and log searches on those records | Check them against "Log records that change" |
| New WARNINGs for values a future release refuses | A service that logs one of them after the upgrade | Fix the value the WARNING names ("WARNINGs for values a future release refuses") |
| A broker user name or password with unencoded `@`, `/`, `?`, `#`, quotes, brackets or control characters gets a WARNING | `KBM_LEDSAS_RABBITMQ_URL` | Percent-encode them ("Configuration") |
| The minimum `pydantic` is 2.8.2 | A project that pins `pydantic` below 2.8.2 | Raise the pin (checklist, step 1) |
| The `[dev]` extra needs `pytest>=9.0.3`, `pytest-asyncio>=1.3` and `black>=26.10.1` | A project that installs `kbm-ledsas-sdk[dev]` with lower pins of them | Raise the pins (checklist, step 1) |
| `errors.SDKError` with a `user_message` replies that message | A caller that relied on the generic text for it | None, unless that applies ("Error replies") |
| A wrong-typed argument of an SDK call or an error class raises `errors.ArgumentTypeError` | Code that checks the exact exception class | None for `except TypeError` / `except ValueError` ("Blob calls") |
| The base image of this release is `0.3.7-current` | Container builds | Build on it; with a digest pin, change the digest too ("Containers") |

### Checklist

1. Upgrade with `pip install -U --upgrade-strategy eager kbm-ledsas-sdk==0.3.7`, and raise any pin
   of `pydantic` below 2.8.2 (the new minimum; it was 2.8.0: pydantic 2.8.0 needs pydantic-core
   2.20.0, which has no wheel for Python 3.13 or later on macOS on Apple silicon). The
   security floors are those of
   0.3.6: raise any pin of `cryptography` below 50.0.0, `aiohttp` below 3.14.4 or
   `azure-core` below 1.38.0. If you install the `[dev]` extra, raise any pin of `pytest` below
   9.0.3, `pytest-asyncio` below 1.3 or `black` below 26.10.1 (its new floors; pip reports a
   conflict otherwise). On Python 3.14 or newer, pin `pydantic` (if at all) to a release that has
   wheels for that Python: the floor, 2.8.2, does not install there (its pydantic-core has no
   such wheel and does not build).
2. In a container, build on `ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current`. With a digest
   pin, change the digest as well as the tag: `docker buildx imagetools inspect
   ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current --format '{{.Manifest.Digest}}'` prints the
   digest to pin (see "Containers").
3. Check your log alerts and log searches against "Log records that change" below.
4. Check that the user name and password in `KBM_LEDSAS_RABBITMQ_URL` are percent-encoded (see
   "Configuration"), then start the service against your configuration and read its first log
   lines for the new WARNINGs (see "WARNINGs for values a future release refuses").
5. Run your tests against 0.3.7 before you roll it out.

### Log records that change

- **A blob content error logs one ERROR, not two.** When `download_json` / `download_text` cannot
  decode a blob's content (not JSON, nested too deeply, a scalar root, not UTF-8), the blob call's
  own record is now a WARNING (it was an ERROR); the one ERROR is the handler layer's, when the
  handler does not catch the error. A handler that catches it now sees one WARNING instead of an
  ERROR. **Action:** alert on the handler layer's ERROR, or move the rule to the WARNING.
- **The closing ERROR line of a failed start names the class by its short name:** `ServiceApp
  exiting (startup failure already reported above). Reason class: TransportUnavailable` (was
  `... Reason class: kbm_ledsas_sdk.transport.base.TransportUnavailable`), and likewise
  `HealthServerStartFailure`. A broker that refuses the login ends the same way, with `Reason
  class: TransportUnavailable` and the ERROR `AMQP authentication refused by the broker at ...`.
  **Action:** match the short class name, or alert on the first ERROR of the failed start and the
  exit code 1.
- **The health server's start line names all four paths:** `Health server listening on
  http://127.0.0.1:8090 (/health, /ready, /livez, /readyz)` (was `... (/health, /ready)`).
  **Action:** match `Health server listening on` (or the address) instead of the end of the line.
- **A broker restart or an abrupt loss logs the SDK's one WARNING and one INFO only.** During an
  outage of the service's own broker connection, the client library's WARNINGs about the close
  and about each reconnect attempt (`Unexpected connection close from remote ...`, `Server
  connection ... was stuck. No frames were received in N seconds.`, `Connection attempt to "..."
  failed: ... Reconnecting after 5 seconds.`) are DEBUG records, which are not
  written. The library's ERRORs keep their level, and so do its records about any other
  connection. **Action:** alert on the SDK's `Lost the connection to the AMQP broker` WARNING; it
  is followed by the INFO `Reconnected to the AMQP broker; consuming commands again`.
- **A refused registration is one log line, not a traceback.** A refused `@app.handler` (a handler
  written with `def`, or a command name or version that is not valid), a refused
  `@app.liveness_check` / `@app.readiness_check` (a name or timeout that is not valid, a duplicate
  name, a check that takes arguments) or a refused `ServiceApp(service_name=...)`, not caught, is
  reported as one `Configuration error: ...` ERROR line in the SDK log format, and the exit code
  stays 1. The calls still raise `TypeError` / `ValueError` when your module is imported.
  `KBM_LEDSAS_DEBUG=1` keeps the traceback. **Action:** a check that looks for the traceback
  looks for the `Configuration error` line instead.
- **The closing line of a forced stop counts the cancelled commands:** "All active tasks ended; N
  of them cancelled and given back without a reply" (field `cancelled_commands`) after a second
  signal, or when the broker cannot be reached at shutdown, instead of "All active tasks
  completed".
- **The first shutdown line counts only the commands that are running:** `Waiting for N running
  command(s) to complete...`, or `Waiting for N running command(s) to complete; M not started are
  given back...` (fields `running_commands`, `unstarted_commands`), instead of `Waiting for N
  active tasks to complete...`. **Action:** match `Waiting for` and read `running_commands`.
- **A broker URL with an `@` after its first `/`, `?` or `#` is written
  `amqp://***:***@<host withheld>`** in every SDK log record and error message (the `Connecting to
  the AMQP broker at ...` INFO, a connection ERROR): the text after its last `@` may be part of a
  query value, the virtual host or the password, so it is no longer shown in the host position.
  **Action:** a log search on the broker host of such a URL stops matching; write an `@` in the
  virtual host or the query as `%40`, and the host is shown again.
- **The SDK's log formatters write the connection settings as `**redacted**`**
  (`json_log_formatter()` and both `KBM_LEDSAS_LOG_FORMAT` formats), in a record's fields
  (`extra={"config": dict(config)}`), nested values, message arguments and the message itself, and
  the broker password and the storage account key as `***` in every text of the record. Code that reads the settings
  gets the real values, as before. **Action:** never pass `dict(config)` or `vars(config)` to
  `json.dumps` or another serializer of your own: they hold the real values; use
  `config.model_dump()` (it redacts both) or `repr(config)`. Only `repr()` of a setting is
  redacted: an f-string, a `%s` or `str.format()` of `config.rabbitmq_url` (or of the storage
  connection string) writes its value, which only the SDK's formatters mask: do not put the two
  values into text of your own.
- **The cleartext refusal names a loopback address other than `localhost`, `127.0.0.1` or `::1`
  correctly:** `amqp:// to host '127.0.0.2' would transmit credentials in cleartext: only
  localhost, 127.0.0.1 and ::1 are exempt from this check. ...` (was `... to non-loopback host
  ...`), and its acknowledgment with `KBM_LEDSAS_ALLOW_INSECURE_AMQP=1` reads `amqp:// to host
  127.0.0.2 (only localhost, 127.0.0.1 and ::1 are exempt from the cleartext check) — ...`. The
  refusal itself is unchanged.
- **A quoted broker URL followed by an inline `# comment`** in an env file is refused, as before,
  with a message that names the comment (`It looks like it carries an inline '# comment' after the
  closing quote: ...`) instead of the quote hint.
- **A command that used up its retries and whose final error reply cannot be sent** (its reply
  exchange is gone) logs the `Max retries (N) exceeded, sending to DLQ` ERROR too, after the
  reply failure's own ERROR `Failed to send response to reply_to exchange ...`. **Action:** none;
  an alert on `Max retries` now counts such a command.
- **A command whose AMQP headers nest deeper than this SDK decodes** is dead-lettered once with one
  ERROR naming the header (`AMQP message header headers[<name>] is nested too deeply to decode;
  dead-lettering`), and consumption goes on. At Python's default recursion limit that is a header
  deeper than 333 levels when it is a chain of tables only, or 499 levels when it is a chain of
  arrays only; a mix of tables and arrays is at or between the two. 0.3.6 could not decode a header
  nested that deep either: such a message stopped the consumer, which lost its connection on every
  delivery. A command whose `timestamp` (property or header) is out of range for Python's
  `datetime`, whose `delivery_mode` is not 0, 1 or 2, or whose `expiration` is not a number is
  dead-lettered the same way (`AMQP message property timestamp cannot be decoded;
  dead-lettering`); a message with both gets one ERROR holding both texts. These two ERRORs, and the
  WARNING for a property value or a top-level header name that is not UTF-8 (a name inside a
  header's value is kept as decoded and the message processed, as in 0.3.6), name at most five
  properties or headers (then `and N more`), with control, invisible, direction and line separator
  characters escaped (a byte that is not UTF-8 as `\xNN`) and a backslash doubled, and carry the
  full count. **Action:** none; an alert on ERROR records sees the two ERRORs (the not-UTF-8
  record stays a WARNING, as in 0.3.6).
- **New records:** one INFO at start when `KBM_LEDSAS_MAX_PAYLOAD_BYTES` is not set
  (`KBM_LEDSAS_MAX_PAYLOAD_BYTES is not set: commands up to 16 MiB are accepted (the default). A
  future release lowers the default to the documented limit of one command, 10 MiB ...`); one
  WARNING (once per process for each command name) when a handler times out while threads of the
  default executor still run (`N thread(s) of the default executor still running after a handler
  timeout: ...`, field `running_threads`; the count takes in every such thread, started with
  `asyncio.to_thread` or `loop.run_in_executor` by this command or by another one), with `Waiting
  for N worker thread(s) ...` at shutdown while such threads run; and one WARNING at start when AMQP
  heartbeats are off (`KBM_LEDSAS_HEARTBEAT=0`, or `?heartbeat=0` in the broker URL: `AMQP
  heartbeats are off (KBM_LEDSAS_HEARTBEAT=0): a broker or network path that stops answering
  without closing the connection is not detected, ...`); the setting works as before.

### WARNINGs for values a future release refuses

Each WARNING says what a future release will do. The value still works in 0.3.7.

- **Size limits, one WARNING per event:** a reply whose serialized result is above 256 KiB, a
  command received above 10 MiB (envelope and payload together), a blob upload above 256 MiB with
  `upload_bytes`, `upload_json` or `upload_text`. The WARNING names the sizes, never the data. A
  blob written with `upload_stream` gets one WARNING when the stream first goes over 256 MiB, and
  is not refused later. **Action:** keep large data in blobs and pass a reference; split very
  large data across several blobs.
- **AMQP headers nested more than 64 levels deep:** the header does not stop the message, which
  goes on to the usual checks, with one WARNING: `AMQP message header headers[<name>] is nested more
  than 64 levels deep. The command is processed; a future release dead-letters such a message. Nest
  header values at most 64 levels deep.` The headers table is level 1. The WARNING comes once per
  message in each service process: a retry or another delivery with the same message id and body
  (the body compared by its length and first 256 bytes) is not warned about again while it is among
  the 10,000 such messages the process saw most recently.
  **Action:** nest header values at most 64 levels deep.
- **`KBM_LEDSAS_MAX_PAYLOAD_BYTES` above 10 MiB, or `0`,** gets one WARNING at start: a future
  release lets this setting only lower the 10 MiB limit of one command. Left unset, it is not
  warned on, and a future release lowers the largest accepted command to 10 MiB. **Action:** set
  it to `10485760` or less, and send large data in a blob.
- **An integer setting written with characters other than the ASCII digits 0-9** (and an optional
  leading `-`) is still read, with one WARNING per setting. **Action:** write plain ASCII digits.
- **A broker URL with an `@` after the first `/`, `?` or `#`** that follows `amqp://` / `amqps://`
  (what a user name or password with an unencoded `@`, `/`, `?` or `#` looks like, and what an
  unencoded `@` in the virtual host or in a query value looks like) gets one WARNING per process at
  start (`KBM_LEDSAS_RABBITMQ_URL holds an '@' after a '/', '?' or '#'. ...`), which names no part
  of the URL. It is used as in 0.3.6: the AMQP client library reads it as before. No log record or
  error message names a host that may be part of the password (such a URL is written
  `amqp://***:***@<host withheld>`), and each part of the password between
  its `@`, `/`, `?` and `#` that is two characters or longer is masked where an SDK text quotes it
  (as written; a two-character part only where no letter or digit is next to it), as is the whole
  password, also percent-encoded or decoded, when it is six characters or longer. Every decision the
  SDK takes about the broker's host uses the host the client library connects to: an `amqp://` URL
  of this shape to a host that is not on this machine is refused at start, as in 0.3.6, now without
  naming the host. **Action:** encode the user name and password with `urllib.parse.quote(value,
  safe='')` (`@` as `%40`, `/` as `%2F`, `?` as `%3F`, `#` as `%23`, `:` in a user name as `%3A`),
  write an `@` in the virtual host or in a query value as `%40`, and do not set
  `KBM_LEDSAS_ALLOW_INSECURE_AMQP` to get past a connection error.
- **An unencoded quote, angle bracket, square bracket or control character in the broker user name
  or password** (`"` as `%22`, `'` as `%27`, `<` as `%3C`, `>` as `%3E`, `[` as `%5B`, `]` as `%5D`,
  an ASCII control character as `%00`-`%1F` or `%7F`) gets one WARNING per process at start
  (`KBM_LEDSAS_RABBITMQ_URL holds an unencoded quote, angle bracket, square bracket or control
  character in its user name or password. The URL is used ...`), which names no part of the URL.
  **Action:** `urllib.parse.quote(value, safe='')` encodes all of them.
- **A `progress_callback` that is neither `None` nor callable** (`upload_stream`, `download_stream`)
  is ignored, with one WARNING per process and call before anything is sent to or read from storage;
  a future release refuses it with a `TypeError`. **Action:** pass a callable or `None`.
- **`BlobRef.from_uri()`, `BlobRef(uri=...)` and `BlobRef.model_validate()` given `bytes`** are
  decoded as before, with one WARNING per process. **Action:** pass a `str`.
- **A storage connection string with an unmatched quote that the storage client still reads** (the
  quote is read into the first or the last setting: `"DefaultEndpointsProtocol=https;...` or
  `...;EndpointSuffix=core.windows.net"`) gets one WARNING at start (`KBM_LEDSAS_BLOB_CONN_STRING
  starts or ends with a quote character that is not part of a matching pair: ...`), which names no
  part of the value; earlier releases started silently, and every storage call then failed. One the
  storage client cannot read with the quote (a quote after the last `;`, as in `...;"`, a quote
  after the `AccountKey`, or one in front of a first setting the string needs, as in
  `"BlobEndpoint=...`) stops the start, as in 0.3.6; the message now names the quote, also when it
  follows the `AccountKey` (`its AccountKey contains a quote character, ...`, instead of suggesting
  that a trailing `=` was cut off); it names the `AccountKey` setting, never its value. **Action:**
  quote the whole value with one matching pair of quotes, or not at all.
- **A blob URI or upload path that ends with whitespace** (`azblob://data/report.json `,
  `path="report "`) keeps it in the blob name, as before, with one WARNING per process (`A blob URI
  or upload path ends with whitespace; ...`). A URI that starts with whitespace is already refused;
  an upload path or blob name that starts with whitespace gets the WARNING below. **Action:**
  remove it.
- **An upload path or blob name that starts with whitespace** (`path=" report"`,
  `azblob://data/ report.json`) keeps it, as before, with one WARNING per process (`A blob upload
  path or blob name starts with whitespace; ...`). **Action:** remove it.
- **An upload path or blob name that holds `%2F`, `%5C` or a `%2e%2e` / `%2e` segment** is stored
  as written, as before (a blob name is literal: it is not percent-decoded), with one WARNING per
  process (`A blob upload path or blob name holds a percent-encoded path separator ...`).
  **Action:** never percent-decode `BlobRef.path` before using it as a local file path, and do not
  write such names.
- **A command body with a duplicate key or `NaN` / `Infinity`** is processed as before (the last of
  two equal keys wins), with one WARNING (`The command received is not standard JSON: ...`), which
  names no key and no value. It comes once per command and service process, also when the command is
  retried (the process remembers the 10,000 such commands it saw most recently). A future release
  dead-letters such a command on arrival. **Action:** send standard JSON (unique keys, finite
  numbers).
- **A `KBM_LEDSAS_BLOB_CONN_STRING` with an inline `# comment`** (a space then `#`) in a setting
  the storage client still reads (`...;EndpointSuffix=core.windows.net # prod`) starts as before,
  with one WARNING (`KBM_LEDSAS_BLOB_CONN_STRING looks like it carries an inline '# comment'
  ...`); a comment after the `AccountKey` or in the `BlobEndpoint` stops the start, as in 0.3.6.
  **Action:** put comments on their own line.
- **`BlobRef.copy()` (deprecated)** works as before. pyright in strict mode now flags it, and so
  does mypy with `--enable-error-code deprecated` (`mypy --strict` alone does not); its first call
  logs one WARNING per process (`BlobRef.copy() is deprecated: use ref.model_copy(update={'uri':
  ...}) instead. ...`). It emits no `DeprecationWarning`, so `-W error` is not affected; a later
  release removes it. **Action:** call `ref.model_copy(update={"uri": ...})`.
- **The in-memory test double `MockBlobOperations`** is in an internal module
  (`kbm_ledsas_sdk.transport.mock`; see "Public vs Internal modules" in the API reference), which
  may change in any release: this guide asks nothing of code that uses it. Given an upload
  argument that `ctx.blob` refuses (a `path` that is not a string, an `overwrite` that is not a
  bool, `data` that is not bytes), it accepts it, as before, with one WARNING per process for each
  method and argument (`MockBlobOperations.upload_bytes accepted an argument that ctx.blob refuses
  (...)`); a future release refuses it. Its other 0.3.7 changes are in the
  [CHANGELOG](CHANGELOG.md).
- Not a future refusal, but new: one WARNING per process when a command's AMQP `reply_to` message
  property differs from `envelope.reply_to`. The reply goes to `envelope.reply_to`, as before.
- Not a future refusal, but new: one WARNING per process for each command name and version whose
  handler returns a result shaped like an error reply (an `"error"` value with the keys `code`,
  `message` and `retryable`). It is sent as a successful result, as before, but a caller that tells
  an error reply from a result by that shape takes it for a failure. **Action:** raise
  `errors.Permanent` or `errors.Retryable` to reply an error, or name the key otherwise.

### Configuration

- **Broker URLs 0.3.6 refused stay refused,** now with texts that name no part of the URL: a user
  info, before the first `/`, holding an unencoded `@`, `#` or `?` (more than one `@` before the
  host, for example), or a port that cannot be read (`Configuration error: KBM_LEDSAS_RABBITMQ_URL
  cannot be read safely: ...`); a square bracket in the user name or password when the host is not
  an IPv6 address in brackets, or a control character that counts as whitespace (`Configuration
  error: KBM_LEDSAS_RABBITMQ_URL holds an unencoded quote, angle bracket, square bracket or control
  character in its user name or password. Percent-encode it ...`; 0.3.6 said the port was not a
  number, or that the URL contains whitespace). A password with an unencoded `/` in an `amqp://`
  URL stops the start on any host, as in 0.3.6: the client library reads the host and
  port from the text before that `/`. In every log record and error message that quotes a broker
  URL, everything between `amqp://` / `amqps://` and the last `@` is masked. **Action:** encode the
  user name and password with `urllib.parse.quote(value, safe='')` (`/` as `%2F`).
- **A host in square brackets must be an IPv6 address alone,** optionally followed by `:` and a port
  (`[::1]:5672`): anything else after the `]` (for example `[::1]x` or `[::1]evil.com`) stops the
  start with `Configuration error: KBM_LEDSAS_RABBITMQ_URL has a host with square brackets that is
  not an IPv6 address in brackets, ...`, naming no part of the URL. 0.3.6 also stopped there (with
  its port message, or, on a Python that reads such a host, with the client library's error when
  connecting). **Action:** write an IPv6 broker host as `[address]` or
  `[address]:port`, with nothing after the `]` but the port.
- **A backslash in the broker URL's user name, password or host:** if the installed AMQP client
  library refuses such a URL (the one this release resolves does), the start fails when the
  service connects, before any connection attempt, with the SDK's own `Configuration error:
  KBM_LEDSAS_RABBITMQ_URL contains an unencoded backslash ...`, which names `%5C`. The settings
  accept such a URL, as 0.3.6's did, and the 0.3.6 start failed at the same point, with the client
  library's error. If the installed client
  library accepts it, the service starts and logs one WARNING per process; a future release will
  refuse it. **Action:** encode it as `%5C`.
- **A configured secret shorter than six characters** (the broker password, or the `AccountKey` /
  `SharedAccessKey` value or SAS `sig` in `KBM_LEDSAS_BLOB_CONN_STRING`) gets one WARNING at start
  that names the setting, never the value. Not reported: RabbitMQ's default `guest` / `guest`, and
  any broker password for a broker on `localhost`, `127.0.0.1` or `::1`. A broker URL the start
  refuses (for example an unencoded backslash in the user name) gets only that refusal: no
  short-password WARNING before it. **Action:** use a longer secret.
- **The health address is checked before the service connects to the broker,** so a health port in
  use now stops the start before any command is received (it stopped it before too, but only
  after connecting).
- **A setting refused at start whose value holds a `#` after a space** (a log level, a boolean, a
  service name, the tenant, `KBM_LEDSAS_ALLOWED_CONTAINERS`, ...) is refused as before, and its
  message now says so: `... (the value holds an inline '#' comment, which is read as part of the
  value; put the comment on a line of its own)`. **Action:** put comments on their own line.
- **A broker TLS certificate the service cannot verify** stops the start as before, now with advice
  that names `?cafile=<path>` instead of the host, port and virtual host (`... The broker's TLS
  certificate could not be verified: ...`). **Action:** name the certificate authority's
  certificate with `?cafile=<path>` in `KBM_LEDSAS_RABBITMQ_URL`, and use a host name the
  certificate carries.

### Error replies

- **`errors.SDKError(..., user_message=...)` (and a subclass of your own) raised by a handler now
  replies its `user_message`,** as the API reference says; 0.3.6 replied the generic
  `UnexpectedError` text. It is still retried like any uncaught exception, and without a
  `user_message` the caller still gets the generic text. **Action:** none, unless a caller relied
  on the generic text for such an error.

### Blob calls

- **A wrong-typed argument of an SDK call or an error class raises `errors.ArgumentTypeError`** (a
  `TypeError` that is also a `ValueError`, so an `except TypeError` or `except ValueError` written
  for 0.3.6 still catches it), before anything is sent to storage: a blob `path`, `container`,
  `overwrite`, upload `data`, `upload_stream` source and chunks, `upload_json` root, `upload_text`
  text, `download_stream` `chunk_size` (was a plain `ValueError`), `blob_ref`, `ctx.emit_status`'s
  `stage` / `progress` / `note`, a health check or a handler that is not callable,
  `ServiceApp(service_name=...)`, the `message` / `user_message` of `errors.SDKError`, `Retryable`,
  `Permanent` and `DeadlineExceeded`, and the `message` / `container` of `ContainerNotAllowed` (a
  plain `TypeError` in 0.3.6). A value of the right type that is out of range is still a
  `ValueError`, and the models keep pydantic's error: `BlobRef.from_uri` given something other
  than a string raises a pydantic `ValidationError` (a `ValueError`), as in 0.3.6. **Action:** catch `errors.ArgumentTypeError` in new code. An exception inside a valid `progress_callback` is still logged and ignored (a
  `progress_callback` that is not callable: see "WARNINGs for values a future release refuses").

### Type checking

- **`ServiceApp.service_name` and the fields of `BlobRef`, `Envelope`, `Command`, `Response` and
  `Status` are read-only for type checkers too.** They already were at run time, so an assignment
  that a type checker now reports already failed when it ran. **Action:** build a changed copy
  with `model_copy(update={...})`.
- **`ExecutionContext.emit_status` names a public type:** `stage: str | TextValuedEnum`, `note:
  str | TextValuedEnum | None` (an `Enum` member whose value is a `str`): `from kbm_ledsas_sdk
  import TextValuedEnum` for your own annotations (new in 0.3.7).
  `BlobRef.copy()` is marked deprecated for type checkers (see above). The package reports
  100% type completeness (`pyright --verifytypes kbm_ledsas_sdk --ignoreexternal`, pyright
  1.1.414).

### Containers

- Build on `ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current`, which has SDK 0.3.7
  installed and moves to each security rebuild of 0.3.7; to freeze one image, pin it by digest
  (`...:0.3.7-current@sha256:<digest>`). With a digest pin, an upgrade changes the digest too:
  Docker uses the digest and ignores the tag. `docker buildx imagetools inspect
  ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current --format '{{.Manifest.Digest}}'` prints the
  digest the tag names now. A dependency bot (Renovate, Dependabot) can propose a new digest: check
  what yours proposes for this tag scheme before you rely on it (it may also offer the tag of a
  newer SDK version), and review each change like any upgrade. See "Pin the base image by digest yourself" in the [README](README.md#container-base-image).
- The base image keeps setuptools, wheel and Python's bundled `ensurepip`: removing pip in your
  image removes only the installed copy the build uses. In 0.3.7, `ensurepip` holds the same pip
  and setuptools releases the image installs (pip 26.3.1 and setuptools 84.2.1; the 0.3.6 image
  bundled pip 24.0 and setuptools 79.0.1, old releases with known vulnerabilities). Still do not
  create a virtual environment or run `ensurepip` in the image: a virtual environment gets a pip of
  its own, which the step that removes pip does not take out. Install everything at build time.

## Upgrading to 0.3.6 (from 0.3.3)

0.3.4 and 0.3.5 were not released (numbers skipped): upgrade straight from 0.3.3. No public method
or parameter was removed or renamed, and the AMQP envelope (schema `1.0`) and topology are
unchanged, but this is not a drop-in upgrade: some behaviour changes, input that was never valid
is now refused, and a few calls that worked on 0.3.3 now fail (for example `BlobRef(uri=...,
version_id=...)`, `upload_bytes` with a `str`, assigning a field of `ctx.envelope` or
`app.service_name`). Each change is listed below with what to do.

### Checklist

1. Upgrade with `pip install -U --upgrade-strategy eager kbm-ledsas-sdk==0.3.6` (a plain `-U`
   keeps an installed `aio-pika` 9.x), and raise any pin of `pydantic` below 2.8.0 (2.8.2 on
   macOS arm64 with Python 3.13, where 2.8.0 has no wheel), `cryptography` below 50.0.0,
   `aiohttp` below 3.14.4 or `azure-core` below 1.38.0.
2. Import your service module: handler registration errors now appear there (see "Handlers").
3. Start the service against your configuration: invalid settings now stop the start with one
   `Configuration error` line (see "Configuration").
4. In your callers, stop at the first reply and allow for the retries in the reply timeout
   (see "Callers").
5. Move log alerts from `Uncaught exception in handler` to the `Max retries (N) exceeded` ERROR,
   and update log parsers for the new timestamps (see "Operations").
6. Run your tests against 0.3.6 before you roll it out.

### Callers

- **One reply per command.** A retried attempt no longer replies; the one reply comes when the
  command has finished. Wait at least 60 seconds for a handler that answers in a few seconds
  (the default 3 retries add 7 to 10 seconds of backoff); for longer handlers allow the handler's
  run time × (`KBM_LEDSAS_MAX_RETRIES` + 1) plus the backoff. Unreachable storage adds about 8 to
  10 seconds per attempt (the storage client's own retries): about 40 to 50 seconds with the
  defaults when it refuses the connection, about 100 seconds when its host name stops resolving
  and about 3 minutes when it does not answer. Each replica of a service counts a command's attempts on its own, so with several
  replicas a failing command can run more often and reply later ("Retry Mechanism" in the API
  reference). A per-message AMQP `expiration` is not reset when a command is retried: set it
  above that wait, or leave it unset, else the broker dead-letters the command before its last
  attempt, with no reply.
- **Envelopes are checked strictly.** `sent_at` / `deadline` must be ISO 8601 text, `priority` an
  integer, and `schema_version` / `message_version` ASCII digits, 1 to 4 on each side of the dot.
  A `reply_to` naming a `cmd.…` or `dlq.…` exchange, or a reserved broker exchange (`amq.…`,
  such as `amq.topic`), is refused; declare a reply exchange of your own. Such commands are
  dead-lettered before the handler runs. `"reply_to": null` now means fire-and-forget.

### Handlers

- **Registration is checked when your module is imported.** The command name must match
  `^[A-Za-z][A-Za-z0-9_]*$` (at most 64 characters), the version must look like `1.0`, and the
  handler must be `async def handler(ctx, payload)`. A refusal ends in one of:

  ```text
  ValueError: Invalid command name 'Process-CSV': use a letter followed by letters, digits or underscores (at most 64 characters), e.g. 'ProcessDataset' or 'process_data'. ...
  ValueError: Invalid message version '1' for ProcessCSV: use '<major>.<minor>' digits, e.g. '1.0'.
  TypeError: Handler for ProcessCSV v1.0 must be an async function ('async def'): ...
  TypeError: Handler for ProcessCSV v1.0 must accept two positional arguments: the SDK calls it with (ctx, payload), but it takes 1 positional argument.
  ```

- **Message models and `BlobRef` are read-only.** `Envelope`, `Command`, `Response`, `Status` and
  `BlobRef` are immutable: assigning a field raises `pydantic.ValidationError` ("Instance is
  frozen"); in a handler the command is then replied `Permanent` (not retried), with an ERROR
  naming `model_copy(update=...)`. Use `model_copy(update={"reply_to": ...})` or build a new
  object.
- **`Command`, `Response` and `Status` check their envelope's `type`:** `envelope.type is
  'command', not 'response'`. Copy the envelope with `model_copy(update={"type": "response"})`.
- **Results.** Return a JSON-serializable `dict` (or nothing: `None` replies `{}`). Any returned
  dict is a success, even with an `"error"` key; raise `errors.Permanent` or `errors.Retryable` to
  fail. A result with no JSON form, with `bytes` (return `data.decode()`), or larger than
  `KBM_LEDSAS_MAX_PAYLOAD_BYTES` (return a blob reference) is replied `Permanent`, not retried.
- **Errors that cannot succeed on a retry are not retried** (a storage 4xx other than 408/429,
  an invalid blob URI, content that is not JSON or UTF-8, invalid SDK-call arguments).
- **Exception types of invalid blob-call arguments.** The arguments of the `ctx.blob` calls are
  checked before any storage request: a wrong type raises `TypeError` and an invalid value
  `ValueError` or `pydantic.ValidationError`, where 0.3.3 raised `ValueError`, `AttributeError` or
  the storage `HttpResponseError`. A call that fails at the storage keeps its 0.3.3 type (for
  example `ResourceNotFoundError` for a missing blob). (Until this correction the guide said the
  exception types were unchanged.)
- **SDK error messages must be text.** `errors.Retryable(...)`, `errors.Permanent(...)` and the
  other SDK errors take a `str` message and an optional `str` `user_message`: `raise
  errors.Retryable(e)` with an exception object raises `TypeError` instead, which is replied as a
  permanent error without retries. Write `errors.Retryable(str(e))`. `errors.SDKError` takes
  `(message="", user_message=None)`: it no longer accepts further positional arguments, and a second
  positional argument is the `user_message`, the text the caller sees. `errors.DeadlineExceeded()`
  without a message uses `Processing deadline exceeded`.
- **`ServiceApp.service_name` is read-only.** Assigning to it raises `AttributeError`; pass the
  name to `ServiceApp(service_name=...)` or set `KBM_LEDSAS_SERVICE_NAME`.

### Blob storage

- **`BlobRef(uri=..., version_id=...)` raises** (0.3.3 ignored `version_id`): put the version in
  the URI, `azblob://<container>/<path>?versionId=<version>`, and read it from `.version_id`.
- **Blob URIs and upload paths follow the storage naming rules** (`ValueError` otherwise). Parse
  URIs with `BlobRef.from_uri(uri)`; never split the string yourself (a versioned blob's URI ends
  in `?versionId=...`). Pass text to `upload_text`, not `upload_bytes`; pass `overwrite` as a bool.
- **`download_json` and `upload_json` take only a JSON object or array.** A scalar JSON root makes
  `download_json` raise `ValueError` (read it with `download_text`); `upload_json` raises
  `TypeError` for anything but a `dict` or a `list` (write it with `upload_text`).
- **New, optional `KBM_LEDSAS_ALLOWED_CONTAINERS`.** Unset, nothing changes. Set to container names
  (`input,results`), it limits every `ctx.blob` call to them; any other container raises
  `errors.ContainerNotAllowed` (`from kbm_ledsas_sdk import errors`; a `PermissionError`, replied
  `Permanent`) before anything is sent to storage.

### Configuration

- **The broker URL** must be `amqp://` or `amqps://` with a host and percent-encoded credentials.
  A URL that sets `no_verify_ssl` to any value except `0` (the AMQP client library then skips the
  TLS certificate check) is refused unless `KBM_LEDSAS_ALLOW_INSECURE_AMQP=1`; to trust a private
  certificate authority use `?cafile=<path>` instead.
- **New `KBM_LEDSAS_HEARTBEAT` (default `60` seconds**, `0` to `600`, `0` off). 0.3.3 set none of
  its own, so the AMQP client library's default of 60 seconds applied: nothing changes unless you
  set it. An invalid `?heartbeat=` in the broker URL (not a whole number from `0` to `600`) is now
  refused at start. A dead broker is noticed within 183 to 213 seconds at the default.
- **Blocking handlers.** A handler that blocks the event loop longer than about two heartbeat
  intervals loses the connection, and a redelivery after a lost connection now counts toward
  `KBM_LEDSAS_MAX_RETRIES` (the command is dead-lettered once they are spent). Run blocking work
  with `await asyncio.to_thread(...)`.
- **Other settings.** Boolean settings accept only boolean values (`true` / `false`, `1` / `0`,
  ...); the storage connection string needs a usable `AccountKey` or `SharedAccessSignature`; a
  health port in use stops the start (give each service on a host its own
  `KBM_LEDSAS_HEALTH_PORT`); `KBM_LEDSAS_SERVICE_NAME` is an optional override of
  `ServiceApp(service_name=...)`; new `KBM_LEDSAS_CONNECT_TIMEOUT` (default 15 seconds).

### Operations

- **Logs.** A retried failure logs one WARNING per attempt (a traceback only on the last): alert
  on the `Max retries (N) exceeded` ERROR. Timestamps are UTC ISO 8601 with milliseconds and a
  `Z`; the text format adds `key=value` fields.
- **Broker outages.** A broker outage or restart logs one WARNING from the SDK and, on recovery,
  one INFO; in 0.3.6 the broker client library logs its own WARNINGs about the closed connection
  and each reconnect attempt (no ERROR, no traceback). From 0.3.7, while the SDK reports an
  outage (from its WARNING to its INFO), those library WARNINGs are DEBUG records, which the
  library's loggers (set to WARNING by the SDK) do not write, so a broker restart logs the SDK's
  one WARNING and one INFO only. Alert on the SDK's records, not on the count of WARNINGs.
- **A consumer the broker cancels is noticed:** one ERROR (`The AMQP broker cancelled the command
  consumer on <queue> ...`), `/ready` answers `503`, and the SDK declares the queue and consumes
  again (one INFO `Consuming commands from <queue> again`). `/ready` also answers `503` during a
  broker outage and while the service stops.
- **Configured secrets are masked** (`***`): the broker password and the storage `AccountKey`
  and SAS signature, each when it is 6 characters or longer, in the SDK's own log records (its
  `kbm_ledsas_sdk` loggers and `ctx.logger`), in the AMQP client library's records and in the
  texts the SDK sends to callers (error messages, `user_message`, status `stage` / `note`); a
  handler's result is sent as returned. A shorter value is masked only where a record or an
  error message quotes it in a form the SDK recognises (a URL's user name and password,
  `AccountKey=...`), never in `user_message`, `stage` or `note`. Records of your own loggers are
  not masked, except the WARNING and higher records the SDK writes when you configure no logging
  ("Secrets in these records are masked" in the API reference). `repr()` of
  `SDKConfig.rabbitmq_url` / `blob_conn_string` is `'**redacted**'`; a test that expected a
  secret in the output now sees the mask.
- **`deployment_id`** is read as before, from `KBM_LEDSAS_DEPLOYMENT_ID`, or from its older alias
  `KBM_LASTCOMMITID` when `KBM_LEDSAS_DEPLOYMENT_ID` is unset or blank. The SDK sets neither.
- **Long handlers.** For a handler that can run longer than 30 minutes, have the broker's
  `consumer_timeout` raised.

### Containers

- **Build `FROM ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.6-current`**, which has the SDK
  installed and moves to each security rebuild of 0.3.6; to freeze one image, pin it by digest
  (`...:0.3.6-current@sha256:<digest>`). With a digest pin, an upgrade changes the digest too:
  Docker uses the digest and ignores the tag, so changing only the tag keeps the old image and
  its SDK. Never list `kbm-ledsas-sdk` in your `requirements.txt`.
  See the [README](README.md#container-base-image). (`pip install kbm-ledsas-sdk==0.3.6` on any Python
  3.11+ image still works.)
- **End your `Dockerfile` with the numeric `USER 1000:1000`** (the base image's `kbmuser`), as
  the example does: Kubernetes admits a pod with `runAsNonRoot: true` and no `runAsUser` only
  for a numeric user. Or set `runAsUser: 1000` in the pod.

## Older releases

**0.3.3 (from 0.3.2)** was a drop-in upgrade with one behaviour change, for a misconfigured reply
setup only: replies and status updates are published with the AMQP `mandatory` flag, so a reply
exchange with no queue bound for routing key `response` now dead-letters the command instead of
the broker discarding the reply silently. **Action:** bind the caller's reply queue for
`response`. The [CHANGELOG `[0.3.3]` entry](CHANGELOG.md#033---2026-07-10) has the detail.

## From a clone

```bash
git fetch --tags
git checkout v0.3.7
pip install -e ".[dev]"
pytest -m "not integration"
```
