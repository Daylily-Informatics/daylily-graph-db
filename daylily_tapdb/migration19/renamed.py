"""One-time adoption of an archived member after a documented, in-place rename.

The outgoing operator owns the historical family. The owner supplies the
rename receipts. Neither issuer operation nor the rename is replayed here.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from daylily_tapdb import __version__
from daylily_tapdb.backup.recovery import _member_identity, inventory_floors
from daylily_tapdb.backup.service import inventory_target
from daylily_tapdb.identity_inventory import physical_target, validate_target
from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.issuance_lifecycle import require_identity_bindings
from daylily_tapdb.migration_identity import read_json_receipt, write_json_receipt
from daylily_tapdb.runtime_principal import (
    _seal,
    _target,
    inspect_runtime_binding,
    operator_session,
)
from daylily_tapdb.security_context import assert_operator_role

from .recognition import _require_pair, _same_host
from .reservations import Reservation, from_archive
from .state import (
    FORMAT,
    RecoveryError,
    _id,
    _initialize,
    _merge_definitions,
    _validate_handoff,
    runtime_member,
)

HISTORY = "tapdb-rename-history/v1"
BOUND_HISTORY = "tapdb-bound-history/v1"


class TransitionReceipts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    plan: Path
    result: Path

    def applied(self, *, upgrade: bool) -> dict:
        plan = read_json_receipt(self.plan)
        result = read_json_receipt(self.result)
        _require_pair(plan, result, format_change=upgrade)
        if (
            result["target"]["issuance_profile"] != result["previous_profile"]
            or result["target"]["operator_user"] != result["operator"]
            or result["accepted_euid_spec_version"]
            != (result["new_profile"]["spec_version"] if upgrade else None)
        ):
            raise RecoveryError(
                "Issuer transition does not establish the selected policy"
            )
        return result


class BoundMember(BaseModel):
    """An unchanged primary binding with two previously applied issuer changes."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    family: str
    database_oid: int = Field(strict=True, gt=0)
    authorization: str
    original_binding: Path
    upgrade: TransitionReceipts
    transition: TransitionReceipts
    inventory: Path
    reservations: dict[str, Reservation]


class RenamedMember(BoundMember):
    """A distinct, explicitly evidenced owner rename between both transitions."""

    operation_id: str
    previous_role: str
    renamed_role: str
    names: Path
    controls: Path
    records: Path


def _bound_identity(
    selection: BoundMember,
    source: dict,
    cfg: dict,
    binding: dict,
    upgrade: dict,
    transition: dict,
    target: dict,
    member: dict,
) -> None:
    original = source["issuer"]
    old = binding["target"]
    physical = member["physical_target"]
    first = upgrade["new_profile"]
    final = transition["new_profile"]
    if (
        binding != _seal(binding)
        or binding.get("read_only", False) is not False
        or runtime_member(source, binding, {**cfg, "issuance_profile": original})
        != member
        or physical["database_oid"] != selection.database_oid
        or target["engine_type"] != "aurora"
        or not _same_host(target["hostaddr"], physical["server_address"])
        or old["hostaddr"] not in ("", target["hostaddr"])
        or old != upgrade["target"]
        or upgrade["physical_target"] != physical
        or transition["physical_target"] != physical
        or transition["target"] != {**old, "issuance_profile": first}
        or not _time(binding["applied_at"])
        <= _time(upgrade["applied_at"])
        <= _time(transition["applied_at"])
    ):
        raise RecoveryError("Only the same registered primary member can be adopted")
    if (
        upgrade["previous_profile"] != original
        or first["version"] != 2
        or IssuanceProfile.from_mapping(first).to_dict() != first
        or first["role_prefixes"] != original["role_prefixes"]
        or first != transition["previous_profile"]
        or first == final
        or {**first, "registry_revision": final["registry_revision"]} != final
        or final != target["issuance_profile"]
    ):
        raise RecoveryError(
            "Expected an unchanged role map and a registry-only revision"
        )


def _time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise RecoveryError("An attributed rename requires absolute receipt times")
    return timestamp


def _policy(
    selection: RenamedMember,
    original: dict,
    upgrade: dict,
    transition: dict,
    target: dict,
) -> None:
    before = upgrade["new_profile"]
    after = transition["new_profile"]
    roles = original["role_prefixes"]
    old, new = selection.previous_role, selection.renamed_role
    if (
        upgrade["previous_profile"] != original
        or before["version"] != 2
        or IssuanceProfile.from_mapping(before).to_dict() != before
        or before["role_prefixes"] != roles
        or not old
        or not new
        or old == new
        or old not in roles["instances"]
        or new in roles["instances"]
    ):
        raise RecoveryError("Rename requires the unchanged historical allocator policy")
    instances = dict(roles["instances"])
    instances[new] = instances.pop(old)
    renamed = {**before, "role_prefixes": {**roles, "instances": instances}}
    if (
        transition["previous_profile"] != renamed
        or before["registry_revision"] == after["registry_revision"]
        or {**renamed, "registry_revision": after["registry_revision"]} != after
        or after != target["issuance_profile"]
    ):
        raise RecoveryError("Rename must preserve all prefixes and the issuance site")


def _identity(
    selection: RenamedMember,
    previous: dict,
    binding: dict,
    upgrade: dict,
    transition: dict,
    target: dict,
    member: dict,
) -> None:
    old = binding["target"]
    if (
        binding != _seal(binding)
        or binding["format"] != "tapdb-runtime-principal/v1"
        or binding["operation"] != "bind"
        or binding["status"] != "applied"
        or binding.get("read_only", False) is not False
        or not binding["plan_sha256"]
        or old != upgrade["target"]
        or previous["target"]
        != {
            **validate_target(inventory_target(old), old["schema_name"]),
            "config_identity": previous["target"]["config_identity"],
        }
        or previous["physical_target"] != upgrade["physical_target"]
    ):
        raise RecoveryError(
            "Original binding and issuer must identify the archived member"
        )
    physical = previous["physical_target"]
    if (
        physical["database_oid"] != selection.database_oid
        or member["physical_target"] != {**physical, "database": target["database"]}
        or transition["physical_target"] != member["physical_target"]
        or target["engine_type"] != "aurora"
        or not _same_host(target["hostaddr"], physical["server_address"])
        or not target["tenant_id"]
        or target["allow_global_claims"]
        or target["additional_tenant_ids"]
    ):
        raise RecoveryError("Rename requires the same physical database and tenant")
    # Only names changed. A maintenance pin may select the recorded writer.
    fields = (
        "database",
        "schema_name",
        "user",
        "client_id",
        "database_name",
        "owner_repo_name",
        "config_path",
    )
    if any(old[key] == target[key] for key in fields):
        raise RecoveryError("Incomplete database, schema, issuer or login rename")
    recorded = transition["target"]
    for prior, expected in (
        (old, {**target, **{key: old[key] for key in fields}}),
        (recorded, target),
    ):
        if prior["hostaddr"] not in ("", target["hostaddr"]) or prior != {
            **expected,
            "hostaddr": prior["hostaddr"],
            "issuance_profile": prior["issuance_profile"],
        }:
            raise RecoveryError(
                "Rename changed the cluster, operator or registered scope"
            )


def _owner_evidence(
    selection: RenamedMember, binding: dict, upgrade: dict, transition: dict
) -> dict:
    names = read_json_receipt(selection.names)
    controls = read_json_receipt(selection.controls)
    records = read_json_receipt(selection.records)
    evidence = {"names": names, "controls": controls, "records": records}
    if any(
        row["operation"] != name or row["status"] != "committed"
        for name, row in evidence.items()
    ) or not (
        _time(binding["applied_at"])
        <= _time(upgrade["applied_at"])
        <= _time(names["at"])
        <= _time(controls["at"])
        <= _time(transition["applied_at"])
        <= _time(records["at"])
    ):
        raise RecoveryError("Expected ordered, committed owner rename receipts")
    current = transition["target"]
    if (
        not isinstance(names["databases"], list)
        or names["databases"].count(current["database"]) != 1
        or controls["login"] != current["user"]
        or controls["prior_registry"] != upgrade["new_profile"]["registry_revision"]
        or controls["identity_bindings"]
        != len(IssuanceProfile.from_mapping(upgrade["new_profile"]).identity_prefixes())
        or records["operation_id"] != _id(selection.operation_id)
        or set(records["updated"])
        != {"generic_instance", "generic_template", "generic_instance_lineage"}
        or any(type(n) is not int or n < 0 for n in records["updated"].values())
    ):
        raise RecoveryError("Owner receipts do not authorize this renamed member")
    return evidence


def _inspect(cfg: dict, member: dict, target: dict, binding: dict) -> dict:
    """Read only the installed identity and scope. The frozen inventory is supplied."""
    with (
        operator_session(
            cfg, isolation_level="REPEATABLE READ", read_only=True
        ) as conn,
        conn.begin(),
    ):
        if physical_target(conn, member["target"]) != member["physical_target"]:
            raise RecoveryError("Connected database differs from the renamed member")
        assert_operator_role(
            conn,
            schema_name=target["schema_name"],
            operator_user=target["operator_user"],
        )
        scope, existing = inspect_runtime_binding(conn, target)
        old = binding["target"]
        if existing is None or binding["scope"] != {
            **scope,
            "config_identity": old["config_path"],
            "schema_name": old["schema_name"],
            "issuer_app_code": old["owner_repo_name"],
        }:
            raise RecoveryError("Preserve the bound runtime scope across the rename")
        require_identity_bindings(
            conn, target, IssuanceProfile.from_mapping(target["issuance_profile"])
        )
        return scope


def _prepare(history: dict, selection: BoundMember, cfg: dict, actor: str) -> dict:
    rename = isinstance(selection, RenamedMember)
    expected = HISTORY if rename else BOUND_HISTORY
    key = "renamed_member" if rename else "bound_member"
    if (
        history["format"] != expected
        or not history["source_release"].startswith("18.")
        or history["family_id"] != selection.family
        or not selection.authorization.strip()
        or {"bound_member", "renamed_member", "preserved_reservations"}
        & history["positions"].keys()
    ):
        raise RecoveryError("Select the approved original 18.x member history")
    source = {**history, "format": FORMAT}
    _, profile, retained, definitions = _validate_handoff(source, actor=actor)
    archive = source["positions"]["archived_member"]
    previous = _member_identity(source["member"])
    if (
        profile.version != 1
        or profile.mode not in {"canonical", "template_split"}
        or (rename and profile.mode != "canonical")
        or profile.to_dict() != source["issuer"]
        or archive["origin"] not in source["members"]
        or str(Path(archive["receipt"]).parent) not in source["positions"]
        or not archive["inventory_sha256"]
        or not archive["family_sha256"]
    ):
        raise RecoveryError("Missing original issuer or archived family position")
    binding = read_json_receipt(selection.original_binding)
    upgrade = selection.upgrade.applied(upgrade=True)
    transition = selection.transition.applied(upgrade=False)
    inventory = read_json_receipt(selection.inventory)
    target = _target(cfg)
    member = _member_identity(inventory)
    if (
        member["target"] != validate_target(inventory_target(cfg), cfg["schema_name"])
        or member in source["members"]
    ):
        raise RecoveryError("Select the new member's exact frozen inventory")
    receipts = {}
    retired_reference_prefix = None
    if isinstance(selection, RenamedMember):
        _policy(selection, source["issuer"], upgrade, transition, target)
        _identity(selection, previous, binding, upgrade, transition, target, member)
        receipts = _owner_evidence(selection, binding, upgrade, transition)
    else:
        _bound_identity(
            selection, source, cfg, binding, upgrade, transition, target, member
        )
        # Only this path authenticates the original v1 issuer, same role map
        # and applied v2 upgrade on the unchanged primary. V2 forbids this field.
        retired_reference_prefix = profile.external_reference_prefix
    floors = inventory_floors(inventory, source="renamed")
    merged = _merge_definitions(definitions, inventory["sequences"])
    if len(merged) != len(inventory["sequences"]):
        raise RecoveryError("Adoption lost a retained generator")
    preserved = from_archive(
        source,
        inventory,
        retained,
        definitions,
        selection.reservations,
        retired_reference_prefix=retired_reference_prefix,
    )
    scope = _inspect(cfg, member, target, binding)
    evidence = {
        "native_version": __version__,
        "selection": selection.model_dump(mode="json"),
        "previous": previous,
        "original_issuer": source["issuer"],
        "original_binding": binding["sha256"],
        "original_scope": binding["scope"],
        "original_login": binding["target"]["user"],
        "scope": scope,
        "login": target["user"],
        "owner_receipts": receipts,
        "inventory_sha256": inventory["sha256"],
        "transitions": [
            {
                key: row[key]
                for key in (
                    "plan_sha256",
                    "sha256",
                    "previous_profile",
                    "new_profile",
                    "applied_at",
                )
            }
            for row in (upgrade, transition)
        ],
    }
    if retired_reference_prefix and preserved:
        original = source["positions"]["committed_allocator"]["inventory"]
        for row in original["sequences"]:
            position = preserved.get(row["name"])
            if position and row["mapping"] != position["mapping"]:
                evidence["retired_reference_binding"] = {
                    "name": row["name"],
                    "upgrade_sha256": upgrade["sha256"],
                    "previous_inventory_sha256": original["sha256"],
                    "previous_mapping": row["mapping"],
                    "current_mapping": position["mapping"],
                }
    return {
        **source,
        "member": member,
        "members": [*source["members"], member],
        "issuer": target["issuance_profile"],
        "definitions": list(merged.values()),
        "floors": [*source["floors"], *floors],
        "positions": {
            **source["positions"],
            key: evidence,
            **({"preserved_reservations": preserved} if preserved else {}),
        },
    }


def _adopt_history(
    path: Path,
    history: dict,
    selection: BoundMember,
    cfg: dict,
    *,
    actor: str,
    plan: Path,
    apply: bool = False,
    dry_run: bool = False,
) -> dict:
    """Bind review to the specific state path, operator, family and receipts."""
    if (
        not path.is_absolute()
        or not path.parent.is_dir()
        or path.exists()
        or path.is_symlink()
    ):
        raise RecoveryError("Select an unused absolute recovery authority")
    if plan == path or not plan.is_absolute() or (apply and dry_run):
        raise RecoveryError("Select a separate adoption plan and a single action")
    try:
        resolved = _prepare(history, selection, cfg, actor)
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise RecoveryError("Incomplete archived member evidence") from exc
    rename = isinstance(selection, RenamedMember)
    review = {
        "format": "tapdb-rename-adoption/v1" if rename else "tapdb-bound-adoption/v1",
        "state": str(path),
        "actor": actor,
        "handoff": resolved,
    }
    if apply:
        if read_json_receipt(plan) != review:
            raise RecoveryError("Adoption differs from the reviewed handoff")
        _initialize(path, resolved, actor=actor)
    elif not dry_run:
        write_json_receipt(plan, review)
    return {
        "family": selection.family,
        "state": str(path),
        "plan": str(plan),
        **(
            {"operation_id": selection.operation_id}
            if isinstance(selection, RenamedMember)
            else {}
        ),
        "previous": history["member"],
        "member": resolved["member"],
        "issuer": resolved["issuer"],
        "status": "adopted" if apply else "planned",
    }


def adopt_bound_member(
    path: Path,
    history: dict,
    selection: BoundMember,
    cfg: dict,
    *,
    actor: str,
    plan: Path,
    apply: bool = False,
    dry_run: bool = False,
) -> dict:
    if type(selection) is not BoundMember:
        raise RecoveryError("Bound-member adoption cannot authorize a rename")
    return _adopt_history(
        path,
        history,
        selection,
        cfg,
        actor=actor,
        plan=plan,
        apply=apply,
        dry_run=dry_run,
    )


def adopt_renamed_member(
    path: Path,
    history: dict,
    selection: RenamedMember,
    cfg: dict,
    *,
    actor: str,
    plan: Path,
    apply: bool = False,
    dry_run: bool = False,
) -> dict:
    if not isinstance(selection, RenamedMember):
        raise RecoveryError("Rename adoption requires the owner receipts")
    return _adopt_history(
        path,
        history,
        selection,
        cfg,
        actor=actor,
        plan=plan,
        apply=apply,
        dry_run=dry_run,
    )
