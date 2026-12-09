"""Folders routes — folder tree with descriptions and regeneration."""

from __future__ import annotations

import fnmatch
import json
import logging
import threading
from urllib.parse import quote_plus

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from mailsort.classifier.descriptions import read_regeneration_status, run_regeneration_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/folders")


@router.get("/")
async def folders_list(request: Request):
    db = request.state.db
    cfg = request.app.state.cfg
    templates = request.app.state.templates

    # Folder descriptions
    descriptions = db.execute(
        "SELECT * FROM folder_descriptions ORDER BY folder_path"
    ).fetchall()

    # Email counts per folder from audit_log
    counts = {}
    count_rows = db.execute(
        "SELECT target_folder, COUNT(*) as n FROM audit_log GROUP BY target_folder"
    ).fetchall()
    for row in count_rows:
        counts[row["target_folder"]] = row["n"]

    # Excluded patterns
    exclude_patterns = cfg.exclude_folder_patterns

    # Live folder paths (persisted by orchestrator/bootstrap on each run)
    live_folder_paths = set()
    row = db.execute("SELECT value FROM learner_state WHERE key = 'live_folder_paths'").fetchone()
    if row:
        try:
            live_folder_paths = set(json.loads(row["value"]))
        except (json.JSONDecodeError, TypeError):
            pass

    # Build folder data with exclusion and stale info
    folders = []
    for desc in descriptions:
        path = desc["folder_path"]
        excluded = any(fnmatch.fnmatch(path, pat) for pat in exclude_patterns)
        stale = bool(live_folder_paths) and path not in live_folder_paths
        depth = path.count("/")
        folders.append({
            "path": path,
            "description": desc["description"],
            "source": desc["source"],
            "email_count": counts.get(path, 0),
            "excluded": excluded,
            "stale": stale,
            "depth": depth,
            "updated_at": desc["updated_at"],
        })

    stale_count = sum(1 for f in folders if f["stale"])

    # Flash-style message from redirect after regeneration
    msg = request.query_params.get("msg", "")

    return templates.TemplateResponse(
        request=request,
        name="folders.html",
        context={
            "folders": folders,
            "exclude_patterns": exclude_patterns,
            "stale_count": stale_count,
            "nav_active": "folders",
            "msg": msg,
            "regeneration": read_regeneration_status(db),
            "regeneration_running": _job_lock.locked(),
        },
    )


_job_lock = threading.Lock()


def _start_job(cfg, **kwargs) -> bool:
    """Start a regeneration thread unless one is running. Returns False if busy."""
    if not _job_lock.acquire(blocking=False):
        return False

    def _run() -> None:
        try:
            run_regeneration_job(cfg, **kwargs)
        finally:
            _job_lock.release()

    threading.Thread(target=_run, name="describe-folders", daemon=True).start()
    return True


@router.post("/regenerate")
async def regenerate_single(request: Request, folder_path: str = Form(...)):
    """Regenerate one folder's description with the skill, in the background."""
    cfg = request.app.state.cfg
    if not cfg.anthropic_api_key:
        return RedirectResponse("/folders/?msg=Error:+ANTHROPIC_API_KEY+not+configured", status_code=303)
    if not _start_job(cfg, folder_path=folder_path):
        return RedirectResponse("/folders/?msg=Error:+a+regeneration+is+already+running", status_code=303)
    return RedirectResponse(
        f"/folders/?msg=Regenerating+{quote_plus(folder_path)};+this+takes+a+few+minutes",
        status_code=303,
    )


@router.post("/regenerate-all")
async def regenerate_all(request: Request, include_manual: str = Form("")):
    """Regenerate all folders' descriptions in one request, in the background."""
    cfg = request.app.state.cfg
    if not cfg.anthropic_api_key:
        return RedirectResponse("/folders/?msg=Error:+ANTHROPIC_API_KEY+not+configured", status_code=303)
    if not _start_job(cfg, include_manual=bool(include_manual)):
        return RedirectResponse("/folders/?msg=Error:+a+regeneration+is+already+running", status_code=303)
    return RedirectResponse(
        "/folders/?msg=Regenerating+all+folder+descriptions;+this+takes+several+minutes",
        status_code=303,
    )
