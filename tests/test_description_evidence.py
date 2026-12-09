"""Tests for the folder-description evidence bundle."""

from __future__ import annotations

from mailsort.classifier.description_evidence import build_evidence
from mailsort.db.database import Database


def _audit(db, email_id, sender, subject, target, source, moved=1, src_folder="INBOX"):
    db.execute(
        "INSERT INTO audit_log (run_id, email_id, from_address, from_domain, subject, source_folder, "
        "target_folder, confidence, classification_source, moved) VALUES ('r1',?,?,?,?,?,?,0.9,?,?)",
        (email_id, sender, sender.split("@")[1], subject, src_folder, target, source, moved),
    )


def _seed(db: Database) -> None:
    db.execute("INSERT INTO runs (run_id, started_at, status) VALUES ('r1', datetime('now'), 'completed')")
    # Operator files condo mail; the LLM put one roof email in Home/Condo and he corrected it.
    _audit(db, "e1", "manager@hoa.example.com", "March dues", "Home/Condo", "manual")
    _audit(db, "e2", "manager@hoa.example.com", "Roof leak ticket", "Home/Condo", "llm")
    _audit(db, "e2", "manager@hoa.example.com", "Roof leak ticket", "Projects/Roof", "correction")
    # The LLM suggested Home/Condo (below threshold); the operator filed it to Projects/Roof.
    _audit(db, "e3", "bids@roofer.example.com", "Roof quote", "Home/Condo", "llm", moved=0)
    _audit(db, "e3", "bids@roofer.example.com", "Roof quote", "Projects/Roof", "manual")
    db.execute(
        "INSERT INTO rules (rule_type, condition_value, target_folder_path, source, created_at, updated_at) "
        "VALUES ('exact_sender', 'bids@roofer.example.com', 'Projects/Roof', 'auto', datetime('now'), datetime('now'))"
    )
    db.commit()


def test_bundle_has_misroutes_both_ways_rules_and_split_senders(db: Database):
    _seed(db)

    text = build_evidence(db, ["Home/Condo", "Projects/Roof"], excluded_paths=["Home"])

    assert "Home/Condo → Projects/Roof: 2" in text
    assert "Excluded folders" in text and "Home" in text
    assert "manager@hoa.example.com: Home/Condo: 1, Projects/Roof: 1" in text
    assert "exact_sender bids@roofer.example.com" in text
    roof = text.split("## Projects/Roof")[1]
    assert "1 corrected after a move, 1 LLM suggestions" in roof
    assert "Current description" not in text


def test_held_out_emails_are_absent_from_every_section(db: Database):
    _seed(db)

    text = build_evidence(db, ["Home/Condo", "Projects/Roof"], exclude_email_ids={"e2", "e3"})

    assert "Roof leak ticket" not in text
    assert "Roof quote" not in text
    assert "- none recorded" in text
    assert "March dues" in text


def test_current_descriptions_are_shown_only_when_given(db: Database):
    _seed(db)

    text = build_evidence(
        db, ["Home/Condo"], current_descriptions={"Home/Condo": {"description": "Condo mail", "source": "manual"}},
    )

    assert "Current description (manual): Condo mail" in text
