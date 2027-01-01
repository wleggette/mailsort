"""Print the values mailsort's metrics should hold, counted again from the database.

Run in mailsort's container, to compare with Prometheus (TOOL-605, test V9):

    python -m mailsort.count_recorded

The database is opened read only. The output is one line per recorded value, named as its
series is, and holds counts, statuses and times only. An error is named by its type, because
its text could quote the configuration or a row. The counting shares no code with metrics.py.
"""

from __future__ import annotations

import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml

STATUSES = ("completed", "error", "failed", "abandoned")
RESULTS = ("failed", "error", "dry_run", "completed")


def _open(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)


def _counts_started(port: int) -> float:
    """The time from which the running service counts runs and moves."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10) as answer:
        for line in answer.read().decode().splitlines():
            name, _, value = line.partition(" ")
            if name == "mailsort_counts_started_timestamp_seconds":
                return float(value)
    raise LookupError


def _seconds(stored: str) -> int:
    moment = datetime.strptime(stored, "%Y-%m-%d %H:%M:%S")
    return int(moment.replace(tzinfo=timezone.utc).timestamp())


def _count(db: sqlite3.Connection, started: float) -> dict[str, int]:
    db.execute("BEGIN")  # both tables as they were at one moment
    runs = db.execute(
        "SELECT trigger, status, dry_run, emails_moved, finished_at FROM runs ORDER BY rowid"
    ).fetchall()
    rules = db.execute("SELECT source, created_at FROM rules").fetchall()

    last_finished, last_status, last_dry_run, last_move, moves = 0, None, 0, 0, 0
    results = dict.fromkeys(RESULTS, 0)
    for trigger, status, dry_run, moved, stored in runs:
        if stored is None:
            continue
        finished = _seconds(stored)
        if moved > 0:
            last_move = max(last_move, finished)
        if trigger != "scheduler":
            continue
        if finished >= last_finished:
            last_finished, last_status, last_dry_run = finished, status, dry_run
        if finished >= started and status != "abandoned":
            results["dry_run" if status == "completed" and dry_run else status] += 1
            moves += moved

    return {
        "mailsort_last_run_finished_timestamp_seconds": last_finished,
        **{f'mailsort_last_run_status{{status="{s}"}}': int(s == last_status) for s in STATUSES},
        "mailsort_last_run_dry_run": int(bool(last_dry_run)),
        "mailsort_last_move_timestamp_seconds": last_move,
        **{f'mailsort_recorded_runs{{result="{r}"}}': results[r] for r in RESULTS},
        "mailsort_recorded_moves": moves,
        "mailsort_last_automatic_rule_timestamp_seconds": max(
            (_seconds(created) for source, created in rules if source == "auto"), default=0),
    }


def main() -> int:
    try:
        config = yaml.safe_load(Path("config.yaml").read_text()) or {}
        port = (config.get("scheduler") or {}).get("health_check_port", 8025)
        db = _open(config.get("db_path", "data/mailsort.db"))
        try:
            values = _count(db, _counts_started(port))
        finally:
            db.close()
    except Exception as e:
        print(f"could not count the recorded values: {type(e).__name__}", file=sys.stderr)
        return 1
    for name, value in values.items():
        print(name, value)
    return 0


if __name__ == "__main__":
    sys.exit(main())
