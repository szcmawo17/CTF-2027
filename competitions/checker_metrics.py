"""Queue timings from existing job timestamps, also used in the load drill."""
from math import ceil


def _milliseconds(delta):
    return round(delta.total_seconds() * 1000)


def percentile95(samples):
    if samples:
        return sorted(samples)[ceil(len(samples) * .95) - 1]
    return None


def phase_metrics(rows):
    waits, lengths, margins = [], [], []
    changes = []
    for row in rows:
        started, finished = row["started_at"], row["finished_at"]
        if started:
            waits.append(_milliseconds(started - row["created_at"]))
        if started and finished and row["state"] == "done":
            lengths.append(_milliseconds(finished - started))
            margins.append(_milliseconds(row["deadline"] - finished))
            if started < finished:
                changes.extend(((started, 1), (finished, -1)))
    active = peak = 0
    for _, delta in sorted(changes):
        active += delta
        peak = max(peak, active)
    return {
        "jobs": len(rows),
        "done": sum(row["state"] == "done" for row in rows),
        "expired": sum(row["state"] == "expired" for row in rows),
        "retries": sum(max(0, row["attempts"] - 1) for row in rows),
        "wait_p95_ms": percentile95(waits),
        "attempt_p95_ms": percentile95(lengths),
        "min_margin_ms": min(margins, default=None),
        "peak": peak,
    }


def queue_metrics(jobs):
    groups = {"install": [], "checks": []}
    for row in jobs.values("operation", "state", "attempts", "created_at", "started_at", "finished_at", "deadline"):
        groups["install" if row["operation"] == "put_flag" else "checks"].append(row)
    return {key: phase_metrics(rows) for key, rows in groups.items() if rows}
