# Toy task sandbox image: Python 3.12 plus git, ripgrep and pytest (M4).
#
# Build with no context, so nothing from tasks/toy (hidden tests, gold patches) is ever
# sent to the Docker daemon:   make toy-image
# Only the build uses the network; sandboxes made from this image are offline (ADR 0010).
#
# Everything is pinned. The base is pinned by its multi-arch index digest. If Debian ships
# a point release that drops a pinned package version, the build fails loudly: update the
# pin (apt-cache policy git ripgrep in the base image) and bump the image tag in the
# Makefile.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git=1:2.47.3-0+deb13u1 \
      ripgrep=14.1.1-1+b4 \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --disable-pip-version-check pytest==9.2.0

# Sandboxes run as uid 1000 with HOME=/tmp (ADR 0002): keep git from asking who we are.
ENV GIT_CONFIG_NOSYSTEM=1 \
    PYTHONDONTWRITEBYTECODE=1
