"""Trusted devices: the 2FA code is asked only when a sign-in looks unusual (soroka/devices.py): browsers where the
code was entered, and the networks it was entered from.

Revision ID: 0023
"""
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE "user" ADD COLUMN IF NOT EXISTS login_networks jsonb NOT NULL DEFAULT '{}'""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS trusted_device (
            id serial PRIMARY KEY,
            user_id integer NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
            device_hash varchar(64) NOT NULL,
            family varchar(60) NOT NULL DEFAULT '',
            user_agent varchar(400) NOT NULL DEFAULT '',
            ip varchar(64) NOT NULL DEFAULT '',
            created_at timestamptz NOT NULL DEFAULT now(),
            verified_at timestamptz NOT NULL DEFAULT now(),
            last_login_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (user_id, device_hash)
        )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_trusted_device_user_id ON trusted_device (user_id)")


def downgrade():
    op.execute("DROP TABLE IF EXISTS trusted_device")
    op.execute('ALTER TABLE "user" DROP COLUMN IF EXISTS login_networks')
