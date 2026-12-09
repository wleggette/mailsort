"""Folder description generation and regeneration.

New folders get a one-sentence description from a few sample emails, written
by the classification model (or a name-based placeholder without an API key);
existing descriptions are never replaced automatically.

Regeneration, started by the operator from the web UI, uses the
folder-descriptions skill with the description model (Opus by default): all
folders are written in one request from the evidence bundle, so exclusions
between confusable folders agree. Regenerate-all keeps manual rows unless asked
to include them; regenerating one folder replaces that folder's row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from mailsort.db.database import Database
from mailsort.jmap.models import JMAPEmail

logger = logging.getLogger(__name__)


@dataclass
class RegenerationResult:
    """Result of a folder description regeneration attempt."""

    folder_path: str
    old_description: str | None = None
    new_description: str | None = None
    skipped: bool = False
    skip_reason: str = ""
    error: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return bool(self.new_description) and not self.error and not self.skipped


@dataclass
class BulkRegenerationReport:
    """Summary of a bulk regeneration operation."""

    results: list[RegenerationResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def succeeded(self) -> int:
        return sum(1 for r in self.results if r.success)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.error)

    @property
    def skipped(self) -> int:
        return sum(1 for r in self.results if r.skipped)


FOLDER_DESCRIPTION_PROMPT = """You are helping configure an email classifier.
Given a folder name and a sample of email subjects and senders stored in it,
write a single concise sentence (under 20 words) describing what kind of emails
belong in this folder.

Folder path: {folder_path}

Sample emails (sender — subject):
{samples}

Respond with ONLY the description sentence, no quotes, no punctuation at the end"""


def generate_folder_description(
    db: Database,
    folder_path: str,
    emails: list[JMAPEmail],
    *,
    anthropic_api_key: str = "",
    llm_model: str = "claude-haiku-4-5-20251001",
    folder_description_overrides: dict[str, str] | None = None,
) -> Optional[str]:
    """Generate and store a description for a folder if one doesn't exist.

    Skips if:
    - The folder already has a description in the DB
    - The folder has a manual override in config

    Returns the description if one was generated, None if skipped.
    """
    # Skip if manual override exists
    if folder_description_overrides and folder_path in folder_description_overrides:
        return None

    # Skip if already populated
    existing = db.execute(
        "SELECT 1 FROM folder_descriptions WHERE folder_path = ?",
        (folder_path,),
    ).fetchone()
    if existing:
        return None

    # Try LLM generation
    description = None
    if anthropic_api_key and emails:
        try:
            description = _generate_via_llm(
                folder_path, emails,
                api_key=anthropic_api_key,
                model=llm_model,
            )
        except Exception:
            logger.warning("LLM description generation failed for %s, using fallback", folder_path)

    # Fallback to name-based placeholder
    if not description:
        description = _fallback_description(folder_path)

    # Store
    try:
        db.execute(
            "INSERT INTO folder_descriptions (folder_path, description, source) "
            "VALUES (?, ?, ?)",
            (folder_path, description, "auto"),
        )
        db.commit()
    except Exception:
        logger.debug("Failed to insert description for %s", folder_path)
        return None

    return description


def _generate_via_llm(
    folder_path: str,
    emails: list[JMAPEmail],
    *,
    api_key: str,
    model: str,
) -> Optional[str]:
    """Ask the LLM to describe a folder based on sample emails."""
    import anthropic

    samples = "\n".join(
        f"  {e.from_address} — {e.subject or '(no subject)'}"
        for e in emails[:15]
    )

    if not samples.strip():
        return None

    client = anthropic.Anthropic(api_key=api_key)
    response = client.messages.create(
        model=model,
        max_tokens=64,
        messages=[{
            "role": "user",
            "content": FOLDER_DESCRIPTION_PROMPT.format(
                folder_path=folder_path,
                samples=samples,
            ),
        }],
    )
    text = response.content[0].text.strip()
    return text if text else None


def _fallback_description(folder_path: str) -> str:
    """Simple name-based fallback when LLM is not available."""
    leaf = folder_path.rsplit("/", 1)[-1] if "/" in folder_path else folder_path
    return f"Emails filed under {leaf}"


def generate_descriptions_for_new_folders(
    db: Database,
    known_folder_paths: set[str],
    emails_by_folder: dict[str, list[JMAPEmail]] | None = None,
    *,
    anthropic_api_key: str = "",
    llm_model: str = "claude-haiku-4-5-20251001",
    folder_description_overrides: dict[str, str] | None = None,
) -> int:
    """Generate descriptions for any folders that don't have one yet.

    Used by the orchestrator to handle newly discovered folders.
    Returns count of descriptions generated.
    """
    count = 0
    for folder_path in sorted(known_folder_paths):
        sample_emails = (emails_by_folder or {}).get(folder_path, [])
        result = generate_folder_description(
            db, folder_path, sample_emails,
            anthropic_api_key=anthropic_api_key,
            llm_model=llm_model,
            folder_description_overrides=folder_description_overrides,
        )
        if result:
            count += 1
            logger.debug("Generated description for %s: %s", folder_path, result)
    return count




# ---------------------------------------------------------------------------
# Regeneration (user-initiated): the folder-descriptions skill with Opus
# ---------------------------------------------------------------------------

REGENERATION_STATUS_KEY = "description_regeneration"


def _current_rows(db: Database) -> dict[str, dict]:
    return {
        r["folder_path"]: {"description": r["description"], "source": r["source"]}
        for r in db.execute("SELECT folder_path, description, source FROM folder_descriptions")
    }


def _store(db: Database, folder_path: str, description: str) -> None:
    db.execute(
        "INSERT INTO folder_descriptions (folder_path, description, source, generated_at, updated_at) "
        "VALUES (?, ?, 'auto', datetime('now'), datetime('now')) "
        "ON CONFLICT(folder_path) DO UPDATE SET description = excluded.description, "
        "source = 'auto', updated_at = excluded.updated_at",
        (folder_path, description),
    )


def _generate(db, folder_paths, excluded_paths, targets, fixed, *, api_key, model, client):
    from mailsort.classifier.description_evidence import build_evidence
    from mailsort.classifier.description_skill import generate_descriptions

    evidence = build_evidence(db, folder_paths, excluded_paths=excluded_paths)
    return generate_descriptions(
        evidence=evidence, target_paths=targets, fixed=fixed,
        api_key=api_key, model=model, client=client,
    )


def regenerate_all_descriptions(
    db: Database,
    folder_paths: list[str] | set[str],
    *,
    model: str,
    excluded_paths: list[str] | set[str] = (),
    anthropic_api_key: str = "",
    folder_description_overrides: dict[str, str] | None = None,
    include_manual: bool = False,
    only: list[str] | set[str] | None = None,
    client=None,
) -> BulkRegenerationReport:
    """Regenerate descriptions for all classifier folders in one request.

    Manual rows are kept and sent as fixed text unless *include_manual*;
    config overrides are always kept. With *only*, just those folders are
    written (manual or not) and every other folder is fixed. On failure
    nothing is stored.
    """
    report = BulkRegenerationReport()
    paths = sorted(set(folder_paths))
    overrides = folder_description_overrides or {}
    current = _current_rows(db)

    targets: list[str] = []
    fixed: dict[str, str] = {}
    if only is not None:
        paths = sorted(set(paths) | set(only))
    for p in paths:
        if only is not None and p not in only:
            if p in overrides or p in current:
                fixed[p] = overrides.get(p) or current[p]["description"]
        elif p in overrides:
            fixed[p] = overrides[p]
            report.results.append(RegenerationResult(p, skipped=True, skip_reason="manual override in config"))
        elif only is None and not include_manual and current.get(p, {}).get("source") == "manual":
            fixed[p] = current[p]["description"]
            report.results.append(RegenerationResult(p, skipped=True, skip_reason="manual description kept"))
        else:
            targets.append(p)

    if not targets:
        return report
    if not anthropic_api_key and client is None:
        report.error = "no Anthropic API key configured"
        return report

    try:
        gen = _generate(db, paths, excluded_paths, targets, fixed,
                        api_key=anthropic_api_key, model=model, client=client)
    except Exception as e:  # noqa: BLE001 - reported to the operator
        logger.warning("Description regeneration failed: %s", e)
        report.error = str(e)
        return report

    report.notes = gen.notes
    for p in targets:
        result = RegenerationResult(p, old_description=current.get(p, {}).get("description"))
        if p in gen.descriptions:
            _store(db, p, gen.descriptions[p])
            result.new_description = gen.descriptions[p]
        else:
            result.error = "missing from the model's reply"
        report.results.append(result)
    db.commit()
    logger.info(
        "Regenerated %d folder description(s) with %s; %d kept, %d missing",
        report.succeeded, model, report.skipped, report.failed,
    )
    return report


def regenerate_folder_description(
    db: Database,
    folder_path: str,
    folder_paths: list[str] | set[str],
    *,
    model: str,
    excluded_paths: list[str] | set[str] = (),
    anthropic_api_key: str = "",
    folder_description_overrides: dict[str, str] | None = None,
    client=None,
) -> RegenerationResult:
    """Regenerate one folder's description with every other folder's text fixed.

    Replaces the folder's row even when it is manual: the operator asked for it.
    """
    result = RegenerationResult(folder_path=folder_path)
    overrides = folder_description_overrides or {}
    if folder_path in overrides:
        result.skipped = True
        result.skip_reason = "manual override in config"
        return result

    current = _current_rows(db)
    result.old_description = current.get(folder_path, {}).get("description")
    if not anthropic_api_key and client is None:
        result.error = "no Anthropic API key configured"
        return result

    paths = sorted(set(folder_paths) | {folder_path})
    fixed = {p: current[p]["description"] for p in paths if p != folder_path and p in current}
    fixed.update({p: d for p, d in overrides.items() if p in paths and p != folder_path})

    try:
        gen = _generate(db, paths, excluded_paths, [folder_path], fixed,
                        api_key=anthropic_api_key, model=model, client=client)
    except Exception as e:  # noqa: BLE001 - reported to the operator
        logger.warning("Regeneration failed for %s: %s", folder_path, e)
        result.error = str(e)
        return result

    result.notes = gen.notes
    new_desc = gen.descriptions.get(folder_path)
    if not new_desc:
        result.error = "missing from the model's reply"
        return result
    _store(db, folder_path, new_desc)
    db.commit()
    result.new_description = new_desc
    logger.info("Regenerated description for %s: %r → %r", folder_path, result.old_description, new_desc)
    return result


def classifier_folders(db: Database, exclude_patterns: list[str]) -> tuple[list[str], list[str]]:
    """Return (classifier folders, excluded folders) from the last run's folder list."""
    import fnmatch
    import json

    row = db.execute("SELECT value FROM learner_state WHERE key = 'live_folder_paths'").fetchone()
    live = sorted(json.loads(row["value"])) if row else []
    known = {r["folder_path"] for r in db.execute("SELECT folder_path FROM folder_descriptions")}
    excluded = sorted(
        p for p in known - set(live)
        if any(fnmatch.fnmatch(p, pat) for pat in exclude_patterns)
    )
    return live, excluded


def _set_status(db: Database, status: dict) -> None:
    import json

    db.execute(
        "INSERT OR REPLACE INTO learner_state (key, value) VALUES (?, ?)",
        (REGENERATION_STATUS_KEY, json.dumps(status)),
    )
    db.commit()


def read_regeneration_status(db: Database) -> dict | None:
    import json

    row = db.execute(
        "SELECT value FROM learner_state WHERE key = ?", (REGENERATION_STATUS_KEY,)
    ).fetchone()
    return json.loads(row["value"]) if row else None


def run_regeneration_job(
    cfg,
    *,
    folder_path: str | None = None,
    include_manual: bool = False,
    client=None,
) -> None:
    """Run a regeneration and record its progress in learner_state.

    One Opus request takes several minutes, so the web routes run this in a
    thread with its own database connection.
    """
    from datetime import datetime, timezone

    def now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    db = Database(cfg.db_path)
    db.connect()
    status = {
        "state": "running", "started_at": now(), "folder": folder_path,
        "include_manual": include_manual, "model": cfg.classification.description_model,
    }
    try:
        _set_status(db, status)
        folders, excluded = classifier_folders(db, cfg.exclude_folder_patterns)
        if not folders:
            raise RuntimeError("no folder list yet; it is recorded by the first scheduled run")
        common = dict(
            model=cfg.classification.description_model,
            excluded_paths=excluded,
            anthropic_api_key=cfg.anthropic_api_key,
            folder_description_overrides=cfg.folder_description_overrides,
            client=client,
        )
        if folder_path:
            r = regenerate_folder_description(db, folder_path, folders, **common)
            status.update(
                state="failed" if r.error else "done",
                succeeded=int(r.success), skipped=int(r.skipped), failed=int(bool(r.error)),
                error=r.error or r.skip_reason, notes=r.notes,
            )
        else:
            rep = regenerate_all_descriptions(db, folders, include_manual=include_manual, **common)
            status.update(
                state="failed" if rep.error else "done",
                succeeded=rep.succeeded, skipped=rep.skipped, failed=rep.failed,
                error=rep.error, notes=rep.notes,
            )
    except Exception as e:  # noqa: BLE001 - recorded for the folders page
        logger.exception("Description regeneration job failed")
        status.update(state="failed", error=str(e))
    finally:
        status["finished_at"] = now()
        try:
            _set_status(db, status)
        finally:
            db.close()
