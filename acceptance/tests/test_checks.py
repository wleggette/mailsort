"""Fixture runs of mailsort's acceptance check scripts: each must pass on a correct fixture
and fail on a faulty one. Run from the repo root:
    python3 acceptance/tests/test_checks.py
The metrics cases need promtool on PATH.
acceptlib comes from tools' accept/lib, at $ACCEPT_LIB or ~/Workspace/tools/accept/lib."""

import functools
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = os.environ.get("ACCEPT_LIB", str(Path.home() / "Workspace/tools/accept/lib"))


class FakePrometheus:
    """Answers every query with the result list set in .result, or, when .answers is set, with
    the list it holds for that query, and refuses any other query."""

    def __init__(self):
        self.result = []
        self.answers = None
        self.queries = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(url.query).get("query", [""])[0]
                fake.queries.append((url.path, query))
                result = fake.result if fake.answers is None else fake.answers.get(query)
                body = json.dumps({"status": "success",
                                   "data": {"resultType": "vector", "result": result}})
                self.send_response(200 if result is not None else 400)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


def run(cmd, env=None):
    e = dict(os.environ, PYTHONPATH=LIB, **(env or {}))
    p = subprocess.run(cmd, cwd=ROOT, env=e, capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout.strip()


def health(value):
    return [{"metric": {"container": "mailsort", "health": value, "host": "edwin"},
             "value": [0, "1"]}]


class HealthAnswers(unittest.TestCase):
    def setUp(self):
        self.prom = FakePrometheus()
        self.env = {"ACCEPT_PROMETHEUS": self.prom.url}

    def tearDown(self):
        self.prom.server.shutdown()

    def check(self):
        return run(["python3", "acceptance/checks/mailsort-health.py"], self.env)

    def test_healthy_passes(self):
        self.prom.result = health("healthy")
        self.assertEqual(self.check()[0], 0)

    def test_unhealthy_fails(self):
        self.prom.result = health("unhealthy")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("unhealthy", out)

    def test_no_series_fails(self):
        self.prom.result = []
        self.assertEqual(self.check()[0], 1)


class LastRunRecent(unittest.TestCase):
    """A fake ssh on PATH prints what the in-container reader would: status and age."""

    def check(self, reply, code=0):
        with tempfile.TemporaryDirectory() as d:
            ssh = Path(d) / "ssh"
            ssh.write_text(f"#!/bin/bash\ncat >/dev/null\necho '{reply}'\nexit {code}\n")
            ssh.chmod(0o755)
            return run(["bash", "acceptance/checks/mailsort-last-run.sh"],
                       {"PATH": f"{d}:{os.environ['PATH']}"})

    def test_recent_completed_run_passes(self):
        self.assertEqual(self.check("completed 480")[0], 0)

    def test_failed_run_fails(self):
        code, out = self.check("failed 480")
        self.assertEqual(code, 1)
        self.assertIn("failed", out)

    def test_old_run_fails(self):
        code, out = self.check("completed 7200")
        self.assertEqual(code, 1)
        self.assertIn("7200", out)

    def test_no_run_fails(self):
        self.assertEqual(self.check("none -1")[0], 1)

    def test_health_not_answering_fails(self):
        self.assertEqual(self.check("", code=1)[0], 1)


METRICS_CHECK = "acceptance/checks/mailsort-metrics.py"
TARGET = {"job": "mailsort", "instance": "mailsort:8025", "app": "mailsort", "host": "edwin",
          "env": "prod"}
NOW = 100  # the minute each query is evaluated at, counted from the start of the series
PERSONAL = "Divorce lawyer"
PASS_MINUTES = tuple(range(5, NOW, 15))  # 5, 20, ... 95
RUN_RESULTS = ("failed", "error", "dry_run", "completed")
TIMES = ("last_run_finished", "last_move", "last_pass_finished", "last_automatic_rule",
         "counts_started")
# The check's comparisons by name, each with its answer for correct metrics.
RIGHT = {
    "passes with recorded runs": {r: 0 for r in RUN_RESULTS},
    "confirmed with recorded moves": {"": 0},
    "the times of the last pass and last run": {"": 0},
    "the last run's status": {"": 0},
    "times with the clock": {f"mailsort_{t}_timestamp_seconds": 0 for t in TIMES},
}
LABEL = {"passes with recorded runs": "result", "times with the clock": "metric"}


@functools.cache
def metrics_check():
    """The check as a module, for its queries."""
    sys.path.insert(0, LIB)
    spec = importlib.util.spec_from_file_location("mailsort_metrics", ROOT / METRICS_CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def key(name, **labels):
    return name, tuple(sorted(labels.items()))


def at(minute):
    return minute * 60


class Series(dict):
    """(metric, labels) -> its value at a minute, None when it was not collected. Starts as a
    mailsort that makes a completed run every 15 minutes, each moving two messages."""

    def __init__(self):
        def done(m):
            return sum(p <= m for p in PASS_MINUTES)

        def last(m):
            return max((at(p) for p in PASS_MINUTES if p <= m), default=0)

        one, zero = (lambda m: 1), (lambda m: 0)
        self.update({
            key("up"): one,
            key("scrape_duration_seconds"): lambda m: 0.25,
            key("scrape_samples_scraped"): lambda m: 28,
            key("mailsort_last_run_finished_timestamp_seconds"): lambda m: max(last(m) - 2, 0),
            key("mailsort_last_run_dry_run"): zero,
            key("mailsort_last_move_timestamp_seconds"): lambda m: max(last(m) - 2, 0),
            key("mailsort_recorded_moves"): lambda m: 2 * done(m),
            key("mailsort_last_pass_finished_timestamp_seconds"): last,
            # The server confirms a run's moves up to 13 minutes before the run's row is finished.
            key("mailsort_moves_confirmed_total"): lambda m: 2 * done(m + 13),
            key("mailsort_moves_refused_total"): zero,
            key("mailsort_last_automatic_rule_timestamp_seconds"): lambda m: 30,
            key("mailsort_counts_started_timestamp_seconds"): lambda m: 0,
        })
        for s in ("completed", "error", "failed", "abandoned"):
            self.status(s, one if s == "completed" else zero)
        for r in RUN_RESULTS + ("bootstrap", "skipped", "no_run"):
            self.passes(r, done if r == "completed" else zero)
        for r in RUN_RESULTS:
            self.runs(r, done if r == "completed" else zero)
        for r in ("accepted", "rejected", "unreadable", "failed"):
            self.ai(r, done if r == "accepted" else zero)

    def status(self, s, f):
        self[key("mailsort_last_run_status", status=s)] = f

    def passes(self, r, f):
        self[key("mailsort_passes_total", result=r)] = f

    def runs(self, r, f):
        self[key("mailsort_recorded_runs", result=r)] = f

    def ai(self, r, f):
        self[key("mailsort_ai_answers_total", result=r)] = f

    def set(self, name, f):
        self[key(f"mailsort_{name}")] = f

    def time(self, name, f):
        self.set(f"{name}_timestamp_seconds", f)

    def only_from(self, minute, keys=None):
        for k in keys or list(self):
            self[k] = lambda m, f=self[k]: f(m) if m >= minute else None

    def only_until(self, minute, keys=None):
        for k in keys or list(self):
            self[k] = lambda m, f=self[k]: f(m) if m <= minute else None


def notation(name, labels):
    return name + "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"


def input_series(k, f):
    """One series in promtool's notation. The first minute without a value is a stale marker, as
    Prometheus writes when a collection fails."""
    out, present = [], False
    for m in range(NOW + 1):
        v = f(m)
        out.append("_" if v is None and not present else "stale" if v is None else repr(v))
        present = v is not None
    return {"series": notation(k[0], {**TARGET, **dict(k[1])}), "values": " ".join(out)}


class MetricsCorrect(unittest.TestCase):
    """Each case states its series and the answer to each of the check's queries. promtool must
    give those answers from the series, and the check is run on the same answers."""

    def setUp(self):
        self.prom = FakePrometheus()
        self.addCleanup(self.prom.server.server_close)
        self.addCleanup(self.prom.server.shutdown)
        self.s = Series()

    def collected(self):
        """What the last 10 minutes hold, worked out here and not by a query."""
        out = []
        for (name, labels), f in self.s.items():
            values = [f(m) for m in range(NOW - 9, NOW + 1) if f(m) is not None]
            if values and not name.startswith("ALERTS"):
                out.append(({"__name__": name, **TARGET, **dict(labels)}, values[-1]))
        return out

    def check(self, **changed):
        """(exit status, line) of the check. `changed` gives the comparisons, by the first word
        that tells them apart, whose answer is not that of correct metrics."""
        names = {"runs": "passes with recorded runs", "moves": "confirmed with recorded moves",
                 "ends": "the times of the last pass and last run",
                 "status": "the last run's status", "clock": "times with the clock"}
        expected = {**RIGHT, **{names[k]: v for k, v in changed.items()}}
        module = metrics_check()
        answers = {module.COLLECTED: self.collected()}
        for name, (query, *_) in module.COMPARISONS.items():
            target = {} if name == "the last run's status" else TARGET
            answers[query] = [({**target, **({LABEL[name]: k} if k else {})}, v)
                              for k, v in expected[name].items()]
        self.prom.answers = {q: [{"metric": m, "value": [at(NOW), str(v)]} for m, v in a]
                             for q, a in answers.items()}
        p = subprocess.run([sys.executable, METRICS_CHECK], cwd=ROOT, capture_output=True,
                           text=True, timeout=30,
                           env=dict(os.environ, PYTHONPATH=LIB, ACCEPT_PROMETHEUS=self.prom.url))
        self.answers = answers
        self.assertNotIn(PERSONAL, p.stdout + p.stderr)
        self.assertEqual(len(p.stdout.splitlines()), 1, p.stdout + p.stderr)
        return p.returncode, p.stdout.strip()

    def assert_promtool_agrees(self):
        tests = {"evaluation_interval": "1m", "tests": [{
            "interval": "1m",
            "input_series": [input_series(k, f) for k, f in self.s.items()],
            "promql_expr_test": [{
                "expr": q, "eval_time": f"{NOW}m",
                "exp_samples": [{"labels": notation(m.get("__name__", ""), {
                    k: v for k, v in m.items() if k != "__name__"}), "value": v} for m, v in a],
            } for q, a in self.answers.items()]}]}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "queries.test.yml"
            path.write_text(json.dumps(tests))  # JSON is YAML
            p = subprocess.run(["promtool", "test", "rules", str(path)], capture_output=True,
                               text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def assert_passes(self, *texts, **changed):
        code, line = self.check(**changed)
        self.assertEqual(code, 0, line)
        for t in texts:
            self.assertIn(t, line)
        self.assert_promtool_agrees()
        return line

    def assert_fails(self, *causes, **changed):
        code, line = self.check(**changed)
        self.assertEqual(code, 1, line)
        for c in causes:
            self.assertIn(c, line)
        self.assert_promtool_agrees()
        return line

    # Correct metrics

    def test_correct_metrics_pass(self):
        line = self.assert_passes("finished 5 min ago, status completed")
        self.assertNotIn("not compared", line)

    def test_an_alert_on_mailsort_is_not_its_series(self):
        self.s[key("ALERTS", alertname="A", alertstate="firing")] = lambda m: 1
        self.s[key("ALERTS_FOR_STATE", alertname="A")] = lambda m: 60
        self.assert_passes()

    # Series

    def test_one_series_absent_for_10_minutes_fails(self):
        self.s.only_until(NOW - 10, [key("mailsort_ai_answers_total", result="failed")])
        line = self.assert_fails("missing for 10 minutes: mailsort_ai_answers_total{result=failed};")
        self.assertNotIn("mailsort_recorded_moves", line)

    def test_every_series_absent_fails(self):
        self.s.only_until(NOW - 40)
        self.assert_fails("all 28 mailsort series missing for 10 minutes",
                          **dict.fromkeys(("runs", "moves", "ends", "status", "clock"), {}))

    def test_series_absent_for_9_of_10_minutes_pass(self):
        self.s.only_until(NOW - 9)
        self.assert_passes("finished 20 min ago")

    def test_unexpected_metric_name_fails(self):
        self.s[key("mailsort_" + PERSONAL.replace(" ", "_"))] = lambda m: 1
        line = self.assert_fails("unexpected metric names: 1")
        self.assertNotIn("Divorce", line)

    def test_unexpected_label_name_fails(self):
        self.s[key("mailsort_recorded_moves", Divorce=PERSONAL)] = lambda m: 1
        line = self.assert_fails("mailsort_recorded_moves has an unexpected set of label names")
        self.assertNotIn("Divorce", line)

    def test_unexpected_label_on_a_series_prometheus_adds_fails(self):
        self.s[key("scrape_duration_seconds", folder=PERSONAL)] = lambda m: 1
        self.assert_fails("scrape_duration_seconds has an unexpected set of label names")

    def test_unexpected_label_value_fails(self):
        for f in (self.s.passes, self.s.runs):
            f(PERSONAL, lambda m, n=len(self.s): n)
        self.assert_fails("mailsort_passes_total has an unexpected value of its label result",
                          "mailsort_recorded_runs has an unexpected value of its label result")

    # Comparisons: wrong for all 30 minutes fails, and for 29 of them passes

    def test_run_not_recorded_fails(self):
        self.s.runs("completed", lambda m: sum(p <= m for p in PASS_MINUTES[1:]))
        self.assert_fails("passes and recorded runs differ for result completed;",
                          runs={**RIGHT["passes with recorded runs"], "completed": 1})

    def test_run_recorded_with_the_wrong_status_fails(self):
        self.s.passes("error", lambda m: 1)
        self.s.runs("dry_run", lambda m: 1)
        self.assert_fails("differ for result error;", "differ for result dry_run;",
                          runs={"failed": 0, "error": 1, "dry_run": 1, "completed": 0})

    def test_failed_run_not_recorded_fails(self):
        self.s.passes("failed", lambda m: 1)
        self.assert_fails("passes and recorded runs differ for result failed;",
                          runs={**RIGHT["passes with recorded runs"], "failed": 1})

    def test_run_not_recorded_for_29_minutes_passes(self):
        self.s.passes("failed", lambda m: int(m > NOW - 29))
        self.assert_passes()

    def test_wrong_move_count_fails(self):
        self.s.set("recorded_moves", lambda m: 0)
        self.assert_fails("confirmed and recorded moves differ", moves={"": 1})

    def test_wrong_move_count_for_29_minutes_passes(self):
        moved = self.s[key("mailsort_moves_confirmed_total")]
        self.s.set("recorded_moves", lambda m: 0 if m > NOW - 29 else moved(m))
        self.assert_passes()

    def test_last_run_61_seconds_before_the_last_pass_fails(self):
        for name in ("last_pass_finished", "counts_started"):
            self.s.time(name, lambda m: at(6))
        self.s.time("last_run_finished", lambda m: at(6) - 61)
        self.assert_fails("the last pass and last recorded run finished over 60 s apart",
                          ends={"": 1})

    def test_last_run_61_seconds_after_the_last_pass_fails(self):
        self.s.time("last_pass_finished", lambda m: at(6))
        self.s.time("last_run_finished", lambda m: at(6) + 61)
        self.assert_fails("the last pass and last recorded run finished over 60 s apart",
                          ends={"": 1})

    def test_last_run_60_seconds_from_the_last_pass_passes(self):
        self.s.time("last_pass_finished", lambda m: at(6))
        self.s.time("last_run_finished", lambda m: at(6) - 60)
        self.assert_passes()

    def test_times_apart_for_29_minutes_passes(self):
        self.s.time("last_pass_finished", lambda m: at(6))
        self.s.time("last_run_finished", lambda m: at(4) if m > NOW - 29 else at(6))
        self.assert_passes()

    def test_no_status_fails(self):
        self.s.status("completed", lambda m: 0)
        self.assert_fails("not exactly one status of the last run is 1", "status unknown",
                          status={"": 1})

    def test_two_statuses_fail(self):
        self.s.status("error", lambda m: 1)
        self.assert_fails("not exactly one status of the last run is 1", status={"": 1})

    def test_no_status_for_29_minutes_passes(self):
        self.s.status("completed", lambda m: int(m <= NOW - 29))
        self.assert_passes()

    def test_each_time_in_the_future_fails(self):
        for t in TIMES:
            with self.subTest(time=t):
                self.s = Series()
                later = {t}
                if t in ("last_run_finished", "last_pass_finished"):
                    later = {"last_run_finished", "last_pass_finished"}
                for name in later:
                    self.s.time(name, lambda m: at(NOW) + 1)
                line = self.assert_fails(
                    f"mailsort_{t}_timestamp_seconds is in the future",
                    clock={f"mailsort_{n}_timestamp_seconds": int(n in later) for n in TIMES})
                self.assertEqual(line.count("in the future"), len(later))

    def test_time_in_the_future_for_29_minutes_passes(self):
        self.s.time("last_move", lambda m: at(NOW) + 1 if m > NOW - 29 else 0)
        self.assert_passes()

    # Too few values to compare

    def wrong_in_every_comparison(self):
        self.s.passes("failed", lambda m: 1)
        self.s.set("recorded_moves", lambda m: 1000)
        self.s.time("last_pass_finished", lambda m: at(6))
        self.s.status("error", lambda m: 1)
        self.s.time("last_move", lambda m: at(NOW) + 1)

    def test_19_minutes_of_values_are_not_compared(self):
        self.wrong_in_every_comparison()
        self.s.only_from(NOW - 18)
        self.assert_passes("not compared, under 20 minutes of values: " + ", ".join(RIGHT),
                           **dict.fromkeys(("runs", "moves", "ends", "status", "clock"), {}))

    def test_20_minutes_of_values_are_compared(self):
        self.wrong_in_every_comparison()
        self.s.only_from(NOW - 19)
        line = self.assert_fails(
            "differ for result failed", "moves differ", "60 s apart", "not exactly one status",
            "mailsort_last_move_timestamp_seconds is in the future",
            runs={**RIGHT["passes with recorded runs"], "failed": 1}, moves={"": 1}, ends={"": 1},
            status={"": 1},
            clock={**RIGHT["times with the clock"], "mailsort_last_move_timestamp_seconds": 1})
        self.assertNotIn("not compared", line)

    # A failing mailsort whose metrics report the failure

    def test_stopped_scheduler_passes(self):
        for k, f in list(self.s.items()):
            self.s[k] = lambda m, f=f: f(min(m, 36))
        self.assert_passes("finished 65 min ago, status completed")

    def test_failing_runs_pass(self):
        done = self.s[key("mailsort_passes_total", result="completed")]
        for f in (self.s.passes, self.s.runs):
            f("completed", lambda m: 0)
            f("failed", done)
        self.s.status("completed", lambda m: 0)
        self.s.status("failed", lambda m: 1)
        for name in ("recorded_moves", "moves_confirmed_total", "last_move_timestamp_seconds"):
            self.s.set(name, lambda m: 0)
        self.assert_passes("finished 5 min ago, status failed")

    def test_failing_ai_requests_pass(self):
        answers = self.s[key("mailsort_ai_answers_total", result="accepted")]
        self.s.ai("accepted", lambda m: 0)
        self.s.ai("failed", answers)
        self.assert_passes()

    def test_no_automatic_rule_passes(self):
        self.s.time("last_automatic_rule", lambda m: 0)
        self.assert_passes()

    def test_restart_with_the_mail_server_unreachable_passes(self):
        """The counts start again at 0, no pass makes a run, and the last run is from before."""
        restart = 50
        runs_before = self.s[key("mailsort_last_run_finished_timestamp_seconds")]
        for (name, labels), f in list(self.s.items()):
            if name.endswith("_total") or "recorded" in name or "last_pass" in name:
                self.s[name, labels] = lambda m, f=f: f(m) if m < restart else 0
        self.s.passes("no_run", lambda m: 0 if m < restart else sum(
            restart <= p <= m for p in PASS_MINUTES))
        self.s.time("counts_started", lambda m: 0 if m < restart else at(restart))
        for name in ("last_run_finished", "last_move"):
            self.s.time(name, lambda m: runs_before(min(m, restart - 1)))
        self.assert_passes("finished 65 min ago, status completed",
                           "under 20 minutes of values: the times of the last pass and last run",
                           ends={})

    # Requests

    def test_every_request_goes_to_prometheus(self):
        """Python reports each connection, name lookup and program start of the check."""
        self.check()
        self.prom.queries.clear()
        watch = (
            "import runpy, sys\n"
            "def hook(event, args):\n"
            "    if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo',\n"
            "                 'subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.exec',\n"
            "                 'os.fork'):\n"
            "        where = args[1][:2] if event == 'socket.connect' else args[:2]\n"
            "        print('AUDIT', event, *where, file=sys.stderr)\n"
            "sys.addaudithook(hook)\n"
            "runpy.run_path(sys.argv[1], run_name='__main__')\n")
        p = subprocess.run([sys.executable, "-c", watch, METRICS_CHECK], cwd=ROOT,
                           env={"PYTHONPATH": LIB, "ACCEPT_PROMETHEUS": self.prom.url},
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        seen = {" ".join(x.split()[1:]) for x in p.stderr.splitlines() if x.startswith("AUDIT")}
        port = self.prom.server.server_port
        self.assertEqual(seen, {f"socket.connect 127.0.0.1 {port}",
                                f"socket.getaddrinfo 127.0.0.1 {port}"})
        self.assertEqual({path for path, _ in self.prom.queries}, {"/api/v1/query"})
        self.assertEqual({q for _, q in self.prom.queries}, set(self.answers))

    def test_prometheus_not_answering_is_a_check_error(self):
        code, _ = run([sys.executable, METRICS_CHECK], {"ACCEPT_PROMETHEUS": "http://127.0.0.1:1"})
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
