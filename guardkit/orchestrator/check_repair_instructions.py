"""Each final check's repair keeps the instructions it was sent (5 December 2026).

A build ends with two checks: the root check (the merge's full check) and the whole-feature
check. When one fails, the builder is sent back with instructions and repairs, and that repair
changes code after the end review last read it. The end review already keeps the instructions
for each of its own repairs (``repair-N-feedback.txt`` in its record folder); the two checks'
repairs did not. This keeps them the same way, so that a later reader (a person, or the review
of late repairs planned in ai-transition docs/designs/late-fix-review-2026-12-05.md) can see why
each late repair was made, as it was sent.

Where. Beside the end review's own record folder, in the main checkout, outside the build's
worktree (6 December 2026, after the change's independent review):

- ``.guardkit/autobuild/<feature>/root_check/repair-N-feedback.txt`` for the root check;
- ``.guardkit/autobuild/<feature>/feature_check/repair-N-feedback.txt`` for the whole-feature
  check;

next to ``.guardkit/autobuild/<feature>/end_review/repair-N-feedback.txt``. Not in the worktree:
the builder repairs in the worktree straight after the text is saved, and a file written once
and never rewritten must be out of the reach of the builder whose repair it describes (the rule
for private records in ``guardkit.orchestrator.paths``, TASK-SBHO-002).

N counts that check's repairs in this build, from 1. A file is never overwritten: a second
repair, or a repair after the build was resumed, takes the next free number. A new build (a new
worktree for the feature) first removes an earlier build's files, as the end review removes its
own when it starts a new record. The repair's own entry in its check's record names the file,
by its path from the repository root (``feedback_file`` in the root check run's ``repair``;
``repair_feedback_file`` in the failed whole-feature attempt that the repair followed).

What. The text saved is the text the builder is sent, the same value, written just before it
is sent. It passes through the masking GuardKit already applies where build text may be copied
on (``guardkit.lib.secret_scrub.scrub_for_publication``), because these instructions carry the
failing command's own output. Masking changes nothing in a text with no credential-shaped value
in it; when it did change something, the record says ``feedback_masked: true``.

Never fails or slows a build: any failure to save is logged in plain words and the repair goes on
without a saved copy. Nothing here reads, judges or changes the instructions.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

#: The two checks, by the name of their folder, and in the log's words.
ROOT_CHECK = "root_check"
FEATURE_CHECK = "feature_check"
_NAMES = {
    ROOT_CHECK: "root check",
    FEATURE_CHECK: "whole-feature check",
}

_FILE = re.compile(r"^repair-(\d+)-feedback\.txt$")


def _next_number(folder: Path) -> int:
    numbers = [int(m.group(1)) for p in folder.iterdir() if (m := _FILE.match(p.name))]
    return max(numbers, default=0) + 1


def repairs_folder(repo_root: Path, feature_id: str, check: str) -> Path:
    """Where ``check``'s saved instructions for this feature are kept: beside the end review's."""
    from guardkit.orchestrator.end_review import record_dir

    return record_dir(Path(repo_root), feature_id).parent / check


def clear_earlier_build(repo_root: Path, feature_id: str) -> None:
    """A new build of the feature: remove an earlier build's saved instructions. Never raises."""
    for check in _NAMES:
        try:
            folder = repairs_folder(repo_root, feature_id, check)
            if folder.is_dir():
                for stale in folder.glob("repair-*-feedback.txt"):
                    stale.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 - never fails or holds up a build
            logger.warning(
                "An earlier build's saved %s repair instructions could not be removed: %s",
                _NAMES[check], type(exc).__name__,
            )


def save_sent_instructions(
    repo_root: Path, feature_id: str, check: str, sent: str
) -> Optional[Dict[str, Any]]:
    """Save ``sent``, the instructions about to go to the builder, as this check's next repair.

    ``check`` is :data:`ROOT_CHECK` or :data:`FEATURE_CHECK`. Returns what the repair's record
    should say (``feedback_file``, the path from the repository root, and ``feedback_masked``
    when masking changed the text), or ``None`` when nothing could be saved. Never raises.
    """
    which = _NAMES.get(check, str(check))
    created: Optional[Path] = None
    try:
        from guardkit.lib.secret_scrub import scrub_for_publication

        text = scrub_for_publication(sent)
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        out = repairs_folder(repo_root, feature_id, check)
        out.mkdir(parents=True, exist_ok=True)
        number = _next_number(out)
        while True:
            path = out / f"repair-{number}-feedback.txt"
            try:
                # "x": never over an earlier repair's file. newline="": the characters as sent.
                with path.open("x", encoding="utf-8", newline="") as fh:
                    created = path
                    fh.write(text)
                break
            except FileExistsError:
                number += 1
        saved: Dict[str, Any] = {"feedback_file": path.relative_to(Path(repo_root)).as_posix()}
        if text != sent:
            saved["feedback_masked"] = True
        logger.info("Saved the instructions sent to the %s's repair %d in %s.", which, number,
                    saved["feedback_file"])
        return saved
    except Exception as exc:  # noqa: BLE001 - saving never fails or holds up a repair
        if created is not None:
            # A part-written copy is not the text sent.
            try:
                created.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
        # The kind of error and the system's words only: the message of some errors quotes
        # their input, which here is the instructions.
        why = type(exc).__name__
        if isinstance(exc, OSError) and exc.strerror:
            why = f"{why} ({exc.strerror})"
        logger.warning(
            "The instructions sent to the %s's repair could not be saved, so this repair goes on "
            "without a saved copy of them: %s", which, why,
        )
        return None
