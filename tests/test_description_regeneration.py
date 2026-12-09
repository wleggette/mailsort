"""Regression tests for folder-description regeneration with the skill and Opus.

The Anthropic client is a fake that records the request and returns a canned
reply, so these run in the default suite with no API key.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from mailsort.classifier.description_skill import DescriptionGenerationError, load_skill_text
from mailsort.classifier.descriptions import (
    regenerate_all_descriptions,
    regenerate_folder_description,
    run_regeneration_job,
)
from mailsort.config import ClassificationConfig, Config
from mailsort.db.database import Database

REPO = Path(__file__).resolve().parent.parent
FOLDERS = ["Affairs/Banks", "Affairs/Stores", "Home/Condo", "Projects/Roof"]


class FakeStream:
    def __init__(self, message):
        self._message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._message


class FakeClient:
    """Records each request; replies with descriptions for the requested folders."""

    def __init__(self, stop_reason: str = "end_turn", reply: dict | None = None):
        self.requests: list[dict] = []
        self._stop_reason = stop_reason
        self._reply = reply
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kwargs):
        self.requests.append(kwargs)
        user = kwargs["messages"][0]["content"]
        task = user.split("<task>")[1].split("</task>")[0]
        wanted = [
            line[2:] for line in task.split("These folders keep")[0].splitlines()
            if line.startswith("- ")
        ]
        reply = self._reply or {
            "descriptions": [{"folder_path": p, "description": f"New text for {p}"} for p in wanted],
            "notes": ["a note"],
        }
        message = SimpleNamespace(
            stop_reason=self._stop_reason,
            content=[SimpleNamespace(type="text", text=json.dumps(reply))],
        )
        return FakeStream(message)


def _seed(db: Database) -> None:
    rows = [
        ("Affairs/Banks", "Hand-written banks text", "manual"),
        ("Affairs/Stores", "Old stores text", "auto"),
        ("Home/Condo", "Old condo text", "auto"),
        ("Projects/Roof", "Hand-written roof text", "manual"),
    ]
    for path, desc, source in rows:
        db.execute(
            "INSERT INTO folder_descriptions (folder_path, description, source, generated_at, updated_at) "
            "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
            (path, desc, source),
        )
    db.execute(
        "INSERT INTO runs (run_id, started_at, status, trigger) VALUES ('r1', datetime('now'), 'completed', 'scheduler')"
    )
    db.execute(
        "INSERT INTO audit_log (run_id, email_id, from_address, from_domain, subject, source_folder, "
        "target_folder, confidence, classification_source, moved) "
        "VALUES ('r1', 'e1', 'statements@bank.example.com', 'bank.example.com', 'Your statement', "
        "'INBOX', 'Affairs/Banks', 1.0, 'manual', 1)"
    )
    db.execute(
        "INSERT INTO learner_state (key, value) VALUES ('live_folder_paths', ?)",
        (json.dumps(FOLDERS),),
    )
    db.commit()


def _descriptions(db: Database) -> dict[str, tuple[str, str]]:
    return {
        r["folder_path"]: (r["description"], r["source"])
        for r in db.execute("SELECT folder_path, description, source FROM folder_descriptions")
    }


def test_default_description_model_is_opus():
    assert ClassificationConfig().description_model == "claude-opus-5-5"


def test_skill_is_package_data_and_the_claude_code_skill_is_the_same_file():
    text = load_skill_text()
    assert text.startswith("# ") and "---" not in text.splitlines()[0]
    link = REPO / ".claude" / "skills" / "folder-descriptions"
    assert link.is_symlink()
    packaged = REPO / "src" / "mailsort" / "skills" / "folder-descriptions" / "SKILL.md"
    assert (link / "SKILL.md").resolve() == packaged.resolve()


def test_regenerate_all_sends_skill_and_every_folder_to_opus_and_keeps_manual_rows(db: Database):
    _seed(db)
    client = FakeClient()

    report = regenerate_all_descriptions(
        db, FOLDERS, model="claude-opus-5-5", client=client,
    )

    assert len(client.requests) == 1, "one request with every folder in view"
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["system"] == load_skill_text()
    user = req["messages"][0]["content"]
    for path in FOLDERS:
        assert path in user
    task = user.split("<task>")[1].split("</task>")[0]
    # Manual rows are fixed: listed with their text, not requested.
    assert "- Affairs/Banks: Hand-written banks text" in task
    assert "- Projects/Roof: Hand-written roof text" in task
    assert "statements@bank.example.com" in user.split("<evidence>")[1]

    stored = _descriptions(db)
    assert stored["Affairs/Banks"] == ("Hand-written banks text", "manual")
    assert stored["Projects/Roof"] == ("Hand-written roof text", "manual")
    assert stored["Affairs/Stores"] == ("New text for Affairs/Stores", "auto")
    assert stored["Home/Condo"] == ("New text for Home/Condo", "auto")
    assert report.succeeded == 2
    assert report.skipped == 2
    assert report.notes == ["a note"]


def test_regenerate_all_include_manual_replaces_manual_rows(db: Database):
    _seed(db)
    client = FakeClient()

    report = regenerate_all_descriptions(
        db, FOLDERS, model="claude-opus-5-5", client=client, include_manual=True,
    )

    task = client.requests[0]["messages"][0]["content"].split("</task>")[0]
    assert "These folders keep" not in task
    stored = _descriptions(db)
    assert stored["Affairs/Banks"] == ("New text for Affairs/Banks", "auto")
    assert report.succeeded == 4


def test_regenerate_all_skips_config_overrides(db: Database):
    _seed(db)
    client = FakeClient()

    report = regenerate_all_descriptions(
        db, FOLDERS, model="claude-opus-5-5", client=client, include_manual=True,
        folder_description_overrides={"Home/Condo": "Override text"},
    )

    task = client.requests[0]["messages"][0]["content"].split("</task>")[0]
    assert "- Home/Condo: Override text" in task
    assert _descriptions(db)["Home/Condo"] == ("Old condo text", "auto")
    assert report.skipped == 1


def test_regenerate_one_folder_replaces_it_and_fixes_all_others(db: Database):
    _seed(db)
    client = FakeClient()

    result = regenerate_folder_description(
        db, "Projects/Roof", FOLDERS, model="claude-opus-5-5", client=client,
    )

    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["system"] == load_skill_text()
    task = req["messages"][0]["content"].split("<task>")[1].split("</task>")[0]
    requested, fixed = task.split("These folders keep")
    assert "- Projects/Roof" in requested and "Affairs" not in requested
    for path in ("Affairs/Banks", "Affairs/Stores", "Home/Condo"):
        assert f"- {path}: " in fixed
    assert result.success
    assert result.old_description == "Hand-written roof text"
    # The folder the operator clicked is replaced even though it was manual.
    assert _descriptions(db)["Projects/Roof"] == ("New text for Projects/Roof", "auto")
    assert _descriptions(db)["Affairs/Banks"] == ("Hand-written banks text", "manual")


def test_failed_generation_keeps_old_descriptions(db: Database):
    _seed(db)
    before = _descriptions(db)

    report = regenerate_all_descriptions(
        db, FOLDERS, model="claude-opus-5-5", client=FakeClient(stop_reason="refusal"),
    )
    result = regenerate_folder_description(
        db, "Home/Condo", FOLDERS, model="claude-opus-5-5", client=FakeClient(stop_reason="max_tokens"),
    )

    assert report.error and report.succeeded == 0
    assert result.error and not result.success
    assert _descriptions(db) == before


def test_reply_for_unrequested_folder_is_not_stored(db: Database):
    _seed(db)
    reply = {"descriptions": [
        {"folder_path": "Home/Condo", "description": "Condo text"},
        {"folder_path": "Affairs/Banks", "description": "Should not overwrite manual"},
    ], "notes": []}

    report = regenerate_all_descriptions(
        db, FOLDERS, model="claude-opus-5-5", client=FakeClient(reply=reply),
    )

    stored = _descriptions(db)
    assert stored["Affairs/Banks"] == ("Hand-written banks text", "manual")
    assert stored["Home/Condo"] == ("Condo text", "auto")
    assert stored["Affairs/Stores"] == ("Old stores text", "auto")
    assert [r.folder_path for r in report.results if r.error] == ["Affairs/Stores"]


def test_regeneration_job_uses_configured_model_and_records_status(tmp_path):
    db_path = tmp_path / "m.db"
    cfg = Config(fastmail_api_token="t", anthropic_api_key="k", db_path=str(db_path))
    cfg.classification.description_model = "claude-opus-test"
    from mailsort.db.migrations import run_migrations

    db = Database(db_path)
    db.connect()
    run_migrations(db)
    _seed(db)
    db.close()
    client = FakeClient()

    run_regeneration_job(cfg, client=client)

    assert client.requests[0]["model"] == "claude-opus-test"
    db = Database(db_path)
    db.connect()
    status = json.loads(db.execute(
        "SELECT value FROM learner_state WHERE key = 'description_regeneration'"
    ).fetchone()["value"])
    db.close()
    assert status["state"] == "done"
    assert status["succeeded"] == 2 and status["notes"] == ["a note"]


# ---------------------------------------------------------------------------
# Web routes: regeneration runs in the background and reports on /folders
# ---------------------------------------------------------------------------

def _web(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from mailsort.db.migrations import run_migrations
    from mailsort.web.app import create_app
    import mailsort.web.routes.folders as folders_routes

    db_path = tmp_path / "web.db"
    db = Database(db_path)
    db.connect()
    run_migrations(db)
    _seed(db)
    db.close()
    calls: list[dict] = []

    def fake_job(cfg, **kwargs):
        calls.append(kwargs)
        run_regeneration_job(cfg, client=FakeClient(), **kwargs)

    monkeypatch.setattr(folders_routes, "run_regeneration_job", fake_job)
    cfg = Config(fastmail_api_token="t", anthropic_api_key="k", db_path=str(db_path))
    return TestClient(create_app(cfg)), calls, folders_routes


def _wait(folders_routes):
    import time

    for _ in range(200):
        if not folders_routes._job_lock.locked():
            return
        time.sleep(0.01)
    raise AssertionError("regeneration thread did not finish")


def test_regenerate_all_route_starts_job_and_page_shows_result(tmp_path, monkeypatch):
    client, calls, routes = _web(tmp_path, monkeypatch)

    r = client.post("/folders/regenerate-all", data={}, follow_redirects=False)
    _wait(routes)

    assert r.status_code == 303 and "Regenerating" in r.headers["location"]
    assert calls == [{"include_manual": False}]
    page = client.get("/folders/").text
    assert "2 written, 2 kept, 0 failed" in page
    assert "a note" in page
    assert "New text for Home/Condo" in page


def test_regenerate_all_route_passes_include_manual(tmp_path, monkeypatch):
    client, calls, routes = _web(tmp_path, monkeypatch)

    client.post("/folders/regenerate-all", data={"include_manual": "1"}, follow_redirects=False)
    _wait(routes)

    assert calls == [{"include_manual": True}]


def test_regenerate_one_route_targets_the_clicked_folder(tmp_path, monkeypatch):
    client, calls, routes = _web(tmp_path, monkeypatch)

    client.post("/folders/regenerate", data={"folder_path": "Projects/Roof"}, follow_redirects=False)
    _wait(routes)

    assert calls == [{"folder_path": "Projects/Roof"}]
    assert "New text for Projects/Roof" in client.get("/folders/").text


def test_without_api_key_nothing_is_requested_or_stored(db: Database):
    _seed(db)
    before = _descriptions(db)

    report = regenerate_all_descriptions(db, FOLDERS, model="claude-opus-5-5")
    result = regenerate_folder_description(db, "Home/Condo", FOLDERS, model="claude-opus-5-5")

    assert report.error == result.error == "no Anthropic API key configured"
    assert _descriptions(db) == before


def test_regenerate_one_skips_a_config_override(db: Database):
    _seed(db)
    client = FakeClient()

    result = regenerate_folder_description(
        db, "Home/Condo", FOLDERS, model="claude-opus-5-5", client=client,
        folder_description_overrides={"Home/Condo": "Override text"},
    )

    assert result.skipped and client.requests == []


def test_regenerate_named_folders_writes_only_those_with_the_rest_fixed(db: Database):
    _seed(db)
    client = FakeClient()

    report = regenerate_all_descriptions(
        db, FOLDERS, model="claude-opus-5-5", client=client,
        only=["Projects/Roof", "Home/Condo"],
    )

    requested, fixed = client.requests[0]["messages"][0]["content"].split("</task>")[0].split("These folders keep")
    assert "- Home/Condo\n" in requested and "- Projects/Roof" in requested
    assert "- Affairs/Banks: Hand-written banks text" in fixed
    assert "- Affairs/Stores: Old stores text" in fixed
    stored = _descriptions(db)
    assert stored["Projects/Roof"] == ("New text for Projects/Roof", "auto")
    assert stored["Affairs/Stores"] == ("Old stores text", "auto")
    assert report.succeeded == 2
