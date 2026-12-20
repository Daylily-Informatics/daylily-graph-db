"""Private Aurora PostgreSQL provisioning and management commands."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Optional

import typer
import yaml
from cli_core_yo import ccyo_out
from rich.console import Console
from rich.table import Table

from daylily_tapdb.aurora.config import AuroraConfig
from daylily_tapdb.cli import db_config
from daylily_tapdb.cli.context import active_config_path
from daylily_tapdb.cli.output import emit_document, print_renderable
from daylily_tapdb.postgres_versions import AURORA_VERSION, POSTGRES_VERSION

console = Console()
aurora_app = typer.Typer(help="Aurora PostgreSQL cluster management commands")


def _ensure_boto3():
    try:
        import boto3
    except ImportError:
        ccyo_out.error("boto3 is required for Aurora commands.")
        raise SystemExit(1) from None
    return boto3


def _configured_target(region: str | None) -> tuple[Path, dict[str, Any]]:
    """The initial configuration has no writer endpoint or operator secret yet."""
    if active_config_path() is None:
        raise RuntimeError("Aurora commands require an explicit --config path")
    ctx, root, path = db_config._resolve_common_config()
    db_config._validate_target_meta_for_context(root, ctx, path)
    db_config._read_safety(root, path)
    target = root.get("target")
    if not isinstance(target, dict) or target.get("engine_type") != "aurora":
        raise RuntimeError("An explicit Aurora target is required")
    for key in ("region", "aws_profile", "cluster_identifier"):
        value = target.get(key)
        if not isinstance(value, str) or not value or value != value.strip():
            raise RuntimeError(f"Explicit target.{key} is required")
    if region is not None and region != target["region"]:
        raise RuntimeError("--region differs from the configured target.region")
    return path, root


def _new_target_identity(target: dict[str, Any]) -> dict[str, str]:
    """Fields that identify the new stack's database and credentials."""
    operator = target.get("operator")
    if not isinstance(operator, dict) or operator.get("iam_auth") is not False:
        raise ValueError("Set target.operator.user and target.operator.iam_auth: false")
    if not operator.get("user") or operator["user"] == target.get("user"):
        raise ValueError("Set distinct target.operator.user and target.user")
    if operator.get("password") or operator.get("secret_arn"):
        raise ValueError("A new stack creates its own operator secret")
    if any(target.get(k) for k in ("host", "hostaddr", "server_port")):
        raise ValueError(
            "Create requires a new Aurora target without an existing endpoint"
        )
    if target.get("password") or target.get("secret_arn"):
        raise ValueError("A new stack requires a separate new runtime credential")
    if (
        target.get("ssl") != "verify-full"
        or not Path(str(target.get("sslrootcert", ""))).is_absolute()
    ):
        raise ValueError(
            "Set target.ssl to verify-full and an absolute target.sslrootcert"
        )
    for key in ("database", "user", "domain_code", "schema_name", "ui_port"):
        if not str(target.get(key) or "").strip():
            raise ValueError(f"Explicit target.{key} is required")
    db_config.validate_postgres_identifier_component(
        target["schema_name"], field_name="target.schema_name"
    )
    iam_mode = str(target.get("iam_auth")).lower()
    if iam_mode not in {"true", "false"}:
        raise ValueError("Set target.iam_auth to true or false")
    return {
        "ClusterIdentifier": target["cluster_identifier"],
        "DatabaseName": target["database"],
        "MasterUsername": operator["user"],
        "RuntimeUsername": target["user"],
        "RuntimeIAM": iam_mode,
        "EngineVersion": POSTGRES_VERSION,
    }


def _creation_config(
    target: dict[str, Any],
    *,
    stack_name: str,
    cloudformation_role_arn: str | None,
    vpc_id: str,
    subnet_ids: list[str],
    runner_security_group_id: str,
    instance_class: str,
    engine_version: str,
    cost_center: str,
    project: str,
    deletion_protection: bool,
    cluster_parameter_group_name: str | None = None,
    writer_parameter_group_name: str | None = None,
) -> AuroraConfig:
    """Read the fields owned by provisioning without guessing database credentials."""
    if "stack_name" in target and target["stack_name"] != stack_name:
        raise ValueError("--stack-name differs from the configured target.stack_name")
    identity = _new_target_identity(target)
    return AuroraConfig(
        region=target["region"],
        stack_name=stack_name,
        cloudformation_role_arn=cloudformation_role_arn,
        cluster_parameter_group_name=cluster_parameter_group_name,
        writer_parameter_group_name=writer_parameter_group_name,
        cluster_identifier=identity["ClusterIdentifier"],
        database=identity["DatabaseName"],
        operator_user=identity["MasterUsername"],
        runtime_user=identity["RuntimeUsername"],
        iam_auth=identity["RuntimeIAM"] == "true",
        vpc_id=vpc_id,
        subnet_ids=tuple(subnet_ids),
        runner_security_group_id=runner_security_group_id,
        instance_class=instance_class,
        engine_version=engine_version,
        deletion_protection=deletion_protection,
        tags={"tapdb-cost-center": cost_center, "tapdb-project": project},
    )


def _update_config_file(
    path: Path, root: dict[str, Any], stack_name: str, outputs: dict[str, str]
) -> None:
    """Persist the writer endpoint and credential references in their owning fields."""
    target = root["target"]
    if "stack_name" in target and target["stack_name"] != stack_name:
        raise ValueError("Created stack differs from target.stack_name")
    iam_mode = str(target["iam_auth"]).lower()
    required = ["ClusterEndpoint", "ClusterPort", "SecretArn"]
    if iam_mode == "false":
        required.append("RuntimeSecretArn")
    missing = [key for key in required if not outputs.get(key)]
    if missing:
        raise RuntimeError("Missing CloudFormation outputs: " + ", ".join(missing))
    target["stack_name"] = stack_name
    target["host"] = outputs["ClusterEndpoint"]
    target["port"] = outputs["ClusterPort"]
    target["operator"]["secret_arn"] = outputs["SecretArn"]
    target["iam_auth"] = iam_mode
    if iam_mode == "false":
        target["secret_arn"] = outputs["RuntimeSecretArn"]
    # Preserve the original configuration if the local write is interrupted.
    payload = (
        json.dumps(root, indent=2) + "\n"
        if path.suffix.lower() == ".json"
        else yaml.safe_dump(root, sort_keys=False)
    )
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.close()
            temporary.replace(path)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
    ccyo_out.print_text(f"  Config updated: {path}")


@aurora_app.command("create")
def aurora_create(
    region: str = typer.Option(..., "--region", "-r", help="Configured AWS region"),
    stack_name: str = typer.Option(
        ..., "--stack-name", help="New CloudFormation stack"
    ),
    cloudformation_role_arn: Optional[str] = typer.Option(
        None, "--cloudformation-role-arn", help="CloudFormation execution role ARN"
    ),
    vpc_id: str = typer.Option(..., "--vpc-id", help="Existing VPC ID"),
    subnet_ids: list[str] = typer.Option(
        ..., "--subnet-id", help="Repeat for private DB subnets in different AZs"
    ),
    runner_security_group_id: str = typer.Option(
        ..., "--runner-security-group-id", help="Only permitted TCP 5432 source"
    ),
    instance_class: str = typer.Option(..., "--instance-class"),
    cluster_parameter_group_name: Annotated[
        Optional[str],
        typer.Option(
            "--cluster-parameter-group-name",
            help="Existing Aurora cluster parameter group",
        ),
    ] = None,
    writer_parameter_group_name: Annotated[
        Optional[str],
        typer.Option(
            "--writer-parameter-group-name",
            help="Existing writer instance parameter group",
        ),
    ] = None,
    cost_center: str = typer.Option(..., "--cost-center"),
    project: str = typer.Option(..., "--project"),
    engine_version: str = typer.Option(
        POSTGRES_VERSION, "--engine-version", help="RDS engine version"
    ),
    no_deletion_protection: bool = typer.Option(
        False, "--no-deletion-protection", help="Disable deletion protection"
    ),
    background: bool = typer.Option(
        False, "--background", help="Initiate creation only, leaving config unchanged"
    ),
) -> None:
    """Create a new private writer and its credentials. Never update a stack."""
    from daylily_tapdb.aurora.stack_manager import AuroraStackManager

    _ensure_boto3()
    try:
        path, root = _configured_target(region)
        target = root["target"]
        config = _creation_config(
            target,
            stack_name=stack_name,
            cloudformation_role_arn=cloudformation_role_arn,
            cluster_parameter_group_name=cluster_parameter_group_name,
            writer_parameter_group_name=writer_parameter_group_name,
            vpc_id=vpc_id,
            subnet_ids=subnet_ids,
            runner_security_group_id=runner_security_group_id,
            instance_class=instance_class,
            engine_version=engine_version,
            cost_center=cost_center,
            project=project,
            deletion_protection=not no_deletion_protection,
        )
        mgr = AuroraStackManager(region=region, aws_profile=target["aws_profile"])
        ccyo_out.print_text(
            f"Creating {config.stack_name} in {region} "
            f"with engine {engine_version} (Aurora target {AURORA_VERSION})"
        )
        ccyo_out.print_text(
            f"  Private subnets in {vpc_id}: {', '.join(config.subnet_ids)}"
        )
        ccyo_out.print_text(f"  TCP 5432 source: {runner_security_group_id}")
        if background:
            if not target.get("stack_name"):
                raise ValueError("Set target.stack_name for background provisioning")
            initiated = mgr.initiate_create_stack(config)
            ccyo_out.success(f"Stack creation initiated: {initiated['stack_id']}")
            ccyo_out.print_text(
                f"Use tapdb --config {shlex.quote(str(path))} aurora status "
                "to follow creation."
            )
            ccyo_out.print_text(
                f"After CREATE_COMPLETE, run tapdb --config {shlex.quote(str(path))} "
                f"aurora bind-created --stack-id {initiated['stack_id']}"
            )
            return
        result = mgr.create_stack(config)
    except (RuntimeError, ValueError, OSError) as exc:
        ccyo_out.error(f"Cannot create Aurora stack: {exc}")
        raise SystemExit(1) from exc

    ccyo_out.success(f"Stack created: {result['stack_id']}")
    outputs = result["outputs"]
    try:
        _update_config_file(path, root, config.stack_name, outputs)
    except (RuntimeError, ValueError, OSError) as exc:
        ccyo_out.error(f"Stack created, target configuration incomplete: {exc}")
        ccyo_out.print_text(
            f"Resume with tapdb --config {shlex.quote(str(path))} aurora bind-created "
            f"--stack-id {result['stack_id']}"
        )
        raise SystemExit(1) from exc
    for key, value in outputs.items():
        ccyo_out.print_text(f"  {key}: {value}")


@aurora_app.command("bind-created")
def aurora_bind_created(
    stack_id: str = typer.Option(
        ..., "--stack-id", help="StackId ARN returned by create"
    ),
) -> None:
    """Finish a background or interrupted create by binding its outputs locally."""
    from daylily_tapdb.aurora.stack_manager import AuroraStackManager

    _ensure_boto3()
    try:
        path, root = _configured_target(None)
        target = root["target"]
        identity = _new_target_identity(target)
        mgr = AuroraStackManager(
            region=target["region"], aws_profile=target["aws_profile"]
        )
        name, outputs = mgr.created_stack(stack_id, identity=identity)
        _update_config_file(path, root, name, outputs)
    except (RuntimeError, ValueError, OSError) as exc:
        ccyo_out.error(f"Cannot bind the new Aurora stack: {exc}")
        raise SystemExit(1) from exc


def _management_target(region: str | None) -> dict[str, Any]:
    try:
        _, root = _configured_target(region)
        if not root["target"].get("stack_name"):
            raise ValueError("Set target.stack_name for the intended stack")
    except (RuntimeError, ValueError, OSError) as exc:
        ccyo_out.error(str(exc))
        raise SystemExit(1) from exc
    return root["target"]


@aurora_app.command("delete")
def aurora_delete(
    region: Optional[str] = typer.Option(
        None, "--region", "-r", help="Configured AWS region"
    ),
    retain_networking: bool = typer.Option(
        True,
        "--retain-networking/--no-retain-networking",
        help="Retain VPC security group and subnet group (default: retain)",
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation prompt"),
):
    """Delete an Aurora CloudFormation stack."""
    _ensure_boto3()
    target = _management_target(region)
    region = target["region"]
    cluster_identifier = target["cluster_identifier"]

    from daylily_tapdb.aurora.stack_manager import AuroraStackManager

    stack_name = target["stack_name"]

    if not force:
        from rich.prompt import Confirm

        ccyo_out.warning(f"\nThis will delete stack {stack_name} in {region}.")
        if retain_networking:
            ccyo_out.print_text(
                "  Networking resources (SG, subnet group) will be retained."
            )
        else:
            ccyo_out.error("  All resources including networking will be deleted.")
        if not Confirm.ask("Proceed?", default=False):
            ccyo_out.print_text("[dim]Cancelled.[/dim]")
            raise typer.Exit(0)

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Aurora Delete (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Stack:  {stack_name}")
    ccyo_out.print_text(f"  Cluster: {cluster_identifier}")
    ccyo_out.print_text(f"  Region: {region}")
    ccyo_out.print_text(f"  Retain networking: {retain_networking}")
    ccyo_out.print_text("")

    try:
        import boto3

        mgr = AuroraStackManager(region=region, aws_profile=target["aws_profile"])

        session = boto3.Session(profile_name=target["aws_profile"], region_name=region)
        session.client("rds").modify_db_cluster(
            DBClusterIdentifier=cluster_identifier,
            DeletionProtection=False,
            ApplyImmediately=True,
        )

        result = mgr.delete_stack(stack_name, retain_networking=retain_networking)
    except RuntimeError as exc:
        ccyo_out.error(f"Stack deletion failed: {exc}")
        raise SystemExit(1) from None

    ccyo_out.success(f"Stack {stack_name} deleted (status: {result['status']}).")


@aurora_app.command("version")
def aurora_version() -> None:
    """Report the pinned PostgreSQL and Aurora versions on the configured writer."""
    from sqlalchemy import text

    from daylily_tapdb.runtime_principal import operator_connection
    from daylily_tapdb.sequence_fence import require_aurora_version

    cfg = db_config.get_db_config()
    if cfg["engine_type"] != "aurora":
        raise typer.BadParameter("Aurora version requires an explicit Aurora target")
    with operator_connection(cfg, read_only=True) as connection:
        if connection.execute(
            text("SELECT pg_catalog.pg_is_in_recovery()")
        ).scalar_one():
            raise RuntimeError("Aurora version requires the writer endpoint")
        patch = require_aurora_version(connection)
    emit_document(
        {
            "host": cfg["host"],
            "database": cfg["database"],
            "postgres_version": POSTGRES_VERSION,
            "aurora_version": patch,
        }
    )


@aurora_app.command("status")
def aurora_status(
    region: Optional[str] = typer.Option(
        None, "--region", "-r", help="Configured AWS region"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """Show Aurora stack status, endpoint, and outputs."""
    _ensure_boto3()
    target = _management_target(region)
    region = target["region"]
    cluster_identifier = target["cluster_identifier"]

    from daylily_tapdb.aurora.stack_manager import AuroraStackManager

    stack_name = target["stack_name"]

    try:
        mgr = AuroraStackManager(region=region, aws_profile=target["aws_profile"])
        info = mgr.get_stack_status(stack_name)
    except RuntimeError as exc:
        ccyo_out.error(f"{exc}")
        raise SystemExit(1) from None

    if as_json:
        emit_document(info)
        return

    status = info["status"]
    color = "green" if "COMPLETE" in status and "ROLLBACK" not in status else "yellow"
    if "FAILED" in status:
        color = "red"

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Aurora Status (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Stack:  {stack_name}")
    ccyo_out.print_text(f"  Cluster: {cluster_identifier}")
    ccyo_out.print_text(f"  Region: {region}")
    ccyo_out.print_text(f"  Status: [{color}]{status}[/{color}]")

    outputs = info.get("outputs", {})
    if outputs:
        ccyo_out.print_text("\n  [bold]Outputs:[/bold]")
        for key, val in outputs.items():
            ccyo_out.print_text(f"    {key}: [cyan]{val}[/cyan]")


@aurora_app.command("connect")
def aurora_connect(
    region: Optional[str] = typer.Option(
        None, "--region", "-r", help="Configured AWS region"
    ),
    user: Optional[str] = typer.Option(None, "--user", "-u", help="Database user"),
    database: Optional[str] = typer.Option(
        None,
        "--database",
        "-d",
        help="Database name (default: target.database)",
    ),
    export: bool = typer.Option(
        False, "--export", "-e", help="Print export statements for shell"
    ),
):
    """Print or export connection info for the explicit Aurora target."""
    _ensure_boto3()
    target = _management_target(region)
    region = target["region"]

    from daylily_tapdb.aurora.stack_manager import AuroraStackManager

    user = target.get("user") if user is None else user
    if not user:
        ccyo_out.error("target.user is required for Aurora connection output.")
        raise SystemExit(1)
    db_name = target.get("database") if database is None else database
    if not db_name:
        ccyo_out.error("target.database is required for Aurora connection output.")
        raise SystemExit(1) from None
    stack_name = target["stack_name"]

    try:
        mgr = AuroraStackManager(region=region, aws_profile=target["aws_profile"])
        info = mgr.get_stack_status(stack_name)
    except RuntimeError as exc:
        ccyo_out.error(f"{exc}")
        raise SystemExit(1) from None

    outputs = info.get("outputs", {})
    endpoint = outputs.get("ClusterEndpoint", "")
    port = outputs.get("ClusterPort")

    if not endpoint or not port:
        ccyo_out.error(
            f"No endpoint found for stack {stack_name}. Is the cluster fully created?"
        )
        raise SystemExit(1) from None

    if export:
        ccyo_out.print_text(f"export PGHOST={shlex.quote(endpoint)}")
        ccyo_out.print_text(f"export PGPORT={int(port)}")
        ccyo_out.print_text(f"export PGDATABASE={shlex.quote(db_name)}")
        ccyo_out.print_text(f"export PGUSER={shlex.quote(user)}")
        ccyo_out.print_text("export PGSSLMODE=verify-full")
        ccyo_out.print_text(
            f"export PGSSLROOTCERT={shlex.quote(target['sslrootcert'])}"
        )
    else:
        ccyo_out.print_text(
            "\n[bold cyan]━━━ Aurora Connect (explicit target) ━━━[/bold cyan]"
        )
        ccyo_out.print_text(f"  Endpoint: [cyan]{endpoint}[/cyan]")
        ccyo_out.print_text(f"  Port:     {port}")
        ccyo_out.print_text(f"  Database: {db_name}")
        ccyo_out.print_text(f"  User:     {user}")
        ccyo_out.print_text("  SSL:      verify-full")
        mode = "IAM" if str(target["iam_auth"]).lower() == "true" else "password"
        ccyo_out.print_text(f"  Auth:     {mode}")


@aurora_app.command("list")
def aurora_list(
    region: str = typer.Option(..., "--region", "-r", help="AWS region to scan"),
    aws_profile: str = typer.Option(..., "--aws-profile", help="Named AWS profile"),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """List all tapdb Aurora stacks."""
    _ensure_boto3()

    from daylily_tapdb.aurora.stack_manager import AuroraStackManager

    try:
        mgr = AuroraStackManager(region=region, aws_profile=aws_profile)
        stacks = mgr.detect_existing_resources(region=region)
    except RuntimeError as exc:
        ccyo_out.error(f"{exc}")
        raise SystemExit(1) from None

    if as_json:
        emit_document(stacks)
        return

    if not stacks:
        ccyo_out.print_text(f"[dim]No tapdb Aurora stacks found in {region}.[/dim]")
        return

    table = Table(title=f"TAPDB Aurora Stacks ({region})")
    table.add_column("Stack", style="cyan")
    table.add_column("Status")
    table.add_column("Endpoint")
    table.add_column("Cost Center", style="dim")

    for name, info in stacks.items():
        status = info.get("status", "")
        is_ok = "COMPLETE" in status and "ROLLBACK" not in status
        color = "green" if is_ok else "yellow"
        if "FAILED" in status:
            color = "red"
        endpoint = info.get("outputs", {}).get("ClusterEndpoint", "-")
        cost = info.get("tags", {}).get("tapdb-cost-center", "-")
        table.add_row(name, f"[{color}]{status}[/{color}]", endpoint, cost)

    print_renderable(table)
