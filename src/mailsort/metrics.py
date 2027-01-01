"""Prometheus metrics, served at GET /metrics beside /health.

Process counts are kept in memory as mailsort works. Recorded values are read from the
database at each request, by queries that share no code with the process counts: the nightly
check compares the two. No label or value may hold anything from a message, rule or folder.
"""

from __future__ import annotations

import time

from prometheus_client import (
    CollectorRegistry, Counter, Gauge, disable_created_metrics, generate_latest,
)

from mailsort.db.database import Database

RUN_STATUSES = ("completed", "error", "failed", "abandoned")
RUN_RESULTS = ("failed", "error", "dry_run", "completed")
PASS_RESULTS = RUN_RESULTS + ("bootstrap", "skipped", "no_run")
AI_RESULTS = ("accepted", "rejected", "unreadable", "failed")

disable_created_metrics()


class ProcessCounts:
    """What this process has counted since it started."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        # Whole seconds, because the database stores run times without a fraction.
        self.started = int(time.time())
        self._passes = Counter(
            "mailsort_passes", "Scheduler passes ended, by result",
            ["result"], registry=self.registry,
        )
        self._last_pass = Gauge(
            "mailsort_last_pass_finished_timestamp_seconds",
            "When a pass that made a run last ended, 0 before the first",
            registry=self.registry,
        )
        self._confirmed = Counter(
            "mailsort_moves_confirmed", "Moves the mail server confirmed",
            registry=self.registry,
        )
        self._refused = Counter(
            "mailsort_moves_refused", "Moves planned in a live run and not confirmed",
            registry=self.registry,
        )
        self._ai_answers = Counter(
            "mailsort_ai_answers", "Requests to the AI for a folder, by result",
            ["result"], registry=self.registry,
        )
        Gauge(
            "mailsort_counts_started_timestamp_seconds",
            "When the process started, from which recorded runs and moves are counted",
            registry=self.registry,
        ).set(self.started)
        for result in PASS_RESULTS:
            self._passes.labels(result)
        for result in AI_RESULTS:
            self._ai_answers.labels(result)

    def pass_ended(self, result: str) -> None:
        self._passes.labels(result).inc()
        if result in RUN_RESULTS:
            self._last_pass.set(time.time())

    def moves_attempted(self, *, planned: int, confirmed: int) -> None:
        self._confirmed.inc(confirmed)
        self._refused.inc(planned - confirmed)

    def ai_answered(self, result: str) -> None:
        self._ai_answers.labels(result).inc()


PROCESS = ProcessCounts()


def run_result(status: str, *, dry_run: bool) -> str:
    """The result of a run that ended with *status*: a failure outranks a dry run."""
    return "dry_run" if dry_run and status == "completed" else status


def render(db_path: str) -> bytes:
    """The whole exposition. Raises if any recorded value cannot be read."""
    return generate_latest(PROCESS.registry) + generate_latest(
        _recorded_values(db_path, PROCESS.started)
    )


def _recorded_values(db_path: str, started: int) -> CollectorRegistry:
    with Database(db_path) as db:
        db.execute("BEGIN")  # one snapshot for every query below
        last_run = db.execute(
            "SELECT CAST(strftime('%s', finished_at) AS INTEGER) AS finished, status, dry_run "
            "FROM runs WHERE trigger = 'scheduler' AND finished_at IS NOT NULL "
            "ORDER BY finished_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        last_move = db.execute(
            "SELECT CAST(strftime('%s', MAX(finished_at)) AS INTEGER) "
            "FROM runs WHERE emails_moved > 0"
        ).fetchone()[0]
        finished_runs = db.execute(
            "SELECT CASE WHEN status IN ('failed', 'error') THEN status "
            "            WHEN dry_run THEN 'dry_run' ELSE status END AS result, "
            "       COUNT(*) AS runs, SUM(emails_moved) AS moved "
            "FROM runs WHERE trigger = 'scheduler' "
            "  AND status IN ('failed', 'error', 'completed') "
            "  AND finished_at >= datetime(?, 'unixepoch') "
            "GROUP BY result",
            (started,),
        ).fetchall()
        last_rule = db.execute(
            "SELECT CAST(strftime('%s', MAX(created_at)) AS INTEGER) "
            "FROM rules WHERE source = 'auto'"
        ).fetchone()[0]

    registry = CollectorRegistry()

    def gauge(name: str, text: str, labels: tuple[str, ...] = ()) -> Gauge:
        return Gauge(name, text, labels, registry=registry)

    gauge(
        "mailsort_last_run_finished_timestamp_seconds", "When the last scheduled run finished",
    ).set(last_run["finished"] if last_run else 0)
    status = gauge(
        "mailsort_last_run_status", "1 for the last scheduled run's status", ("status",),
    )
    for name in RUN_STATUSES:
        status.labels(name).set(bool(last_run) and last_run["status"] == name)
    gauge(
        "mailsort_last_run_dry_run", "1 if the last scheduled run was a dry run",
    ).set(bool(last_run) and bool(last_run["dry_run"]))
    gauge(
        "mailsort_last_move_timestamp_seconds", "When a run last moved mail, 0 if never",
    ).set(last_move or 0)
    runs = gauge(
        "mailsort_recorded_runs",
        "Scheduled runs finished since the process started, by result", ("result",),
    )
    for result in RUN_RESULTS:
        runs.labels(result).set(0)
    for row in finished_runs:
        runs.labels(row["result"]).set(row["runs"])
    gauge(
        "mailsort_recorded_moves", "Messages moved by the scheduled runs counted",
    ).set(sum(row["moved"] for row in finished_runs))
    gauge(
        "mailsort_last_automatic_rule_timestamp_seconds",
        "When mailsort last made a rule by itself, 0 if never",
    ).set(last_rule or 0)
    return registry
