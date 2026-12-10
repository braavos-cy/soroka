from alembic import context
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from soroka.db import Base, engine
from soroka import models  # noqa: F401

target_metadata = Base.metadata


def _create_fresh(connection) -> None:
    """An empty database (a new install) gets today's schema from the models and is marked as up to date. Running
    every migration instead failed: 0001 already creates the current schema (create_all), and the later ones then
    change columns that are already changed (0016 renamed page.pdf_key, which does not exist in it)."""
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    Base.metadata.create_all(connection)
    head = ScriptDirectory.from_config(context.config).get_current_head()
    connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
    connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": head})


# looked at on a connection of its own: a transaction left open on the migrations' connection made Alembic treat
# it as the caller's, and the migrations were rolled back when the connection closed (reported as done)
with engine.connect() as probe:
    fresh = not inspect(probe).get_table_names()

with engine.connect() as connection:
    if fresh:
        _create_fresh(connection)
        connection.commit()
    else:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
