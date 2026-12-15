"""Prepare the isolated source with the separately installed 15.0.2.1.2 writer."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import yaml
from typer.testing import CliRunner

from daylily_tapdb.backup import service
from daylily_tapdb.cli import framework_app
from daylily_tapdb.cli.db_config import get_backup_settings, get_db_config
from daylily_tapdb.runtime_principal import (
    bind_runtime_principal,
    bootstrap_runtime_principal,
)
from daylily_tapdb.security_context import Attribution, set_invocation_attribution


def prepare(config: Path, root: Path) -> None:
    """Create a real, previously bound runtime that the new cluster will lack."""
    set_invocation_attribution(
        Attribution(
            actor_kind="service",
            actor_issuer="pytest",
            actor_subject="isolated relocation source",
            service_identity="tapdb-tests",
            request_id=str(uuid4()),
            operation_id=str(uuid4()),
        )
    )
    old = root / "origin"
    new = root / "replacement"
    for directory in (old, new):
        directory.mkdir(mode=0o700)
    raw = yaml.safe_load(config.read_bytes())
    assert raw["target"]["engine_type"] == "local"
    assert raw["target"]["host"] == "localhost"
    raw["backup"] = {
        "storage": {"uri": (root / "archives").as_uri()},
        "receipts_directory": str(old),
    }
    source = root / "source.yaml"
    control = root / "control.yaml"
    source.write_text(yaml.safe_dump(raw))
    raw["target"]["database"] = "postgres"
    control.write_text(yaml.safe_dump(raw))
    for path in (source, control):
        path.chmod(0o600)

    def invoke(*args):
        result = CliRunner().invoke(
            framework_app, ["--config", str(source), "db", *map(str, args)]
        )
        assert result.exit_code == 0, (result.output, result.exception)

    invoke("schema", "apply")
    cfg = get_db_config(config_path=source)
    former = dict(cfg, user="former_runtime", password="fixture")
    binding = root / "former.json"
    bootstrap_runtime_principal(former, apply=True)
    bind_runtime_principal(former, receipt_path=binding)
    bind_runtime_principal(former, receipt_path=binding, apply=True)

    family = root / "family.json"
    original = root / "original.json"
    capture = ["identity", "inventory", "--source-version", "15.0.2.1"]
    invoke(
        *capture,
        "--new-recovery-family-id",
        uuid4(),
        "--family-receipts-dir",
        old,
        "--family-receipts-dir",
        new,
        "--family-receipt",
        family,
        "--receipt",
        original,
    )
    common = ["--control-config", control, "--receipts-dir", old]

    def transition(action, *selection):
        plan = root / f"{action}.plan.json"
        receipt = root / f"{action}.json"
        command = ["sequences", action, *common, *selection]
        invoke(*command, "--receipt", plan)
        invoke(*command, "--apply", "--preflight-receipt", plan, "--receipt", receipt)
        return json.loads(receipt.read_bytes())

    closed = transition("handoff", "--source-contract", original)
    transition(
        "reconcile",
        "--recovery-family",
        family,
        "--fence-intent-receipt-id",
        closed["intent_receipt_id"],
    )
    final = root / "contract.json"
    invoke(*capture, "--recovery-family", family, "--receipt", final)
    result = service.create_backup(
        cfg,
        get_backup_settings(config_path=source),
        source_contract=json.loads(final.read_bytes()),
        recovery_family=json.loads(family.read_bytes()),
    )
    (root / "backup-id").write_text(result.backup_id)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
