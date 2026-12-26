#!/usr/bin/env python3
"""compact_guard.py -- decide what one worklog-compact run does (#190, #201).

The compaction workflow runs on every push to main, nightly, and by hand.
This script is its first step and answers two questions, written to
$GITHUB_OUTPUT (and printed):

  run=true|false      whether the job runs at all
  compact=true|false  whether the run compacts

On a push:
- The merged PR's head branch comes from the GitHub API
  (GET /repos/{repo}/commits/{sha}/pulls), not from the merge commit's
  message, so the loop guard holds whatever the merge message says. The
  merge of a bot PR (chore/compact-, chore/derived-docs-, chore/post-merge-)
  is skipped: run=false.
- If the API call fails or returns anything but a list of PRs, the run
  does not compact (fail closed) and says so with a warning; ticket sync
  still runs. The nightly run compacts.
- `compact` is true only when triggers.pr-merge lists `compact`. The job
  still runs without it, so per-merge ticket sync (`ticket-sync:close`)
  is never held back by the compaction trigger.

Schedule and manual runs always run and always compact.

Env: EVENT (github.event_name), SHA (github.sha), GITHUB_REPOSITORY,
GITHUB_OUTPUT (optional). `gh` must be on PATH for a push.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import triggers  # noqa: E402

BOT_PREFIXES = ("chore/compact-", "chore/derived-docs-", "chore/post-merge-")


def merged_head(repo: str, sha: str):
    """Head branch of the merged PR behind `sha`; "" if none; None on error
    or on any answer not shaped like the API's (fail closed)."""
    try:
        p = subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/{sha}/pulls"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    try:
        pulls = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None
    # Anything but a list of objects is an API failure: fail closed.
    if not isinstance(pulls, list) or not all(isinstance(pr, dict) for pr in pulls):
        return None
    for pr in pulls:
        # The API always sends merged_at: null or a timestamp.
        # A missing key or any other type is an answer we can't read.
        if "merged_at" not in pr:
            return None
        merged = pr["merged_at"]
        if merged is not None and not isinstance(merged, str):
            return None
        if merged:
            head = pr.get("head")
            ref = head.get("ref") if isinstance(head, dict) else None
            # A merged PR with no usable branch name is an API failure too.
            if not isinstance(ref, str) or not ref:
                return None
            return ref
    # No merged PR: a direct push. Known limit: GitHub can link a merge
    # commit to its PR a moment late, so a bot PR's merge read too early
    # looks like a direct push and compacts once more. That run finds
    # nothing new to fold, so it opens no PR (the commit step skips an
    # empty diff) and the loop stops there.
    return ""


def decide(event: str, repo: str, sha: str, config: str = triggers.CONFIG):
    """-> (run, compact, reason)."""
    if event != "push":
        return True, True, f"{event} run"
    head = merged_head(repo, sha)
    if head is None:
        # Ticket sync still runs (it is idempotent); compaction waits for
        # the nightly run, since this could be a bot PR's merge.
        return True, False, ("::warning::could not read the merged PR for "
                             f"{sha}; ticket sync runs, compaction waits for "
                             "the nightly run")
    if head.startswith(BOT_PREFIXES):
        return False, False, f"merge of bot PR branch {head}; nothing to do"
    try:
        wants = triggers.has("pr-merge", "compact", config)
    except Exception as exc:  # e.g. a config that is not UTF-8
        return True, False, ("::warning::could not read triggers from "
                             f"{config} ({exc}); ticket sync runs, compaction "
                             "waits for the nightly run")
    if not wants:
        return True, False, ("::notice::triggers.pr-merge in .work/config.yml "
                             "has no compact; ticket sync runs, compaction "
                             "waits for the nightly run. Add '- compact' to "
                             "compact on every merge.")
    return True, True, f"push of {head or sha}"


def main() -> int:
    env = os.environ
    run, compact, reason = decide(env.get("EVENT", ""),
                                  env.get("GITHUB_REPOSITORY", ""),
                                  env.get("SHA", ""))
    print(reason)
    out = "run=%s\ncompact=%s\n" % (str(run).lower(), str(compact).lower())
    sys.stdout.write(out)
    path = env.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
