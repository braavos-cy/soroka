"""document.accepted_at: when a document first finished as a document. Accepted documents are never rejected by the
classifier again: a reprocess with a stricter threshold or a new model sent filed documents to Rejected, from where
retention deleted them for good.

Set for every document that finished as one: ready now, or being processed again after it was finalized (a tier is
only set by finalizing; rejected and failed documents are left out).

Also: deleting a folder put the rejected documents in it in the Trash as well (rejected and trashed at once, deleted
by the Rejected expiry while in the Trash). They go back to Rejected.

Revision ID: 0019
"""
import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("document", sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE document SET accepted_at = updated_at WHERE status = 'ready' "
               "OR (status IN ('queued', 'processing', 'stopped') AND tier IS NOT NULL)")
    op.execute("UPDATE document SET trashed_at = NULL, trashed_by = NULL "
               "WHERE trashed_at IS NOT NULL AND status = 'rejected'")


def downgrade():
    op.drop_column("document", "accepted_at")
