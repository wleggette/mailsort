"""GET /metrics never holds text from mail, rules or folders (plan TOOL-605, test V5).

    uv run --extra dev pytest tests/test_metrics_privacy.py -v
"""

from __future__ import annotations

import pytest

from metrics_helpers import Service, folder_answer
from test_metrics import EVERY_SERIES

WORD = "Quixwort"

# The text columns the metrics read. They hold fixed words and times.
READ_BY_METRICS = {
    "runs": {"status", "trigger", "finished_at"},
    "rules": {"source", "created_at"},
}

# Every other text column, which the test fills with WORD. A new column goes in one of the two.
HOLDS_THE_WORD = {
    "schema_version": {"applied_at"},
    "contacts": {"email_address", "display_name", "relationship", "fastmail_uid", "refreshed_at"},
    "folder_descriptions": {"folder_path", "description", "source", "generated_at", "updated_at"},
    "inbox_snapshot": {"email_id", "run_id", "captured_at"},
    "learner_state": {"key", "value"},
    "runs": {"run_id", "started_at", "error_summary"},
    "rules": {"rule_type", "condition_value", "target_folder_path", "target_folder_id",
              "last_relevant_at", "updated_at"},
    "audit_log": {"run_id", "email_id", "thread_id", "from_address", "from_domain", "subject",
                  "list_id", "source_folder", "target_folder", "classification_source",
                  "llm_reasoning", "skip_reason", "created_at", "email_received_at"},
    "sessions": {"id", "email", "name", "picture_url", "user_agent", "ip_address", "created_at",
                 "expires_at"},
}

NOT_TEXT = ("INTEGER", "REAL", "BOOLEAN")


@pytest.fixture
def service(tmp_path, monkeypatch):
    s = Service(tmp_path, monkeypatch, folders=(WORD, "Orders"))
    yield s
    s.stop()


def columns(service) -> dict[str, dict[str, str]]:
    tables = service.sql("SELECT name FROM sqlite_master WHERE type = 'table' "
                         "AND name NOT LIKE 'sqlite_%'")
    return {
        t["name"]: {c["name"]: c["type"] for c in service.sql(f"PRAGMA table_info({t['name']})")}
        for t in tables
    }


def fill(service) -> None:
    """Add a row to each table with WORD in every text column the metrics do not read."""
    service.db.execute("PRAGMA foreign_keys = OFF")
    service.db.execute("PRAGMA ignore_check_constraints = ON")
    now = service.sql("SELECT datetime('now')")[0][0]
    read = {"status": "completed", "trigger": "scheduler", "source": "auto",
            "finished_at": now, "created_at": now}
    for table, types in columns(service).items():
        row = {}
        for name, kind in types.items():
            if name in HOLDS_THE_WORD[table]:
                row[name] = WORD
            elif name in READ_BY_METRICS.get(table, ()):
                row[name] = read[name]
            else:
                row[name] = 77
        service.sql(f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) "
                    f"VALUES ({', '.join('?' * len(row))})", *row.values())


def test_every_text_column_is_in_one_group(service):
    text = {
        (table, name) for table, types in columns(service).items()
        for name, kind in types.items() if kind not in NOT_TEXT
    }
    read = {(t, c) for t, names in READ_BY_METRICS.items() for c in names}
    filled = {(t, c) for t, names in HOLDS_THE_WORD.items() for c in names}
    assert read & filled == set()
    assert read | filled == text


def test_no_stored_text_is_published(service):
    fill(service)
    code, headers, body = service.get()
    assert code == 200
    assert WORD.lower() not in (headers + body).lower()
    values = service.read()
    assert set(values) == EVERY_SERIES
    assert values["mailsort_recorded_moves"] == 77  # the filled run was read


def test_no_text_of_a_pass_is_published(service):
    """Mail, folders and AI answers that hold WORD pass through the process counts."""
    service.inbox(f"{WORD}1", f"{WORD}2", sender=f"{WORD}@{WORD}.example", subject=WORD)
    service.ai.messages.create.side_effect = [folder_answer(WORD), folder_answer(f"{WORD}/None")]
    service.one_pass()
    service.inbox(f"{WORD}3")
    service.mail.get_emails.side_effect = RuntimeError(WORD)
    service.one_pass()
    code, headers, body = service.get()
    assert code == 200
    assert WORD.lower() not in (headers + body).lower()
    values = service.read()
    assert set(values) == EVERY_SERIES
    assert values['mailsort_ai_answers_total{result="accepted"}'] == 1
    assert values['mailsort_ai_answers_total{result="rejected"}'] == 1
    assert values['mailsort_passes_total{result="failed"}'] == 1


@pytest.mark.parametrize("table", ["runs", "rules"])
def test_failed_database_read_gives_500_and_no_body(service, table):
    service.sql(f"ALTER TABLE {table} RENAME TO {table}_{WORD}")
    code, headers, body = service.get()
    assert code == 500
    assert body == ""
    assert WORD.lower() not in headers.lower()
