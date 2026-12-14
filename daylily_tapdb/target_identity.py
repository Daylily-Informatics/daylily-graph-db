"""Non-credential target identity for signed sessions and metrics partitioning."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def target_identity(cfg: Mapping[str, Any]) -> str:
    """Name one resolved endpoint, runtime scope and authentication audience."""
    fields = (
        "config_path",
        "client_id",
        "database_name",
        "engine_type",
        "host",
        "port",
        "cluster_identifier",
        "region",
        "aws_profile",
        "database",
        "schema_name",
        "user",
        "domain_code",
        "owner_repo_name",
        "tenant_id",
        "additional_tenant_ids",
        "allow_global_claims",
        "issuance_profile",
        "cognito_user_pool_id",
        "cognito_app_client_id",
        "cognito_region",
    )
    scope = {key: cfg[key] for key in fields}
    for override in ("hostaddr", "unix_socket_dir", "server_port"):
        if override in cfg:
            scope[override] = cfg[override]
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
