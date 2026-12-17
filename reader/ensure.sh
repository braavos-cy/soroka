#!/usr/bin/env bash
# The handwriting reader's model, Qwen3-VL-8B-Instruct (Apache-2.0; Q4_K_M + its image encoder mmproj Q8_0, both by
# Qwen, 5.8 GB), in the Docker volume soroka-reader-models: downloaded and checked once. docker-compose.yml runs
# llama.cpp's server image on it (service reader). Kept in a volume, not built into an image of its own: this Docker
# (containerd image store) keeps an image's files three times (unpacked, the build cache's copy, the compressed
# layer), 17 GB for this model.
# Change the model: new files and checksums here, bump VERSION (the volume is filled again).
set -euo pipefail
VERSION=1
VOLUME=soroka-reader-models
SERVER=ghcr.io/ggml-org/llama.cpp:server@sha256:bb30a85b3f1963cb1b731c0dc989a6762a5e9cfbb19005796aa0ee9cd8e01ba1
HF=https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct-GGUF/resolve/f982a07559d4a2f6c8744d840bf6fccab30eea96
DOCKER=${DOCKER:-docker}
$DOCKER volume create "$VOLUME" >/dev/null
if ! $DOCKER run --rm -v "$VOLUME:/models" --entrypoint sh "$SERVER" -c "test -f /models/ok-$VERSION"; then
  echo ">> Downloading the handwriting model into $VOLUME (5.8 GB, once)"
  $DOCKER run --rm -v "$VOLUME:/models" --entrypoint sh "$SERVER" -c "set -e; cd /models; rm -f ok-* *.part
    curl -fsSL -o model.gguf.part $HF/Qwen3VL-8B-Instruct-Q4_K_M.gguf
    curl -fsSL -o mmproj.gguf.part $HF/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf
    echo '67d1659bfe71b89d50b45a4ad1a9e5b997e5bb16ce5da66a6a6167abd569e9e2  model.gguf.part' | sha256sum -c
    echo 'c6ba85508d82f42590e6eb77d5340369ab6fecf107a7561d809523d8aa5f3bfd  mmproj.gguf.part' | sha256sum -c
    mv model.gguf.part model.gguf; mv mmproj.gguf.part mmproj.gguf; touch ok-$VERSION"
fi
