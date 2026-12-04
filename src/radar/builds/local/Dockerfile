# Build image for local sandbox builds. Every version is pinned; the image tag hashes this file.
FROM nvidia/cuda:12.8.1-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    NODE_VERSION=22.12.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3.12=3.12.3-* python3.12-venv=3.12.3-* \
        ca-certificates curl git xz-utils \
    && curl -fsSLo /tmp/node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
    && echo "22982235e1b71fa8850f82edd09cdae7e3f32df1764a9ec298c72d25ef2c164f  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
    && rm /tmp/node.tar.xz \
    && npm install -g @anthropic-ai/claude-code@2.1.329 \
    && ln -s /usr/bin/python3.12 /usr/local/bin/python \
    && rm -rf /var/lib/apt/lists/*

# Ubuntu 24.04 ships a default user at uid 1000; drop it so builder gets a fresh account.
RUN userdel -r ubuntu 2>/dev/null || true \
    && useradd -m -s /bin/bash builder

USER builder
WORKDIR /out/work
