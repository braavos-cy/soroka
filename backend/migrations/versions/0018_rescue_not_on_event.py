"""Rescue no longer marks the ingest event force-saved: the event is shared by every file of an upload or message,
so rescuing one file exempted all its siblings from rejection. A rescued document keeps its pages set to "document"
by hand, which is what keeps it out of Rejected; the event flag set by earlier rescues is taken back. (An event a
rescue marked was not forced before: forced documents are never rejected by the classifier, so there was nothing to
rescue.)

Revision ID: 0018
"""
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE ingest_event SET forced = false, force_reason = '' WHERE force_reason = 'rescue'")


def downgrade():
    pass
