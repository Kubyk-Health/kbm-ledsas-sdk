# The LEDSAS SDK and its runtime dependencies come pre-installed in this base
# image, and the base image tag starts with the SDK version. Do not install the
# SDK again. <version>-current moves to each security rebuild of that SDK
# version; to freeze one image, pin it by digest (...-current@sha256:<digest>).
# The digest the tag names now:
#   docker buildx imagetools inspect ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current --format '{{.Manifest.Digest}}'
# A dependency bot (Renovate, Dependabot) can propose a new digest for such a
# line. Check what yours proposes for this tag scheme before you rely on it (it
# may also offer the tag of a newer SDK version), and review each change like
# any upgrade ("Base image" in README.md).
# To move the service to another SDK release, change the version in the tag,
# and the digest too if you pinned one (with a digest, the tag is ignored).
FROM ghcr.io/kebormed/kbm-ledsas-base-direct:0.3.7-current

# An image inherits the labels of the image it is built from, and the base
# image's labels describe the base image (its name, version, license and
# links), not this service. They are set to empty values here (the keys
# stay, with ""): add your service's own (title, version, licenses, ...) to
# this instruction.
LABEL org.opencontainers.image.title="" \
      org.opencontainers.image.description="" \
      org.opencontainers.image.version="" \
      org.opencontainers.image.revision="" \
      org.opencontainers.image.created="" \
      org.opencontainers.image.licenses="" \
      org.opencontainers.image.url="" \
      org.opencontainers.image.documentation="" \
      org.opencontainers.image.source="" \
      org.opencontainers.image.vendor=""

# Largest command body accepted (and largest reply sent), in bytes. Up to
# KBM_LEDSAS_PREFETCH (10) bodies are held at once, each taking about 25 times
# its size when parsed: the SDK default (16 MiB) allows about 4 GiB, more than a
# small container has. 1 MiB (the value of .env.example) keeps it near 250 MiB.
# `docker run -e` or `--env-file` overrides it: raise it only with the memory
# you give the container, and send large data as a blob reference.
ENV KBM_LEDSAS_MAX_PAYLOAD_BYTES=1048576

WORKDIR /app

# The base image runs as the non-root user kbmuser (uid 1000, gid 1000). Switch
# to root only to install this service's own dependencies, then switch back.
USER root
# /app (created by the base image for kbmuser) becomes root's, so the running
# service can neither change nor replace its code here. The service writes no
# files in /app; give it /tmp (or a mounted volume) for scratch files.
RUN chown root:root /app && chmod 0755 /app
COPY requirements.txt .
RUN PIP_ROOT_USER_ACTION=ignore pip install --no-cache-dir -r requirements.txt && pip check

# The code stays owned by root (read-only for kbmuser).
COPY main.py .

# Last root step: remove the package installer from the final image. It is only
# needed while building, never at runtime. Keep every pip command above this line
# (below it pip is gone and a pip command fails the build), and install into the
# base image's Python as above, not into a virtual environment: the check fails
# the build if an installed copy of pip remains in the image.
RUN PIP_ROOT_USER_ACTION=ignore python -m pip uninstall --yes pip \
 && ! python -c "import pip" 2>/dev/null \
 && ! find / -xdev \( -path '*/site-packages/pip' -o -name 'pip-*.dist-info' \) -print | grep .

# Back to kbmuser, by number: Kubernetes runAsNonRoot can verify a numeric user
# only (with a name it refuses the pod unless runAsUser is set).
USER 1000:1000

# The port of the health server (KBM_LEDSAS_HEALTH_PORT, 8090 by default).
# EXPOSE records it for the image's users and tools and does not publish it by
# itself: `docker run -p 8090:8090` publishes it, and so does `docker run -P`.
# It stays unreachable from outside the container while KBM_LEDSAS_HEALTH_HOST
# is the default 127.0.0.1: set it to 0.0.0.0 for probes from outside.
EXPOSE 8090
CMD ["python", "main.py"]
