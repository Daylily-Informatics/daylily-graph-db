"""Explicit installed-wheel acceptance case, copied out of the source tree."""

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

from daylily_tapdb.cli import framework_app
from daylily_tapdb.euid import HistoricalParts, binding_spec_version, parse_euid
from tests.registered_issuance import (
    _set_operator_context,
    exercise_registered_issuance,
)


def test_packaged_issuance(pg_instance, versioned_issuance_config):
    command = ["--config", str(pg_instance["config_path"]), "db"]
    runner = CliRunner()
    for operation in (["schema", "apply"], ["data", "seed"]):
        result = runner.invoke(framework_app, [*command, *operation])
        assert result.exit_code == 0, result.output

    schema = pg_instance["schema_name"]
    engine = create_engine(pg_instance["operator_dsn"], poolclass=NullPool)
    with engine.begin() as connection:
        exercise_registered_issuance(
            connection,
            dict(versioned_issuance_config, schema_name=schema),
            pg_instance["database"],
        )
        # Read the original owner's seeded v1 template by its persisted binding.
        _set_operator_context(connection, schema, "pytest:historical-read")
        original = connection.exec_driver_sql(
            "SELECT euid, euid_seq, euid_spec_version FROM generic_template "
            "WHERE issuer_app_code='daylily-tapdb' ORDER BY uid LIMIT 1"
        ).one()
        historical = parse_euid(
            original.euid, spec_version=binding_spec_version(original.euid_spec_version)
        )
        assert isinstance(historical, HistoricalParts)
        assert historical.x == original.euid_seq
