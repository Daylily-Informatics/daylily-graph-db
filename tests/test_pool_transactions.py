"""Pool lifetime, per-request actor binding and transaction failure boundaries."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine

from admin import db_metrics, db_pool
from daylily_tapdb import connection
from daylily_tapdb.issuance import owner_for_session, profile_for_session
from daylily_tapdb.web import runtime


@pytest.fixture
def target(tmp_path):
    return {
        "config_path": str(tmp_path / "tapdb.yaml"),
        "schema_name": "test_scope",
        "engine_type": "local",
        "host": "offline.invalid",
        "port": "5432",
        "database": "catalog",
        "user": "catalog_runtime",
        "password": "",
        "tenant_id": "00000000-0000-0000-0000-00000000000a",
        "domain_code": "Z",
        "owner_repo_name": "first-owner",
        "issuance_profile": {"version": 1, "mode": "canonical"},
    }


@pytest.mark.parametrize("surface", ["admin", "web"])
def test_pool_is_replaced_once_on_schema_owner_or_issuer_change(
    surface, target, monkeypatch, versioned_issuance_config
):
    """Use real SQLAlchemy event dispatch without opening a network connection."""
    module = db_pool if surface == "admin" else runtime
    close = (
        db_pool.dispose_all_engines
        if surface == "admin"
        else runtime.dispose_all_runtime_engines
    )
    close()
    engines = []
    settings = {
        "db_pool_size": 2,
        "db_max_overflow": 0,
        "db_pool_timeout": 0,
        "db_pool_recycle": 0,
    }

    def offline_engine(url, **options):
        assert (
            options["max_overflow"]
            == options["pool_timeout"]
            == options["pool_recycle"]
            == 0
        )
        assert options["pool_size"] == 2
        assert url.database == target["database"]
        engine = create_engine("sqlite:///:memory:")
        engine.dispose = Mock(wraps=engine.dispose)
        engines.append(engine)
        return engine

    monkeypatch.setattr(module, "get_db_config", lambda **kw: dict(target))
    monkeypatch.setattr(module, "get_admin_settings", lambda **kw: settings)
    monkeypatch.setattr(module, "create_engine", offline_engine)
    monkeypatch.setattr(
        db_metrics, "maybe_install_engine_metrics", lambda *a, **kw: None
    )

    def checkout():
        if surface == "web":
            return runtime.get_db(target["config_path"])
        return db_pool.get_db_connection()

    try:
        first = checkout()
        first.app_username = "operator"
        next_request = checkout()
        assert first._bundle is next_request._bundle
        assert next_request.app_username is None
        assert next_request.attribution is None
        for change in (
            {"schema_name": "different_schema"},
            {"owner_repo_name": "lab-owner"},
            {"issuance_profile": versioned_issuance_config["issuance_profile"]},
        ):
            prior = engines[-1]
            target.update(change)
            current = checkout()
            prior.dispose.assert_called_once_with()
            assert current._bundle.engine is not prior
            with current._bundle.SessionFactory() as session:
                assert owner_for_session(session) == target["owner_repo_name"]
                assert (
                    profile_for_session(session).to_dict() == target["issuance_profile"]
                )
        assert len(engines) == 4
    finally:
        close()
    for engine in engines:
        engine.dispose.assert_called_once_with()


@pytest.mark.parametrize("surface", ["admin", "web", "native"])
@pytest.mark.parametrize("failure", ["begin", "role", None])
def test_pool_never_reuses_request_identity_or_leaks_a_failed_session(
    surface, failure, target, monkeypatch, attributed_write
):
    sessions = []
    observed = []
    before = db_metrics.db_username_var.get()

    def session_factory():
        session = MagicMock()
        session.bind.dialect.name = "postgresql"
        sessions.append(session)
        if failure == "begin":
            session.begin.side_effect = RuntimeError("cannot begin")

        def install(statement, params=None):
            if params is not None:
                observed.append(dict(json.loads(params["settings"])))
            else:
                assert str(statement) == "SELECT tapdb_assert_runtime_role()"
                if failure == "role":
                    raise RuntimeError("unauthorized principal")

        session.execute.side_effect = install
        return session

    bundle = {
        "cfg": target,
        "schema_name": target["schema_name"],
        "engine": MagicMock(),
        "SessionFactory": session_factory,
    }
    if surface == "admin":
        pool = db_pool.AdminDBConnection(
            db_pool.EngineBundle(env_name="target", **bundle)
        )
    elif surface == "web":
        pool = runtime.RuntimeDBConnection(
            runtime.RuntimeBundle(
                config_path=target["config_path"], target_name="target", **bundle
            )
        )
    else:
        monkeypatch.setattr(
            connection, "create_engine", lambda *a, **kw: bundle["engine"]
        )
        monkeypatch.setattr(connection, "install_engine_profile", Mock())
        monkeypatch.setattr(connection, "sessionmaker", lambda **kw: session_factory)
        pool = connection.TAPDBConnection(
            db_user=target["user"],
            db_url="postgresql://offline.invalid/catalog",
            engine_type="local",
            app_username="initial",
            domain_code=target["domain_code"],
            owner_repo_name=target["owner_repo_name"],
            issuance_profile=target["issuance_profile"],
            config_identity=target["config_path"],
            schema_name=target["schema_name"],
            tenant_id=target["tenant_id"],
        )
    for index in range(2):
        actor = f"operator-{index}"
        pool.app_username = actor
        pool.attribution = replace(
            attributed_write, actor_subject=actor, request_id=f"read-{index}"
        )
        options = (
            {"isolation_level": "REPEATABLE READ", "read_only": True}
            if surface == "web"
            else {}
        )
        if failure:
            with pytest.raises(
                RuntimeError, match="cannot begin|unauthorized principal"
            ):
                with pool.session_scope(**options):
                    pytest.fail("An unauthorized transaction cannot reach the caller")
        else:
            with pool.session_scope(**options):
                if surface == "admin":
                    assert db_metrics.db_username_var.get() == actor
        active = sessions[-1]
        active.close.assert_called_once_with()
        assert db_metrics.db_username_var.get() == before
        if failure == "begin":
            active.execute.assert_not_called()
            continue
        assert active.execute.call_count == 2
        assert observed[-1]["session.current_username"] == actor
        assert observed[-1]["session.current_tenant_id"] == target["tenant_id"]
        assert (
            json.loads(observed[-1]["session.tapdb_attribution"])["request_id"]
            == f"read-{index}"
        )
        active.begin.return_value.rollback.assert_called_once_with()
        active.begin.return_value.commit.assert_not_called()
        if surface == "web":
            active.connection.assert_called_once_with(
                execution_options={
                    "isolation_level": "REPEATABLE READ",
                    "postgresql_readonly": True,
                }
            )


@pytest.mark.parametrize("surface", ["admin", "web"])
@pytest.mark.parametrize(
    "certificate", [None, "relative.pem", " invalid ", "/missing/ca.pem"]
)
def test_aurora_pool_requires_configured_tls_ca_before_engine_creation(
    surface, target, certificate, monkeypatch
):
    module = db_pool if surface == "admin" else runtime
    create = Mock()
    monkeypatch.setattr(module, "create_engine", create)
    cfg = {
        **target,
        "engine_type": "aurora",
        "region": "us-west-2",
        "iam_auth": True,
        "sslrootcert": certificate,
    }
    with pytest.raises(ValueError, match="sslrootcert"):
        if surface == "admin":
            module._build_engine_for_cfg(cfg, env_name="target")
        else:
            module._build_engine_for_cfg(cfg, config_path=target["config_path"])
    create.assert_not_called()
