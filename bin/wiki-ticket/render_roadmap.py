#!/usr/bin/env python3
"""
render_roadmap.py -- generate the roadmap from the log. WORKLOG-SPEC 13.1.

Pure function of the log: fold in, markdown out, byte-deterministic. The
pre-commit hook regenerates and diffs, so `generated-at` is derived from the
newest event's ULID timestamp -- wall clock here would fail every commit.

Read-only for humans (invariant 15.7). There is no parser; to change the
roadmap, change the work items.
"""
import hashlib
import json
import re
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ulid
from fold import fold, CLOSED_STATUSES, OPEN_STATUSES

PATHS = (".work/todo.jsonl", ".work/done.jsonl")
# Folded together with PATHS (#201): rows, counts, source_hash and the
# provenance stamp are a function of todo+done+archive, so moving a closed
# snapshot from done.jsonl into the archive (an eviction) changes nothing.
ARCHIVE_PATHS = (".work/archive.jsonl", ".work/archive-summary.md")
KINDS = ("feature", "bug", "ops", "triage")  # fixed order: deterministic mix
# ponytail: paths hardcoded to spec defaults; parse .work/config.yml when
# someone actually changes paths: (stdlib has no yaml).


def top_event(paths):
    """Newest event across the input files; None on an empty log.

    Returns the whole event, not just its id, because the roadmap needs two
    facts from it: the ULID for `generated_at` and the `git` field for
    `git_hash`. Both must come from committed bytes — see render().
    """
    top = None
    for path in paths:
        try:
            fh = open(path, encoding="utf-8")
        except FileNotFoundError:
            continue
        with fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                    e = ev.get("ev")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if isinstance(e, str) and (top is None or e > top.get("ev")):
                    top = ev
    return top


_ULID = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")


def _is_ulid(value):
    return isinstance(value, str) and bool(_ULID.fullmatch(value))


def provenance_event(paths):
    """The event derived docs are stamped with: {"ev", "git"} or None.

    Like top_event, except that a line the compactor wrote counts as the
    event it folded, not as itself (#201). compact.py stamps every snapshot,
    conflict and compact line with `prov_ev` and `prov_git`: the provenance
    of the log it read. Folding the log into snapshots then leaves the
    roadmap's `generated_at` and `git_hash` where they were, so a
    compaction commit touches only `.work/` and needs no re-render. A
    compactor line without `prov_ev` (written before #201) still counts as
    itself, so an old log renders exactly as it did.

    top_event and max_ev are unchanged: compaction's watermark must stay
    the newest raw ULID.
    """
    best = None
    for path in paths:
        try:
            fh = open(path, encoding="utf-8")
        except FileNotFoundError:
            continue
        with fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                    e, g = ev.get("ev"), ev.get("git")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if ev.get("actor") == "compactor" and _is_ulid(ev.get("prov_ev")):
                    e, g = ev["prov_ev"], ev.get("prov_git")
                if isinstance(e, str) and (best is None or e > best["ev"]):
                    best = {"ev": e}
                    if g:
                        best["git"] = g
    return best


def max_ev(paths):
    """Newest event ULID across the input files; None on an empty log."""
    top = top_event(paths)
    return top.get("ev") if top else None


def root_epic_id(item_id, items):
    seen = set()
    cur = items.get(item_id)
    while cur and cur.get("parent") in items and cur["parent"] not in seen:
        seen.add(cur["parent"])
        cur = items[cur["parent"]]
    # Taxonomy migration: fold guarantees `level` on every item; the old
    # `type` field no longer survives the fold.
    return cur["id"] if cur and cur.get("level") == "epic" else None


def ref(item):
    ext = item.get("external") or {}
    if ext.get("key") and ext.get("url"):
        return f"[{ext['key']}]({ext['url']})"
    if ext.get("key"):
        return ext["key"]
    return item["id"][:8]


def open_blockers(item, items):
    out = []
    for dep in item.get("depends_on") or []:
        blocker = items.get(dep)
        if blocker is not None and blocker.get("_orphan"):
            blocker = None
        if blocker is None:
            out.append(f"{dep[:8]} (missing)")
        elif blocker.get("status") not in CLOSED_STATUSES:
            out.append(ref(blocker))
    return out


def section(item, items):
    if item.get("priority") == "P0" or item.get("status") == "in_progress":
        return "Now"
    if item.get("priority") == "P1":
        return "Next"
    if item.get("priority") == "P2" and not open_blockers(item, items):
        return "Next"
    return "Later"


def epic_members(eid, items):
    """Non-epic, non-cancelled members of the epic's subtree (open+closed)."""
    return [i for i in items.values()
            if i.get("level") != "epic" and i.get("status") != "cancelled"
            and root_epic_id(i["id"], items) == eid]


def finished_epic_ids(items, sec, prereqs):
    """Open epics in this section whose members are all done.

    Those epics have no open rows, so they never enter the open-item bucket.
    Keep the heading: "N of N done" and an empty table.
    """
    found = []
    for item in items.values():
        if item.get("level") != "epic" or item.get("status") not in OPEN_STATUSES:
            continue
        if section(item, prereqs) != sec:
            continue
        members = epic_members(item["id"], items)
        if not members:
            continue
        if any(m.get("status") in OPEN_STATUSES for m in members):
            continue
        found.append(item["id"])
    return found


def kind_mix(members):
    """'feature 4 / bug 2' segment; '' when everything is feature (the common case)."""
    counts = [(k, sum(1 for i in members if i.get("kind") == k)) for k in KINDS]
    if all(k == "feature" or n == 0 for k, n in counts):
        return ""
    return " / ".join(f"{k} {n}" for k, n in counts if n)


def derived_milestone(members):
    """Epic milestone is derived from children (spec 2.5): unanimous value or 'mixed'."""
    ms = {i.get("milestone") for i in members if i.get("milestone")}
    if not ms:
        return ""
    return ms.pop() if len(ms) == 1 else "mixed"


def row(i, items):
    blockers = ", ".join(open_blockers(i, items)) or "—"
    return (f"| {ref(i)} | {i.get('title', '')} | {i.get('level', '')} "
            f"| {i.get('priority', '—')} "
            f"| {i.get('status', '').replace('_', ' ')} | {blockers} |")


VIZ_ALL = ("deps", "hierarchy", "gantt")


def render(paths=PATHS, viz="deps,hierarchy", archive_paths=None):
    # Default MUST match cmd_roadmap_render's --viz default: the pre-commit
    # freshness gate diffs bare `python3 bin/wiki-ticket/render_roadmap.py` output against
    # the file worklog wrote.
    if archive_paths is None:
        # A caller rendering other files gets no archive unless it names one.
        archive_paths = ARCHIVE_PATHS if tuple(paths) == PATHS else ()
    # The archive is folded in too (#201): eviction moves old closed
    # snapshots out of done.jsonl, and a roadmap folded from todo+done
    # alone would change (epic "N of M done" counts, source_hash) on every
    # compaction that evicts, although no item changed. The union fold is
    # what compaction verifies is unchanged, so the roadmap is stable
    # across compaction.
    present = [p for p in archive_paths if os.path.exists(p)]
    r = fold(list(paths) + present)
    items = r.items

    src = json.dumps(sorted(items.values(), key=lambda i: i["id"]),
                     sort_keys=True, separators=(",", ":"))
    source_hash = hashlib.sha256(src.encode()).hexdigest()[:8]
    # Same files as compact.py reads for prov_ev (#201, council F4).
    top = provenance_event(list(paths) + present)
    gen = (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(ulid.timestamp_ms(top["ev"]) / 1000))
           if top else "never")
    # The commit the DATA came from, read off the newest event (every event
    # has carried `git` since 0.19.1). Never `git rev-parse` here: pre-commit
    # regenerates this file and diffs it, so a value derived from HEAD would
    # be the parent commit on the run that writes it and the current one on
    # the next run -- failing every commit thereafter. On pull_request CI it
    # is worse: the checkout is a synthetic refs/pull/N/merge sha that exists
    # in no local clone, so no stored value could ever match. Omitted when
    # absent (pre-0.19.1 logs, or no git), never written empty -- an empty
    # value opens a block list in ia.parse_front_matter and swallows the
    # lines after it.
    commit = (top or {}).get("git")

    open_non_epic = [i for i in r.open_items() if i.get("level") != "epic"]
    blocked = [i for i in open_non_epic
               if i.get("status") == "blocked" or open_blockers(i, items)]
    epics_in_flight = {root_epic_id(i["id"], items) for i in open_non_epic} - {None}
    triage = sorted((i for i in r.open_items() if i.get("kind") == "triage"),
                    key=lambda i: i["id"])

    lines = [
        # YAML frontmatter replaces the legacy HTML-comment header (plan
        # ia-content-model §5.4). Deterministic: generated_at derives from
        # the newest event ULID, never wall clock. Gollum-style wikis strip
        # this block at publish time (wiki-publish §3).
        "---",
        "wiki_key: roadmap",
        "doc_type: roadmap",
        "truth_state: current",
        f'source_hash: "{source_hash}"',
        f"generated_at: {gen}",
        # source_hash above and git_hash below are both quoted, and that is
        # not cosmetic. Events carry the SHORT sha, and source_hash is a hex
        # digest prefix; either can be all digits. ia._scalar reads an
        # all-digit value without a leading zero as an int before it
        # considers quotes, so roughly one short sha in 27 would come back as
        # an integer. Before #209 a leading zero was lost too: source_hash
        # 03087172 was indexed as 3087172. Quoting reaches the quote-strip
        # branch first.
    ] + ([f'git_hash: "{commit}"'] if commit else []) + [
        "---",
        "",
        "<!-- GENERATED by worklog roadmap-render. DO NOT EDIT. -->",
        "",
        "> This file is generated from `.work/todo.jsonl`. Edits will be overwritten.",
        "> To change the roadmap, change the work items: `worklog add|update|close`.",
        "",
        "# Roadmap",
        "",
        f"_{len(epics_in_flight)} epic(s) in flight, "
        f"{len(open_non_epic)} open item(s), {len(blocked)} blocked, "
        f"{len(triage)} unclassified._",
    ]

    for sec in ("Now", "Next", "Later"):
        bucket = [i for i in open_non_epic if section(i, items) == sec]
        lines += ["", f"## {sec}"]
        groups = {}
        for i in bucket:
            groups.setdefault(root_epic_id(i["id"], items), []).append(i)
        for eid in finished_epic_ids(items, sec, items):
            groups.setdefault(eid, [])
        if not groups:
            lines += ["", "_Nothing here._"]
            continue
        for eid in sorted(groups, key=lambda e: e or "~"):  # "~" sorts no-epic last
            epic = items.get(eid) if eid else None
            lines.append("")
            if epic:
                members = epic_members(eid, items)
                done = sum(1 for i in members if i.get("status") == "done")
                head = f"### {epic.get('title', '?')}"
                if epic.get("priority"):
                    head += f"  ·  {epic['priority']}"
                head += f"  ·  {done} of {len(members)} done"
                mix = kind_mix(members)
                if mix:
                    head += f"  ·  {mix}"
                if sec in ("Now", "Next"):  # derived milestone: Now/Next only (spec 5)
                    dm = derived_milestone(members)
                    if dm:
                        head += f"  ·  → {dm}"
                lines.append(head)
                if epic.get("body"):
                    lines += [epic["body"].strip()]
            else:
                lines.append("### (no epic)")
            lines += ["", "| # | Item | Type | Priority | Status | Blocked by |",
                      "|---|---|---|---|---|---|"]
            for i in sorted(groups[eid], key=lambda x: (x.get("priority", "P9"), x["id"])):
                lines.append(row(i, items))

    if triage:
        lines += ["", "## Needs classification", ""]
        lines += [f"- {ref(i)} {i.get('title', '')} ({i.get('level', '')})"
                  for i in triage]

    by_ms = {}
    for i in r.open_items():
        if i.get("milestone"):
            by_ms.setdefault(i["milestone"], []).append(i)
    if by_ms:
        lines += ["", "## Milestones"]
        for ms in sorted(by_ms):
            lines += ["", f"### {ms}", "",
                      "| # | Item | Type | Priority | Status | Blocked by |",
                      "|---|---|---|---|---|---|"]
            for i in sorted(by_ms[ms], key=lambda x: (x.get("priority", "P9"), x["id"])):
                lines.append(row(i, items))

    attention = []
    for iid, c in r.conflicts():
        if c.get("kind") == "combine":
            vals = []
            for e in c.get("values") or []:
                if e.get("value") not in vals:
                    vals.append(e.get("value"))
            attention.append(
                f"- **{ref(items[iid])}** — `{c.get('field', '?')}` has parallel "
                f"values, none applied: "
                + ", ".join(f"`{v}`" for v in vals)
                + f". Resolve with `worklog resolve {iid} --field "
                f"{c.get('field', '?')} --value VALUE --reason REASON`.")
            continue
        if c.get("kind") == "late":
            attention.append(
                f"- **{ref(items[iid])}** — a late change by "
                f"{c.get('by') or 'unknown'} reached this closed item and is "
                f"held, not applied. Decide with `worklog resolve {iid} --field "
                f"{c.get('field', '?')} --reason REASON [--apply]`.")
            continue
        attention.append(
            f"- **{ref(items[iid])}** — `{c.get('field', '?')}` conflicts: "
            f"local `{c.get('local', '?')}`, remote `{c.get('remote', '?')}`. "
            f"Resolve with `worklog resolve {iid} --field {c.get('field', '?')} "
            f"--take local|remote`.")
    for iid in sorted(set(r.orphans)):
        attention.append(f"- Orphan events for `{iid[:8]}` — no create/snapshot yet.")
    # Bug 222: an open epic whose children are all closed (or has none) never
    # lands in Now/Next/Later -- those buckets are built from open children,
    # not epics. Surface it here instead so it doesn't rot invisibly.
    stale_epics = sorted(
        (i for i in items.values() if i.get("level") == "epic"
         and i.get("status") in OPEN_STATUSES
         and not any(m.get("status") in OPEN_STATUSES for m in epic_members(i["id"], items))),
        key=lambda i: i["id"])
    for e in stale_epics:
        attention.append(f"- **{ref(e)}** {e.get('title', '')} — no open children left; see `worklog readiness {e['id']}`.")
    if attention:
        lines += ["", "## Needs attention", ""] + attention

    which = VIZ_ALL if viz == "all" else \
        tuple(s.strip() for s in (viz or "").split(",") if s.strip() != "")
    if viz not in ("none", "", None) and which:
        import viz_mermaid
        vsec = viz_mermaid.render_viz(r, paths, which)
        if vsec:
            lines += ["", vsec]

    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.stdout.write(render())
