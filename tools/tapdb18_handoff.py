"""Run with the outgoing 18.x installation, outside the TapDB 19 operator.

The outgoing operator must have frozen the complete family and selected the
last authorized member. Archived inputs are never edited or copied into v19.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from daylily_tapdb import __version__
from daylily_tapdb.backup.manifest import BackupManifest
from daylily_tapdb.backup.receipts import read_journal
from daylily_tapdb.backup.recovery import (
    _member_identity,
    inventory_floors,
    recovery_family_state,
    require_retained_definitions,
)
from daylily_tapdb.backup.service import inventory_target
from daylily_tapdb.backup.source_contract import validate_source_contract
from daylily_tapdb.backup.verify import STATUS_FAIL, _check_prefix_claimability
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.identity_inventory import validate_receipt, validate_target
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.migration_identity import write_json_receipt
from daylily_tapdb.sequences import sequence_definition


def absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("Use absolute paths")
    return path


def committed_positions(path: Path, member: dict, family: dict, entries: list) -> dict:
    """Export the owning native intent and outcome, never an inferred floor."""
    commit, = [r for r in entries if r.path == path]
    if (commit.operation != "sequence_advance" or commit.status != "committed"
            or commit.detail["phase"] != "committed"):
        raise ValueError("Select an original committed sequence advance")
    result = commit.detail["result"]
    validate_receipt(result, "tapdb-sequence-apply/v1")
    intent, = [r for r in entries if r.receipt_id == result["intent_receipt_id"]]
    plan = intent.detail["plan"]
    if (intent.operation != "sequence_advance" or intent.detail["phase"] != "intent"
            or intent.sequence >= commit.sequence or result["phase"] != "committed"
            or result["plan_sha256"] != plan["sha256"]
            or _member_identity(plan["inventory"]) != member
            or _member_identity(result["inventory"]) != member
            or any("recovery_family" in evidence and evidence["recovery_family"] != family
                   for evidence in (intent.detail, plan, commit.detail, result))):
        raise ValueError("Foreign or disconnected historical allocation result")
    for row in entries:
        if row.sequence <= commit.sequence:
            continue
        data = row.detail
        if (row.operation == "sequence_advance" and data["phase"] == "intent"
                and _member_identity(data["plan"]["inventory"]) == member):
            raise ValueError("A later allocator intent supersedes this handoff")
        if row.operation == "backup_restore" and data.get("continuation"):
            if data["continuation"]["sequence_commit_receipt_id"] != commit.receipt_id:
                raise ValueError("Restore continuation selected another allocator result")
    reservations = {
        (floor["name"], floor["value"]) for floor in intent.detail["floors"]
        if floor["source"] == "sequence_advance_intent" and floor in result["floors"]
    }
    return {
        "receipt": str(path), "intent_receipt_id": intent.receipt_id,
        "commit_receipt_id": commit.receipt_id, "plan_sha256": plan["sha256"],
        "result_sha256": result["sha256"], "inventory": result["inventory"],
        "advances": [a for a in plan["advances"] if (a["name"], a["next_value"]) in reservations],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("family", "config", "output"):
        parser.add_argument("--" + flag, type=absolute, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--inventory", type=absolute)
    source.add_argument("--renamed-member-receipt", type=absolute,
                        help="Original member's journal receipt for rename adoption only")
    source.add_argument("--bound-member-receipt", type=absolute,
                        help="Original member's journal receipt for registered-path adoption")
    parser.add_argument("--sequence-commit", type=absolute,
                        help="Committed native advance owning retained next values")
    parser.add_argument("--manifest", type=absolute)
    parser.add_argument("--source-contract", type=absolute)
    parser.add_argument("--authorization", required=True)
    args = parser.parse_args()
    if not __version__.startswith("18.") or not args.authorization.strip():
        parser.error("An authorized outgoing TapDB 18 operator is required")
    cfg = get_db_config(config_path=args.config)
    profile = profile_from_config(cfg)
    family = json.loads(args.family.read_bytes())
    archived = args.renamed_member_receipt or args.bound_member_receipt
    if args.sequence_commit and (not archived or args.sequence_commit.parent != archived.parent):
        parser.error("Select the advance from the archived member's original journal")
    if archived:
        permitted = {"canonical"} if args.renamed_member_receipt else {"canonical", "template_split"}
        if profile.version != 1 or profile.mode not in permitted:
            parser.error("Select the original v1 issuer for this member")
        if str(archived.parent) not in family["receipts_dirs"]:
            parser.error("Select a receipt in the original recovery family")
        journal = read_journal(archived.parent)
        if journal.unreadable:
            parser.error("Unreadable historical member journal")
        records = [row for row in journal.receipts if row.path == archived]
        if len(records) != 1:
            parser.error("Select the exact archived member receipt")
        inventory, = records[0].detail["inventories"]
    else:
        inventory = json.loads(args.inventory.read_bytes())
    member = _member_identity(inventory)
    if member["target"] != validate_target(inventory_target(cfg), cfg["schema_name"]):
        parser.error("Select the active member's exact operator configuration")
    history = {}
    if profile.version == 1 and profile.mode == "canonical":
        if not args.manifest or not args.source_contract:
            parser.error("Canonical v1 requires its original manifest and full source contract")
        manifest = BackupManifest.from_bytes(args.manifest.read_bytes())
        contract = json.loads(args.source_contract.read_bytes())
        snapshot = contract["sequence_inventory"]
        if (manifest.status != "complete"
                or manifest.source_contract["sha256"] != contract["sha256"]):
            parser.error("Historical role evidence must belong to this member and snapshot")
        if archived:
            validate_source_contract(contract)
            # A relocation's manifest describes the origin. Its retained
            # destination is evidenced independently in the same family.
            if (contract.get("recovery_family") != family
                    or manifest.source_contract.get("recovery_family") != family
                    or (_member_identity(snapshot) != family["origin"] and snapshot != inventory)):
                parser.error("Historical role evidence is outside this recovery family")
        elif _member_identity(snapshot) != member or snapshot != inventory:
            parser.error("Historical role evidence must belong to this member and snapshot")
        result = _check_prefix_claimability(
            cfg, manifest, relocation_config=cfg, source_contract=contract,
        )
        if result.status == STATUS_FAIL:
            parser.error(result.detail)
        history = {"backup_id": manifest.backup_id, "source_contract": contract["sha256"],
                   "retained_core": result.data.get("retained_core", {})}
    elif args.manifest or args.source_contract:
        parser.error("Historical core resolution is only for canonical v1")
    state = recovery_family_state(family)
    if member not in state["members"]:
        parser.error("The outgoing writer is not a member of this recovery family")
    positions = dict(state["journal_heads"])
    if archived:
        if inventory not in state["inventories"]:
            parser.error("The original inventory is absent from the validated journals")
        positions["archived_member"] = {
            "receipt": str(archived), "inventory_sha256": inventory["sha256"],
            "family_sha256": state["family_sha256"], "origin": family["origin"],
        }
        if args.sequence_commit:
            positions["committed_allocator"] = committed_positions(
                args.sequence_commit, member, family, journal.receipts,
            )
    require_retained_definitions(inventory, state["inventories"])
    limits = {}
    for item in state["floors"] + inventory_floors(inventory, source="outgoing"):
        name = item["name"]
        if name not in limits or limits[name]["value"] < item["value"]:
            limits[name] = item
    export_format = "tapdb-recovery-handoff/19"
    if args.renamed_member_receipt:
        export_format = "tapdb-rename-history/v1"
    if args.bound_member_receipt:
        export_format = "tapdb-bound-history/v1"
    write_json_receipt(args.output, {
        "format": export_format,
        "family_id": family["family_id"],
        "member": member, "members": state["members"], "positions": positions,
        "floors": list(limits.values()), "pending": state["pending"],
        "definitions": [sequence_definition(s) for s in inventory["sequences"]],
        "issuer": profile.to_dict(), "source_release": __version__,
        "authorization": args.authorization, "historical_roles": history,
    })


if __name__ == "__main__":
    main()
