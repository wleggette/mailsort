#!/bin/bash
set -euo pipefail
# Reads the last run's status and age from mailsort's /health on port 8025 inside the
# container, so no run's error text leaves it. Passes when the run did not fail and started
# within 60 minutes; runs start every 15 minutes.
LIMIT=3600
out=$(ssh -o BatchMode=yes -o ConnectTimeout=10 kaylix@edwin 'docker exec -i mailsort python -' <<'PY'
import json, urllib.request
from datetime import datetime, timezone
d = json.load(urllib.request.urlopen("http://localhost:8025/health", timeout=10))
r = d.get("last_run") or {}
s = r.get("started_at")
age = -1
if s:
    t = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
    age = int((datetime.now(timezone.utc) - t).total_seconds())
print(r.get("status") or "none", age)
PY
) || { echo "mailsort's /health on port 8025 did not answer"; exit 1; }
read -r status age <<<"$out" || true
if [ -z "${status:-}" ] || [ "$status" = none ]; then echo "mailsort's /health reports no run"; exit 1; fi
if [ "$status" = failed ]; then echo "mailsort's last run, ${age} s ago, failed"; exit 1; fi
if [ "$age" -gt "$LIMIT" ]; then echo "mailsort's last run started ${age} s ago, over ${LIMIT} s"; exit 1; fi
echo "mailsort's last run started ${age} s ago and is ${status}"
