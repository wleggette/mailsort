"""Tests for Phase 6: structured logging, export-rules, and threshold analysis."""

from __future__ import annotations

import json
import logging

import pytest
from click.testing import CliRunner

from mailsort.config import Config, ClassificationConfig, FastmailConfig, SchedulerConfig, LoggingConfig
from mailsort.db.database import Database
from mailsort.db.migrations import run_migrations
from mailsort.main import _JSONFormatter, cli


# ------------------------------------------------------------------
# Structured JSON logging
# ------------------------------------------------------------------

def test_json_formatter_basic():
    formatter = _JSONFormatter()
    record = logging.LogRecord(
        name="mailsort.test", level=logging.INFO, pathname="", lineno=0,
        msg="Found %d emails", args=(5,), exc_info=None,
    )
    output = formatter.format(record)
    data = json.loads(output)
    assert data["level"] == "INFO"
    assert data["logger"] == "mailsort.test"
    assert data["message"] == "Found 5 emails"
    assert "timestamp" in data


def test_json_formatter_with_exception():
    formatter = _JSONFormatter()
    try:
        raise ValueError("test error")
    except ValueError:
        import sys
        record = logging.LogRecord(
            name="mailsort.test", level=logging.ERROR, pathname="", lineno=0,
            msg="Something failed", args=(), exc_info=sys.exc_info(),
        )
    output = formatter.format(record)
    data = json.loads(output)
    assert data["level"] == "ERROR"
    assert "exception" in data
    assert "ValueError" in data["exception"]


# ------------------------------------------------------------------
# Log file rotation
# ------------------------------------------------------------------

@pytest.fixture
def restore_root_logging():
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield
    for h in root.handlers:
        h.close()
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def test_logging_config_yaml_sets_rotation_limits(tmp_path, restore_root_logging):
    """The logging_config keys used in the kaylix production config reach the handler."""
    import logging.handlers
    from mailsort.config import load_config
    from mailsort.main import setup_logging

    log_file = tmp_path / "mailsort.log"
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "logging_config:\n"
        "  level: INFO\n"
        f"  file: \"{log_file}\"\n"
        "  max_size_mb: 50\n"
        "  backup_count: 3\n"
        "  format: text\n"
    )
    setup_logging(load_config(config_file, require_secrets=False))

    handlers = logging.getLogger().handlers
    assert len(handlers) == 1
    handler = handlers[0]
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    # max_size_mb is MiB: the 50 cap is 52,428,800 bytes, not 50,000,000.
    assert handler.maxBytes == 50 * 1024 * 1024
    assert handler.backupCount == 3


def test_log_file_rotates_after_handlers_are_closed(tmp_path, restore_root_logging):
    """Rotation still happens after uvicorn.Config's dictConfig closes every handler.

    `mailsort start` builds a uvicorn.Config for the web UI after setup_logging;
    its logging.config.dictConfig call closes all existing handlers.
    """
    from mailsort.main import setup_logging

    log_file = tmp_path / "mailsort.log"
    cfg = Config(
        fastmail_api_token="test-token",
        logging_config=LoggingConfig(file=str(log_file), max_size_mb=1, backup_count=2),
    )
    setup_logging(cfg)
    for h in logging.getLogger().handlers:
        h.close()

    log = logging.getLogger("mailsort.test")
    for i in range(30000):  # about 3.6 MB at ~120 bytes a line
        log.info("line %d %s", i, "x" * 80)

    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["mailsort.log", "mailsort.log.1", "mailsort.log.2"]
    for name in names:
        assert (tmp_path / name).stat().st_size <= 1024 * 1024


# ------------------------------------------------------------------
# Export rules
# ------------------------------------------------------------------

def test_export_rules_empty(db: Database, test_config: Config, tmp_path):
    """Export with no rules should produce an empty list."""
    config_path = tmp_path / "config.yaml"
    import yaml
    config_path.write_text(yaml.dump({
        "fastmail_api_token": "test-token",
        "db_path": str(db._path),
    }))

    runner = CliRunner()
    result = runner.invoke(cli, ["--config", str(config_path), "export-rules"])
    assert result.exit_code == 0
    assert "rules: []\n" in result.output or "rules:" in result.output


def test_export_rules_with_data(tmp_path):
    """Export should include seeded rules."""
    import yaml

    db_path = tmp_path / "test.db"
    db = Database(str(db_path))
    db.connect()
    run_migrations(db)
    db.execute(
        "INSERT INTO rules (rule_type, condition_value, target_folder_path, confidence, source) "
        "VALUES ('exact_sender', 'noreply@chase.com', 'INBOX/Affairs/Banks', 0.95, 'bootstrap')"
    )
    db.execute(
        "INSERT INTO rules (rule_type, condition_value, target_folder_path, confidence, source) "
        "VALUES ('list_id', 'github.com', 'INBOX/Tech/GitHub', 0.95, 'auto')"
    )
    db.commit()
    db.close()

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump({
        "fastmail_api_token": "test-token",
        "db_path": str(db_path),
    }))

    runner = CliRunner()
    result = runner.invoke(cli, ["--config", str(config_path), "export-rules"])
    assert result.exit_code == 0
    assert "noreply@chase.com" in result.output
    assert "github.com" in result.output
    assert "INBOX/Affairs/Banks" in result.output


# ------------------------------------------------------------------
# Threshold analysis
# ------------------------------------------------------------------

def test_analyze_no_data(db: Database, tmp_path):
    """Analyze with empty audit_log should report no data."""
    import yaml
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump({
        "fastmail_api_token": "test-token",
        "db_path": str(db._path),
    }))

    runner = CliRunner()
    result = runner.invoke(cli, ["--config", str(config_path), "analyze"])
    assert result.exit_code == 0
    assert "No classification data found" in result.output


def test_analyze_with_data(tmp_path):
    """Analyze with audit data should show classification sources and outcomes."""
    import yaml

    db_path = tmp_path / "test.db"
    db = Database(str(db_path))
    db.connect()
    run_migrations(db)

    db.execute(
        "INSERT INTO runs (run_id, started_at, status) "
        "VALUES ('run-1', datetime('now'), 'completed')"
    )
    for i in range(5):
        db.execute(
            "INSERT INTO audit_log "
            "(run_id, email_id, from_address, from_domain, target_folder, "
            " confidence, classification_source, moved) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "run-1", f"email-rule-{i}", "noreply@chase.com", "chase.com",
                "INBOX/Affairs/Banks", 0.95, "rule", True,
            ),
        )
    for i in range(3):
        db.execute(
            "INSERT INTO audit_log "
            "(run_id, email_id, from_address, from_domain, target_folder, "
            " confidence, classification_source, moved) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "run-1", f"email-llm-{i}", f"sender{i}@example.com", "example.com",
                "INBOX/Shopping/Orders", 0.85, "llm", True,
            ),
        )
    db.commit()
    db.close()

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump({
        "fastmail_api_token": "test-token",
        "db_path": str(db_path),
    }))

    runner = CliRunner()
    result = runner.invoke(cli, ["--config", str(config_path), "analyze", "--days", "30"])
    assert result.exit_code == 0
    assert "8 emails" in result.output  # 5 rule + 3 llm
    assert "rule" in result.output
    assert "llm" in result.output
    assert "Moved:" in result.output


def test_analyze_dedup_same_email_across_runs(tmp_path):
    """Same email classified in multiple runs should count once (final outcome)."""
    import yaml

    db_path = tmp_path / "test.db"
    db = Database(str(db_path))
    db.connect()
    run_migrations(db)

    # Two live runs
    db.execute(
        "INSERT INTO runs (run_id, started_at, status) "
        "VALUES ('run-1', datetime('now', '-2 hours'), 'completed')"
    )
    db.execute(
        "INSERT INTO runs (run_id, started_at, status) "
        "VALUES ('run-2', datetime('now', '-1 hours'), 'completed')"
    )

    # email-A: skipped in run-1 (llm, below_threshold), then moved in run-2 (rule)
    db.execute(
        "INSERT INTO audit_log "
        "(run_id, email_id, from_address, from_domain, target_folder, "
        " confidence, classification_source, moved, skip_reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("run-1", "email-A", "a@example.com", "example.com",
         "INBOX/Banks", 0.65, "llm", False, "below_threshold"),
    )
    db.execute(
        "INSERT INTO audit_log "
        "(run_id, email_id, from_address, from_domain, target_folder, "
        " confidence, classification_source, moved, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '-1 hours'))",
        ("run-2", "email-A", "a@example.com", "example.com",
         "INBOX/Banks", 0.95, "rule", True),
    )

    # email-B: skipped in both runs (only counts once)
    db.execute(
        "INSERT INTO audit_log "
        "(run_id, email_id, from_address, from_domain, target_folder, "
        " confidence, classification_source, moved, skip_reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("run-1", "email-B", "b@example.com", "example.com",
         "INBOX/Stores", 0.55, "llm", False, "below_threshold"),
    )
    db.execute(
        "INSERT INTO audit_log "
        "(run_id, email_id, from_address, from_domain, target_folder, "
        " confidence, classification_source, moved, skip_reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '-1 hours'))",
        ("run-2", "email-B", "b@example.com", "example.com",
         "INBOX/Stores", 0.58, "llm", False, "below_threshold"),
    )

    # email-C: unique, moved once
    db.execute(
        "INSERT INTO audit_log "
        "(run_id, email_id, from_address, from_domain, target_folder, "
        " confidence, classification_source, moved, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '-1 hours'))",
        ("run-2", "email-C", "c@example.com", "example.com",
         "INBOX/Banks", 0.95, "rule", True),
    )
    db.commit()
    db.close()

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump({
        "fastmail_api_token": "test-token",
        "db_path": str(db_path),
    }))

    runner = CliRunner()
    result = runner.invoke(cli, ["--config", str(config_path), "analyze", "--days", "30"])
    assert result.exit_code == 0
    # 3 distinct emails, not 5 audit rows
    assert "3 emails" in result.output
    # email-A final outcome is moved (rule), email-C is moved (rule) → 2 moved
    assert "Moved:                2" in result.output
    # email-B final outcome is skipped → 1 skipped
    assert "Skipped:              1" in result.output


def test_analyze_dedup_dry_runs_excluded(tmp_path):
    """Dry run audit rows should not appear in analysis totals."""
    import yaml

    db_path = tmp_path / "test.db"
    db = Database(str(db_path))
    db.connect()
    run_migrations(db)

    # One live run, one dry run
    db.execute(
        "INSERT INTO runs (run_id, started_at, status) "
        "VALUES ('live-1', datetime('now'), 'completed')"
    )
    db.execute(
        "INSERT INTO runs (run_id, started_at, status, dry_run) "
        "VALUES ('dry-1', datetime('now'), 'completed', 1)"
    )

    # Live run: 2 emails
    for i in range(2):
        db.execute(
            "INSERT INTO audit_log "
            "(run_id, email_id, from_address, from_domain, target_folder, "
            " confidence, classification_source, moved) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("live-1", f"email-live-{i}", "a@example.com", "example.com",
             "INBOX/Banks", 0.95, "rule", True),
        )
    # Dry run: 3 emails (should be excluded)
    for i in range(3):
        db.execute(
            "INSERT INTO audit_log "
            "(run_id, email_id, from_address, from_domain, target_folder, "
            " confidence, classification_source, moved) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("dry-1", f"email-dry-{i}", "b@example.com", "example.com",
             "INBOX/Stores", 0.80, "llm", False),
        )
    db.commit()
    db.close()

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump({
        "fastmail_api_token": "test-token",
        "db_path": str(db_path),
    }))

    runner = CliRunner()
    result = runner.invoke(cli, ["--config", str(config_path), "analyze", "--days", "30"])
    assert result.exit_code == 0
    # Only 2 live emails, not 5
    assert "2 emails" in result.output
