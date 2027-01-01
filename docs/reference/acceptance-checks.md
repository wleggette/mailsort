# Acceptance checks in mailsort

This page lists the acceptance checks of mailsort. The estate's acceptance suite runs
them to test that closed plans still hold, and is designed in tools
`docs/design/acceptance-suite.md`. The page is generated, so it is not edited by hand.

## Terms

- **Criterion:** the one observable fact a check tests.
- **Class:** what running a check may change. `read-only` changes nothing, and `manual`
  is run by hand from a runbook.
- **Area:** a tag for the part of the estate a check concerns. Each section below is the
  first area in its checks' `areas` list.
- **Leg:** where a check runs, shown in the Runs from column. `k3s` is the scheduled
  jobs on Edwin, and `session` is a session working from a Mac.
- **Established by:** the plan or incident that created the check.
- **Smoke:** a check that is in every selection, the set of checks one run executes.

## Source

`accept pages` writes the page from `acceptance/checks.yaml` in mailsort, and
`accept check` fails while the two differ.

The page also lists the repo's unit test locations, which `accept unit` runs.

## Checks in the mailsort area

3 checks in the mailsort area:

| Check | Criterion | Class | Runs from | Established by |
|---|---|---|---|---|
| `mailsort.health-answers` | Docker's health check of the mailsort container, a request to its /health on port 8025, reports healthy. | read-only | k3s | mailsort |
| `mailsort.last-run-recent` | mailsort's last run, as its /health on port 8025 reports it, did not fail and started within the last 60 minutes. | read-only | session, needs mac | mailsort |
| `mailsort.metrics-correct` | mailsort's metrics were all collected in the last 10 minutes, hold only the expected names and labels, and agree with mailsort's own record of its runs and moves. | read-only | k3s | TOOL-605 |

## Unit tests

| Location | Kind | Needs | Packages |
|---|---|---|---|
| `acceptance/tests/test_checks.py` | script | promtool |  |
| `tests` | pytest |  | .[dev] |
