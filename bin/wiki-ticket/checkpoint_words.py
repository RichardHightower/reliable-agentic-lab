"""checkpoint_words.py -- a checkpoint in plain English (#183).

Everything `worklog show` and the ticket say about a checkpoint: evidence,
verdicts, pre-action facts, the workflow reference, prerequisites, and the
session-end check. It reads records built by checkpoint_model and never
changes them.
"""
from checkpoint_model import (
    MARKER,
    dict_rows,
    is_full_revision,
    deps_ready,
    import_drift,
    is_sponsor,
    latest,
    next_is_permitted,
)


SHORT_REV = 8


def shown_rev(sha):
    """The short revision name the pre-action view uses: its first 8
    characters. The Revision line still carries the full SHA."""
    text = (sha or "").strip()
    return text[:SHORT_REV] if is_full_revision(text) else text


def factory_words(rec, imports_now=None):
    """The workflow reference in words, and any import that moved since.

    Empty for a checkpoint with no factory_ref and no reader imports.
    """
    if not isinstance(rec, dict):
        return ""
    ref = rec.get("factory_ref") if isinstance(rec.get("factory_ref"), dict) else {}
    drift = import_drift(rec, imports_now)
    if not ref and not drift:
        return ""
    parts = []
    if ref:
        head = "Workflow: %s" % (ref.get("spec") or "").strip()
        rev = (ref.get("revision") or "").strip()
        if rev:
            head += " at %s" % shown_rev(rev)
        head += ", stage %s." % (ref.get("stage") or "").strip()
        parts.append(head)
        for row in dict_rows(ref.get("imports")):
            parts.append("Import %s resolved to %s when recorded."
                         % (row.get("name"), row.get("resolved")))
        gates = ref.get("gates_applied") or []
        if gates:
            parts.append("Gates applied: %s." % ", ".join(gates))
    for name, then, now in drift:
        if then:
            parts.append(
                "Import %s now resolves to %s, not %s: evidence and verdicts "
                "recorded for %s do not cover %s." % (name, now, then, then, now))
        else:
            parts.append(
                "Import %s now resolves to %s and was not recorded on this "
                "checkpoint: its evidence and verdicts do not cover %s."
                % (name, now, now))
    return " ".join(parts)


def preaction_words(rec, deps_ready=None, imports_now=None):
    """Claim, each gate (pending or passed), and whether the next action
    is permitted.

    Empty when the record has no claim, no gate, and no prerequisite, so
    an older checkpoint keeps its sentence.
    """
    if not isinstance(rec, dict):
        return ""
    claim = rec.get("claim") if isinstance(rec.get("claim"), dict) else {}
    gates = dict_rows(rec.get("gates"))
    prereqs = dict_rows(rec.get("prerequisites"))
    if not claim and not gates and not prereqs and not imports_now:
        return ""
    parts = []
    if claim:
        bits = ["Claim:"]
        if claim.get("match") is False:
            bits.append("claim mismatch.")
        bits.append("Holder: %s." % (claim.get("holder") or "").strip())
        bits.append("Reader: %s." % (claim.get("reader") or "").strip())
        link = (claim.get("link") or "").strip()
        if link:
            bits.append("Link: %s." % link)
        as_of = (claim.get("as_of") or "").strip()
        if as_of:
            bits.append("as of %s." % as_of)
        parts.append(" ".join(bits))
    rev = rec.get("revision") if isinstance(rec.get("revision"), dict) else {}
    current = (rev.get("sha") or "").strip()
    for gate in gates:
        name = (gate.get("name") or "").strip()
        link = (gate.get("link") or "").strip()
        as_of = (gate.get("as_of") or "").strip()
        grev = (gate.get("revision") or "").strip()
        if (gate.get("state") or "pending").strip() != "passed":
            sentence = "Gate: gate pending: %s (%s)." % (name, link)
        elif grev == current:
            sentence = "Gate: gate passed: %s at %s (%s)." % (
                name, shown_rev(grev), link)
        else:
            sentence = "Gate: gate passed: %s at %s; %s not checked (%s)." % (
                name, shown_rev(grev), shown_rev(current), link)
        if as_of:
            sentence += " as of %s." % as_of
        parts.append(sentence)
    parts.append(
        "Next action: %s."
        % ("permitted" if next_is_permitted(rec, deps_ready, imports_now)
           else "not permitted"))
    return " ".join(parts)


def evidence_words(rec):
    """Name each evidence row against the checkpoint's current revision.

    A row whose revision is that SHA is current. Any other row is stale.
    No rows yields the empty sentence and no result.
    """
    if not isinstance(rec, dict):
        return "Evidence: no evidence for this revision."
    rev = rec.get("revision") if isinstance(rec.get("revision"), dict) else {}
    current = (rev.get("sha") or "").strip()
    rows = rec.get("evidence")
    if not isinstance(rows, list):
        rows = []
    sentences = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        erev = (row.get("revision") or "").strip()
        mark = "current" if erev and erev == current else "stale"
        check = (row.get("check") or "").strip() or "unnamed"
        result = (row.get("result") or "").strip()
        sentences.append(
            "Evidence: %s. Result: %s. Revision: %s. Mark: %s."
            % (check, result, erev, mark))
    if not sentences:
        return "Evidence: no evidence for this revision."
    return " ".join(sentences)


def verdict_words(rec, sponsors=None):
    """Name each verdict and approval with the revision it covers.

    A verdict covers its own revision only. A different current revision
    is not reviewed. An empty revision covers nothing. An approval of the
    current revision is the sponsor's only when its `by` is a configured
    sponsor (#182) and a configured sponsor recorded the row (council F1:
    `by` is typed by the writer); anyone else's is an approval by that
    person, and a sponsor's name typed by someone else is unverified. With no
    sponsors configured, nobody is the sponsor. A verdict is never that
    approval. No rows adds nothing.
    """
    if not isinstance(rec, dict):
        return ""
    rows = rec.get("verdicts")
    if not isinstance(rows, list) or not rows:
        return ""
    rev = rec.get("revision") if isinstance(rec.get("revision"), dict) else {}
    current = (rev.get("sha") or "").strip()
    current_shown = shown_rev(current)
    sentences = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = (row.get("kind") or "").strip()
        by = (row.get("by") or "").strip() or "unnamed"
        result = (row.get("result") or "").strip()
        revision = (row.get("revision") or "").strip()
        if not revision:
            label = "verdict" if kind == "verdict" else "approval"
            sentences.append(
                "By: %s. Result: %s. %s: revision unknown."
                % (by, result, label))
            continue
        shown = shown_rev(revision)
        covers = revision == current
        if kind == "approval" and covers and not is_sponsor(by, sponsors):
            sentences.append(
                "By: %s. Result: %s. approval by %s at %s; not the sponsor."
                % (by, result, by, current_shown or shown))
            continue
        writer = (row.get("recorded_by") or "").strip()
        if kind == "approval" and covers and not is_sponsor(writer, sponsors):
            # Council F1: the row names a sponsor, but a sponsor did not
            # record it (or it predates recorded_by), so it is a claim.
            sentences.append(
                "By: %s. Result: %s. approval naming %s at %s, recorded by "
                "%s; not verified as the sponsor's."
                % (by, result, by, current_shown or shown,
                   writer or "an unnamed writer"))
            continue
        if kind == "approval" and covers:
            sentences.append(
                "By: %s. Result: %s. approved by the sponsor at %s."
                % (by, result, current_shown or shown))
            continue
        if kind == "approval":
            sentences.append(
                "By: %s. Result: %s. approval at %s; %s not reviewed."
                % (by, result, shown, current_shown))
            continue
        if covers:
            sentences.append(
                "By: %s. Result: %s. verdict at %s." % (by, result, shown))
            continue
        sentences.append(
            "By: %s. Result: %s. verdict at %s; %s not reviewed."
            % (by, result, shown, current_shown))
    return " ".join(sentences)


def prerequisite_words(item, items, verdict=True):
    """Name each prerequisite against the folded items, including the archive.

    A closed prerequisite is done. An unfinished one is waiting on, with its
    link, and the next action is not permitted. Every prerequisite done means
    the next action is dependency-ready. No checkpoint, or no prerequisites,
    adds nothing: the empty-ticket sentence stays the only words.
    """
    if not isinstance(item, dict) or latest(item) is None:
        return ""
    deps = item.get("depends_on") or []
    if not isinstance(deps, list) or not deps:
        return ""
    catalog = items if isinstance(items, dict) else {}
    sentences = []
    ready = True
    for dep in deps:
        other = catalog.get(dep)
        if isinstance(other, dict) and other.get("_orphan"):
            other = None
        if not isinstance(other, dict):
            ready = False
            sentences.append(
                "waiting on: %s. Link: none. Status: missing." % dep)
            continue
        title = (other.get("title") or dep).strip()
        ext = other.get("external") if isinstance(other.get("external"), dict) else {}
        link = (ext.get("url") or ext.get("key") or "none").strip() or "none"
        status = (other.get("status") or "").strip()
        if status == "done":
            sentences.append(
                "Prerequisite: %s. Status: done. Link: %s." % (title, link))
        elif status == "cancelled":
            sentences.append(
                "Prerequisite: %s. Status: cancelled. Link: %s." % (title, link))
        else:
            ready = False
            sentences.append(
                "waiting on: %s. Link: %s. Status: %s."
                % (title, link, status or "unknown"))
    if verdict:
        if ready:
            sentences.append("Next action: dependency-ready.")
        else:
            sentences.append("Next action: not permitted.")
    return " ".join(sentences)


EMPTY = "no checkpoint: ask the coordinator"


def blocker_words(nxt):
    """Status, text, link, and who can clear a recorded blocker.

    Each fact is named. A missing link still names the status and the text,
    so a reader can see what was stored. The command refuses that shape
    before it is stored.
    """
    if not isinstance(nxt, dict):
        nxt = {}
    text = (nxt.get("text") or "").strip()
    link = (nxt.get("link") or "").strip()
    clearer = (nxt.get("cleared_by") or "").strip() or "unknown"
    if link:
        return ("Status: blocked. Blocker: %s (%s). Who can clear it: %s."
                % (text, link, clearer))
    return "Status: blocked. Blocker: %s. Who can clear it: %s." % (text, clearer)


def words(item, deps=None, imports_now=None, sponsors=None):
    """The latest checkpoint in words, or the empty-ticket sentence.

    A missing history invents no next action. The caller shows this on the
    ticket. A refused write never reaches here with a new record, so the
    previous sentence stays.
    """
    history = []
    if isinstance(item, dict):
        history = item.get("checkpoint_history") or []
    missing = missing_words(item)
    if not history or not isinstance(history[-1], dict):
        return EMPTY + (" " + missing if missing else "")
    rec = history[-1]
    when = (rec.get("recorded_at") or "").strip()
    who = (rec.get("recorded_by") or "").strip()
    nxt = rec.get("next") if isinstance(rec.get("next"), dict) else {}
    kind = nxt.get("type")
    text = (nxt.get("text") or "").strip()
    link = (nxt.get("link") or "").strip()
    rev = rec.get("revision") if isinstance(rec.get("revision"), dict) else {}
    url = (rev.get("url") or "").strip()
    sha = (rev.get("sha") or "").strip()
    base = rec.get("baseline") if isinstance(rec.get("baseline"), dict) else {}
    result = (base.get("result") or "").strip()
    parts = []
    if when or who:
        parts.append("Recorded at %s by %s." % (when, who))
    if kind == "blocker" and text:
        parts.append(blocker_words(nxt))
    elif text:
        parts.append("Next action: %s." % text)
    if url or sha:
        parts.append("Revision: %s (%s)." % (url, sha))
    if result:
        parts.append("Baseline: %s." % result)
        parts.append(baseline_source_words(base))
    parts.append(evidence_words(rec))
    factory = factory_words(rec, imports_now)
    if factory:
        parts.append(factory)
    preaction = preaction_words(rec, deps, imports_now)
    if preaction:
        parts.append(preaction)
    verdict = verdict_words(rec, sponsors)
    if verdict:
        parts.append(verdict)
    override = override_words(rec)
    if override:
        parts.append(override)
    if not parts:
        return EMPTY
    if missing:
        parts.insert(0, "no checkpoint from the last session: " + missing
                     + " The checkpoint below is older.")
    return " ".join(parts)


def baseline_source_words(base):
    """Say whether the baseline result was observed or typed (#172).

    `worklog smoke --record` writes source "smoke" and the time it ran.
    Anything else was typed on `worklog checkpoint` and is shown as typed.
    """
    if (base.get("source") or "").strip() == "smoke":
        return "Baseline source: worklog smoke at %s." % (
            (base.get("ran_at") or "").strip())
    return "Baseline source: typed by hand."


GATE_REFUSAL = ("the gate says not permitted: record a blocker, or pass "
                "--override-gate with a reason")


def gate_permits_write(item, items):
    """#149. Whether the read before this write let the next action go.

    The read is what `worklog show` printed for the latest checkpoint. A
    checkpoint with pre-action facts gives its own verdict, counting the
    folded depends_on. Without them only an unfinished depends_on says
    not permitted. No earlier checkpoint is nothing to have read, so the
    first write is allowed. Blockers and red baselines are not affected:
    the caller asks this only for a next-action write.
    """
    rec = latest(item)
    if not rec:
        return True
    ready = deps_ready(item, items)
    if preaction_words(rec, ready):
        return next_is_permitted(rec, ready)
    return ready is not False


def override_words(rec):
    """The logged override, in words, or empty."""
    if not isinstance(rec, dict):
        return ""
    ov = rec.get("gate_override") if isinstance(rec.get("gate_override"), dict) else {}
    if not ov:
        return ""
    return ("Gate overridden by %s at %s: %s."
            % ((ov.get("by") or "").strip() or "unknown",
               (ov.get("at") or "").strip() or "an unknown time",
               (ov.get("reason") or "").strip()))


def show_words(item, items, imports_now=None, sponsors=None):
    """The words `worklog show` prints and whether the next action is
    permitted. Exactly one Next action verdict appears.

    When the checkpoint carries pre-action facts, that verdict also counts
    the folded depends_on. Otherwise the prerequisite sentence gives it.
    """
    ready = deps_ready(item, items)
    text = words(item, ready, imports_now, sponsors)
    rec = latest(item)
    has_preaction = bool(rec and preaction_words(rec, ready, imports_now))
    extra = prerequisite_words(item, items, verdict=not has_preaction)
    if extra:
        text = text + " " + extra
    if has_preaction:
        permitted = next_is_permitted(rec, ready, imports_now)
    else:
        permitted = (ready is not False and bool(rec)
                     and next_is_permitted(rec, ready, imports_now))
    return text, permitted


def missing_words(item):
    """FR-032. The session-end check's mark, in words, or empty.

    The mark stays until the next checkpoint on the item, which the fold
    clears it with.
    """
    mark = item.get(MARKER) if isinstance(item, dict) else None
    if not isinstance(mark, dict):
        return ""
    when = str(mark.get("at") or "").strip() or "an unknown time"
    who = str(mark.get("by") or "").strip() or "an unknown worker"
    return ("The session that ended at %s (%s) changed this ticket while it "
            "was in progress and recorded no checkpoint." % (when, who))


def session_check_words(with_cp, without):
    """The session-end check in plain sentences, one ticket per line."""
    if not with_cp and not without:
        return ["Session check: this session changed no ticket that is "
                "still in progress."]
    lines = ["Session check: %d ticket(s) still in progress were changed in "
             "this session; %d have no checkpoint from it."
             % (len(with_cp) + len(without), len(without))]
    for item in without:
        lines.append("%s %s: no checkpoint. Record one with `worklog "
                     "checkpoint %s`." % (item["id"], item.get("title") or "",
                                         item["id"][:8]))
    for item in with_cp:
        lines.append("%s %s: has a checkpoint recorded in this session."
                     % (item["id"], item.get("title") or ""))
    return lines
