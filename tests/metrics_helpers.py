"""A mailsort whose mail server and AI are replaced, for the tests of GET /metrics.

The scheduler's turn, the run, the database and the HTTP server are the real ones.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from prometheus_client.parser import text_string_to_metric_families

from mailsort import metrics
from mailsort.config import ClassificationConfig, Config, FastmailConfig, SchedulerConfig
from mailsort.db.database import Database
from mailsort.db.migrations import run_migrations
from mailsort.health import start_health_server
from mailsort.jmap.models import JMAPEmail, JMAPMailbox
from mailsort.scheduler import _scheduled_run

OLD = "2026-01-02 03:04:05"
OLD_SECONDS = 1767323045


def series(name: str, **labels: str) -> str:
    inner = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
    return f"{name}{{{inner}}}" if inner else name


def ai_answer(text: str) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])


def folder_answer(folder: str, confidence: float = 0.95) -> SimpleNamespace:
    return ai_answer(json.dumps({"folder": folder, "confidence": confidence, "reasoning": "r"}))


class Service:
    """One mailsort process with its database, started on a free port."""

    def __init__(self, tmp_path: Path, monkeypatch, folders: tuple[str, ...] = ("Banks", "Orders")):
        self.cfg = Config(
            fastmail=FastmailConfig(), scheduler=SchedulerConfig(),
            classification=ClassificationConfig(),
            fastmail_api_token="test-token", anthropic_api_key="test-key",
            db_path=str(tmp_path / "mailsort.db"),
        )
        monkeypatch.setattr(metrics, "PROCESS", metrics.ProcessCounts())
        self.db = Database(self.cfg.db_path)
        self.db.connect()
        run_migrations(self.db)
        self.sql("INSERT INTO runs (run_id, started_at, finished_at, status, trigger) "
                 "VALUES ('boot', ?, ?, 'completed', 'bootstrap')", OLD, OLD)
        for folder in folders:
            self.sql("INSERT INTO folder_descriptions (folder_path, description, source) "
                     "VALUES (?, 'd', 'auto')", folder)

        self.mail = MagicMock()
        self.mail.is_read_only = False
        self.mail.session_capabilities = set()
        self.mail.get_all_mailboxes.return_value = [
            JMAPMailbox(id="mb-inbox", name="Inbox", role="inbox"),
            *(JMAPMailbox(id=f"mb-{f}", name=f) for f in folders),
        ]
        self.mail.query_folder_emails.return_value = []
        self.mail.get_thread_email_ids.return_value = []
        self.mail.get_contacts.return_value = []
        self.mail.move_emails.side_effect = lambda moves, inbox_id: {m[0]: True for m in moves}
        monkeypatch.setattr("mailsort.scheduler.JMAPClient", lambda *a: self.mail)

        self.ai = MagicMock()
        self.ai.messages.create.return_value = folder_answer("Banks")
        monkeypatch.setattr("anthropic.Anthropic", lambda **kw: self.ai)

        self.inbox()
        self.server = start_health_server(self.cfg.db_path, port=0)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.db.close()

    def sql(self, text: str, *params: object) -> list:
        rows = self.db.execute(text, params).fetchall()
        self.db.commit()
        return rows

    def inbox(self, *ids: str, sender: str = "a@shop.example", subject: str = "s") -> None:
        """Put these old, read messages in the inbox."""
        self.mail.query_inbox_emails.side_effect = None
        self.mail.query_inbox_emails.return_value = list(ids)
        self.mail.get_emails.side_effect = lambda wanted, *a, **kw: [
            JMAPEmail.model_validate({
                "id": i, "threadId": f"t-{i}", "mailboxIds": {"mb-inbox": True},
                "from": [{"name": "n", "email": sender}], "to": [{"email": "me@example.com"}],
                "subject": subject, "receivedAt": "2026-03-10T10:00:00Z",
                "keywords": {"$seen": True}, "preview": "p",
            }) for i in wanted
        ]

    def one_pass(self) -> None:
        _scheduled_run(self.cfg)

    def get(self) -> tuple[int, str, str]:
        """(HTTP status, headers, body) of GET /metrics."""
        url = f"http://127.0.0.1:{self.server.server_address[1]}/metrics"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, str(r.headers), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, str(e.headers), e.read().decode()

    def read(self) -> dict[str, float]:
        code, _, body = self.get()
        assert code == 200
        return {
            series(s.name, **s.labels): s.value
            for family in text_string_to_metric_families(body) for s in family.samples
        }
