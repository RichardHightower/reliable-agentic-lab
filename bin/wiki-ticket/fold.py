#!/usr/bin/env python3
"""
fold.py -- derive work item state from the append-only event log.

Reference implementation of WORKLOG-SPEC section 6.

State is a fold over events. Nothing here writes. The log is the truth; this
file is the only thing allowed to decide what it means.

Read section 6 before changing anything in here. In particular:
  - Order is by `ev`, never by file position and never by `ts`.
  - A corrupt line is skipped, never fatal.
  - `close` takes its status from `set`, it does not assume "done".
  - A later write to a field clears earlier recorded conflicts on that field
    (section 10.6); a conflict recorded after the write stays open.
  - A combine conflict is the exception (HH-001, HH-S-015): two `update`
    writes of one field that name the same earlier write as their `base`
    and carry different values apply neither. Only a write that `resolves`
    the field closes it. A write with no `base` stays last-writer-wins.

Taxonomy migration (docs/plans/2026-07-18-work-taxonomy.md section 3.2): the
legacy single `type` field is a deprecated alias. On create/snapshot the fold
maps it into (`level`, `kind`) and drops `type` from the ITEM (the event line
is never touched). A create carrying neither type nor kind folds to
kind:triage -- unclassified must look unclassified (section 2.3); that
default is applied on `create` only, never on `snapshot` -- a snapshot must
be a lossless round-trip of the state it was given (WORKLOG-SPEC section 7
step 7), and defaulting there would fabricate taxonomy for items that were
never created in the first place (e.g. a closed orphan). This is LENIENT by
design: the fold never crashes on a bad pair; hard validation lives at write
time (CLI) and in the hook/CI check.

Close results (O-004). `close_results` holds what each close rested on, and
`worklog audit` reads it. The rules:
  1. Nothing removes an entry or a flag on it (`undone`, `snapshot`). When
     snapshots meet, their entries are joined: two that differ only in flags
     become one with the flags of both, and any others both stay. A close or
     an update that sets the item done can add the result of its own close, and no
     event can do anything else to the field: that part was written by hand,
     and it is ignored.
  2. While the item is not done, its entries are marked `undone`, and they
     stay so. An entry that one side of a merge has undone is undone. An
     entry is also undone when it is older than an event that left
     the item not done, whether or not an earlier line in the log brought
     that entry too, so the order in which branches merge does not matter.
     A compaction that folds such an event and a later close into one
     snapshot records where the event stood, as `not_done_at`.
  3. An event that closes the item as done and carries no result came from a
     writer that records none. It adds an `unrecorded` entry with its time.
     `again` on the event says that the item was done already: no entry.
  4. A compaction that follows these rules stamps its snapshots `judged`. A
     snapshot without the stamp, open or done, adds an `unrecorded` entry
     with `snapshot` set: it may have folded closes that nothing recorded.
     The entry has the time of the last event it folded, so an old snapshot
     does not disturb an audit that starts after it.
  5. A done item has an entry that is not `undone`. An event that leaves none
     adds an `unrecorded` one.
With 1 and 5 a stamped snapshot adds nothing, so compaction does not change
what the audit reads.

Open conflicts across compactions. A compaction writes each open conflict of
an item again, as a copy beside the item's snapshot.
  1. A conflict keeps one id through every copy: the `ev` of the event that
     recorded it, which a copy carries as `conflict_id`. The sides of a combine
     conflict have ids of their own, the field and the `ev` of each write: one
     update can disagree on two fields.
  2. A snapshot lists in `settled` the ids that its history has closed. When it
     replaces an earlier snapshot, a conflict of that one that is not in
     `settled` came from a branch it never saw, and stays open. Two branches
     can each compact an item, and neither loses its conflict. For a conflict
     that is not a combine conflict it also lists a mark of what it said, for
     copies from 0.25.2 or before that name no id this history knows. Nothing
     leaves `settled`, except an id that is open again. So it grows with each
     conflict closed on the item, in every snapshot of it, also in done.jsonl
     and the archive: old lines can come back at any time.
  3. A snapshot from 0.25.3 or before has no `settled`. It cannot say what it
     has closed, so between it and another snapshot nothing is carried over.
  4. A later snapshot that has a conflict open wins over an earlier one that
     settled it: the write that closed it is not in the state that stands.

Every branch of the fold that can change a status calls `_update_close_entries`
and `_note_not_done`. A new op that can change one must call them too.
"""

import hashlib
import json
import os
import sys
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

SET_VALUED = ("labels", "depends_on")
OPEN_STATUSES = ("todo", "in_progress", "blocked")
CLOSED_STATUSES = ("done", "cancelled")

# Legacy `type` -> (level, kind). Spec 2026-07-18-work-taxonomy section 3.2.
LEGACY_TYPE_MAP = {
    "epic": ("epic", "feature"),
    "story": ("story", "feature"),
    "task": ("task", "feature"),
    "subtask": ("subtask", "feature"),
    "bug": ("task", "bug"),
}


def _normalize_taxonomy(item: Dict[str, Any], defaults: bool = True) -> None:
    """Normalize a freshly created/snapshotted item to the (level, kind) model.

    Lenient: unknown legacy types just fall through. Never raises.

    `defaults` controls whether a MISSING level/kind gets defaulted to
    task/triage (spec 2.3: an unclassified create must still fold to
    something). Only `create` wants that -- it is the one place a genuinely
    new, never-before-seen item enters the fold. `snapshot` must stay a
    lossless round-trip of whatever state it was given (compact.py writes
    the folded state verbatim, WORKLOG-SPEC section 7 step 7): a snapshot of
    an item that was itself never created (e.g. a closed orphan -- link/close
    events for an id with no matching create) has no level/kind to begin
    with, and re-fabricating defaults for it on every re-fold makes
    compaction a non-idempotent transform and fails its own verify step.
    Legacy `type` mapping still runs either way; that's real migrated data,
    not an invented default.
    """
    t = item.pop("type", None)
    if t in LEGACY_TYPE_MAP and "level" not in item and "kind" not in item:
        item["level"], item["kind"] = LEGACY_TYPE_MAP[t]
    if defaults:
        item.setdefault("level", "task")
        item.setdefault("kind", "triage")


class FoldResult:
    def __init__(self) -> None:
        self.items: Dict[str, Dict[str, Any]] = {}
        self.watermark: Optional[str] = None
        self.errors: List[str] = []
        self.orphans: List[str] = []
        self.skipped: int = 0
        self.deduped: int = 0
        # (item, field) -> the write a new `base` should name, and every
        # write of that field the fold has seen. Not item state: show and
        # snapshots never carry it.
        self.heads: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # item -> its create or latest snapshot: the base of a field's first write.
        self.origin: Dict[str, str] = {}
        # item -> where the last event stood that left it not done.
        self.not_done_at: Dict[str, str] = {}
        # The rest is for open conflicts (top of this file).
        # item -> id() of a conflict -> (the conflict, its own id). Holding the
        # conflict keeps its id() from being used again.
        self.recorded: Dict[str, Dict[int, Tuple[Dict[str, Any], str]]] = {}
        # item -> the ids and marks of the conflicts that are closed.
        self.settled: Dict[str, Set[str]] = {}
        # item -> the conflicts its latest snapshot has open, each one once.
        self.placed: Dict[str, List[Dict[str, Any]]] = {}
        # The items whose latest snapshot says what it settled.
        self.says_settled: Set[str] = set()
        # item -> the counted copies since its latest snapshot, as (what the
        # copy says, its number).
        self.counted: Dict[str, Set[Tuple[str, int]]] = {}

    def conflict_ids(self, iid: str, conflict: Dict[str, Any]) -> List[str]:
        """The ids of one open conflict of the item: one for each side of a
        combine conflict, else one."""
        known = self.recorded.get(iid, {}).get(id(conflict))
        return _side_ids(conflict) or ([known[1]] if known else [])

    def open_conflict_ids(self, iid: str) -> Set[str]:
        return {cid for c in (self.items.get(iid) or {}).get("_conflicts") or ()
                for cid in self.conflict_ids(iid, c)}

    def head(self, iid: str, field: str) -> Optional[str]:
        """The `ev` a write of this field should name as its base.

        A field never written names the item's create or snapshot, so two
        first writes of it are a fork, not last-writer-wins."""
        h = self.heads.get((iid, field))
        return (h["head"] if h else None) or self.origin.get(iid)

    def open_items(self) -> List[Dict[str, Any]]:
        return [i for i in self.items.values() if i.get("status") in OPEN_STATUSES]

    def closed_items(self) -> List[Dict[str, Any]]:
        return [i for i in self.items.values() if i.get("status") in CLOSED_STATUSES]

    def conflicts(self) -> List[Tuple[str, Dict[str, Any]]]:
        out = []
        for iid, item in self.items.items():
            for c in item.get("_conflicts", []):
                out.append((iid, c))
        return out


def external_owners(items: Iterable[Dict[str, Any]]) -> Dict[Tuple[Any, str], List[str]]:
    """(system, key) -> sorted ids of every item claiming that remote ticket.

    One remote ticket has exactly one local owner. Two owners and every sync
    overwrites the ticket with whichever item changed last: the correctly
    linked item is hash-clean so it is skipped forever and never repairs the
    damage, while the wrong one keeps re-pushing (github#226).

    Not a violation of spec section 9.2's "never key on external.key" -- that
    rule is about IDENTITY, and the ULID is still the only primary key; no
    lookup here is ever done by external key. This is a uniqueness constraint
    on a nullable secondary attribute.

    (system, key), never key alone: ado:294 and github:294 are unrelated
    tickets, and a mid-migration repo legitimately holds both. str() the key
    because adapters return ints -- 294 must not be a different ticket from
    "294".

    Returns every owner, not just the duplicates: `link` needs "who else owns
    this", `sync` needs "which keys have more than one". One filter each.
    """
    owners: Dict[Tuple[Any, str], List[str]] = {}
    for i in items:
        ext = i.get("external") or {}
        if ext.get("key"):
            owners.setdefault((ext.get("system"), str(ext["key"])), []).append(i["id"])
    return {k: sorted(v) for k, v in owners.items()}


def read_lines(paths: Iterable[str], result: FoldResult) -> List[Dict[str, Any]]:
    """Step 1: parse. A bad line is reported and skipped -- never fatal.

    A single corrupt line must not prevent reading the rest of the log. This is
    not defensive politeness: union merge (section 8.1) plus a missing trailing
    newline can fuse two valid lines into one invalid one, and that must cost
    two events, not the entire history.
    """
    events: List[Dict[str, Any]] = []
    for path in paths:
        try:
            fh = open(path, "r", encoding="utf-8")
        except FileNotFoundError:
            continue
        with fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip() or (os.path.basename(path) == "archive-summary.md" and line.startswith("#")):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError as e:
                    result.errors.append(f"{path}:{lineno}: unparseable: {e}")
                    result.skipped += 1
                    continue
                if not isinstance(ev, dict) or "ev" not in ev or "op" not in ev:
                    result.errors.append(f"{path}:{lineno}: missing ev/op")
                    result.skipped += 1
                    continue
                if ev["op"] != "compact" and "item" not in ev:
                    result.errors.append(f"{path}:{lineno}: missing item")
                    result.skipped += 1
                    continue
                ev["_line"] = line.strip()
                events.append(ev)
    return events


def dedupe_and_sort(events: List[Dict[str, Any]], result: FoldResult) -> List[Dict[str, Any]]:
    """Steps 2 and 3: dedupe by `ev`, then sort by `ev`.

    Union merge duplicates lines and scrambles their order, so both of these are
    load-bearing. ULIDs sort lexicographically by time, so this is a string sort.

    `ev` alone is a total order here, and deliberately: dedupe runs FIRST and is
    keyed on `ev`, so no two events reaching the sort can share one. This used
    to carry an (actor, line-hash) tiebreak for determinism across machines --
    unreachable by construction, and worse than silence, because it advertised
    a guarantee that came from the dedupe above it (worklog#259).
    """
    seen: Dict[str, Dict[str, Any]] = {}
    for ev in events:
        key = ev["ev"]
        if key in seen:
            result.deduped += 1
            continue
        seen[key] = ev
    # Two snapshots can have folded up to one event. The later one also knows
    # what the earlier one said. By `ev`, each copy of a conflict follows its
    # own snapshot.
    return sorted(seen.values(), key=lambda ev: (position(ev), ev["ev"]))


def position(ev: Dict[str, Any]) -> Tuple[str, int]:
    """Where an event applies in the fold. Identity is still `ev`; this is
    only ordering.

    A snapshot applies where the events it folded were -- at its `through` --
    not at the moment the compactor happened to write it (#284). The
    compactor mints the snapshot's own `ev` at compaction time, so it sorts
    above everything; a branch that closed an item before that compaction ran
    would then have its close applied FIRST and immediately overwritten by
    the snapshot, because a snapshot replaces state entirely. The work
    vanished even though the event was still in the log.

    Ordering by `through` puts the snapshot back where it belongs: after the
    events it folded, before anything that happened later on any branch.

    The second element keeps a snapshot ahead of a same-positioned ordinary
    event, so the later event wins rather than being replaced. Legacy
    snapshots carry no `through` and fall back to their own `ev`, which is
    exactly how they sorted before.

    A compaction also writes each open conflict of the item again. Such a copy
    has the `through` of its snapshot and applies right after it, so a later
    snapshot replaces both.
    """
    if ev.get("op") in ("snapshot", "conflict") and ev.get("through"):
        return (ev["through"], 0)
    return (ev["ev"], 1)


def is_placed_copy(ev: Dict[str, Any]) -> bool:
    """True for a copy of an open conflict that names its conflict and its
    place. It belongs to its snapshot, so the watermark spares both: a branch
    that compacted earlier than the other side's last event wrote it."""
    return ev.get("op") == "conflict" and bool(ev.get("through")) \
        and isinstance(ev.get("conflict_id"), str)


def apply_watermark(events: List[Dict[str, Any]], result: FoldResult) -> List[Dict[str, Any]]:
    """Step 4: drop everything the compactor already folded into a snapshot.

    Snapshots are exempt -- they carry the state those events produced. So are
    the copies of open conflicts that belong to them (is_placed_copy).

    The rule is PER ITEM, and that is the whole point (#284). The global
    watermark this used to apply was `max_ev` over the log the compaction
    read -- a TIME marker being used as a CONTENT marker. An event created on
    a branch before a compaction ran on main was never folded into any
    snapshot, yet still sorted below that global mark, so merging the branch
    back silently discarded it. Reproduced deterministically; the live
    2026-07-31 incident carried three such events and they survived only
    because the merge guard blocked and a human re-applied them by hand.

    Two rules replace it:

      - An item with NO snapshot never has events dropped. Nothing folded
        them, so nothing carries their state. This is compaction's own
        "never drop data" principle (spec 7 step 3) applied on the read side.
      - An item WITH a snapshot drops only its own events at/below that
        snapshot's `through` -- the highest ev the compactor actually folded
        for that item.

    Legacy logs whose snapshots predate `through` fall back to the global
    mark, so an un-upgraded log still folds exactly as it did before. The
    no-snapshot rule applies to them too, because it can only ever restore
    data.
    """
    marks = [e.get("through") for e in events if e["op"] == "compact" and e.get("through")]
    result.watermark = max(marks) if marks else None

    # item -> highest ev its snapshots claim to have folded. A union merge can
    # leave two snapshots for one item; the later compaction's is the truth.
    covered: Dict[str, str] = {}
    for e in events:
        if e["op"] != "snapshot":
            continue
        through = e.get("through")
        if through and through > covered.get(e["item"], ""):
            covered[e["item"]] = through
    snapshotted = {e["item"] for e in events if e["op"] == "snapshot"}

    kept = []
    for e in events:
        if e["op"] == "compact":
            continue
        if e["op"] == "snapshot" or is_placed_copy(e):
            kept.append(e)
            continue
        iid = e.get("item")
        if iid not in snapshotted:
            kept.append(e)          # nothing folded it; never drop it
            continue
        limit = covered.get(iid) or result.watermark
        if limit is None or e["ev"] > limit:
            kept.append(e)
    return kept


def _drop_close_records(item: Dict[str, Any]) -> None:
    """FR-028: an approval or a force belongs to one close of a parent."""
    for gone in ("close_approval", "close_forced"):
        item.pop(gone, None)


UNRECORDED = "unrecorded"


def _close_entries(item: Dict[str, Any]) -> List[Any]:
    """The item's `close_results`. Anything but a list is kept as the one
    entry of a list, which the audit then names as unreadable."""
    entries = item.get("close_results")
    if entries is None:
        return []
    if not isinstance(entries, list):
        entries = item["close_results"] = [entries]
    return entries


RESULT_FLAGS = ("undone", "snapshot")


def _content_and_flags(entry: Any) -> Tuple[Any, set]:
    """(the entry without its flags, the flags that are set)."""
    if not isinstance(entry, dict):
        return entry, set()
    return ({k: v for k, v in entry.items() if k not in RESULT_FLAGS},
            {f for f in RESULT_FLAGS if entry.get(f)})


def _is_own_result(ev: Dict[str, Any], entry: Any) -> bool:
    """False for an entry on an event that does not close the item as done, and
    for one that names the close of another event. Before 0.25.3, merge-rescue gave
    a close a new id and left the first one, `rescued_from`, in its result. An
    entry with no readable id stays, and the audit reports it."""
    if ev["op"] not in ("close", "update") \
            or (ev.get("set") or {}).get("status") != "done":
        return False
    return not isinstance(entry, dict) or not isinstance(entry.get("ev"), str) \
        or entry["ev"] in (ev["ev"], ev.get("rescued_from"))


def _ignore_result_edits(ev: Dict[str, Any]) -> Dict[str, Any]:
    """`ev` with no change to `close_results` but its own result (rule 1)."""
    clean = dict(ev)
    for part in ("set", "del"):
        if "close_results" in (ev.get(part) or {}):
            clean[part] = {field: value for field, value in ev[part].items()
                           if field != "close_results"}
    added = (ev.get("add") or {}).get("close_results")
    if added is not None:
        own = [entry for entry in (added if isinstance(added, list) else [added])
               if _is_own_result(ev, entry)]
        clean["add"] = {field: value for field, value in ev["add"].items()
                        if field != "close_results"}
        if own:
            clean["add"]["close_results"] = own
    return clean


def last_not_done(snapshot: Dict[str, Any]) -> str:
    """Where the event stood that last left the item not done, or "". Another
    type was written by hand, and as text it could sort after every id."""
    at = snapshot.get("not_done_at")
    return at if isinstance(at, str) else ""


def _join_entries(entries: List[Any], others: List[Any]) -> List[Any]:
    """`entries` with every entry and every flag of `others` (rule 1)."""
    joined = list(entries)
    for entry in others:
        content, flags = _content_and_flags(entry)
        matches = [n for n, known in enumerate(joined)
                   if _content_and_flags(known)[0] == content]
        if not matches:
            joined.append(entry)
        elif not any(flags <= _content_and_flags(joined[n])[1] for n in matches):
            # The one with the fewest flags, so list order does not matter.
            n = min(matches,
                    key=lambda n: sorted(_content_and_flags(joined[n])[1]))
            joined[n] = dict(joined[n], **dict.fromkeys(flags, True))
    return joined


def _update_close_entries(item: Dict[str, Any], ev: Dict[str, Any],
                          not_done_at: str) -> None:
    """Apply rules 2 to 5 of close results (top of this file) after `ev`. An
    earlier event at `not_done_at` left the item not done."""
    entries = [
        dict(entry, undone=True) if isinstance(entry, dict)
        and isinstance(entry.get("ev"), str) and entry["ev"] < not_done_at else entry
        for entry in _close_entries(item)]
    done = item.get("status") == "done"
    snapshot = ev["op"] == "snapshot"
    if snapshot:
        needs_mark = not ev.get("judged")
    else:
        closing = done and (ev["op"] == "close" or (
            ev["op"] == "update"
            and (ev.get("set") or {}).get("status") == "done"))
        needs_mark = closing and not (
            ev.get("again") or (ev.get("add") or {}).get("close_results"))
    has_standing_entry = any(isinstance(entry, dict) and not entry.get("undone")
                             for entry in entries)
    if needs_mark or (done and not has_standing_entry):
        mark = {"ev": position(ev)[0], "kind": UNRECORDED}
        if snapshot:
            mark["snapshot"] = True
        matches = [entry for entry in entries if _content_and_flags(entry)[0]
                   == _content_and_flags(mark)[0]]
        if done and all(match.get("undone") for match in matches):
            entries = entries + [mark]      # rule 5: this one stands
        else:
            entries = _join_entries(entries, [mark])
    if not done:
        entries = [dict(entry, undone=True) if isinstance(entry, dict) else entry
                   for entry in entries]
    if entries:
        item["close_results"] = entries


def _note_not_done(result: FoldResult, item: Dict[str, Any],
                   ev: Dict[str, Any]) -> None:
    """Remember where an event that sets the status left the item not done."""
    if item.get("status") != "done" and (
            ev["op"] in ("create", "snapshot", "close", "reopen")
            or "status" in (ev.get("set") or {})):
        result.not_done_at[item["id"]] = position(ev)[0]


def _from_snapshot(ev: Dict[str, Any], before: Dict[str, Any],
                   not_done_at: str) -> Dict[str, Any]:
    """The item a snapshot leaves, when the item was `before` and an event at
    `not_done_at` left it not done (rule 2)."""
    item = {"id": ev["item"]}
    _apply_mutations(item, ev)
    _normalize_taxonomy(item, defaults=False)
    entries = _join_entries(_close_entries(item), _close_entries(before))
    if entries:
        item["close_results"] = entries
    _update_close_entries(item, ev, not_done_at)
    return item


def _apply_mutations(item: Dict[str, Any], ev: Dict[str, Any]) -> None:
    """Per-field last-writer-wins. Order is `del` then `add` then `set`.

    Set-valued fields use add/del so two devs adding different labels on
    different branches don't clobber each other (section 5.5).
    """
    for field, values in (ev.get("del") or {}).items():
        current = item.get(field) or []
        item[field] = [v for v in current if v not in values]
    for field, values in (ev.get("add") or {}).items():
        current = list(item.get(field) or [])
        for v in values:
            if v not in current:
                current.append(v)
        item[field] = current
    for field, value in (ev.get("set") or {}).items():
        item[field] = value
    # Section 10.6: writing a field resolves any earlier recorded conflict on
    # it. Events apply in `ev` order, so a conflict recorded AFTER this write
    # stays open. Snapshots start from a fresh dict, which drops conflicts too.
    if item.get("_conflicts"):
        written = {f for k in ("set", "add", "del") for f in (ev.get(k) or {})}
        remaining = [c for c in item["_conflicts"]
                     if c.get("field") not in written or c.get("kind") == COMBINE]
        if remaining:
            item["_conflicts"] = remaining
        else:
            del item["_conflicts"]


COMBINE = "combine"


def _base_of(ev: Dict[str, Any], field: str) -> Optional[str]:
    b = ev.get("base")
    if isinstance(b, dict) and isinstance(b.get(field), str) and b.get(field):
        return b[field]
    return None


def _entry(ev: Dict[str, Any], value: Any) -> Dict[str, Any]:
    return {"value": value, "by": ev.get("actor") or "", "at": ev.get("ts") or "",
            "ev": ev.get("ev") or "", "op": ev.get("op") or ""}


def _side(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {k: entry[k] for k in ("value", "by", "at", "ev")}


def _note_writes(result: "FoldResult", iid: str, ev: Dict[str, Any]) -> None:
    """Every scalar write starts a new chain: create, snapshot, close, reopen."""
    for field, value in (ev.get("set") or {}).items():
        h = result.heads.setdefault((iid, field), {"head": None, "ok": [], "hist": {}})
        h["hist"][ev["ev"]] = _entry(ev, value)
        h["head"], h["ok"] = ev["ev"], [ev["ev"]]


def _open_combine(item: Dict[str, Any], field: str) -> Optional[Dict[str, Any]]:
    for c in item.get("_conflicts") or []:
        if _is_combine(c) and c.get("field") == field:
            return c
    return None


def _decide_late(item: Dict[str, Any], ev: Dict[str, Any]) -> None:
    """HH-S-017: an update that `decides` held late changes closes them.

    `decides` maps each held change's original ev to {"applied": bool,
    "reason": str}. The update's own set/add/del carry the change when it
    was applied, so the fold applies it like any other write."""
    decides = ev.get("decides") if isinstance(ev.get("decides"), dict) else {}
    for orig, d in decides.items():
        d = d if isinstance(d, dict) else {}
        for c in list(item.get("_conflicts") or []):
            if c.get("field") != "late:" + orig:
                continue
            item["_conflicts"].remove(c)
            item.setdefault("conflict_resolutions", []).append({
                "field": c["field"], "value": "applied" if d.get("applied") else "not applied",
                "by": ev.get("actor") or "", "at": ev.get("ts") or "",
                "reason": str(d.get("reason") or ""),
                "values": [{"value": c.get("change"), "by": c.get("by") or "",
                            "at": c.get("at") or "", "ev": orig}]})
        if "_conflicts" in item and not item["_conflicts"]:
            del item["_conflicts"]


def _combine_update(result: "FoldResult", item: Dict[str, Any],
                    ev: Dict[str, Any]) -> Dict[str, Any]:
    """HH-001: decide each scalar write of an update before it is applied.

    Returns the event to apply, without the fields this write must not
    change. A write that names as its base the write the field now holds
    (or one that agreed with it) is an edit. A write whose base is an
    earlier write of the field, with a value the field does not hold, is a
    fork: the field goes back to the base value and a combine conflict
    lists every value, author and time. A field's first write names the
    item's create or snapshot as its base, so two first writes fork too.
    A write with no base, or a base the fold never saw (folded into a
    snapshot), stays last-writer-wins.
    While a combine conflict is open, every write of the field joins it,
    replacing the entry it was based on; only `resolves` closes it.
    """
    sets = ev.get("set") or {}
    if not sets:
        return ev
    resolves = ev.get("resolves") if isinstance(ev.get("resolves"), dict) else {}
    keep = dict(sets)
    for field, value in sets.items():
        h = result.heads.setdefault((item["id"], field), {"head": None, "ok": [], "hist": {}})
        mine = _entry(ev, value)
        h["hist"][ev["ev"]] = mine
        base = _base_of(ev, field)
        if h["head"] is None and base is not None and base == result.origin.get(item["id"]):
            # The field's first write: its base is the item's create or
            # snapshot, which held the field's default (or nothing).
            h["hist"][base] = {"value": item.get(field), "by": "", "at": "",
                               "ev": base, "op": "create"}
            h["head"], h["ok"] = base, [base]
        open_c = _open_combine(item, field)
        if field in resolves:
            overrides = ev.get("overrides")
            replaced = overrides.get(field) if isinstance(overrides, dict) else None
            replaced = replaced if isinstance(replaced, dict) else {}
            if open_c is not None:
                item["_conflicts"].remove(open_c)
                if not item["_conflicts"]:
                    del item["_conflicts"]
            if open_c is not None or replaced:
                # An override (#69) names the choice it replaces, and keeps
                # the values the workers wrote beside it.
                item.setdefault("conflict_resolutions", []).append({
                    "field": field, "value": value, "by": mine["by"],
                    "at": mine["at"], "reason": str(resolves.get(field) or ""),
                    "values": (open_c or replaced).get("values") or [],
                    **({"overrides": {k: v for k, v in replaced.items()
                                      if k != "values"}} if replaced else {})})
            h["head"], h["ok"] = ev["ev"], [ev["ev"]]
            continue
        if open_c is not None:
            cb = open_c.get("base_ev")
            if base and cb and base < cb and base in h["hist"] and cb in h["hist"] \
                    and base not in {e.get("ev") for e in open_c.get("values") or []}:
                # This write forked before the conflict's base was written,
                # so that base is one more side; the field goes back further.
                open_c["values"] = (open_c.get("values") or []) + [_side(h["hist"][cb])]
                open_c["base_ev"], open_c["base"] = base, h["hist"][base]["value"]
                if open_c["base"] is None:
                    item.pop(field, None)
                else:
                    item[field] = open_c["base"]
            # A write replaces only its own author's entry it was based on.
            vals = [e for e in open_c.get("values") or []
                    if e.get("ev") != base or e.get("by") != mine["by"]]
            vals.append(_side(mine))
            open_c["values"] = vals
            del keep[field]
            continue
        # A close or reopen the update raced with stays last-writer-wins
        # here; a change to an item closed since is HH-S-017's decision.
        lifecycle = any(h["hist"].get(e, {}).get("op") in ("close", "reopen")
                        for e in h["ok"])
        if base is None or h["head"] is None or base in h["ok"] \
                or base not in h["hist"] or lifecycle:
            h["head"], h["ok"] = ev["ev"], [ev["ev"]]
            continue
        if value == item.get(field):
            h["ok"].append(ev["ev"])  # same value twice is not a conflict
            del keep[field]
            continue
        sides = [_side(h["hist"][e]) for e in h["ok"] if e in h["hist"]]
        item.setdefault("_conflicts", []).append({
            "field": field, "kind": COMBINE, "base_ev": base,
            "base": h["hist"][base]["value"], "values": sides + [_side(mine)]})
        if h["hist"][base]["value"] is None:
            item.pop(field, None)
        else:
            item[field] = h["hist"][base]["value"]
        # A reader now sees the base value, so a write it makes names the
        # base and joins the conflict beside both sides, replacing neither.
        h["head"], h["ok"] = base, [base]
        del keep[field]
    if keep == sets:
        return ev
    out = dict(ev)
    out["set"] = keep
    return out


def _is_combine(conflict: Any) -> bool:
    return isinstance(conflict, dict) and conflict.get("kind") == COMBINE


def _side_id(conflict: Dict[str, Any], side: Any) -> str:
    """The id of one side of a combine conflict. A side with no `ev`, which
    only a line written by hand has, goes by what it says."""
    ev = side.get("ev") if isinstance(side, dict) else None
    return "%s:%s" % (conflict.get("field"),
                      ev if isinstance(ev, str) else _content_mark(side))


def _sides(conflict: Any) -> List[Any]:
    values = conflict.get("values") if _is_combine(conflict) else None
    return values if isinstance(values, list) else []


def _side_ids(conflict: Any) -> List[str]:
    return [_side_id(conflict, side) for side in _sides(conflict)]


def _content_mark(conflict: Any, number: int = 0) -> str:
    """What a conflict says, short enough to stand in `settled`. `number` tells
    equal conflicts that were closed together apart."""
    text = json.dumps(conflict, sort_keys=True)
    return "said:%s:%d" % (
        hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], number)


def _with_sides_of(first: Dict[str, Any], others: List[Any]) -> Dict[str, Any]:
    """`first` with each side of `others` that it lacks."""
    values = list(_sides(first))
    ids = set(_side_ids(first))
    for other in others:
        for side in _sides(other):
            sid = _side_id(other, side)
            if sid not in ids:
                values.append(side)
                ids.add(sid)
    return dict(first, values=values)


def _noting_settled(events: Iterable[Dict[str, Any]],
                    result: FoldResult) -> Iterator[Dict[str, Any]]:
    """Each event, and after the fold applied it, note the conflicts that it
    closed. This sees every way to close one. A snapshot closes none: it says
    itself what is settled. Nor does a `conflict` event.

    This works only while the fold applies each event before it asks for the
    next one: the code after a `yield` reads what that event left. Do not put
    these events in a list first."""
    for ev in events:
        if ev["op"] in ("snapshot", "conflict"):
            yield ev
            continue
        was_open = result.open_conflict_ids(ev["item"])
        yield ev
        if not was_open:
            continue
        gone = was_open - result.open_conflict_ids(ev["item"])
        if gone:
            settled = result.settled.setdefault(ev["item"], set())
            settled.update(gone)
            recorded = result.recorded.get(ev["item"], {})
            closed: List[Any] = []
            for key, (conflict, cid) in list(recorded.items()):
                if cid in gone and not _is_combine(conflict):
                    settled.add(_content_mark(conflict, closed.count(conflict)))
                    closed.append(conflict)
                    del recorded[key]


def _carry_conflicts(result: FoldResult, item: Dict[str, Any],
                     ev: Dict[str, Any], before: Dict[str, Any]) -> None:
    """Keep the conflicts of `before` that the snapshot `ev` never saw (rule 2
    of open conflicts, top of this file)."""
    iid = item["id"]
    settled = result.settled.setdefault(iid, set())
    said = ev.get("settled")
    knows = isinstance(said, list)
    if knows:
        settled.update(cid for cid in said if isinstance(cid, str))
    carried = []
    if knows and iid in result.says_settled:
        for conflict in before.get("_conflicts") or []:
            if _side_ids(conflict):
                sides = [side for side in _sides(conflict)
                         if _side_id(conflict, side) not in settled]
                if sides:
                    carried.append(dict(conflict, values=sides))
            elif not settled.intersection(result.conflict_ids(iid, conflict)):
                carried.append(conflict)
    if carried:
        item["_conflicts"] = carried
    result.placed[iid] = list(carried)
    result.counted.pop(iid, None)
    if knows:
        result.says_settled.add(iid)
    else:
        result.says_settled.discard(iid)


def _place_copy(result: FoldResult, item: Dict[str, Any],
                conflict: Dict[str, Any], cid: str) -> Dict[str, Any]:
    """Make room for a copy that belongs to the item's latest snapshot, and
    return the conflict to add. The copy goes last and replaces the same
    conflict carried over from an earlier snapshot, so that the latest snapshot
    decides the order."""
    iid = item["id"]
    # Its snapshot has it open, so nothing that stands has settled it.
    result.settled.setdefault(iid, set()).difference_update(
        _side_ids(conflict) or [cid])
    recorded = item.get("_conflicts") or []
    if _is_combine(conflict):
        # When both sides of a merge had writes that disagree, list them all.
        open_c = _open_combine(item, conflict.get("field"))
        replaced = [] if open_c is None else [open_c]
        conflict = _with_sides_of(conflict, replaced) if replaced else conflict
    else:
        replaced = [other for other in recorded
                    if cid in result.conflict_ids(iid, other)]
    if not replaced:    # else it was carried over, and is in there
        result.placed.setdefault(iid, []).append(conflict)
    item["_conflicts"] = [other for other in recorded
                          if not any(other is gone for gone in replaced)]
    return conflict


def _is_known_copy(result: FoldResult, item: Dict[str, Any], ev: Dict[str, Any],
                   conflict: Dict[str, Any], cid: str) -> bool:
    """True for a copy from 0.25.2 or before that adds nothing.

    It does not name its place, so a merge can bring it back beside the copies
    of a later compaction. Those hold every equal conflict, so it adds none,
    also when a write has cleared them since. With no such copy, and no
    snapshot that settled an equal conflict, it is the only record, and each
    one counts. `equal_before`, which main wrote for a while, numbers the equal
    conflicts from 0, so each number counts on its own."""
    iid = item["id"]
    settled = result.settled.setdefault(iid, set())
    sides = _side_ids(conflict)
    if set(sides or [cid]) <= settled | result.open_conflict_ids(iid):
        return True
    if sides:
        return False
    number = ev.get("equal_before")
    number = number if isinstance(number, int) else 0
    known = result.placed.get(iid, []).count(conflict) > number or (
        iid in result.says_settled and _content_mark(conflict, number) in settled)
    if "equal_before" in ev:
        counted = result.counted.setdefault(iid, set())
        copy = (_content_mark(conflict), number)
        known = known or copy in counted \
            or (item.get("_conflicts") or []).count(conflict) > number
        counted.add(copy)
    if known:
        settled.add(cid)    # the same line can come back once more
    return known


def _record_conflict(result: FoldResult, item: Dict[str, Any],
                     ev: Dict[str, Any]) -> None:
    """Apply a `conflict` event: a new conflict, or a compaction's copy of one.
    A field has one combine conflict at most, whatever wrote it. Compaction
    relies on that: its copies would become one."""
    iid, conflict = item["id"], ev.get("set") or {}
    cid = ev["conflict_id"] if isinstance(ev.get("conflict_id"), str) else ev["ev"]
    recorded = item.setdefault("_conflicts", [])
    open_c = None
    if ev.get("actor") == "compactor" and ev.get("through"):
        conflict = _place_copy(result, item, conflict, cid)
        recorded = item["_conflicts"]
    else:
        if ev.get("actor") == "compactor":
            if _is_known_copy(result, item, ev, conflict, cid):
                if not recorded:
                    del item["_conflicts"]
                return
            if _side_ids(conflict):     # without the sides that are closed
                settled = result.settled[iid]
                conflict = dict(conflict, values=[
                    side for side in _sides(conflict)
                    if _side_id(conflict, side) not in settled])
        if _is_combine(conflict):
            open_c = _open_combine(item, conflict.get("field"))
    if open_c is None:
        recorded.append(conflict)
    else:
        conflict = _with_sides_of(open_c, [conflict])
        recorded[[c is open_c for c in recorded].index(True)] = conflict
    result.recorded.setdefault(iid, {})[id(conflict)] = (conflict, cid)


def fold(paths: Iterable[str] = ("todo.jsonl", "done.jsonl")) -> FoldResult:
    result = FoldResult()
    return fold_events(read_lines(paths, result), result)


def fold_events(events: Iterable[Dict[str, Any]],
                result: Optional[FoldResult] = None) -> FoldResult:
    """The fold of events already read, in any order."""
    result = result or FoldResult()
    kept = apply_watermark(dedupe_and_sort(events, result), result)
    for ev in _noting_settled(kept, result):
        iid, op = ev["item"], ev["op"]
        known = iid in result.items
        if op != "snapshot":
            ev = _ignore_result_edits(ev)

        if op == "snapshot":
            # Replaces state entirely -- it IS the fold of everything below the
            # watermark. Never merge into what's already there, except the
            # results of closes, which are a record and not state, and the
            # open conflicts of a branch that this snapshot never saw.
            # A snapshot of a done item says when it was last not done.
            result.not_done_at[iid] = max(result.not_done_at.get(iid, ""),
                                          last_not_done(ev))
            before = result.items.get(iid) or {}
            item = _from_snapshot(ev, before, result.not_done_at[iid])
            _carry_conflicts(result, item, ev, before)
            result.items[iid] = item
            _note_not_done(result, item, ev)
            result.origin[iid] = ev["ev"]
            _note_writes(result, iid, ev)
            continue

        if op == "create":
            if known:
                # Duplicate create for one item: keep the earlier, treat as update.
                _apply_mutations(result.items[iid], ev)
                _update_close_entries(result.items[iid], ev,
                                      result.not_done_at.get(iid, ""))
                _note_not_done(result, result.items[iid], ev)
                continue
            item = {"id": iid}
            _apply_mutations(item, ev)
            _normalize_taxonomy(item)
            _update_close_entries(item, ev, result.not_done_at.get(iid, ""))
            _note_not_done(result, item, ev)
            result.items[iid] = item
            result.origin[iid] = ev["ev"]
            _note_writes(result, iid, ev)
            continue

        if not known:
            # Step 6: an event for an item with no create/snapshot. Legitimate
            # mid-rebase. Report it; never crash, never silently invent an item.
            result.orphans.append(iid)
            result.items[iid] = {"id": iid, "_orphan": True}

        item = result.items[iid]

        if op == "conflict":
            _record_conflict(result, item, ev)
            continue  # records disagreement; changes no state

        if op == "close":
            # Status comes from `set`. A cancelled item is cancelled, not done --
            # assuming "done" here silently reports abandoned work as shipped.
            # The record of an earlier close never stands beside a later one's.
            _drop_close_records(item)
            _apply_mutations(item, ev)
            _note_writes(result, iid, ev)
            if item.get("status") not in CLOSED_STATUSES:
                item["status"] = "done"
            _update_close_entries(item, ev, result.not_done_at.get(iid, ""))
            _note_not_done(result, item, ev)
            continue

        if op == "reopen":
            _apply_mutations(item, ev)
            _note_writes(result, iid, ev)
            if item.get("status") in CLOSED_STATUSES or "status" not in item:
                item["status"] = "todo"
            item.pop("resolution", None)
            _drop_close_records(item)
            _update_close_entries(item, ev, result.not_done_at.get(iid, ""))
            _note_not_done(result, item, ev)
            continue

        if op == "checkpoint":
            # Append. A later snapshot carries the list in its public state,
            # and a checkpoint after that snapshot appends again. A set of
            # the whole list would drop the other branch's entry.
            record = ev.get("set") or {}
            if record:
                item.setdefault("checkpoint_history", []).append(record)
                # FR-032: a checkpoint answers the session-end check's mark.
                item.pop("checkpoint_missing", None)
                nxt = record.get("next") if isinstance(record.get("next"), dict) else {}
                if nxt.get("type") == "blocker":
                    item["status"] = "blocked"
                    _drop_close_records(item)
                    _update_close_entries(item, ev, result.not_done_at.get(iid, ""))
                    result.not_done_at[iid] = position(ev)[0]
            continue

        # update, link
        if op == "update":
            _decide_late(item, ev)
            ev = _combine_update(result, item, ev)
            # A status that is held as a conflict closes nothing.
            if any(c.get("field") == "status"
                   for c in item.get("_conflicts") or []):
                ev = _ignore_result_edits(ev)
        else:
            _note_writes(result, iid, ev)
        _apply_mutations(item, ev)
        # An ingest or a resolved conflict can reopen an item by its status.
        if item.get("status") not in CLOSED_STATUSES:
            _drop_close_records(item)
        _update_close_entries(item, ev, result.not_done_at.get(iid, ""))
        _note_not_done(result, item, ev)

    return result


def main(argv: List[str]) -> int:
    paths = argv[1:] or [".work/todo.jsonl", ".work/done.jsonl"]
    r = fold(paths)
    for e in r.errors:
        print(f"warn: {e}", file=sys.stderr)
    if r.orphans:
        print(f"warn: {len(r.orphans)} orphan item(s): {sorted(set(r.orphans))}", file=sys.stderr)
    print(json.dumps(sorted(r.items.values(), key=lambda i: i["id"]), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
