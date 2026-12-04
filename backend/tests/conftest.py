"""Unit tests: no database, Redis or scanner needed (files go to a temporary DATA_DIR)."""
import os
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="soroka-test-"))
os.environ.setdefault("CLAMAV_HOST", "")
