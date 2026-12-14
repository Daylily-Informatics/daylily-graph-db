"""Independent disposable database targets for tests that can retain a fence."""

import uuid

import yaml
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


def disposable_postgres_target(pg_instance, tmp_path):
    """Keep every writer fence in a distinct disposable database.

    The parent fixture owns the local cluster and its cleanup. A failed
    acquisition must leave its database closed without blocking any peer.
    """
    database = "tapdb_identity_" + uuid.uuid4().hex
    operator = pg_instance["operator_user"]
    runtime = pg_instance["user"]
    control = create_engine(
        make_url(pg_instance["operator_dsn"]).set(database="postgres"),
        isolation_level="AUTOCOMMIT",
    )
    try:
        with control.connect() as admin:
            admin.exec_driver_sql(f'CREATE DATABASE "{database}" OWNER "{operator}"')
            admin.exec_driver_sql(
                f'REVOKE CONNECT ON DATABASE "{database}" FROM PUBLIC'
            )
            admin.exec_driver_sql(
                f'GRANT CONNECT ON DATABASE "{database}" TO "{runtime}"'
            )
    finally:
        control.dispose()

    config = yaml.safe_load(pg_instance["config_path"].read_text(encoding="utf-8"))
    config["target"]["database"] = database
    config_path = tmp_path / "testclient" / "testdb" / "tapdb-config.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    config_path.chmod(0o600)
    return {
        **pg_instance,
        "config_path": config_path,
        "config_dir": config_path.parent,
        "database": database,
        "runtime_user": runtime,
        **{
            key: make_url(pg_instance[key])
            .set(database=database)
            .render_as_string(hide_password=False)
            for key in ("dsn", "operator_dsn")
        },
    }
