"""Re-run a repository-defined smoke check at a baseline revision.

The checkpoint names the check. The command that runs is the argv
`.work/config.yml` lists under `handoff.checks`. Text from the checkpoint
is a lookup key, never a shell command (threat model T-02).

The check runs in a detached worktree at that revision. The worktree is
removed when the run finishes. A revision that is not already in this
clone is refused. This module does not fetch.

Each check has a time limit: `handoff.timeouts.<name>`, else
`handoff.timeout`, else DEFAULT_TIMEOUT seconds. A check that runs past it
is stopped and reported red. A failing check prints the last lines of its
output.

Config reader (#170): every config reader in this tree is a small targeted
read of one block, not a YAML dependency (see item_fields._config_block,
wiki_flavor.configured_system, sync_dispatch.ticketing_config). None of
them reads a nested map, so this module keeps its own reader for the
`handoff:` block. tests/test_smoke.py pins that it agrees with a real YAML
parser on the shipped config and on the documented examples.
"""
import math
import os
import shlex
import shutil
import signal
import subprocess
import tempfile

from checkpoint import is_full_revision

DEFAULT_TIMEOUT = 600
TAIL_LINES = 20


def _scalar(value):
    """A YAML scalar as text: quotes removed, or a trailing comment cut."""
    value = value.strip()
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        if end > 0:
            return value[1:end]
        return value
    for mark in (" #", "\t#"):
        cut = value.find(mark)
        if cut >= 0:
            value = value[:cut]
    return value.strip()


def _handoff_block(path):
    """The top-level `handoff:` block as {key: text or {key: text}}.

    A key with no value on its line holds the deeper lines under it as a
    map. Anything outside `handoff:` is ignored.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    in_handoff = False
    key_indent = None
    current = None
    found = {}
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        body = raw.strip()
        if indent == 0:
            in_handoff = body.startswith("handoff:")
            key_indent = None
            current = None
            continue
        if not in_handoff or ":" not in body:
            continue
        if key_indent is None:
            key_indent = indent
        name, value = body.split(":", 1)
        name = _scalar(name)
        value = _scalar(value)
        if indent <= key_indent:
            key_indent = indent
            if value:
                found[name] = value
                current = None
            else:
                current = found.setdefault(name, {})
                if not isinstance(current, dict):
                    current = found[name] = {}
            continue
        if isinstance(current, dict) and name and value:
            current[name] = value
    return found


def load_checks(path):
    """Map a check name to an argv list.

    Only names under a top-level `handoff:` block's `checks:` key are
    defined. A `checks:` key anywhere else is ignored. The value is split
    with shlex and is not passed to a shell.
    """
    checks = _handoff_block(path).get("checks")
    if not isinstance(checks, dict):
        return {}
    found = {}
    for name, value in checks.items():
        argv = shlex.split(value)
        if name and argv:
            found[name] = argv
    return found


def _seconds(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and math.isfinite(number) else None


def load_timeout(path, name):
    """Seconds the named check may run: its own, the block's, or the default.

    A value that is not a positive number is ignored.
    """
    block = _handoff_block(path)
    own = block.get("timeouts")
    if isinstance(own, dict) and _seconds(own.get(name)):
        return _seconds(own.get(name))
    if not isinstance(block.get("timeout"), dict) and _seconds(block.get("timeout")):
        return _seconds(block.get("timeout"))
    return DEFAULT_TIMEOUT


def normalize_revision(revision):
    """The form git prints: stripped and lower case. None when the
    revision fails the shared rule."""
    if not is_full_revision(revision):
        return None
    return revision.strip().lower()


def _seconds_words(timeout):
    return "%g second%s" % (timeout, "" if timeout == 1 else "s")


def _tail(output):
    lines = (output or "").rstrip("\n").splitlines()
    if not lines or not "".join(lines).strip():
        return ["The check printed nothing."]
    shown = lines[-TAIL_LINES:]
    head = "Last %d lines of output:" % len(shown)
    if len(shown) == 1:
        head = "Last line of output:"
    return [head] + ["  " + line for line in shown]


def run_check(repo, revision, name, argv, timeout=DEFAULT_TIMEOUT):
    """Run argv at revision. Return a dict.

    code: 0 for green, 1 otherwise. text: the report. result: "green" or
    "red" when the check ran (or could not start, or timed out), None when
    it was refused before running. revision: the normalized revision.
    detail: one line on why it was red, empty when green.
    """
    repo = os.path.abspath(repo)
    out = {"code": 1, "result": None, "revision": revision, "detail": ""}
    rev = normalize_revision(revision)
    if rev is None:
        out["text"] = "revision is not a full commit id: %s" % revision
        return out
    out["revision"] = rev
    if not argv or not all(isinstance(part, str) and part for part in argv):
        out["text"] = "unknown check: %s" % name
        return out
    if not _have_revision(repo, rev):
        out["text"] = "revision is not in this clone: %s" % revision
        return out
    timeout = _seconds(timeout) or DEFAULT_TIMEOUT
    parent = tempfile.mkdtemp(prefix="worklog-smoke-")
    path = os.path.join(parent, "tree")
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        add = subprocess.run(
            ["git", "worktree", "add", "--detach", path, rev],
            cwd=repo, capture_output=True, text=True, env=env)
        if add.returncode != 0:
            out["text"] = "revision is not in this clone: %s" % revision
            return out
        status, why, output = _run(argv, path, env, timeout)
    finally:
        _remove_worktree(repo, parent, path, env)
    if status == "pass":
        out.update(code=0, result="green",
                   text="baseline green\nRevision: %s\nCheck: %s" % (rev, name))
        return out
    lines = ["baseline red: stop new work",
             "Revision: %s" % rev,
             "Failing check: %s" % name]
    if status == "timeout":
        why = "timed out after %s" % _seconds_words(timeout)
        lines.append("Timed out: the check ran longer than %s and was "
                     "stopped." % _seconds_words(timeout))
    elif status == "start":
        lines.append("Could not start: %s" % why)
        why = "could not start"
    else:
        lines.append("Exit code: %s" % why)
        why = "exit code %s" % why
    if status != "start":
        lines.extend(_tail(output))
    out.update(result="red", detail=why, text="\n".join(lines))
    return out


def _run(argv, cwd, env, timeout):
    """Return (status, why, output). status is pass, fail, timeout or start."""
    try:
        proc = subprocess.Popen(
            list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as exc:
        return "start", exc.strerror or str(exc), ""
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop(proc)
        try:
            output, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - a stuck pipe
            output = ""
        return "timeout", "", output
    if proc.returncode == 0:
        return "pass", "", output
    return "fail", str(proc.returncode), output


def _stop(proc):
    """Stop the check and anything it started."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, OSError):  # pragma: no cover - no process groups
        proc.kill()


def rerun(repo, revision, name, argv, timeout=DEFAULT_TIMEOUT):
    """Run argv at revision. Return (exit code, report).

    Exit 0 and the words "baseline green" when the check exits 0.
    Exit 1 and the words "baseline red: stop new work" when it does not.
    A missing revision exits 1 and does not fetch.
    """
    out = run_check(repo, revision, name, argv, timeout=timeout)
    return out["code"], out["text"]


def baseline_record(latest, outcome, observed_by, ran_at):
    """A copy of the latest checkpoint with the observed baseline (#172).

    Only the baseline changes: revision, result, detail, the time it ran,
    who ran it, and source "smoke". The next action, evidence, and author
    stay, the same way keep-next copies a checkpoint.
    """
    import copy
    record = copy.deepcopy(latest)
    old = record.get("baseline") if isinstance(record.get("baseline"), dict) else {}
    record["baseline"] = {
        "revision": outcome["revision"],
        "command": (old.get("command") or "").strip(),
        "result": outcome["result"],
        "detail": outcome.get("detail") or "",
        "ran_at": ran_at,
        "source": "smoke",
        "observed_by": observed_by,
    }
    return record


def _have_revision(repo, revision):
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", revision + "^{commit}"],
        cwd=repo, capture_output=True, text=True,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    return proc.returncode == 0 and proc.stdout.strip().lower() == revision


def _remove_worktree(repo, parent, path, env):
    if os.path.abspath(path) != os.path.join(os.path.abspath(parent), "tree"):
        return
    subprocess.run(
        ["git", "worktree", "remove", "--force", path],
        cwd=repo, capture_output=True, text=True, env=env)
    subprocess.run(
        ["git", "worktree", "prune"],
        cwd=repo, capture_output=True, text=True, env=env)
    shutil.rmtree(parent, ignore_errors=True)
