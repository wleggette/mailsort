# mailsort

<!-- house-style:begin -->
## House style

This section is written by `~/Workspace/tools/house-style/sync.py` from
`house-style/templates/claude-block.md` there; an edit made here is overwritten on the next
sync. `tools/docs/house-style.md` states the rules in full. Each rule below that names a
skill is carried out by loading that skill first.

**A request unrelated to this session's earlier work:** say in one line, before starting,
that a new T3 thread would run it without the earlier context, which every request re-sends.

**The operator is infrastructure-literate.** Do not explain general tools such as SHA-256
or systemd; do explain behaviour specific to one system, such as restic's or ZFS's.

### Sibling repos

A session here can read these repos, as `.claude/settings.json` lists them:

- **kaylix** (`~/Workspace/kaylix`)
- **tools** (`~/Workspace/tools`)
- **agents** (`~/Workspace/agents`)

Reading them needs no permission. Their own `CLAUDE.md` files do not load here; read them
before changing anything there.

### Repos a session may commit in

The operator approves a list of repos for each plan. A session writes, commits and pushes in
a repo on its plan's list without asking, kaylix included. Git hooks refuse its commit or
push in any other.

- Commit only in a repo that its plan lists, and only in a linked worktree, never in a
  clone's main checkout. A T3 worktree thread has one for each repo chosen at its launch.
- A commit that serves no plan carries the line
  `Request: <this repo>, "<the operator's words>", <date>`.
- When a commit is refused for its repo, ask the operator to add the repo to the plan's
  list. Never use `--no-verify`, and never change the list without his permission.

### kaylix

Load the `kaylix-change` skill before editing, committing or pushing anything in kaylix,
and before rebasing or resetting in a checkout other sessions use. In short: the
thread's own kaylix worktree, never a main checkout; explicit paths to `git add` and
`git commit -- <paths>`; the change ends merged and deployed, with any change it pairs with.

### Deploying

Load the `deploy` skill before running, installing or copying code onto any host or Mac.
Production runs only commits that `origin/main` contains. Test before or after the merge
by risk (torin's VM regression on the branch first when the change is risky), then deploy
the known-good commit, or a later one whose added commits cannot change what runs. A
branch runs only as a test or prototype, in a VM, container or test guest, or by hand from
a scratch directory with nothing left behind. A branch merges when its task's check
passes; no long-lived or integration branches.

### Remote hosts, root and secrets

- Name the user in every ssh: `kaylix@edwin`, `wleggette@edwin`, `root@ruslan.kaylix.net`.
- `wleggette@edwin` and `nigel` hold the operator's personal files: ask before first use in
  a session, saying what for.
- Root on Edwin, Ruslan and Nigel: one Teleport request per piece of work, by the
  `teleport-access` skill, for 4 hours or less unless it says why the work takes longer. A
  rootgate batch is for the cases `~/.claude/CLAUDE.md` § Root and privileged access lists.
  `sudo` does not work on the Linux hosts.
- A root or credentialed command that will run again becomes a program in the repo that owns
  the work, by the `test-tools` skill, so that later plans ask for the tool and not for root.
- A deployed service reads credentials from `/etc/<svc>/<svc>.secrets`, seeded from a
  committed `<svc>.secrets.example` and listed once in kaylix `ARCHITECTURE.md` § Secrets
  Strategy. On the Macs they are read from 1Password with `op read` into a pipe. A secret
  never enters git, argv, a config file, or a traced shell variable.
- Load the `tool-access` skill when a call is refused with `plan-access: refused`, when a
  credential is `not granted`, and before deleting data.

### Scripts and dependencies

- `#!/bin/bash` on line 1, `set -euo pipefail` first, `BASEDIR=$(cd "$(dirname "$0")" &&
  pwd)` where the script references files beside it; `#!/usr/bin/env bash` for a Mac-only
  script. One `.service` plus `.timer` pair per scheduled job, never cron or a `sleep` loop.
- Code from another estate repo is pinned to a tag or commit. Move the pin to the latest
  version, in a commit of its own, whenever you change the repo or need something new.
- A new or changed program has its entry in its repo's `tool-permissions.json`, committed
  with it, by the `tool-access` skill. This holds with no plan too.

### Commits, documents and comments

- Load the `commit` skill before every commit.
- Load the `write-doc` skill before writing a document or adding more than a few lines to
  one; a document new or grown by 10 lines needs its review and `Doc-review:` trailer.
- Every edit to a living document: current state, not history; no unresolved question
  (that is a `**Q**` task in a plan); literal, with quantities rather than
  characterisations; a heading names its subject.
- Documents other than the root `README.md`, `CLAUDE.md` and a few top-level files are
  kebab-case under `docs/`. Comments record the constraint, about three lines at most.
- Text asking the operator to decide or approve: load the `write-for-decision` skill. The
  first sentence is the decision in ordinary words, and each option says what happens to him.
<!-- house-style:end -->
