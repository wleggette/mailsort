#!/bin/bash
# Start this checkout's mailsort on a database made by the deployed version, with the
# container settings Edwin uses, and check its metrics and its rows (TOOL-605, test V7).
#
#   tests/system/start-on-deployed-data.sh <deployed commit> <kaylix/edwin/mailsort folder>
#
# It needs Docker. The container has no network, the secrets are made up, and the script
# removes the containers, images and temporary folder it made. Exit 0 is a pass.
set -euo pipefail

BASEDIR=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$BASEDIR/../.." && pwd)

if [ $# -ne 2 ]; then
    echo "usage: $0 <deployed commit> <folder with Edwin's compose.yaml and config.yaml>" >&2
    exit 2
fi
DEPLOYED=$(git -C "$REPO" rev-parse --verify --quiet "$1^{commit}") \
    || { echo "no such commit: $1" >&2; exit 2; }
SETTINGS=$(cd "$2" && pwd)
for f in compose.yaml config.yaml; do
    [ -f "$SETTINGS/$f" ] || { echo "no $f in $SETTINGS" >&2; exit 2; }
done

WORK=$(mktemp -d)
ID="mailsort-start-$$-$(openssl rand -hex 4)"
OLD_IMAGE="$ID:deployed"
NEW_IMAGE="$ID:new"

cleanup() {
    docker rm --force "$ID" "$ID-make" >/dev/null 2>&1 || true
    docker image rm "$OLD_IMAGE" "$NEW_IMAGE" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT

quietly() {
    "$@" >"$WORK/log" 2>&1 || { cat "$WORK/log" >&2; echo "failed: $1 $2" >&2; exit 1; }
}

# ---- Programs run in the containers and on this Mac ----------------------------------------

# Uses the deployed version's own code for the schema, the runs and the rules. Times are then
# set apart from each other, so that each value has one row it can come from.
cat >"$WORK/make.py" <<'EOF'
from mailsort.audit.writer import AuditWriter
from mailsort.classifier.rules import RuleEngine
from mailsort.config import ThresholdsConfig
from mailsort.db.database import Database
from mailsort.db.migrations import run_migrations

with Database("data/mailsort.db") as db:
    run_migrations(db)
    runs, rules = AuditWriter(db), RuleEngine(db, ThresholdsConfig())

    def times(run_id, started, finished):
        db.execute("UPDATE runs SET started_at = datetime('now', ?), "
                   "finished_at = datetime('now', ?) WHERE run_id = ?", (started, finished, run_id))

    def run(minutes, trigger="scheduler", dry_run=False, **end):
        run_id = runs.start_run(trigger, dry_run)
        runs.finish_run(run_id, **end)
        times(run_id, f"-{minutes + 1} minutes", f"-{minutes} minutes")
        return run_id

    stopped = runs.start_run()
    assert runs.reconcile_stale_runs() == 1
    times(stopped, "-900 minutes", "-880 minutes")
    run(1000, trigger="bootstrap")
    first = run(120, emails_seen=9, emails_moved=4)
    run(105, status="error", emails_seen=3, error_summary="made up")
    run(90, status="failed", error_summary="made up")
    run(75, dry_run=True, emails_seen=5)
    run(60, trigger="cli", emails_seen=2, emails_moved=1)
    run(45, emails_seen=2)
    dry = runs.start_run("cli", dry_run=True)
    live = runs.start_run()
    for run_id in (dry, live):
        times(run_id, "-3 minutes", None)

    for i, (source, minutes, active) in enumerate((
            ("auto", 5000, True), ("auto", 700, False), ("auto", 3000, True),
            ("manual", 20, True), ("bootstrap", 30, True), ("llm_suggested", 40, True))):
        rule = rules.create_rule(rule_type="exact_sender", condition_value=f"s{i}@made-up.example",
                                 target_folder_path="Made/Up", source=source, active=active)
        db.execute("UPDATE rules SET created_at = datetime('now', ?) WHERE id = ?",
                   (f"-{minutes} minutes", rule))

    for sql, values in (
        ("INSERT INTO audit_log (run_id, email_id, target_folder, confidence, "
         "classification_source, rule_id, moved) VALUES (?, 'm1', 'Made/Up', 0.9, 'rule', 1, 1)",
         (first,)),
        ("INSERT INTO inbox_snapshot (email_id, run_id) VALUES ('m2', ?)", (first,)),
        ("INSERT INTO contacts (email_address, display_name) VALUES ('c@made-up.example', 'C')", ()),
        ("INSERT INTO folder_descriptions (folder_path, description, source) "
         "VALUES ('Made/Up', 'made up', 'auto')", ()),
        ("INSERT INTO learner_state (key, value) VALUES ('made-up', '1')", ()),
        ("INSERT INTO sessions (id, email, created_at, expires_at) VALUES "
         "('s', 'c@made-up.example', datetime('now'), datetime('now', '+30 days'))", ()),
    ):
        db.execute(sql, values)
    db.commit()
EOF

# Every table's definition and rows, as JSON.
cat >"$WORK/dump.py" <<'EOF'
import json, sqlite3
db = sqlite3.connect("file:data/mailsort.db?mode=ro", uri=True)
db.row_factory = sqlite3.Row
db.execute("BEGIN")
schema = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
tables = [n for n, in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()]
rows = {t: [dict(r) for r in db.execute(f'SELECT rowid AS "(row)", * FROM "{t}" ORDER BY rowid')]
        for t in tables}
print(json.dumps({"schema": schema, "rows": rows}))
EOF

# Prints /metrics once the first pass has ended. Prints nothing and exits 1 after 120 seconds.
cat >"$WORK/metrics.py" <<'EOF'
import sys, time, urllib.request
last = "no answer"
for _ in range(120):
    try:
        body = urllib.request.urlopen("http://127.0.0.1:8025/metrics", timeout=5).read().decode()
        if any(l.startswith("mailsort_passes_total{") and float(l.split()[-1]) > 0
               for l in body.splitlines()):
            print(body, end="")
            sys.exit()
        last = "no pass counted"
    except OSError as e:
        last = str(e)
    time.sleep(1)
sys.exit(f"/metrics after 120 seconds: {last}")
EOF

cat >"$WORK/check.py" <<'EOF'
import calendar, json, sys, time
from pathlib import Path

work = Path(sys.argv[1])
before, after = (json.loads((work / f"{n}.json").read_text()) for n in ("before", "after"))


def series(text):
    return {n: float(v) for n, v in (
        line.rsplit(" ", 1) for line in text.splitlines() if line and not line.startswith("#"))}


def each(name, label, values):
    return {f'{name}{{{label}="{v}"}}' for v in values.split()}


def seconds(stored):
    return calendar.timegm(time.strptime(stored, "%Y-%m-%d %H:%M:%S"))


metrics = series((work / "metrics.txt").read_text())
counted = series((work / "count.txt").read_text())
RECORDED = (
    {"mailsort_last_run_finished_timestamp_seconds", "mailsort_last_run_dry_run",
     "mailsort_last_move_timestamp_seconds", "mailsort_recorded_moves",
     "mailsort_last_automatic_rule_timestamp_seconds"}
    | each("mailsort_last_run_status", "status", "completed error failed abandoned")
    | each("mailsort_recorded_runs", "result", "failed error dry_run completed"))
PASSES = each("mailsort_passes_total", "result",
              "failed error dry_run completed bootstrap skipped no_run")
EVERY = RECORDED | PASSES | {
    "mailsort_last_pass_finished_timestamp_seconds", "mailsort_moves_confirmed_total",
    "mailsort_moves_refused_total", "mailsort_counts_started_timestamp_seconds",
} | each("mailsort_ai_answers_total", "result", "accepted rejected unreadable failed")

failures = 0


def check(what, ok, found):
    global failures
    failures += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {what}: {found}")


def ones(name):
    return {k.split('"')[1]: int(v) for k, v in metrics.items() if k.startswith(name + "{") and v}


runs, rules = before["rows"]["runs"], before["rows"]["rules"]
statuses = sorted({r["status"] for r in runs})
sources = sorted({r["source"] for r in rules})
check("the deployed version's database has runs in every status",
      statuses == ["abandoned", "completed", "error", "failed", "running"], " ".join(statuses))
check("and rules from every source",
      sources == ["auto", "bootstrap", "llm_suggested", "manual"], " ".join(sources))
check("and a row in every table", all(before["rows"].values()),
      " ".join(f"{t}={len(r)}" for t, r in sorted(before["rows"].items())))
live = [r["(row)"] for r in runs if r["status"] == "running" and not r["dry_run"]]
check("and one live run left running", len(live) == 1, len(live))

changed = []
for table in sorted(before["rows"].keys() | after["rows"].keys()):
    old, new = ({r["(row)"]: r for r in side["rows"].get(table, [])} for side in (before, after))
    changed += [(table, n) for n in sorted(old.keys() | new.keys()) if old.get(n) != new.get(n)]
check("the live run is the only row changed, in every table", changed == [("runs", live[0])],
      ", ".join(f"{t} row {n}" for t, n in changed) or "none changed")
check("no table or index changed", before["schema"] == after["schema"], len(after["schema"]))

was = next(r for r in runs if r["(row)"] == live[0])
now = next((r for r in after["rows"]["runs"] if r["(row)"] == live[0]), was)
check("the live run is now abandoned, with nothing else changed but its finish time",
      now["finished_at"] is not None
      and now == {**was, "status": "abandoned", "finished_at": now["finished_at"]}, now["status"])

missing, extra = sorted(EVERY - metrics.keys()), sorted(metrics.keys() - EVERY)
check("every series is present, and no other", not missing and not extra,
      f"{len(metrics)} series, missing {missing or 'none'}, unexpected {extra or 'none'}")
check("one pass is counted, as no_run", ones("mailsort_passes_total") == {"no_run": 1},
      ones("mailsort_passes_total"))
check("no pass has made a run",
      metrics.get("mailsort_last_pass_finished_timestamp_seconds") == 0,
      metrics.get("mailsort_last_pass_finished_timestamp_seconds"))
check("the last run is abandoned", ones("mailsort_last_run_status") == {"abandoned": 1},
      ones("mailsort_last_run_status"))


def check_time(what, name, stored):
    expected = seconds(stored) if stored else None
    check(what, metrics.get(name) == expected, f"{metrics.get(name)}, expected {expected}")


check_time("the last run finished when the live run was abandoned",
           "mailsort_last_run_finished_timestamp_seconds", now["finished_at"])
check_time("the last move is that of the last run that moved mail",
           "mailsort_last_move_timestamp_seconds",
           max(r["finished_at"] for r in runs if r["emails_moved"]))
check_time("the last rule is the newest automatic rule",
           "mailsort_last_automatic_rule_timestamp_seconds",
           max(r["created_at"] for r in rules if r["source"] == "auto"))
check("no run or move is counted since the start",
      not ones("mailsort_recorded_runs") and metrics.get("mailsort_recorded_moves") == 0,
      ones("mailsort_recorded_runs") or 0)

differ = sorted(n for n in RECORDED | counted.keys() if counted.get(n) != metrics.get(n))
check("the count program prints every recorded value, equal to the metric",
      counted.keys() == RECORDED and not differ, f"{len(counted)} lines, differing {differ or 'none'}")
print("FAILED" if failures else "PASSED", f"with {failures} failed checks")
sys.exit(bool(failures))
EOF

# ---- 1. The deployed version makes the database --------------------------------------------

echo "deployed commit: $DEPLOYED"
if [ -n "$(git -C "$REPO" --no-optional-locks status --porcelain -- src Dockerfile pyproject.toml README.md)" ]; then
    echo "new version:     $(git -C "$REPO" rev-parse HEAD), with uncommitted changes"
else
    echo "new version:     $(git -C "$REPO" rev-parse HEAD)"
fi
mkdir "$WORK/deployed" "$WORK/data"
git -C "$REPO" archive "$DEPLOYED" | tar -x -C "$WORK/deployed"
quietly docker build --tag "$OLD_IMAGE" "$WORK/deployed"
in_deployed() {
    docker run --rm --interactive --name "$ID-make" --network none \
        --volume "$WORK/data:/app/data" "$OLD_IMAGE" python -
}
in_deployed <"$WORK/make.py"
in_deployed <"$WORK/dump.py" >"$WORK/before.json"

# ---- 2 and 3. The new version starts on it, with Edwin's settings --------------------------

cat >"$WORK/made-up.secrets" <<'EOF'
FASTMAIL_API_TOKEN=made-up-fastmail-token
ANTHROPIC_API_KEY=made-up-anthropic-key
GOOGLE_CLIENT_SECRET=made-up-google-secret
EOF
# Only names, the build folder and the four replaced settings. All else is Edwin's.
cat >"$WORK/replaced.yaml" <<EOF
services:
  mailsort:
    image: "$NEW_IMAGE"
    container_name: "$ID"
    build:
      context: "$REPO"
    env_file: !override
      - "$WORK/made-up.secrets"
    volumes:
      - "$WORK/data:/app/data"
    ports: !reset []
    networks: !reset null
    network_mode: none
networks: !reset null
EOF
compose() {
    docker compose --project-name "$ID" --file "$SETTINGS/compose.yaml" \
        --file "$WORK/replaced.yaml" "$@"
}
quietly compose build
quietly compose up --detach --no-build

echo "container: $(docker inspect "$ID" --format \
    'network {{.HostConfig.NetworkMode}}, read-only root {{.HostConfig.ReadonlyRootfs}}, dropped {{.HostConfig.CapDrop}}, memory {{.HostConfig.Memory}}, pids {{.HostConfig.PidsLimit}}')"
docker inspect "$ID" --format '{{range .Mounts}}mount: {{.Destination}}, {{.Type}}, writable {{.RW}}
{{end}}' | grep . | sort
[ "$(docker inspect "$ID" --format '{{.HostConfig.NetworkMode}}')" = none ] \
    || { echo "FAIL the container has a network" >&2; exit 1; }

# ---- 4. Its metrics, the count program and the rows ----------------------------------------

in_new() { docker exec --interactive "$ID" python "$@"; }
in_new - <"$WORK/metrics.py" >"$WORK/metrics.txt" \
    || { docker logs --tail 30 "$ID" >&2; exit 1; }
in_new -m mailsort.count_recorded >"$WORK/count.txt" \
    || echo "FAIL the count program exited with an error"
in_new - <"$WORK/dump.py" >"$WORK/after.json"
echo "count program's output:"
sed 's/^/  /' "$WORK/count.txt"
[ "$(docker inspect "$ID" --format '{{.RestartCount}} {{.State.Running}}')" = "0 true" ] \
    || { echo "FAIL the container restarted or stopped" >&2; exit 1; }
python3 "$WORK/check.py" "$WORK"
