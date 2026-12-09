"""Folder-description evaluation: does Haiku file held-out operator mail as well
with one set of folder descriptions as with another?

Every stage reads a copy of the production database (opened read-only) and
writes only into the run directory. Fastmail is used read-only (Mailbox/get,
Email/get). Keys come from the environment (ANTHROPIC_API_KEY,
FASTMAIL_API_TOKEN) and are never written anywhere.

Stages, run in order, each its own subcommand:

  select   --db DB --run RUN
      Held-out set: latest operator filing (manual/correction, moved) per email
      into a live folder, minus mail an active rule matches; operator moves
      first, then setup rows; at most 10 per folder and 2 per sender in a
      folder; seed 20261208. Writes heldout.jsonl and heldout_summary.md.
  fetch    --db DB --run RUN
      Email/get for the held-out ids, extract_features as the orchestrator
      does, rule check repeated on the real features. Writes features.jsonl
      and fetch_report.json.
  config   --db DB --run RUN --name NAME (--current | --before-json PATH |
           --generate [--fixed-manual] [--model M])
      A configuration: folder → description for the live folders, written
      as configs/NAME.json and configs/NAME.txt (the text the prompt gets).
      --current: the snapshot's folder_descriptions table. --before-json: a
      saved [path, description, source, ...] row list. --generate: the
      folder-descriptions skill through generate_descriptions, evidence built
      with the held-out ids excluded; --fixed-manual keeps the snapshot's
      manual rows and generates the rest. Generation saves the evidence, notes,
      raw reply and usage under configs/NAME/.
  classify --db DB --run RUN --config NAME [--label LABEL] [--workers 8]
      LLMClassifier.classify (production code and settings) on every held-out
      email. Writes results/LABEL.jsonl and results/LABEL.usage.json.
  report   --run RUN --labels a,a-repeat,b,c [--compare a:c,...]
      Writes report.md.

Run in the production image on edwin with PYTHONPATH pointing at the synced
source, e.g.
  docker run --rm --env-file /etc/mailsort/mailsort.secrets \\
    -v ~/agent/mailsort/eval-2026-12-08:/eval -e PYTHONPATH=/eval/src \\
    mailsort-mailsort python /eval/scripts/description_eval/evaluate.py \\
    select --db /eval/eval-source.db --run /eval/iter1
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from mailsort.db.database import Database

SEED = 20261208
PER_FOLDER = 10
PER_SENDER = 2
EXCLUDED_PATHS = ["Affairs/Uncommon", "Archive/Local", "Ocient/Receipts"]
SESSION_URL = "https://api.fastmail.com/jmap/session"
HAIKU = "claude-haiku-4-5-20251001"
# Production thresholds (/opt/kaylix/edwin/mailsort/config.yaml).
RULE_MOVE, LLM_MOVE, LLM_MOVE_CONTACT = 0.85, 0.80, 0.93
PRICES = {  # $ per MTok: input, output
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-5-5": (4.0, 20.0),
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def open_db(path: str) -> Database:
    """Open the snapshot read-only (Database.connect would switch it to WAL)."""
    db = Database(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    db._conn = conn
    return db


def live_paths(db: Database) -> list[str]:
    row = db.execute("SELECT value FROM learner_state WHERE key = 'live_folder_paths'").fetchone()
    return sorted(json.loads(row["value"]))


def rule_engine(db: Database):
    from mailsort.classifier.rules import RuleEngine
    from mailsort.config import ThresholdsConfig

    return RuleEngine(db, ThresholdsConfig(rule_move=RULE_MOVE), record_hits=False)


def read_jsonl(path: Path) -> list[dict]:
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, default=str) + "\n")


def format_descriptions(desc: dict[str, str]) -> str:
    """Same text as orchestrator._load_folder_descriptions."""
    if not desc:
        return "(no folder descriptions available)"
    return "\n".join(f"- {p}: {d}" for p, d in sorted(desc.items()))


def cost(model: str, usage: dict) -> float:
    key = next(k for k in PRICES if model.startswith(k))
    pin, pout = PRICES[key]
    inp = usage.get("input_tokens", 0) + 1.25 * usage.get("cache_creation_input_tokens", 0) \
        + 0.1 * usage.get("cache_read_input_tokens", 0)
    return (inp * pin + usage.get("output_tokens", 0) * pout) / 1e6


# ---------------------------------------------------------------------------
# select
# ---------------------------------------------------------------------------

def cmd_select(args) -> None:
    run = Path(args.run)
    run.mkdir(parents=True, exist_ok=True)
    db = open_db(args.db)
    live = live_paths(db)
    live_set = set(live)
    engine = rule_engine(db)

    rows = [dict(r) for r in db.execute(
        "SELECT a.id, a.email_id, a.thread_id, a.from_address, a.from_domain, a.subject, "
        "       a.list_id, a.source_folder, a.target_folder, a.classification_source, a.created_at "
        "FROM audit_log a "
        "WHERE a.classification_source IN ('manual','correction') AND a.moved = 1 "
        "  AND a.id = (SELECT MAX(a2.id) FROM audit_log a2 WHERE a2.email_id = a.email_id "
        "              AND a2.classification_source IN ('manual','correction') AND a2.moved = 1) "
        "ORDER BY a.id"
    ).fetchall()]
    n_all = len(rows)
    rows = [r for r in rows if r["target_folder"] in live_set]
    n_live = len(rows)

    rule_hits: Counter = Counter()
    eligible = []
    for r in rows:
        feats = SimpleNamespace(
            list_id=r["list_id"], from_address=r["from_address"] or "",
            from_domain=r["from_domain"] or "", subject=r["subject"] or "",
        )
        hit = engine.classify(feats)
        if hit:
            rule_hits[r["target_folder"]] += 1
            continue
        eligible.append(r)

    # LLM classifications made before the operator's filing.
    llm: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
    for x in db.execute(
        "SELECT id, email_id, target_folder, moved FROM audit_log WHERE classification_source = 'llm'"
    ).fetchall():
        llm[x["email_id"]].append((x["id"], x["target_folder"], x["moved"]))

    by_folder: dict[str, list[dict]] = defaultdict(list)
    for r in eligible:
        by_folder[r["target_folder"]].append(r)

    rng = random.Random(SEED)
    chosen = []
    summary = []
    for folder in live:
        cands = sorted(by_folder.get(folder, []), key=lambda r: r["id"])
        moved = [r for r in cands if r["source_folder"] != r["target_folder"]]
        setup = [r for r in cands if r["source_folder"] == r["target_folder"]]
        rng.shuffle(moved)
        rng.shuffle(setup)
        per_sender: Counter = Counter()
        picked = []
        for r in moved + setup:
            if len(picked) >= PER_FOLDER:
                break
            s = (r["from_address"] or "").lower()
            if per_sender[s] >= PER_SENDER:
                continue
            per_sender[s] += 1
            picked.append(r)
        for r in picked:
            prior = [x for x in llm.get(r["email_id"], []) if x[0] < r["id"]]
            wrong = sorted({t for _, t, _ in prior if t != folder})
            chosen.append({
                "email_id": r["email_id"],
                "truth": folder,
                "kind": "moved" if r["source_folder"] != r["target_folder"] else "setup",
                "classification_source": r["classification_source"],
                "source_folder": r["source_folder"],
                "from_address": r["from_address"],
                "subject": r["subject"],
                "audit_id": r["id"],
                "hard": bool(wrong),
                "llm_wrong_folders": wrong,
                "llm_seen": bool(prior),
            })
        summary.append((folder, len(cands), len(moved), len(setup), rule_hits[folder],
                        len(picked), sum(1 for r in picked if r["source_folder"] != folder),
                        sum(1 for c in chosen[-len(picked):] if c["hard"]) if picked else 0))

    write_jsonl(run / "heldout.jsonl", chosen)
    lines = [
        "# Held-out set", "",
        f"Operator filings (latest per email): {n_all}; into live folders: {n_live}; "
        f"matched by an active rule (excluded): {sum(rule_hits.values())}; eligible: {len(eligible)}.",
        f"Selected: {len(chosen)} emails, {sum(c['hard'] for c in chosen)} hard. Seed {SEED}.", "",
        "| Folder | eligible | of which operator moves | setup | rule-matched (excluded) | selected | selected moves | hard |",
        "|---|---|---|---|---|---|---|---|",
    ]
    lines += [f"| {f} | {e} | {m} | {s} | {rh} | {n} | {nm} | {h} |" for f, e, m, s, rh, n, nm, h in summary]
    (run / "heldout_summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def cmd_fetch(args) -> None:
    from mailsort.classifier.features import extract_features
    from mailsort.jmap.client import JMAPClient
    from mailsort.jmap.mailbox_tree import MailboxTree

    run = Path(args.run)
    db = open_db(args.db)
    engine = rule_engine(db)
    held = read_jsonl(run / "heldout.jsonl")
    ids = [h["email_id"] for h in held]

    jmap = JMAPClient(os.environ["FASTMAIL_API_TOKEN"], SESSION_URL)
    tree = MailboxTree.build(jmap.get_all_mailboxes())
    got = {}
    for i in range(0, len(ids), 50):
        for email in jmap.get_emails(ids[i:i + 50]):
            got[email.id] = email
    jmap.close()

    out, missing, rule_matched, elsewhere = [], [], [], []
    for h in held:
        email = got.get(h["email_id"])
        if email is None:
            missing.append(h)
            continue
        f = extract_features(email)
        hit = engine.classify(f)
        if hit:
            rule_matched.append({**h, "rule_folder": hit.folder_path, "rule_id": hit.rule_id})
            continue
        current = sorted(filter(None, (tree.path_for(m) for m in f.current_mailbox_ids)))
        if h["truth"] not in current:
            elsewhere.append({**h, "current": current})
        out.append({"email_id": h["email_id"], "features": json.loads(f.model_dump_json())})

    write_jsonl(run / "features.jsonl", out)
    rep = {
        "requested": len(ids), "fetched": len(got), "kept": len(out),
        "missing": [{k: m[k] for k in ("email_id", "truth", "from_address", "subject")} for m in missing],
        "rule_matched_on_real_features": [
            {k: m[k] for k in ("email_id", "truth", "from_address", "subject", "rule_folder", "rule_id")}
            for m in rule_matched],
        "not_currently_in_truth_folder": [
            {k: m[k] for k in ("email_id", "truth", "from_address", "subject", "current")}
            for m in elsewhere],
    }
    (run / "fetch_report.json").write_text(json.dumps(rep, indent=2))
    print(f"requested {len(ids)}, fetched {len(got)}, missing {len(missing)}, "
          f"rule-matched on real features {len(rule_matched)}, kept {len(out)}, "
          f"kept but not currently in the truth folder {len(elsewhere)}")


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

class _CapturingClient:
    """Anthropic client whose beta.messages.stream records the final message."""

    def __init__(self, real):
        self.final = None
        outer = self

        class _Stream:
            def __init__(self, cm):
                self._cm = cm

            def __enter__(self):
                self._s = self._cm.__enter__()
                return self

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

            def get_final_message(self):
                outer.final = self._s.get_final_message()
                return outer.final

        self.beta = SimpleNamespace(messages=SimpleNamespace(
            stream=lambda **kw: _Stream(real.beta.messages.stream(**kw))))


def cmd_config(args) -> None:
    run = Path(args.run)
    db = open_db(args.db)
    live = live_paths(db)
    cfg_dir = run / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    meta: dict = {"name": args.name}

    if args.current:
        rows = db.execute("SELECT folder_path, description, source FROM folder_descriptions").fetchall()
        desc = {r["folder_path"]: r["description"] for r in rows if r["folder_path"] in live}
        meta["sources"] = dict(Counter(r["source"] for r in rows if r["folder_path"] in live))
    elif args.before_json:
        rows = json.loads(Path(args.before_json).read_text())
        desc = {r[0]: r[1] for r in rows if r[0] in live}
        meta["sources"] = dict(Counter(r[2] for r in rows if r[0] in live))
    elif args.generate:
        import anthropic
        from mailsort.classifier.description_evidence import build_evidence
        from mailsort.classifier.description_skill import generate_descriptions, load_skill_text

        held_ids = {h["email_id"] for h in read_jsonl(run / "heldout.jsonl")}
        fixed = None
        targets = live
        if args.fixed_manual:
            fixed = {r["folder_path"]: r["description"] for r in db.execute(
                "SELECT folder_path, description FROM folder_descriptions WHERE source = 'manual'")
                if r["folder_path"] in live}
            targets = [p for p in live if p not in fixed]
        evidence = build_evidence(db, live, excluded_paths=EXCLUDED_PATHS,
                                  current_descriptions=None, exclude_email_ids=held_ids)
        gen_dir = cfg_dir / args.name
        gen_dir.mkdir(exist_ok=True)
        (gen_dir / "evidence.md").write_text(evidence)
        skill = load_skill_text()
        (gen_dir / "skill.md").write_text(skill)
        client = _CapturingClient(anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"]))
        t0 = time.monotonic()
        error = None
        result = None
        try:
            result = generate_descriptions(evidence=evidence, target_paths=targets, fixed=fixed,
                                           model=args.model, client=client)
        except Exception as e:  # recorded, then re-raised below
            error = f"{type(e).__name__}: {e}"
        msg = client.final
        if msg is not None:
            (gen_dir / "raw_reply.txt").write_text(
                next((b.text for b in msg.content if b.type == "text"), ""))
            gen_meta = {
                "model": args.model, "served_model": msg.model, "stop_reason": msg.stop_reason,
                "usage": json.loads(msg.usage.model_dump_json()),
                "seconds": round(time.monotonic() - t0, 1),
                "error": error,
            }
            gen_meta["cost_usd"] = cost("claude-opus-5-5", gen_meta["usage"])
            (gen_dir / "usage.json").write_text(json.dumps(gen_meta, indent=2))
            meta["generation"] = gen_meta
        if error:
            (cfg_dir / f"{args.name}.json").write_text(json.dumps(meta, indent=2))
            raise SystemExit(f"generation failed: {error}")
        (gen_dir / "notes.json").write_text(json.dumps(result.notes, indent=2))
        desc = dict(result.descriptions)
        if fixed:
            desc.update(fixed)
        meta["missing"] = result.missing
        meta["fixed"] = sorted(fixed or {})
    else:
        raise SystemExit("one of --current, --before-json, --generate is required")

    meta["missing_live_folders"] = sorted(set(live) - set(desc))
    meta["descriptions"] = dict(sorted(desc.items()))
    text = format_descriptions(desc)
    (cfg_dir / f"{args.name}.json").write_text(json.dumps(meta, indent=2))
    (cfg_dir / f"{args.name}.txt").write_text(text + "\n")
    print(f"{args.name}: {len(desc)} folders, missing {meta['missing_live_folders']}, "
          f"{len(text)} chars")


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------

class _UsageMessages:
    def __init__(self, inner):
        self._inner = inner
        self._lock = threading.Lock()
        self.usage: Counter = Counter()
        self.calls = 0
        self.local = threading.local()

    def create(self, **kw):
        self.local.raw = None
        r = self._inner.create(**kw)
        self.local.raw = r.content[0].text if r.content else ""
        u = r.usage
        with self._lock:
            self.calls += 1
            for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                      "cache_read_input_tokens"):
                self.usage[k] += getattr(u, k, 0) or 0
        return r


def _parse_raw(text) -> dict:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1].removesuffix("```").strip()
    try:
        d = json.loads(t)
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def cmd_classify(args) -> None:
    from mailsort.classifier.features import load_contacts
    from mailsort.classifier.llm import LLMClassifier
    from mailsort.config import ClassificationConfig, ThresholdsConfig
    from mailsort.jmap.models import EmailFeatures

    run = Path(args.run)
    label = args.label or args.config
    db = open_db(args.db)
    live = live_paths(db)
    contacts = load_contacts(db)
    text = (run / "configs" / f"{args.config}.txt").read_text().rstrip("\n")
    held = {h["email_id"]: h for h in read_jsonl(run / "heldout.jsonl")}
    feats = [(r["email_id"], EmailFeatures.model_validate(r["features"]))
             for r in read_jsonl(run / "features.jsonl")]

    cfg = ClassificationConfig(
        thresholds=ThresholdsConfig(rule_move=RULE_MOVE, llm_move=LLM_MOVE,
                                    llm_move_known_contact=LLM_MOVE_CONTACT),
        correction_penalty=0.15, llm_model=HAIKU,
    )
    clf = LLMClassifier(api_key=os.environ["ANTHROPIC_API_KEY"], config=cfg,
                        valid_folder_paths=set(live))
    meter = _UsageMessages(clf._client.messages)
    clf._client = SimpleNamespace(messages=meter)

    def one(item):
        eid, f = item
        contact = contacts.get(f.from_address)
        attempts = 0
        while True:
            attempts += 1
            c = clf.classify(f, text, contact=contact)
            if c.reasoning != "api_error" or attempts >= 4:
                break
            time.sleep(5 * attempts)
        h = held[eid]
        raw = _parse_raw(meter.local.raw)
        return {
            "email_id": eid, "label": label, "config": args.config,
            "truth": h["truth"], "predicted": c.folder_path, "confidence": c.confidence,
            "reasoning": c.reasoning, "known_contact": contact is not None,
            "hard": h["hard"], "from_address": f.from_address, "subject": f.subject,
            "attempts": attempts,
            # The model's own answer before LLMClassifier validates the folder.
            "raw_folder": raw.get("folder"), "raw_confidence": raw.get("confidence"),
        }

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        results = list(ex.map(one, feats))
    write_jsonl(run / "results" / f"{label}.jsonl", results)
    usage = {"model": HAIKU, "calls": meter.calls, **meter.usage,
             "seconds": round(time.monotonic() - t0, 1),
             "api_errors": sum(r["reasoning"] == "api_error" for r in results),
             "parse_errors": sum(r["reasoning"] == "parse_error" for r in results)}
    usage["cost_usd"] = round(cost(HAIKU, usage), 4)
    (run / "results" / f"{label}.usage.json").write_text(json.dumps(usage, indent=2))
    acc = sum(r["predicted"] == r["truth"] for r in results) / len(results)
    print(f"{label}: {len(results)} emails, accuracy {acc:.3f}, usage {usage}")


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def _moved(r: dict) -> bool:
    thr = LLM_MOVE_CONTACT if r["known_contact"] else LLM_MOVE
    return r["predicted"] != "INBOX" and r["confidence"] >= thr


def _metrics(rs: list[dict]) -> dict:
    n = len(rs)
    if not n:
        return {"n": 0}
    mc = sum(_moved(r) and r["predicted"] == r["truth"] for r in rs)
    mw = sum(_moved(r) and r["predicted"] != r["truth"] for r in rs)
    return {
        "n": n,
        "accuracy": sum(r["predicted"] == r["truth"] for r in rs) / n,
        "moved_correct": mc / n, "moved_wrong": mw / n, "left_in_inbox": (n - mc - mw) / n,
        "counts": (sum(r["predicted"] == r["truth"] for r in rs), mc, mw, n - mc - mw),
    }


def _strip_prefix(r: dict, valid: set[str]) -> dict:
    raw = r.get("raw_folder") or ""
    if raw.startswith("INBOX/") and raw[6:] in valid:
        try:
            conf = float(r.get("raw_confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        return {**r, "predicted": raw[6:], "confidence": conf}
    return r


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def cmd_report(args) -> None:
    run = Path(args.run)
    labels = args.labels.split(",")
    res = {lab: read_jsonl(run / "results" / f"{lab}.jsonl") for lab in labels}
    usage = {lab: json.loads((run / "results" / f"{lab}.usage.json").read_text()) for lab in labels}
    out = [f"# Folder-description evaluation: {run.name}", ""]
    n = len(next(iter(res.values())))
    hard_n = sum(r["hard"] for r in next(iter(res.values())))
    out += [f"{n} held-out emails, {hard_n} hard (an earlier LLM classification chose another "
            "folder or INBOX). Moved = the classifier's confidence reaches 0.80 (0.93 for a "
            "known contact) and its answer is not INBOX.", ""]

    out += ["## Overall", "",
            "| Config | subset | n | accuracy | moved correct | moved wrong | left in inbox |",
            "|---|---|---|---|---|---|---|"]
    for lab in labels:
        for sub, rs in (("all", res[lab]), ("hard", [r for r in res[lab] if r["hard"]]),
                        ("other", [r for r in res[lab] if not r["hard"]])):
            m = _metrics(rs)
            if m["n"]:
                out.append(f"| {lab} | {sub} | {m['n']} | {_pct(m['accuracy'])} | "
                           f"{_pct(m['moved_correct'])} | {_pct(m['moved_wrong'])} | "
                           f"{_pct(m['left_in_inbox'])} |")
    out.append("")

    valid = {r["truth"] for r in next(iter(res.values()))}
    out += ["## Answers with an INBOX/ prefix", "",
            "LLMClassifier accepts only exact folder paths, so an answer such as "
            "`INBOX/Affairs/Stores` becomes INBOX with confidence 0 and the mail stays in the "
            "inbox. The prompt's response example is `\"folder\": \"INBOX/Affairs/Banks\"`.", "",
            "| Config | INBOX/-prefixed answers | of which the stripped path is the truth |",
            "|---|---|---|"]
    for lab in labels:
        pre = [r for r in res[lab] if (r.get("raw_folder") or "").startswith("INBOX/")]
        out.append(f"| {lab} | {len(pre)} | {sum(r['raw_folder'][6:] == r['truth'] for r in pre)} |")
    out += ["", "The same metrics with the prefix stripped (what the classifier meant; not what "
            "production does):", "",
            "| Config | subset | n | accuracy | moved correct | moved wrong | left in inbox |",
            "|---|---|---|---|---|---|---|"]
    for lab in labels:
        rs = [_strip_prefix(r, valid) for r in res[lab]]
        for sub, xs in (("all", rs), ("hard", [r for r in rs if r["hard"]]),
                        ("other", [r for r in rs if not r["hard"]])):
            m = _metrics(xs)
            out.append(f"| {lab} | {sub} | {m['n']} | {_pct(m['accuracy'])} | "
                       f"{_pct(m['moved_correct'])} | {_pct(m['moved_wrong'])} | "
                       f"{_pct(m['left_in_inbox'])} |")
    out.append("")

    out += ["## Token usage (Haiku classification)", "",
            "| Config | calls | input tokens | output tokens | cost | api errors | parse errors |",
            "|---|---|---|---|---|---|---|"]
    for lab in labels:
        u = usage[lab]
        out.append(f"| {lab} | {u['calls']} | {u.get('input_tokens', 0)} | {u.get('output_tokens', 0)} "
                   f"| ${u['cost_usd']:.2f} | {u['api_errors']} | {u['parse_errors']} |")
    out.append("")

    for pair in (args.compare.split(",") if args.compare else []):
        x, y = pair.split(":")
        if x not in res or y not in res:
            continue
        px = {r["email_id"]: r for r in res[x]}
        py = {r["email_id"]: r for r in res[y]}
        common = sorted(set(px) & set(py))
        diff_pred = sum(px[e]["predicted"] != py[e]["predicted"] for e in common)
        diff_move = sum(_moved(px[e]) != _moved(py[e]) for e in common)
        x_only = [e for e in common if px[e]["predicted"] == px[e]["truth"] != py[e]["predicted"]]
        y_only = [e for e in common if py[e]["predicted"] == py[e]["truth"] != px[e]["predicted"]]
        out += [f"## {x} against {y}", "",
                f"Different answer on {diff_pred} of {len(common)} emails; different move decision "
                f"on {diff_move}. Correct only in {x}: {len(x_only)}; correct only in {y}: {len(y_only)}.", ""]
        if args.detail:
            out += [f"Correct in {x}, wrong in {y}:", "",
                    f"| truth | {y} answer (conf) | {x} conf | sender | subject | hard |",
                    "|---|---|---|---|---|---|"]
            for e in x_only:
                a, b = px[e], py[e]
                out.append(f"| {a['truth']} | {b['predicted']} ({b['confidence']:.2f}) | "
                           f"{a['confidence']:.2f} | {a['from_address']} | "
                           f"{(a['subject'] or '').replace('|', '/')[:80]} | {a['hard']} |")
            out.append("")

    folders = sorted({r["truth"] for r in next(iter(res.values()))})
    out += ["## Recall per folder (correct / n)", "",
            "| Folder | n | " + " | ".join(labels) + " |",
            "|---|---|" + "---|" * len(labels)]
    for f in folders:
        cells = []
        for lab in labels:
            rs = [r for r in res[lab] if r["truth"] == f]
            cells.append(f"{sum(r['predicted'] == f for r in rs)}")
        nf = sum(1 for r in next(iter(res.values())) if r["truth"] == f)
        out.append(f"| {f} | {nf} | " + " | ".join(cells) + " |")
    out.append("")

    for lab in labels:
        conf = Counter((r["truth"], r["predicted"]) for r in res[lab] if r["truth"] != r["predicted"])
        out += [f"## Top confusions: {lab} (truth → predicted: count)", ""]
        out += [f"- {t} → {p}: {c}" for (t, p), c in conf.most_common(20)] or ["- none"]
        out.append("")

    cfg_of = {lab: res[lab][0]["config"] for lab in labels}
    descs = {lab: json.loads((run / "configs" / f"{cfg_of[lab]}.json").read_text())["descriptions"]
             for lab in labels}
    out += ["## Description list length", "",
            "| Config | list chars | per-folder median chars | per-folder max chars (folder) |",
            "|---|---|---|---|"]
    for lab in labels:
        lens = sorted((len(d), p) for p, d in descs[lab].items())
        text = (run / "configs" / f"{cfg_of[lab]}.txt").read_text().rstrip("\n")
        med = lens[len(lens) // 2][0] if len(lens) % 2 else (lens[len(lens) // 2 - 1][0] + lens[len(lens) // 2][0]) / 2
        out.append(f"| {lab} | {len(text)} | {med:g} | {lens[-1][0]} ({lens[-1][1]}) |")
    out.append("")

    gens = [lab for lab in labels if (run / "configs" / cfg_of[lab] / "usage.json").exists()]
    if gens:
        out += ["## Description generation (Opus)", "",
                "| Config | input tokens | output tokens | thinking tokens | cost | seconds | stop | notes |",
                "|---|---|---|---|---|---|---|---|"]
        for lab in gens:
            g = json.loads((run / "configs" / cfg_of[lab] / "usage.json").read_text())
            u = g["usage"]
            notes_p = run / "configs" / cfg_of[lab] / "notes.json"
            nn = len(json.loads(notes_p.read_text())) if notes_p.exists() else "-"
            out.append(f"| {lab} | {u['input_tokens']} | {u['output_tokens']} | "
                       f"{(u.get('output_tokens_details') or {}).get('thinking_tokens', '-')} | "
                       f"${g['cost_usd']:.2f} | {g['seconds']} | {g['stop_reason']} | {nn} |")
        out.append("")

    stripped = {lab: [_strip_prefix(r, valid) for r in res[lab]] for lab in labels}
    for pair in (args.worse.split(",") if args.worse else []):
        base, new_ = pair.split(":")
        if base not in res or new_ not in res:
            continue
        pb = {r["email_id"]: r for r in stripped[base]}
        pn = {r["email_id"]: r for r in stripped[new_]}
        out += [f"## Folders where {new_} is worse than {base} by {args.worse_by} or more "
                "(prefix stripped)", ""]
        found = False
        for f in folders:
            rb = sum(r["predicted"] == f for r in pb.values() if r["truth"] == f)
            rn = sum(r["predicted"] == f for r in pn.values() if r["truth"] == f)
            if rb - rn < args.worse_by:
                continue
            found = True
            out += [f"### {f}: {new_} {rn}, {base} {rb}", "",
                    f"{new_} description: {descs[new_].get(f, '(none)')}", ""]
            lost = [e for e, r in pn.items() if r["truth"] == f and r["predicted"] != f
                    and pb[e]["predicted"] == f]
            seen_pred = set()
            for e in lost:
                r = pn[e]
                out.append(f"- {r['from_address']} — {(r['subject'] or '')[:90]}: {new_} chose "
                           f"{r['predicted']} ({r['confidence']:.2f}, raw `{r.get('raw_folder')}`), "
                           f"{base} chose {f} ({pb[e]['confidence']:.2f}). Reasoning: "
                           f"{(r['reasoning'] or '')[:240]}")
                if r["predicted"] != "INBOX":
                    seen_pred.add(r["predicted"])
            for p_ in sorted(seen_pred):
                out.append(f"  - {new_} description of {p_}: {descs[new_].get(p_, '(none)')}")
            out.append("")
        if not found:
            out += ["- none", ""]

    out += ["## Recall per folder with the INBOX/ prefix stripped (correct / n)", "",
            "| Folder | n | " + " | ".join(labels) + " |",
            "|---|---|" + "---|" * len(labels)]
    for f in folders:
        nf = sum(1 for r in stripped[labels[0]] if r["truth"] == f)
        cells = [str(sum(r["predicted"] == f for r in stripped[lab] if r["truth"] == f)) for lab in labels]
        out.append(f"| {f} | {nf} | " + " | ".join(cells) + " |")
    out.append("")
    for lab in labels:
        conf = Counter((r["truth"], r["predicted"]) for r in stripped[lab]
                       if r["predicted"] not in (r["truth"], "INBOX"))
        moved = Counter((r["truth"], r["predicted"]) for r in stripped[lab]
                        if r["predicted"] not in (r["truth"], "INBOX") and _moved(r))
        out += [f"## Folder-to-folder confusions, prefix stripped: {lab} "
                "(truth → predicted: count, of which above the move threshold)", ""]
        out += [f"- {t} → {p}: {c} ({moved[(t, p)]})" for (t, p), c in conf.most_common(20)] or ["- none"]
        out.append("")

    (run / "report.md").write_text("\n".join(out) + "\n")
    print("\n".join(out))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("select", "fetch", "config", "classify"):
        p = sub.add_parser(name)
        p.add_argument("--db", required=True)
        p.add_argument("--run", required=True)
    p = sub.choices["config"]
    p.add_argument("--name", required=True)
    p.add_argument("--current", action="store_true")
    p.add_argument("--before-json")
    p.add_argument("--generate", action="store_true")
    p.add_argument("--fixed-manual", action="store_true")
    p.add_argument("--model", default="claude-opus-5-5")
    p = sub.choices["classify"]
    p.add_argument("--config", required=True)
    p.add_argument("--label")
    p.add_argument("--workers", type=int, default=8)
    p = sub.add_parser("report")
    p.add_argument("--run", required=True)
    p.add_argument("--labels", required=True)
    p.add_argument("--compare", default="")
    p.add_argument("--detail", action="store_true", help="list emails behind each comparison")
    p.add_argument("--worse", default="", help="base:new pairs; folders where new loses recall")
    p.add_argument("--worse-by", type=int, default=2)
    args = ap.parse_args()
    {"select": cmd_select, "fetch": cmd_fetch, "config": cmd_config,
     "classify": cmd_classify, "report": cmd_report}[args.cmd](args)


if __name__ == "__main__":
    main()
