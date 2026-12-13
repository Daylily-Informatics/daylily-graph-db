"""CLI output helpers for Rich renderables."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import UUID

import typer
from cli_core_yo import ccyo_out, runtime
from cli_core_yo.errors import ContextNotInitializedError
from cli_core_yo.runtime import get_context
from rich.console import Console


def print_renderable(renderable: Any) -> None:
    """Render a Rich object to plain text before emitting it."""

    buffer = StringIO()
    console = Console(
        file=buffer,
        force_terminal=False,
        color_system=None,
        width=120,
        legacy_windows=False,
    )
    console.print(renderable)
    ccyo_out.print_text(buffer.getvalue().rstrip("\n"))


def json_requested() -> bool:
    try:
        return bool(get_context().json_mode)
    except ContextNotInitializedError:
        return False


def dry_run_requested() -> bool:
    """Embedded Typer calls have no global CLI Core switches."""
    try:
        return bool(runtime.get_context().dry_run)
    except ContextNotInitializedError:
        return False


def public_result(value: Any) -> Any:
    """Preserve the documented SQL values without stringifying arbitrary objects."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (Path, UUID, date, Decimal)):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): public_result(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [public_result(v) for v in value]
    raise TypeError(f"Unsupported result type: {type(value).__name__}")


def emit_document(payload: Any) -> None:
    """Publish a result through CLI Core or an inherently JSON command."""
    document = public_result(payload)
    try:
        machine = get_context().json_mode
    except ContextNotInitializedError:
        # Embedded commands have no framework flags or document scope.
        machine = True
    if machine:
        ccyo_out.emit_json(document)
    else:
        typer.echo(json.dumps(document, indent=2, sort_keys=True, allow_nan=False))


def preview_or_emit(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Let CLI Core render a requested plan, or publish the final result."""
    if dry_run_requested():
        return payload
    emit_document(payload)
    return None
