"""Offline behavior coverage for the private Aurora command paths."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import typer
import yaml

import daylily_tapdb.aurora.stack_manager as stack_manager_mod
import daylily_tapdb.cli.aurora as aurora

STACK_ID = "arn:aws:cloudformation:us-east-1:123456789012:stack/Dayhoff-unit/abc-123"


def _new_target() -> dict:
    return {
        "engine_type": "aurora",
        "region": "us-east-1",
        "aws_profile": "test",
        "stack_name": "Dayhoff-unit",
        "cluster_identifier": "dayhoff-unit",
        "domain_code": "Z",
        "database": "unit_db",
        "schema_name": "unit_schema",
        "user": "unit_user",
        "operator": {"user": "unit_operator", "iam_auth": False},
        "iam_auth": "false",
        "ui_port": "8911",
        "ssl": "verify-full",
        "sslrootcert": "/etc/tapdb/ca.pem",
    }


def _creation_inputs() -> dict:
    return {
        "stack_name": "Dayhoff-unit",
        "cloudformation_role_arn": None,
        "vpc_id": "vpc-abc",
        "subnet_ids": ["subnet-aaa", "subnet-bbb"],
        "runner_security_group_id": "sg-abc",
        "instance_class": "db.r6g.large",
        "engine_version": "18.6",
        "cost_center": "testing",
        "project": "tapdb-unit",
    }


@pytest.fixture()
def target_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "tapdb-target.yaml"
    path.write_text(yaml.safe_dump({"target": _new_target()}), encoding="utf-8")
    monkeypatch.setattr(
        aurora,
        "_configured_target",
        lambda _region: (path, yaml.safe_load(path.read_text(encoding="utf-8"))),
    )
    return path


@pytest.fixture()
def manager(monkeypatch: pytest.MonkeyPatch, target_file: Path) -> MagicMock:
    manager = MagicMock()
    manager.create_stack.return_value = {"stack_id": STACK_ID, "outputs": {}}
    monkeypatch.setattr(stack_manager_mod, "AuroraStackManager", lambda **_kw: manager)
    monkeypatch.setattr(aurora, "_ensure_boto3", lambda: object())
    return manager


def test_boto3_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(SystemExit):
        aurora._ensure_boto3()


def test_explicit_configuration_and_region(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aurora, "active_config_path", lambda: None)
    with pytest.raises(RuntimeError, match="--config"):
        aurora._configured_target(None)
    path = Path("/private/tapdb.yaml")
    root = {"target": _new_target()}
    monkeypatch.setattr(aurora, "active_config_path", lambda: path)
    monkeypatch.setattr(
        aurora.db_config, "_resolve_common_config", lambda: (None, root, path)
    )
    monkeypatch.setattr(
        aurora.db_config, "_validate_target_meta_for_context", lambda *_args: None
    )
    monkeypatch.setattr(aurora.db_config, "_read_safety", lambda *_args: None)
    with pytest.raises(RuntimeError, match="region"):
        aurora._configured_target("us-west-2")
    for key in ("region", "aws_profile", "cluster_identifier", "engine_type"):
        root["target"] = _new_target()
        del root["target"][key]
        with pytest.raises(RuntimeError):
            aurora._configured_target(None)


@pytest.mark.parametrize(
    "override",
    [
        {"operator": {}},
        {"operator": {"user": "owner", "iam_auth": True}},
        {"operator": {"user": "owner", "iam_auth": False, "secret_arn": "existing"}},
        {"operator": {"user": "unit_user", "iam_auth": False}},
        {"host": "existing.example.test"},
        {"hostaddr": "192.0.2.1"},
        {"stack_name": "Different"},
        {"password": "existing"},
        {"secret_arn": "existing"},
        {"ssl": "require"},
        {"sslrootcert": "relative.pem"},
        {"database": ""},
        {"iam_auth": "unknown"},
    ],
)
def test_create_rejects_incompatible_or_bound_target(override: dict) -> None:
    with pytest.raises(ValueError):
        aurora._creation_config(
            {**_new_target(), **override},
            **_creation_inputs(),
            deletion_protection=True,
        )


@pytest.mark.parametrize("background", [False, True])
def test_create_failure_stops_without_reuse(
    manager: MagicMock, target_file: Path, background: bool
) -> None:
    manager.initiate_create_stack.side_effect = RuntimeError("create failed")
    manager.create_stack.side_effect = RuntimeError("create failed")
    with pytest.raises(SystemExit):
        aurora.aurora_create(
            region="us-east-1",
            **_creation_inputs(),
            background=background,
            no_deletion_protection=False,
        )
    assert yaml.safe_load(target_file.read_text())["target"] == _new_target()
    manager.get_stack_status.assert_not_called()
    manager.update_stack.assert_not_called()


def test_missing_runtime_secret_preserves_config(manager: MagicMock, target_file: Path):
    manager.create_stack.return_value["outputs"] = {
        "ClusterEndpoint": "unit.example.test",
        "ClusterPort": "5432",
        "SecretArn": "operator",
    }
    with pytest.raises(SystemExit):
        aurora.aurora_create(
            region="us-east-1",
            **_creation_inputs(),
            background=False,
            no_deletion_protection=False,
        )
    assert yaml.safe_load(target_file.read_text())["target"] == _new_target()


def test_resume_an_interrupted_local_bind(
    manager: MagicMock, target_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = {
        "ClusterEndpoint": "unit.example.test",
        "ClusterPort": "5432",
        "SecretArn": "operator",
        "RuntimeSecretArn": "runtime",
    }
    manager.create_stack.return_value["outputs"] = outputs
    manager.created_stack.return_value = ("Dayhoff-unit", outputs)

    def fail_write(*_args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_write)
        with pytest.raises(SystemExit):
            aurora.aurora_create(
                region="us-east-1",
                **_creation_inputs(),
                background=False,
                no_deletion_protection=False,
            )
    assert yaml.safe_load(target_file.read_text())["target"] == _new_target()
    aurora.aurora_bind_created(stack_id=STACK_ID)
    target = yaml.safe_load(target_file.read_text())["target"]
    assert target["operator"]["secret_arn"] == "operator"
    assert target["secret_arn"] == "runtime"
    assert target["host"] == "unit.example.test"
    manager.create_stack.assert_called_once()
    manager.created_stack.assert_called_once_with(
        STACK_ID, identity=aurora._new_target_identity(_new_target())
    )
    manager.update_stack.assert_not_called()
    with pytest.raises(SystemExit):
        aurora.aurora_bind_created(stack_id=STACK_ID)


def test_delete_confirmation_rds_and_manager_branches(
    manager: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3
    import rich.prompt

    session = MagicMock()
    monkeypatch.setattr(boto3, "Session", session)
    monkeypatch.setattr(rich.prompt.Confirm, "ask", lambda *_args, **_kwargs: False)
    with pytest.raises(typer.Exit) as exc:
        aurora.aurora_delete(region=None, retain_networking=True, force=False)
    assert exc.value.exit_code == 0
    session.assert_not_called()

    monkeypatch.setattr(rich.prompt.Confirm, "ask", lambda *_args, **_kwargs: True)
    rds = session.return_value.client.return_value
    rds.modify_db_cluster.side_effect = RuntimeError("protected")
    with pytest.raises(SystemExit):
        aurora.aurora_delete(region=None, retain_networking=False, force=False)
    manager.delete_stack.assert_not_called()
    rds.modify_db_cluster.side_effect = None
    manager.delete_stack.side_effect = RuntimeError("delete failed")
    with pytest.raises(SystemExit):
        aurora.aurora_delete(region=None, retain_networking=True, force=True)


@pytest.mark.parametrize(
    "status", ["CREATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "CREATE_FAILED"]
)
def test_status_human_colors_and_outputs(manager: MagicMock, status: str) -> None:
    manager.get_stack_status.return_value = {
        "status": status,
        "outputs": {"ClusterEndpoint": "db"},
    }
    aurora.aurora_status(region=None, as_json=False)


def test_status_and_connect_errors(manager: MagicMock, target_file: Path) -> None:
    manager.get_stack_status.side_effect = RuntimeError("status failed")
    with pytest.raises(SystemExit):
        aurora.aurora_status(region=None, as_json=False)
    with pytest.raises(SystemExit):
        aurora.aurora_connect(region=None, user="u", database="db", export=False)

    manager.get_stack_status.side_effect = None
    manager.get_stack_status.return_value = {"status": "CREATE_COMPLETE", "outputs": {}}
    with pytest.raises(SystemExit):
        aurora.aurora_connect(region=None, user="u", database="db", export=False)
    target_file.write_text(
        yaml.safe_dump({"target": {**_new_target(), "database": ""}})
    )
    with pytest.raises(SystemExit):
        aurora.aurora_connect(region=None, user="u", database=None, export=False)


def test_connect_human_and_list_variants(
    manager: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.get_stack_status.return_value = {
        "status": "CREATE_COMPLETE",
        "outputs": {"ClusterEndpoint": "db.example", "ClusterPort": "6432"},
    }
    aurora.aurora_connect(region=None, user="u", database="db", export=False)
    rendered: list[object] = []
    monkeypatch.setattr(aurora, "print_renderable", rendered.append)
    manager.detect_existing_resources.return_value = {
        "ok": {
            "status": "CREATE_COMPLETE",
            "outputs": {"ClusterEndpoint": "db"},
            "tags": {"tapdb-cost-center": "c"},
        },
        "roll": {"status": "UPDATE_ROLLBACK_COMPLETE"},
        "bad": {"status": "CREATE_FAILED"},
    }
    aurora.aurora_list(region="us-east-1", aws_profile="test", as_json=False)
    assert len(rendered) == 1
    manager.detect_existing_resources.return_value = {}
    aurora.aurora_list(region="us-east-1", aws_profile="test", as_json=False)
    manager.detect_existing_resources.side_effect = RuntimeError("list failed")
    with pytest.raises(SystemExit):
        aurora.aurora_list(region="us-east-1", aws_profile="test", as_json=False)
