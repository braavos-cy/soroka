"""Indexes for looking documents and files up by their ingest event (the chat reaction on every finalized bot
document, context appends, permanent deletion), for the reactions the WhatsApp connector polls for every 5 s,
and for the per-chat message counts on the admin page. Each of these read the whole table.

Revision ID: 0020
"""
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

INDEXES = {
    "ix_document_ingest_event_id": "document (ingest_event_id)",
    "ix_file_original_ingest_event_id": "file_original (ingest_event_id)",
    "ix_ingest_event_platform_chat_id": "ingest_event (platform, chat_id)",
    "ix_ingest_event_reaction_pending": "ingest_event (platform) WHERE reaction IS NOT NULL AND reaction_sent_at IS NULL",
}


def upgrade():
    for name, on in INDEXES.items():
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {on}")


def downgrade():
    for name in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
