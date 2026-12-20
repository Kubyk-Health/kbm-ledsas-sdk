# Compatibility

What `kbm-ledsas-sdk` runs with, and what stays stable between releases. What to do when you
upgrade: [UPGRADING.md](UPGRADING.md). What changed: [CHANGELOG.md](CHANGELOG.md).

## Python

| Python | Supported |
|--------|-----------|
| 3.11   | ✅ |
| 3.12   | ✅ |
| 3.13   | ✅ |
| 3.14   | ✅ |
| 3.15   | ✅ |
| 3.16 and newer | Installs, not yet tested |

The wheel declares `Requires-Python >=3.11` with no upper bound; CI tests 3.11 to 3.15. On 3.14
and newer, `pydantic` must be a release with wheels for that Python: the floor, 2.8.2, does not
install there (its pydantic-core has no such wheel and does not build), so a pin at the floor
fails; an unpinned install resolves a newer `pydantic`.

## Runtime dependencies

| Dependency | Range |
|------------|-------|
| `pydantic` | `>=2.8.2,<3.0` (2.8.0 needs pydantic-core 2.20.0, which has no Python 3.13 wheel for macOS on Apple silicon) |
| `aio-pika` | `>=9.4.0,<11.0` (9.x and 10.x) |
| `azure-storage-blob` | `>=12.19.0,<13.0` |
| `aiohttp` | `>=3.14.4,<4.0` (security floor) |
| `cryptography` | `>=50.0.0` (security floor; transitive) |
| `azure-core` | `>=1.38.0,<2.0` (security floor; also via `azure-storage-blob`) |
| `aiormq` | `>=6.8.0,<8.0` (used directly; 7.2.4 at most while `pamqp` is below 5.0: see below) |
| `pamqp` | `>=3.3.0,<5.0` (used directly) |

pamqp is capped below 5.0 in 0.3.7, and that cap also holds `aiormq` at 7.2.4 or earlier: aiormq
7.2.5 needs pamqp 5 and aiormq 7.2.6 needs pamqp 6, so neither installs with 0.3.7, although the
declared range is `aiormq<8.0`. Asking pip for one of them fails with a resolution error that
names pamqp. They are not yet supported.

**The release SBOM.** Each GitHub Release carries a CycloneDX SBOM of the wheel's runtime
dependency closure (`kbm_ledsas_sdk-<version>.cdx.json`), resolved with CPython 3.11 on Linux
x86_64. The hashes of its platform-specific components (`aiohttp`, `cryptography`, `pydantic-core`
and the like) are those of the `manylinux` x86_64 files: another platform, such as the base image's
Alpine Linux (`musllinux`) or `linux/arm64`, installs files with other hashes. The versions are
those resolved on the release day within the ranges above; the closure you install can differ.

## Releases

| kbm-ledsas-sdk | Python | AMQP envelope schema | Upgrade from the previous release |
|----------------|--------|----------------------|-----------------------------------|
| **0.3.7**      | 3.11–3.13 | `1.0` | Drop-in from 0.3.6 for the public API and the wire, except the `pydantic` minimum (2.8.2) and the `[dev]` extra's floors (`pytest` 9.0.3, `pytest-asyncio` 1.3, `black` 26.10.1): no public method removed; some log records change level or text, and new WARNINGs name values a future release refuses; see [UPGRADING.md](UPGRADING.md#upgrading-to-037-from-036) |
| 0.3.6          | 3.11–3.13 | `1.0` | From 0.3.3: no public method removed, but not a drop-in upgrade: some behaviour changes, invalid input is refused and a few calls that worked now fail; see [UPGRADING.md](UPGRADING.md#upgrading-to-036-from-033) |
| 0.3.5          | — | — | Not released; number skipped. Its changes are part of 0.3.6 |
| 0.3.4          | — | — | Not released; number skipped, no changes |
| 0.3.3          | 3.11–3.13 | `1.0` | Drop-in from 0.3.2, except for misconfigured reply routing |
| 0.3.2          | 3.11–3.13 | `1.0` | First public release |

## Container base image

`ghcr.io/kebormed/kbm-ledsas-base-direct`, published under the KeborMed GitHub organization: the
official `python:3.11-alpine` image (Python 3.11 on Alpine Linux, musl libc; `linux/amd64`, `linux/arm64`) with `kbm-ledsas-sdk`
of the tag's version and its runtime dependencies, a pip constraints file
(`PIP_CONSTRAINT=/etc/kbm-ledsas-pip-constraints.txt`, also `UV_CONSTRAINT`) that pins that SDK
version and the `cryptography` floor, and the non-root user `kbmuser` (uid 1000) with the working
directory `/app`. The runtime dependencies are installed from PyPI; the SDK is installed from the
release's wheel file, the one published on PyPI, after its sha256 is checked, so pip records a local
file for it (`direct_url.json` in its `.dist-info`) instead of the index. Like any Alpine image, it
also has the package manager `apk` (it installs only as root) and BusyBox's tools, `wget` and `nc`
among them.

| Image tag | kbm-ledsas-sdk | Python | OS | Platforms | Digest at release |
|-----------|----------------|--------|----|-----------|-------------------|
| `0.3.7-current` | 0.3.7 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | moves to each new security rebuild of 0.3.7 (on 2026-12-16, the same image as `0.3.7`); build on this tag |
| `0.3.7` | 0.3.7 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:54d1c69500e7e39b0f9355c79f84772b8fc6cb7c17ca4a32311dfba7cb268fa3`; carries an SBOM attestation; the first image of the release (pip 26.3.1, setuptools 84.2.1) |
| `0.3.6-current` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | moves to each new security rebuild of 0.3.6 (on 2026-12-09, the same image as `0.3.6-r9`); build on this tag |
| `0.3.6-r9` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:ae48526a25e1ee9df743128a3e737825d259ac0f0bba4b9db915a53f8c2e98c8`; carries an SBOM attestation; security rebuild, the image `0.3.6-current` names on 2026-12-09 |
| `0.3.6-r8` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:431cd2071632d4d2c4c343aedf88b6a2657c5f9fd7534e42bf8c85b678e3c8bb`; carries an SBOM attestation; security rebuild; superseded: use `0.3.6-current` |
| `0.3.6-r7` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:7096f09d6bcda7604351115674532968eb50cd261d35f5c2f6c5b2f3d2fd3587`; carries an SBOM attestation; security rebuild; superseded: use `0.3.6-current` |
| `0.3.6-r6` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:22f068584f28e29edea418062486ddbed455899b2953ba20a077a8768a09a166`; carries an SBOM attestation; security rebuild; superseded: use `0.3.6-current` |
| `0.3.6-r5` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:9ec1bc6f06d6483ff5f5ae5d0c777b933394665417537dda0220096886d6d404`; carries an SBOM attestation; security rebuild; superseded: use `0.3.6-current` |
| `0.3.6-r4` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:c6d00433361c7d289522d50e5280c7b7be9c45de9de1f7bd0ed073f162a8daa3`; carries an SBOM attestation; security rebuild; superseded: use `0.3.6-current` |
| `0.3.6-r3` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:aa84652080b1cc9d08f6f7c1cc43ed811913113315a8c2477206ee1eb7ee8928`; carries an SBOM attestation; same content as `0.3.6-r4`; superseded: use `0.3.6-current` |
| `0.3.6-r2` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:30e553b7ed4f6cf54f994111958bd77c5654bc890ba1756de348bcc1abb1f7dc`; carries an SBOM attestation; superseded: use `0.3.6-current` |
| `0.3.6-r1` | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:fd261b825b0fa42c1bd24895bdad020a1308d242908ea37fbcea0ce04eb628a9`; carries an SBOM attestation; superseded: use `0.3.6-current` |
| `0.3.6`   | 0.3.6 | 3.11 | Alpine Linux (musl libc) | `linux/amd64`, `linux/arm64` | `sha256:b2928ffd47e1e39081996790127e068b435424c960604d5392e3c52cbd9c1e3b`; carries an SBOM attestation; the first image of the release; superseded: use `0.3.6-current` |
| `latest`  | the newest release | | | | |

There is no image for a number that was not released. The image is built by the project
maintainers. It carries no `org.opencontainers.image.source` label (its
`org.opencontainers.image.documentation` label names this project). Verify an image by its digest: the table above lists each image's digest
(`docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct:<tag>` shows it too),
and,
where the table says the image carries an SBOM attestation, read it with
`docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct@<digest> --format '{{json .SBOM}}'`.

Where the digests are recorded. An image is published after its release is tagged, and each
security rebuild later still, so a digest is added to this file on the repository's default branch:
the [current COMPATIBILITY.md](https://github.com/Kubyk-Health/kbm-ledsas-sdk/blob/main/COMPATIBILITY.md#container-base-image).
The copy of this file in a release's source archive, or at its tag, can lack the digests of images
published after that release.

Each security rebuild of 0.3.7 (`0.3.7-r<N>`) is added to the table above, with its digest, on
the default branch once it is published. To pin the image `0.3.7-current` names now, run
`docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current --format
'{{.Manifest.Digest}}'` and build `FROM ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current@sha256:<digest>`
("Pin the base image by digest yourself" in the
[README](README.md#container-base-image)).

Tags. `<version>` is the first image of an SDK release and never changes. A security rebuild of the
same SDK (Alpine, Python and the SDK's own dependencies within its declared ranges) is published
under a new tag `<version>-r<N>`, which never changes either. `<version>-current` always names the
newest checked rebuild of that SDK version: build on it to receive security rebuilds, or pin
`<version>-current@sha256:<digest>` to freeze one image. `latest` names the current tag of the
newest SDK release; never build on it. To see which image `<version>-current` names now, run
`docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct:<version>-current`: a
digest the table does not list is a newer security rebuild, published after this file was last
updated.

## Stability guarantees within 0.x

- **Public API:** additive. `ServiceApp` and its decorators, `ExecutionContext`, the blob helpers,
  the error classes, `BlobRef` and the health endpoints only grow.
- **AMQP wire contract:** stable. The envelope (schema `1.0`), the message shapes, the topology
  names (`{cmd,queue,dlq,dlq.queue}.[{tenant}.]{service}.v1`) and the routing keys (`response`,
  `status`) do not change, so a service and its callers upgrade independently.
- **Configuration:** additive; new settings ship with compatible defaults.

**Exception in 0.3.6:** input that was never valid but used to be accepted is now refused, and
some behaviour visible on the wire changes (one reply per command, strict envelope types,
refused `reply_to` exchanges, a health port in use stops the start). Each change, with what to
do, is in [UPGRADING.md](UPGRADING.md#upgrading-to-036-from-033).

## Callers

Any caller interoperates if it publishes a command envelope in the documented format (see the
[API reference](docs/SDK_API_REFERENCE.md)) and, to receive the reply, declares its reply exchange
and binds a durable, non-auto-delete queue to it for routing key `response` (as
[`send_hello.py`](examples/hello_world_service/scripts/send_hello.py) does).
