#!/usr/bin/env bash
# Usage: bash scripts/check_installed_issuance.sh ABSOLUTE_WHEEL_PATH PG_PORT
set -euo pipefail
wheel=${1:?absolute wheel path required}
port=${2:?disposable PostgreSQL port required}
[[ "$wheel" = /* && "$wheel" = *.whl && -f "$wheel" ]] || exit 2
for tool in pg_ctl initdb createdb psql pg_isready; do
  command -v "$tool" >/dev/null
done
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/tapdb-issuance.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
unset TAPDB_TEST_CONFIG PYTHONPATH PGPASSWORD
export TAPDB_TEST_EXPECTED_PG_VERSION=18.6
cd "$work"
python -m venv env
env/bin/python -m pip install --disable-pip-version-check -q "$wheel" 'pytest>=7'
# Copy only the offline test and fixture code, never source modules or schema.
mkdir tests
cp "$repo/tests/"{__init__,conftest,registered_issuance}.py tests/
cp "$repo/scripts/installed_issuance.py" tests/test_installed_issuance.py
env/bin/python -I -m pytest -q tests/test_installed_issuance.py --tapdb-test-pg-port "$port"
