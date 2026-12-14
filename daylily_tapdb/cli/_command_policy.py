"""Explicit cli-core-yo 3 registration policies for TapDB."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from cli_core_yo.spec import CommandPolicy

JSON_COMMANDS: set[tuple[str | None, str]] = {
    ("integrity-adopt", "provision-prefixes"),
    ("aurora", "extensions"),
    ("aurora", "version"),
    ("db/migration-run", "prepare"),
    ("db/migration-run", "resume"),
    ("db/migration-run", "reconcile"),
    ("db/archive", "retain"),
    ("db/archive", "fence"),
    ("db/archive", "restore-plan"),
    ("integrity-adopt", "plan"),
    ("integrity-adopt", "apply"),
    ("history", "status"),
    ("history", "boundary"),
    ("history", "object-at"),
    ("history", "graph-at"),
    ("history", "plan-correction"),
    ("history", "apply-correction"),
    ("history", "audit"),
    ("references", "resolve"),
    ("references", "register"),
    ("references", "annotate"),
    ("references", "attach"),
    ("references", "detach"),
    ("references", "reconcile"),
    ("db/schema", "drift-check"),
    ("db", "census"),
    ("db/identity", "inventory"),
    ("db/identity", "prefix-from-evidence"),
    ("db/identity", "verify"),
    ("db/sequences", "advance"),
    ("db/sequences", "reconcile"),
    ("db/sequences", "verify"),
    ("db/runtime-principal", "identity-access"),
    ("db/runtime-principal", "object-reference-access"),
    ("db/runtime-principal", "bootstrap"),
    ("db/runtime-principal", "bind"),
    ("db/issuance-profile", "transition"),
    ("db/issuance-profile", "claim-external-reference-prefix"),
    ("validation", "assess"),
    ("validation", "revalidate"),
    ("validation", "editor-data"),
    ("validation", "external-references"),
    ("repair", "create"),
    ("backup", "plan"),
    ("backup", "create"),
    ("backup", "verify"),
    ("backup", "list"),
    ("backup", "restore-plan"),
    ("backup", "restore"),
    ("backup", "rehearse"),
    # `backup health` emits JSON on stdout unconditionally, so the global
    # --json flag changes nothing about its output. It is registered here
    # anyway: without it `tapdb --json backup health` -- the correct flag
    # position -- is rejected as a contract violation, which would hand a
    # monitoring caller an unparseable error for spelling the command right.
    ("backup", "health"),
    ("backup", "prune"),
    ("templates", "export"),
    ("templates", "import"),
    ("templates", "inventory"),
    ("objects", "search"),
    ("objects", "get"),
    ("objects/scope-correct", "preview"),
    ("objects/scope-correct", "apply"),
    ("objects/scope-correct", "status"),
    ("objects", "update"),
    ("objects", "repair"),
    ("objects", "delete"),
}

MUTATING_COMMANDS = {
    ("integrity-adopt", "provision-prefixes"),
    ("db/archive", "restore-plan"),
    ("db/migration-run", "prepare"),
    ("integrity-adopt", "plan"),
    ("backup", "verify"),  # Verification records a receipt.
    ("db/archive", "fence"),
    ("db/migration-run", "resume"),
    ("db/migration-run", "reconcile"),
    ("db/archive", "retain"),
    ("integrity-adopt", "apply"),
    ("history", "apply-correction"),
    ("references", "register"),
    ("references", "annotate"),
    ("references", "attach"),
    ("references", "detach"),
    ("references", "reconcile"),
    ("db/sequences", "advance"),
    ("db/sequences", "reconcile"),
    ("db/runtime-principal", "identity-access"),
    ("db/runtime-principal", "object-reference-access"),
    ("db/runtime-principal", "bootstrap"),
    ("db/runtime-principal", "bind"),
    ("db/issuance-profile", "transition"),
    ("db/issuance-profile", "claim-external-reference-prefix"),
    ("bootstrap", "local"),
    ("bootstrap", "aurora"),
    ("ui", "start"),
    ("ui", "mkcert"),
    ("ui", "stop"),
    ("ui", "restart"),
    ("db-config", "init"),
    ("db-config", "update"),
    ("db-config", "set-governance-authorization"),
    ("db", "create"),
    ("db", "delete"),
    ("db", "setup"),
    ("db/schema", "apply"),
    ("db/schema", "reset"),
    ("db/schema", "migrate"),
    ("db/data", "restore"),
    ("db/data", "seed"),
    ("repair", "create"),
    ("pg", "start"),
    ("pg", "stop"),
    ("pg", "restart"),
    ("pg", "init"),
    ("pg", "start-local"),
    ("pg", "stop-local"),
    ("users", "add"),
    ("users", "set-role"),
    ("users", "deactivate"),
    ("users", "activate"),
    ("users", "set-password"),
    ("users", "delete"),
    ("cognito", "setup"),
    ("cognito", "setup-with-google"),
    ("cognito", "bind"),
    ("cognito", "add-app"),
    ("cognito", "edit-app"),
    ("cognito", "remove-app"),
    ("cognito", "add-google-idp"),
    ("cognito", "fix-auth-flows"),
    ("cognito", "add-user"),
    ("cognito/config", "create"),
    ("cognito/config", "update"),
    ("aurora", "create"),
    ("aurora", "bind-created"),
    ("aurora", "delete"),
    ("backup", "create"),
    ("backup", "restore"),
    ("backup", "rehearse"),
    ("backup", "prune"),
    ("templates", "export"),
    ("templates", "import"),
    ("objects/scope-correct", "preview"),
    ("objects/scope-correct", "apply"),
    ("objects/scope-correct", "status"),
    ("objects", "update"),
    ("objects", "repair"),
    ("objects", "delete"),
}

INTERACTIVE_COMMANDS = {
    ("cognito", "remove-app"),
    ("db", "delete"),
    ("db/schema", "reset"),
    ("db/data", "restore"),
    ("users", "delete"),
    ("aurora", "delete"),
    # The replacement for `db data restore` must not be less guarded than the
    # command it supersedes.
    ("backup", "restore"),
    # `backup prune` is deliberately absent. Retention is a scheduled job, and
    # a confirmation prompt in a cron path gets defeated with `yes |` -- which
    # trains the reflex that defeats every other prompt too. Its guards are the
    # typed target label, the dry-run default, and the delete ceiling, none of
    # which a pipe can satisfy.
}

# CLI Core derives preview support from the registered planner and writer.
DRY_RUN_COMMANDS = {
    ("db/archive", "fence"),
    ("db/migration-run", "resume"),
    ("db/sequences", "advance"),
    ("db/sequences", "reconcile"),
    ("db/runtime-principal", "bootstrap"),
    ("db/runtime-principal", "bind"),
    ("db/issuance-profile", "transition"),
    ("backup", "create"),
    ("backup", "restore"),
    ("backup", "rehearse"),
    ("backup", "prune"),
    ("templates", "import"),
    ("objects", "update"),
    ("objects", "repair"),
    ("objects", "delete"),
}

LONG_RUNNING_COMMANDS = {
    ("db/migration-run", "resume"),
    ("bootstrap", "local"),
    ("bootstrap", "aurora"),
    ("ui", "start"),
    ("ui", "logs"),
    ("ui", "restart"),
    ("pg", "logs"),
    ("pg", "start"),
    ("pg", "stop"),
    ("pg", "restart"),
    ("pg", "start-local"),
    ("pg", "stop-local"),
    ("aurora", "create"),
    ("aurora", "delete"),
    ("aurora", "connect"),
    ("backup", "create"),
    ("backup", "restore"),
    ("backup", "rehearse"),
    ("backup", "prune"),
}


def help_text(callback: Callable[..., Any]) -> str:
    """Return deterministic CLI help text from the callback docstring."""
    return inspect.getdoc(callback) or ""


def policy_for_command(group_path: str | None, name: str) -> CommandPolicy:
    """Return the command policy for one registered TapDB command."""
    key = (group_path, name)
    return CommandPolicy(
        supports_json=key in JSON_COMMANDS,
        mutates_state=key in MUTATING_COMMANDS or key in INTERACTIVE_COMMANDS,
        interactive=key in INTERACTIVE_COMMANDS,
        long_running=key in LONG_RUNNING_COMMANDS,
    )
