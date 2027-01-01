"""Every mailsort failure changes the metric that reports it (plan TOOL-605, test V1).

    uv run --extra dev pytest tests/test_metrics.py -v
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mailsort.orchestrator import _acquire_run_lock, _release_run_lock, run_classification_pass
from mailsort.jmap.client import JMAPClient, JMAPError
from mailsort.jmap.mailbox_tree import MailboxTree
from metrics_helpers import OLD, OLD_SECONDS, Service, ai_answer, folder_answer, series

LAST_RUN = "mailsort_last_run_finished_timestamp_seconds"
LAST_MOVE = "mailsort_last_move_timestamp_seconds"
LAST_PASS = "mailsort_last_pass_finished_timestamp_seconds"
LAST_RULE = "mailsort_last_automatic_rule_timestamp_seconds"
DRY_RUN = "mailsort_last_run_dry_run"
RECORDED_MOVES = "mailsort_recorded_moves"
CONFIRMED = "mailsort_moves_confirmed_total"
REFUSED = "mailsort_moves_refused_total"
STARTED = "mailsort_counts_started_timestamp_seconds"

STATUSES = ("completed", "error", "failed", "abandoned")
RUN_RESULTS = ("failed", "error", "dry_run", "completed")
PASS_RESULTS = RUN_RESULTS + ("bootstrap", "skipped", "no_run")
AI_RESULTS = ("accepted", "rejected", "unreadable", "failed")

EVERY_SERIES = (
    {LAST_RUN, LAST_MOVE, LAST_PASS, LAST_RULE, DRY_RUN, RECORDED_MOVES, CONFIRMED, REFUSED, STARTED}
    | {series("mailsort_last_run_status", status=s) for s in STATUSES}
    | {series("mailsort_recorded_runs", result=r) for r in RUN_RESULTS}
    | {series("mailsort_passes_total", result=r) for r in PASS_RESULTS}
    | {series("mailsort_ai_answers_total", result=r) for r in AI_RESULTS}
)


@pytest.fixture
def service(tmp_path, monkeypatch):
    s = Service(tmp_path, monkeypatch)
    yield s
    s.stop()


def counted(values: dict[str, float], name: str) -> dict[str, float]:
    """The non-zero values of a labelled metric, by label value."""
    return {
        k.split('"')[1]: v for k, v in values.items() if k.startswith(name + "{") and v
    }


def passes(values):
    return counted(values, "mailsort_passes_total")


def recorded(values):
    return counted(values, "mailsort_recorded_runs")


def status(values):
    return counted(values, "mailsort_last_run_status")


def answers(values):
    return counted(values, "mailsort_ai_answers_total")


def seconds(stored: str) -> float:
    return datetime.strptime(stored, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


# ------------------------------------------------------------------
# Before the first pass, and a normal run
# ------------------------------------------------------------------

def test_every_series_exists_at_0_before_the_first_pass(service):
    values = service.read()
    assert set(values) == EVERY_SERIES
    assert time.time() - 60 < values.pop(STARTED) <= time.time()
    assert set(values.values()) == {0}


def test_normal_run_publishes_its_own_time_moves_and_status(service):
    service.sql("INSERT INTO runs (run_id, started_at, finished_at, status, trigger, emails_moved) "
                "VALUES ('old', ?, ?, 'failed', 'scheduler', 9)", OLD, OLD)
    service.inbox("m1", "m2")
    service.one_pass()
    values = service.read()

    row = service.sql("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1")[0]
    assert values[LAST_RUN] == seconds(row["finished_at"])
    assert values[LAST_MOVE] == seconds(row["finished_at"])
    assert abs(values[LAST_RUN] - time.time()) < 60
    assert abs(values[LAST_PASS] - values[LAST_RUN]) < 60
    assert values[RECORDED_MOVES] == values[CONFIRMED] == 2
    assert values[REFUSED] == 0
    assert values[DRY_RUN] == 0
    assert status(values) == {"completed": 1}
    assert recorded(values) == passes(values) == {"completed": 1}


def test_run_that_moves_nothing_leaves_the_last_move_time(service):
    service.sql("INSERT INTO runs (run_id, started_at, finished_at, status, trigger, emails_moved) "
                "VALUES ('old', ?, ?, 'completed', 'scheduler', 9)", OLD, OLD)
    service.one_pass()
    values = service.read()
    assert values[LAST_RUN] > OLD_SECONDS
    assert values[LAST_MOVE] == OLD_SECONDS


def test_run_started_by_hand_is_not_counted_as_scheduled(service):
    tree = MailboxTree.build(service.mail.get_all_mailboxes())
    run_classification_pass(service.cfg, service.db, service.mail, tree, trigger="cli")
    values = service.read()
    assert values[LAST_RUN] == 0
    assert recorded(values) == {}


# ------------------------------------------------------------------
# Failures of a run
# ------------------------------------------------------------------

def test_exception_in_a_run_is_a_failed_run_and_pass(service):
    service.inbox("m1")
    service.mail.get_emails.side_effect = RuntimeError("broken")
    service.one_pass()
    values = service.read()
    assert status(values) == {"failed": 1}
    assert recorded(values) == {"failed": 1}
    assert passes(values) == {"failed": 1}
    assert values[LAST_PASS] > 0


def test_failed_move_request_is_an_error_and_refuses_every_move(service):
    service.inbox("m1", "m2")
    service.mail.move_emails.side_effect = ConnectionError("down")
    service.one_pass()
    values = service.read()
    assert status(values) == {"error": 1}
    assert recorded(values) == passes(values) == {"error": 1}
    assert values[REFUSED] == 2
    assert values[CONFIRMED] == values[RECORDED_MOVES] == 0


def test_move_the_server_refuses_is_counted(service):
    service.inbox("m1", "m2", "m3")
    service.mail.move_emails.side_effect = None
    service.mail.move_emails.return_value = {"m1": True, "m2": False, "m3": False}
    service.one_pass()
    values = service.read()
    assert values[REFUSED] == 2
    assert values[CONFIRMED] == values[RECORDED_MOVES] == 1
    assert passes(values) == {"completed": 1}


def test_mail_the_ai_leaves_in_the_inbox_is_not_a_refused_move(service):
    service.inbox("m1")
    service.ai.messages.create.return_value = folder_answer("INBOX", 0.99)
    service.one_pass()
    values = service.read()
    assert answers(values) == {"accepted": 1}
    assert values[REFUSED] == 0


def test_read_only_token_is_a_dry_run(service):
    service.inbox("m1")
    service.mail.is_read_only = True
    service.one_pass()
    values = service.read()
    assert values[DRY_RUN] == 1
    assert recorded(values) == passes(values) == {"dry_run": 1}
    assert values[REFUSED] == 0


@pytest.mark.parametrize("read_only, flag", [(False, 0), (True, 1)], ids=["live", "dry_run"])
def test_unreadable_inbox_is_an_error(service, read_only, flag):
    service.mail.is_read_only = read_only
    service.mail.query_inbox_emails.side_effect = ConnectionError("down")
    service.one_pass()
    values = service.read()
    assert status(values) == {"error": 1}
    assert recorded(values) == passes(values) == {"error": 1}
    assert values[DRY_RUN] == flag


def test_inbox_read_at_the_second_attempt_is_not_an_error(service):
    service.inbox("m1")
    service.mail.query_inbox_emails.side_effect = [ConnectionError("down"), ["m1"]]
    service.one_pass()
    values = service.read()
    assert status(values) == {"completed": 1}
    assert passes(values) == {"completed": 1}
    assert values[CONFIRMED] == 1


def _server_answers_email_get_with(service, *answers) -> None:
    """Read the messages through the real JMAPClient.get_emails."""
    client = JMAPClient("test-token", "http://test")
    client._session = MagicMock()
    client.call = MagicMock(side_effect=answers)
    service.mail.get_emails.side_effect = client.get_emails


REJECTED = JMAPError("g1", "invalidArguments")


def _email_get(*emails: dict) -> dict:
    return {"methodResponses": [["Email/get", {"list": list(emails)}, "g1"]]}


@pytest.mark.parametrize("read_only, flag", [(False, 0), (True, 1)], ids=["live", "dry_run"])
def test_listed_mail_that_cannot_be_read_is_an_error(service, read_only, flag):
    service.inbox("m1", "m2")
    service.mail.is_read_only = read_only
    _server_answers_email_get_with(service, REJECTED, REJECTED, REJECTED)
    service.one_pass()
    values = service.read()
    assert status(values) == {"error": 1}
    assert recorded(values) == passes(values) == {"error": 1}
    assert values[DRY_RUN] == flag


def _user_moves_everything_to_orders(service) -> None:
    """Also set the runs so far 15 minutes back, as times are stored in whole seconds."""
    service.sql("UPDATE runs SET started_at = datetime(started_at, '-15 minutes')")
    service.inbox()
    read = service.mail.get_emails.side_effect
    service.mail.get_emails.side_effect = lambda ids, *a, **kw: [
        email.model_copy(update={"mailbox_ids": {"mb-Orders": True}}) for email in read(ids)
    ]


def _learned_sorts(service) -> list[tuple[str, str]]:
    return [tuple(r) for r in service.sql(
        "SELECT email_id, target_folder FROM audit_log WHERE classification_source = 'manual'")]


def _last_status(service) -> str:
    return service.sql("SELECT status FROM runs ORDER BY rowid DESC LIMIT 1")[0][0]


def test_mail_sorted_by_hand_after_a_rejected_run_is_learned(service):
    service.inbox("m1")
    service.mail.get_emails.side_effect = REJECTED
    service.one_pass()
    assert _last_status(service) == "error"

    _user_moves_everything_to_orders(service)
    service.one_pass()
    assert _learned_sorts(service) == [("m1", "Orders")]


def test_mail_sorted_by_hand_after_an_unlisted_run_is_learned(service):
    """A run that cannot list the inbox stores no snapshot, so the one before it is used."""
    service.inbox("m1")
    service.mail.get_emails.side_effect = REJECTED
    service.one_pass()
    service.sql("UPDATE runs SET started_at = datetime(started_at, '-15 minutes')")
    service.mail.query_inbox_emails.side_effect = REJECTED
    service.one_pass()
    assert _last_status(service) == "error"
    assert _learned_sorts(service) == []

    _user_moves_everything_to_orders(service)
    service.one_pass()
    assert _learned_sorts(service) == [("m1", "Orders")]


def test_snapshot_of_a_run_whose_move_request_failed_is_not_used(service):
    service.cfg.scheduler.max_batch_size = 1  # the other message is only in the snapshot
    service.inbox("m1", "m2")
    service.mail.move_emails.side_effect = REJECTED
    service.one_pass()
    assert _last_status(service) == "error"
    (processed,) = [r[0] for r in service.sql("SELECT email_id FROM audit_log")]

    _user_moves_everything_to_orders(service)
    service.one_pass()
    assert {i for i, _ in _learned_sorts(service)} <= {processed}


def test_mail_read_with_fewer_properties_is_not_an_error(service):
    """A token may refuse the header properties at every run, and the mail is still read."""
    service.inbox("m1")
    email = service.mail.get_emails(["m1"])[0].model_dump(mode="json", by_alias=True)
    _server_answers_email_get_with(service, REJECTED, REJECTED, _email_get(email))
    service.one_pass()
    values = service.read()
    assert passes(values) == {"completed": 1}
    assert values[CONFIRMED] == 1


def test_mail_that_left_the_inbox_before_it_was_read_is_not_an_error(service):
    service.inbox("m1")
    _server_answers_email_get_with(service, _email_get())
    service.one_pass()
    assert passes(service.read()) == {"completed": 1}


# ------------------------------------------------------------------
# Passes that make no run
# ------------------------------------------------------------------

def _mail_server_down(service, monkeypatch):
    service.mail.get_all_mailboxes.side_effect = ConnectionError("down")


def _disk_full(service, monkeypatch):
    def refuse(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr("mailsort.orchestrator.AuditWriter.start_run", refuse)


def _database_will_not_open(service, monkeypatch):
    def refuse(path):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr("mailsort.scheduler.Database", refuse)


def _lock_file_will_not_open(service, monkeypatch):
    def refuse(path):
        raise PermissionError("mailsort.run.lock")
    monkeypatch.setattr("mailsort.scheduler._acquire_run_lock", refuse)


@pytest.mark.parametrize("fault", [
    _mail_server_down, _disk_full, _database_will_not_open, _lock_file_will_not_open,
])
def test_pass_that_writes_no_row_is_counted_as_no_run(service, monkeypatch, fault):
    service.sql("INSERT INTO runs (run_id, started_at, finished_at, status, trigger) "
                "VALUES ('old', ?, ?, 'completed', 'scheduler')", OLD, OLD)
    fault(service, monkeypatch)
    try:
        service.one_pass()
    except (sqlite3.OperationalError, PermissionError):
        pass  # apscheduler logs what leaves the job, and runs the next pass
    values = service.read()
    assert passes(values) == {"no_run": 1}
    assert values[LAST_PASS] == 0
    assert values[LAST_RUN] == OLD_SECONDS
    assert recorded(values) == {}


def test_pass_that_finds_the_lock_held_is_skipped(service):
    fd = _acquire_run_lock(service.cfg.db_path)
    try:
        service.one_pass()
    finally:
        _release_run_lock(fd)
    values = service.read()
    assert passes(values) == {"skipped": 1}
    assert values[LAST_PASS] == 0


def test_pass_that_builds_the_first_rules_is_a_bootstrap(service):
    service.sql("DELETE FROM runs")
    service.one_pass()
    values = service.read()
    assert passes(values) == {"bootstrap": 1}
    assert values[LAST_PASS] == values[LAST_RUN] == 0


def test_run_cut_short_is_abandoned_and_has_no_result(service):
    service.sql("INSERT INTO runs (run_id, started_at, status, trigger) "
                "VALUES ('cut', ?, 'running', 'scheduler')", OLD)
    service.mail.get_all_mailboxes.side_effect = ConnectionError("down")
    service.one_pass()
    values = service.read()
    assert status(values) == {"abandoned": 1}
    assert recorded(values) == {}
    assert passes(values) == {"no_run": 1}


def test_run_whose_end_is_not_written_differs_from_its_pass(service, monkeypatch):
    """The pass takes its result from the run, not from the row, so the two can be compared."""
    monkeypatch.setattr("mailsort.orchestrator.AuditWriter.finish_run", lambda *a, **kw: None)
    service.one_pass()
    values = service.read()
    assert passes(values) == {"completed": 1}
    assert recorded(values) == {}


# ------------------------------------------------------------------
# AI answers
# ------------------------------------------------------------------

def test_accepted_ai_answer(service):
    service.inbox("m1")
    service.one_pass()
    assert answers(service.read()) == {"accepted": 1}


@pytest.mark.parametrize("confidence", ['"0.95"', "true"])
def test_ai_confidence_that_converts_to_a_number_moves_the_mail(service, confidence):
    service.inbox("m1")
    service.ai.messages.create.return_value = ai_answer(
        f'{{"folder": "Banks", "confidence": {confidence}}}')
    service.one_pass()
    values = service.read()
    assert answers(values) == {"accepted": 1}
    assert values[CONFIRMED] == 1


def test_failed_ai_request(service):
    service.inbox("m1")
    service.ai.messages.create.side_effect = RuntimeError("key expired")
    service.one_pass()
    values = service.read()
    assert answers(values) == {"failed": 1}
    assert status(values) == {"completed": 1}


def test_ai_answer_with_an_unknown_folder_is_rejected(service):
    service.inbox("m1")
    service.ai.messages.create.return_value = folder_answer("Nowhere")
    service.one_pass()
    values = service.read()
    assert answers(values) == {"rejected": 1}
    assert values[CONFIRMED] == 0


@pytest.mark.parametrize("answer", [
    ai_answer("I would file this under Banks."),
    ai_answer('["Banks", 0.95]'),
    ai_answer('{"confidence": 0.95, "reasoning": "r"}'),
    ai_answer('{"folder": null, "confidence": 0.95}'),
    ai_answer('{"folder": ["Banks"], "confidence": 0.95}'),
    ai_answer('{"folder": "Banks", "reasoning": "r"}'),
    ai_answer('{"folder": "Banks", "confidence": "high"}'),
    ai_answer('{"folder": "Banks", "confidence": "NaN"}'),
    ai_answer('{"folder": "Banks", "confidence": "inf"}'),
    ai_answer('{"folder": "Banks", "confidence": null}'),
    ai_answer('{"folder": "Banks", "confidence": NaN}'),
    ai_answer(""),
    type("Empty", (), {"content": []})(),
], ids=[
    "not_json", "json_list", "no_folder", "null_folder", "folder_not_text", "no_confidence",
    "confidence_word", "confidence_nan_text", "confidence_inf_text", "confidence_null", "confidence_nan",
    "empty_text", "no_content",
])
def test_unreadable_ai_answer(service, answer):
    service.inbox("m1")
    service.ai.messages.create.return_value = answer
    service.one_pass()
    values = service.read()
    assert answers(values) == {"unreadable": 1}
    assert values[CONFIRMED] == values[REFUSED] == 0
    assert status(values) == {"completed": 1}


def test_stored_ai_answer_used_again_is_not_counted(service):
    service.inbox("m1")
    service.ai.messages.create.return_value = folder_answer("Banks", 0.5)  # stays in the inbox
    service.one_pass()
    service.one_pass()
    assert service.sql("SELECT cached FROM audit_log ORDER BY id")[-1]["cached"] == 1
    assert answers(service.read()) == {"accepted": 1}


# ------------------------------------------------------------------
# The last automatic rule
# ------------------------------------------------------------------

def _earlier_moves(service, count: int) -> None:
    for i in range(count):
        service.sql(
            "INSERT INTO audit_log (run_id, email_id, from_address, from_domain, target_folder, "
            "confidence, classification_source, moved) "
            "VALUES ('past', ?, 'a@shop.example', 'shop.example', 'Banks', 0.95, 'llm', 1)",
            f"past-{i}")


def _old_rule(service, *, sender: str, source: str = "auto", active: int = 1) -> None:
    service.sql(
        "INSERT INTO rules (rule_type, condition_value, target_folder_path, source, active, "
        "created_at, updated_at) VALUES ('exact_sender', ?, 'Banks', ?, ?, ?, ?)",
        sender, source, active, OLD, OLD)


def test_new_automatic_rule_changes_the_last_rule_time(service):
    _old_rule(service, sender="other@x.example")
    _earlier_moves(service, 2)
    service.inbox("m1")
    service.one_pass()
    rule = service.sql("SELECT * FROM rules WHERE condition_value = 'a@shop.example'")[0]
    value = service.read()[LAST_RULE]
    assert value == seconds(rule["created_at"])
    assert abs(value - time.time()) < 60


def test_rule_added_by_hand_leaves_the_last_rule_time(service):
    _old_rule(service, sender="other@x.example")
    service.sql("INSERT INTO rules (rule_type, condition_value, target_folder_path, source) "
                "VALUES ('exact_sender', 'b@x.example', 'Banks', 'manual')")
    assert service.read()[LAST_RULE] == OLD_SECONDS


def test_old_rule_switched_back_on_leaves_the_last_rule_time(service):
    _old_rule(service, sender="a@shop.example", active=0)
    _earlier_moves(service, 2)
    service.inbox("m1")
    service.one_pass()
    rule = service.sql("SELECT * FROM rules")[0]
    assert rule["active"] == 1 and rule["updated_at"] > OLD
    assert service.read()[LAST_RULE] == OLD_SECONDS


def test_moved_mail_that_makes_no_rule_leaves_the_last_rule_time(service):
    _old_rule(service, sender="other@x.example")
    service.inbox("m1")
    service.one_pass()
    values = service.read()
    assert values[CONFIRMED] == 1
    assert values[LAST_RULE] == OLD_SECONDS


# ------------------------------------------------------------------
# Collection
# ------------------------------------------------------------------

def test_prometheus_target_names_the_port_that_serves_the_metrics(service):
    repo = Path(__file__).parents[1]
    groups = json.loads((repo / "monitoring/prometheus/targets.json").read_text())
    assert [g["targets"] for g in groups] == [[f"mailsort:{service.cfg.scheduler.health_check_port}"]]
    assert groups[0]["labels"]["job"] == "mailsort"
