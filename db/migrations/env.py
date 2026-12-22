"""Alembic environment. URL from the app settings, metadata from api.models."""

import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from api.config import settings
from api.models import Base

config = context.config
if config.config_file_name is not None:
    # disable_existing_loggers=False: otherwise a migration in a test silences all
    # app loggers that are already imported (api.events.dispatcher, api.request).
    #
    # Reset the root level afterwards: db/alembic.ini sets [logger_root] to WARN,
    # fileConfig() applies that unconditionally. If a migration runs in the same
    # process as the app (every test via the migrated_db_url fixture), that would
    # silently overwrite api.core.logging.configure_logging()'s INFO level for the
    # rest of the process, without any single test noticing it locally.
    _root_level = logging.getLogger().level
    fileConfig(config.config_file_name, disable_existing_loggers=False)
    logging.getLogger().setLevel(_root_level)

# Tests set a URL of their own (throwaway DB); otherwise DATABASE_URL applies.
if not config.get_main_option("sqlalchemy.url"):
    config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata, compare_type=True
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
