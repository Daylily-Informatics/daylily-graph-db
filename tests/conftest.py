"""Pytest configuration for daylily-tapdb tests."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import pytest
import yaml

# ---------------------------------------------------------------------------
# Global domain/owner defaults — every test session uses Z / daylily-tapdb
# ---------------------------------------------------------------------------
os.environ.setdefault("MERIDIAN_DOMAIN_CODE", "Z")
os.environ.setdefault("TAPDB_OWNER_REPO", "daylily-tapdb")

# ---------------------------------------------------------------------------
# Port used by the ephemeral PostgreSQL test instance
# ---------------------------------------------------------------------------
TAPDB_TEST_PG_PORT = 15438


def pytest_addoption(parser):
    group = parser.getgroup("tapdb")
    group.addoption(
        "--tapdb-config",
        action="store",
        default="",
        help="Explicit TapDB config path for integration tests.",
    )
    group.addoption(
        "--tapdb-env",
        action="store",
        default="",
        help="Deprecated; TapDB tests now use the explicit config target.",
    )
    group.addoption(
        "--tapdb-test-pg-port",
        action="store",
        type=int,
        default=TAPDB_TEST_PG_PORT,
        help="Explicit local ephemeral PostgreSQL port for an isolated test process.",
    )


def resolve_tapdb_test_dsn(pytestconfig) -> str:
    config_path = str(pytestconfig.getoption("--tapdb-config") or "").strip()
    if not config_path:
        pytest.skip("Set --tapdb-config to run Postgres integration tests")

    from daylily_tapdb.cli.db_config import get_db_config

    cfg = get_db_config(config_path=config_path)
    user = str(cfg.get("user") or "postgres")
    password = str(cfg.get("password") or "")
    host = str(cfg.get("host") or "localhost")
    port = str(cfg.get("port") or "5432")
    database = str(cfg.get("database") or "")
    return (
        "postgresql://"
        f"{quote(user, safe='')}:{quote(password, safe='')}@"
        f"{host}:{port}/{quote(database, safe='')}"
    )


@pytest.fixture
def euid_config():
    """Provide a fresh EUIDConfig for testing."""
    from daylily_tapdb.euid import EUIDConfig

    return EUIDConfig()


# ---------------------------------------------------------------------------
# Ephemeral PostgreSQL fixture (session-scoped)
# ---------------------------------------------------------------------------


def _wait_for_pg(port: int, timeout: float = 15.0) -> bool:
    """Block until pg_isready succeeds or *timeout* seconds elapse."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = subprocess.run(
                ["pg_isready", "-h", "localhost", "-p", str(port)],
                capture_output=True,
                timeout=3,
            )
            if r.returncode == 0:
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.3)
    return False


@pytest.fixture
def versioned_issuance_config(tmp_path):
    """A private, offline holder export with no production grants or minted labels."""
    profile = {
        "version": 2,
        "mode": "canonical",
        "site": "LAB",
        "spec_version": "2.0.0",
        "registry_revision": "approved-revision",
        "role_prefixes": {
            "generic": "GX",
            "template": "TX",
            "lineage": "LX",
            "instances": {
                "specimen": "SP",
                "specimen/sample": "SA",
                "specimen/sample/tube": {
                    "property": "kind",
                    "values": {"frozen": "FR"},
                },
            },
        },
    }
    domains = tmp_path / "policy.json"
    domains.write_text(json.dumps({"domains": {"LAB": {"status": "assigned"}}}))
    ownership = tmp_path / "assigned.json"
    ownership.write_text(
        json.dumps(
            {
                "version": "1",
                "ownership": {
                    "LAB": {
                        app: {"issuer_app_code": "lab-owner"}
                        for app in ("GX", "TX", "LX", "SP", "SA", "FR")
                    }
                },
            }
        )
    )
    return {
        "issuance_profile": profile,
        "owner_repo_name": "lab-owner",
        "domain_code": "Z",
        "domain_registry_path": str(domains),
        "prefix_ownership_registry_path": str(ownership),
        "governance_authorization": {"deployment_environment": "development"},
        "schema_name": "offline",
    }


@pytest.fixture
def current_reference_targets(
    pg_instance, versioned_issuance_config, tmp_path, request, attributed_write
):
    """Use real target EUIDs from a second issuer, independent of the source profile."""
    from tests.test_runtime_principal_pg import (
        isolated_principal_database,
        provision_governed_tenant,
    )

    root = tmp_path / "target-service"
    root.mkdir()
    with isolated_principal_database(pg_instance, root, request) as remote:
        _, _, templates = provision_governed_tenant(
            remote, versioned_issuance_config, root
        )
        yield templates["2.0"].euid, templates["3.0"].euid


@pytest.fixture
def attributed_write(request):
    """Explicit service identity for cases that write audited fixture rows."""
    from daylily_tapdb.security_context import (
        Attribution,
        reset_invocation_attribution,
        set_invocation_attribution,
    )

    actor = Attribution(
        actor_kind="service",
        actor_issuer="pytest",
        actor_subject=request.module.__name__,
        service_identity="tapdb-tests",
        request_id=uuid4().hex,
        operation_id=request.node.name,
    )
    token = set_invocation_attribution(actor)
    try:
        yield actor
    finally:
        reset_invocation_attribution(token)


@pytest.fixture(scope="session")
def pg_instance(tmp_path_factory, pytestconfig):
    yield from _postgres_cluster(
        tmp_path_factory, pytestconfig.getoption("--tapdb-test-pg-port")
    )


@pytest.fixture(scope="session")
def observer_cluster(tmp_path_factory):
    """The observer must have no memberships, including in unrelated databases.

    Installing an audit writer grants the operator a cluster-wide role. Separate
    databases on pg_instance therefore cannot isolate this security contract.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    yield from _postgres_cluster(tmp_path_factory, port)


def _postgres_cluster(tmp_path_factory, port):
    """Start a new isolated PostgreSQL cluster on the explicitly selected port.

    Yields a dict:
        port       – int
        data_dir   – Path
        config_path – Path  (valid tapdb config YAML)
        user       – str
        database   – str
        dsn        – str  (SQLAlchemy URL)

    Cleanup: pg_ctl stop + rm data dir.
    """
    from daylily_tapdb.postgres_versions import POSTGRES_VERSION

    pg_ctl = shutil.which("pg_ctl")
    initdb_bin = shutil.which("initdb")
    createdb_bin = shutil.which("createdb")
    psql_bin = shutil.which("psql")
    if not all([pg_ctl, initdb_bin, createdb_bin, psql_bin]):
        pytest.skip("PostgreSQL binaries (pg_ctl, initdb, createdb, psql) not on PATH")

    if not 1024 <= port <= 65535:
        raise ValueError("--tapdb-test-pg-port must be between 1024 and 65535")
    operator_user = "tapdb_operator"
    base = tmp_path_factory.mktemp("tapdb_pg")
    data_dir = base / "data"
    # macOS limits Unix socket paths to 104 chars — use /tmp for short path
    socket_dir = Path(f"/tmp/tapdb_test_pg_{os.getpid()}_{port}")
    socket_dir.mkdir(exist_ok=True)
    log_file = base / "postgresql.log"

    # --- initdb ---
    subprocess.run(
        [
            initdb_bin,
            "-D",
            str(data_dir),
            "--no-locale",
            "-E",
            "UTF8",
            "-A",
            "trust",
            "-U",
            operator_user,
        ],
        check=True,
        capture_output=True,
    )

    # --- start ---
    options = (
        f"-p {port} "
        f"-k {socket_dir} "
        f"-c listen_addresses=localhost "
        f"-c unix_socket_directories='{socket_dir}' "
        f"-c logging_collector=off"
    )
    subprocess.run(
        [pg_ctl, "start", "-D", str(data_dir), "-l", str(log_file), "-o", options],
        check=True,
        capture_output=True,
    )

    if not _wait_for_pg(port):
        # dump the log for debugging
        print(log_file.read_text())
        raise RuntimeError(f"PostgreSQL did not start on port {port}")

    user = "tapdb_runtime"
    database = "tapdb_test_integ"

    # Historical relocation sources supply their own version explicitly.
    expected_version = (
        os.environ.get("TAPDB_TEST_EXPECTED_PG_VERSION") or POSTGRES_VERSION
    )
    version = subprocess.run(
        [
            psql_bin,
            "-h",
            "localhost",
            "-p",
            str(port),
            "-U",
            operator_user,
            "-d",
            "postgres",
            "-At",
            "-c",
            "SHOW server_version",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    version_matches = (
        version.split()[0] == expected_version
        if "." in expected_version
        else version.split()[0].split(".")[0] == expected_version
    )
    if not version_matches:
        subprocess.run(
            [pg_ctl, "stop", "-D", str(data_dir), "-m", "fast"],
            check=True,
            capture_output=True,
        )
        raise RuntimeError(
            f"Required PostgreSQL {expected_version}, fixture started {version}"
        )

    # --- create database ---
    subprocess.run(
        [
            createdb_bin,
            "-h",
            "localhost",
            "-p",
            str(port),
            "-U",
            operator_user,
            database,
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            psql_bin,
            "-h",
            "localhost",
            "-p",
            str(port),
            "-U",
            operator_user,
            "-d",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            (
                f'CREATE ROLE "{user}" LOGIN NOSUPERUSER NOBYPASSRLS '
                "NOCREATEDB NOCREATEROLE NOREPLICATION; "
                f'REVOKE CONNECT ON DATABASE "{database}" FROM PUBLIC; '
                f'GRANT CONNECT ON DATABASE "{database}" TO "{user}";'
            ),
        ],
        check=True,
        capture_output=True,
    )

    # --- write tapdb config ---
    cfg_dir = base / ".config" / "tapdb" / "testclient" / "testdb"
    cfg_dir.mkdir(parents=True)
    cfg_path = cfg_dir / "tapdb-config.yaml"
    domain_registry_path = base / "domain_code_registry.json"
    prefix_registry_path = base / "prefix_ownership_registry.json"
    domain_registry_path.write_text(
        json.dumps(
            {
                "version": "0.4.0",
                "domains": {"Z": {"name": "test-localhost"}},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    prefix_registry_path.write_text(
        json.dumps(
            {
                "version": "0.4.0",
                "ownership": {
                    "Z": {
                        "TPX": {"issuer_app_code": "daylily-tapdb"},
                        "EDG": {"issuer_app_code": "daylily-tapdb"},
                        "ADT": {"issuer_app_code": "daylily-tapdb"},
                        "SYS": {"issuer_app_code": "daylily-tapdb"},
                        "MSG": {"issuer_app_code": "daylily-tapdb"},
                        "XRF": {"issuer_app_code": "daylily-tapdb"},
                        # Required by the bundled core templates, so that
                        # `db data seed` can actually run against this fixture.
                        "GSE": {"issuer_app_code": "daylily-tapdb"},
                        "GVR": {"issuer_app_code": "daylily-tapdb"},
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    cfg_data = {
        "meta": {
            "config_version": 4,
            "issuance_profile": {"version": 1, "mode": "canonical"},
            "client_id": "testclient",
            "database_name": "testdb",
            "owner_repo_name": "daylily-tapdb",
            "domain_registry_path": str(domain_registry_path),
            "prefix_ownership_registry_path": str(prefix_registry_path),
        },
        "target": {
            "engine_type": "local",
            "host": "localhost",
            "port": port,
            "ui_port": 18911,
            "domain_code": "Z",
            "user": user,
            "password": "",
            "tenant_id": "",
            "allow_global_claims": True,
            "operator": {
                "user": operator_user,
                "password": "",
                "secret_arn": "",
                "iam_auth": False,
            },
            "database": database,
            "schema_name": "tapdb_testdb",
            "unix_socket_dir": str(socket_dir),
        },
        "safety": {
            "safety_tier": "local",
            "destructive_operations": "confirm_required",
        },
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    os.chmod(cfg_path, 0o600)

    # Construct a postgres_dir layout that matches what pg.py expects
    pg_runtime = cfg_dir / "runtime" / "postgres"
    pg_runtime.mkdir(parents=True, exist_ok=True)
    # Symlink data and run dirs so CLI pg commands find them
    (pg_runtime / "data").symlink_to(data_dir)
    run_link = pg_runtime / "socket"
    run_link.symlink_to(socket_dir)

    dsn = f"postgresql://{user}:@localhost:{port}/{database}"
    operator_dsn = f"postgresql://{operator_user}:@localhost:{port}/{database}"

    yield {
        "port": port,
        "data_dir": data_dir,
        "socket_dir": socket_dir,
        "config_path": cfg_path,
        "config_dir": cfg_dir,
        "user": user,
        "database": database,
        "schema_name": "tapdb_testdb",
        "dsn": dsn,
        "operator_user": operator_user,
        "operator_dsn": operator_dsn,
        "base": base,
    }

    # --- teardown ---
    subprocess.run(
        [pg_ctl, "stop", "-D", str(data_dir), "-m", "immediate"],
        capture_output=True,
    )
    # Clean up short-path socket dir
    shutil.rmtree(socket_dir, ignore_errors=True)
