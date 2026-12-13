#!/usr/bin/env bash
# Build only the explicitly selected annotated release, in a new directory.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ $# != 2 || ! "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ || "$2" != /* ]]; then
  echo "Usage: $0 NUMERIC_TAG ABSOLUTE_NEW_OUTPUT_DIRECTORY" >&2
  exit 2
fi
tag="$1"
out="$2"
revision="$(git rev-parse --verify "refs/tags/$tag^{tag}")"
mkdir "$out"
source_dir="$(mktemp -d "${TMPDIR:-/tmp}/tapdb-release.XXXXXXXX")"
trap 'rm -rf -- "$source_dir"' EXIT
git archive "$revision" | tar -x -C "$source_dir"
# The archive has no .git directory. Pass precisely the selected tag to SCM.
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_DAYLILY_TAPDB="$tag" \
  python -m build --outdir "$out" "$source_dir"
