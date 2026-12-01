"""Alembic environment shared by the three migration lines (see alembic.ini)."""
from alembic import context
from sqlalchemy import engine_from_config, pool

from backend.db import normalize_url
from backend.models import ControlBase
from banks.models import InventoryBase, LegacyBase, ModernBase

config = context.config
TARGETS = {
    "bank_modern": [InventoryBase.metadata, ModernBase.metadata],
    "bank_legacy": [InventoryBase.metadata, LegacyBase.metadata],
    "control": [ControlBase.metadata],
}
target = config.get_section_option(config.config_ini_section, "target")
target_metadata = TARGETS[target]
url = context.get_x_argument(as_dictionary=True).get("url")
if not url:
    raise SystemExit("pass the database URL with -x url=...")
config.set_main_option("sqlalchemy.url", normalize_url(url).replace("%", "%%"))


def run_migrations_offline():
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connectable = engine_from_config(config.get_section(config.config_ini_section, {}) | {
        "sqlalchemy.url": config.get_main_option("sqlalchemy.url")}, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True,
                          version_table=f"alembic_version_{target}")
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
