"""checkpoint_tracker.py -- the tracker's Resume here block (#183).

Render the delimited block, find and hash it in a ticket body, read its
author, time and Next line back, and adopt a tracker edit or a resolution
choice into a copy of the checkpoint.
"""
import hashlib
import json
import re

from checkpoint_model import bare_name, latest, names_sponsor


RESUME_START = "<!-- resume-here -->"
RESUME_END = "<!-- /resume-here -->"
_RESUME_BLOCK = re.compile(
    re.escape(RESUME_START) + r".*?" + re.escape(RESUME_END),
    re.S,
)


def strip_resume(text):
    """Drop a rendered Resume here block. The prose around it stays."""
    if not text:
        return ""
    return _RESUME_BLOCK.sub("", text).strip()


def resume_block(text):
    """The delimited Resume here section, or empty when the text has none."""
    if not text:
        return ""
    found = _RESUME_BLOCK.search(text)
    return found.group(0) if found else ""


def block_hash(text):
    """Hash of one Resume here block. The same text always hashes the same."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def only_next_action(local_block, remote_block):
    """The tracker's next-action text when that line is the only change.

    None when a block is missing, the blocks match, a blocker line changed,
    or any other line differs. A missing block is a conflict of its own
    (HH-T-005-2) and is not decided here.
    """
    if not local_block or not remote_block:
        return None
    local_lines = local_block.splitlines()
    remote_lines = remote_block.splitlines()
    if len(local_lines) != len(remote_lines):
        return None
    diffs = [(old, new) for old, new in zip(local_lines, remote_lines)
             if old != new]
    if len(diffs) != 1:
        return None
    old, new = diffs[0]
    prefix = "Next: "
    if not old.startswith(prefix) or not new.startswith(prefix):
        return None
    if old.startswith("Next: BLOCKED ") or new.startswith("Next: BLOCKED "):
        return None
    text = new[len(prefix):].strip()
    if not text or text == old[len(prefix):].strip():
        return None
    return text


def adopt_next_action(record, text, edited_by=""):
    """Copy of a checkpoint whose next-action text is the tracker's correction.

    Author, time, baseline, and revision stay, so the rendered block matches
    the section the person edited.
    """
    if not isinstance(record, dict):
        return None
    nxt = record.get("next")
    if not isinstance(nxt, dict) or nxt.get("type") == "blocker":
        return None
    text = (text or "").strip()
    if not text or text == (nxt.get("text") or "").strip():
        return None
    copied = json.loads(json.dumps(record))
    copied["next"]["text"] = text
    if (edited_by or "").strip():
        copied["next"]["edited_by"] = edited_by.strip()
        copied["next"]["edited_via"] = "tracker"
    return copied


# HH-T-026-1. The words a resolution uses. The empty-reason refusal is a
# later task and is not one of these.
KEEP_THE_NOTE = "keep the other text as a note"
SPONSOR_STANDS = "refused: a text the sponsor wrote stands"


def not_sponsor_words(editor, sponsors):
    """#181. Why the tracker text does not stand over the worker's."""
    editor = (editor or "").strip() or "tracker"
    if names_sponsor(editor, sponsors):
        return ("The tracker text names %s, a sponsor, but the tracker did "
                "not report that editor, so it is not the sponsor's text. "
                "The worker may choose either text." % bare_name(editor))
    return ("The tracker text was edited by %s, who is not a configured "
            "sponsor. The worker may choose either text." % editor)


def choice_report(by, reason):
    """Who chose, why, and that the other Resume here text is a note."""
    return ("%s chose the Resume here text because %s. "
            "The other text is a note." % (by, reason))


def adopt_resume_choice(record, nxt):
    """Copy of a checkpoint whose next object is the chosen Resume here line.

    Author, time, baseline, revision, and evidence stay. Only next changes.
    None means the chosen line matches the current next action.
    """
    if not isinstance(record, dict) or not isinstance(nxt, dict):
        return None
    current = record.get("next") if isinstance(record.get("next"), dict) else {}
    chosen = {
        "type": nxt.get("type") or "action",
        "text": (nxt.get("text") or "").strip(),
        "link": (nxt.get("link") or "").strip(),
        "cleared_by": (nxt.get("cleared_by") or "").strip(),
    }
    if (current.get("type") == chosen["type"]
            and (current.get("text") or "").strip() == chosen["text"]
            and (current.get("link") or "").strip() == chosen["link"]
            and (current.get("cleared_by") or "").strip() == chosen["cleared_by"]):
        return None
    copied = json.loads(json.dumps(record))
    copied["next"] = chosen
    return copied


def block_who_when(text):
    """Author and time from a rendered 'Resume here (who, when)' line."""
    if not text:
        return "", ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("<!--"):
            continue
        found = re.match(r"Resume here \((.*?),\s*(.*)\)\s*$", line)
        if found:
            return found.group(1).strip(), found.group(2).strip()
        return "", ""
    return "", ""


def next_line(text):
    """The Next line of a Resume here block, without the 'Next:' label."""
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Next:"):
            return line[len("Next:"):].strip()
    return ""


def resume_here(item):
    """Delimited Resume here section for the tracker, or None.

    WF-001: author, time, baseline, full artifact link and revision, one
    next action or a linked blocker, and evidence with the revision each
    row ran on. The latest entry is the one the ticket shows.
    """
    rec = latest(item)
    if rec is None:
        return None
    who = (rec.get("recorded_by") or "").strip()
    when = (rec.get("recorded_at") or "").strip()
    base = rec.get("baseline") if isinstance(rec.get("baseline"), dict) else {}
    rev = rec.get("revision") if isinstance(rec.get("revision"), dict) else {}
    nxt = rec.get("next") if isinstance(rec.get("next"), dict) else {}
    sha = (rev.get("sha") or "").strip()
    lines = [
        "Resume here (%s, %s)" % (who, when),
        "Baseline: %s smoke check: %s" % (
            (base.get("revision") or "").strip(),
            (base.get("result") or "").strip()),
        "Artifact: %s" % (rev.get("url") or "").strip(),
        "  revision %s" % sha,
    ]
    if nxt.get("type") == "blocker":
        lines.append("Next: BLOCKED %s (%s)" % (
            (nxt.get("text") or "").strip(),
            (nxt.get("link") or "").strip()))
        lines.append("Status: blocked")
        clearer = (nxt.get("cleared_by") or "").strip()
        if clearer:
            lines.append("Who can clear it: %s" % clearer)
    else:
        lines.append("Next: %s" % (nxt.get("text") or "").strip())
    rows = []
    for row in rec.get("evidence") or []:
        if not isinstance(row, dict):
            continue
        erev = (row.get("revision") or "").strip()
        mark = "current" if erev and erev == sha else "stale"
        rows.append("  - %s %s @ %s %s" % (
            (row.get("check") or "").strip(),
            (row.get("result") or "").strip(),
            erev, mark))
    if rows:
        lines.append("Evidence:")
        lines.extend(rows)
    return "%s\n%s\n%s" % (RESUME_START, "\n".join(lines), RESUME_END)
