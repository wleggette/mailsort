#!/usr/bin/env python3
# Passes when mailsort's metrics in Prometheus are complete, hold only the names and labels
# listed here, and agree with each other. A failing mailsort passes when its metrics say so.
# Design: tools docs/design/mailsort-docscan-metrics.md, "What the checks compare".
# An unexpected name or label is reported without its text, which could be personal data.
from acceptlib import failed, passed, prom, value

RUN_RESULTS = ("failed", "error", "dry_run", "completed")
# Metric -> None, or its one label and every value of it.
METRICS = {
    "mailsort_last_run_finished_timestamp_seconds": None,
    "mailsort_last_run_status": ("status", ("completed", "error", "failed", "abandoned")),
    "mailsort_last_run_dry_run": None,
    "mailsort_last_move_timestamp_seconds": None,
    "mailsort_recorded_runs": ("result", RUN_RESULTS),
    "mailsort_recorded_moves": None,
    "mailsort_passes_total": ("result", RUN_RESULTS + ("bootstrap", "skipped", "no_run")),
    "mailsort_last_pass_finished_timestamp_seconds": None,
    "mailsort_moves_confirmed_total": None,
    "mailsort_moves_refused_total": None,
    "mailsort_ai_answers_total": ("result", ("accepted", "rejected", "unreadable", "failed")),
    "mailsort_last_automatic_rule_timestamp_seconds": None,
    "mailsort_counts_started_timestamp_seconds": None,
}
TIMES = tuple(m for m in METRICS if m.endswith("_timestamp_seconds"))
# Prometheus adds these labels to every series it collects, and these series to every target.
TARGET_LABELS = {"job", "instance", "app", "host", "env"}


def added_by_prometheus(name):
    return name == "up" or name.startswith("scrape_")


# Every series collected in the last 10 minutes, with its last value. Prometheus gives an
# alert on mailsort the same job label, so its own ALERTS series are left out.
COLLECTED = 'last_over_time({job="mailsort",__name__!~"ALERTS|ALERTS_FOR_STATE"}[10m])'


def wrong_throughout(wrong):
    """`wrong` is 1 or 0 at each minute. The answer is 1 when it was 1 at every minute of the
    last 30 that has a value, and no series when fewer than 20 have one."""
    w = f"({wrong})[30m:1m]"
    return f"min_over_time({w}) and count_over_time({w}) >= 20"


J = '{job="mailsort"}'
RESULTS = '{job="mailsort",result=~"' + "|".join(RUN_RESULTS) + '"}'
# What is compared -> its query, the label that tells its answers apart, that label's values,
# and the cause to report.
COMPARISONS = {
    "passes with recorded runs": (
        wrong_throughout(f"mailsort_passes_total{RESULTS} != bool mailsort_recorded_runs{RESULTS}"),
        "result", RUN_RESULTS, "passes and recorded runs differ for result {}"),
    "confirmed with recorded moves": (
        wrong_throughout(f"mailsort_moves_confirmed_total{J} != bool mailsort_recorded_moves{J}"),
        None, ("",), "confirmed and recorded moves differ"),
    "the times of the last pass and last run": (
        wrong_throughout(
            f"abs(mailsort_last_pass_finished_timestamp_seconds{J}"
            f" - mailsort_last_run_finished_timestamp_seconds{J}) > bool 60"
            f" and mailsort_last_pass_finished_timestamp_seconds{J} > 0"),
        None, ("",), "the last pass and last recorded run finished over 60 s apart"),
    "the last run's status": (
        wrong_throughout(f"sum(mailsort_last_run_status{J} == bool 1) != bool 1"),
        None, ("",), "not exactly one status of the last run is 1"),
    "times with the clock": (
        wrong_throughout('label_replace({job="mailsort",__name__=~"' + "|".join(TIMES)
                         + '"}, "metric", "$1", "__name__", "(.+)") > bool time()'),
        "metric", TIMES, "{} is in the future"),
}


def series_faults(collected):
    expected = {(m, v) for m, label in METRICS.items() for v in (label[1] if label else ("",))}
    found, unexpected_names, faults = set(), set(), []
    for s in collected:
        labels = {k: v for k, v in s["metric"].items() if k not in TARGET_LABELS}
        name = labels.pop("__name__")
        if name not in METRICS and not added_by_prometheus(name):
            unexpected_names.add(name)
            continue
        label = METRICS.get(name)
        if set(labels) != ({label[0]} if label else set()):
            faults.append(f"{name} has an unexpected set of label names")
        elif label and labels[label[0]] not in label[1]:
            faults.append(f"{name} has an unexpected value of its label {label[0]}")
        else:
            found.add((name, labels[label[0]] if label else ""))
    if unexpected_names:
        faults.append(f"unexpected metric names: {len(unexpected_names)}")
    missing = expected - found
    if missing == expected:
        faults.append(f"all {len(expected)} mailsort series missing for 10 minutes")
    elif missing:
        faults.append("missing for 10 minutes: " + ", ".join(
            f"{m}{{{METRICS[m][0]}={v}}}" if v else m for m, v in sorted(missing)))
    return sorted(set(faults))


def compare():
    """The causes found, and what had too few minutes of values to be compared."""
    faults, not_compared = [], []
    for what, (query, label, keys, cause) in COMPARISONS.items():
        answers = {s["metric"].get(label, "") if label else "": value(s) for s in prom(query)}
        faults += [cause.format(k) for k in keys if answers.get(k) == 1]
        absent = [k for k in keys if k not in answers]
        if absent:
            some = f" ({', '.join(absent)})" if len(absent) < len(keys) else ""
            not_compared.append(what + some)
    return faults, not_compared


def last_run(collected):
    status, age = "unknown", None
    for s in collected:
        name = s["metric"]["__name__"]
        if name == "mailsort_last_run_finished_timestamp_seconds" and value(s) > 0:
            age = int((s["value"][0] - value(s)) / 60)
        elif (name == "mailsort_last_run_status" and value(s) == 1
              and s["metric"].get("status") in METRICS[name][1]):
            status = s["metric"]["status"]
    return f"the last run finished {age} min ago, status {status}" if age is not None \
        else "no finished run is published"


def main():
    collected = prom(COLLECTED)
    faults = series_faults(collected)
    wrong, not_compared = compare()
    faults += wrong
    notes = [last_run(collected)]
    if not_compared:
        notes.append("not compared, under 20 minutes of values: " + ", ".join(not_compared))
    if faults:
        failed("mailsort's metrics are wrong: " + "; ".join(faults + notes))
    passed("mailsort's metrics are complete and agree; " + "; ".join(notes))


if __name__ == "__main__":
    main()
