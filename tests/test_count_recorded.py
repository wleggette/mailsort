"""The count program prints what GET /metrics records, and nothing else (TOOL-605, V7 and V9).

    uv run --extra dev pytest tests/test_count_recorded.py -v
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from mailsort import count_recorded
from metrics_helpers import OLD, Service
from test_metrics import EVERY_SERIES

WORD = "Quixwort"
RECORDED = {s for s in EVERY_SERIES if s.startswith((
    "mailsort_last_run_", "mailsort_last_move_", "mailsort_recorded_",
    "mailsort_last_automatic_rule_",
))}


@pytest.fixture
def service(tmp_path, monkeypatch):
    s = Service(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(
        f"db_path: {s.cfg.db_path}\n"
        f"scheduler:\n  health_check_port: {s.server.server_address[1]}\n"
    )
    monkeypatch.chdir(tmp_path)
    yield s
    s.stop()


def add_run(service, run_id, status, finished, *, trigger="scheduler", moved=0, dry_run=0):
    service.sql(
        "INSERT INTO runs (run_id, started_at, finished_at, status, trigger, emails_moved, "
        "dry_run, error_summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        run_id, OLD, finished, status, trigger, moved, dry_run, WORD)


def add_rule(service, source, created, active=1):
    service.sql(
        "INSERT INTO rules (rule_type, condition_value, target_folder_path, source, created_at, "
        "active) VALUES ('exact_sender', ?, ?, ?, ?, ?)", WORD, WORD, source, created, active)


def printed(capsys) -> dict[str, float]:
    capsys.readouterr()
    assert count_recorded.main() == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert WORD not in out
    lines = [line.rsplit(" ", 1) for line in out.splitlines()]
    assert len(lines) == len(RECORDED)
    return {name: float(value) for name, value in lines}


def published(service) -> dict[str, float]:
    return {k: v for k, v in service.read().items() if k in RECORDED}


def test_empty_record(service, capsys):
    service.sql("DELETE FROM runs")
    assert printed(capsys) == published(service) == dict.fromkeys(RECORDED, 0)


def test_every_value_equals_the_metrics(service, capsys):
    now = service.sql("SELECT datetime('now', '+1 seconds')")[0][0]
    later = service.sql("SELECT datetime('now', '+9 seconds')")[0][0]
    add_run(service, "before", "completed", "2026-02-02 02:02:02", moved=50)
    add_run(service, "c1", "completed", now, moved=3)
    add_run(service, "c2", "completed", now, moved=4)
    add_run(service, "e", "error", now, moved=1)
    add_run(service, "f", "failed", now, dry_run=1)
    add_run(service, "a", "abandoned", now)
    add_run(service, "d", "completed", now, dry_run=1)  # the last, by row, of its second
    add_run(service, "by-hand", "completed", later, trigger="cli", moved=8)
    add_run(service, "unfinished", "running", None)
    add_rule(service, "auto", "2026-03-03 03:03:03", active=0)
    add_rule(service, "auto", "2026-03-02 03:03:03")
    for source in ("manual", "bootstrap", "llm_suggested"):
        add_rule(service, source, "2026-04-04 04:04:04")

    values = printed(capsys)
    assert values == published(service)
    assert values['mailsort_recorded_runs{result="completed"}'] == 2
    assert values['mailsort_recorded_runs{result="dry_run"}'] == 1
    assert values['mailsort_recorded_runs{result="error"}'] == 1
    assert values['mailsort_recorded_runs{result="failed"}'] == 1
    assert values["mailsort_recorded_moves"] == 8
    assert values["mailsort_last_run_dry_run"] == 1
    assert values['mailsort_last_run_status{status="completed"}'] == 1
    assert values["mailsort_last_automatic_rule_timestamp_seconds"] == 1772506983
    assert values["mailsort_last_move_timestamp_seconds"] > time.time() + 3


def test_the_database_is_opened_read_only(service):
    db = count_recorded._open(service.cfg.db_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM runs")
    db.close()


@pytest.mark.parametrize("fault", ["config", "database", "time", "metrics"])
def test_a_fault_is_named_without_its_text(service, capsys, fault):
    if fault == "config":
        Path("config.yaml").write_text(f"db_path: [{WORD}")
    elif fault == "database":
        service.sql(f"ALTER TABLE rules RENAME TO {WORD}")
    elif fault == "time":
        add_run(service, "r", "completed", WORD)
    else:
        service.server.shutdown()
        service.server.server_close()
    capsys.readouterr()
    assert count_recorded.main() == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("could not count the recorded values: ")
    assert WORD not in err


def test_a_missing_database_is_not_created(service, capsys, tmp_path):
    config = Path("config.yaml")
    config.write_text(config.read_text().replace("mailsort.db", "absent.db"))
    assert count_recorded.main() == 1
    assert not (tmp_path / "absent.db").exists()
