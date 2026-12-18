"""documents: the tier (the OK / check / needs review badge) leaves out pages a person accepted or corrected, as
soroka.pipeline.control.document_tier now does; documents processed before kept the "check" or "needs review" of a
page already accepted (10 documents on production, instant).

Revision ID: 0028
"""
import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade():
    op.get_bind().execute(sa.text("""
        WITH pt AS (
          SELECT d.id,
                 max(CASE pg.tier WHEN 'low' THEN 2 WHEN 'medium' THEN 1 WHEN 'high' THEN 0 END)
                   FILTER (WHERE pg.status = 'error' OR NOT pg.reviewed) AS r
          FROM document d
          JOIN document_version v ON v.id = d.current_version_id
          CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) e(pid)
          JOIN page pg ON pg.id = CAST(e.pid AS int)
          WHERE d.status IN ('ready', 'error', 'rejected')
          GROUP BY d.id HAVING bool_or(pg.reviewed))
        UPDATE document d
        SET tier = CASE coalesce(pt.r, 0) WHEN 2 THEN 'low' WHEN 1 THEN 'medium' ELSE 'high' END
        FROM pt WHERE pt.id = d.id"""))


def downgrade():
    pass  # the previous code sets the old tier again the next time a document is processed
