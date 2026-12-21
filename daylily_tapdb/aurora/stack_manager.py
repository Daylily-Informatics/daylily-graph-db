"""CloudFormation stack management for Aurora PostgreSQL clusters.

Provides ``AuroraStackManager`` — the Python layer that creates, monitors,
and deletes CloudFormation stacks using the template from ``cfn_template.py``.
CloudFormation is the source of truth for stack state.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from daylily_tapdb.aurora.cfn_template import generate_template
from daylily_tapdb.aurora.config import AuroraConfig

logger = logging.getLogger(__name__)

# Terminal CFN states
_TERMINAL_STATES = {
    "CREATE_COMPLETE",
    "CREATE_FAILED",
    "DELETE_COMPLETE",
    "DELETE_FAILED",
    "ROLLBACK_COMPLETE",
    "ROLLBACK_FAILED",
    "UPDATE_COMPLETE",
    "UPDATE_FAILED",
    "UPDATE_ROLLBACK_COMPLETE",
    "UPDATE_ROLLBACK_FAILED",
}


def _cfn_events_summary(cfn_client: Any, stack_name: str, limit: int = 10) -> str:
    """Return a human-readable summary of recent CFN stack events."""
    try:
        resp = cfn_client.describe_stack_events(StackName=stack_name)
        events = resp.get("StackEvents", [])[:limit]
    except Exception:
        return "(unable to retrieve stack events)"
    lines: list[str] = []
    for ev in events:
        ts = ev.get("Timestamp", "")
        res = ev.get("LogicalResourceId", "")
        status = ev.get("ResourceStatus", "")
        reason = ev.get("ResourceStatusReason", "")
        line = f"  {ts}  {res}: {status}"
        if reason:
            line += f" — {reason}"
        lines.append(line)
    return "\n".join(lines) if lines else "(no events)"


class StackNotFoundError(RuntimeError):
    """CloudFormation specifically reports that the named stack is absent."""


class AuroraStackManager:
    """Manage a stack in an explicit AWS profile and region."""

    def __init__(
        self,
        *,
        region: str,
        aws_profile: str,
        cfn_client: Any | None = None,
    ) -> None:
        if not region.strip() or not aws_profile.strip():
            raise ValueError("An explicit AWS profile and region are required")
        self.region = region
        if cfn_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise ImportError(
                    "boto3 is required for Aurora support. "
                    "Install it with: pip install daylily-tapdb[aurora]"
                ) from exc
            session = boto3.Session(profile_name=aws_profile, region_name=region)
            cfn_client = session.client("cloudformation")
        self._cfn = cfn_client

    def _stack_request(
        self, config: AuroraConfig
    ) -> tuple[str, str, list[dict[str, str]], list[dict[str, str]], str]:
        """Pass exactly the supplied network and identities to CloudFormation."""
        if config.region != self.region:
            raise ValueError("Aurora region differs from the selected AWS region")
        stack_name = config.stack_name
        template = generate_template()
        tags = [{"Key": k, "Value": v} for k, v in config.tags.items()]
        values = {
            "ClusterIdentifier": config.cluster_identifier,
            "InstanceClass": config.instance_class,
            "EngineVersion": config.engine_version,
            "DatabaseName": config.database,
            "MasterUsername": config.operator_user,
            "RuntimeUsername": config.runtime_user,
            "RuntimeIAM": str(config.iam_auth).lower(),
            "VpcId": config.vpc_id,
            "SubnetIds": ",".join(config.subnet_ids),
            "RunnerSecurityGroupId": config.runner_security_group_id,
            "CostCenter": config.tags["tapdb-cost-center"],
            "Project": config.tags["tapdb-project"],
            "DeletionProtection": str(config.deletion_protection).lower(),
        }
        # CloudFormation uses template defaults for omitted parameters.
        # Capture each creation-only choice on the stack's own template so
        # subsequent updates need no group names or lookup permissions.
        for key, name in (
            ("ClusterParameterGroupName", config.cluster_parameter_group_name),
            ("WriterParameterGroupName", config.writer_parameter_group_name),
        ):
            if name is not None:
                template["Parameters"][key]["Default"] = name
                values[key] = name
        params = [
            {"ParameterKey": key, "ParameterValue": value}
            for key, value in values.items()
        ]
        return stack_name, json.dumps(template), tags, params, config.vpc_id

    def initiate_create_stack(self, config: AuroraConfig) -> dict[str, str]:
        """Start stack creation without waiting for completion.

        Args:
            config: Aurora configuration with cluster parameters.

        Returns:
            dict with keys: stack_name, stack_id, vpc_id.

        Raises:
            ValueError: If the requested region differs from this manager.
        """
        stack_name, template_body, tags, params, vpc_id = self._stack_request(config)

        logger.info(
            "Creating CloudFormation stack %s in %s ...",
            stack_name,
            config.region,
        )
        request: dict[str, Any] = {
            "StackName": stack_name,
            "TemplateBody": template_body,
            "Parameters": params,
            "Tags": tags,
            "Capabilities": ["CAPABILITY_NAMED_IAM"],
            "DisableRollback": True,
        }
        if config.cloudformation_role_arn is not None:
            request["RoleARN"] = config.cloudformation_role_arn
        try:
            resp = self._cfn.create_stack(**request)
        except Exception as exc:
            raise RuntimeError(f"CreateStack failed for {stack_name}: {exc}") from exc
        stack_id = resp["StackId"]
        logger.info("Stack creation initiated: %s", stack_id)

        return {
            "stack_name": stack_name,
            "stack_id": stack_id,
            "vpc_id": vpc_id,
        }

    def create_stack(
        self,
        config: AuroraConfig,
        callback: Callable[[str, float], None] | None = None,
    ) -> dict[str, Any]:
        """Create a CloudFormation stack and wait for completion.

        Args:
            config: Aurora configuration with cluster parameters.
            callback: Optional progress callback ``(status, elapsed_secs)``.

        Returns:
            dict with keys: stack_name, stack_id, outputs (after completion).

        Raises:
            RuntimeError: If stack creation fails.
        """
        initiated = self.initiate_create_stack(config)
        stack_name = initiated["stack_name"]
        stack_id = initiated["stack_id"]

        result = self.wait_for_stack(stack_name, "CREATE_COMPLETE", callback=callback)
        if result["status"] != "CREATE_COMPLETE":
            events = _cfn_events_summary(self._cfn, stack_name)
            raise RuntimeError(
                f"Stack {stack_name} ended in {result['status']}.\n"
                f"Recent events:\n{events}"
            )

        return {
            "stack_name": stack_name,
            "stack_id": stack_id,
            "outputs": result.get("outputs", {}),
        }

    def update_stack(
        self,
        config: AuroraConfig,
        callback: Callable[[str, float], None] | None = None,
    ) -> dict[str, Any]:
        """Update parameters on the deployed template and wait for completion."""

        if (
            config.cluster_parameter_group_name is not None
            or config.writer_parameter_group_name is not None
        ):
            raise ValueError("Aurora parameter groups may only be selected at creation")
        # Pre-existing templates may have neither parameter. Preserve the
        # deployed template and only send common, mutable inputs.
        stack_name, _, tags, params, _ = self._stack_request(config)
        logger.info(
            "Updating CloudFormation stack %s in %s ...",
            stack_name,
            config.region,
        )
        try:
            self._cfn.update_stack(
                StackName=stack_name,
                UsePreviousTemplate=True,
                Parameters=params,
                Tags=tags,
                Capabilities=["CAPABILITY_NAMED_IAM"],
            )
        except Exception as exc:
            if "No updates are to be performed" in str(exc):
                return self.get_stack_status(stack_name)
            raise RuntimeError(f"Stack update failed: {exc}") from exc

        result = self.wait_for_stack(stack_name, "UPDATE_COMPLETE", callback=callback)
        if result["status"] != "UPDATE_COMPLETE":
            events = _cfn_events_summary(self._cfn, stack_name)
            raise RuntimeError(
                f"Stack {stack_name} ended in {result['status']}.\n"
                f"Recent events:\n{events}"
            )

        return {
            "stack_name": stack_name,
            "status": "UPDATE_COMPLETE",
            "outputs": result.get("outputs", {}),
        }

    # ------------------------------------------------------------------
    # delete_stack
    # ------------------------------------------------------------------

    def delete_stack(
        self, stack_name: str, retain_networking: bool = True
    ) -> dict[str, str]:
        """Delete a CloudFormation stack.

        Args:
            stack_name: Name of the stack to delete.
            retain_networking: If True, retain VPC security group and subnet
                group resources for reuse in future deployments.

        Returns:
            dict with stack_name and final status.
        """
        kwargs: dict[str, Any] = {"StackName": stack_name}
        if retain_networking:
            kwargs["RetainResources"] = ["ClusterSecurityGroup", "DBSubnetGroup"]
            logger.info(
                "Deleting stack %s (retaining networking resources) ...",
                stack_name,
            )
        else:
            logger.info("Deleting stack %s (all resources) ...", stack_name)

        self._cfn.delete_stack(**kwargs)

        result = self.wait_for_stack(stack_name, "DELETE_COMPLETE")
        if result["status"] != "DELETE_COMPLETE":
            events = _cfn_events_summary(self._cfn, stack_name)
            raise RuntimeError(
                f"Stack deletion ended in {result['status']}.\nRecent events:\n{events}"
            )

        return {"stack_name": stack_name, "status": "DELETE_COMPLETE"}

    # ------------------------------------------------------------------
    # get_stack_status
    # ------------------------------------------------------------------

    def _describe(self, stack_name: str) -> dict[str, Any]:
        try:
            resp = self._cfn.describe_stacks(StackName=stack_name)
        except Exception as exc:
            error = getattr(exc, "response", {}).get("Error", {})
            if error.get("Code") == "ValidationError" and "does not exist" in str(
                error.get("Message", "")
            ):
                raise StackNotFoundError(f"Stack {stack_name} not found.") from exc
            raise RuntimeError(f"Could not describe stack {stack_name}: {exc}") from exc

        stacks = resp.get("Stacks", [])
        if not stacks:
            raise RuntimeError(f"No status returned for stack {stack_name}.")

        return stacks[0]

    @staticmethod
    def _outputs(stack: dict[str, Any]) -> dict[str, str]:
        return {
            item["OutputKey"]: item["OutputValue"] for item in stack.get("Outputs", [])
        }

    def get_stack_status(self, stack_name: str) -> dict[str, Any]:
        """Return CloudFormation's current status and outputs for this stack."""
        stack = self._describe(stack_name)
        return {
            "stack_name": stack_name,
            "status": stack["StackStatus"],
            "outputs": self._outputs(stack),
        }

    def created_stack(
        self, stack_id: str, *, identity: dict[str, str]
    ) -> tuple[str, dict[str, str]]:
        """Resume binding by the exact creation ARN, never by a reusable name."""
        if not re.fullmatch(
            rf"arn:aws(?:-us-gov|-cn)?:cloudformation:{re.escape(self.region)}:"
            r"[0-9]{12}:stack/[A-Za-z][A-Za-z0-9-]*/[A-Za-z0-9-]+",
            stack_id,
        ):
            raise ValueError("Supply the full StackId ARN in the target region")
        stack = self._describe(stack_id)
        if stack["StackStatus"] != "CREATE_COMPLETE":
            raise RuntimeError(
                f"Stack is {stack['StackStatus']}, awaiting CREATE_COMPLETE"
            )
        supplied = {
            p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])
        }
        for key, value in identity.items():
            if supplied.get(key) != value:
                raise ValueError(f"Created stack does not match the target {key}")
        return stack["StackName"], self._outputs(stack)

    # ------------------------------------------------------------------
    # detect_existing_resources
    # ------------------------------------------------------------------

    def detect_existing_resources(self, region: str | None = None) -> dict[str, Any]:
        """Find existing tapdb resources by ``tapdb-project`` tag.

        Scans CloudFormation stacks in the given region for stacks tagged
        with ``tapdb-project`` starting with ``tapdb-``.

        Args:
            region: AWS region to scan.  Defaults to ``self.region``.

        Returns:
            dict mapping stack names to their status and outputs.
        """
        region = region or self.region
        found: dict[str, Any] = {}
        paginator = self._cfn.get_paginator("list_stacks")
        active_statuses = [
            "CREATE_COMPLETE",
            "UPDATE_COMPLETE",
            "UPDATE_ROLLBACK_COMPLETE",
            "ROLLBACK_COMPLETE",
        ]
        for page in paginator.paginate(StackStatusFilter=active_statuses):
            for summary in page.get("StackSummaries", []):
                name = summary["StackName"]
                if not name.startswith("tapdb-"):
                    continue
                try:
                    info = self.get_stack_status(name)
                    resp = self._cfn.describe_stacks(StackName=name)
                    stack = resp["Stacks"][0]
                    tags = {t["Key"]: t["Value"] for t in stack.get("Tags", [])}
                    if tags.get("tapdb-project", "").startswith("tapdb-"):
                        found[name] = {
                            "status": info["status"],
                            "outputs": info["outputs"],
                            "tags": tags,
                        }
                except Exception:
                    logger.debug("Skipping stack %s (describe failed)", name)
        return found

    # ------------------------------------------------------------------
    # wait_for_stack
    # ------------------------------------------------------------------

    def wait_for_stack(
        self,
        stack_name: str,
        target_status: str,
        timeout: int = 900,
        callback: Callable[[str, float], None] | None = None,
    ) -> dict[str, Any]:
        """Poll stack status at a fixed 5-second interval until terminal state.

        Args:
            stack_name: Name of the CloudFormation stack.
            target_status: The desired terminal status (e.g. CREATE_COMPLETE).
            timeout: Maximum seconds to wait (default 900 = 15 min).
            callback: Optional ``(status, elapsed_seconds)`` called each poll.

        Returns:
            dict with keys: status, outputs (if available).
        """
        start = time.monotonic()
        interval = 5.0

        while True:
            elapsed = time.monotonic() - start
            if elapsed > timeout:
                logger.error(
                    "Timed out waiting for stack %s (%.0fs elapsed)",
                    stack_name,
                    elapsed,
                )
                return {"status": "TIMEOUT", "outputs": {}}

            try:
                info = self.get_stack_status(stack_name)
                status = info["status"]
            except StackNotFoundError:
                if target_status == "DELETE_COMPLETE":
                    return {"status": "DELETE_COMPLETE", "outputs": {}}
                raise

            logger.info("Stack %s: %s (%.0fs elapsed)", stack_name, status, elapsed)

            if callback is not None:
                callback(status, elapsed)

            if status == target_status:
                return {"status": status, "outputs": info.get("outputs", {})}

            if status in _TERMINAL_STATES and status != target_status:
                return {"status": status, "outputs": info.get("outputs", {})}

            time.sleep(interval)
