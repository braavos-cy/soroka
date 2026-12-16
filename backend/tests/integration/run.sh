#!/usr/bin/env bash
# Integration tests: the real API and processing pipeline against a throwaway Postgres and Redis (started here on a
# private Docker network, no ports published, removed afterwards; production and dev data are never touched).
# Uses the backend image (docker compose build api, or SOROKA_TEST_IMAGE) with this checkout's code mounted over it.
#   backend/tests/integration/run.sh [pytest args]
set -euo pipefail
cd "$(dirname "$0")/../.."
id="soroka-it-$$"
cleanup() { docker rm -f "$id-db" "$id-redis" >/dev/null 2>&1 || true; docker network rm "$id" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker network create "$id" >/dev/null
docker run -d --name "$id-db" --network "$id" -e POSTGRES_USER=soroka -e POSTGRES_PASSWORD=soroka \
  -e POSTGRES_DB=soroka_test postgres:16-alpine >/dev/null
docker run -d --name "$id-redis" --network "$id" redis:7-alpine >/dev/null
# the first "ready" comes from the init server, which restarts once the database is created
until docker exec "$id-db" pg_isready -U soroka -d soroka_test -h 127.0.0.1 >/dev/null 2>&1; do sleep 1; done
# the upload page's own copy of the accepted types and size limit, checked against the server's
docker run --rm --network "$id" -v "$PWD":/app:ro --tmpfs /data \
  -v "$PWD/../frontend/src/components/Upload.tsx":/frontend/Upload.tsx:ro \
  -e SOROKA_TEST_DATABASE_URL="postgresql+psycopg://soroka:soroka@$id-db:5432/soroka_test" \
  -e SOROKA_TEST_REDIS_URL="redis://$id-redis:6379/0" \
  "${SOROKA_TEST_IMAGE:-soroka-backend}" python -m pytest -q -p no:cacheprovider tests/integration "$@"
