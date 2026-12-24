"""TapDB 19 migration service. Planning never stops writers."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from typing import Callable

from daylily_tapdb import __version__
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config
from daylily_tapdb.issuance_lifecycle import _profiles, transition_issuance_profile
from daylily_tapdb.runtime_principal import bind_runtime_principal
from daylily_tapdb.security_context import Attribution

from .binding_recovery import BindingSuccessor
from .cutoff import (
    CutoffRequest,
    require_profile_allocators,
    reviewed_cutoff,
    reviewed_request,
    verify_handoff,
)
from .postgres import Endpoint
from .recognition import AppliedIssuerTransition, ReviewedTransition
from .reservations import BackupRecovery
from .sql_recovery import approve_sql, pending_sql
from .state import Journal, RecoveryError, _id

FORMAT = "tapdb-migration/19"


def scope(*, skip_internal_update: bool, internal_update_only: bool) -> str:
    if skip_internal_update and internal_update_only:
        raise RecoveryError("Choose at most one migration mode flag")
    if skip_internal_update:
        return "transfer"
    if internal_update_only:
        return "internal"
    return "both"


def stages(mode: str, change: bool) -> list[str]:
    if mode not in {"transfer", "internal", "both"} or (mode == "transfer" and change):
        raise RecoveryError("Invalid migration selection")
    order = ["target_quarantine"]
    if mode != "internal":
        order += ["source_quarantine", "export", "import"]
    else:
        order.append("backup")
    order.append("allocators")
    if mode != "transfer":
        order.append("sql")
        if change:
            order.extend(["issuance_plan", "issuance"])
    return [*order, "binding"]


class Migration:
    def __init__(
        self,
        *,
        log: Journal,
        target: Endpoint,
        source: Endpoint | None,
        attribution: Attribution,
        work: Path,
        mode: str,
        euid_cutoff: CutoffRequest | None = None,
        applied_issuer_transition: AppliedIssuerTransition | None = None,
    ):
        self.log, self.target, self.source = log, target, source
        self.actor, self.op = attribution, _id(attribution.operation_id)
        self.mode, self.work = mode, work
        self.euid_cutoff = (
            reviewed_request(euid_cutoff) if euid_cutoff is not None else None
        )
        if self.euid_cutoff == "frozen_source" and mode != "internal":
            raise RecoveryError("A frozen source cutoff requires an in-place update")
        if applied_issuer_transition is not None and mode != "internal":
            raise RecoveryError("Issuer recognition requires an in-place update")
        self.applied_issuer_transition = applied_issuer_transition
        self._preserved: dict = {}
        self._approved_sql: dict | None = None
        if not work.is_absolute() or not work.is_dir() or work.is_symlink():
            raise RecoveryError("Use an existing absolute, private work directory")
        if (source is None) != (mode == "internal"):
            raise RecoveryError("Provide a separate source only for data transfer")
        if attribution.actor_subject != log.actor:
            raise RecoveryError("The migration actor must own the recovery request")
        if source:
            fields = (
                "schema_name",
                "domain_code",
                "owner_repo_name",
                "client_id",
                "database_name",
                "operator_user",
            )
            if any(source.cfg[k] != target.cfg[k] for k in fields):
                raise RecoveryError(
                    "Transfer must preserve the service, schema, domain and operator"
                )
            if source.mappings != target.mappings:
                raise RecoveryError("Declare identical generator mappings at both ends")

    def _request(self) -> dict:
        return {
            "format": FORMAT,
            "operation": self.op,
            "family": self.log.family,
            "attribution": asdict(self.actor),
            "release": __version__,
            "work": str(self.work),
            "mode": self.mode,
            "target": self.target.identity(),
            "source": self.source.identity() if self.source else None,
            **(
                {"euid_cutoff": reviewed_request(self.euid_cutoff)}
                if self.euid_cutoff is not None
                else {}
            ),
        }

    def _recognition(self, member: dict, generation: int) -> ReviewedTransition | None:
        if self.applied_issuer_transition is None:
            return None
        return self.applied_issuer_transition.review(self.target, member, generation)

    def _initial_reservations(self, generation: int) -> dict:
        if generation != 0:
            return {}
        original = self.log.events(self.log.family)[0]["detail"]
        positions = original["positions"].get("preserved_reservations", {})
        if positions and (
            self.mode != "internal"
            or self.euid_cutoff != "frozen_source"
            or self.target.target() != original["member"]["target"]
        ):
            raise RecoveryError(
                "Preserved reservations require the frozen adopted member"
            )
        return positions

    def prepare(self) -> dict:
        state = self.log.current()
        if state.active:
            raise RecoveryError(f"Resume the active operation {state.active}")
        preserved = self._initial_reservations(state.generation)
        transition = self._recognition(state.member, state.generation)
        previous = transition.evidence["new_profile"] if transition else state.issuer
        before = IssuanceProfile.from_mapping(previous)
        after = profile_from_config(self.target.cfg)
        if self.source and profile_from_config(self.source.cfg) != before:
            raise RecoveryError("Source configuration must name the active issuer")
        order = stages(self.mode, before != after)
        if before != after:
            _profiles(
                {**self.target.cfg, "issuance_profile": previous},
                previous,
                after.to_dict(),
            )
            if isinstance(self.euid_cutoff, dict):
                require_profile_allocators(after, self.euid_cutoff)
        if transition:
            installed = transition.inspect(state, planning=True)
        else:
            active = self.source if self.source else self.target
            installed = active.inspect(
                empty=False,
                issuer=state.issuer,
                update=self.mode != "transfer",
            )
        if installed["member"] != state.member:
            raise RecoveryError("Only the active physical member can migrate")
        destination = state.member
        if self.source:
            destination = self.target.inspect(
                empty=True,
                issuer=state.issuer,
                update=False,
            )["member"]
            if (
                destination["physical_target"] == state.member["physical_target"]
                or self.log.member_position(destination) is not None
            ):
                raise RecoveryError(
                    "Use an unused destination or reconcile the existing member"
                )
        return {
            **self._request(),
            "generation": state.generation,
            **({"preserved_reservations": preserved} if preserved else {}),
            "stages": order,
            "active_member": state.member,
            "destination": destination,
            "sql": installed.get("sql", {"status": "skipped"}),
            **(
                {"applied_issuer_transition": transition.evidence} if transition else {}
            ),
            "previous_issuer": previous,
            "target_issuer": after.to_dict(),
            "requires_acceptance": after.spec_version
            if before.version != after.version
            else None,
        }

    def replan_sql(self, plan: dict, *, attempt: int) -> dict:
        """Read the installed ledger under the existing quarantine without retrying SQL."""
        context = pending_sql(self.log, plan, attempt, __version__)
        self._match(plan, sql_context=context)
        member = plan["destination"]
        with self.target.exclusive(member):
            inspected = self.target.inspect(
                empty=False, issuer=plan["previous_issuer"], update=True
            )
            if (
                inspected["member"] != member
                or inspected["sql"]["release"] != __version__
            ):
                raise RecoveryError(
                    "SQL replan requires the original member and exact release"
                )
            return {**context, "sql": inspected["sql"]}

    def _match(
        self,
        plan: dict,
        *,
        recovery: dict | None = None,
        sql_context: dict | None = None,
        binding_recovery: dict | None = None,
    ) -> ReviewedTransition | None:
        reviewed = (
            reviewed_request(plan["euid_cutoff"]) if "euid_cutoff" in plan else None
        )
        if reviewed != self.euid_cutoff:
            raise RecoveryError("euid_cutoff differs from the reviewed plan")
        request = self._request()
        initial = self._initial_reservations(plan["generation"])
        if initial != plan.get("preserved_reservations", {}):
            raise RecoveryError("Adoption reservations differ from the reviewed plan")
        self._preserved = initial
        self._approved_sql = None
        if plan["release"] != __version__:
            approved = recovery if recovery is not None else self.log.recovery(self.op)
            binding = (
                self.log.binding_recovery(self.op)
                if binding_recovery is None
                else binding_recovery
            )
            if binding is not None:
                choice = binding["selection"]
                results = self.log.results(self.op)
                if (
                    approved is not None
                    or sql_context is not None
                    or not initial
                    or choice["successor_release"] != __version__
                    or choice["original_release"] != plan["release"]
                    or choice["operation"] != self.op
                    or choice["family"] != self.log.family
                    or self.log.current().active != self.op
                    or self.log.operation(self.op)["request"] != plan
                    or binding["member"] != plan["destination"]
                    or binding["committed"] != results
                    or set(plan["stages"]) - results.keys() != {"binding"}
                ):
                    raise RecoveryError("Use the exact approved binding successor")
                request["release"] = choice["original_release"]
            elif approved is not None:
                selected = approved["selection"]
                accepted = self.log.sql_recovery(self.op)
                successor = selected["successor_release"]
                if accepted is not None or sql_context is not None:
                    proposal = (
                        accepted["proposal"] if accepted is not None else sql_context
                    )
                    if (
                        proposal["original_plan"] != plan
                        or proposal["backup_recovery"] != approved
                        or proposal["backup_release"] != successor
                    ):
                        raise RecoveryError(
                            "SQL successor differs from the retained operation"
                        )
                    successor = proposal["successor_release"]
                    if accepted is not None:
                        self._approved_sql = proposal["sql"]
                if (
                    successor != __version__
                    or selected["original_release"] != plan["release"]
                    or selected["operation"] != self.op
                    or selected["family"] != self.log.family
                    or self.log.operation(self.op)["request"] != plan
                    or self.log.current().active != self.op
                    or approved["member"] != plan["active_member"]
                    or initial
                ):
                    raise RecoveryError("Use the exact approved backup successor")
                request["release"] = selected["original_release"]
                self._preserved = approved["preserved_reservations"]
        if any(plan[key] != value for key, value in request.items()):
            raise RecoveryError(
                "Release, request, mode, attribution or endpoint differs from plan"
            )
        transition = self._recognition(plan["active_member"], plan["generation"])
        if ("applied_issuer_transition" in plan) != (transition is not None) or (
            transition is not None
            and (
                plan["applied_issuer_transition"] != transition.evidence
                or plan["previous_issuer"] != transition.evidence["new_profile"]
                or plan["destination"] != transition.member
            )
        ):
            raise RecoveryError("Issuer transition differs from the reviewed plan")
        change = plan["previous_issuer"] != plan["target_issuer"]
        if change and isinstance(reviewed, dict):
            require_profile_allocators(profile_from_config(self.target.cfg), reviewed)
        if (
            plan["stages"] != stages(self.mode, change)
            or plan["target_issuer"] != profile_from_config(self.target.cfg).to_dict()
            or plan["destination"]["target"] != self.target.target()
        ):
            raise RecoveryError("Invalid migration stages, issuer or destination")
        return transition

    def run(
        self,
        plan: dict,
        *,
        resume: bool,
        acceptance: str | None = None,
        progress: Callable[[dict], None] | None = None,
    ) -> dict:
        transition = self._match(plan)
        op, log = self.op, self.log
        if acceptance is not None and (
            not resume or acceptance != plan["requires_acceptance"]
        ):
            raise RecoveryError(
                "Accept the exact planned spec only when resuming issuance"
            )
        if not resume:
            if transition is None:
                current = log.current()
                if (
                    current.member != plan["active_member"]
                    or current.issuer != plan["previous_issuer"]
                ):
                    raise RecoveryError(
                        "The active writer or issuer changed. Prepare a new plan."
                    )
            log.start(op, plan, generation=plan["generation"], transition=transition)
        row = log.operation(op)
        if row["request"] != plan:
            raise RecoveryError("Resume requires the original operation and plan")
        if row["status"] == "pending":
            raise RecoveryError(
                f"Reconcile {row['stage']} attempt {row['attempt']} with its native result before resume"
            )
        results = log.results(op)
        if acceptance is not None and (
            "issuance_plan" not in results or "issuance" in results
        ):
            raise RecoveryError("No pending issuer plan for this acceptance")
        for stage in plan["stages"]:
            if stage in results:
                continue
            if stage == "issuance" and plan["requires_acceptance"] and not acceptance:
                return {
                    "status": "awaiting_approval",
                    "operation": op,
                    "stage": stage,
                    "target": plan["destination"],
                    "results": results,
                    "requires_acceptance": plan["requires_acceptance"],
                }
            attempt = log.intent(op, stage, generation=log.current().generation)
            folder = self.work / op / str(attempt)
            try:
                folder.mkdir(mode=0o700, parents=True, exist_ok=False)
            except OSError:
                log.retry(
                    op,
                    stage,
                    attempt,
                    resolution="Attempt directory creation failed before launch",
                )
                raise
            start = monotonic()
            event = {
                "operation": op,
                "stage": stage,
                "attempt": attempt,
                "folder": str(folder),
            }
            if progress:
                progress({**event, "status": "started"})
            try:
                detail = self._execute(
                    plan, stage, attempt, folder, results, acceptance
                )
            except Exception as exc:
                # Never store SQL or connection strings from a driver exception.
                reason = (
                    str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__
                )
                log.interrupted(op, stage, attempt, reason)
                raise
            detail.update(
                attempt=attempt, elapsed_seconds=round(monotonic() - start, 3)
            )
            self._finish(plan, stage, attempt, detail)
            results[stage] = detail
            if progress:
                progress(
                    {
                        **event,
                        "status": "committed",
                        "elapsed_seconds": detail["elapsed_seconds"],
                    }
                )
        return {
            "status": "completed",
            "mode": self.mode,
            "operation": op,
            "release": __version__,
            "destination": plan["destination"],
            "results": results,
            "transfer": "skipped" if self.mode == "internal" else "restored",
            "sql": results.get("sql", {"status": "skipped"}),
            "previous_issuer": plan["previous_issuer"],
            "issuer": plan["target_issuer"],
            "issuance": "applied"
            if "issuance" in results
            else ("skipped" if self.mode == "transfer" else "current"),
        }

    def _binding_evidence(self, member: dict) -> dict:
        if self.euid_cutoff is None:
            return {}
        expected = self.log.results(self.op)["allocators"]["euid_next"]
        with self.target.session(member) as conn, conn.begin():
            verify_handoff(
                self.target.inventory(conn), expected, preserved=self._preserved
            )
        return {"euid_next": expected}

    def _finish(self, plan: dict, stage: str, attempt: int, detail: dict) -> None:
        self.log.finish(
            self.op,
            stage,
            detail,
            attempt=attempt,
            terminal=stage == "binding",
            member=plan["destination"] if stage == "import" else None,
            issuer=plan["target_issuer"] if stage == "issuance" else None,
        )

    def _execute(self, plan, stage, attempt, folder, results, acceptance):
        destination = plan["destination"]
        target, source = self.target, self.source
        if stage in ("target_quarantine", "source_quarantine"):
            endpoint = source if stage == "source_quarantine" else target
            member = (
                plan["active_member"] if stage == "source_quarantine" else destination
            )
            return endpoint.quarantine(
                member, lambda acl: self.log.retain_acl(self.op, stage, attempt, acl)
            )
        if stage in ("export", "backup"):
            endpoint = source if stage == "export" else target
            return endpoint.backup(
                plan["active_member"],
                folder,
                attempt=attempt,
                move=stage == "export",
                attribution=self.actor,
                euid_cutoff=self.euid_cutoff,
                **({"preserved": self._preserved} if self._preserved else {}),
                log=self.log,
                op=self.op,
                stage=stage,
            )
        if stage == "import":
            return target.restore(destination, Path(results["export"]["archive"]))
        if stage == "allocators":
            cutoff = self.euid_cutoff
            if cutoff == "frozen_source":
                # Reuse the durable backup result on resume. Never rebase an
                # in-progress operation on a subsequently observed position.
                backup = results["backup"]
                if backup.get("preserved_reservations", {}) != self._preserved:
                    raise RecoveryError("Backup and accepted reservations differ")
                raw = backup.get("euid_cutoff")
                cutoff = {} if self._preserved and raw == {} else reviewed_cutoff(raw)
                if plan["previous_issuer"] != plan["target_issuer"]:
                    require_profile_allocators(
                        profile_from_config(target.cfg),
                        {**cutoff, **{name: None for name in self._preserved}},
                    )
            return target.allocate(
                destination,
                folder,
                attempt=attempt,
                log=self.log,
                op=self.op,
                stage=stage,
                restored=source is not None,
                euid_cutoff=cutoff,
                **({"preserved": self._preserved} if self._preserved else {}),
            )
        if stage == "sql":
            decision = plan["sql"] if self._approved_sql is None else self._approved_sql
            return target.update(destination, decision)
        with target.exclusive(destination):
            if stage in ("issuance_plan", "issuance"):
                apply = stage == "issuance"
                receipt = (
                    Path(results["issuance_plan"]["receipt"])
                    if apply
                    else folder / "issuance.json"
                )
                outcome = transition_issuance_profile(
                    {**target.cfg, "issuance_profile": plan["previous_issuer"]},
                    expected_profile=plan["previous_issuer"],
                    new_profile=plan["target_issuer"],
                    attribution=self.actor,
                    receipt_path=receipt,
                    apply=apply,
                    accept_euid_format_change=acceptance if apply else None,
                )
                if not apply:
                    if outcome["physical_target"] != destination["physical_target"]:
                        raise RecoveryError(
                            "Issuer plan belongs to a different destination"
                        )
                    return {
                        "receipt": str(receipt),
                        "euid_format": outcome["euid_format"],
                        "plan_sha256": outcome["sha256"],
                    }
                return {
                    "receipt": str(receipt.with_suffix(".result.json")),
                    "profile": outcome["new_profile"],
                    "status": outcome["status"],
                }
            if stage == "binding":
                receipt = folder / "binding.json"
                bind_runtime_principal(target.cfg, receipt_path=receipt)
                outcome = bind_runtime_principal(
                    target.cfg, receipt_path=receipt, apply=True
                )
                return {
                    "receipt": str(receipt.with_suffix(".result.json")),
                    "scope": outcome["scope"],
                    **self._binding_evidence(destination),
                    "status": outcome["status"],
                }
        raise RecoveryError("Unknown migration stage")

    def reconcile(
        self,
        plan: dict,
        *,
        attempt: int,
        stage: str,
        rollback: Path | None = None,
        preserved_backup: BackupRecovery | None = None,
        dry_run: bool = False,
        approved_sql: Path | None = None,
        binding_successor: BindingSuccessor | None = None,
    ) -> None:
        """Consume a committed native result, or the owner's exact no-commit decision."""
        recovery = None
        sql_recovery = None
        binding_recovery = None
        if binding_successor is not None:
            if (
                stage != "binding"
                or rollback is None
                or preserved_backup is not None
                or approved_sql is not None
            ):
                raise RecoveryError(
                    "Binding recovery requires a separate no-start decision"
                )
            binding_recovery = binding_successor.review(
                self.log, plan, __version__, attempt
            )
            self._match(plan, binding_recovery=binding_recovery)
        elif approved_sql is not None:
            if stage != "sql" or rollback is None or preserved_backup is not None:
                raise RecoveryError(
                    "SQL approval requires a separate no-commit decision"
                )
            context = pending_sql(self.log, plan, attempt, __version__)
            self._match(plan, sql_context=context)
            sql_recovery = approve_sql(context, approved_sql)
        elif preserved_backup is not None:
            if stage != "backup" or rollback is None:
                raise RecoveryError("Backup recovery requires a no-commit decision")
            recovery = preserved_backup.review(self.log, plan, __version__, attempt)
        elif dry_run:
            raise RecoveryError(
                "Recovery preview requires a preserved backup selection"
            )
        if sql_recovery is None and binding_recovery is None:
            if recovery is None:
                self._match(plan)
            else:
                self._match(plan, recovery=recovery)
        op = self.op
        row = self.log.operation(op)
        if (
            row["request"] != plan
            or row["status"] != "pending"
            or row["stage"] != stage
            or row["attempt"] != attempt
        ):
            raise RecoveryError(
                "Reconciliation requires the exact pending request and attempt"
            )
        if rollback is not None:
            if not rollback.is_absolute():
                raise RecoveryError("Use an absolute owning-system resolution path")
            resolution = json.loads(rollback.read_bytes())
            expected = {
                "format": "tapdb-no-commit/19",
                "operation": op,
                "family": self.log.family,
                "target": plan["destination"],
                "source": plan["active_member"],
                "stage": stage,
                "attempt": attempt,
                "operator": self.log.actor,
            }
            if (
                any(resolution[k] != v for k, v in expected.items())
                or resolution["outcome"] not in {"not_started", "rolled_back"}
                or not resolution["native_evidence"].strip()
                or not Path(resolution["native_evidence"]).is_absolute()
                or not Path(resolution["native_evidence"]).is_file()
            ):
                raise RecoveryError(
                    "No matching native no-commit decision. Keep the attempt pending."
                )
            if stage in {"issuance", "binding"}:
                plan_file = (
                    self.work / op / str(attempt) / "binding.json"
                    if stage == "binding"
                    else Path(self.log.results(op)["issuance_plan"]["receipt"])
                )
                if plan_file.with_suffix(".result.json").exists():
                    raise RecoveryError(
                        "Resolve the existing native result instead of retrying it"
                    )
            if binding_recovery is not None:
                if resolution["outcome"] != "not_started":
                    raise RecoveryError(
                        "Binding recovery requires a separate no-start decision"
                    )
                binding_recovery["no_commit"] = resolution
                if dry_run:
                    return
            elif sql_recovery is not None:
                if resolution["outcome"] != "not_started":
                    raise RecoveryError("Require the SQL owner's no-start decision")
                sql_recovery["no_commit"] = resolution
                if dry_run:
                    return
            elif recovery is not None:
                recovery["no_commit"] = {
                    **expected,
                    "outcome": resolution["outcome"],
                    "native_evidence": resolution["native_evidence"],
                }
                if dry_run:
                    return
            self.log.retry(
                op,
                stage,
                attempt,
                resolution=str(rollback),
                **({"recovery": recovery} if recovery is not None else {}),
                **({"sql_recovery": sql_recovery} if sql_recovery is not None else {}),
                **(
                    {"binding_recovery": binding_recovery}
                    if binding_recovery is not None
                    else {}
                ),
            )
            return
        if stage == "binding":
            receipt = self.work / op / str(attempt) / "binding.json"
        elif stage == "issuance":
            receipt = Path(self.log.results(op)["issuance_plan"]["receipt"])
        else:
            raise RecoveryError(
                "This stage needs its owning system's recovery disposition"
            )
        result_path = receipt.with_suffix(".result.json")
        result = json.loads(result_path.read_bytes())
        reviewed = json.loads(receipt.read_bytes())
        expected = dict(plan["target"]["config"])
        if stage == "issuance":
            expected["issuance_profile"] = plan["previous_issuer"]
        if (
            result["status"] != "applied"
            or result["target"] != expected
            or result["plan_sha256"] != reviewed["sha256"]
        ):
            raise RecoveryError("Missing bound native commit result")
        if stage == "issuance" and (
            result["new_profile"] != plan["target_issuer"]
            or result["physical_target"] != plan["destination"]["physical_target"]
        ):
            raise RecoveryError("Foreign issuer result")
        evidence = {}
        if stage == "binding" and self.euid_cutoff is not None:
            with self.target.exclusive(plan["destination"]):
                evidence = self._binding_evidence(plan["destination"])
        self._finish(
            plan,
            stage,
            attempt,
            {
                **evidence,
                "attempt": attempt,
                "status": "applied",
                "receipt": str(result_path),
                "reconciled": True,
            },
        )
