#!/usr/bin/env python3
# house-style: managed by tools house-style/sync.py -- edit templates/ there, then re-sync.
"""PreToolUse guard for the sibling repos whose writes ask: ~/Workspace/kaylix.

The workspace's multi-root `folders` make those repos Claude working directories, so
reads there are unprompted. Siblings not named above are open for editing, and the git
hooks check their commits against the plan's repo list. This asks for any Bash command touching those paths that is not
recognizably a pure read. Unrecognized commands ask: the allowlist is the only way through.

kaylix is guarded differently, because a kaylix change is written and committed in a
worktree under `.claude/worktrees/` and approved once, at the merge:
- a command whose kaylix paths are all inside a worktree passes, and so does an Edit or
  Write there; the kaylix `ask` rules are not in settings.json, since a permission rule
  cannot exclude the worktrees and an ask outranks any allow;
- on the main checkout, a fetch, `worktree add|remove` into `.claude/worktrees/`,
  deleting a branch, and `merge --ff-only` pass: they are the steps around a change;
- `git push` to kaylix asks, whatever the branch: that prompt is the merge approval,
  fired after the committed branch was shown in chat. `push --delete` passes, and so does
  every push while KAYLIX_PUSH_FOR names a plan: a grant made by the tools `grant` skill;
- any other write to the main checkout asks.

A T3 thread is never asked (T3_ROOTS).

The command is tokenized with quotes respected and split at shell operators. Loop and
conditional keywords are skipped before the command word is read. `NAME=value`
assignments earlier in the command are substituted into later words, a `for` variable takes
the loop's first guarded word (else its first word), and `cd` into a sibling makes the
following segments count as inside it. A redirect to an absolute path outside every guarded
checkout is not a write to one, and `bash -c '...'` is judged by its inner command unless a
`cd` into a sibling came first. A variable set outside the
command cannot be resolved; a writing segment that uses one asks. String inspection
only: this raises the floor; it is not a boundary.
"""

import json
import os
import re
import shlex
import sys

# A path into a guarded sibling, anywhere in a word: ~/Workspace/<repo>, $HOME/...,
# /Users/<u>/Workspace/<repo>, ../<repo>. Group 2 is the rest of the path.
GUARDED = re.compile(
    r"(?:(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+)/Workspace|\.\.)/(kaylix)"
    r"(?![\w.-])(/[^\s'\";&|()<>]*)?"
)
WORKTREES = "/.claude/worktrees/"
# T3 threads start in one of these and are never asked; the git hooks check their commits
# and pushes against the plan's repo list. Until TOOL-JY7 removes this guard.
T3_ROOTS = tuple(os.path.expanduser(p) for p in ("~/.t3/worktrees/", "~/Workspace/estate/"))
# The plan whose work may push to kaylix without the merge prompt; empty, every push asks.
# Set and cleared by sync.py --writable kaylix --for <ID> and --read-only kaylix.
KAYLIX_PUSH_FOR = ""
# Running a sibling's code is not writing to it: the program path is exempt, and these
# invocations of the tools repo's own scripts only read.
INTERPRETERS = {"python", "python3", "bash", "sh", "zsh", "node", "perl", "ruby"}
READ_ONLY_SCRIPTS = {"sync.py": {"--check"}, "plan.py": {"check", "board", "id", "gate"},
                     "plan": {"check", "board", "id", "gate"},
                     "doc-review": {"stats", "check"}}
# The estate's own tools in ~/.claude, which write only under ~/.claude.
OWN_TOOLS = {"worker-status", "ask-operator", "rootgate", "credgrant"}
VAR = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
ASSIGN = re.compile(r"^(\w+)=(.*)$", re.S)

# Commands that cannot modify the filesystem on their own. Anything not listed
# here causes a prompt, so err on the side of leaving a command out.
READ_ONLY = {
    "[", "[[", "awk", "basename", "cat", "cd", "cksum", "column", "comm", "cut", "diff",
    "dirname", "du", "echo", "file", "find", "fgrep", "egrep", "grep", "head",
    "jq", "less", "ls", "md5", "md5sum", "more", "printf", "pwd", "readlink",
    "realpath", "rg", "shasum", "sha1sum", "sha256sum", "sort", "stat", "tail",
    "test", "tree", "true", "uniq", "wc", "yq",
    "dig", "date", "seq", "tr", "paste", "sleep", "host", "nslookup",
    "which", "whoami", "hostname", "uname", "id", "uptime", "pgrep", "ps", "ping",
}

# curl options that write a file: the next word (or the attached rest) is the file, and
# only /dev/null or - (standard output) keeps it a read. -O and -J name the file themselves.
CURL_FILE_OPTS = {"-o": "--output", "-D": "--dump-header", "-c": "--cookie-jar"}
CURL_SELF_NAMED = {"-O", "--remote-name", "--remote-name-all", "-J", "--remote-header-name",
                   "--output-dir"}
# gh subcommands that only print. `gh api` reads unless it sends a body or another method.
GH_READ_ONLY = {"pr": {"view", "list", "diff", "checks", "status"},
                "issue": {"view", "list", "status"}, "run": {"view", "list"},
                "repo": {"view", "list"}, "release": {"view", "list"},
                "workflow": {"view", "list"}, "search": None, "status": None}
GH_API_WRITES = {"-f", "-F", "--field", "--raw-field", "--input"}


def curl_reads(args: list) -> bool:
    files = []
    for i, a in enumerate(args):
        if a in CURL_SELF_NAMED or a.startswith(("--output-dir=", "--remote-name")):
            return False
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in CURL_FILE_OPTS.values():
                files.append(val if eq else (args[i + 1] if i + 1 < len(args) else ""))
            continue
        if a.startswith("-") and len(a) > 1:
            flags = a[1:]
            for j, f in enumerate(flags):
                if f in "OJ":
                    return False
                if "-" + f in CURL_FILE_OPTS:
                    rest = flags[j + 1:]
                    files.append(rest if rest else (args[i + 1] if i + 1 < len(args) else ""))
                    break
    return all(f in ("/dev/null", "-") for f in files)


def gh_reads(args: list) -> bool:
    words = [a for a in args if not a.startswith("-")]
    if not words:
        return False
    if words[0] == "api":
        method = next((args[i + 1] for i, a in enumerate(args[:-1])
                       if a in ("-X", "--method")), None)
        method = method or next((a.split("=", 1)[1] for a in args
                                 if a.startswith("--method=")), "GET")
        return method.upper() == "GET" and not any(
            a in GH_API_WRITES or a.startswith(tuple(w + "=" for w in GH_API_WRITES))
            for a in args)
    subs = GH_READ_ONLY.get(words[0], set())
    return subs is None or (len(words) > 1 and words[1] in subs)

# git subcommands that only read
GIT_READ_ONLY = {
    "fetch", "merge-base", "rev-list", "ls-remote", "for-each-ref", "reflog",
    "blame", "branch", "cat-file", "config", "describe", "diff", "grep", "log",
    "ls-files", "ls-tree", "remote", "rev-parse", "shortlog", "show", "status",
    "tag", "cherry", "merge-tree",
}

# Shell words that precede a command without being one. `for VAR in` is handled apart.
KEYWORDS = {"do", "done", "then", "fi", "if", "while", "until", "else", "elif",
            "!", "{", "}", "time", "$"}
# Operator tokens that end one simple command and start another.
OPERATORS = {";", ";;", "&&", "||", "|", "|&", "&", "(", ")"}
# Output redirections. A following `/dev/null` is harmless; anything else is a write.
REDIRECT_OUT = {">", ">>", "&>", "&>>", ">|", ">&"}


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([\w.-]+)\1")


def fold_heredocs(command: str) -> str:
    """Each heredoc body joined onto its command's line as plain words.

    A body is data, so its quotes and operators are dropped; its paths stay as arguments
    of the command that reads it, so a script writing into a sibling still asks."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line, i = lines[i], i + 1
        for m in HEREDOC.finditer(line):
            body = []
            while i < len(lines) and lines[i].strip() != m.group(2):
                body.append(lines[i])
                i += 1
            i += 1  # the delimiter line
            line += " " + re.sub(r"[\"'`\\;|&<>()]", " ", " ".join(body))
        out.append(line)
    return "\n".join(out)


def tokenize(command: str) -> list:
    """Shell words and operators, quotes respected. Raises ValueError on unbalanced quotes."""
    lex = shlex.shlex(fold_heredocs(command).replace("\n", " ; "), posix=True,
                      punctuation_chars=True)
    lex.whitespace_split = True
    return [p for t in lex for p in split_punct(t)]


KNOWN_PUNCT = sorted(OPERATORS | REDIRECT_OUT | {"<", "<<", "<<<", "<&", "<>"},
                     key=len, reverse=True)


def split_punct(token: str) -> list:
    """shlex joins adjacent operators, as `);` in `$(...);`: split them apart."""
    if token in KNOWN_PUNCT or not token or set(token) - set("();&|<>"):
        return [token]
    out = []
    while token:
        p = next((k for k in KNOWN_PUNCT if token.startswith(k)), token[0])
        out.append(p)
        token = token[len(p):]
    return out


def redirect_targets(tokens: list) -> list:
    out = []
    for i, t in enumerate(tokens):
        if t in REDIRECT_OUT:
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if t == ">&" and nxt.isdigit():
                continue  # fd duplication, e.g. 2>&1
            if nxt != "/dev/null":
                out.append(nxt)
    return out


def redirect_is_outside(target: str) -> bool:
    """An absolute path outside every guarded checkout; a kaylix worktree is outside.

    A variable may name only the file, as in `> /tmp/out/$n`, and not contain a slash."""
    head, _, name = target.rpartition("/")
    if "$" in head or not target.startswith(("/", "~")):
        return False
    if "$" in name and not re.fullmatch(r"[\w.-]*(\$\{?\w+\}?[\w.-]*)+", name):
        return False
    return all(k == "kaylix-wt" for k in kinds_of(target))


# Commands that run their arguments on another machine or in a container or VM. The
# command text they carry cannot write the local disk, so its variables are not local.
SSH_VALUE_OPTS = set("bcDEeFIiJLlmOoPpQRSWw")


def remote_text_start(words: list):
    """Index of the first word that is command text for elsewhere, or None."""
    cmd = words[0].rsplit("/", 1)[-1]
    if cmd == "ssh":
        i = 1
        while i < len(words) and words[i].startswith("-"):
            opt = words[i]
            i += 2 if len(opt) == 2 and opt[1] in SSH_VALUE_OPTS else 1
        return i + 1  # after the destination
    if cmd in ("docker", "kubectl") and len(words) > 1 and words[1] == "exec":
        return 2
    if cmd == "tart" and len(words) > 1 and words[1] == "exec":
        i = 2
        while i < len(words) and words[i].startswith("-"):
            i += 1
        return i + 1  # after the VM name
    if cmd == "tlab" and len(words) > 2 and words[1] == "sh":
        return 3
    return None


def sed_script_index(words: list):
    """Index of sed's script argument when given inline, which is text, not a path."""
    if words[0].rsplit("/", 1)[-1] != "sed" or any(w in ("-e", "-f") for w in words):
        return None
    i = 1
    while i < len(words):
        w = words[i]
        if w == "-i" and i + 1 < len(words) and words[i + 1] == "":
            i += 2  # BSD sed -i '' takes an empty suffix
            continue
        if not w.startswith("-"):
            return i
        i += 1
    return None


def segments(tokens: list) -> list:
    out, cur = [], []
    for t in tokens:
        if t in OPERATORS:
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def segment_is_read_only(tokens: list, env: dict = None) -> bool:
    while tokens and tokens[0] in KEYWORDS:
        tokens = tokens[1:]
    if tokens and tokens[0] == "for":
        tokens = tokens[3:] if len(tokens) >= 3 and tokens[2] == "in" else []
        while tokens and tokens[0] in KEYWORDS:
            tokens = tokens[1:]
    # drop leading VAR=value assignments
    no_bytecode = bool((env or {}).get("PYTHONDONTWRITEBYTECODE"))
    while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
        no_bytecode |= tokens[0].startswith("PYTHONDONTWRITEBYTECODE=") and tokens[0][24:] != ""
        tokens = tokens[1:]
    if not tokens:
        return True
    cmd = tokens[0].rsplit("/", 1)[-1]
    args = tokens[1:]

    if cmd == "ssh":
        # Only -E names a local file; the command text runs on the remote host.
        return not any(a.startswith("-E") for a in args[:remote_text_start(tokens) or None])
    if cmd == "curl":
        return curl_reads(args)
    if cmd == "gh":
        return gh_reads(args)
    if cmd in INTERPRETERS and cmd.startswith("python") and args:
        # unittest writes nothing of its own; with bytecode off, imports write nothing either
        opts = [a for a in args if a.startswith("-")]
        m = args.index("-m") if "-m" in args else -1
        if m >= 0 and m + 1 < len(args) and args[m + 1] == "unittest":
            return no_bytecode or "-B" in opts or any(
                o.startswith("-") and not o.startswith("--") and "B" in o for o in args[:m])

    if cmd == "sed":
        return not any(a == "-i" or a.startswith("--in-place") or
                       (a.startswith("-") and not a.startswith("--") and "i" in a)
                       for a in args)
    if cmd == "git":
        # -C/-c and friends take a value, which must not be read as the subcommand
        takes_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
        skip = False
        for a in args:
            if skip:
                skip = False
                continue
            if a in takes_value:
                skip = True
                continue
            if a.startswith("-"):
                continue
            if a == "archive":  # to standard output only; -o/--output writes a file
                return not any(x in ("-o", "--output") or x.startswith("--output=")
                               for x in args)
            return a in GIT_READ_ONLY
        return False
    if cmd == "docker" and args[:1] == ["compose"]:
        # `docker compose ... config` prints the resolved file; -o/--output writes one
        return "config" in args and not any(
            a in ("-o", "--output") or a.startswith("--output=") for a in args)
    return cmd in READ_ONLY


def kinds_of(word: str) -> list:
    """The guarded repos a word points into; a kaylix worktree is "kaylix-wt"."""
    out = []
    for m in GUARDED.finditer(word):
        repo, rest = m.group(1), m.group(2) or ""
        if repo == "kaylix" and rest.startswith(WORKTREES) and len(rest) > len(WORKTREES):
            out.append("kaylix-wt")
        else:
            out.append(repo)
    return out


def program_index(words: list):
    """Index of the program being run: the command itself, or an interpreter's script."""
    if words[0].rsplit("/", 1)[-1] in INTERPRETERS:
        for i, w in enumerate(words[1:], 1):
            if w in ("-c", "-m", "-"):
                return None
            if not w.startswith("-"):
                return i
        return None
    return 0


def runs_read_only_script(words: list) -> bool:
    i = program_index(words)
    if i is None:
        return False
    wanted = READ_ONLY_SCRIPTS.get(words[i].rsplit("/", 1)[-1])
    return bool(wanted) and any(w in wanted for w in words[i + 1:i + 2] + [
        w for w in words[i + 1:] if w.startswith("--")])


def expand(word: str, env: dict) -> str:
    return VAR.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), word)


def strip_prefix(tokens: list, env: dict) -> list:
    """Drop keywords, a `for` header and leading assignments, recording the assignments."""
    while tokens and tokens[0] in KEYWORDS:
        tokens = tokens[1:]
    if tokens and tokens[0] == "for":
        # `for VAR in words`: the words are values, not a command. VAR takes the first
        # guarded word, so a write through it is judged by where it points.
        if len(tokens) >= 3 and tokens[2] == "in":
            vals = [expand(w, env) for w in tokens[3:]]
            env[tokens[1]] = next((v for v in vals if kinds_of(v)), vals[0] if vals else "")
        return []
    while tokens and (m := ASSIGN.match(tokens[0])) and not tokens[0].startswith("-"):
        # A value from a command substitution is unknown, so the variable stays unresolved.
        if m.group(2).endswith("$") or "$(" in m.group(2) or "`" in m.group(2):
            env.pop(m.group(1), None)
        else:
            env[m.group(1)] = expand(m.group(2), env)
        tokens = tokens[1:]
    return tokens


def git_args(words: list):
    """(subcommand, the words after it) for a git command, skipping -C and friends."""
    takes_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
    it = iter(range(1, len(words)))
    for i in it:
        a = words[i]
        if a in takes_value:
            next(it, None)
            continue
        if a.startswith("-"):
            continue
        return a, words[i + 1:]
    return None, []


def kaylix_step(words: list) -> bool:
    """A git step around a worktree change that may run on the kaylix main checkout."""
    if words[0].rsplit("/", 1)[-1] != "git":
        return False
    sub, rest = git_args(words)
    if sub in ("fetch", "merge-base", "rev-list", "rev-parse", "status", "log", "diff"):
        return True
    if sub == "merge":
        return "--ff-only" in rest
    if sub == "branch":
        return any(a in ("-d", "-D", "--delete") for a in rest)
    if sub == "worktree":
        action = next((a for a in rest if not a.startswith("-")), None)
        if action in ("list", "prune"):
            return True
        if action in ("add", "remove"):
            args, skip = [], False
            for a in rest[rest.index(action) + 1:]:
                if skip:
                    skip = False
                elif a in ("-b", "-B", "--reason"):
                    skip = True
                elif not a.startswith("-"):
                    args.append(a)
            return bool(args) and ("kaylix-wt" in kinds_of(args[0])
                                   or args[0].startswith(WORKTREES[1:]))
    return False


def judge(command: str):
    """None to let the command through, else (repo, why)."""
    first = GUARDED.search(command)
    if not first:
        return None
    try:
        tokens = tokenize(command)
    except ValueError:
        return first.group(1), "unparsed"
    env, cwd = {}, None
    for seg in segments(tokens):
        seg = strip_prefix(seg, env)
        if not seg:
            continue
        words = [expand(w, env) for w in seg]
        cmd = words[0].rsplit("/", 1)[-1]
        prog = program_index(words)
        kinds = [k for i, w in enumerate(words) if i != prog for k in kinds_of(w)]
        if cmd in ("bash", "sh", "zsh") and "-c" in words[1:] and not cwd:
            i = words.index("-c")
            if i + 1 < len(words):
                inner = judge(words[i + 1])
                if inner:
                    return inner
                continue
        if cmd in OWN_TOOLS and "/.claude/" in words[0] \
                and all(redirect_is_outside(t) for t in redirect_targets(words)):
            continue
        if cmd in ("cd", "pushd"):
            target = kinds_of(words[1]) if len(words) > 1 else []
            cwd = target[0] if target else None
            continue
        if cwd:
            kinds.append(cwd)
        if cmd == "git" and git_args(words)[0] == "push" and any(k.startswith("kaylix") for k in kinds):
            if "--delete" in words or "-d" in words or KAYLIX_PUSH_FOR:
                continue
            return "kaylix", "merge"
        if (segment_is_read_only(words, env) or runs_read_only_script(words)) \
                and all(redirect_is_outside(t) for t in redirect_targets(words)):
            continue
        if not kinds:
            remote, script = remote_text_start(words), sed_script_index(words)
            text = set(range(remote, len(words))) if remote is not None else set()
            if script is not None:
                text.add(script)
            outside = {t for t in redirect_targets(words) if redirect_is_outside(t)}
            if any("$" in w for i, w in enumerate(words)
                   if i != prog and i not in text and w not in outside):
                return first.group(1), "unresolved"
            continue
        rest = [k for k in kinds if k != "kaylix-wt"]
        if not rest:
            continue
        if set(rest) == {"kaylix"} and kaylix_step(words):
            continue
        return rest[0], "write"
    return None


REASONS = {
    "merge": ("This pushes to kaylix, which edwin's deploy timer publishes from main "
              "within five minutes. House rule: approve only if the committed branch, its "
              "worktree path and its diff were shown in chat. This prompt is the merge "
              "approval; the session then deploys, removes the worktree and branch, and "
              "fast-forwards the main checkout."),
    "write": ("This Bash command may modify ~/Workspace/{repo}, which this workspace opens "
              "read-only. House rule: a change there is named, shown as a diff, and approved "
              "before it is written; a kaylix change is written in a worktree under "
              ".claude/worktrees/ instead, and this command writes outside one."),
    "unresolved": ("This Bash command names ~/Workspace/{repo} and writes through a variable "
                   "this guard cannot resolve. Approve only if it stays inside what the house "
                   "rule allows for that repo."),
    "unparsed": ("This Bash command names ~/Workspace/{repo} and has unbalanced quotes, so "
                 "this guard cannot tell whether it writes there."),
    "edit": ("This edits the kaylix main checkout. House rule: a kaylix change is written in "
             "a worktree under .claude/worktrees/, committed there, and approved at the merge."),
}


def ask(repo: str, why: str) -> None:
    json.dump({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": REASONS[why].format(repo=repo),
    }}, sys.stdout)


def main() -> int:
    if (os.environ.get("CLAUDE_PROJECT_DIR", "") + "/").startswith(T3_ROOTS):
        return 0
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    tool = payload.get("tool_name")
    inp = payload.get("tool_input", {}) or {}
    if tool in ("Edit", "Write", "NotebookEdit"):
        # Only kaylix: the other siblings' edits are covered by the ask rules.
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        if "kaylix" in kinds_of(path):
            ask("kaylix", "edit")
        return 0
    if tool != "Bash":
        return 0
    verdict = judge(inp.get("command", "") or "")
    if verdict:
        ask(*verdict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
