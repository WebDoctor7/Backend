import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool, text

from main import Base as ApiBase
from orchestrator import Base as WorkflowBase

config = context.config
if os.getenv("DATABASE_URL"):
    config.set_main_option("sqlalchemy.url", os.getenv("DATABASE_URL"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = [ApiBase.metadata, WorkflowBase.metadata]


def include_schemas(name, type_, parent_names):
    if type_ == "schema":
        return name in ("api", "workflow")
    return True


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS api;"))
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS workflow;"))
        connection.commit()

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            include_name=include_schemas,
            version_table_schema="public",
        )

        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
