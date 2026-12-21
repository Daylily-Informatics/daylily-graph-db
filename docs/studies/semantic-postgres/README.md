# How fast are complete, visible lineage answers on local PostgreSQL?

For these two known paths, fixed SQL had lower median latency in both trial
orders, at both sizes and in both permission scopes. At 384 specimens with
full access, the whole-run medians were **8.30 and 9.45 ms** with fixed SQL
and **20.64 and 23.88 ms** with the semantic API. The public API interprets
versioned service rules and returns additional proof metadata. The fixed
query encodes the route and returns its supporting identities and revisions.

**Decision.** Keep the semantic API for service-defined questions. For a
stable, high-volume path, evaluate a specialized query under the same owner
rules before adopting a stored projection. This study cannot estimate the
projection's refresh cost or its break-even volume.

## Which answers were correct?

Each of 16 proof trials answered 40 impact and 40 provenance requests after
warm-up. All **1,280** matched the independently specified visible endpoints
and evidence. The experiment used real, locally issued objects, two inputs
supporting a single specimen, and a separate received library. A receipt,
shared location or membership in the same run was insufficient to establish
an input. Full access exposed 96 or 384 specimens. The restricted policy
hid one run member and the second support for the corrected case.

**Figure 1. What changes after each committed withdrawal?**

```mermaid
flowchart LR
    subgraph Full["Full visibility"]
      A[Two supports, one specimen] -->|Withdraw first| B[One support, same specimen]
      B -->|Withdraw last| C[No supported specimen]
    end
    subgraph Restricted["Restricted visibility"]
      D[One visible support] -->|Withdraw first| E[No visible specimen]
      E -->|Withdraw hidden input| F[No visible change]
    end
```

Every visible transition had a current answer on the first read. The eight
restricted final withdrawals had no visible change. Their freshness cannot
be measured. Membership remained intact after both corrections in all 16
trials. These are controlled local cases with a fixed caller policy.

## How long did a complete answer take?

Each pair is **first order / reverse order**, in milliseconds. Each cell
reports two independent setups with 40 observations each. The whole-run
query follows four hops. Individual provenance follows five. Timings include
the answer and evidence assembly. Comparison with the independent answer
key occurs outside the timer.

| Specimens | Access | Method | Impact median (ms) | Impact p95 (ms) | Provenance median (ms) | Provenance p95 (ms) |
| ---: | --- | --- | ---: | ---: | ---: | ---: |
| 96 | Full | Fixed SQL | 5.20 / 5.28 | 7.64 / 8.02 | 5.00 / 5.14 | 7.50 / 7.83 |
| 96 | Full | Semantic API | 11.38 / 11.35 | 13.97 / 14.07 | 9.96 / 10.02 | 12.60 / 12.96 |
| 96 | Restricted | Fixed SQL | 5.71 / 5.83 | 9.90 / 9.49 | 5.59 / 5.40 | 8.16 / 14.57 |
| 96 | Restricted | Semantic API | 11.40 / 11.49 | 14.76 / 14.23 | 10.00 / 10.00 | 13.23 / 12.92 |
| 384 | Full | Fixed SQL | 8.30 / 9.45 | 10.06 / 12.09 | 5.05 / 5.90 | 6.81 / 8.22 |
| 384 | Full | Semantic API | 20.64 / 23.88 | 22.86 / 38.78 | 9.67 / 10.52 | 11.21 / 19.22 |
| 384 | Restricted | Fixed SQL | 8.46 / 8.45 | 10.41 / 10.11 | 5.14 / 5.09 | 6.95 / 6.91 |
| 384 | Restricted | Semantic API | 21.23 / 20.71 | 26.73 / 23.27 | 9.77 / 9.71 | 11.71 / 11.26 |

The medians favor fixed SQL consistently. Tail latency varies more. For
example, restricted 96-specimen provenance had a higher fixed SQL p95 than
the semantic API in the second order. Two setups cannot establish an SLO.

## How quickly did a correction become visible?

These 384-specimen observations separate writer apply through commit
acknowledgment from the elapsed time between acknowledgment and the first
complete current read. Each read time bounds visibility from above. There
is one observation per change per setup, with no background polling.

| Access | Method | First commit (ms) | First current read (ms) | Last commit (ms) | Last current read (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| Full | Fixed SQL | 12.29 / 14.82 | 5.33 / 6.19 | 9.29 / 10.03 | 6.29 / 7.27 |
| Full | Semantic API | 14.21 / 15.21 | 10.47 / 10.14 | 9.15 / 9.58 | 4.46 / 4.41 |
| Restricted | Fixed SQL | 11.75 / 12.40 | 5.21 / 5.32 | 9.29 / 8.84 | No visible change |
| Restricted | Semantic API | 14.30 / 14.02 | 4.86 / 4.69 | 8.94 / 9.51 | No visible change |

## What did the warm ID control measure?

Eight separate fixed SQL trials returned 640 identifier sets. At 384
specimens and full access, impact medians were 5.36 / 5.36 ms and provenance
medians were 4.23 / 4.21 ms. These queries omitted proof assembly. The public
semantic API always supplies proof, so its ID-only cell stays unmeasured.

## How can the study be repeated?

Use the [evaluation procedure](../../semantic-evaluation.md) with the
[runner](../../../tools/semantic_evaluation/__main__.py) and
[read implementations](../../../tools/semantic_evaluation/postgres.py)
from this revision. The [aggregate CSV](timings.csv) includes both sizes,
all observations by outcome, nearest-rank percentiles and commit timings.
A blank timing denotes an outcome with no measurable transition.

- PostgreSQL 16.14 on the same host as the Python 3.13.13 client, arm64,
  10 logical CPUs and 32 GiB RAM. Shared buffers were 128 MB and work
  memory was 4 MB. One client, synchronous commit and JIT enabled.
- One isolated local database with native role binding and tenant scope.
  Each invocation issued fresh objects. Database history and cache state
  accumulated across invocations. No cache flush or parallel trials.
- Seed 298307, eight warm-up cycles and 40 measured cycles per trial.
  For order `r1`, run 96 then 384, full then restricted. Within each cell
  run semantic proof, fixed proof and fixed IDs. For order `r2`, reverse
  the entire sequence. Each cycle randomizes question order.
- An initial flat join stalled and was interrupted. The published series
  uses the revised query throughout. It materializes the visible matches
  between hops for one statement only. The interrupted attempt and the
  initial semantic pilot were excluded. There is no measured speedup
  relative to the unfinished query.

**Limits.** PostgreSQL 18.6 passed the separate functional selection of 735
tests. Its performance remains unmeasured. The study did not measure
Aurora, licensed GraphDB, persistent projections, changing permissions,
concurrent load, cross-service latency, disaster recovery or dollar cost.
Keep those decisions open.
