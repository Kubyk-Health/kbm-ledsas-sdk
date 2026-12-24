#!/usr/bin/env bash
# Add the source archive of the checked-out commit and SHA256SUMS to a directory of release files.
#
#   release_checksums.sh <directory with the wheel, the sdist and the SBOM>
#
# The source archive is `kbm-ledsas-sdk-<version>-source.tar.gz`; it unpacks to
# `kbm-ledsas-sdk-<version>/` and holds the files of the commit, the example service included. It is
# attached to the Release because GitHub does not promise that the archive it makes for a tag keeps
# its bytes, so a checksum of that one could stop matching.
set -euo pipefail

if [ "$#" -ne 1 ] || [ ! -d "$1" ]; then
  echo "usage: $0 <directory of the release files>" >&2
  exit 2
fi
OUT="$(cd "$1" && pwd)"
cd "$(git rev-parse --show-toplevel)"

VERSION="$(sed -n 's/^version = "\([^"]*\)"$/\1/p' pyproject.toml)"
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "error: pyproject.toml gives no single release version: '$VERSION'" >&2
  exit 1
fi

git -c tar.umask=0022 archive --format=tar --prefix="kbm-ledsas-sdk-${VERSION}/" HEAD \
  | gzip -n -9 > "$OUT/kbm-ledsas-sdk-${VERSION}-source.tar.gz"

cd "$OUT"
rm -f SHA256SUMS
TMP="$(mktemp)"
if command -v sha256sum >/dev/null 2>&1; then SUM=(sha256sum); else SUM=(shasum -a 256); fi
"${SUM[@]}" -- * > "$TMP"
mv "$TMP" SHA256SUMS
"${SUM[@]}" -c SHA256SUMS
