import json
import types
from unittest.mock import create_autospec

import pytest


@pytest.fixture(autouse=True)
def _preset_domain_env(monkeypatch):
    """The engine doubles in this module have no SQLAlchemy event dispatcher."""
    from daylily_tapdb import connection

    monkeypatch.setattr(
        connection,
        "install_engine_profile",
        create_autospec(connection.install_engine_profile),
    )
    monkeypatch.setenv("MERIDIAN_DOMAIN_CODE", "Z")
    monkeypatch.setenv("TAPDB_OWNER_REPO", "daylily-tapdb")


def test_hyphenated_schema_is_one_search_path_entry():
    from daylily_tapdb.security_context import (
        TapdbTransactionContext,
        transaction_context_pgoptions,
    )

    context = TapdbTransactionContext(
        config_identity="reader-semantic",
        schema_name="catalog-reader-semantic",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        tenant_id=None,
        actor="reader",
    )
    options = transaction_context_pgoptions(context).split()
    assert '-csearch_path="catalog-reader-semantic"' in options
    assert "-csession.current_schema_name=catalog-reader-semantic" in options


def _conn_kwargs(**overrides):
    values = {
        "db_user": "tapdb",
        "app_username": "pytest",
        "domain_code": "Z",
        "owner_repo_name": "daylily-tapdb",
        "issuance_profile": {"version": 1, "mode": "canonical"},
        "config_identity": "test:/explicit/tapdb-config.yaml",
        "echo_sql": False,
        "engine_type": "local",
    }
    values.update(overrides)
    return values


def test_connection_builds_default_url_and_creates_engine(monkeypatch):
    from daylily_tapdb import connection as m

    monkeypatch.setenv("USER", "alice")

    called = {}

    class FakeEngine:
        def dispose(self):
            return None

    def fake_create_engine(url, **kwargs):
        called["url"] = url
        called["kwargs"] = kwargs
        return FakeEngine()

    # avoid needing a real SQLAlchemy Engine inside sessionmaker
    monkeypatch.setattr(m, "create_engine", fake_create_engine)
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    conn = m.TAPDBConnection(
        **_conn_kwargs(
            db_url=None,
            db_hostname="localhost:5533",
            db_pass="",
            db_name="tapdb",
        )
    )
    assert "postgresql://tapdb:@localhost:5533/tapdb" == called["url"]
    assert conn.engine is not None


def test_missing_domain_env_raises(monkeypatch):
    from daylily_tapdb import connection as m

    monkeypatch.delenv("MERIDIAN_DOMAIN_CODE", raising=False)
    monkeypatch.delenv("TAPDB_OWNER_REPO", raising=False)
    monkeypatch.setattr(
        m, "create_engine", lambda *a, **k: types.SimpleNamespace(dispose=lambda: None)
    )
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    with pytest.raises(ValueError, match="domain_code is required"):
        m.TAPDBConnection(**_conn_kwargs(db_url="sqlite:///:memory:", domain_code=None))


def test_session_scope_commit_true_commits(monkeypatch):
    from daylily_tapdb import connection as m

    monkeypatch.setattr(
        m, "create_engine", lambda *a, **k: types.SimpleNamespace(dispose=lambda: None)
    )
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)
    conn = m.TAPDBConnection(
        **_conn_kwargs(db_url="sqlite:///:memory:", schema_name="tapdb_unit")
    )

    class Trans:
        def __init__(self):
            self.committed = False
            self.rolled_back = False

        def commit(self):
            self.committed = True

        def rollback(self):
            self.rolled_back = True

    class Sess:
        def __init__(self):
            self.bind = types.SimpleNamespace(
                dialect=types.SimpleNamespace(name="postgresql")
            )
            self.trans = Trans()
            self.closed = False
            self.statements = []

        def begin(self):
            return self.trans

        def begin_nested(self):
            return types.SimpleNamespace(commit=lambda: None, rollback=lambda: None)

        def execute(self, statement, params=None):
            self.statements.append((str(statement), params))

        def close(self):
            self.closed = True

    s = Sess()
    conn._Session = lambda: s

    with conn.session_scope(commit=True) as session:
        assert session is s

    assert s.trans.committed is True
    assert s.trans.rolled_back is False
    assert s.closed is True
    assert len(s.statements) == 1
    settings = dict(json.loads(s.statements[0][1]["settings"]))
    assert settings["TimeZone"] == "UTC"
    assert settings["session.current_domain_code"] == "Z"
    assert settings["session.current_owner_repo_name"] == "daylily-tapdb"
    assert settings["session.current_username"] == "pytest"
    assert settings["search_path"] == "tapdb_unit"
    assert '"tapdb_unit".tapdb_assert_runtime_role()' in s.statements[0][0]


def test_session_scope_commit_false_rolls_back(monkeypatch):
    from daylily_tapdb import connection as m

    monkeypatch.setattr(
        m, "create_engine", lambda *a, **k: types.SimpleNamespace(dispose=lambda: None)
    )
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)
    conn = m.TAPDBConnection(
        **_conn_kwargs(db_url="sqlite:///:memory:", schema_name="tapdb_unit")
    )

    class Trans:
        def __init__(self):
            self.committed = False
            self.rolled_back = False

        def commit(self):
            self.committed = True

        def rollback(self):
            self.rolled_back = True

    class Sess:
        def __init__(self):
            self.bind = types.SimpleNamespace(
                dialect=types.SimpleNamespace(name="postgresql")
            )
            self.trans = Trans()

        def begin(self):
            return self.trans

        def begin_nested(self):
            return types.SimpleNamespace(commit=lambda: None, rollback=lambda: None)

        def execute(self, *a, **k):
            return None

        def close(self):
            return None

    s = Sess()
    conn._Session = lambda: s

    with conn.session_scope(commit=False):
        pass

    assert s.trans.committed is False
    assert s.trans.rolled_back is True


def test_session_scope_exception_rolls_back_and_reraises(monkeypatch):
    from daylily_tapdb import connection as m

    monkeypatch.setattr(
        m, "create_engine", lambda *a, **k: types.SimpleNamespace(dispose=lambda: None)
    )
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)
    conn = m.TAPDBConnection(
        **_conn_kwargs(db_url="sqlite:///:memory:", schema_name="tapdb_unit")
    )

    class Trans:
        def __init__(self):
            self.rolled_back = False

        def commit(self):
            raise AssertionError("should not commit")

        def rollback(self):
            self.rolled_back = True

    class Sess:
        def __init__(self):
            self.bind = types.SimpleNamespace(
                dialect=types.SimpleNamespace(name="postgresql")
            )
            self.trans = Trans()

        def begin(self):
            return self.trans

        def begin_nested(self):
            return types.SimpleNamespace(commit=lambda: None, rollback=lambda: None)

        def execute(self, *a, **k):
            return None

        def close(self):
            return None

    s = Sess()
    conn._Session = lambda: s

    try:
        with conn.session_scope(commit=True):
            raise ValueError("fail")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")

    assert s.trans.rolled_back is True


def test_reflect_tables_and_close_handle_exceptions(monkeypatch, caplog):
    from daylily_tapdb import connection as m

    class Engine:
        def __init__(self):
            self.raise_dispose = False

        def dispose(self):
            if self.raise_dispose:
                raise RuntimeError("dispose boom")

    monkeypatch.setattr(m, "create_engine", lambda *a, **k: Engine())
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)
    conn = m.TAPDBConnection(**_conn_kwargs(db_url="sqlite:///:memory:"))

    prepared = {}

    class AB:
        def prepare(self, autoload_with):
            prepared["autoload_with"] = autoload_with

    conn.AutomapBase = AB()
    conn.reflect_tables()
    assert prepared["autoload_with"] is conn.engine

    conn.engine.raise_dispose = True
    with caplog.at_level("WARNING"):
        conn.close()


def test_session_scope_context_failure_aborts_before_business_work(monkeypatch):
    from unittest.mock import MagicMock

    from daylily_tapdb import connection as m

    monkeypatch.setattr(m, "create_engine", lambda *a, **k: MagicMock())
    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.execute.side_effect = RuntimeError(
        "could not set session.current_domain_code"
    )
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: session)
    conn = m.TAPDBConnection(
        **_conn_kwargs(db_url="sqlite:///:memory:", schema_name="tapdb_unit")
    )
    with pytest.raises(RuntimeError, match="current_domain_code"):
        with conn.session_scope(commit=True):
            pytest.fail("business work ran without a complete authorization context")
    session.begin.return_value.rollback.assert_called_once_with()
    session.begin.return_value.commit.assert_not_called()
    session.close.assert_called_once_with()


@pytest.mark.parametrize("engine_type", ["local", "compose"])
def test_url_delimiters_in_credentials_preserve_the_configured_target(
    engine_type,
    monkeypatch,
):
    from unittest.mock import Mock

    from sqlalchemy.engine import make_url

    from daylily_tapdb import connection as m

    create = Mock()
    monkeypatch.setattr(m, "create_engine", create)
    monkeypatch.setattr(m, "sessionmaker", Mock())
    with m.TAPDBConnection(
        **_conn_kwargs(
            engine_type=engine_type,
            db_hostname="offline.invalid:5432",
            db_user="role@owner",
            db_pass="a+b c/d:%40@?#",
            db_name="catalog",
            schema_name="test_scope",
        )
    ) as connection:
        url = make_url(create.call_args.args[0])
        assert (url.host, url.port, url.database) == (
            "offline.invalid",
            5432,
            "catalog",
        )
        assert url.username == "role@owner"
        assert url.password == "a+b c/d:%40@?#"
        with pytest.raises(RuntimeError, match="session_scope"):
            connection.get_session()
    create.return_value.dispose.assert_called_once_with()


@pytest.mark.parametrize(
    "override,reason",
    [
        ({"config_identity": ""}, "config_identity"),
        ({"owner_repo_name": ""}, "owner_repo_name"),
        (
            {"engine_type": "aurora", "db_url": "postgresql://offline.invalid/catalog"},
            "credential mode",
        ),
    ],
)
def test_invalid_target_never_opens_an_engine(monkeypatch, override, reason):
    from unittest.mock import Mock

    from daylily_tapdb import connection as m

    create = Mock()
    monkeypatch.setattr(m, "create_engine", create)
    with pytest.raises(ValueError, match=reason):
        m.TAPDBConnection(**_conn_kwargs(**override))
    create.assert_not_called()


def test_operator_session_installs_context_and_requires_operator_role(monkeypatch):
    from unittest.mock import MagicMock

    from daylily_tapdb import connection as m

    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    monkeypatch.setattr(m, "create_engine", MagicMock())
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: session)
    check = MagicMock(side_effect=ValueError("operator refused"))
    monkeypatch.setattr(m, "assert_operator_role", check)
    connection = m.TAPDBConnection(
        **_conn_kwargs(
            connection_role="operator",
            schema_name="review",
            db_url="postgresql://offline.invalid/catalog",
        )
    )
    with pytest.raises(ValueError, match="operator refused"):
        with connection.session_scope(commit=True):
            pytest.fail("A non-operator cannot receive the operator session")
    assert session.execute.call_count == 1
    assert (
        dict(json.loads(session.execute.call_args.args[1]["settings"]))["search_path"]
        == "review"
    )
    check.assert_called_once_with(session)
    session.begin.return_value.rollback.assert_called_once_with()
    session.close.assert_called_once_with()
