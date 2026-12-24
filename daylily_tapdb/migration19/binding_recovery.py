"""Select a successor for the final binding of an already upgraded primary."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt

from .state import Journal, RecoveryError


class BindingSuccessor(BaseModel):
    """The owning service explicitly selects the failed checkpoint and operator."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["tapdb-binding-successor/v1"]
    family: str
    operation: str
    generation: StrictInt
    attempt: StrictInt
    original_release: Literal["20.0.2"]
    successor_release: Literal["20.0.5"]
    authorization: str

    def review(self, log: Journal, plan: dict, release: str, attempt: int) -> dict:
        state = log.current()
        row = log.operation(self.operation)
        if (
            not self.authorization.strip()
            or self.successor_release != release
            or self.original_release != plan["release"]
            or self.family != log.family
            or self.family != plan["family"]
            or self.operation != state.active
            or self.operation != plan["operation"]
            or self.generation != state.generation
            or self.attempt != attempt
            or row["request"] != plan
            or row["status"] != "pending"
            or row["stage"] != "binding"
            or row["attempt"] != attempt
            or plan["generation"] != 0
            or plan["mode"] != "internal"
            or plan["euid_cutoff"] != "frozen_source"
            or not plan.get("preserved_reservations")
            or state.member != plan["active_member"]
            or state.member != plan["destination"]
            or state.issuer != plan["previous_issuer"]
            or state.issuer != plan["target_issuer"]
            or log.recovery(self.operation) is not None
            or log.sql_recovery(self.operation) is not None
            or log.binding_recovery(self.operation) is not None
        ):
            raise RecoveryError(
                "Binding recovery requires the exact interrupted adoption"
            )
        results = log.results(self.operation)
        if (
            set(results) != {"target_quarantine", "backup", "allocators", "sql"}
            or results["target_quarantine"]["status"] != "quarantined"
            or results["backup"]["pg_dump"] != 0
            or results["allocators"]["release"] != "released"
            or any(
                results[key]["member"] != state.member
                for key in ("target_quarantine", "backup", "allocators")
            )
            or any(
                results[key]["preserved_reservations"] != plan["preserved_reservations"]
                for key in ("backup", "allocators")
            )
            or results["backup"]["euid_next"] != results["allocators"]["euid_next"]
            or results["sql"]["status"] != "applied"
            or plan["sql"]["status"] != "apply"
            or {
                key: results["sql"][key] for key in ("release", "migrations", "indexes")
            }
            != {key: plan["sql"][key] for key in ("release", "migrations", "indexes")}
            or results["sql"]["release"] != self.original_release
        ):
            raise RecoveryError(
                "Binding recovery requires committed quarantine, backup, allocators and SQL"
            )
        events = log.events(self.operation)
        intent, stop = events[-2:]
        if (
            intent["stage"] != "binding"
            or intent["phase"] != "intent"
            or intent["detail"] != {"attempt": attempt}
            or stop["stage"] != "binding"
            or stop["phase"] != "interrupted"
            or stop["generation"] != self.generation
            or stop["detail"] != {"attempt": attempt, "reason": "InternalError"}
            or any(e["stage"] == "binding" for e in events[:-2])
        ):
            raise RecoveryError(
                "Binding recovery requires the original pre-plan interruption"
            )
        folder = Path(plan["work"]) / self.operation / str(attempt)
        if (
            not folder.is_dir()
            or folder.is_symlink()
            or any(
                path.exists() or path.is_symlink()
                for path in (folder / "binding.json", folder / "binding.result.json")
            )
        ):
            raise RecoveryError(
                "A binding receipt already exists. Resolve the recorded attempt."
            )
        return {
            "selection": self.model_dump(mode="json"),
            "member": state.member,
            "committed": results,
            "interruption": stop,
        }
