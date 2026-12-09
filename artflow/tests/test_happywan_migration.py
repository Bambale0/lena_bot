from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_additive_intents_and_approved_tariffs_never_activate_existing_catalog():
    migration = import_module("db.migrations.versions.060_happywan_intents")
    database = sa.create_engine("sqlite:///:memory:")
    with database.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE generations (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE model_costs (model_key TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
            "gen_type TEXT NOT NULL, credits REAL NOT NULL, is_active BOOLEAN NOT NULL)"
        )
        conn.exec_driver_sql(
            "INSERT INTO model_costs VALUES ('happywan__resolution=720p','Reviewed custom','video',4.5,TRUE)"
        )
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        assert "happywan_intents" in sa.inspect(conn).get_table_names()
        rows = dict((str(key), (float(rate), bool(active))) for key, rate, active in conn.exec_driver_sql(
            "SELECT model_key,credits,is_active FROM model_costs"
        ))
        assert rows == {
            "happywan": (4, False),
            "happywan__resolution=480p": (2, True),
            "happywan__resolution=720p": (4.5, True),
            "happywan__resolution=1080p": (6, True),
        }
