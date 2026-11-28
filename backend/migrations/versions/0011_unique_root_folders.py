"""folder: names unique among top-level folders too (the (parent_id, name) constraint ignores parent_id NULL, so two
uploads creating the same new top-level folder at once made two of them). Existing duplicates get " (2)", " (3)" …

Revision ID: 0011
"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, name FROM folder WHERE parent_id IS NULL ORDER BY id")).all()
    taken = {name for _, name in rows}
    seen = set()
    for fid, name in rows:
        if name not in seen:
            seen.add(name)
            continue
        n = 2
        while f"{name} ({n})" in taken:
            n += 1
        new = f"{name} ({n})"
        taken.add(new)
        bind.execute(sa.text("UPDATE folder SET name = :n WHERE id = :i"), {"n": new[:300], "i": fid})
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_folder_root_name ON folder (name) WHERE parent_id IS NULL")


def downgrade():
    op.execute("DROP INDEX IF EXISTS uq_folder_root_name")
