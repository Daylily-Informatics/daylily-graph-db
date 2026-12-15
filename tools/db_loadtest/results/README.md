# TapDB benchmark archive

**Snapshot through 15 December 2026, 08:20 UTC** · [Illustrated report (PDF)](TapDB-benchmarks-2026-12.pdf) · [Performance guide](../../../docs/performance.md) · [Benchmark kit](../README.md)

Choose a study by the question it answers. Each uses synthetic data.
The client version, schema and kit revision can differ, even on the same hardware.

| Question | Study and comparison | Evidence |
| --- | --- | --- |
| What slows down as the database grows? | [Virginia growth](virginia-2026-12/README.md) · 16.0.1.dev4 and 18.0.0 · 10k, 100k, 1M | [Paired changes](virginia-2026-12/comparison.csv) · [Configuration](virginia-2026-12/environment.csv) |
| Does the chosen SQL path benefit from an index? | [Text, JSONB and graph diagnostics](index-2026-12/README.md) · 18.0.0 · 10k and 100k | [Plans](index-2026-12/plan-nodes.csv) · [Latency](index-2026-12/diagnostics.csv) · [Configuration](index-2026-12/environment.csv) |
| How many clients or connections should I try? | [Queues and pools](earlier-2026-12/README.md#concurrency-and-queueing) · 16.0.0 on the smaller Virginia rig | [Measured intervals](earlier-2026-12/aurora-16.csv) · [Minutes](earlier-2026-12/aurora-16-minutes.csv) |
| Did a version change improve throughput? | [Paired read trials and release comparisons](earlier-2026-12/README.md#version-comparisons) · 16.0.0, 16.0.1.dev4 and 17.0.0 | [Six matched runs](earlier-2026-12/aurora-paired.csv) · [Short release trials](earlier-2026-12/aurora-17.csv) |
| How do individual, bulk and outbox writes compare? | [Mutation and delivery costs](earlier-2026-12/README.md#writes-and-delivery) | [Population and delivery](earlier-2026-12/aurora-16-operations.csv) · [Individual and bulk](earlier-2026-12/aurora-17-operations.csv) |
| How long do migration and recovery take? | [Local worker sweeps, backup limits and Aurora rehearsals](earlier-2026-12/README.md#migration-and-recovery) | [Local phases](earlier-2026-12/local-migrations.csv) · [Aurora steps](earlier-2026-12/aurora-migrations.csv) |
| What did the initial capacity studies find? | [Local 14.x and 15.x work](earlier-2026-12/README.md#local-capacity-and-query-trials) · PostgreSQL 16.13 | [Stages](earlier-2026-12/local-stages.csv) · [Operations](earlier-2026-12/local-operations.csv) · [Configuration](earlier-2026-12/local-settings.csv) |

### Compare like with like

- **Growth** used the original 2.1.0 driver on the same runner and writer at different times. **Index diagnostics** used the 2.2.0 driver on a second pair of machines. Do not combine their controls or average the two studies.
- A completed measurement requires a finished workload window. An intermediate population count is a progress observation. The 10M and 100M targets have no comparable windows here.
- Rates use complete successes. Read p95 and p99 alongside partial responses, errors and outstanding work. Empty values mean unavailable or inapplicable. Percentages use underlying recorded values before display rounding.
- These data describe library and database operations. The latest measured client is **18.0.0**. No chart measures 18.0.1 browser rendering, a service rollout or differences between AWS regions.

Use [the publication guide](../PUBLISHING.md) to render each public aggregate
array offline. Join measurements to settings by `run`. Keep private event logs,
target configuration, credentials, object selectors and query literals out
of public reports. Use [matched trials](../MATCHED.md) for upgrade claims.
Use [rank badges](../PUBLISHING.md#ranking-rules) only inside their eligible group.
