"""Historical runtime identities do not grant access on a relocated writer."""

from unittest.mock import Mock

import pytest

from daylily_tapdb.audit_storage import enforce_audit_read_grants


def _catalog(rows, *, writer_member=False, can_mutate=False):
    statements = []

    def execute(statement, params=None):
        sql = " ".join(str(statement).split())
        statements.append((sql, params))
        response = Mock()
        if "tapdb_runtime_principal_scope" in sql:
            assert sql.startswith("SELECT ")
            if "LEFT JOIN pg_catalog.pg_roles" in sql:
                assert "r.rolname = s.role_name" in sql
                assert "rolcanlogin" not in sql
                return iter(rows)
            response.scalars.return_value.all.return_value = [name for name, _ in rows]
        elif "pg_catalog.pg_attribute" in sql:
            response.scalars.return_value.all.return_value = ["note"]
        elif "pg_catalog.pg_has_role" in sql:
            response.scalar_one.return_value = writer_member
        elif "pg_catalog.has_table_privilege" in sql:
            assert "has_any_column_privilege" in sql
            response.scalar_one.return_value = can_mutate
        else:
            assert sql.startswith(("REVOKE ", "GRANT SELECT "))
        return response

    return Mock(execute=execute), statements


def _relocate(connection):
    return enforce_audit_read_grants(
        connection,
        database="service",
        schema="records",
        defer_runtime_grants=True,
    )


def test_relocation_reports_missing_roles_and_never_grants_from_scope_history():
    connection, log = _catalog([("former", None), ("present", 17), ("retired", None)])
    assert _relocate(connection) == ("former", "retired")
    assert [sql for sql, _ in log if not sql.startswith("SELECT ")] == [
        'REVOKE ALL ON TABLE "records".audit_log FROM "present"',
        'REVOKE INSERT ("note"), UPDATE ("note"), REFERENCES ("note") '
        'ON "records".audit_log FROM "present"',
    ]
    assert [params["role"] for _, params in log if params and "role" in params] == [
        "present",
        "present",
    ]


def test_relocation_can_complete_before_current_runtime_bootstrap():
    connection, log = _catalog([("former", None), ("selected", None)])
    assert _relocate(connection) == ("former", "selected")
    assert all(sql.startswith("SELECT ") for sql, _ in log)
    assert not any(params and "role" in params for _, params in log)


@pytest.mark.parametrize(
    ("denial", "reason"),
    [
        ({"writer_member": True}, "member of the audit-writer role"),
        ({"can_mutate": True}, "inherited or PUBLIC audit mutation"),
    ],
)
def test_relocation_keeps_existing_role_denials(denial, reason):
    connection, log = _catalog([("former", None), ("present", 17)], **denial)
    with pytest.raises(ValueError, match=reason):
        _relocate(connection)
    assert not any(sql.startswith("GRANT ") for sql, _ in log)


def test_relocation_defers_reads_even_if_every_historical_login_exists():
    connection, log = _catalog([("existing", 17)])
    assert _relocate(connection) == ()
    assert not any(sql.startswith("GRANT ") for sql, _ in log)


def test_ordinary_adoption_keeps_bound_runtime_read_access():
    connection, log = _catalog([("existing", 17)])
    assert (
        enforce_audit_read_grants(connection, database="service", schema="records")
        is None
    )
    assert [sql for sql, _ in log if sql.startswith("GRANT ")] == [
        'GRANT SELECT ON TABLE "records".audit_log TO "existing"'
    ]
