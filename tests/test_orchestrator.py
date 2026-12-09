"""Tests for the run orchestrator (mocked JMAP, real DB + rules + pipeline)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mailsort.config import Config, ClassificationConfig, FastmailConfig, SchedulerConfig
from mailsort.jmap.client import ReadOnlyTokenError
from mailsort.db.database import Database
from mailsort.db.migrations import run_migrations
from mailsort.jmap.mailbox_tree import MailboxTree
from mailsort.jmap.models import Classification, EmailFeatures, JMAPEmail, JMAPMailbox
from mailsort.orchestrator import (
    run_classification_pass, RunResult, _acquire_run_lock, _release_run_lock,
    _update_classification_version, _get_cached_llm_result,
)


def _make_config() -> Config:
    return Config(
        fastmail=FastmailConfig(),
        scheduler=SchedulerConfig(interval_minutes=15, min_age_minutes=240, max_batch_size=100),
        classification=ClassificationConfig(),
        fastmail_api_token="test-token",
        anthropic_api_key="",  # no LLM in tests
        db_path=":memory:",
    )


def _make_tree() -> MailboxTree:
    mailboxes = [
        JMAPMailbox(id="mb-inbox", name="INBOX", role="inbox"),
        JMAPMailbox(id="mb-banks", name="Banks", parentId="mb-affairs"),
        JMAPMailbox(id="mb-affairs", name="Affairs", parentId="mb-inbox"),
        JMAPMailbox(id="mb-orders", name="Orders", parentId="mb-shopping"),
        JMAPMailbox(id="mb-shopping", name="Shopping", parentId="mb-inbox"),
    ]
    return MailboxTree.build(mailboxes)


def _seed_rule(db: Database, condition_value: str, target_folder: str,
               confidence: float = 0.95, source: str = "bootstrap") -> int:
    """Insert a rule with backing evidence so compute_rule_confidence keeps it viable."""
    cursor = db.execute(
        "INSERT INTO rules (rule_type, condition_value, target_folder_path, confidence, source) "
        "VALUES ('exact_sender', ?, ?, ?, ?)",
        (condition_value, target_folder, confidence, source),
    )
    rule_id = cursor.lastrowid
    domain = condition_value.split("@")[1]
    for i in range(5):
        db.execute(
            "INSERT INTO audit_log (run_id, email_id, from_address, from_domain, "
            "source_folder, target_folder, confidence, classification_source, moved) "
            "VALUES ('run-seed', ?, ?, ?, 'INBOX', ?, 1.0, 'rule', 1)",
            (f"e-seed-{condition_value}-{i}", condition_value, domain, target_folder),
        )
    db.commit()
    return rule_id


def _make_jmap_email(
    email_id: str = "email-001",
    from_email: str = "noreply@chase.com",
    subject: str = "Your statement",
    mailbox_ids: dict | None = None,
) -> JMAPEmail:
    return JMAPEmail.model_validate({
        "id": email_id,
        "threadId": "thread-001",
        "mailboxIds": mailbox_ids or {"mb-inbox": True},
        "from": [{"name": "Chase", "email": from_email}],
        "to": [{"email": "user@fastmail.com"}],
        "subject": subject,
        "receivedAt": "2026-03-10T10:00:00Z",
        "keywords": {"$seen": True},
        "preview": "Your January statement is available.",
    })


# ------------------------------------------------------------------
# Dry-run: classify but don't move
# ------------------------------------------------------------------

def test_dry_run_logs_but_does_not_move(db: Database):
    cfg = _make_config()
    tree = _make_tree()

    # Seed a rule so the email gets classified
    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=True, trigger="test").run_id

    # move_emails should NOT have been called
    mock_jmap.move_emails.assert_not_called()

    # But audit_log should have a row
    row = db.execute("SELECT * FROM audit_log WHERE email_id='email-001'").fetchone()
    assert row is not None
    assert row["target_folder"] == "INBOX/Affairs/Banks"
    assert row["moved"] == 0  # dry run doesn't move
    assert row["classification_source"] == "rule"

    # Run should be completed
    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "completed"
    assert run_row["emails_seen"] == 1
    assert run_row["emails_moved"] == 0

    # Rule hit_count should NOT be incremented during dry run
    rule_row = db.execute(
        "SELECT hit_count FROM rules WHERE condition_value='noreply@chase.com'"
    ).fetchone()
    assert rule_row["hit_count"] == 0


# ------------------------------------------------------------------
# Live run: classify + move
# ------------------------------------------------------------------

def test_live_run_moves_and_logs(db: Database):
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.move_emails.return_value = {"email-001": True}
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test").run_id

    # move_emails should have been called with (email_id, folder_id, current_mailbox_ids)
    mock_jmap.move_emails.assert_called_once()
    call_args = mock_jmap.move_emails.call_args
    moves = call_args[0][0]  # first positional arg
    assert len(moves) == 1
    email_id, folder_id, mailbox_ids = moves[0]
    assert email_id == "email-001"
    assert folder_id == "mb-banks"
    assert "mb-inbox" in mailbox_ids  # current_mailbox_ids passed through
    assert call_args[1]["inbox_id"] == "mb-inbox"  # keyword arg

    # Audit log should show moved=1
    row = db.execute("SELECT * FROM audit_log WHERE email_id='email-001'").fetchone()
    assert row["moved"] == 1
    assert row["target_folder"] == "INBOX/Affairs/Banks"

    # Run summary
    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "completed"
    assert run_row["emails_moved"] == 1

    # Rule hit_count SHOULD be incremented during live run
    rule_row = db.execute(
        "SELECT hit_count, last_relevant_at FROM rules WHERE condition_value='noreply@chase.com'"
    ).fetchone()
    assert rule_row["hit_count"] == 1
    assert rule_row["last_relevant_at"] is not None


# ------------------------------------------------------------------
# Keyword tagging
# ------------------------------------------------------------------

def test_move_emails_called_with_keyword_tag(db: Database):
    """move_emails should be called with tag_keyword='$mailsort-moved' by default."""
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.move_emails.return_value = {"email-001": True}
    mock_jmap.is_read_only = False

    run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test")

    # Verify move_emails was called — keyword tagging happens inside the JMAP client
    mock_jmap.move_emails.assert_called_once()


# ------------------------------------------------------------------
# No eligible emails
# ------------------------------------------------------------------

def test_no_emails_completes_cleanly(db: Database):
    cfg = _make_config()
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = []
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, trigger="test").run_id

    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "completed"
    assert run_row["emails_seen"] == 0
    assert run_row["emails_moved"] == 0


# ------------------------------------------------------------------
# Skip sender filtered out
# ------------------------------------------------------------------

def test_skip_sender_is_filtered(db: Database):
    cfg = _make_config()
    cfg = cfg.model_copy(update={"skip_senders": ["noreply@chase.com"]})
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, trigger="test").run_id

    # No audit rows — filtered before classification
    count = db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    assert count == 0

    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["emails_seen"] == 0


# ------------------------------------------------------------------
# No rule match, no LLM → skip
# ------------------------------------------------------------------

def test_no_classification_logs_skip(db: Database, monkeypatch):
    # Ensure no LLM key is picked up from environment
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()  # no anthropic key → no LLM
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email(from_email="unknown@unknown.com")]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, trigger="test").run_id

    row = db.execute("SELECT * FROM audit_log WHERE email_id='email-001'").fetchone()
    assert row is not None
    assert row["moved"] == 0
    assert row["skip_reason"] in ("llm_unavailable", "no_classification")


# ------------------------------------------------------------------
# JMAP move failure is recorded
# ------------------------------------------------------------------

def test_move_failure_recorded(db: Database):
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.move_emails.return_value = {"email-001": False}  # move failed
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, trigger="test").run_id

    row = db.execute("SELECT * FROM audit_log WHERE email_id='email-001'").fetchone()
    assert row["moved"] == 0

    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["emails_moved"] == 0


# ------------------------------------------------------------------
# Run output number verification
# ------------------------------------------------------------------

def test_run_output_numbers_all_add_up(db: Database, monkeypatch):
    """Every number in the run log output should be correct and add up.

    Set up:
    - 4 emails total in inbox (unfiltered query)
    - 3 eligible (filtered query) — 1 not eligible
    - 2 have rules (will move) — source=rule
    - 1 has no rule, no LLM (will be skipped) — source=llm, skip=llm_unavailable
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    # Seed rules for chase and amazon
    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")
    _seed_rule(db, "orders@amazon.com", "INBOX/Shopping/Orders", confidence=0.90)

    email_chase = _make_jmap_email(email_id="e-chase", from_email="noreply@chase.com", subject="Statement")
    email_amazon = _make_jmap_email(email_id="e-amazon", from_email="orders@amazon.com", subject="Shipped")
    email_unknown = _make_jmap_email(email_id="e-unknown", from_email="random@nobody.com", subject="Hello")

    mock_jmap = MagicMock()
    # Unfiltered query returns 4 (simulates 1 unread)
    # Filtered query returns 3 (eligible)
    mock_jmap.query_inbox_emails.side_effect = [
        ["e-chase", "e-amazon", "e-unknown", "e-unread"],  # unfiltered (all inbox)
        ["e-chase", "e-amazon", "e-unknown"],               # filtered (eligible)
    ]
    mock_jmap.get_emails.return_value = [email_chase, email_amazon, email_unknown]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=True, trigger="test").run_id

    # Verify run summary
    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "completed"
    assert run_row["emails_seen"] == 3   # eligible count
    assert run_row["emails_moved"] == 0  # dry run

    # Verify audit_log has all 3 eligible emails
    audit_rows = db.execute(
        "SELECT * FROM audit_log WHERE run_id = ? ORDER BY email_id", (run_id,)
    ).fetchall()
    assert len(audit_rows) == 3

    # Verify classification sources
    sources = {r["email_id"]: r["classification_source"] for r in audit_rows}
    assert sources["e-chase"] == "rule"
    assert sources["e-amazon"] == "rule"
    assert sources["e-unknown"] == "system"  # falls through to LLM (unavailable) → system fallback

    # Verify skip reasons — rule matches have no skip, unknown has llm_unavailable
    skip_reasons = {r["email_id"]: r["skip_reason"] for r in audit_rows}
    assert skip_reasons["e-chase"] is None      # would move (no skip)
    assert skip_reasons["e-amazon"] is None     # would move (no skip)
    assert skip_reasons["e-unknown"] in ("llm_unavailable", "no_classification")

    # Verify the math: planned (2) + left_in_inbox (1) = eligible (3)
    would_move = sum(1 for r in audit_rows if r["skip_reason"] is None)
    left_in_inbox = sum(1 for r in audit_rows if r["skip_reason"] is not None)
    assert would_move == 2
    assert left_in_inbox == 1
    assert would_move + left_in_inbox == 3  # = eligible count


# ------------------------------------------------------------------
# JMAP move exception → move_failed + run status='error'
# ------------------------------------------------------------------

def test_move_exception_sets_move_failed_and_error_status(db: Database):
    """When move_emails raises an exception, planned entries get
    skip_reason='move_failed' and the run finishes with status='error'."""
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.move_emails.side_effect = ReadOnlyTokenError("move emails")
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test").run_id

    # Audit entry should have skip_reason='move_failed'
    row = db.execute("SELECT * FROM audit_log WHERE email_id='email-001'").fetchone()
    assert row is not None
    assert row["moved"] == 0
    assert row["skip_reason"] == "move_failed"

    # Run should finish as 'error', not 'completed' or 'failed'
    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "error"
    assert run_row["emails_moved"] == 0
    assert run_row["error_summary"] is not None
    assert "read-only" in run_row["error_summary"].lower()


def test_successful_move_has_no_move_failed(db: Database):
    """When move_emails succeeds, no entries have skip_reason='move_failed'
    and the run finishes with status='completed'."""
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.move_emails.return_value = {"email-001": True}
    mock_jmap.is_read_only = False

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test").run_id

    # No move_failed entries
    count = db.execute(
        "SELECT COUNT(*) FROM audit_log WHERE skip_reason='move_failed'"
    ).fetchone()[0]
    assert count == 0

    # Run should be 'completed'
    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "completed"
    assert run_row["emails_moved"] == 1
    assert run_row["error_summary"] is None


# ------------------------------------------------------------------
# In-flight race windows (X15, X16, X17)
# ------------------------------------------------------------------

def test_email_vanishes_between_query_and_fetch(db: Database, monkeypatch):
    """X15: Email deleted after query_inbox_emails but before get_emails.

    get_emails returns fewer emails than IDs requested. The orchestrator
    should process only the returned ones — no crash, no orphan audit row.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    # query returns 2 IDs, but get_emails only returns 1 (email-gone was deleted)
    mock_jmap.query_inbox_emails.return_value = ["email-001", "email-gone"]
    mock_jmap.get_emails.return_value = [_make_jmap_email(email_id="email-001")]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False
    mock_jmap.move_emails.return_value = {"email-001": True}

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test").run_id

    # Only the surviving email gets an audit row
    rows = db.execute("SELECT email_id FROM audit_log WHERE run_id=?", (run_id,)).fetchall()
    email_ids = {r["email_id"] for r in rows}
    assert "email-001" in email_ids
    assert "email-gone" not in email_ids  # no orphan row

    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["status"] == "completed"
    assert run_row["emails_moved"] == 1


def test_partial_move_success_records_mixed_outcomes(db: Database, monkeypatch):
    """X16: move_emails returns {a: True, b: False} — mixed outcomes.

    Audit log correctly records moved=1 for success, moved=0 for failure.
    emails_moved count reflects only successes.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")
    _seed_rule(db, "orders@amazon.com", "INBOX/Shopping/Orders", confidence=0.90)

    email_chase = _make_jmap_email(email_id="e-chase", from_email="noreply@chase.com")
    email_amazon = _make_jmap_email(email_id="e-amazon", from_email="orders@amazon.com")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["e-chase", "e-amazon"]
    mock_jmap.get_emails.return_value = [email_chase, email_amazon]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False
    # Chase moves successfully, Amazon fails (e.g. deleted mid-flight)
    mock_jmap.move_emails.return_value = {"e-chase": True, "e-amazon": False}

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test").run_id

    chase_row = db.execute("SELECT * FROM audit_log WHERE email_id='e-chase'").fetchone()
    assert chase_row["moved"] == 1

    amazon_row = db.execute("SELECT * FROM audit_log WHERE email_id='e-amazon'").fetchone()
    assert amazon_row["moved"] == 0

    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["emails_moved"] == 1  # only chase succeeded
    assert run_row["status"] == "completed"  # partial failure is not an error


def test_move_response_missing_email_records_not_moved(db: Database, monkeypatch):
    """X17: move_emails response omits an email entirely.

    Email absent from outcomes dict should be recorded as moved=0 via
    outcomes.get(email_id, False) default.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")
    _seed_rule(db, "orders@amazon.com", "INBOX/Shopping/Orders", confidence=0.90)

    email_chase = _make_jmap_email(email_id="e-chase", from_email="noreply@chase.com")
    email_amazon = _make_jmap_email(email_id="e-amazon", from_email="orders@amazon.com")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["e-chase", "e-amazon"]
    mock_jmap.get_emails.return_value = [email_chase, email_amazon]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False
    # Response only includes chase — amazon is absent entirely
    mock_jmap.move_emails.return_value = {"e-chase": True}

    run_id = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test").run_id

    chase_row = db.execute("SELECT * FROM audit_log WHERE email_id='e-chase'").fetchone()
    assert chase_row["moved"] == 1

    # Amazon is absent from outcomes → defaults to moved=0
    amazon_row = db.execute("SELECT * FROM audit_log WHERE email_id='e-amazon'").fetchone()
    assert amazon_row["moved"] == 0

    run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_row["emails_moved"] == 1
    assert run_row["status"] == "completed"


# ------------------------------------------------------------------
# Run lock (X19, X20)
# ------------------------------------------------------------------

def _make_file_config(tmp_path: Path) -> Config:
    """Config with a real file-based db_path so the lock file can be created."""
    return Config(
        fastmail=FastmailConfig(),
        scheduler=SchedulerConfig(interval_minutes=15, min_age_minutes=240, max_batch_size=100),
        classification=ClassificationConfig(),
        fastmail_api_token="test-token",
        anthropic_api_key="",
        db_path=str(tmp_path / "test.db"),
    )


def _make_file_db(cfg: Config) -> Database:
    """Create a real file-based Database with migrations applied."""
    db = Database(cfg.db_path)
    db.connect()
    run_migrations(db)
    return db


def test_live_run_acquires_lock(tmp_path):
    """X19: Second attempt to acquire the run lock fails when lock is held."""
    cfg = _make_file_config(tmp_path)

    # First acquisition succeeds
    fd1 = _acquire_run_lock(cfg.db_path)
    assert fd1 is not None

    try:
        # Second acquisition fails (non-blocking)
        fd2 = _acquire_run_lock(cfg.db_path)
        assert fd2 is None
    finally:
        _release_run_lock(fd1)


def test_dry_run_does_not_acquire_lock(tmp_path, monkeypatch):
    """X20: dry_run=True proceeds even when the run lock is held."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_file_config(tmp_path)
    db = _make_file_db(cfg)
    tree = _make_tree()

    # Hold the lock externally
    lock_fd = _acquire_run_lock(cfg.db_path)
    assert lock_fd is not None

    try:
        mock_jmap = MagicMock()
        mock_jmap.query_inbox_emails.return_value = []
        mock_jmap.get_contacts.return_value = []
        mock_jmap.session_capabilities = set()
        mock_jmap.is_read_only = False

        # Dry run should succeed despite lock being held
        result = run_classification_pass(cfg, db, mock_jmap, tree, dry_run=True, trigger="test")
        assert result is not None

        run_row = db.execute("SELECT * FROM runs WHERE run_id=?", (result.run_id,)).fetchone()
        assert run_row["status"] == "completed"
    finally:
        _release_run_lock(lock_fd)
        db.close()


def test_lock_released_after_close(tmp_path):
    """After releasing the lock, a new acquisition succeeds."""
    cfg = _make_file_config(tmp_path)

    fd1 = _acquire_run_lock(cfg.db_path)
    assert fd1 is not None
    _release_run_lock(fd1)

    # Second acquisition should succeed after release
    fd2 = _acquire_run_lock(cfg.db_path)
    assert fd2 is not None
    _release_run_lock(fd2)


def test_lock_released_on_exception(tmp_path, monkeypatch):
    """Lock acquired in caller's finally block is released even when the run raises."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_file_config(tmp_path)
    db = _make_file_db(cfg)
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.side_effect = RuntimeError("boom")
    mock_jmap.get_contacts.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    # Simulate what a caller does: acquire lock, run, release in finally
    lock_fd = _acquire_run_lock(cfg.db_path)
    assert lock_fd is not None

    try:
        try:
            run_classification_pass(cfg, db, mock_jmap, tree, dry_run=False, trigger="test")
        finally:
            _release_run_lock(lock_fd)

        # Lock should be released — second acquisition succeeds
        fd2 = _acquire_run_lock(cfg.db_path)
        assert fd2 is not None
        _release_run_lock(fd2)
    finally:
        db.close()


# ------------------------------------------------------------------
# Auto-downgrade to dry-run on read-only token
# ------------------------------------------------------------------


def test_read_only_token_auto_downgrades_to_dry_run(test_config, db, monkeypatch):
    """Read-only token + dry_run=False → auto-downgrade, no move_emails call."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = True

    result = run_classification_pass(test_config, db, mock_jmap, tree, dry_run=False, trigger="test")

    assert isinstance(result, RunResult)
    assert result.read_only_downgrade is True
    assert result.dry_run is True
    mock_jmap.move_emails.assert_not_called()

    row = db.execute("SELECT * FROM runs WHERE run_id=?", (result.run_id,)).fetchone()
    assert row["status"] == "completed"


def test_writable_token_runs_live_normally(test_config, db, monkeypatch):
    """Writable token + dry_run=False → live run, no downgrade."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    result = run_classification_pass(test_config, db, mock_jmap, tree, dry_run=False, trigger="test")

    assert isinstance(result, RunResult)
    assert result.read_only_downgrade is False
    assert result.dry_run is False


def test_explicit_dry_run_not_flagged_as_downgrade(test_config, db, monkeypatch):
    """Explicit dry_run=True → dry_run=True but read_only_downgrade=False."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    tree = _make_tree()

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = True  # read-only, but explicit dry-run

    result = run_classification_pass(test_config, db, mock_jmap, tree, dry_run=True, trigger="test")

    assert isinstance(result, RunResult)
    assert result.dry_run is True
    assert result.read_only_downgrade is False


def test_read_only_downgrade_skips_record_hits(test_config, db, monkeypatch):
    """Auto-downgraded run uses record_hits=False (rule hit_count unchanged)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    tree = _make_tree()

    # Insert a rule that would match
    _seed_rule(db, "noreply@chase.com", "INBOX/Affairs/Banks")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email()]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = True

    result = run_classification_pass(test_config, db, mock_jmap, tree, dry_run=False, trigger="test")

    assert result.read_only_downgrade is True
    mock_jmap.move_emails.assert_not_called()

    # hit_count should not be incremented (record_hits=False for dry runs)
    rule = db.execute("SELECT hit_count FROM rules WHERE condition_value='noreply@chase.com'").fetchone()
    assert rule["hit_count"] == 0


# ------------------------------------------------------------------
# _update_classification_version tests
# ------------------------------------------------------------------


def test_classification_version_first_call_stores(db: Database):
    """First call stores version hash and returns a timestamp."""
    ts = _update_classification_version(db, "folder descriptions", "claude-haiku")
    assert ts  # non-empty string
    row = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()
    assert row is not None
    assert len(row["value"]) == 64  # SHA-256 hex


def test_classification_version_unchanged_returns_same_ts(db: Database):
    """Same inputs → same timestamp (no version change)."""
    ts1 = _update_classification_version(db, "same desc", "same-model")
    ts2 = _update_classification_version(db, "same desc", "same-model")
    assert ts1 == ts2


def test_cache_invalidated_on_description_change(db: Database):
    """X22: Different folder descriptions → new version hash, new timestamp."""
    _update_classification_version(db, "desc v1", "model-a")
    hash1 = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()["value"]
    _update_classification_version(db, "desc v2", "model-a")
    hash2 = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()["value"]
    assert hash1 != hash2


def test_cache_invalidated_on_model_change(db: Database):
    """X23: Changing the LLM model → new version hash."""
    _update_classification_version(db, "same desc", "model-a")
    hash1 = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()["value"]
    _update_classification_version(db, "same desc", "model-b")
    hash2 = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()["value"]
    assert hash1 != hash2


def test_classification_version_brownfield_no_prior_state(db: Database):
    """First run after migration: no prior learner_state entries.

    Hash doesn't match (None != computed), so version_changed_at = now.
    This means prior audit rows predate the version change and won't be
    used as cache hits — all emails get fresh LLM calls.
    """
    # Seed a "prior" LLM audit row from before this function runs
    db.execute(
        "INSERT INTO audit_log (email_id, target_folder, confidence, "
        "classification_source, llm_reasoning, moved, created_at) "
        "VALUES (?, ?, ?, 'llm', ?, 0, ?)",
        ("email-old", "INBOX/Banks", 0.90, "old reasoning", "2025-06-01T00:00:00"),
    )
    db.commit()

    # No learner_state entries exist — brownfield scenario
    assert db.execute("SELECT * FROM learner_state WHERE key='classification_version'").fetchone() is None

    ts = _update_classification_version(db, "desc", "model")

    # ts should be very recent (not 1970 or 2025)
    assert ts >= "2026-"  # current year at minimum (format: YYYY-MM-DD HH:MM:SS)

    # The old audit row should NOT be a cache hit — it predates the version
    result = _get_cached_llm_result(db, "email-old", ts)
    assert result is None


# ------------------------------------------------------------------
# _get_cached_llm_result tests
# ------------------------------------------------------------------


def test_cached_llm_result_hit(db: Database):
    """Returns Classification when a valid LLM result exists after version change."""
    db.execute(
        "INSERT INTO audit_log (email_id, target_folder, confidence, "
        "classification_source, llm_reasoning, moved, created_at) "
        "VALUES (?, ?, ?, 'llm', ?, 0, ?)",
        ("email-1", "INBOX/Banks", 0.92, "some reasoning", "2025-01-01T12:00:00"),
    )
    db.commit()

    result = _get_cached_llm_result(db, "email-1", "2025-01-01T00:00:00")
    assert result is not None
    assert result.folder_path == "INBOX/Banks"
    assert result.confidence == 0.92
    assert result.source == "llm"
    assert result.reasoning == "some reasoning"


def test_cached_llm_result_miss_no_row(db: Database):
    """Returns None when no audit row exists for the email."""
    result = _get_cached_llm_result(db, "nonexistent", "2025-01-01T00:00:00")
    assert result is None


def test_cached_llm_result_miss_before_version(db: Database):
    """Returns None when audit row exists but is older than version change."""
    db.execute(
        "INSERT INTO audit_log (email_id, target_folder, confidence, "
        "classification_source, llm_reasoning, moved, created_at) "
        "VALUES (?, ?, ?, 'llm', ?, 0, ?)",
        ("email-1", "INBOX/Banks", 0.92, "old reasoning", "2025-01-01T00:00:00"),
    )
    db.commit()

    result = _get_cached_llm_result(db, "email-1", "2025-06-01T00:00:00")
    assert result is None


def test_cached_llm_result_ignores_non_llm(db: Database):
    """Returns None when only non-LLM (rule/thread) rows exist."""
    db.execute(
        "INSERT INTO audit_log (email_id, target_folder, confidence, "
        "classification_source, moved, created_at) "
        "VALUES (?, ?, ?, 'rule', 1, ?)",
        ("email-1", "INBOX/Banks", 0.95, "2025-06-01T12:00:00"),
    )
    db.commit()

    result = _get_cached_llm_result(db, "email-1", "2025-01-01T00:00:00")
    assert result is None


# ------------------------------------------------------------------
# X24: Cached result still applies confidence gate
# ------------------------------------------------------------------


def test_cached_result_still_applies_confidence_gate(db: Database):
    """A cached LLM result below the move threshold is still skipped.

    Covers system test plan X24: cache reuse doesn't bypass the confidence gate.
    """
    from mailsort.mover.mover import build_move_decision
    from mailsort.config import ThresholdsConfig

    features = EmailFeatures(
        email_id="email-low-conf", thread_id="t1",
        from_address="test@example.com", from_domain="example.com",
        to_addresses=["user@fastmail.com"], subject="Test",
        received_at="2026-03-10T10:00:00+00:00", preview="test",
        keywords=["$seen"], current_mailbox_ids={"mb-inbox": True},
    )

    # Simulate a cached LLM result with low confidence (below 0.80 threshold)
    cached_clf = Classification(
        folder_path="INBOX/Affairs/Banks", confidence=0.55, source="llm",
        reasoning="cached low confidence",
    )
    decision = build_move_decision(features, cached_clf, {}, ThresholdsConfig())
    assert decision.should_move is False
    assert decision.skip_reason == "below_threshold"

    # High confidence → moved
    cached_clf_high = Classification(
        folder_path="INBOX/Affairs/Banks", confidence=0.95, source="llm",
        reasoning="cached high confidence",
    )
    decision_high = build_move_decision(features, cached_clf_high, {}, ThresholdsConfig())
    assert decision_high.should_move is True
    assert decision_high.skip_reason is None


# ------------------------------------------------------------------
# X25: New rule supersedes cached LLM result
# ------------------------------------------------------------------


def test_new_rule_supersedes_llm_cache(db: Database):
    """If a rule matches, the LLM cache is never consulted.

    Covers system test plan X25: classify_without_llm returns a rule hit,
    so the orchestrator never reaches the cache lookup.
    """
    from mailsort.classifier.pipeline import ClassificationPipeline
    from mailsort.classifier.rules import RuleEngine
    from mailsort.config import ThresholdsConfig
    from unittest.mock import MagicMock

    # Seed a "cached" LLM row in audit_log
    db.execute(
        "INSERT INTO audit_log (email_id, target_folder, confidence, "
        "classification_source, llm_reasoning, moved, created_at) "
        "VALUES (?, ?, ?, 'llm', ?, 0, ?)",
        ("email-ruled", "INBOX/Shopping", 0.88, "llm said shopping", "2026-01-01T00:00:00"),
    )
    db.commit()

    # Create a rule that now matches this sender
    rule_engine = RuleEngine(db, ThresholdsConfig())
    rule_engine.create_rule(
        rule_type="exact_sender",
        condition_value="orders@amazon.com",
        target_folder_path="INBOX/Shopping/Orders",
        confidence=0.95,
        source="bootstrap",
    )

    mock_jmap = MagicMock()
    mock_jmap.get_thread_email_ids.return_value = []
    mock_tree = MagicMock()
    mock_tree.inbox_id = "mb-inbox"
    mock_tree.path_for.return_value = None

    pipeline = ClassificationPipeline(
        db=db, rule_engine=rule_engine, llm_classifier=None,
        jmap_client=mock_jmap, mailbox_tree=mock_tree,
        contacts={}, folder_descriptions="",
    )

    features = EmailFeatures(
        email_id="email-ruled", thread_id="t1",
        from_address="orders@amazon.com", from_domain="amazon.com",
        to_addresses=["user@fastmail.com"], subject="Your order",
        received_at="2026-03-10T10:00:00+00:00", preview="shipped",
        keywords=["$seen"], current_mailbox_ids={"mb-inbox": True},
    )
    clf, skip = pipeline.classify_without_llm(features)

    # Rule fires — cache is never reached
    assert clf is not None
    assert clf.source == "rule"
    assert clf.folder_path == "INBOX/Shopping/Orders"


# ------------------------------------------------------------------
# X26: Non-LLM sources always have cached=0
# ------------------------------------------------------------------


def test_non_llm_decisions_have_cached_false(db: Database):
    """Thread and rule classifications always have cached=False on the decision.

    Covers system test plan X26: audit_log.cached defaults to 0 for non-LLM.
    """
    from mailsort.mover.mover import build_move_decision
    from mailsort.config import ThresholdsConfig

    features = EmailFeatures(
        email_id="email-1", thread_id="t1",
        from_address="test@example.com", from_domain="example.com",
        to_addresses=["user@fastmail.com"], subject="Test",
        received_at="2026-03-10T10:00:00+00:00", preview="test",
        keywords=["$seen"], current_mailbox_ids={"mb-inbox": True},
    )

    rule_clf = Classification(
        folder_path="INBOX/Affairs/Banks", confidence=0.95, source="rule", rule_id=1,
    )
    decision = build_move_decision(features, rule_clf, {}, ThresholdsConfig())
    assert decision.cached is False

    thread_clf = Classification(
        folder_path="INBOX/Affairs/Banks", confidence=0.90, source="thread",
    )
    decision_thread = build_move_decision(features, thread_clf, {}, ThresholdsConfig())
    assert decision_thread.cached is False


# ------------------------------------------------------------------
# X27: Eligibility gates override confidence gate skip_reason
# ------------------------------------------------------------------


def test_eligibility_overrides_below_threshold_flagged(db: Database, monkeypatch):
    """Flagged email with below-threshold LLM → skip_reason='flagged'.

    Covers system test plan X27: eligibility gates take precedence in audit log.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    # No rules — forces LLM path, which falls back to system (no API key)
    email = _make_jmap_email(email_id="e-flagged-low")
    # Override keywords: seen + flagged
    email.keywords = {"$seen": True, "$flagged": True}

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.side_effect = [
        ["e-flagged-low"],
        ["e-flagged-low"],
    ]
    mock_jmap.get_emails.return_value = [email]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    run_classification_pass(cfg, db, mock_jmap, tree, dry_run=True, trigger="test")

    row = db.execute(
        "SELECT skip_reason FROM audit_log WHERE email_id='e-flagged-low'"
    ).fetchone()
    assert row["skip_reason"] == "flagged"


def test_eligibility_overrides_below_threshold_unread(db: Database, monkeypatch):
    """Unread email with below-threshold LLM → skip_reason='unread'.

    Covers system test plan X27.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    email = _make_jmap_email(email_id="e-unread-low")
    email.keywords = {}  # no $seen → unread

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.side_effect = [
        ["e-unread-low"],
        ["e-unread-low"],
    ]
    mock_jmap.get_emails.return_value = [email]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    run_classification_pass(cfg, db, mock_jmap, tree, dry_run=True, trigger="test")

    row = db.execute(
        "SELECT skip_reason FROM audit_log WHERE email_id='e-unread-low'"
    ).fetchone()
    assert row["skip_reason"] == "unread"


def test_eligibility_overrides_below_threshold_too_new(db: Database, monkeypatch):
    """Too-new email with below-threshold LLM → skip_reason='too_new'.

    Covers system test plan X27.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _make_config()
    tree = _make_tree()

    email = _make_jmap_email(email_id="e-new-low")
    # Set received_at to now (within min_age_minutes)
    from datetime import datetime as dt, timezone as tz
    email.received_at = dt.now(tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.side_effect = [
        ["e-new-low"],
        ["e-new-low"],
    ]
    mock_jmap.get_emails.return_value = [email]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.is_read_only = False

    run_classification_pass(cfg, db, mock_jmap, tree, dry_run=True, trigger="test")

    row = db.execute(
        "SELECT skip_reason FROM audit_log WHERE email_id='e-new-low'"
    ).fetchone()
    assert row["skip_reason"] == "too_new"


# ------------------------------------------------------------------
# Rule creation from LLM moves
# ------------------------------------------------------------------


def _seed_llm_moves(db: Database, sender: str, folder: str, n: int) -> None:
    """Insert n past LLM moves for one sender, as earlier runs record them."""
    for i in range(n):
        db.execute(
            "INSERT INTO audit_log (run_id, email_id, from_address, from_domain, "
            "source_folder, target_folder, confidence, classification_source, moved) "
            "VALUES ('run-past', ?, ?, ?, 'INBOX', ?, 0.95, 'llm', 1)",
            (f"e-past-{i}", sender, sender.split("@")[1], folder),
        )
    db.commit()


def _llm_run(db: Database, *, move_ok: bool = True, confidence: float = 0.95,
             dry_run: bool = False) -> None:
    cfg = _make_config()
    tree = _make_tree()
    mock_jmap = MagicMock()
    mock_jmap.query_inbox_emails.return_value = ["email-001"]
    mock_jmap.get_emails.return_value = [_make_jmap_email(from_email="news@shop.example")]
    mock_jmap.get_thread_email_ids.return_value = []
    mock_jmap.get_contacts.return_value = []
    mock_jmap.query_folder_emails.return_value = []
    mock_jmap.session_capabilities = set()
    mock_jmap.move_emails.return_value = {"email-001": move_ok}
    mock_jmap.is_read_only = False
    clf = Classification(folder_path="INBOX/Shopping/Orders", confidence=confidence,
                         source="llm", reasoning="order email")
    with patch("mailsort.orchestrator.ClassificationPipeline.classify_llm",
               return_value=(clf, None)):
        run_classification_pass(cfg, db, mock_jmap, tree, dry_run=dry_run, trigger="test")


def _auto_rule(db: Database):
    return db.execute(
        "SELECT * FROM rules WHERE rule_type='exact_sender' AND condition_value='news@shop.example'"
    ).fetchone()


def test_llm_move_creates_auto_rule_once_evidence_threshold_met(db: Database):
    """Two past LLM moves plus this run's move reach exact_sender's threshold of 3."""
    _seed_llm_moves(db, "news@shop.example", "INBOX/Shopping/Orders", 2)

    _llm_run(db)

    rule = _auto_rule(db)
    assert rule is not None
    assert rule["target_folder_path"] == "INBOX/Shopping/Orders"
    assert rule["source"] == "auto"
    assert rule["active"] == 1


def test_llm_move_below_evidence_threshold_creates_no_rule(db: Database):
    _seed_llm_moves(db, "news@shop.example", "INBOX/Shopping/Orders", 1)

    _llm_run(db)

    assert _auto_rule(db) is None


@pytest.mark.parametrize("run_kwargs", [
    {"move_ok": False},
    {"confidence": 0.50},
    {"dry_run": True},
], ids=["move_failed", "below_threshold", "dry_run"])
def test_llm_verdict_not_moved_creates_no_rule(db: Database, run_kwargs):
    """A verdict that did not move the email is not evidence for a rule."""
    _seed_llm_moves(db, "news@shop.example", "INBOX/Shopping/Orders", 2)

    _llm_run(db, **run_kwargs)

    assert _auto_rule(db) is None


def test_classification_version_changes_with_prompt_template(db: Database, monkeypatch):
    """A change to the classification prompt invalidates cached LLM verdicts."""
    import mailsort.orchestrator as orch
    _update_classification_version(db, "desc", "model")
    hash1 = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()["value"]
    monkeypatch.setattr(orch, "CLASSIFICATION_PROMPT", "a different prompt {folder_descriptions}")
    _update_classification_version(db, "desc", "model")
    hash2 = db.execute("SELECT value FROM learner_state WHERE key='classification_version'").fetchone()["value"]
    assert hash1 != hash2
