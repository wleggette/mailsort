"""Evidence bundle for folder-description generation.

Collects, from the audit log and rules table, what is known about where mail
belongs: operator-filed mail per folder, active rules, LLM and rule moves, and
the misroutes between folders (operator corrections of mailsort moves, and
operator filings that disagree with the LLM's suggestion). The bundle is the
user message sent with the folder-descriptions skill.

Run as a module against a copy of the database to print the bundle:
``python -m mailsort.classifier.description_evidence <db-path>``.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from mailsort.db.database import Database

OPERATOR_SOURCES = ("manual", "correction")

# Caps keep the bundle near 40k tokens for about 40 folders.
MAX_SENDERS = 12
MAX_SUBJECTS_PER_SENDER = 3
MAX_LIST_IDS = 8
MAX_MISROUTE_EXAMPLES = 6
MAX_LLM_SENDERS = 8


@dataclass
class _FolderEvidence:
    path: str
    operator_rows: list[dict] = field(default_factory=list)
    rule_moves: int = 0
    llm_moves: int = 0
    llm_rows: list[dict] = field(default_factory=list)
    rules: list[dict] = field(default_factory=list)
    # (other folder, row) pairs
    misroutes_in: list[tuple[str, dict]] = field(default_factory=list)
    misroutes_out: list[tuple[str, dict]] = field(default_factory=list)


def build_evidence(
    db: Database,
    folder_paths: list[str] | set[str],
    *,
    excluded_paths: list[str] | set[str] = (),
    current_descriptions: dict[str, dict] | None = None,
    exclude_email_ids: set[str] | None = None,
) -> str:
    """Return the evidence bundle as markdown text.

    *folder_paths* are the folders the classifier may choose (the live tree
    minus excluded folders). *current_descriptions* maps a path to
    ``{"description": str, "source": "auto"|"manual"}``; pass None to leave
    descriptions out of the bundle. *exclude_email_ids* removes those emails
    from every section (the evaluation holds them out).
    """
    paths = sorted(set(folder_paths))
    path_set = set(paths)
    skip = exclude_email_ids or set()
    ev = {p: _FolderEvidence(p) for p in paths}

    # Operator-filed mail: latest manual/correction row per email.
    rows = db.execute(
        "SELECT a.email_id, a.from_address, a.from_domain, a.subject, a.list_id, "
        "       a.target_folder, a.source_folder, a.classification_source, a.created_at "
        "FROM audit_log a "
        "WHERE a.classification_source IN ('manual','correction') AND a.moved = 1 "
        "  AND a.id = (SELECT MAX(a2.id) FROM audit_log a2 WHERE a2.email_id = a.email_id "
        "              AND a2.classification_source IN ('manual','correction') AND a2.moved = 1) "
        "ORDER BY a.id DESC"
    ).fetchall()
    for r in rows:
        if r["email_id"] in skip or r["target_folder"] not in path_set:
            continue
        ev[r["target_folder"]].operator_rows.append(dict(r))

    # Mailsort moves per folder (rule and LLM).
    for r in db.execute(
        "SELECT target_folder, classification_source, COUNT(DISTINCT email_id) AS n "
        "FROM audit_log WHERE moved = 1 AND classification_source IN ('rule','llm') "
        "GROUP BY 1, 2"
    ).fetchall():
        if r["target_folder"] in path_set:
            if r["classification_source"] == "rule":
                ev[r["target_folder"]].rule_moves = r["n"]
            else:
                ev[r["target_folder"]].llm_moves = r["n"]

    for r in db.execute(
        "SELECT email_id, from_address, subject, target_folder, llm_reasoning "
        "FROM audit_log WHERE moved = 1 AND classification_source = 'llm' "
        "ORDER BY id DESC"
    ).fetchall():
        if r["email_id"] not in skip and r["target_folder"] in path_set:
            ev[r["target_folder"]].llm_rows.append(dict(r))

    # Active rules.
    for r in db.execute(
        "SELECT rule_type, condition_value, target_folder_path, confidence, hit_count, source "
        "FROM rules WHERE active = 1 ORDER BY hit_count DESC, condition_value"
    ).fetchall():
        if r["target_folder_path"] in path_set:
            ev[r["target_folder_path"]].rules.append(dict(r))

    # Misroutes A: mailsort moved to X, operator corrected to Y.
    for r in db.execute(
        "SELECT DISTINCT p.email_id, p.from_address, p.subject, p.target_folder AS wrong, "
        "       p.classification_source AS by_source, c.target_folder AS right "
        "FROM audit_log c JOIN audit_log p ON p.email_id = c.email_id AND p.id < c.id "
        "WHERE c.classification_source = 'correction' AND c.moved = 1 "
        "  AND p.moved = 1 AND p.classification_source IN ('rule','llm') "
        "  AND p.target_folder != c.target_folder"
    ).fetchall():
        _add_misroute(ev, dict(r), skip, kind="corrected")

    # Misroutes B: LLM suggested X (left in inbox), operator filed to Y.
    for r in db.execute(
        "WITH ls AS (SELECT email_id, MAX(id) AS id FROM audit_log "
        "            WHERE classification_source = 'llm' AND moved = 0 GROUP BY email_id) "
        "SELECT s.email_id, s.from_address, s.subject, s.target_folder AS wrong, "
        "       'llm-suggestion' AS by_source, m.target_folder AS right "
        "FROM ls JOIN audit_log s ON s.id = ls.id "
        "JOIN audit_log m ON m.email_id = s.email_id AND m.id > s.id "
        "  AND m.classification_source = 'manual' AND m.moved = 1 "
        "WHERE s.target_folder != m.target_folder"
    ).fetchall():
        _add_misroute(ev, dict(r), skip, kind="suggested")

    return _render(ev, paths, sorted(set(excluded_paths)), current_descriptions)


def _add_misroute(ev: dict[str, _FolderEvidence], r: dict, skip: set[str], *, kind: str) -> None:
    if r["email_id"] in skip:
        return
    r["kind"] = kind
    if r["right"] in ev:
        ev[r["right"]].misroutes_in.append((r["wrong"], r))
    if r["wrong"] in ev:
        ev[r["wrong"]].misroutes_out.append((r["right"], r))


def _render(
    ev: dict[str, _FolderEvidence],
    paths: list[str],
    excluded: list[str],
    current: dict[str, dict] | None,
) -> str:
    out: list[str] = ["# Folder evidence", ""]
    out.append(
        f"{len(paths)} folders are classifier targets. The classifier may also answer "
        "INBOX (leave the mail in the inbox)."
    )
    if excluded:
        out.append(
            "Excluded folders (not classifier targets; mail is never filed there "
            "automatically): " + ", ".join(excluded)
        )
    out.append("")

    # Confusable pairs, most frequent first.
    pairs: Counter = Counter()
    for f in ev.values():
        for wrong, _ in f.misroutes_in:
            pairs[(wrong, f.path)] += 1
    out.append("## Misroute summary (mailsort's folder → operator's folder, count)")
    out.append("")
    out.append(
        "INBOX on the left means the LLM chose to leave the mail in the inbox; the "
        "operator then filed it."
    )
    out.append("")
    if pairs:
        for (wrong, right), n in pairs.most_common(40):
            out.append(f"- {wrong} → {right}: {n}")
    else:
        out.append("- none recorded")
    out.append("")

    # Senders the operator files to more than one folder: the sender alone
    # does not decide the folder, so descriptions must use the subject.
    spread: dict[str, Counter] = defaultdict(Counter)
    for f in ev.values():
        for r in f.operator_rows:
            if r["from_address"]:
                spread[r["from_address"]][f.path] += 1
    multi = sorted(
        ((s, c) for s, c in spread.items() if len(c) > 1),
        key=lambda sc: -sum(sc[1].values()),
    )
    out.append("## Senders the operator files to more than one folder (folder: count)")
    out.append("")
    if multi:
        for s, c in multi[:30]:
            out.append(f"- {s}: " + ", ".join(f"{p}: {n}" for p, n in c.most_common()))
    else:
        out.append("- none")
    out.append("")

    for p in paths:
        out.extend(_render_folder(ev[p], (current or {}).get(p), show_current=current is not None))
    return "\n".join(out)


def _render_folder(f: _FolderEvidence, cur: dict | None, *, show_current: bool) -> list[str]:
    out = [f"## {f.path}", ""]
    if show_current:
        if cur:
            out.append(f"Current description ({cur.get('source', 'auto')}): {cur['description']}")
        else:
            out.append("Current description: none")
    n_inbox = sum(1 for r in f.operator_rows if r["source_folder"] != r["target_folder"])
    out.append(
        f"Counts: operator-filed {len(f.operator_rows)} ({n_inbox} moved by the operator "
        f"out of another folder or the inbox, the rest found in the folder at setup); "
        f"rule moves {f.rule_moves}; LLM moves {f.llm_moves}"
    )

    if f.rules:
        out.append("Active rules: " + "; ".join(
            f"{r['rule_type']} {r['condition_value']} ({r['hit_count']} hits)" for r in f.rules[:25]
        ) + (f"; and {len(f.rules) - 25} more" if len(f.rules) > 25 else ""))
    else:
        out.append("Active rules: none")

    by_sender: dict[str, list[dict]] = defaultdict(list)
    for r in f.operator_rows:
        by_sender[r["from_address"] or "(unknown)"].append(r)
    if by_sender:
        out.append("Operator-filed senders (count: sample subjects):")
        ranked = sorted(by_sender.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        for sender, rs in ranked[:MAX_SENDERS]:
            subjects = _distinct([r["subject"] or "(no subject)" for r in rs])[:MAX_SUBJECTS_PER_SENDER]
            out.append(f"- {sender} ({len(rs)}): " + " | ".join(_clip(s) for s in subjects))
        if len(ranked) > MAX_SENDERS:
            rest = ranked[MAX_SENDERS:]
            domains = Counter((s.split("@")[-1] if "@" in s else s) for s, _ in rest)
            out.append(
                f"- {len(rest)} more senders, domains: "
                + ", ".join(f"{d} ({n})" for d, n in domains.most_common(10))
            )
    list_ids = Counter(r["list_id"] for r in f.operator_rows if r["list_id"])
    if list_ids:
        out.append("List-ids: " + ", ".join(f"{l} ({n})" for l, n in list_ids.most_common(MAX_LIST_IDS)))

    if f.llm_rows:
        llm_senders = Counter(r["from_address"] for r in f.llm_rows)
        out.append("LLM moves here, top senders: " + ", ".join(
            f"{s} ({n})" for s, n in llm_senders.most_common(MAX_LLM_SENDERS)
        ))

    if f.misroutes_in:
        out.append("Misroutes into this folder (mailsort chose another folder, the operator filed here):")
        out.extend(_render_misroutes(f.misroutes_in))
    if f.misroutes_out:
        out.append("Misroutes out of this folder (mailsort chose this folder, the operator filed elsewhere):")
        out.extend(_render_misroutes(f.misroutes_out))
    out.append("")
    return out


def _render_misroutes(items: list[tuple[str, dict]]) -> list[str]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for other, r in items:
        grouped[other].append(r)
    lines = []
    for other, rs in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
        kinds = Counter(r["kind"] for r in rs)
        examples = _distinct([f"{r['from_address']} — {_clip(r['subject'] or '(no subject)')}" for r in rs])
        lines.append(
            f"- {other}: {len(rs)} ({kinds['corrected']} corrected after a move, "
            f"{kinds['suggested']} LLM suggestions the operator filed differently); e.g. "
            + "; ".join(examples[:MAX_MISROUTE_EXAMPLES])
        )
    return lines


def _distinct(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for i in items:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def _clip(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def live_folder_paths(db: Database) -> list[str]:
    """Folder paths recorded by the most recent run (excluded folders already removed)."""
    row = db.execute("SELECT value FROM learner_state WHERE key = 'live_folder_paths'").fetchone()
    return sorted(json.loads(row["value"])) if row else []


def current_descriptions(db: Database) -> dict[str, dict]:
    return {
        r["folder_path"]: {"description": r["description"], "source": r["source"]}
        for r in db.execute("SELECT folder_path, description, source FROM folder_descriptions")
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("db")
    ap.add_argument("--with-current", action="store_true", help="include current descriptions")
    ap.add_argument("--exclude-ids", help="file with one email_id per line to hold out")
    args = ap.parse_args()
    db = Database(args.db)
    db.connect()
    skip = set()
    if args.exclude_ids:
        with open(args.exclude_ids) as fh:
            skip = {line.strip() for line in fh if line.strip()}
    paths = live_folder_paths(db)
    print(build_evidence(
        db, paths,
        current_descriptions=current_descriptions(db) if args.with_current else None,
        exclude_email_ids=skip,
    ))


if __name__ == "__main__":
    main()
