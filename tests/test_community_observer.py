"""Offline control-only observer checks with PostgreSQL-shaped catalog rows."""

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest

from daylily_tapdb import community_observer as observer
from daylily_tapdb import runtime_principal
from daylily_tapdb import sequence_fence as fence
from daylily_tapdb.cli import db_config
from daylily_tapdb.sequences import SequenceProtectionError
from tests.test_sequence_protection_fence import Result, role


@pytest.fixture
def cluster(monkeypatch, tmp_path):
    pin = {
        "schema_version": observer.VERSION,
        "system_identifier": "8500732606442317551",
        "server_version_num": 160013,
        "host": "database",
        "port": 5432,
        "database": "app",
        "database_oid": 100,
        "control_database": "control",
        "owner": "app_owner",
        "owner_oid": 21,
        "observer": "admin",
        "observer_oid": 10,
    }
    target = dict(engine_type="compose", host="database", port=5432, database="app")
    control = dict(target, database="control", operator_user="app_owner")
    config = dict(control, operator_user="admin")
    path = tmp_path / "observer.yaml"
    started = datetime(2026, 12, 14, 10, 30)
    fixture = SimpleNamespace(
        pin=pin,
        target=target,
        control=control,
        config=config,
        roles=[role("app_owner", 21), role("admin", 10, superuser=True)],
        memberships=[],
        logins=["app_owner", "admin"],
        transactions=[],
        activity=[
            dict(
                pid=22,
                backend_start=started,
                backend_type="client backend",
                usename="app_owner",
            )
        ],
        observed=dict(
            pin,
            effective="admin",
            address="192.0.2.1",
            client_user="app_owner",
            started=started,
        ),
    )

    def connection(pid, database):
        session = SimpleNamespace(
            engine=SimpleNamespace(url=SimpleNamespace(host="database", port=5432)),
            backend=dict(pid=pid, backend_start=started),
            identity=(database, "app_owner", "app_owner", "192.0.2.1", 5432),
        )

        @contextmanager
        def begin():
            assert session is fixture.admin
            statements = []
            fixture.transactions.append(statements)
            yield
            assert statements[:1] == [
                "SET LOCAL search_path = pg_catalog",
            ]

        def execute(sql, params=None):
            query = str(sql).strip()
            if session is fixture.admin:
                fixture.transactions[-1].append(query)
                if query.startswith("SET "):
                    return Result(None)
            if "WHERE pid=pg_backend_pid()" in query:
                return Result(session.backend)
            if "current_database(),session_user" in query:
                return Result(session.identity)
            if "has_database_privilege" in query:
                return Result(fixture.logins)
            if "pg_read_all_stats" in query:
                return Result(session is fixture.admin)
            assert session is fixture.admin
            if "pg_catalog.pg_settings" in query:
                return Result(fixture.preloads)
            if "pg_control_system()" in query:
                assert params["db"] == "app"
                db = {22: "app", 23: "control"}[params["pid"]]
                return Result(dict(fixture.observed, client_db=db))
            if "pg_stat_clear_snapshot" in query:
                return Result(None)
            if "pg_stat_activity" in query:
                assert params == {"oid": 100}
                return Result(fixture.activity)
            if "pg_prepared_xacts" in query or "pg_subscription" in query:
                return Result(0)
            raise AssertionError(query)

        session.begin = begin
        session.execute = execute
        return session

    fixture.owner = connection(22, "app")
    fixture.gate = connection(23, "control")
    fixture.admin = connection(24, "control")

    @contextmanager
    def operator_session(cfg, *, isolation_level, read_only):
        assert cfg == config
        assert read_only is True
        assert isolation_level == "READ COMMITTED"
        yield fixture.admin

    def get_config(*, config_path):
        assert config_path == path
        return config

    monkeypatch.setattr(db_config, "get_db_config", get_config)
    monkeypatch.setattr(runtime_principal, "operator_session", operator_session)
    monkeypatch.setattr(
        fence, "role_catalog", lambda conn: (fixture.roles, fixture.memberships)
    )

    def open_observer():
        return observer.community_observer(path, control, pin)

    fixture.open = open_observer
    return fixture


def evidence(cluster, session):
    return fence.provider_evidence(
        session,
        target=cluster.target,
        operator_role="app_owner",
        provider_contract=cluster.pin,
    )


def test_observer_proves_both_owner_sessions_and_preserves_acl_authority(cluster):
    state = {
        "operator_role": "app_owner",
        "owner_role": "app_owner",
        "owner_oid": 21,
        "database_oid": 100,
    }
    with cluster.open():
        provider = evidence(cluster, cluster.gate)
        assert provider == evidence(cluster, cluster.owner)
        assert provider["provider_role"] == cluster.roles[1]
        assert provider["operator_role"] == "app_owner"
        assert provider["provider_contract"] == cluster.pin
        fence._restorable_acl({"entries": []}, state)
        with pytest.raises(
            SequenceProtectionError, match="authenticated database owner"
        ):
            fence._restorable_acl({"entries": []}, dict(state, operator_role="admin"))
        fence.exclusive_acl(cluster.gate, state=state, provider=provider)
        cluster.logins.append("unrelated")
        with pytest.raises(SequenceProtectionError, match="CONNECT"):
            fence.exclusive_acl(cluster.gate, state=state, provider=provider)
    assert len(cluster.transactions) == 3


@pytest.mark.parametrize("field", ["operator_user", "database", "engine_type", "host"])
def test_observer_must_use_declared_control_database_and_identity(cluster, field):
    cluster.config[field] = "unexpected" if field != "database" else "app"
    with pytest.raises(SequenceProtectionError, match="pinned control database"):
        with cluster.open():
            pytest.fail("A mismatched observer configuration was admitted")
    assert not cluster.transactions


def test_no_implicit_community_exception_or_leaked_observer(cluster):
    with cluster.open():
        evidence(cluster, cluster.owner)
    with pytest.raises(SequenceProtectionError, match="exact live"):
        evidence(cluster, cluster.owner)
    with pytest.raises(SequenceProtectionError, match="unknown privileged"):
        fence.provider_evidence(
            cluster.owner,
            target=cluster.target,
            operator_role="app_owner",
            provider_contract=None,
        )
    with pytest.raises(SequenceProtectionError, match="pg_read_all_stats"):
        fence.census(cluster.owner, database="app", database_oid=100)


@pytest.mark.parametrize(
    ("field", "wrong"),
    [
        ("system_identifier", "8500732606442317552"),
        ("server_version_num", 160012),
        ("owner_oid", 31),
        ("database_oid", 101),
        ("observer_oid", 11),
    ],
)
def test_wrong_pinned_observer_or_cluster_refused(cluster, field, wrong):
    cluster.pin[field] = wrong
    with pytest.raises(SequenceProtectionError), cluster.open():
        evidence(cluster, cluster.owner)


@pytest.mark.parametrize("problem", ["extra_admin", "membership", "owner", "backend"])
def test_observer_rejects_privilege_and_session_changes(cluster, problem):
    with cluster.open():
        evidence(cluster, cluster.owner)
        if problem == "extra_admin":
            cluster.roles.append(role("second_admin", 35, superuser=True))
        elif problem == "membership":
            cluster.memberships.append({"roleid": 10, "member": 35})
        elif problem == "owner":
            cluster.owner.identity = ("app", "admin", "app_owner", "192.0.2.1", 5432)
        else:
            cluster.admin.backend["pid"] = 36
        with pytest.raises(SequenceProtectionError):
            evidence(cluster, cluster.owner)


def test_observer_census_rechecks_target_and_rejects_competing_session(cluster):
    retained = fence.backend_identity(cluster.owner)
    with cluster.open():
        for caller in (cluster.gate, cluster.owner):
            fence.census(
                caller, database="app", database_oid=100, retained_backend=retained
            )
        with pytest.raises(SequenceProtectionError, match="different database"):
            fence.census(cluster.gate, database="app", database_oid=999)
        cluster.activity.append(dict(cluster.activity[0], pid=55, usename="admin"))
        with pytest.raises(SequenceProtectionError, match="Allocator sessions"):
            fence.census(
                cluster.gate,
                database="app",
                database_oid=100,
                retained_backend=retained,
            )


def test_replay_requires_original_community_observer(cluster):
    origin = {"provider_evidence": {"provider_contract": dict(cluster.pin)}}
    with cluster.open():
        observer.require_origin(origin)
        with pytest.raises(SequenceProtectionError, match="original fence receipt"):
            observer.require_origin({"provider_evidence": {"provider_contract": None}})
    with pytest.raises(SequenceProtectionError, match="original fence receipt"):
        observer.require_origin(origin)
    cluster.pin["observer_oid"] = 11
    with (
        cluster.open(),
        pytest.raises(SequenceProtectionError, match="original fence receipt"),
    ):
        observer.require_origin(origin)


@pytest.mark.parametrize("source", ["user", "database", "client", "session"])
def test_observer_specific_settings_cannot_mask_server_startup(cluster, source):
    cluster.preloads = [
        {"name": "shared_preload_libraries", "source": "default", "setting": ""},
        {"name": "session_preload_libraries", "source": source, "setting": ""},
    ]
    with cluster.open(), pytest.raises(SequenceProtectionError, match="unmodified"):
        fence.worker_baseline(
            cluster.gate, database_oid=100, operator_role="app_owner", aurora=False
        )


def test_observer_files_are_explicit_separate_and_compose_only(cluster, tmp_path):
    from daylily_tapdb.cli.sequences import _observer_scope, _validate_observer_options

    control = tmp_path / "owner.yaml"
    admin = tmp_path / "admin.yaml"
    with pytest.raises(ValueError, match="existing absolute"):
        _validate_observer_options(admin, control, None)
    admin.touch()
    control.hardlink_to(admin)
    with pytest.raises(ValueError, match="separate"):
        _validate_observer_options(admin, control, None)
    separate = tmp_path / "control.yaml"
    separate.touch()
    with pytest.raises(ValueError, match="provider-contract"):
        _validate_observer_options(admin, separate, None)
    with pytest.raises(ValueError, match="different control"):
        _observer_scope(admin, cluster.target, cluster.target, cluster.pin)
    with cluster.open():
        with pytest.raises(SequenceProtectionError, match="community owner"):
            fence.worker_baseline(
                cluster.gate, database_oid=100, operator_role="app_owner", aurora=True
            )
        with pytest.raises(SequenceProtectionError, match="Nested"):
            with observer.community_observer(None, cluster.control, None):
                pytest.fail("Nested observation must fail")
        with pytest.raises(SequenceProtectionError, match="exact live"):
            observer.provider(
                cluster.owner,
                dict(cluster.target, engine_type="local"),
                "app_owner",
                cluster.pin,
            )
