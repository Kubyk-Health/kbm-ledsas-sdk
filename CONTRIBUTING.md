# Contributing to the KeborMed LEDSAS SDK

Thanks for contributing! Report bugs and request features in
[GitHub Issues](https://github.com/Kubyk-Health/kbm-ledsas-sdk/issues); report security issues
privately ([SECURITY.md](SECURITY.md)). By participating you agree to the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Development setup

Requires **Python 3.11+**.

```bash
git clone https://github.com/Kubyk-Health/kbm-ledsas-sdk.git
cd kbm-ledsas-sdk
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"          # pytest, ruff, black, mypy, build, twine
```

CI installs the same tools at the versions of a hash-pinned lock, `.github/ci-requirements.txt`
(and `.github/ci-aio-pika9-requirements.txt` for the `aio-pika` 9.x cell), then the package with
`--no-deps`. To use the lock locally:

```bash
pip install --require-hashes -r .github/ci-requirements.txt
pip install --no-deps --no-build-isolation -e .
```

When you change the dependencies, the `dev` extra or `[build-system]` in `pyproject.toml`,
regenerate both locks with the `uv pip compile` command in the header of each (a test checks that
the locks hold a version inside every range).

## Running the tests

```bash
pytest -m "not integration"   # the unit tests: no broker or cloud service needed
pytest                        # everything; an integration test skips itself when
                              # RabbitMQ or Azurite does not answer
```

The integration tests (`tests/integration/`, marker `integration`) need a real RabbitMQ and
Azurite. Start the example's local stack (`--wait` returns once both accept connections), then
run them and check that none was skipped:

```bash
docker compose -f examples/hello_world_service/deploy/local/docker-compose.yml up -d --wait
pytest -m integration -rs
```

One of them also runs the README's RabbitMQ `docker run` lines with the Docker CLI (the
`DOCKER_HOST` or context it uses): it starts two short-lived containers named
`ledsas-quickstart-test-*`, pulls the README's RabbitMQ image when it is missing, and skips when
`docker info` fails. Where container names must start with a prefix of your own, set
`LEDSAS_TEST_CONTAINER_PREFIX` (letters, digits, `_`, `.` and `-`, starting with a letter or
digit): the names are then `<prefix>-*`.

They use `amqp://guest:guest@127.0.0.1:5672/` unless `LEDSAS_TEST_RABBITMQ_URL` names another
broker, and Azurite on `127.0.0.1:10000` unless `LEDSAS_TEST_BLOB_CONN_STRING` names another
storage account; never point them at a broker or account you share (the tests delete exchanges
and queues). With the stack's ports moved by `HELLO_WORLD_AMQP_PORT` and `HELLO_WORLD_BLOB_PORT`:

```bash
HELLO_WORLD_AMQP_PORT=5673 HELLO_WORLD_BLOB_PORT=20010 docker compose -f examples/hello_world_service/deploy/local/docker-compose.yml up -d --wait
export LEDSAS_TEST_RABBITMQ_URL="amqp://guest:guest@127.0.0.1:5673/"
export LEDSAS_TEST_BLOB_CONN_STRING="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://127.0.0.1:20010/devstoreaccount1;"
pytest -m integration -rs
```

The example service has its own tests, run from its directory:

```bash
cd examples/hello_world_service && pytest -W error tests/
```

## Pull request checks

Every pull request runs these checks; all must pass except the advisory `mypy src`:

| Check (workflow) | Local command |
|------------------|---------------|
| Lint (`ci.yml`) | `ruff check .` (auto-fix most findings: `ruff check --fix .`) |
| Formatting (`ci.yml`) | `black --check .` (reformat: `black .`) |
| Typing of the SDK source (`ci.yml`, **advisory**) | `mypy src` |
| Typing of the public modules (`ci.yml`) | `MYPYPATH=src mypy --strict --follow-imports=silent src/kbm_ledsas_sdk/models src/kbm_ledsas_sdk/runtime/context.py src/kbm_ledsas_sdk/blob/operations.py src/kbm_ledsas_sdk/blob/direct_operations.py src/kbm_ledsas_sdk/utils/logging.py src/kbm_ledsas_sdk/app.py` |
| Typing of a strict consumer of the public API (`ci.yml`) | `MYPYPATH=src mypy --config-file tests/typing/mypy.ini tests/typing/typed_consumer.py` |
| The documented calls under `mypy --strict` (`ci.yml`) | `LEDSAS_REQUIRE_MYPY=1 python -m pytest -q tests/test_typed_consumer.py` |
| Unit tests on Python 3.11, 3.12, 3.13, 3.14, 3.15, and on 3.11 with `aio-pika` 9.x (`ci.yml`) | `pytest -m "not integration" -W error` |
| Example service tests (`ci.yml`) | see "Running the tests" |
| Integration tests against RabbitMQ and Azurite, none skipped (`ci.yml`) | see "Running the tests" |
| Build twice, identical wheels and sdists, metadata check (`ci.yml`) | see "Reproducible build" below |
| DCO sign-off by the commit author (`dco.yml`) | see "Commits of your branch" below |
| Secret scans of the tree and the PR's commits (`secret-scan.yml`) | see "Secret scans" below (Docker) |
| CodeQL (`codeql.yml`) | runs on GitHub only |

### Reproducible build

```bash
rm -rf dist build
(umask 022
 export SOURCE_DATE_EPOCH="$(git log -1 --format=%ct 2>/dev/null || echo 315532800)"
 python -m build && python .github/scripts/normalize_sdist.py dist/*.tar.gz)
twine check dist/*
```

It also works in a release's source archive (`|| echo 315532800` gives a fixed
`SOURCE_DATE_EPOCH` outside git). Two builds with the same `SOURCE_DATE_EPOCH` and `umask 022`
give identical wheels, and identical sdists once `normalize_sdist.py` has set the sdist's archive
headers as the workflows do (owner and group 0 with no account name, every time
`SOURCE_DATE_EPOCH`, a gzip header with no name or time).

### Commits of your branch

The DCO check and the secret scans of commits look at the commits your branch adds to `main`.
Locally, compare with the `main` of this repository as your clone knows it, `origin/main`
(`git fetch origin` first; in a clone of your fork, add this repository as a remote and use its
`main`). When that ref is missing the commands below say so, check nothing and exit with status 1,
instead of reporting an empty range as a pass. Each block runs in a subshell (the parentheses),
so pasting it into a terminal does not close the terminal; `echo $?` afterwards shows its status.
The DCO block gives the verdict of the `DCO` workflow: each commit needs a `Signed-off-by:`
line equal to its author, as `git commit -s` writes it:

```bash
(
  BASE=origin/main
  if git rev-parse --verify --quiet "$BASE^{commit}" >/dev/null; then
    missing=0
    for sha in $(git rev-list --no-merges "$BASE..HEAD"); do
      author="$(git show -s --format='%an <%ae>' "$sha")"
      trailers="$(git show -s --format='%(trailers:key=Signed-off-by)' "$sha")"
      if ! grep -Fqx "Signed-off-by: $author" <<<"$trailers"; then
        echo "error: commit $sha has no Signed-off-by line for its author ($author)" >&2
        missing=1
      fi
    done
    [ "$missing" -eq 0 ] || exit 1
    echo "All commits of $BASE..HEAD are signed off by their authors."
  else
    echo "error: no $BASE in this clone (git fetch origin); nothing was checked" >&2
    exit 1
  fi
)
```

### Secret scans

The same scans as the `Secret scan` workflow (its `GITLEAKS_IMAGE` and `TRUFFLEHOG_IMAGE`),
with Docker. The `dir` and `filesystem` scans read every file under the directory, a `.venv/`
and caches included, and `--only-verified` sends each candidate found to its service to verify it:
run them from the root of a fresh clone, which holds what CI scans and nothing of your
environment. Make that clone under your home directory: Docker mounts `$PWD` into the
container, and a Docker daemon in a virtual machine sees only the host directories shared with
it (Colima, for example, shares the home directory but not `/tmp`); a clone elsewhere is then
mounted empty and gitleaks stops ("unable to load gitleaks config"). The commit scans need `origin/main` (see "Commits of your
branch"); a fresh clone of your clone has it as long as your clone has a `main` branch:

```bash
git clone <your clone> ~/ledsas-scan && cd ~/ledsas-scan
GITLEAKS_IMAGE=ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f
TRUFFLEHOG_IMAGE=ghcr.io/trufflesecurity/trufflehog:3.99.2@sha256:47a84bc18a0d04a165498bbbd3bacfd84176661cbc91f8e0f85467f6a771e99a
docker run --rm -v "$PWD:/repo" "$GITLEAKS_IMAGE" dir /repo --config /repo/.gitleaks.toml --redact -v
docker run --rm -v "$PWD:/repo" "$TRUFFLEHOG_IMAGE" filesystem /repo --only-verified --fail --no-update
(
  BASE=origin/main
  if git rev-parse --verify --quiet "$BASE^{commit}" >/dev/null; then
    rc=0
    docker run --rm -v "$PWD:/repo" "$GITLEAKS_IMAGE" git /repo --config /repo/.gitleaks.toml --redact -v --log-opts="$BASE..HEAD" || rc=1
    docker run --rm -v "$PWD:/repo" "$TRUFFLEHOG_IMAGE" git file:///repo --since-commit "$BASE" --only-verified --fail --no-update || rc=1
    exit "$rc"
  else
    echo "error: no $BASE in this clone (git fetch origin); the commits were not scanned" >&2
    exit 1
  fi
)
```

`.gitleaks.toml` allowlists, by exact value, a few test and documentation values that are not
secrets. gitleaks reports some of them itself; the others are values that only a trufflehog
scan without `--only-verified` reports, kept in the same file so both scanners read one list.

### Typing

`mypy src` still reports errors in some internal modules, so it does not block. The public
modules are strict-clean and that check blocks, as does the typed consumer: when you change a
public signature, extend `tests/typing/typed_consumer.py` (and `tests/test_typed_consumer.py`
for a documented call).

### Guidelines

- Keep public APIs type-hinted (the package ships `py.typed`) and match the surrounding style.
- Add or update tests for any behavior change.
- Add a user-facing change to [CHANGELOG.md](CHANGELOG.md) under `## [Unreleased]`.

## Developer Certificate of Origin (DCO)

We use the [Developer Certificate of Origin](https://developercertificate.org/) instead of a
CLA. **Every commit must be signed off** (`-s`):

```bash
git commit -s -m "Fix retry backoff off-by-one"
```

This appends a line to your commit message:

```
Signed-off-by: Your Name <your.email@example.com>
```

CI checks every commit of a PR except merge commits. To fix a missing sign-off:

```bash
git commit --amend -s --no-edit          # last commit
git rebase --signoff HEAD~N              # last N commits
```

## Pull request process

1. Fork the repository and branch from `main`.
2. Make your change with tests, in focused, signed-off commits.
3. Run the "Pull request checks" locally: at least `ruff`, `black`, the strict `mypy` check of the
   public modules, the typed consumer, the documented calls, `pytest -m "not integration" -W error`,
   the example service tests, the integration tests (none skipped), the reproducible build and the
   secret scans (each one blocks the merge; the integration tests and the secret scans need Docker).
4. Open a PR against `main` and fill in the template. A maintainer ([CODEOWNERS](CODEOWNERS))
   reviews, usually within a few business days. A contribution is squash-merged: the
   maintainer writes the squash commit's message from the pull request's title and description
   (a description of the change), never GitHub's default message (the list of the branch's
   commit subjects), and keeps the `Signed-off-by:` lines of the commits it replaces. A release
   pull request is merged with a merge commit instead (see "Releases (maintainers)").

## Releases (maintainers)

A release is a GitHub Release on a `v<version>` tag of a commit on `main`. The `Release`
workflow checks the tag (format, on `main`, equal to `pyproject.toml` and
`kbm_ledsas_sdk.__version__`), runs the tests, builds with the hash-pinned toolchain
(`.github/release-requirements.txt`), checks the built files' SHA-256 before and after the upload
to PyPI (Trusted Publishing), and attaches the files, an SBOM, a source archive and `SHA256SUMS` to the Release. It relies on a
ruleset that lets only maintainers create `v*` tags, an environment `pypi` with required
reviewers and a `v*` tag rule, and an environment `testpypi` limited to `main`.

Each file goes to PyPI with a [PEP 740](https://peps.python.org/pep-0740/) attestation, signed
with the Trusted Publishing identity of the `Release` workflow of this repository (environment
`pypi`). PyPI serves it from its integrity API
(`https://pypi.org/integrity/kbm-ledsas-sdk/<version>/<file name>/provenance`). After a release,
check both files from a clone at the release tag (the version is read from `pyproject.toml`):

```bash
(
  VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
  python3 -m venv /tmp/attestation-check && /tmp/attestation-check/bin/pip install --quiet pypi-attestations || exit 1
  for f in "kbm_ledsas_sdk-${VERSION}-py3-none-any.whl" "kbm_ledsas_sdk-${VERSION}.tar.gz"; do
    /tmp/attestation-check/bin/pypi-attestations verify pypi \
      --repository https://github.com/Kubyk-Health/kbm-ledsas-sdk "pypi:${f}" || exit 1
  done
)
```

Each file prints `OK: <file name>`; a file without an attestation, or with one signed by
another repository, fails the block (exit status 1).

A release pull request is never squash-merged: it is merged with a merge commit, so the
release commit, signed off by its author, stays on `main` unchanged and is the commit the tag
names. The merge commit takes the message prepared with the release, pasted unchanged in place
of GitHub's default; a message typed at merge time is never used. The `Release` workflow
refuses a tagged commit without a `Signed-off-by:` trailer for its author.

Before the release pull request is opened, the maintainer runs, on its branch, the "Pull request
checks" above and three checks that no pull-request workflow runs:

- `actionlint` on the workflows (`actionlint .github/workflows/*.yml`);
- an install of the built wheel into a new virtual environment, outside the clone:
  `python3 -m venv /tmp/wheel-check && /tmp/wheel-check/bin/pip install dist/*.whl && (cd /tmp && /tmp/wheel-check/bin/python -c "import kbm_ledsas_sdk; print(kbm_ledsas_sdk.__version__)")`;
- the steps of the `Generate SBOM` job of `.github/workflows/release.yml` on that wheel, which end
  with `.github/scripts/finish_sbom.py` (it checks the SBOM it writes).

Before tagging:

1. Change every `blob/v<previous>/` and `tree/v<previous>/` link in `README.md`,
   `pyproject.toml` and `src/` to `v<version>`; the `Release` workflow refuses a tag whose links
   name `main` or another tag. The source archive and its directory under "Local development" in
   `README.md` name the same version (a test checks it).
2. Set the `[<version>]` date in `CHANGELOG.md` and the `Release:` date at the end of
   `docs/SDK_API_REFERENCE.md` to the release day (UTC).
3. Rehearse with a manual run of the workflow on `main` (TestPyPI, a `.devN` version). The run
   ends with the job that attaches the files to the Release; there it checks that the wheel,
   the sdist and the SBOM are present and makes the source archive and `SHA256SUMS`, and uploads
   nothing.

### Pins that Dependabot does not update

Dependabot updates `pyproject.toml`, the Actions, `.github/*-requirements.txt` (regenerate
them with the `uv pip compile` line in the header of each `.txt` file) and the example's
requirements and compose images. Update these by hand, tag plus digest
(`docker buildx imagetools inspect <image>:<tag>`):

- `GITLEAKS_IMAGE` and `TRUFFLEHOG_IMAGE` in `.github/workflows/secret-scan.yml` and under
  "Secret scans" above;
- the RabbitMQ service image and `AZURITE_IMAGE` of the `integration` job in
  `.github/workflows/ci.yml`, and the two `docker run` images of the README quickstart (the same
  tags as the example's `docker-compose.yml`; a test checks it);
- `setuptools==` and `wheel==` in `pyproject.toml` `[build-system]` and
  `.github/release-requirements.in` (kept equal; a test checks it);
- the base image tag in `examples/hello_world_service/Dockerfile` (`<SDK version>-current`,
  without a digest: it receives security rebuilds).
