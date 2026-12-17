#!/usr/bin/env bash
# Build the handwriting reader image if it is not there yet (docker-compose.yml runs it as the `reader` service).
# Bump VERSION here and in docker-compose.yml after changing this folder, so it is rebuilt.
set -euo pipefail
VERSION=1
DOCKER=${DOCKER:-docker}
cd "$(dirname "$0")"
if ! $DOCKER image inspect "soroka-reader:$VERSION" >/dev/null 2>&1; then
  echo ">> Building soroka-reader:$VERSION (downloads the 5.8 GB handwriting model once, takes a while)"
  $DOCKER build -t "soroka-reader:$VERSION" .
fi
