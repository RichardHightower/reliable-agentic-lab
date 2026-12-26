#!/usr/bin/env python3
"""checkpoint.py -- the public face of the checkpoint modules (#183).

The code lives in three modules:

    checkpoint_model    validate and build a record, and decide from it
    checkpoint_words    the record in plain English
    checkpoint_tracker  the tracker's Resume here block

Callers keep using `import checkpoint`. This module re-exports the public
names and holds no code of its own. Private helpers stay in their module:
import them from there, never through this facade.
"""
from checkpoint_model import (
    MARKER,
    PASSING,
    SECRET,
    TRACKER_FALLBACK,
    UNVERIFIED,
    Refused,
    bare_name,
    build,
    deps_ready,
    handoff_list,
    import_drift,
    is_full_revision,
    is_passing,
    is_sponsor,
    known_workers,
    latest,
    load_sponsors,
    load_workers,
    names_sponsor,
    next_is_permitted,
    parse_imports,
    session_check,
)
from checkpoint_words import (
    EMPTY,
    GATE_REFUSAL,
    SHORT_REV,
    baseline_source_words,
    blocker_words,
    evidence_words,
    factory_words,
    gate_permits_write,
    missing_words,
    override_words,
    preaction_words,
    prerequisite_words,
    session_check_words,
    show_words,
    verdict_words,
    words,
)
from checkpoint_tracker import (
    KEEP_THE_NOTE,
    RESUME_END,
    RESUME_START,
    SPONSOR_STANDS,
    adopt_next_action,
    adopt_resume_choice,
    block_hash,
    block_who_when,
    choice_report,
    next_line,
    not_sponsor_words,
    only_next_action,
    resume_block,
    resume_here,
    strip_resume,
)

__all__ = [
    "MARKER", "PASSING", "SECRET", "TRACKER_FALLBACK", "UNVERIFIED", "Refused",
    "bare_name", "build", "deps_ready", "handoff_list", "import_drift",
    "is_full_revision", "is_passing", "is_sponsor", "known_workers", "latest",
    "load_sponsors", "load_workers", "names_sponsor", "next_is_permitted",
    "parse_imports", "session_check",
    "EMPTY", "GATE_REFUSAL", "SHORT_REV", "baseline_source_words",
    "blocker_words", "evidence_words", "factory_words", "gate_permits_write",
    "missing_words", "override_words", "preaction_words", "prerequisite_words",
    "session_check_words", "show_words", "verdict_words", "words",
    "KEEP_THE_NOTE", "RESUME_END", "RESUME_START", "SPONSOR_STANDS",
    "adopt_next_action", "adopt_resume_choice", "block_hash", "block_who_when",
    "choice_report", "next_line", "not_sponsor_words", "only_next_action",
    "resume_block", "resume_here", "strip_resume",
]
