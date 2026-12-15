"""One independent review of the whole finished feature (12 November 2026).

Rich, 12 November 2026, on the head-to-head test of 9 November (docs/designs/
per-task-review-head-to-head-2026-11-09.md in ai-transition): "yes agreed please proceed". Feature
builds no longer have a model review each task. Each task's own tests and declared checks still run
and still send a turn back when they fail. When every task has completed, this review looks at the
finished feature once: it starts fresh, is given the whole request, the plan and the whole change,
and a throwaway copy of the code it may build and run with stub endpoints, and reports only concrete
faults, each with a file, a line and how to trigger it. The builder gets up to two repair rounds
through the same re-entry the failed-task retry uses (``FeatureOrchestrator._execute_wave`` with
``seed_feedback``). Then the whole-feature check runs on the repaired code, and the build finishes
as before. The review itself never fails a build: an error is recorded and the build goes on.

This is the code that was measured in the head-to-head (its arm 2), with its switches replaced:

- **The way back.** ``GUARDKIT_PER_TASK_REVIEW=1`` (or ``true``, ``yes``, ``on``) brings the
  per-task reviewer back and turns this review off.
- **The request** is found in the build's own history: the commit ``planning: feature plan
  <feature id> for <correlation id>`` names it, and the request is
  ``feature_spec_inputs/<correlation id>.md`` at HEAD. Without one, the feature file's name and
  description and its ``.feature`` files are used instead. The record says which.
- **The record** is kept in ``.guardkit/autobuild/<feature id>/end_review/`` under the repository
  the build runs from: ``end_review.json`` (written after every step, so a resumed build carries
  on from it with the same two-round budget), ``pre_commit.txt`` (the commit before the review),
  ``review-N-answer.txt`` and ``repair-N-feedback.txt``. When the last round could not run, the
  record's ``not_reviewed`` says why in plain words (23 November 2026). Each round records the
  commit its review copied (``reviewed_commit``); :func:`unreviewed` compares the last one with
  the commit the merge card offers and gives the card its sentence about every change no review
  read (5 December 2026). A round that ended with no answer, but whose findings
  file (``.review-scratch/findings.txt`` in its copy) holds fault lines, takes those as its faults;
  the round then says ``faults_from: findings file`` and why it stopped (24 November 2026).
- **The model-call pass** (12 December 2026, ai-transition docs/designs/end-review-model-call-
  pass-2026-12-12.md). After each round's review has answered, when the build's model is a local
  seat, a short session in its own copy of the same commit is given the request, the change and
  the whole-feature check's ``FACTORY_MODEL_URL`` and ``FACTORY_MODEL_NAME`` in its shell, makes
  each new or changed model call once to the real model, and reports refused calls only. Its
  faults join the round's; its answer is ``review-N-model-call-answer.txt`` and the round's
  ``model_call`` says what it was given (names only) and found. The review itself, its prompt
  and its shell are unchanged.
- **Files the builder may not change** (13 December 2026, after FEAT-52B0). A fault the review
  places in a file that existed at the feature's starting commit under a path the project declares
  read-only
  (``autobuild.player.protected_paths``) goes to the repair with one plain sentence saying so: put
  it right in other files if that can be done, else leave it and say so. A later round's fault on
  such a file that was already sent to a repair, with the file still unchanged, is not sent again:
  it is kept as still open, and when nothing else is left the loop ends without a repair, so the
  last change is the reviewed one. The record's ``not_done`` says, for the merge card, which such
  faults are still open and which were sent to a final repair that nothing reviewed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: The way back: set to one of :data:`_SWITCH_ON`, the per-task reviewer runs and this review does not.
PER_TASK_REVIEW_ENV = "GUARDKIT_PER_TASK_REVIEW"
_SWITCH_ON = frozenset({"1", "true", "yes", "on"})

#: The builder gets at most this many repair rounds, each after one review.
REPAIR_ROUNDS = 2
#: Attempts offset for the repair re-entries, past the failed-task retry's numbering.
REPAIR_ATTEMPT = 200
#: A review's tool work may take this long; its written answer gets a grace on top.
DEFAULT_REVIEW_SECONDS = 3600
ANSWER_GRACE_SECONDS = 300
#: The review may read, write scratch files and run commands, in its throwaway copy only.
REVIEW_TOOLS = ("Read", "Write", "Edit", "Bash", "Grep", "Glob")

#: 24 November 2026 (ai-transition docs/designs/end-review-time-2026-11-24.md, arm 2): the
#: review's scratch folder, at the top of its copy, where its file tools may write (they may not
#: write outside the copy, so the earlier ``/tmp`` advice was refused in nearly every review). Git
#: in the copy ignores it.
SCRATCH_FOLDER = ".review-scratch"
#: In the scratch folder: each fault the review has confirmed, appended as it finds it. Used as the
#: round's faults when the review ends with no answer.
FINDINGS_FILE = "findings.txt"
FAULTS_FROM_FINDINGS = "findings file"

#: 12 December 2026 (ai-transition docs/designs/end-review-first-visit-2026-12-12.md): the review's one sentence on
#: a screen. TypeScript watch (FEAT-75D2) merged with a decorative panel covering its ask button on a first visit.
#: Its review's round 1 found no browser and drove the screen in a test renderer with a dispatched click; round 2
#: opened it in a browser only before a profile existed, when the button is not shown; the builder's own browser
#: test dispatched the click on purpose. The next build's review (FEAT-19AC) pressed the same kind of button with a
#: real click and found the fault. The sentence names no tool: the review uses whatever the project's own screen
#: tests use, and a request that names no screen asks for nothing more.
FIRST_VISIT = (
    "Where the request names a screen and a control a person uses on it, open that screen as a new user first "
    "meets that control (a fresh start where the feature has never run, set up with only what must exist before "
    "the control is shown), with the same tool and set-up the project's own screen tests use, and use the control "
    "as a person would: a real click or key press that fails if anything covers or disables it, never a dispatched "
    "event or a direct call."
)

#: Where the request is, when Forge planned the feature.
REQUEST_FOLDER = "feature_spec_inputs"

#: 12 December 2026 (ai-transition docs/designs/end-review-model-call-pass-2026-12-12.md): the
#: model-call pass after each round's review may use its tools this long (the longest model-call
#: part of the twelve measured reviews, 13.3 minutes, plus the longest install, 3.0, plus reading
#: time not measured, with room); its answer gets the review's grace on top. A pass that is done
#: early answers early.
MODEL_CALL_SECONDS = 1500
#: The pass's answer when the change adds or changes no call to a model.
NO_MODEL_CALL = "NO MODEL CALL"


def said_no_model_call(answer: str) -> bool:
    """Whether the pass answered that the change adds or changes no call to a model.

    The pass is asked for the single line ``NO MODEL CALL``. On the first real build with the pass
    (13 December 2026) the model gave its evidence first and the line last, and a rule that looked
    only at the start of the answer recorded ``no_model_call: false`` for both rounds. The line
    counts wherever it stands, as a line of its own.
    """
    return any(line.strip().strip("`*").upper() == NO_MODEL_CALL for line in (answer or "").splitlines())

_FAULT_LINE = re.compile(r"^\W*FAULT\s+(\S+?):(\d+)\s*::\s*(.+?)\s*::\s*(.+?)\s*$", re.IGNORECASE)


def per_task_review_on(env: Optional[Dict[str, str]] = None) -> bool:
    """Has the per-task reviewer been brought back? Absent or unrecognised is no."""
    source = os.environ if env is None else env
    return str(source.get(PER_TASK_REVIEW_ENV, "")).strip().lower() in _SWITCH_ON


def enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """Does a feature build run the end review? Yes, unless the per-task reviewer is back."""
    return not per_task_review_on(env)


def record_dir(repo_root: Path, feature_id: str) -> Path:
    """The feature's end review record folder."""
    return Path(repo_root) / ".guardkit" / "autobuild" / feature_id / "end_review"


def parse_faults(answer: Optional[str]) -> List[Dict[str, Any]]:
    """The answer's concrete faults: file, line, what, how to trigger. Others are dropped."""
    seen: set = set()
    faults: List[Dict[str, Any]] = []
    for raw in (answer or "").splitlines():
        match = _FAULT_LINE.match(raw.strip())
        if not match:
            continue
        key = (match.group(1), match.group(2), match.group(3).lower())
        if key in seen:
            continue
        seen.add(key)
        faults.append({"file": match.group(1), "line": int(match.group(2)), "what": match.group(3), "trigger": match.group(4)})
    return faults


#: 13 December 2026: said after each fault the review placed in a file the builder may not change.
READ_ONLY_SENTENCE = (
    "This file is read-only for you: if the fault can be put right by changing other files, do that; "
    "if it can only be put right by changing this file, do not work round the guard; leave it and say "
    "so in your report."
)


def _path(name: Any) -> str:
    """A fault's file as a repository path (``./`` and doubled separators removed)."""
    text = str(name or "").strip()
    return posixpath.normpath(text) if text else ""


def repair_feedback(faults: List[Dict[str, Any]], read_only: Any = ()) -> str:
    """The builder's instructions for a repair round: every fault, as the review wrote it.

    A fault whose file is in ``read_only`` (files the builder may not change) carries
    :data:`READ_ONLY_SENTENCE`; with none, the text is what it always was.
    """
    read_only = set(read_only or ())
    lines = [
        "The finished feature was reviewed as a whole, and the review found these faults by reading "
        "and running it. Fix every one of them. Each entry gives the place and how to trigger the "
        "fault; make it stop happening and keep everything else working, then run the project's check.",
        "",
    ]
    lines.extend(
        f"- {f['file']}:{f['line']}: {f['what']} (how to trigger it: {f['trigger']})"
        + (f" {READ_ONLY_SENTENCE}" if _path(f.get("file")) in read_only else "")
        for f in faults
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Faults in files the builder may not change (13 December 2026)
# ---------------------------------------------------------------------------
#
# 13 December 2026: on FEAT-52B0 the review twice named a
# note in two saved files the project declares read-only; both repairs were told "Fix every one of
# them", the builder worked round the guard, the guard put the files back, and the build merged with
# a record saying it completed cleanly.

#: A round's faults that were not sent to its repair, each with the reason (record key).
HELD_BACK = "held_back"
#: A round's faults in files the builder may not change, as ``file:line`` (record key).
READ_ONLY_FAULTS = "read_only_faults"
#: Why a fault is held back.
ALREADY_SENT = (
    "an earlier repair was sent this fault's file, which the builder may not change, and the file "
    "is unchanged"
)
#: The card's sentences list at most this many faults, then say how many more.
NOT_DONE_SHOWN = 6


def _key(fault: Dict[str, Any]) -> str:
    return f"{_path(fault.get('file'))}:{fault.get('line')}"


def read_only_files(worktree: Path, base: Optional[str]) -> frozenset:
    """The files the builder may not change, read from the feature's starting commit; empty when
    nothing is declared or it cannot be read (logged). Never raises."""
    if not base:
        return frozenset()
    try:
        from guardkit.orchestrator.protected_paths import protected_files_at_commit

        return frozenset(protected_files_at_commit(Path(worktree), base))
    except Exception as exc:  # noqa: BLE001 - the repair text simply carries no sentence
        logger.warning("The read-only files at %s could not be read: %s", str(base)[:12], exc)
        return frozenset()


def _unchanged(worktree: Path, base: Optional[str], path: str, at: Optional[str] = None) -> bool:
    """Whether ``path`` is at commit ``at`` (HEAD when not given) exactly as it was at ``base``
    (``False`` when git cannot say)."""
    if not base:
        return False
    now = _git(worktree, "rev-parse", "--verify", "--quiet", f"{at or 'HEAD'}:{path}")
    then = _git(worktree, "rev-parse", "--verify", "--quiet", f"{base}:{path}")
    return now is not None and then is not None and now.strip() == then.strip()


def split_for_repair(rounds: List[Dict[str, Any]], entry: Dict[str, Any], read_only: Any, worktree: Path,
                     base: Optional[str]) -> List[Dict[str, Any]]:
    """The faults of ``entry`` (one of ``rounds``) to send to its repair, recording the rest.

    A fault on a read-only file is held back when an earlier round sent a fault on that file to a
    repair and the file is still as it was at ``base`` in the commit this round reviewed (HEAD
    when the round does not say). Records ``READ_ONLY_FAULTS`` and
    ``HELD_BACK`` on ``entry`` when either has anything in it.
    """
    read_only = set(read_only or ())
    faults = entry.get("faults") or []
    sent_before: set = set()
    for earlier in rounds:
        if earlier is entry:
            break
        if "repair" not in earlier:
            continue
        held = {_key(f) for f in earlier.get(HELD_BACK) or []}
        sent_before.update(_path(f.get("file")) for f in earlier.get("faults") or []
                           if _path(f.get("file")) in read_only and _key(f) not in held)
    marked = [_key(f) for f in faults if _path(f.get("file")) in read_only]
    held_back, send = [], []
    for fault in faults:
        name = _path(fault.get("file"))
        if name in sent_before and _unchanged(worktree, base, name, entry.get("reviewed_commit")):
            held_back.append({**fault, "reason": ALREADY_SENT})
        else:
            send.append(fault)
    # Written only when there is something to say, so a project with no read-only files keeps the
    # record it always had.
    for name, value in ((READ_ONLY_FAULTS, marked), (HELD_BACK, held_back)):
        if value:
            entry[name] = value
        else:
            entry.pop(name, None)
    return send


def _short(text: Any, most: int = 120) -> str:
    """``text`` on one line, cut at the last whole word within ``most`` characters, then "..."."""
    text = " ".join(str(text or "").split())
    if len(text) <= most:
        return text
    cut = text[:most + 1].rsplit(" ", 1)[0] if " " in text[:most + 1] else text[:most]
    return cut.rstrip() + "..."


def _listed(faults: List[Dict[str, Any]]) -> str:
    shown = [f"{_key(f)} ({_short(f.get('what'))})" for f in faults[:NOT_DONE_SHOWN]]
    more = len(faults) - len(shown)
    return "; ".join(shown) + (f"; and {more} more" if more > 0 else "")


def not_done(record: Optional[Dict[str, Any]], worktree: Path, base: Optional[str]) -> Optional[Dict[str, Any]]:
    """What the merge card must say about faults in files the builder may not change, or ``None``.

    ``open``: the last reviewed round's faults held back (sent to an earlier repair, file unchanged,
    named again). ``sent_unreviewed``: when no review read the last repair (the round limit, or the
    review after it could not run), the faults on read-only files sent to it whose files are still
    unchanged; nothing is claimed about them either way. A repair's ``succeeded`` (its task's own checks passed) is never read
    as "fixed".
    """
    if not isinstance(record, dict):
        return None
    rounds = [r for r in record.get("rounds") or [] if isinstance(r, dict)]
    if not rounds:
        return None
    reviewed = [i for i, entry in enumerate(rounds) if entry.get("reviewed")]
    still_open = list(rounds[reviewed[-1]].get(HELD_BACK) or []) if reviewed else []
    repaired = [i for i, entry in enumerate(rounds) if "repair" in entry]
    unreviewed_sent: List[Dict[str, Any]] = []
    if repaired and not any(i > repaired[-1] for i in reviewed):
        last = rounds[repaired[-1]]
        marked = set(last.get(READ_ONLY_FAULTS) or [])
        held = {_key(f) for f in last.get(HELD_BACK) or []}
        unreviewed_sent = [f for f in last.get("faults") or []
                           if _key(f) in marked and _key(f) not in held
                           and _unchanged(Path(worktree), base, _path(f.get("file")),
                                          (last.get("repair") or {}).get("after_commit"))]
    said: List[str] = []
    if still_open:
        said.append(
            f"Not done: the end review placed {_plural(len(still_open), 'fault')} in files the project "
            "declares read-only for the builder, and they are still open: a repair was sent them, the "
            f"files were not changed, and the next review named them again: {_listed(still_open)}."
        )
    if unreviewed_sent:
        said.append(
            f"Not checked: the last repair was sent {_plural(len(unreviewed_sent), 'fault')} the end "
            "review placed in files the project declares read-only for the builder; the files named "
            f"were not changed, and no review read the result: {_listed(unreviewed_sent)}."
        )
    if not said:
        return None
    return {"open": still_open, "sent_unreviewed": unreviewed_sent, "sentence": " ".join(said)}


def not_done_in(folder: Path, feature_id: Optional[str] = None,
                env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """The ``not_done`` of the end review record in ``folder``, or ``None``. Never raises.

    With the end review switched off (``GUARDKIT_PER_TASK_REVIEW``) it says nothing, as
    :func:`unreviewed_from_records` does, so a record an earlier build left is not read as this
    build's. A ``feature_id`` that is given must match the record's.
    """
    if not enabled(env):
        return None
    try:
        record = _read_record(Path(folder) / "end_review.json")
    except (OSError, ValueError) as exc:
        logger.warning("The end review record could not be read for its not-done sentence: %s", exc)
        return None
    if not isinstance(record, dict) or (feature_id is not None and record.get("feature") not in (None, feature_id)):
        return None
    found = record.get("not_done")
    return found if isinstance(found, dict) and isinstance(found.get("sentence"), str) \
        and found["sentence"].strip() else None


def not_done_from_records(repo_root: Path, feature_id: str,
                          env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """The end review record's ``not_done`` for the merge card, or ``None``. Never raises."""
    return not_done_in(record_dir(Path(repo_root), feature_id), feature_id, env)


# ---------------------------------------------------------------------------
# What the builders reported
# ---------------------------------------------------------------------------

#: 12 December 2026 (ai-transition docs/designs/builder-concerns-kept-2026-12-12.md): the concerns every builder of
#: the feature wrote in its report, shown to the review after the change. TypeScript watch (FEAT-75D2) merged with
#: its ask button covered: the builder of its browser test met the covered button, pressed it with a dispatched
#: event, and reported the cover as a concern that no reviewer was shown. One sentence only: extra sentences in
#: this prompt brought false faults as well as true ones (end-review-misses-2026-11-27.md).
BUILDER_CONCERNS_LEAD = (
    "The builders wrote these concerns about things they saw and did not fix: they are leads to check for yourself "
    "in the code as it is now, not findings to repeat and not reasons to pass over a fault."
)
#: Each concern is cut to this many characters.
CONCERN_CHARS = 600
#: Kept free for the closing line that counts what was left out.
_CLOSING_CHARS = 60
#: The whole section, headings and lead included, is at most this many characters; the room for concerns is shared
#: equally between the tasks that have any (30 tasks: about 150 each), so a late task is never crowded out by an
#: early one.
BUILDER_CONCERNS_CHARS = 6_000
_REPORT_NAME = re.compile(r"^player_turn_(\d+)\.json$")
_ROUND_NAME = re.compile(r"^round-(\d+)$")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def _concern_text(item: Any) -> str:
    if isinstance(item, str):
        return " ".join(item.split())
    return json.dumps(item, ensure_ascii=False)


def _task_concerns(task_dir: Path) -> List[str]:
    """One task's concerns from all its kept reports, oldest round first, each once."""
    folders = sorted(
        (p for p in task_dir.iterdir() if p.is_dir() and _ROUND_NAME.match(p.name)),
        key=lambda p: int(_ROUND_NAME.match(p.name).group(1)),
    ) + [task_dir]
    seen: List[str] = []
    for folder in folders:
        reports = sorted(
            (p for p in folder.iterdir() if p.is_file() and _REPORT_NAME.match(p.name)),
            key=lambda p: int(_REPORT_NAME.match(p.name).group(1)),
        )
        for report in reports:
            try:
                concerns = json.loads(report.read_text(encoding="utf-8")).get("concerns")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(concerns, str):
                concerns = [concerns]
            for item in concerns if isinstance(concerns, list) else []:
                text = _concern_text(item) if item not in (None, "", [], {}) else ""
                if text and text not in seen:
                    seen.append(text)
    return seen


def builder_concerns_section(feature: Any, worktree: Path) -> str:
    """The section of the review's prompt with every builder's concerns, or "" when there are none.

    Read from each task's reports in the feature's worktree (``.guardkit/autobuild/<task>/``, an
    earlier round's in ``round-<N>/``), so a repair builder's concerns count as well. Bounded by
    ``CONCERN_CHARS`` and ``BUILDER_CONCERNS_CHARS``; what does not fit is counted in a closing line.
    Never raises: a section that cannot be made is left out.
    """
    try:
        found = []
        for task in getattr(feature, "tasks", None) or []:
            task_dir = worktree / ".guardkit" / "autobuild" / str(task.id)
            concerns = _task_concerns(task_dir) if task_dir.is_dir() else []
            if concerns:
                found.append((task, concerns))
        if not found:
            return ""
        # The whole section, headings and lead included, stays within BUILDER_CONCERNS_CHARS: the
        # room left after them is shared equally, and a task that would not fit (only with very many
        # tasks) is counted in the closing line instead.
        head = ["", "## What the builders reported", "", BUILDER_CONCERNS_LEAD]
        titles = [f"{task.id} ({getattr(task, 'name', '')}):" for task, _ in found]
        fixed = len("\n".join(head)) + sum(len(title) + 2 for title in titles) + _CLOSING_CHARS
        share = max(BUILDER_CONCERNS_CHARS - fixed, 0) // len(found)
        lines = list(head)
        left_out = 0
        for number, ((task, concerns), title) in enumerate(zip(found, titles)):
            block = ["", title]
            room = share
            skipped = 0
            for index, text in enumerate(concerns):
                if index and room < 80:  # each task shows its first concern, cut to its share
                    skipped = len(concerns) - index
                    break
                shown = _cut(text, max(min(CONCERN_CHARS, room - 3), 40))
                block.append(f"- {shown}")
                room -= len(shown) + 3
            if len("\n".join(lines + block)) + _CLOSING_CHARS > BUILDER_CONCERNS_CHARS:
                left_out += sum(len(rest) for _, rest in found[number:])  # this task's are all in here
                break
            left_out += skipped
            lines.extend(block)
        if left_out:
            lines.extend(["", f"({left_out} more concern(s) left out for length.)"])
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001 - the review runs without the section
        logger.warning("The builders' concerns could not be read for the end review: %s", exc)
        return ""


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


def _plain_reason(error: str) -> str:
    """Why a review could not run, in words for the merge card."""
    if "Error code: 400" in error or "status_code=400" in error:
        return "the model server refused one of its calls"
    if error.startswith(("SDKTimeoutError", "TimeoutError", "CancelledError")) or "timed out" in error.lower():
        return "it ran out of time"
    return "it stopped with an error (the build's end review record has the details)"


def not_reviewed(record: Dict[str, Any]) -> Optional[str]:
    """The plain reason the code that will merge was not reviewed, or ``None`` when it was.

    23 November 2026 (ai-transition docs/designs/end-review-refused-call-2026-11-23.md): two
    reviews refused by the model server left records saying only "finished", and the merge
    card said nothing. The status stays as it was (a resumed build still does not review
    again).

    5 December 2026: this reason stays in the end review's own record. The merge card's words
    about what no review read come from :func:`unreviewed`, which also covers the end review's
    last repair (the 24 November sentence) and the repairs after the project's checks.
    """
    rounds = record.get("rounds") or []
    error = record.get("error") if record.get("status") == "stopped by an error" else None
    last = rounds[-1] if rounds else None
    if last is not None and last.get("error") and not last.get("reviewed"):
        error = last["error"]
    if not error:
        return None
    answered = any(r.get("reviewed") for r in rounds)
    head = ("the repaired code was not reviewed again" if answered
            else "the finished feature was not reviewed as a whole")
    return f"{head}, because {_plain_reason(str(error))}"


def _git(worktree: Path, *args: str) -> Optional[str]:
    """``git`` in ``worktree``, through ``project_git``; its output, or ``None`` when it failed."""
    from guardkit.lib.project_git import run_git

    try:
        done = run_git(["-C", str(worktree), *args])
    except (OSError, ValueError):
        return None
    return done.stdout if done.returncode == 0 else None


# ---------------------------------------------------------------------------
# What no review read, for the merge card (5 December 2026)
# ---------------------------------------------------------------------------
#
# ai-transition docs/designs/merge-card-late-fixes-2026-12-05.md: in 25 of the 65 builds merged
# from endings rows 64 to 142, commits reached the merged code after the last review that read
# them: the end review's last repair, and repairs after the root check or the whole-feature
# check failed. The card said nothing in 7 of them and too little in 5. One rule, from the
# records and git alone, now gives both the list of those changes and the card's sentence.

#: The card's sentence lists at most this many file names, then says how many more.
UNREVIEWED_FILES_SHOWN = 12

#: The kind of each step that can change the code after a review, as the list names it.
END_REVIEW_REPAIR = "end review repair"
ROOT_CHECK_REPAIR = "root check repair"
FEATURE_CHECK_REPAIR = "whole-feature check repair"

#: The card's words for the two final checks (Forge's card already calls the second "the
#: project's check of the finished feature"; GuardKit's own rule calls the first "the project's
#: full check").
FULL_CHECK = "the project's full check"
FEATURE_CHECK = "the project's check of the finished feature"

#: What the card says when the rule cannot work the list out; the log has the reason.
COULD_NOT_WORK_OUT = "Not reviewed: the factory could not work out what changed after the last review."

_ORDINALS = ("first", "second", "third", "fourth", "fifth")


def _why(error: Any) -> str:
    """What happened to a review that could not run, after "the end review" or "it"."""
    reason = _plain_reason(str(error))
    return reason[3:] if reason.startswith("it ") else f"could not run, because {reason}"


def _ordinal(number: int) -> str:
    return _ORDINALS[number - 1] if 0 < number <= len(_ORDINALS) else f"number {number}"


def _reviewed_commits(record: Dict[str, Any]) -> List[Optional[str]]:
    """The commit each round's review copied, by round.

    The recorded ``reviewed_commit``; records written before 5 December 2026 do not have it,
    and there round 1 copied the commit before the review and each later round the commit
    after the previous round's repair.
    """
    rounds = record.get("rounds") or []
    seen: List[Optional[str]] = []
    for i, entry in enumerate(rounds):
        commit = entry.get("reviewed_commit")
        if not commit:
            earlier = (rounds[i - 1].get("repair") or {}) if i else {}
            commit = earlier.get("after_commit") if i else record.get("pre_commit")
        seen.append(commit or None)
    return seen


def _end_review_steps(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Each end review repair, with the commit before it and after it."""
    rounds = record.get("rounds") or []
    seen = _reviewed_commits(record)
    steps: List[Dict[str, Any]] = []
    for i, entry in enumerate(rounds):
        repair = entry.get("repair")
        if not isinstance(repair, dict) or not repair.get("after_commit"):
            continue
        following = rounds[i + 1] if i + 1 < len(rounds) else None
        last = following is None and record.get("status") == "finished"
        words = f"the repair after the end review's {_ordinal(i + 1)}{' and last' if last else ''} round"
        if following is not None and following.get("error") and not following.get("reviewed"):
            words += f" (the review after it {_why(following['error'])})"
        elif entry.get("answered") is False:
            # 24 November 2026: a review stopped before it answered keeps the faults it wrote down.
            words += " (that review was stopped before it finished, and the faults it had written down were repaired)"
        steps.append({"kind": END_REVIEW_REPAIR, "step": words, "before": seen[i],
                      "after": repair["after_commit"]})
    return steps


def _check_steps(root_runs: List[Dict[str, Any]], feature_attempts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each repair after the root check or the whole-feature check, with its commits.

    The commit after a repair is the one the next check run, of either kind, ran on
    (``candidate_sha``): after every repair the root check runs next, so that run always exists
    before a card is offered, and the check records need no field of their own for it.
    """
    runs: List[Tuple[str, Dict[str, Any]]] = [("root", r) for r in root_runs if isinstance(r, dict)]
    runs += [("feature", a) for a in feature_attempts if isinstance(a, dict)]
    runs.sort(key=lambda item: str(item[1].get("ran_at") or ""))
    steps: List[Dict[str, Any]] = []
    for i, (kind, run) in enumerate(runs):
        following = runs[i + 1][1].get("candidate_sha") if i + 1 < len(runs) else None
        if kind == "root":
            repair = run.get("repair")
            if not isinstance(repair, dict):
                continue
            what = "failed" if run.get("status") == "failed" else "could not run"
            steps.append({"kind": ROOT_CHECK_REPAIR, "step": f"a repair after {FULL_CHECK} {what}",
                          "before": run.get("candidate_sha"), "after": following})
        elif not run.get("passed") and run.get("outcome") != "could_not_run":
            after = following
            if after:
                steps.append({"kind": FEATURE_CHECK_REPAIR, "step": f"a repair after {FEATURE_CHECK} failed",
                              "before": run.get("candidate_sha"), "after": after})
    return steps


def _commits(git_root: Path, start: Optional[str], end: str) -> Optional[List[str]]:
    """The commits in ``start..end``, oldest first (all of ``end``'s history when ``start`` is
    ``None``), or ``None`` when git cannot say."""
    out = _git(git_root, "rev-list", "--reverse", f"{start}..{end}" if start else end)
    return None if out is None else out.split()


def _checks_words(root_runs: List[Dict[str, Any]], feature_attempts: List[Dict[str, Any]], offered: str,
                  feature_declared: bool, then: bool = True) -> Tuple[List[str], List[str]]:
    """Which of the project's two final checks passed on ``offered`` (its last run is there and
    passed), and the card's short sentences about both. A check that could not run is said to
    have not run, never to have failed: a whole-feature check that could not run leaves the
    build's result alone, so a card can follow it. ``then``: both passing reads "then passed"
    (after the changes the sentence has just named), else "passed on the result"."""
    def state(runs: List[Dict[str, Any]]) -> str:
        runs = [r for r in runs if isinstance(r, dict)]
        if not runs or runs[-1].get("candidate_sha") != offered:
            return "did not run"
        last = runs[-1]
        if last.get("passed") is True or last.get("status") == "passed":
            return "passed"
        # The whole-feature attempt's outcome, or the root check's status for the same case.
        if last.get("outcome") == "could_not_run" or last.get("status") == "unverified":
            return "could not run"
        return "did not pass"

    full, feature = state(root_runs), state(feature_attempts) if feature_declared else "not declared"
    passed = [name for name, said in ((FULL_CHECK, full), (FEATURE_CHECK, feature)) if said == "passed"]
    if full == feature == "passed":
        return passed, [f"{FULL_CHECK[:1].upper()}{FULL_CHECK[1:]} and its check of the finished feature "
                        f"{'then passed' if then else 'passed on the result'}"]
    if full == feature == "did not run":
        return passed, [f"Neither {FULL_CHECK} nor its check of the finished feature ran on it"]
    words = [f"{FULL_CHECK[:1].upper()}{FULL_CHECK[1:]} {full} on the result"]
    words.append("This project declares no check of the finished feature" if feature == "not declared"
                 else f"{FEATURE_CHECK[:1].upper()}{FEATURE_CHECK[1:]} {feature} on the result")
    return passed, words


def _count_word(count: int) -> str:
    return ("One", "Two", "Three", "Four", "Five")[count - 1] if 0 < count <= 5 else str(count)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _joined(parts: List[str]) -> str:
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])}, and {parts[-1]}"


def _repairs_words(steps: List[Dict[str, Any]], unexplained: List[str], commits: List[str], some: bool) -> List[str]:
    """The card's sentences naming the repairs inside the range, and the commits no record explains."""
    counted: Dict[str, int] = {}
    for step in steps:
        counted[step["step"]] = counted.get(step["step"], 0) + 1
    named = [words if n == 1 or not words.startswith("a repair ") else f"{n} repairs {words[len('a repair '):]}"
             for words, n in counted.items()]
    said: List[str] = []
    if steps:
        count = "One repair" if len(steps) == 1 else f"{_count_word(len(steps))} repairs"
        said.append(f"{count} made {'some of ' if some else ''}the changes: {_joined(named)}.")
    if unexplained:
        said.append(f"No build record explains {len(unexplained)} of the {len(commits)} commits."
                    if len(unexplained) < len(commits) else "No build record explains these commits.")
    return said


def _could_not(reason: str) -> Dict[str, Any]:
    logger.warning("What no review read could not be worked out: %s", reason)
    return {"reviewed": None, "error": reason, "sentence": COULD_NOT_WORK_OUT}


def unreviewed(record: Optional[Dict[str, Any]], root_runs: List[Dict[str, Any]],
               feature_attempts: List[Dict[str, Any]], offered: Optional[str], git_root: Path,
               base: Optional[str] = None, feature_declared: bool = True) -> Optional[Dict[str, Any]]:
    """Every change in the commit the card offers that no review read, and the card's sentence.

    ``record`` is the end review's record, ``root_runs`` the root check's runs, and
    ``feature_attempts`` the whole-feature check's attempts, as their records hold them;
    ``offered`` is the commit the card offers (the finished head, or the approved part's head);
    ``git_root`` a repository holding that history; ``base`` the feature's starting commit;
    ``feature_declared`` False when the project declares no whole-feature check.

    From the commit the last reviewed round copied (a round whose review stopped before it
    answered still counts, as its faults were kept) to ``offered``, git gives the commits and
    files. Each recorded repair whose commit after it lies in that range names its step; a
    commit no step covers is counted as one no build record explains. When no round was
    reviewed (the approved part of an unfinished feature, or an end review that could not run),
    the range starts at ``base``. The sentence is made from that list alone, so the card cannot
    say what the records do not show. ``None`` when every change was reviewed or there is no
    end review record; when git cannot answer, the sentence says the factory could not work it
    out.
    """
    if not isinstance(record, dict) or not offered:
        return None
    rounds = record.get("rounds") or []
    seen = _reviewed_commits(record)
    answered = [i for i, entry in enumerate(rounds) if entry.get("reviewed")]
    start = seen[answered[-1]] if answered else base
    if not start:
        return _could_not("the commit the last review read is not recorded" if answered
                          else "the feature's starting commit is not known")
    commits = _commits(git_root, start, offered)
    if commits is None:
        return _could_not(f"git could not list the commits from {start[:12]} to {offered[:12]}")
    if answered and not commits:
        return None
    listed = _git(git_root, "diff", "--name-only", f"{start}...{offered}")
    if listed is None:
        return _could_not(f"git could not list the files changed from {start[:12]} to {offered[:12]}")
    files = [line for line in listed.splitlines() if line.strip()]

    in_range = set(commits)
    steps: List[Dict[str, Any]] = []
    covered: set = set()
    for step in _end_review_steps(record) + _check_steps(root_runs, feature_attempts):
        if step["after"] not in in_range:
            continue
        own = _commits(git_root, step["before"], step["after"]) if step["before"] else None
        step = {**step, "commits": [c for c in (own or [step["after"]]) if c in in_range]}
        covered.update(step["commits"])
        steps.append(step)
    unexplained = [c for c in commits if c not in covered]
    passed, checks = _checks_words(root_runs, feature_attempts, offered, feature_declared, then=bool(answered))
    span = f"{start[:8]} to {offered[:8]}"

    if answered:
        shown = files[:UNREVIEWED_FILES_SHOWN]
        names = ", ".join(shown) + (f", and {len(files) - len(shown)} more" if len(files) > len(shown) else "")
        if len(checks) == 1 and passed:
            checked = [f"{checks[0]}, but no review has read the changes."]
        else:
            checked = [f"{c}." for c in checks] + ["No review has read the changes."]
        said = [f"Not reviewed: {_plural(len(files), 'file')} changed after the end review last read this feature."]
        said += _repairs_words(steps, unexplained, commits, some=False)
        said += checked
        said += [f"The files: {names}.", f"Commits {span}."]
    else:
        status = str(record.get("status") or "")
        error = record.get("error") if status == "stopped by an error" else None
        if rounds and rounds[0].get("error"):
            error = rounds[0]["error"]
        changes = [f"It changes {_plural(len(files), 'file')} in {_plural(len(commits), 'commit')} ({span})."]
        changes += _repairs_words(steps, [], commits, some=True)
        checked = [f"{c}." for c in checks]
        # The note's fixed words: the approved part says what did not run on it before what it
        # changes; a finished feature says what it changes, then what its checks did.
        if status.startswith("skipped"):
            said = ["Not reviewed: no review has read this code.",
                    "The end review reads a feature only when every task has finished, and here a task failed."]
            said += checked + changes
        else:
            if error:
                reason = _plain_reason(str(error))
                reason = f"the end review {reason[3:]}" if reason.startswith("it ") else reason
                said = [f"Not reviewed: no review has read this feature, because {reason}."]
            else:
                said = ["Not reviewed: no review has read this feature.", "The end review ran no review round."]
            said += changes + checked
    return {
        "reviewed": bool(answered), "from": start, "to": offered, "commits": commits,
        "files": files, "steps": steps, "unexplained_commits": unexplained,
        "checks_passed": passed, "sentence": " ".join(said),
    }


def _read_record(path: Path) -> Optional[Dict[str, Any]]:
    """A record file as a dictionary; ``None`` when it is not there; raises ``ValueError`` when
    it is there but cannot be read."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path.name} could not be read ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a record")
    return data


def unreviewed_from_records(repo_root: Path, worktree_path: Path, feature_id: str,
                            offered: Optional[str], git_root: Optional[Path] = None,
                            env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """:func:`unreviewed` from the build's own record files. Never raises.

    The end review's record under ``repo_root``; the root check's and the whole-feature check's
    records, and the feature's starting commit, under ``worktree_path``; git in ``git_root``
    (the worktree when not given). A record written for another feature is not used. With the
    end review switched off (``GUARDKIT_PER_TASK_REVIEW``) it says nothing: the per-task
    reviewer reads every turn, repair turns included. A record that is there but cannot be read
    gives the sentence that the factory could not work it out.
    """
    if not enabled(env):
        return None
    try:
        from guardkit.orchestrator.seam_checks import resolve_feature_base

        record = _read_record(record_dir(Path(repo_root), feature_id) / "end_review.json")
        if record is not None and record.get("feature") not in (None, feature_id):
            record = None
        private = Path(worktree_path) / ".guardkit" / "autobuild-private"
        root = _read_record(private / "root_check.json") or {}
        feature = _read_record(private / "feature_check.json") or {}
        root_runs = root.get("runs") if root.get("feature_id") in (None, feature_id) else None
        mine = feature.get("feature") in (None, feature_id)
        attempts = feature.get("attempts") if mine else None
        base = resolve_feature_base(Path(worktree_path), feature_id)
        return unreviewed(record, list(root_runs or []), list(attempts or []), offered,
                          Path(git_root or worktree_path), base,
                          feature_declared=not (mine and feature.get("status") == "not_declared"))
    except Exception as exc:  # noqa: BLE001 - the card's sentence never fails a build
        return _could_not(f"{type(exc).__name__}: {exc}")


def _request_from_history(worktree: Path, feature_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The request Forge's planning committed for this feature, or ``None``."""
    log = _git(worktree, "log", "--format=%H%x00%s", "HEAD")
    if not log:
        return None
    subject = re.compile(rf"^planning: feature plan {re.escape(feature_id)} for ([^\s()]+)")
    for line in log.splitlines():
        commit, _, title = line.partition("\x00")
        match = subject.match(title)
        if not match:
            continue
        correlation_id = match.group(1)
        path = f"{REQUEST_FOLDER}/{correlation_id}.md"
        text = _git(worktree, "show", f"HEAD:{path}")
        if text and text.strip():
            return text, {"source": "planning commit", "commit": commit, "correlation_id": correlation_id,
                          "path": path}
        # The newest planning commit names the request; an older one is an earlier plan.
        logger.info("The planning commit %s names %s, which is not in the code at HEAD.", commit[:12], path)
        return None
    return None


def _request_from_feature(feature: Any, worktree: Path) -> Tuple[str, Dict[str, Any]]:
    """The feature file's name and description and its ``.feature`` files, as the request."""
    name = str(getattr(feature, "name", "") or "").strip()
    description = str(getattr(feature, "description", "") or "").strip()
    parts = [f"# {name or getattr(feature, 'id', '')}", ""]
    if description:
        parts += [description, ""]
    read: List[str] = []
    missing: List[str] = []
    for spec in getattr(feature, "feature_files", None) or []:
        try:
            text = (Path(worktree) / str(spec)).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            missing.append(str(spec))
            continue
        read.append(str(spec))
        parts += [f"## The feature's specification ({spec})", "", text.strip(), ""]
    source: Dict[str, Any] = {"source": "feature file", "feature_files": read}
    if missing:
        source["feature_files_missing"] = missing
    return "\n".join(parts).strip() + "\n", source


def find_request(feature: Any, worktree: Path) -> Tuple[str, Dict[str, Any]]:
    """The whole request and where it came from. Never raises."""
    try:
        found = _request_from_history(Path(worktree), str(getattr(feature, "id", "")))
    except Exception as exc:  # noqa: BLE001 - the fallback still gives a request
        logger.warning("The request could not be looked up in the build's history: %s", exc)
        found = None
    if found is not None:
        return found
    return _request_from_feature(feature, Path(worktree))


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------


def _plan_section(feature: Any) -> str:
    lines = ["## The plan", "",
             "The plan documents are in this checkout under `.guardkit/features/` and the task files listed below. Read them.", ""]
    guide = getattr(feature, "file_path", None)
    if guide:
        lines.append(f"Feature file: {guide}")
    for task in getattr(feature, "tasks", None) or []:
        lines.append(f"- {task.id}: {task.name} ({getattr(task, 'file_path', '')})")
    return "\n".join(lines)


def build_prompt(feature: Any, request: str, change_section: str, round_number: int) -> str:
    """The end review's prompt. It says everything the review needs; it is not the last look."""
    again = (
        "\nAn earlier review found faults and the builder has made repairs since. Check the repairs "
        "as well, and report whatever is still wrong in the finished code as it is now.\n"
        if round_number > 1
        else ""
    )
    return f"""You are the independent reviewer of one finished software feature, built by another agent. \
You did not build it and you start fresh. Your job is to find out whether the feature really does what \
was asked. You have a shell and full file access in a throwaway copy of the finished code at the current \
folder; nothing you change here is kept, and nobody reads your scratch work.
{again}
## The whole request

{request.strip()}

{_plan_section(feature)}

{change_section}

## What to do

Build the feature in this copy and run it. Use the project's own commands: `.guardkit/config.yaml` \
declares its check (`toolchain.test`, `toolchain.parts`, and any `install`). Run the feature's main \
behaviour for real, through its actual entry point or client, not only through its tests. Where the \
feature needs a model or another service, start a small stub endpoint on 127.0.0.1 yourself, or use a \
closed local port for a failing dependency; never call a real model, a hosted endpoint or any address \
outside this machine, except to install the project's declared dependencies.

Write your stubs and scratch scripts in the folder `{SCRATCH_FOLDER}/` at the top of this copy. Your \
file tools can write there and nowhere outside this copy; git here ignores that folder, and nothing in \
it is part of the feature, so never report a fault in it. Your shell stops anything a command leaves \
running (a server, a stub, a watcher, a background install or test run) as soon as that command \
returns. So start a stub and the call that uses it in the same command, for example \
`<start the stub> & sleep 1; <run the call against it>; kill $!`, and do not start anything in the \
background to use in a later command.

{FIRST_VISIT}

Use the time you have to check the feature thoroughly. In the last ten minutes before your \
tool use stops, each tool result ends with the minutes left. After that you write your answer and can \
run nothing more, and a command still running at that point is stopped.

As soon as you confirm a fault, append its line, in exactly the form given under "What to report" \
below, to the file `{SCRATCH_FOLDER}/{FINDINGS_FILE}` (one line per fault). If your review is stopped \
before you answer, the lines in that file are taken as your faults. Your final answer must still list \
every fault.

Ask three questions, in this order, and answer each by running things where you can:

1. For each thing the request says should happen, does it really happen on the real path?
2. What happens when an input is bad or a dependency fails (a closed port, a name that does not \
resolve, a timeout, an error status)? Compare what happens with what the request says should happen.
3. Does anything fall between the tasks, such as a part another part needs that nothing actually wires up?

## What to report

Only concrete faults: things that are actually wrong in the code as it is now, that you saw happen, or \
that you found by following the code to a specific line. Do not report style, naming, missing tests by \
themselves, wording, or anything the request does not ask for.

Your final answer is plain text: either the single line `NO FAULTS`, or one line per fault in exactly \
this form, with the path relative to the checkout:

FAULT path/to/file.ext:LINE :: what goes wrong :: how to trigger it

Name the line where the fault is. A fault with no file and line, or no way to trigger it, is not a \
finding: do not write it. Do not write any other lines after the list.
"""


def build_model_call_prompt(request: str, change_section: str) -> str:
    """The model-call pass's prompt (12 December 2026): the request, the change, and one job.

    ai-transition docs/designs/end-review-model-call-pass-2026-12-12.md. FEAT-1E7B merged with a
    model call the model server refuses ("System message must be at the beginning"); a review that
    may only use a stub model cannot see that. The pass is told, in the words that found it in 3
    of 3 replay runs, to make each new or changed model call once to the real model, and to
    report nothing else. Its shell has ``FACTORY_MODEL_URL`` and ``FACTORY_MODEL_NAME``. The main
    review's prompt (:func:`build_prompt`) is not changed by any of this.
    """
    minutes = MODEL_CALL_SECONDS // 60
    return f"""You check one thing in a finished software feature that another agent built: whether each \
call to a model that this change adds or changes is accepted by the real model server. You have a shell and \
full file access in a throwaway copy of the finished code at the current folder; nothing you change here is \
kept. A separate review checks everything else, so report nothing else.

## The whole request

{request.strip()}

{change_section}

## What to do

First read the change above. If it adds or changes no call to a model, answer the single line \
`{NO_MODEL_CALL}` and stop.

Where this change adds or changes a call to the model, make that call once, through the product's own code, \
to `$FACTORY_MODEL_URL` as model `$FACTORY_MODEL_NAME` (both are set in your shell) with the smallest real \
input, and if the server refuses it or answers with an error, report a fault quoting the server's own words \
(from the error the call raises, where the product's own message hides them); do not judge what the model \
answers, and make no other call to it. Never call a hosted endpoint or any address outside this machine other \
than `$FACTORY_MODEL_URL`, except to install the project's declared dependencies: `.guardkit/config.yaml` \
declares the project's own commands (`toolchain.test`, `toolchain.parts`, and any `install`).

Write your scratch scripts in the folder `{SCRATCH_FOLDER}/` at the top of this copy; git here ignores it. \
Your shell stops anything a command leaves running as soon as that command returns, so start whatever the \
call needs and the call itself in the same command.

You have {minutes} minutes of tool use. In the last ten, each tool result ends with the minutes left; after \
that you write your answer and can run nothing more. As soon as you see a call refused, append its fault \
line, in the form below, to the file `{SCRATCH_FOLDER}/{FINDINGS_FILE}`; if you are stopped before you \
answer, the lines in that file are taken as your answer.

## What to report

Only a call to the model that the server refused or answered with an error, as you saw it happen. Your final \
answer is plain text: the single line `{NO_MODEL_CALL}` when the change adds or changes none, the single line \
`NO FAULTS` when every such call was accepted, or one line per refused call in exactly this form, with the \
path relative to the checkout and the line where the call is made:

FAULT path/to/file.ext:LINE :: what goes wrong, with the server's own words :: how to trigger it

Do not write any other lines after the list.
"""


# ---------------------------------------------------------------------------
# One review, and the rounds
# ---------------------------------------------------------------------------


def _head(worktree: Path) -> str:
    from guardkit.lib.project_git import run_git

    return run_git(["-C", str(worktree), "rev-parse", "HEAD"], check=True).stdout.strip()


def _copy_of(worktree: Path, copy: Path) -> Path:
    """A separate repository at ``copy/code`` holding the worktree's last commit and its history.

    Through ``project_git``, which refuses ``git clone``: the history goes over as a bundle file,
    is unpacked into a new repository, and the copy is checked out at the same commit on a
    branch of the same name. Nothing in it is linked to the build's repository.
    """
    from guardkit.lib.project_git import run_git

    head = _head(worktree)
    branch = run_git(["-C", str(worktree), "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if not branch or branch == "HEAD":
        branch = "end-review"
    bundle, code = copy / "history.bundle", copy / "code"
    run_git(["-C", str(worktree), "bundle", "create", str(bundle), "HEAD"], check=True)
    run_git(["init", "-q", f"--initial-branch={branch}", str(code)], cwd=copy, check=True)
    run_git(["-C", str(code), "bundle", "unbundle", str(bundle)], check=True)
    run_git(["-C", str(code), "reset", "-q", "--hard", head], check=True)
    exclude = code / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as fh:
        fh.write(f"\n/{SCRATCH_FOLDER}/\n")
    (code / SCRATCH_FOLDER).mkdir(exist_ok=True)
    bundle.unlink(missing_ok=True)
    return code


def _from_findings(code: Path, why: str) -> Optional[Dict[str, Any]]:
    """The faults the review wrote to its findings file, when it ended with no answer.

    ``None`` when the file is missing or holds no fault line in the answer's form. The answer
    returned is those fault lines, and the record says where they came from and why.
    """
    try:
        text = (code / SCRATCH_FOLDER / FINDINGS_FILE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    faults = parse_faults(text)
    if not faults:
        return None
    lines = [f"FAULT {f['file']}:{f['line']} :: {f['what']} :: {f['trigger']}" for f in faults]
    logger.warning("The end review gave no answer (%s); its findings file has %d fault(s), used as "
                   "this round's faults.", why, len(faults))
    return {"answer": "\n".join(lines), "faults_from": FAULTS_FROM_FINDINGS, "stopped_without_answer": why}


def _review_once(orchestrator: Any, feature: Any, worktree: Any, base: Optional[str], request: str,
                 round_number: int, seconds: int) -> Dict[str, Any]:
    """One end review in a throwaway copy of the worktree's last commit."""
    from guardkit.orchestrator import build_review
    from guardkit.orchestrator.agent_invoker import AgentInvoker
    from guardkit.orchestrator.feature_orchestrator import DEFAULT_SDK_TIMEOUT

    started = time.time()
    copy = Path(tempfile.mkdtemp(prefix="guardkit-end-review-"))
    try:
        code = _copy_of(Path(worktree.path), copy)
        change = build_review.write_change(feature.id, round_number, code, base)
        section = build_review._change_section(change, "feature")
        concerns = builder_concerns_section(feature, Path(worktree.path))
        prompt = build_prompt(feature, request, section + concerns, round_number)
        invoker = AgentInvoker(
            worktree_path=code,
            sdk_timeout_seconds=orchestrator.sdk_timeout or DEFAULT_SDK_TIMEOUT,
            sdk_timeout_is_override=orchestrator.sdk_timeout is not None,
            timeout_multiplier=orchestrator.timeout_multiplier,
            model_name=orchestrator.model,
            coach_model_name=orchestrator.coach_model,
            emitter=orchestrator._emitter,
        )
        try:
            answer = asyncio.run(asyncio.wait_for(
                invoker.invoke_end_review(feature.id, round_number, prompt, seconds, ANSWER_GRACE_SECONDS),
                seconds + ANSWER_GRACE_SECONDS + 120,
            ))
        except (Exception, asyncio.CancelledError) as exc:
            # 24 November 2026: a review stopped before it answered keeps the faults it wrote down.
            kept = _from_findings(code, f"{type(exc).__name__}: {exc}")
            if kept is None:
                raise
            return {**kept, "seconds": round(time.time() - started, 1), "prompt_chars": len(prompt)}
        if not (answer or "").strip():
            kept = _from_findings(code, "the review gave no answer")
            if kept is not None:
                return {**kept, "seconds": round(time.time() - started, 1), "prompt_chars": len(prompt)}
        return {"answer": answer, "seconds": round(time.time() - started, 1), "prompt_chars": len(prompt)}
    finally:
        _keep_model_record(copy, orchestrator, feature, round_number)
        shutil.rmtree(copy, ignore_errors=True)


def _model_settings(orchestrator: Any) -> Dict[str, str]:
    """The whole-feature check's ``FACTORY_MODEL_URL`` and ``FACTORY_MODEL_NAME``, or ``{}``.

    12 December 2026: the same two settings, worked out the same way
    (``feature_check.factory_model_settings`` with the build's model), for the model-call
    pass's shell alone. No key. ``{}`` when the build's model address is not a local seat or is
    not set; then no pass runs.
    """
    from guardkit.orchestrator.feature_check import factory_model_settings

    return factory_model_settings(getattr(orchestrator, "model", None))


def _model_call_pass(orchestrator: Any, feature: Any, worktree: Any, base: Optional[str], request: str,
                     round_number: int, settings: Dict[str, str],
                     seconds: int = MODEL_CALL_SECONDS) -> Dict[str, Any]:
    """The model-call pass, in its own throwaway copy of the worktree's last commit.

    12 December 2026 (ai-transition docs/designs/end-review-model-call-pass-2026-12-12.md). Run
    after a round's review has answered, on the same commit. It is given the request and the
    change only, and ``settings`` in its shell; it reports refused or failed model calls only, in
    the review's fault form. Returns ``answer``, ``seconds`` and ``prompt_chars`` as
    :func:`_review_once` does (and ``faults_from`` when its findings file stood in for an answer).
    Its own copy, so its model record cannot overwrite the review's.
    """
    from guardkit.orchestrator import build_review
    from guardkit.orchestrator.agent_invoker import AgentInvoker
    from guardkit.orchestrator.feature_orchestrator import DEFAULT_SDK_TIMEOUT

    started = time.time()
    copy = Path(tempfile.mkdtemp(prefix="guardkit-model-call-"))
    try:
        code = _copy_of(Path(worktree.path), copy)
        change = build_review.write_change(feature.id, round_number, code, base)
        prompt = build_model_call_prompt(request, build_review._change_section(change, "feature"))
        invoker = AgentInvoker(
            worktree_path=code,
            sdk_timeout_seconds=orchestrator.sdk_timeout or DEFAULT_SDK_TIMEOUT,
            sdk_timeout_is_override=orchestrator.sdk_timeout is not None,
            timeout_multiplier=orchestrator.timeout_multiplier,
            model_name=orchestrator.model,
            coach_model_name=orchestrator.coach_model,
            emitter=orchestrator._emitter,
        )
        try:
            answer = asyncio.run(asyncio.wait_for(
                invoker.invoke_end_review(feature.id, round_number, prompt, seconds, ANSWER_GRACE_SECONDS,
                                          shell_settings=dict(settings)),
                seconds + ANSWER_GRACE_SECONDS + 120,
            ))
        except (Exception, asyncio.CancelledError) as exc:
            kept = _from_findings(code, f"{type(exc).__name__}: {exc}")
            if kept is None:
                raise
            return {**kept, "seconds": round(time.time() - started, 1), "prompt_chars": len(prompt)}
        if not (answer or "").strip():
            kept = _from_findings(code, "the pass gave no answer")
            if kept is not None:
                return {**kept, "seconds": round(time.time() - started, 1), "prompt_chars": len(prompt)}
        return {"answer": answer, "seconds": round(time.time() - started, 1), "prompt_chars": len(prompt)}
    finally:
        _keep_model_record(copy, orchestrator, feature, round_number, label="-model-call")
        shutil.rmtree(copy, ignore_errors=True)


def _fault_key(fault: Dict[str, Any]) -> Tuple[str, str, str]:
    return (str(fault.get("file")), str(fault.get("line")), str(fault.get("what")).lower())


def _model_call_round(orchestrator: Any, feature: Any, worktree: Any, base: Optional[str], request: str,
                      round_number: int, entry: Dict[str, Any], out: Path, settings: Dict[str, str]) -> None:
    """Run the model-call pass for a reviewed round and add its faults to the round's.

    The pass's answer goes to ``review-<N>-model-call-answer.txt``; ``entry["model_call"]`` keeps
    the settings it was given (names only), its time, its faults and whether it answered. Its
    faults join ``entry["faults"]`` (a fault already there is not added twice), so the round's
    repair, record and card read them as the review's. A pass that fails is recorded and changes
    nothing else; it never fails the round.
    """
    given = sorted(settings)
    logger.info("End review %s of feature %s: the model-call pass", round_number, feature.id)
    try:
        done = _model_call_pass(orchestrator, feature, worktree, base, request, round_number, settings)
    except Exception as exc:  # noqa: BLE001 - recorded; the round goes on with the review's faults
        logger.warning("The model-call pass of end review %s failed: %s", round_number, exc)
        entry["model_call"] = {"settings_given": given, "error": f"{type(exc).__name__}: {exc}"}
        return
    answer = str(done.pop("answer") or "")
    (out / f"review-{round_number}-model-call-answer.txt").write_text(answer, encoding="utf-8")
    found = parse_faults(answer)
    entry["model_call"] = {
        "settings_given": given, **done, "faults": found,
        "answered": bool(answer.strip()) and done.get("faults_from") != FAULTS_FROM_FINDINGS,
        "no_model_call": said_no_model_call(answer),
    }
    faults = list(entry.get("faults") or [])
    seen = {_fault_key(f) for f in faults}
    faults += [f for f in found if _fault_key(f) not in seen]
    entry["faults"] = faults


def _keep_model_record(copy: Path, orchestrator: Any, feature: Any, round_number: int, label: str = "") -> None:
    """Move the review's model record out of the throwaway copy before it is deleted.

    With ``GUARDKIT_AUTOBUILD_PRESERVE_DEBUG`` on, the review's prompt, model calls, replies and
    tool calls are written as it runs, under the copy's ``.guardkit/autobuild/<feature>/sdk_debug/
    turn_<round>/coach/``, and were deleted with the copy (5 December 2026). They move to the same
    place in the build's own folder, the layout of the builder's record. A round reviewed again
    after a resume keeps the earlier record and goes to ``turn_<round>-2``, ``-3`` and so on.
    A record never fails a review: anything that cannot be moved is logged and left.
    ``label`` (12 December 2026) is added to the kept folder's name: the model-call pass's record
    is kept as ``turn_<round>-model-call``.
    """
    from guardkit.orchestrator.sdk_debug import exclude_record_folders_from_git

    try:
        records = copy / "code" / ".guardkit" / "autobuild" / str(feature.id) / "sdk_debug"
        if not records.is_dir():
            return
        kept = Path(orchestrator.repo_root) / ".guardkit" / "autobuild" / str(feature.id) / "sdk_debug"
        for record in sorted(p for p in records.iterdir() if p.is_dir()):
            kept.mkdir(parents=True, exist_ok=True)
            # The kept record is outside the copy, so git in the build's folder is told to skip it too.
            exclude_record_folders_from_git(orchestrator.repo_root)
            target, number = kept / f"{record.name}{label}", 1
            while target.exists():
                number += 1
                target = kept / f"{record.name}{label}-{number}"
            shutil.move(str(record), str(target))
    except Exception as exc:  # noqa: BLE001 - a record never fails a review
        logger.warning("The end review's model record could not be kept: %s", exc)


def _save(out: Path, record: Dict[str, Any]) -> None:
    (out / "end_review.json").write_text(json.dumps(record, indent=1, default=str) + "\n", encoding="utf-8")


def _earlier_record(out: Path, orchestrator: Any, feature_id: str, worktree_path: Path) -> Optional[Dict[str, Any]]:
    """This build's record from before it was resumed, or ``None`` when there is none to carry on.

    Carried on only when the build was resumed (``--resume``, or a yes to the resume question), the
    record is this feature's, and the code it last saw is still in the worktree's history. A fresh
    build, or a new worktree, starts a new record.
    """
    if not getattr(orchestrator, "resume", False) or getattr(orchestrator, "fresh", False):
        return None
    try:
        record = json.loads((out / "end_review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("feature") != feature_id or not isinstance(record.get("rounds"), list):
        return None
    last_seen = record.get("last_commit") or record.get("pre_commit")
    if not last_seen or _git(worktree_path, "merge-base", "--is-ancestor", str(last_seen), "HEAD") is None:
        return None
    return record


def repair_last_task(orchestrator: Any, feature: Any, worktree: Any, feedback: str, attempt: int) -> Any:
    """Re-open the feature's last task with ``feedback`` and return the repair's wave result.

    The end review's repair route, also taken by a failed root check at the end of the build (20
    November 2026). Through the failed-task re-entry, not the "re-open" one: that is the
    whole-feature-check repair, whose guard refuses any file the task document does not name, and
    each refused turn is another builder turn. Protected files are still refused.
    """
    groups = feature.orchestration.parallel_groups
    wave, repair_task = len(groups), groups[-1][-1]
    next(task for task in feature.tasks if task.id == repair_task).status = "failed"
    return orchestrator._execute_wave(wave, [repair_task], feature, worktree, seed_feedback=feedback, attempt=attempt)


def run_end_review(orchestrator: Any, feature: Any, worktree: Any, wave_results: List[Any]) -> None:
    """The end review and its repair rounds, between the wave phase and the whole-feature check.

    Never raises. Its record is written after every step.
    """
    out: Optional[Path] = None
    record: Dict[str, Any] = {"feature": getattr(feature, "id", None), "rounds": []}
    try:
        out = record_dir(Path(orchestrator.repo_root), feature.id)
        out.mkdir(parents=True, exist_ok=True)
        worktree_path = Path(worktree.path)
        earlier = _earlier_record(out, orchestrator, feature.id, worktree_path)
        if earlier is not None:
            record = earlier
            record["resumed"] = int(record.get("resumed") or 0) + 1
        else:
            for stale in list(out.glob("review-*-answer.txt")) + list(out.glob("repair-*-feedback.txt")):
                stale.unlink(missing_ok=True)
        _run(orchestrator, feature, worktree, wave_results, out, record)
    except Exception as exc:  # noqa: BLE001 - recorded; the build goes on
        logger.exception("The end review stopped: %s", exc)
        record["error"] = f"{type(exc).__name__}: {exc}"
        record["status"] = "stopped by an error"
    finally:
        try:
            reason = not_reviewed(record)
            if reason:
                record["not_reviewed"] = reason
            else:
                record.pop("not_reviewed", None)
        except Exception as exc:  # noqa: BLE001 - a record never fails a build
            logger.warning("The end review's not-reviewed reason could not be worked out: %s", exc)
        try:
            from guardkit.orchestrator.seam_checks import resolve_feature_base

            path = Path(worktree.path)
            said = not_done(record, path, resolve_feature_base(path, feature.id))
            if said:
                record["not_done"] = said
            else:
                record.pop("not_done", None)
        except Exception as exc:  # noqa: BLE001 - a record never fails a build
            logger.warning("The end review's not-done sentence could not be worked out: %s", exc)
        try:
            if out is not None:
                _save(out, record)
        except Exception as exc:  # noqa: BLE001 - a record never fails a build
            logger.warning("The end review record could not be written: %s", exc)


def _run(orchestrator: Any, feature: Any, worktree: Any, wave_results: List[Any], out: Path,
         record: Dict[str, Any]) -> None:
    from guardkit.orchestrator.seam_checks import resolve_feature_base

    worktree_path = Path(worktree.path)
    if record.get("status") == "finished":
        logger.info("The end review of %s already finished before this build was resumed.", feature.id)
        return
    if not record.get("pre_commit"):
        pre_commit = _head(worktree_path)
        (out / "pre_commit.txt").write_text(pre_commit + "\n", encoding="utf-8")
        record["pre_commit"] = pre_commit
    tasks = getattr(feature, "tasks", None) or []
    if not tasks or any(task.status != "completed" for task in tasks):
        record["status"] = "skipped: not every task completed, so there is no finished feature to review"
        logger.info("The end review is skipped: %s", record["status"])
        return
    repair_task = feature.orchestration.parallel_groups[-1][-1]
    base = resolve_feature_base(worktree_path, feature.id)
    if "request" not in record:
        request, source = find_request(feature, worktree_path)
        record["request"] = source
        record["request_text"] = request
    request = record["request_text"]
    record["status"] = "running"
    record["last_commit"] = _head(worktree_path)
    _save(out, record)

    rounds: List[Dict[str, Any]] = record["rounds"]
    read_only = read_only_files(worktree_path, base)
    #: This run's last repair result in ``wave_results``. A later repair of the same task supersedes it.
    last_repair: Optional[Any] = None
    round_number = len(rounds) if rounds and "repair" not in rounds[-1] and not rounds[-1].get("error") else len(rounds) + 1
    while round_number <= REPAIR_ROUNDS:
        if round_number > len(rounds):
            rounds.append({"round": round_number})
        entry = rounds[round_number - 1]
        if not entry.get("reviewed"):
            logger.info("End review %s of feature %s", round_number, feature.id)
            # The commit this review copies: what the merge card counts unreviewed changes from.
            entry["reviewed_commit"] = _head(worktree_path)
            try:
                reviewed = _review_once(orchestrator, feature, worktree, base, request, round_number,
                                        DEFAULT_REVIEW_SECONDS)
            except Exception as exc:  # noqa: BLE001 - a failed review repairs nothing
                logger.warning("End review %s failed: %s", round_number, exc)
                entry["error"] = f"{type(exc).__name__}: {exc}"
                break
            answer = reviewed.pop("answer")
            (out / f"review-{round_number}-answer.txt").write_text(str(answer or ""), encoding="utf-8")
            entry.update(reviewed)
            entry["faults"] = parse_faults(answer)
            # Faults taken from the findings file are kept, but the review did not answer.
            entry["answered"] = bool(answer) and reviewed.get("faults_from") != FAULTS_FROM_FINDINGS
            entry["reviewed"] = True
            _save(out, record)
        # 12 December 2026: the model-call pass, once per reviewed round and before its repair, only
        # when the build's model is a local seat. Without its two settings nothing here runs.
        if entry.get("reviewed") and "model_call" not in entry and "repair" not in entry:
            settings = _model_settings(orchestrator)
            if settings:
                _model_call_round(orchestrator, feature, worktree, base, request, round_number, entry, out,
                                  settings)
                _save(out, record)
        faults = entry.get("faults") or []
        if not faults:
            break
        if "repair" not in entry:
            faults = split_for_repair(rounds, entry, read_only, worktree_path, base)
            _save(out, record)
            if not faults:
                logger.info("End review %s named only faults already sent to a repair, in files the builder may "
                            "not change and still unchanged; no repair", round_number)
                break
        feedback = repair_feedback(faults, read_only)
        (out / f"repair-{round_number}-feedback.txt").write_text(feedback, encoding="utf-8")
        logger.info("End review %s found %s fault(s); repair round %s on %s", round_number, len(faults), round_number, repair_task)
        started = time.time()
        wave_result = repair_last_task(orchestrator, feature, worktree, feedback, REPAIR_ATTEMPT + round_number)
        # The repair task's latest result stands for it, as its status does: an earlier repair that failed
        # and was repaired again must not stop the whole-feature check from running on the repaired code.
        # It stays in this record. No other task's result is touched.
        if last_repair is not None and not last_repair.all_succeeded and any(r is last_repair for r in wave_results):
            wave_results[:] = [r for r in wave_results if r is not last_repair]
        wave_results.append(wave_result)
        last_repair = wave_result
        entry["repair"] = {
            "task": repair_task, "seconds": round(time.time() - started, 1),
            "succeeded": bool(wave_result.all_succeeded),
            "after_commit": _head(worktree_path),
        }
        record["last_commit"] = entry["repair"]["after_commit"]
        _save(out, record)
        round_number += 1
    record["status"] = "finished"
