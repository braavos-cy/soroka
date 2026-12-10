"""Unit tests: no database, Redis or scanner needed (files go to a temporary DATA_DIR)."""
import os
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="soroka-test-"))
os.environ.setdefault("CLAMAV_HOST", "")

# Integration tests (tests/integration) need a throwaway Postgres and Redis, which they wipe: they are only collected
# when tests/integration/run.sh starts those and names them (see there).
collect_ignore = [] if os.environ.get("SOROKA_TEST_DATABASE_URL") else ["integration"]
