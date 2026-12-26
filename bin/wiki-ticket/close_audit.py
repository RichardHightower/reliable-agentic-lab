#!/usr/bin/env python3
"""
close_audit.py -- does each close cite evidence for the revision it covers?

Objective O-004 and the Release 2 exit: 100% of at least 20 closures cite
current evidence.

`worklog` judges a close when it happens and writes the result on the item,
under `close_results`. Evidence added later cannot repair it, a reopen cannot
hide it, and compaction keeps it. The audit reads those results and writes
nothing. It works out one thing itself: whether each approval of a parent still
covers the subtasks as they are now. The log cannot always show whether a
change came before or after a reopen, because branches merge and compaction
drops events, so any difference fails that close, also after a reopen.

A result is a small object, because it shares one 4096-byte event:
  ev       the close event. Its time is the time of the close.
  kind     "task", "parent", or "none" for a task with no acceptance criteria.
           "unrecorded" is the fold's word for a close that wrote no result.
  rev      the revision a task's close covered
  digest   the subtasks a parent's approval covered (readiness.subtask_digest)
  why      what the close rests on, when nothing is against it
  against  why it fails, or an empty list
  undone   the item was reopened or canceled later. The fold sets it.
"""
import calendar
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import readiness  # noqa: E402
import ulid  # noqa: E402
from fold import UNRECORDED, fold  # noqa: E402

ULID_RE = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$")


class BadDate(Exception):
    """The start of the audit is not a date. args[0] says why."""


def start_ms(text):
    if not DATE_RE.match(text or ""):
        raise BadDate("give the start as YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ, "
                      "not %r" % (text or ""))
    whole = text if "T" in text else text + "T00:00:00Z"
    try:
        return calendar.timegm(
            time.strptime(whole, "%Y-%m-%dT%H:%M:%SZ")) * 1000
    except ValueError:
        raise BadDate("%s is not a real date" % text) from None


TEXT_BYTES = 150


def _shorten(text):
    """The start of the text that fits in TEXT_BYTES of JSON."""
    if len(json.dumps(text)) <= TEXT_BYTES:
        return text
    while len(json.dumps(text + "...")) > TEXT_BYTES:
        text = text[:-1]
    return text + "..."


def _task_problems(facts):
    """The plan's line: every check passed on this revision, and somebody who
    did not do the work accepted it."""
    verdict = facts["verdict"]
    problems = []
    if facts["evidence"] != "current":
        problems.append("evidence " + readiness.evidence_phrase(facts))
    if not verdict or not facts["covers"] or facts["own_work"] \
            or verdict["no_holder"] \
            or not readiness.accepts(verdict.get("result")):
        problems.append(readiness.verdict_phrase(facts))
    return problems


def judge_close(items, item, event):
    """The result of the close `event` makes of `item`, as it was before."""
    changes = event.get("set") or {}
    result = {"ev": event["ev"], "kind": "none", "against": []}
    if readiness.subtasks(items, item["id"]):
        approval = changes.get("close_approval")
        result["kind"] = "parent"
        if approval:
            result["digest"] = approval["digest"]
            result["why"] = _shorten("approved by the sponsor %s at %s" % (
                approval["by"], approval["at"]))
        else:
            result["against"].append(readiness.NO_APPROVAL)
    elif str(item.get("acceptance_criteria") or "").strip():
        facts = readiness.assess(item)
        result.update(kind="task", rev=facts["revision"],
                      against=[_shorten(t) for t in _task_problems(facts)])
        if not result["against"]:
            result["why"] = _shorten(readiness.verdict_phrase(facts))
    forced = changes.get("close_forced")
    if forced:
        result["against"].insert(0, _shorten("forced by %s" % forced["by"]))
    return result


def _is_text_list(value):
    return isinstance(value, list) and all(isinstance(t, str) for t in value)


def _is_readable(result):
    """False for a result that `judge_close` and the fold cannot have written. A
    missing field must not read as nothing against the close."""
    if not isinstance(result, dict) or not all(
            isinstance(result.get(name, ""), str)
            for name in ("ev", "kind", "rev", "digest", "why")):
        return False
    if not ULID_RE.match(result.get("ev", "")):
        return False
    kind = result.get("kind")
    if kind == UNRECORDED:
        return _is_text_list(result.get("against", []))
    if kind not in ("task", "parent", "none") or not _is_text_list(
            result.get("against")):
        return False
    required_field = {"task": "rev", "parent": "digest"}.get(kind)
    return bool(result["against"] or not required_field
                or (result.get(required_field) and result.get("why")))


def _readable_results(item):
    return [r for r in item.get("close_results") or [] if _is_readable(r)]


def _changes_since_approval(items, item, result):
    """What differs now from the subtasks a parent's approval covered, or an
    empty list. An approval needs a sponsor, so it was always made under the
    strict rules."""
    if not result.get("digest") or result["digest"] == \
            readiness.subtask_digest(items, item["id"], True):
        return []
    return [readiness.CHANGED + ". Start a new audit after the parent is "
            "closed again"] + readiness.close_problems(
        items, item["id"], True)


def record_result(items, item, event):
    """Add to `event`, before it is appended, the result of a close as done.
    An item that is already done keeps its result: closing it twice is one
    close, and `again` says so to the fold. Returns the event."""
    if (event.get("set") or {}).get("status") == "done":
        if item.get("status") == "done":
            event["again"] = True
        else:
            event.setdefault("add", {})["close_results"] = [
                judge_close(items, item, event)]
    return event


def _closed_ms(ev):
    return ulid.timestamp_ms(ev)


def every_close(items):
    """[(item, result, why it fails)] for every recorded close, oldest
    first."""
    found = []
    for item in items.values():
        for result in _readable_results(item):
            problems = list(result.get("against") or [])
            problems += _changes_since_approval(items, item, result)
            found.append((item, result, problems))
    return sorted(found, key=lambda close: close[1]["ev"])


def count_closes(all_closes, start=0, target=None):
    """(counted, not_counted, without_result, later_count): the closes since
    `start` of the first `target` tickets to close. Closing one ticket twice is
    two closes to judge, and one toward the target: a later close of a counted
    ticket still counts. `later_count` is how many closes of other tickets came
    after those.

    An older version's snapshot has the date of the last event it folded, and
    the close it may hide came at any time before. It never adds to
    `later_count`."""
    counted, not_counted, without_result = [], [], []
    tickets, later_count = set(), 0
    for close in all_closes:
        item, result, problems = close
        if _closed_ms(result["ev"]) < start:
            continue
        if target and len(tickets) == target and item["id"] not in tickets \
                and not result.get("snapshot"):
            later_count += 1
            continue
        if result["kind"] == UNRECORDED:
            without_result.append((item, result))
            continue
        if result["kind"] == "none" and not problems:
            not_counted.append((item, "no acceptance criteria"))
            continue
        counted.append(close)
        tickets.add(item["id"])
    return counted, not_counted, without_result, later_count


def _closed_day(result):
    return time.strftime("%Y-%m-%d",
                         time.gmtime(_closed_ms(result["ev"]) / 1000))


def _next_second(result):
    """The first whole second after a result, as `--since` takes it."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(_closed_ms(result["ev"]) // 1000 + 1))


def _id_and_title(item):
    return "%s  %s" % (item["id"], item.get("title") or "")


PASSED, FAILED, BAD_INPUT, NOT_FINISHED = 0, 1, 2, 3


def report_lines(counted, not_counted, without_result, later_count, target,
                 unreadable=()):
    """(the report as plain lines that read top to bottom, the exit code)."""
    tickets = len({item["id"] for item, _r, _w in counted})
    lines = ["Audit of closes: %d counted on %d ticket%s, target %d tickets" % (
        len(counted), tickets, "" if tickets == 1 else "s", target)]
    for item, result, problems in counted:
        lines.append("%s: %s" % ("fail" if problems else "pass", _id_and_title(item)))
        closed = "  closed " + _closed_day(result)
        if result["kind"] == "task":
            closed += ", revision " + (result.get("rev") or "none recorded")
        lines.append(closed + (", no longer done" if result.get("undone")
                               else ""))
        lines += ["  " + w for w in problems or [result.get("why") or ""]]
    if not_counted:
        lines.append("Not counted:")
        lines += ["  %s: %s" % (_id_and_title(item), reason)
                  for item, reason in not_counted]
    if without_result:
        lines.append("No result to judge:")
        lines += ["  %s: %s %s" % (
            _id_and_title(item), "an older version compacted it, which can hide a "
            "close. Its last event then was on" if result.get("snapshot")
            else "closed", _closed_day(result)) for item, result in without_result]
    if later_count:
        lines.append("Not judged: %d later close%s, past the target" % (
            later_count, "" if later_count == 1 else "s"))
    if unreadable:
        lines.append("Could not read:")
        lines += ["  " + e for e in unreadable]
    failures = sum(1 for _i, _r, problems in counted if problems)
    missing = target - tickets
    # Before `unreadable`: what cannot be read does not undo a failure.
    if failures:
        return lines + ["Result: failed, %d of %d closes failed"
                        % (failures, len(counted))], FAILED
    if unreadable:
        return lines + ["Result: no result, part of the log cannot be read"], \
            BAD_INPUT
    if without_result:
        return lines + ["Result: not finished, %d without a result. Start the "
                        "audit after the last of them: --since %s" % (
                            len(without_result),
                            _next_second(without_result[-1][1]))], NOT_FINISHED
    if missing > 0:
        return lines + ["Result: not finished, %d more ticket%s needed" % (
            missing, "" if missing == 1 else "s")], NOT_FINISHED
    return lines + ["Result: passed, every counted close rests on current "
                    "evidence or a sponsor's approval"], PASSED


def run_audit(paths, since=None, target=20):
    """(lines, exit code)."""
    start_time = 0 if since is None else start_ms(since)
    folded = fold(paths)
    bad_results = ["%s: close result %r" % (_id_and_title(item), result)
                   for item in folded.items.values()
                   for result in item.get("close_results") or []
                   if not _is_readable(result)]
    judged_and_later = count_closes(every_close(folded.items), start_time,
                                    target)
    return report_lines(*judged_and_later, target,
                        unreadable=folded.errors + bad_results)
