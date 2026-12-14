#!/usr/bin/env bash
# Opt-in, forward-only population and closed reads, one target and state.
set -euo pipefail
umask 077

if [[ $# != 3 ]]; then
    echo "usage: bash growth.sh {populate|measure} FIRST_OBJECT_COUNT LAST_OBJECT_COUNT" >&2
    exit 2
fi
: "${TARGET_CONFIG:?}" "${ENVIRONMENT:?}" "${PRIVATE_STATE:?}" "${RESULTS:?}"
: "${REVISION:?}" "${SCHEMA_REVISION:?}" "${KIT_REVISION:?}" "${POPULATION_WORKERS:?}" "${STUDY_LABEL:?}"
mode=$1
first=$2
last=$3
tiers=(10000 100000 1000000 10000000 100000000)
if [[ $mode != populate && $mode != measure ]] ||
   [[ ! $first =~ ^10{4,8}$ || ! $last =~ ^10{4,8}$ || $first -gt $last ]] ||
   [[ ! $POPULATION_WORKERS =~ ^[1-9][0-9]*$ ]]; then
    echo "Choose populate or measure, increasing tiers from 10000 through 100000000 and a positive writer count." >&2
    exit 2
fi
base=(--config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE"
      --out "$RESULTS" --revision "$REVISION" --schema-revision "$SCHEMA_REVISION"
      --kit-revision "$KIT_REVISION")
if [[ -n ${RELEASE_RECORD:-} ]]; then
    base+=(--release "$RELEASE_RECORD")
fi
for size in "${tiers[@]}"; do
    if ((size < first || size > last)); then continue; fi
    if [[ $mode == populate ]]; then
        printf '%s Growing to %s objects\n' "$(date -u +%FT%TZ)" "$size"
        python -m tapdb_benchmark "${base[@]}" --pool "$POPULATION_WORKERS" \
            --label "$STUDY_LABEL-$size-populate" populate --shape tiered \
            --population-workers "$POPULATION_WORKERS" --size "$size"
    fi
    # Start every measured operation at the same selector offset. The first
    # eight-child root belongs to the original 1,000-object tier at every size.
    for work in W-1/typed W-2/exact W-3/8/32 W-2/rare; do
        printf '%s Measuring %s at %s objects\n' "$(date -u +%FT%TZ)" "$work" "$size"
        python -m tapdb_benchmark "${base[@]}" --pool 16 \
            --label "$STUDY_LABEL-$size-${work//\//-}" closed --size "$size" \
            --clients 16 --offset 765 --work "$work" --telemetry postgres --warm 60 --seconds 300
    done
    printf '%s Completed checkpoint at %s objects\n' "$(date -u +%FT%TZ)" "$size"
    mode=populate
done
