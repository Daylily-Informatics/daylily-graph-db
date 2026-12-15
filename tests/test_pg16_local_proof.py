"""Exercise the owner-private transport without using an external database."""

import json
import socket
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from daylily_tapdb.backup import local_proof, verify
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.cli import backup


@pytest.fixture
def original(tmp_path):
    directory = tmp_path.resolve() / "relay"
    directory.mkdir(mode=0o700)
    cfg = {
        "engine_type": "local",
        "host": "localhost",
        "port": "5432",
        "database": "simulation",
        "schema_name": "records",
        "domain_code": "Z",
        "owner_repo_name": "fixture",
        "config_path": str(directory / "source.yaml"),
        "operator_user": "owner",
        "operator_password": "private fixture",
    }
    return verify.RelocationSource(
        cfg,
        dict(cfg, database="postgres", config_path=str(directory / "control.yaml")),
        local_socket_dir=directory,
    )


def test_local_source_option_is_part_of_reviewed_plan(original, monkeypatch):
    by_path = {
        Path(data["config_path"]): data for data in (original.config, original.control)
    }
    monkeypatch.setattr(backup, "_read_control_config", by_path.__getitem__)
    source, control = by_path
    result = backup._read_relocation(
        source, control, None, local_socket_dir=original.local_socket_dir
    )
    assert result == original
    direct = replace(original, local_socket_dir=None)
    assert "local_socket_dir" not in direct.binding()
    assert "private fixture" not in json.dumps(result.binding())

    def fingerprint(relocation):
        return verify.compute_plan_fingerprint(
            manifest=SimpleNamespace(checksum=lambda: "fixture", backup_id="backup"),
            target_label="new writer",
            mode="isolated",
            target_database="new_database",
            target_schema="records",
            tables=[],
            recovery_evidence={"relocation": relocation.binding()},
        )

    assert fingerprint(direct) != fingerprint(result)
    assert fingerprint(
        replace(result, local_socket_dir=source.parent / "other")
    ) != fingerprint(result)


def test_option_does_not_replace_source_authority(original):
    with pytest.raises(ValueError, match="both"):
        backup._read_relocation(
            None, None, None, local_socket_dir=original.local_socket_dir
        )
    family = {"family_id": "fixture"}
    contract = {"recovery_family": family, "sha256": "final"}
    supplied = dict(
        cfg={"engine_type": "aurora", "host": "target.invalid"},
        manifest=SimpleNamespace(
            postgres={"server_version_num": 160016}, source_contract=contract
        ),
        relocation=original,
        provider_contract={
            "engine_version": "18.6",
            "writer_endpoint": "target.invalid",
            "cluster_resource_id": "writer",
        },
        recovery_source={
            "source_contract": contract,
            "recovery_family": family,
            "purpose": "fenced_source_recovery",
        },
        quarantine_receipt={"phase": "quarantined", "recovery_family": family},
    )
    verify._require_pg16_relocation(**supplied)
    for change in (
        {"quarantine_receipt": None},
        {"manifest": SimpleNamespace(postgres={"server_version_num": 160013})},
        {"relocation": replace(original, observer_config=original.local_socket_dir)},
        {
            "relocation": replace(
                original, provider_contract={"engine_version": "16.13"}
            )
        },
    ):
        with pytest.raises(BackupVerificationError):
            verify._require_pg16_relocation(**{**supplied, **change})


@pytest.mark.parametrize(
    "fields",
    [
        {"engine_type": "aurora"},
        {"engine_type": "compose"},
        {"host": "other.invalid"},
        {"hostaddr": "127.0.0.1"},
        {"unix_socket_dir": "/tmp"},
        {"port": 5000},
        {"server_port": 5555},
    ],
)
def test_private_socket_never_redirects_other_endpoints(original, fields):
    for index in (0, 1):
        pair = [original.config, original.control]
        pair[index] = dict(pair[index], **fields)
        with pytest.raises(BackupVerificationError, match="local TCP"):
            local_proof.validate_source(original.local_socket_dir, *pair)


def test_rejects_nonprivate_aliases_and_regular_files(original):
    directory = original.local_socket_dir
    alias = directory.parent / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    for path in (alias, Path("relative"), directory.parent / "one,two"):
        with pytest.raises(BackupVerificationError, match="canonical"):
            local_proof.validate_source(path, original.config, original.control)
    directory.chmod(0o750)
    with pytest.raises(BackupVerificationError, match="0700"):
        local_proof.validate_source(directory, original.config, original.control)
    directory.chmod(0o700)
    (directory / ".s.PGSQL.5432").touch(mode=0o600)
    with pytest.raises(BackupVerificationError, match="0600"):
        with local_proof.proof_session(
            original.config, isolation_level="REPEATABLE READ", socket_dir=directory
        ):
            pytest.fail("A regular file must never open a database session")


def test_only_local_control_and_source_use_verified_readonly_sessions(
    original, monkeypatch
):
    principal = local_proof.runtime_principal
    callbacks = {}
    sessions = []

    def engine(cfg, target, isolation):
        assert cfg == target
        assert isolation == "REPEATABLE READ"
        return cfg["database"]

    def register(engine, event):
        assert event == "do_connect"
        return lambda handler: callbacks.setdefault(engine, handler)

    @contextmanager
    def verified(engine, target, *, read_only):
        assert read_only
        params = {"host": "localhost", "port": 5432, "dbname": engine}
        callbacks[engine](None, None, [], params)
        assert params == {"host": str(directory), "port": 5432, "dbname": engine}
        assert target["host"] == "localhost"
        sessions.append(engine)
        yield engine

    monkeypatch.setattr(principal, "_target", dict)
    monkeypatch.setattr(principal, "_operator_engine", engine)
    monkeypatch.setattr(principal, "_verified_session", verified)
    monkeypatch.setattr(local_proof.event, "listens_for", register)
    with (
        TemporaryDirectory(dir="/tmp") as private,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as relay,
    ):
        directory = Path(private).resolve()
        socket_path = directory / ".s.PGSQL.5432"
        relay.bind(str(socket_path))
        socket_path.chmod(0o600)
        for config in (original.control, original.config):
            with local_proof.proof_session(
                config, isolation_level="REPEATABLE READ", socket_dir=directory
            ) as selected:
                assert selected == config["database"]
    assert sessions == ["postgres", "simulation"]
