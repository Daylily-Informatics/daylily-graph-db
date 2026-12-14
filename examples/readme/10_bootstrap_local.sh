#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

set +e
source ./activate >/dev/null 2>&1
ACTIVATE_STATUS=$?
set -e
if [ "$ACTIVATE_STATUS" -ne 0 ]; then
    exit "$ACTIVATE_STATUS"
fi

for tool in initdb pg_ctl createdb psql pg_isready; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        printf 'Missing required PostgreSQL tool: %s\n' "$tool" >&2
        printf 'Install PostgreSQL binaries and ensure they are on PATH.\n' >&2
        exit 2
    fi
done

WORKDIR="${TAPDB_DOCS_WORKDIR:?Set TAPDB_DOCS_WORKDIR to a new temporary directory}"
CONFIG_PATH="${TAPDB_DOCS_CONFIG:?Set TAPDB_DOCS_CONFIG to the example config path}"
DB_PORT="${TAPDB_DOCS_DB_PORT:?Choose a free local PostgreSQL port}"
UI_PORT="${TAPDB_DOCS_UI_PORT:?Choose a free local UI port}"

# Fixed identities belong only to this standalone local example.
CLIENT_ID="docs"
DATABASE_NAME="demo"
OWNER_REPO_NAME="daylily-tapdb"
DOMAIN_CODE="Z"
PHYSICAL_DATABASE="tapdb_docs_demo"
SCHEMA_NAME="tapdb_docs_demo"
OPERATOR_DB_USER="tapdb_docs_operator"
RUNTIME_DB_USER="tapdb_docs_runtime"
DOMAIN_REGISTRY_PATH="$WORKDIR/.config/tapdb/domain_code_registry.json"
PREFIX_OWNERSHIP_REGISTRY_PATH="$WORKDIR/.config/tapdb/prefix_ownership_registry.json"

mkdir -p "$(dirname "$CONFIG_PATH")" "$(dirname "$DOMAIN_REGISTRY_PATH")" "$(dirname "$PREFIX_OWNERSHIP_REGISTRY_PATH")"

export TAPDB_DOCS_DOMAIN_CODE_EFFECTIVE="$DOMAIN_CODE"
export TAPDB_DOCS_OWNER_REPO_NAME_EFFECTIVE="$OWNER_REPO_NAME"
export TAPDB_DOCS_DOMAIN_REGISTRY_PATH_EFFECTIVE="$DOMAIN_REGISTRY_PATH"
export TAPDB_DOCS_PREFIX_OWNERSHIP_REGISTRY_PATH_EFFECTIVE="$PREFIX_OWNERSHIP_REGISTRY_PATH"

python - <<'PY'
import json
import os
from pathlib import Path

domain_code = os.environ["TAPDB_DOCS_DOMAIN_CODE_EFFECTIVE"]
owner_repo_name = os.environ["TAPDB_DOCS_OWNER_REPO_NAME_EFFECTIVE"]
domain_registry_path = Path(os.environ["TAPDB_DOCS_DOMAIN_REGISTRY_PATH_EFFECTIVE"])
prefix_registry_path = Path(
    os.environ["TAPDB_DOCS_PREFIX_OWNERSHIP_REGISTRY_PATH_EFFECTIVE"]
)

domain_registry_path.write_text(
    json.dumps(
        {
            "version": "0.4.0",
            "domains": {domain_code: {"name": "tapdb-readme-local"}},
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
prefix_registry_path.write_text(
    json.dumps(
        {
            "version": "0.4.0",
            "ownership": {
                domain_code: {
                    "TPX": {"issuer_app_code": owner_repo_name},
                    "EDG": {"issuer_app_code": owner_repo_name},
                    "ADT": {"issuer_app_code": owner_repo_name},
                    "GSE": {"issuer_app_code": owner_repo_name},
                    "GVR": {"issuer_app_code": owner_repo_name},
                    "SYS": {"issuer_app_code": owner_repo_name},
                    "MSG": {"issuer_app_code": owner_repo_name},
                    "XRF": {"issuer_app_code": owner_repo_name},
                }
            },
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

tapdb --config "$CONFIG_PATH" db-config init \
    --client-id "$CLIENT_ID" \
    --database-name "$DATABASE_NAME" \
    --owner-repo-name "$OWNER_REPO_NAME" \
    --issuance-profile-json '{"version":1,"mode":"canonical"}' \
    --domain-code "$DOMAIN_CODE" \
    --domain-registry-path "$DOMAIN_REGISTRY_PATH" \
    --prefix-ownership-registry-path "$PREFIX_OWNERSHIP_REGISTRY_PATH" \
    --engine-type local \
    --host localhost \
    --port "$DB_PORT" \
    --ui-port "$UI_PORT" \
    --user "$RUNTIME_DB_USER" \
    --operator-user "$OPERATOR_DB_USER" \
    --database "$PHYSICAL_DATABASE" \
    --schema-name "$SCHEMA_NAME"

tapdb --config "$CONFIG_PATH" pg init
tapdb --config "$CONFIG_PATH" pg start-local

tapdb --config "$CONFIG_PATH" bootstrap local --no-gui

printf '\nBootstrap example completed.\n'
printf 'Config: %s\n' "$CONFIG_PATH"
printf 'Runtime root: %s\n' "$(dirname "$CONFIG_PATH")/runtime"
printf 'Next: TAPDB_DOCS_CONFIG=%q python examples/readme/20_python_api.py\n' "$CONFIG_PATH"
