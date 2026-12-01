# Build image for local sandbox builds. Every version is pinned; the image tag hashes this file.
FROM nvidia/cuda:12.8.1-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    NODE_VERSION=22.12.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3.12=3.12.3-* python3.12-venv=3.12.3-* \
        ca-certificates curl git xz-utils \
    && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
        | tar -xJ -C /usr/local --strip-components=1 \
    && npm install -g @anthropic-ai/claude-code@2.1.329 \
    && ln -s /usr/bin/python3.12 /usr/local/bin/python \
    && rm -rf /var/lib/apt/lists/*

# Ubuntu 24.04 ships a default user at uid 1000; drop it so builder gets a fresh account.
RUN userdel -r ubuntu 2>/dev/null || true \
    && useradd -m -s /bin/bash builder

USER builder
WORKDIR /out/work
