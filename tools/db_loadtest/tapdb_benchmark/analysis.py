"""Reduce intended, worker and terminal times independently using nearest ranks."""

import gzip
import json
from array import array
from collections import Counter, defaultdict
from contextlib import ExitStack
from itertools import chain
from math import ceil
from statistics import median

FIELDS = (
    "total",
    "queue",
    "delay",
    "service",
    "checkout",
    "context",
    "close",
    "sql",
    "lock_sql",
    "stmts",
    "context_stmts",
    "flushes",
    "new_orm_rows",
    "dirty_orm_rows",
    "rows",
    "edge_rows",
    "items",
    "nodes",
    "edges",
    "bytes",
    "serialization_ms",
    "targets",
)


def percentiles(a):
    if not a:
        return []
    ordered = sorted(a)
    return [round(ordered[ceil(q * len(ordered)) - 1], 4) for q in (0.50, 0.95, 0.99)]


class Window:
    def __init__(self):
        self.counts = Counter()
        self.outcomes = Counter()
        self.partial_reasons = Counter()
        self.values = defaultdict(lambda: array("d"))

    def add(self, field, row, full=False):
        self.counts[field] += 1
        good = row["result"] == "ok" and not row.get("partial")
        if field == "intended":
            self.outcomes[row["result"]] += 1
            if row["result"] == "ok" and row.get("partial"):
                self.counts["partial"] += 1
                self.partial_reasons.update(row["partial_reasons"])
                self.values["partial_ms"].append(row["total"])
            self.counts["connects"] += row.get("connects", 0)
            self.counts["created"] += row.get("created", 0)
            self.counts["existing"] += row.get("existing", 0)
            if row["result"] != "ok":
                self.values["nonuseful_ms"].append(row["total"])
            elif not good:
                return
            elif not full:
                self.values["total"].append(row["total"])
            else:
                for key in FIELDS:
                    if (
                        key in row
                        or row.get("caller_sql_metrics", True)
                        and key
                        in (
                            "lock_sql",
                            "context_stmts",
                            "sql",
                            "rows",
                            "stmts",
                        )
                    ):
                        self.values[key].append(row.get(key, 0))
        elif field == "end":
            self.counts["useful"] += int(good)
        elif field == "started":
            self.counts["unexpected"] += int(row["result"] not in ("ok", "conflict"))

    def export(self, seconds):
        c = self.counts
        return dict(
            seconds=seconds,
            offers=c["intended"],
            started=c["started"],
            terminal=c["end"],
            useful=c["useful"],
            goodput=round(c["useful"] / seconds, 4),
            partial=c["partial"],
            partial_reasons=dict(self.partial_reasons),
            connects=c["connects"],
            unexpected=c["unexpected"],
            created=c["created"],
            existing=c["existing"],
            backlog_delta=c["intended"] - c["end"],
            outcomes=dict(self.outcomes),
            **{k: percentiles(v) for k, v in self.values.items()},
        )


def summarize(path, origin, rates, warm, duration, mixed):
    width = warm + duration
    count = len(rates)
    whole = [Window() for _ in rates]
    halves = [[Window(), Window()] for _ in rates]
    minutes = defaultdict(Window)
    by_op = defaultdict(Window)
    errors = Counter()
    conflicts = 0
    paths = path if isinstance(path, list) else [path]
    with ExitStack() as stack:
        # Workers use a common origin. Assign each event to a time window before
        # taking percentiles, regardless of which stream contains it.
        streams = [
            stack.enter_context(gzip.open(p, "rt", encoding="utf-8")) for p in paths
        ]
        for line in chain.from_iterable(streams):
            ev = json.loads(line)
            if ev["result"] == "conflict":
                conflicts += 1
            elif ev["result"] != "ok":
                errors[ev["result"]] += 1
            for field in ("intended", "started", "end"):
                delta = ev[field] - origin
                phase = ev["stage"] if field == "intended" else int(delta // width)
                if phase < 0 or phase >= count:
                    continue
                offset = delta - phase * width
                minute = min(ceil(width / 60) - 1, max(0, int(offset // 60)))
                minutes[phase, minute].add(field, ev)
                if offset < warm:
                    continue
                whole[phase].add(field, ev, full=True)
                halves[phase][int(offset >= warm + duration / 2)].add(field, ev)
                if mixed:
                    by_op[phase, ev["op"]].add(field, ev)
    backlog = 0
    stages = []
    for k, rate in enumerate(rates):
        row = whole[k].export(duration)
        row.update(
            rate=rate, halves=[b.export(duration / 2) for b in halves[k]], minutes=[]
        )
        for minute in range(ceil(width / 60)):
            note = minutes[k, minute].export(min(60, width - minute * 60))
            backlog += note["backlog_delta"]
            note["unfinished"] = backlog
            row["minutes"].append(note)
        row["unfinished"] = backlog
        row["components"] = {
            op: b.export(duration) for (phase, op), b in by_op.items() if phase == k
        }
        stages.append(row)
    return dict(
        intervals=stages,
        errors_including_warmup=dict(errors),
        conflicts_including_warmup=conflicts,
    )


def findings(stages, warm, seconds):
    """Original study criteria. Queue growth remains visible even with no formal onset."""
    out = {"latency": None, "capacity": None, "recovery_s": None}
    base = stages[0]
    if len(stages) < 2 or not base.get("total"):
        return out
    ref = base["total"][1]

    def slow(row):
        return all(
            half.get("total") and half["total"][1] >= 2 * ref for half in row["halves"]
        )

    def loss(row):
        return all(
            half["started"]
            and (
                (half["useful"] < 0.95 * half["started"] and half["backlog_delta"] > 0)
                or half["unexpected"] >= 0.01 * half["started"]
            )
            for half in row["halves"]
        )

    down = stages[-1]["rate"] == base["rate"]
    ascending = stages[:-1] if down else stages
    for k in range(1, len(ascending)):
        bracket = [stages[k - 1]["rate"], stages[k]["rate"]]
        if (
            out["latency"] is None
            and k + 1 < len(ascending)
            and slow(stages[k])
            and slow(stages[k + 1])
        ):
            out["latency"] = bracket
        if out["capacity"] is None and loss(stages[k]):
            out["capacity"] = bracket
    if down and not warm % 60 and not seconds % 60 and warm + seconds >= 120:
        reference = base["minutes"][int(warm // 60) :]
        values = [m["total"][1] for m in reference if m.get("total")]
        if not values:
            return out
        center = median(values)
        lower = min(m["unfinished"] for m in reference)
        upper = max(m["unfinished"] for m in reference)
        out.update(minute_median_p95_ms=center, reference_backlog=[lower, upper])
        previous = False
        for i, m in enumerate(stages[-1]["minutes"]):
            stable = (
                bool(m.get("total"))
                and abs(m["total"][1] - center) <= 0.2 * center
                and lower <= m["unfinished"] <= upper
            )
            if stable and previous:
                out["recovery_s"] = (i + 1) * 60
                break
            previous = stable
    return out
