"""Optional active-row substring index. Installation belongs to the operator."""

from typing import Annotated

import typer
from cli_core_yo import ccyo_out
from sqlalchemy.dialects.postgresql import dialect

from daylily_tapdb.cli.db_config import validate_postgres_identifier_component
from daylily_tapdb.cli.output import dry_run_requested
from daylily_tapdb.services.object_search import _MODELS, _candidate_expression


def search_index(
    record_type: Annotated[str, typer.Option(help="template, instance or lineage")],
    extension_schema: Annotated[
        str, typer.Option(help="Trusted schema containing pg_trgm")
    ],
    apply: Annotated[
        bool,
        typer.Option(
            "--apply", help="Build the index and block writes during construction"
        ),
    ] = False,
) -> None:
    """Preview or install the optional search index on one configured table."""
    from daylily_tapdb.cli.db import (
        Environment,
        _apply_operator_bundle,
        _get_schema_name,
        _quoted_sql_ident,
    )

    if record_type not in _MODELS:
        raise typer.BadParameter("Choose template, instance or lineage")
    try:
        extension_schema = validate_postgres_identifier_component(
            extension_schema, field_name="extension_schema"
        )
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from exc
    env = Environment.target
    schema = _quoted_sql_ident(_get_schema_name(env))
    opclass = _quoted_sql_ident(extension_schema) + ".gin_trgm_ops"
    model = _MODELS[record_type]
    expression = _candidate_expression(model).compile(
        dialect=dialect(),
        compile_kwargs={"include_table": False, "literal_binds": True},
    )
    statement = (
        f"CREATE INDEX tapdb_{record_type}_search_trgm ON {schema}.{model.__tablename__} "
        f"USING gin (({expression}) {opclass}) WHERE is_deleted IS FALSE;"
    )
    if not apply or dry_run_requested():
        ccyo_out.print_text(statement)
        return
    ok, output = _apply_operator_bundle(
        env, f"BEGIN;\nSET LOCAL search_path = pg_catalog;\n{statement}\nCOMMIT;"
    )
    if not ok:
        ccyo_out.error(f"Search index creation failed: {output}")
        raise typer.Exit(1)
    ccyo_out.success(f"Installed the active {record_type} search index")
