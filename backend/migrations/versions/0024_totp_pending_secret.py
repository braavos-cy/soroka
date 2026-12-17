"""2FA set up again: the new secret is kept apart until a code from it is entered (it replaced the one in use at
once, so closing the dialog left the phone's codes refused).

Revision ID: 0024
"""
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade():
    op.execute('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS totp_pending_secret varchar(64)')
    # a set-up started and never finished before this: its secret was stored as the one in use, but never enabled
    op.execute('UPDATE "user" SET totp_pending_secret = totp_secret, totp_secret = NULL '
               'WHERE NOT totp_enabled AND totp_secret IS NOT NULL')


def downgrade():
    op.execute('UPDATE "user" SET totp_secret = totp_pending_secret '
               'WHERE NOT totp_enabled AND totp_pending_secret IS NOT NULL')
    op.execute('ALTER TABLE "user" DROP COLUMN IF EXISTS totp_pending_secret')
