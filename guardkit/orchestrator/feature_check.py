"""The whole-feature check: does the feature do what the person asked for?

WHY THIS EXISTS (the B9 hole, 2026-09-18)
-----------------------------------------
Five tasks each passed their own checks and the endpoint the person asked for
was still wrong. Every check in the build was a check of a PART: a task's own
tests, a task's own Coach, a wave's smoke command. Nothing ran once, at the
end, over the assembled feature, and asked the question the request asked.
The only feature-level runtime check in the estate ran AFTER the merge word,
in Forge's sandbox — which is far too late to repair anything.

So: the project declares one command that proves its own feature at the
surface the person uses, and the orchestrator runs it after the last wave,
before the merge card can ever be offered.

WHAT THIS MODULE IS AND IS NOT
------------------------------
* It is a declaration reader, a subprocess runner, a feedback composer and a
  receipt writer. The retry loop lives in ``FeatureOrchestrator`` beside the
  smoke gate's, because re-entering a wave is the orchestrator's business.
* It is NOT language-aware. The command is a string the project wrote; the
  verdict is its exit code (the toolchain declaration's standing law). A shell
  script under a ``Makefile`` project is as first-class as pytest.
* It parses NOTHING for a verdict. The one thing it reads out of the command's
  stdout is an OPTIONAL line of JSON naming the scenarios the command covered
  — and that line can never turn a non-zero exit into a pass.

THE DECLARATION IS READ FROM THE MAIN CHECKOUT
----------------------------------------------
``toolchain.feature_check`` is read from ``self.repo_root`` — the canonical
tree the build never edits. A build that could rewrite its own final check
would not be checked.

THE MODEL THE BUILD USED (14 November 2026)
-------------------------------------------
Every other check of a build uses a fake model, so a feature could pass them
all and fail against a real one. The check, and only the check, is also told
where the build's own model is: ``FACTORY_MODEL_URL`` (the OpenAI-compatible
address the builder calls, which supplies its own key) and
``FACTORY_MODEL_NAME`` (the builder's model). No key is passed. Both are set
only when that address is a local seat; otherwise neither is, and a project
check that needs them says it could not run. Design:
``ai-transition/docs/designs/real-model-check-2026-11-13.md``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from guardkit.orchestrator.run_evidence import EvidenceRequest, start_command_evidence
from guardkit.orchestrator.protected_paths import PROTECTED_FILE_CLAUSE
from guardkit.orchestrator.process_group import run_in_own_group, CleanupUnavailableError
from guardkit.orchestrator.project_command_env import (
    minimal_environment_note,
    project_command_environment,
)
from guardkit.orchestrator.launch_declaration import (
    load_launch_declaration,
)
from guardkit.orchestrator.toolchain_declaration import load_toolchain_declaration
from guardkit.lib.project_git import run_git

logger = logging.getLogger(__name__)


#: Bounded retry budget for the whole-feature check, mirroring
#: ``GUARDKIT_SMOKE_GATE_MAX_RETRIES``. Default 1: one repair round.
MAX_RETRIES_ENV = "GUARDKIT_FEATURE_CHECK_MAX_RETRIES"
DEFAULT_MAX_RETRIES = 1

#: Where the receipt lands, relative to the built tree — beside the twin
#: coverage receipt, in the orchestrator's own private directory.
RECEIPT_RELATIVE_PATH = (
    Path(".guardkit") / "autobuild-private" / "feature_check.json"
)

#: The optional stdout line the command may print to name what it covered:
#: ``{"guardkit_feature_check": {"scenarios_covered": ["...", "..."]}}``
STDOUT_JSON_KEY = "guardkit_feature_check"

#: How the declared check is named wherever GuardKit PUBLISHES it: the log,
#: the console, the gate result, the build's error and events.jsonl
#: (13 October 2026). The declared command is any string a project writes, so
#: it can carry a credential; a project declares exactly one check, so this
#: fixed label names it without ambiguity. The command itself stays in the
#: final record and the Player's feedback, which stay on the owner's machines.
PUBLIC_LABEL = "the project's declared feature check"

#: The fixed words for how one attempt failed. Central code chooses one from
#: its own branches, never from the command's output.
FAILURE_KIND_EXIT_NONZERO = "exit_nonzero"
FAILURE_KIND_TIMED_OUT = "timed_out"
FAILURE_KIND_COULD_NOT_START = "could_not_start"

#: The three outcomes of one attempt, by name (2026-09-21). "Not checked" is
#: never one of them: it is a LIST carried beside the outcome, and nothing that
#: was not checked is ever recorded as passed.
OUTCOME_PASSED = "passed"
OUTCOME_FAILED = "failed"
OUTCOME_COULD_NOT_RUN = "could_not_run"

#: Caps on the text the project hands back. Central code carries this text and
#: never reads, compares or judges it, so the only thing it owes the reader is
#: a bound: a project cannot flood a card or a record.
MAX_OBSERVATIONS = 6
OBSERVATION_SIDE_LIMIT = 400
MAX_NOT_CHECKED_CARRIED = 50
NOT_CHECKED_NAME_LIMIT = 300
NOT_CHECKED_REASON_LIMIT = 300
CUT_MARK = " …[cut]"

#: Said on the record when the project declared "could not run" without saying
#: why. A reason is expected; its absence is stated rather than invented.
COULD_NOT_RUN_WITHOUT_REASON = "the project's check said it could not run and gave no reason"

#: How much of the command's output the Player is shown on a failure.
OUTPUT_TAIL_LINES = 40

#: The heading a task document uses to carry the request's own words. Written
#: by the planning leg; absent in older task documents, which is not an error.
REQUEST_WORDS_HEADING = "The words of the request this task serves"


# =========================================================================
# Declaration
# =========================================================================


@dataclass(frozen=True)
class FeatureCheckDeclaration:
    """What the project declared: one command and its time bound."""

    command: str
    timeout: int


def load_feature_check_declaration(
    repo_root: Path,
) -> Optional[FeatureCheckDeclaration]:
    """Read ``toolchain.feature_check`` from the MAIN checkout.

    Returns ``None`` when the project declared nothing — every repo that has
    not opted in behaves exactly as it did before this module existed. Never
    raises: a malformed declaration is already logged loudly by
    :func:`load_toolchain_declaration` and degrades to "undeclared".
    """
    try:
        declaration = load_toolchain_declaration(Path(repo_root))
    except Exception as exc:  # noqa: BLE001 — a broken config never crashes a build
        logger.warning("feature check: could not read the declaration: %s", exc)
        return None
    if declaration is None:
        return None
    command = (declaration.feature_check or "").strip()
    if not command:
        return None
    return FeatureCheckDeclaration(
        command=command, timeout=int(declaration.feature_check_timeout)
    )


def resolve_max_retries(environ: Optional[Dict[str, str]] = None) -> int:
    """How many times the last wave may be re-entered. Never raises."""
    source = os.environ if environ is None else environ
    try:
        return max(0, int(source.get(MAX_RETRIES_ENV, str(DEFAULT_MAX_RETRIES))))
    except (TypeError, ValueError):
        return DEFAULT_MAX_RETRIES


def candidate_sha(worktree_root: Path) -> str:
    """The worktree's HEAD at check time, or ``"unknown"``.

    Unknown is a word, not a crash: a tree that is not a git checkout can
    still run its own check, and the receipt says plainly what it could not
    pin.
    """
    try:
        proc = run_git(
            ["rev-parse", "HEAD"],
            cwd=str(worktree_root),
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 — a missing git is not a build failure
        logger.warning("feature check: could not read the candidate sha: %s", exc)
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    return (proc.stdout or "").strip() or "unknown"


#: How many of the build's changed files the repair's instructions name.
BUILD_FILES_SHOWN = 80


def build_changed_files(worktree_root: Path, base: Optional[str]) -> Optional[List[str]]:
    """The files this build changed that a repair may change, or ``None``.

    For the repair's instructions (12 December 2026): any of these may hold
    the fault, whichever task wrote it. Git's names from ``base`` to HEAD,
    leaving out what the repair round itself refuses to let a repair change
    (``repair_round``): GuardKit's own records (``factory_owned_path``: its
    ``.guardkit/`` folder, task files and the like) and the protected files
    (``protected_files``), so the list never names a file the round will send
    back. If the protected files cannot be worked out, only GuardKit's own
    records are left out. ``None`` when the base is not known or git cannot
    answer, so the instructions say nothing rather than a wrong list. Never
    raises.
    """
    if not base:
        return None
    try:
        proc = run_git(
            ["diff", "--name-only", "--no-renames", str(base), "HEAD"],
            cwd=str(worktree_root),
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 — a list never fails a build
        logger.warning("feature check: could not list the build's files: %s", exc)
        return None
    if proc.returncode != 0:
        return None
    from guardkit.orchestrator.repair_round import (
        display_key,
        factory_owned_path,
        protected_files,
    )

    try:
        protected = {display_key(key) for key in protected_files(Path(worktree_root))}
    except Exception as exc:  # noqa: BLE001 — the list is still useful without it
        logger.warning(
            "feature check: the repair round's protected files could not be "
            "worked out for the repair's file list: %s", type(exc).__name__,
        )
        protected = set()
    names = (line.strip() for line in (proc.stdout or "").splitlines())
    return [
        name for name in names
        if name and not name.startswith(".guardkit/")
        and not factory_owned_path(name) and name not in protected
    ]


# =========================================================================
# Attempts and the receipt
# =========================================================================


@dataclass
class FeatureCheckAttempt:
    """One run of the declared check."""

    attempt: int
    command: str
    candidate_sha: str
    passed: bool
    exit_code: Optional[int] = None
    timed_out: bool = False
    duration_seconds: float = 0.0
    stdout_tail: str = ""
    stderr_tail: str = ""
    failure_reason: Optional[str] = None
    scenarios_covered: List[str] = field(default_factory=list)
    ran_at: str = ""
    #: One of :data:`OUTCOME_PASSED`, :data:`OUTCOME_FAILED`,
    #: :data:`OUTCOME_COULD_NOT_RUN`. Empty means "read it off ``passed``",
    #: which is how every attempt written before 2026-09-21 reads.
    outcome: str = ""
    could_not_run_reason: Optional[str] = None
    not_checked: List[Dict[str, str]] = field(default_factory=list)
    not_checked_total: int = 0
    observations: List[Dict[str, str]] = field(default_factory=list)
    observations_total: int = 0
    notes: List[str] = field(default_factory=list)
    #: What the command ran against (repair 7, 2026-10-12): the execution
    #: root's source before and after, the declared environment inventory and
    #: the raw container events of the interval. Evidence only; no outcome is
    #: read from it. Empty for an attempt that ran no command.
    run_evidence: Dict[str, Any] = field(default_factory=dict)
    #: In memory only, never written by :meth:`to_dict` (13 October 2026):
    #: the fixed word for how this attempt failed (one of the
    #: ``FAILURE_KIND_*`` values; None when it did not fail) and the size of
    #: each output stream. They feed the per-attempt warning and event, which
    #: publish no text from the project.
    failure_kind: Optional[str] = None
    stdout_bytes: int = 0
    stdout_lines: int = 0
    stderr_bytes: int = 0
    stderr_lines: int = 0
    #: Where the instructions sent to the repair that followed this failed
    #: attempt were saved (5 December 2026, check_repair_instructions):
    #: ``feedback_file`` and, when masking changed them, ``feedback_masked``.
    #: Written by :meth:`to_dict` as ``repair_feedback_file`` and
    #: ``repair_feedback_masked``, only when set.
    repair_instructions: Dict[str, Any] = field(default_factory=dict)
    #: What the factory's own pass-through saw of the check's calls to the
    #: model at ``FACTORY_MODEL_URL`` (12 December 2026,
    #: ``model_call_relay``): ``calls``, ``failed`` and ``refusals``, each with
    #: the server's status and its own message. Empty when the check was not
    #: given the model, or the pass-through could not start. Written by
    #: :meth:`to_dict` as ``model_calls``, only when set.
    model_calls: Dict[str, Any] = field(default_factory=dict)

    @property
    def resolved_outcome(self) -> str:
        if self.outcome:
            return self.outcome
        return OUTCOME_PASSED if self.passed else OUTCOME_FAILED

    @property
    def could_not_run(self) -> bool:
        return self.resolved_outcome == OUTCOME_COULD_NOT_RUN

    def covered_minus_not_checked(
        self, also_not_checked: Sequence[Dict[str, str]] = ()
    ) -> List[str]:
        """What this attempt covered, minus anything named as not checked.

        The rule the record's top-level covered list already follows, applied
        to the copy inside the attempt — the shape every reader written before
        today picks up. A name can never be on both lists, whichever list a
        reader happens to read.
        """
        blocked = {
            str(e.get("name", "")).strip().lower()
            for e in list(self.not_checked) + list(also_not_checked or [])
            if isinstance(e, dict)
        }
        blocked.discard("")
        return [
            name
            for name in self.scenarios_covered
            if str(name).strip().lower() not in blocked
        ]

    def to_dict(
        self, also_not_checked: Sequence[Dict[str, str]] = ()
    ) -> Dict[str, Any]:
        return {
            "attempt": self.attempt,
            "command": self.command,
            "candidate_sha": self.candidate_sha,
            "passed": self.passed,
            "outcome": self.resolved_outcome,
            "could_not_run_reason": self.could_not_run_reason,
            "not_checked": [dict(e) for e in self.not_checked],
            "not_checked_total": self.not_checked_total,
            "observations": [dict(o) for o in self.observations],
            "observations_total": self.observations_total,
            "notes": list(self.notes),
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_seconds": round(self.duration_seconds, 3),
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "failure_reason": self.failure_reason,
            "scenarios_covered": self.covered_minus_not_checked(also_not_checked),
            "ran_at": self.ran_at,
            "run_evidence": dict(self.run_evidence),
            # Only when a repair followed and its instructions were saved.
            **{f"repair_{key}": value for key, value in (self.repair_instructions or {}).items()},
            # Only when the check was given the model through the pass-through.
            **({"model_calls": dict(self.model_calls)} if self.model_calls else {}),
        }


@dataclass
class FeatureCheckOutcome:
    """Everything the receipt says, and what the finaliser reads back."""

    feature_id: str
    #: "passed" | "failed" | "could_not_run" | "not_declared" | "skipped"
    status: str
    declared: bool
    command: Optional[str] = None
    timeout: Optional[int] = None
    attempts: List[FeatureCheckAttempt] = field(default_factory=list)
    reason: Optional[str] = None
    #: Everything nothing looked at, by name and reason, from the project's
    #: own line. A name on this list is NEVER on :attr:`scenarios_covered`.
    not_checked: List[Dict[str, str]] = field(default_factory=list)
    not_checked_total: int = 0
    observations: List[Dict[str, str]] = field(default_factory=list)
    observations_total: int = 0
    could_not_run_reason: Optional[str] = None
    notes: List[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status == OUTCOME_PASSED

    @property
    def could_not_run(self) -> bool:
        return self.status == OUTCOME_COULD_NOT_RUN

    @property
    def scenarios_covered(self) -> List[str]:
        """What a PASSING attempt said it covered, minus anything not checked.

        The second half is the rule that matters: a name the record also
        carries as not checked can never be read back as covered, whatever the
        project printed.
        """
        covered: List[str] = []
        for attempt in reversed(self.attempts):
            if attempt.passed:
                covered = list(attempt.scenarios_covered)
                break
        if not covered or not self.not_checked:
            return covered
        blocked = {
            str(e.get("name", "")).strip().lower()
            for e in self.not_checked
            if isinstance(e, dict)
        }
        return [name for name in covered if name.strip().lower() not in blocked]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "feature": self.feature_id,
            "what": (
                "The whole-feature check: the one command this project "
                "declared (toolchain.feature_check in .guardkit/config.yaml, "
                "read from the main checkout) that proves the feature does "
                "what was asked at the surface the person uses. There are "
                "three outcomes and exit 0 is only one of them: the command "
                "exits 0 and passed; it ran and did not pass; or the project "
                "said in its own line of JSON that the check could not run at "
                "all, which is neither a pass nor a failure and is never "
                "counted as either. Every attempt is listed, including the "
                "wave re-entries the failures paid for."
            ),
            "status": self.status,
            "declared": self.declared,
            "command": self.command,
            "timeout": self.timeout,
            "generated_at": datetime.now().isoformat(),
            "reason": self.reason,
            "scenarios_covered": self.scenarios_covered,
            "not_checked": [dict(e) for e in self.not_checked],
            "not_checked_total": max(
                int(self.not_checked_total or 0), len(self.not_checked)
            ),
            "observations": [dict(o) for o in self.observations],
            "observations_total": max(
                int(self.observations_total or 0), len(self.observations)
            ),
            "could_not_run_reason": self.could_not_run_reason,
            "record_notes": list(self.notes),
            # Every attempt's covered list is filtered by the record's
            # not-checked list as well as its own, so the two lists never
            # both claim the same example anywhere in the record.
            "attempts": [a.to_dict(self.not_checked) for a in self.attempts],
        }


def write_feature_check_receipt(outcome: FeatureCheckOutcome, root: Path) -> Path:
    """Write the receipt into the built tree; return its path."""
    receipt_path = Path(root) / RECEIPT_RELATIVE_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(
        json.dumps(outcome.to_dict(), indent=2) + "\n", encoding="utf-8"
    )
    return receipt_path


def read_feature_check_receipt(root: Path) -> Optional[Dict[str, Any]]:
    """Read the receipt back, or ``None`` when there is none. Never raises."""
    path = Path(root) / RECEIPT_RELATIVE_PATH
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — an unreadable receipt is absence
        logger.warning("feature check: could not read %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


# =========================================================================
# The repair round: what the Coach is shown, and the early stop's line
# (18 October 2026, design "GuardKit stops early when the plan contradicts
# the project's check")
# =========================================================================

#: The line GuardKit prints to its own stdout when a repair round stopped
#: early. Forge reads the sentence from this line of the run it started, and
#: never from a file. The rest of the line is one JSON object, so a newline
#: inside the sentence is escaped and the line is always one line.
STOPPED_BECAUSE_MARKER = "GUARDKIT_STOPPED_BECAUSE"

#: How much of one run's output the Coach is shown (stdout and stderr
#: together). Two runs at most, so the section stays under about 8,000
#: characters of output.
COACH_OUTPUT_LIMIT = 4000

#: How much of the request's words the Coach section carries.
COACH_REQUEST_WORDS_LIMIT = 2000


def stopped_because_line(
    feature_id: str, sentence: str, approved_head: Optional[str] = None
) -> str:
    """The one machine-readable stdout line for an early stop.

    Step 1 (24 October 2026): ``approved_head``, when given, is the last
    approved commit of a feature that did not finish (see the finaliser);
    Forge offers exactly that commit. Absent means no approved part.
    """
    data = {"feature_id": str(feature_id), "sentence": str(sentence)}
    if approved_head:
        data["approved_head"] = str(approved_head)
    payload = json.dumps(data, ensure_ascii=True)
    return f"{STOPPED_BECAUSE_MARKER} {payload}"


def cut_tail(text: Any, limit: int) -> str:
    """The END of ``text``, at most ``limit`` characters, marked when cut.

    The end is kept because a check's failing lines and its last word come
    last. Nothing is read or parsed from the text.
    """
    text = "" if text is None else str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    marker = "[cut] … "
    keep = max(limit - len(marker), 0)
    return marker + text[len(text) - keep:]


def attempt_facts(attempt: "FeatureCheckAttempt") -> Dict[str, Any]:
    """The facts of one run for the Coach and its record.

    Command, exit code, outcome and the 40-line tails the attempt already
    keeps. No output is parsed: the text is carried, never judged.
    """
    return {
        "attempt": attempt.attempt,
        "command": attempt.command,
        "candidate_sha": attempt.candidate_sha,
        "outcome": attempt.resolved_outcome,
        "exit_code": attempt.exit_code,
        "timed_out": bool(attempt.timed_out),
        "failure_reason": attempt.failure_reason,
        "stdout_tail": attempt.stdout_tail or "",
        "stderr_tail": attempt.stderr_tail or "",
        "model_calls": dict(getattr(attempt, "model_calls", None) or {}),
    }


@dataclass
class FeatureCheckRepair:
    """What a whole-feature repair round hands each task it re-opens.

    ``failed_attempt`` is the attempt that started the round. ``run`` runs the
    project's declared check once on the worktree as it stands, through the
    feature orchestrator's own ``_one_feature_check_attempt`` (the same
    runner, environment and outcome rules as a real attempt). The Coach's
    evidence calls it at most once per Coach turn, on a single-task wave only.
    Only the whole-feature repair round builds one; every other wave gets
    ``None`` and runs exactly as before.

    ``shell_settings`` (12 December 2026) is the check's model address and
    name for the builder's shell, worked out once by the feature orchestrator
    from the same value that decides whether the repair's text tells it to run
    the check against the model, so the text and the shell cannot disagree.
    ``None`` when the caller did not work them out.
    """

    failed_attempt: FeatureCheckAttempt
    request_words: str = ""
    run: Optional[Callable[[], FeatureCheckAttempt]] = None
    shell_settings: Optional[Dict[str, str]] = None


def whole_feature_check_record(
    repair: FeatureCheckRepair,
    *,
    wave_size: int = 1,
    skip_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the check for one Coach turn, when allowed, and record what happened.

    Returns the bundle's ``whole_feature_check`` value: this turn's run
    (``ran`` with command, exit code, outcome and tails, or ``ran: False``
    with ``skipped_reason``) beside ``previous_failed_attempt``, which is
    always present. A run that is skipped, cannot run, or raises is said so
    and nothing is inferred from it. Never raises.

    ``skip_reason``, when given, records the check as not run for that reason
    without running it (the Coach's evidence stopped early, for example).
    """
    failed = repair.failed_attempt
    record: Dict[str, Any] = {
        "command": getattr(failed, "command", None),
        "ran": False,
        "outcome": None,
        "exit_code": None,
        "timed_out": False,
        "failure_reason": None,
        "stdout_tail": "",
        "stderr_tail": "",
        "candidate_sha": None,
        "skipped_reason": None,
        "previous_failed_attempt": attempt_facts(failed),
        "request_words": cut(repair.request_words or "", COACH_REQUEST_WORDS_LIMIT),
    }
    if skip_reason:
        record["skipped_reason"] = str(skip_reason)
        return record
    if wave_size > 1:
        record["skipped_reason"] = "parallel_wave"
        return record
    if repair.run is None:
        record["skipped_reason"] = "no_runner"
        return record
    try:
        attempt = repair.run()
    except Exception as exc:  # noqa: BLE001 — a failed run is absent, never a pass
        logger.warning(
            "The whole-feature check could not be run for the Coach: %s",
            type(exc).__name__,
        )
        record["skipped_reason"] = f"runner_error: {type(exc).__name__}"
        return record
    facts = attempt_facts(attempt)
    record.update(
        ran=True,
        outcome=facts["outcome"],
        exit_code=facts["exit_code"],
        timed_out=facts["timed_out"],
        stdout_tail=facts["stdout_tail"],
        stderr_tail=facts["stderr_tail"],
        candidate_sha=facts["candidate_sha"],
        command=facts["command"],
        failure_reason=facts["failure_reason"],
        model_calls=facts["model_calls"],
    )
    return record


# =========================================================================
# Running the declared command
# =========================================================================


def output_size(text: Optional[str]) -> Tuple[int, int]:
    """``(bytes, lines)`` of one output stream; the text itself is not kept."""
    text = text or ""
    return len(text.encode("utf-8", errors="replace")), len(text.splitlines())


def tail_lines(text: str, count: int = OUTPUT_TAIL_LINES) -> str:
    """The last ``count`` lines of some output, trailing blank lines dropped."""
    return "\n".join((text or "").rstrip().splitlines()[-count:])


def parse_scenarios_covered(stdout: str) -> List[str]:
    """Read the command's optional coverage line out of its stdout.

    The line is ``{"guardkit_feature_check": {"scenarios_covered": [...]}}``.
    Anything else on stdout is ignored. This never decides pass or fail — it
    only lets a passing command say which scenarios it actually exercised, so
    the completion rule can tell a covered promise from an unproven one.
    """
    covered: List[str] = []
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{") or STDOUT_JSON_KEY not in stripped:
            continue
        try:
            payload = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        block = payload.get(STDOUT_JSON_KEY)
        if not isinstance(block, dict):
            continue
        raw = block.get("scenarios_covered")
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip() and item not in covered:
                covered.append(item)
    return covered


# -------------------------------------------------------------------------
# The rest of the project's one line (2026-09-21)
# -------------------------------------------------------------------------


def cut(text: Any, limit: int) -> str:
    """One piece of the project's text, bounded, with a visible mark when cut."""
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value
    return value[:limit] + CUT_MARK


@dataclass
class ProjectCheckLine:
    """Everything the project's one line of JSON said, read defensively.

    The project writes this line; central code carries it and never reads,
    compares or judges what is in it. Anything malformed is ignored and the
    fact that it was ignored is recorded in :attr:`notes`, because silently
    dropping what a project said is how "not checked" turns into "fine".
    """

    scenarios_covered: List[str] = field(default_factory=list)
    not_checked: List[Dict[str, str]] = field(default_factory=list)
    not_checked_total: int = 0
    observations: List[Dict[str, str]] = field(default_factory=list)
    observations_total: int = 0
    could_not_run: bool = False
    could_not_run_reason: Optional[str] = None
    notes: List[str] = field(default_factory=list)


def _read_not_checked(block: Dict[str, Any], line: ProjectCheckLine) -> None:
    raw = block.get("not_checked")
    if raw is None:
        return
    if not isinstance(raw, list):
        line.notes.append(
            "the project's not_checked was not a list, so it was ignored"
        )
        return
    entries: List[Dict[str, str]] = []
    malformed = 0
    for item in raw:
        if isinstance(item, str):
            name, reason = item, ""
        elif isinstance(item, dict):
            name = item.get("name")
            if not isinstance(name, str):
                name = item.get("scenario") if isinstance(item.get("scenario"), str) else None
            reason = item.get("reason")
            reason = reason if isinstance(reason, str) else ""
        else:
            malformed += 1
            continue
        if not isinstance(name, str) or not name.strip():
            malformed += 1
            continue
        entries.append(
            {
                "name": cut(name.strip(), NOT_CHECKED_NAME_LIMIT),
                "reason": cut(reason.strip(), NOT_CHECKED_REASON_LIMIT),
            }
        )
    if malformed:
        line.notes.append(
            f"{malformed} not_checked entr(y/ies) the project sent were "
            "malformed and were ignored"
        )
    line.not_checked_total = len(entries)
    line.not_checked = entries[:MAX_NOT_CHECKED_CARRIED]
    if line.not_checked_total > len(line.not_checked):
        line.notes.append(
            f"the project named {line.not_checked_total} not-checked "
            f"item(s); the first {len(line.not_checked)} are carried"
        )


def _read_observations(block: Dict[str, Any], line: ProjectCheckLine) -> None:
    raw = block.get("observations")
    if raw is None:
        return
    if not isinstance(raw, list):
        line.notes.append(
            "the project's observations were not a list, so they were ignored"
        )
        return
    entries: List[Dict[str, str]] = []
    malformed = 0
    for item in raw:
        if not isinstance(item, dict):
            malformed += 1
            continue
        asked = item.get("asked")
        answered = item.get("answered")
        if not isinstance(asked, str) and not isinstance(answered, str):
            malformed += 1
            continue
        entries.append(
            {
                "asked": cut(asked if isinstance(asked, str) else "", OBSERVATION_SIDE_LIMIT),
                "answered": cut(
                    answered if isinstance(answered, str) else "",
                    OBSERVATION_SIDE_LIMIT,
                ),
            }
        )
    if malformed:
        line.notes.append(
            f"{malformed} observation(s) the project sent were malformed and "
            "were ignored"
        )
    line.observations_total = len(entries)
    line.observations = entries[:MAX_OBSERVATIONS]
    if line.observations_total > len(line.observations):
        line.notes.append(
            f"the project sent {line.observations_total} observation(s); the "
            f"first {len(line.observations)} are carried"
        )


def _read_could_not_run(block: Dict[str, Any], line: ProjectCheckLine) -> None:
    raw = block.get("could_not_run")
    if raw is None:
        return
    reason: Optional[str] = None
    if isinstance(raw, bool):
        if not raw:
            return
        spare = block.get("could_not_run_reason")
        reason = spare if isinstance(spare, str) else None
    elif isinstance(raw, str):
        if not raw.strip():
            return
        reason = raw
    elif isinstance(raw, dict):
        value = raw.get("reason")
        reason = value if isinstance(value, str) else None
    else:
        line.notes.append(
            "the project's could_not_run was not a statement this could read, "
            "so it was ignored"
        )
        return
    line.could_not_run = True
    line.could_not_run_reason = (
        cut(reason.strip(), NOT_CHECKED_REASON_LIMIT)
        if isinstance(reason, str) and reason.strip()
        else COULD_NOT_RUN_WITHOUT_REASON
    )


def parse_project_check_line(stdout: str) -> ProjectCheckLine:
    """Read the whole of the project's optional line, not only what it covered.

    Never raises. A line that is not JSON, a block that is not a mapping and a
    field of the wrong shape are all ignored — and each one that is ignored
    leaves a note, so a reader can tell "the project said nothing" from "the
    project said something this could not read".
    """
    line = ProjectCheckLine()
    saw_block = False
    for raw_line in (stdout or "").splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{") or STDOUT_JSON_KEY not in stripped:
            continue
        try:
            payload = json.loads(stripped)
        except (ValueError, TypeError):
            line.notes.append(
                "a line naming the check's key was not readable as JSON and "
                "was ignored"
            )
            continue
        if not isinstance(payload, dict):
            continue
        block = payload.get(STDOUT_JSON_KEY)
        if not isinstance(block, dict):
            line.notes.append(
                "the check's key carried something other than a block of "
                "fields, so it was ignored"
            )
            continue
        saw_block = True
        raw = block.get("scenarios_covered")
        if isinstance(raw, list):
            for item in raw:
                if (
                    isinstance(item, str)
                    and item.strip()
                    and item not in line.scenarios_covered
                ):
                    line.scenarios_covered.append(item)
        elif raw is not None:
            line.notes.append(
                "the project's scenarios_covered was not a list, so it was "
                "ignored"
            )
        _read_not_checked(block, line)
        _read_observations(block, line)
        _read_could_not_run(block, line)
    if not saw_block:
        line.notes = [n for n in line.notes if n]
    return line


def merge_not_checked(
    existing: Any,
    additions: Sequence[Dict[str, str]],
    *,
    later_reason_wins: bool = False,
) -> List[Dict[str, str]]:
    """One not-checked list out of several, first reason wins, bounded.

    Names are compared case-insensitively, exactly as the completion rule
    compares a covered name, so the same example named by two sources appears
    once, keeping the order it was first named in.

    ``later_reason_wins`` is for the one caller that knows better than the
    lists it is merging: when the whole check could not run, THAT is why every
    example was not checked, whatever an earlier source said about one of
    them. The name keeps its place in the list; only its reason is replaced.
    """
    merged: List[Dict[str, str]] = []
    at: Dict[str, int] = {}
    for position, source in enumerate((existing, additions)):
        if not isinstance(source, (list, tuple)):
            continue
        later = position == 1
        for item in source:
            if isinstance(item, str):
                item = {"name": item, "reason": ""}
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            key = name.strip().lower()
            reason = item.get("reason")
            reason = cut(
                reason.strip() if isinstance(reason, str) else "",
                NOT_CHECKED_REASON_LIMIT,
            )
            if key in at:
                if later and later_reason_wins and reason:
                    merged[at[key]]["reason"] = reason
                continue
            at[key] = len(merged)
            merged.append(
                {
                    "name": cut(name.strip(), NOT_CHECKED_NAME_LIMIT),
                    "reason": reason,
                }
            )
    return merged


def _check_environment(
    cwd: Path,
    declaration: Any,
    env_extra: Optional[Dict[str, str]],
) -> Dict[str, str]:
    """The check command's environment, built from nothing: the four
    ``GUARDKIT_*`` values it is promised are the factory's additions. No
    interpreter is put first on PATH; the command runs as declared (1
    November 2026)."""
    return project_command_environment(
        Path(cwd),
        declaration,
        additions=dict(env_extra or {}),
    )


#: The two settings that point the check at the build's own model.
MODEL_URL_SETTING = "FACTORY_MODEL_URL"
MODEL_NAME_SETTING = "FACTORY_MODEL_NAME"

#: GuardKit's own setting naming the model group the check's calls use, when
#: it should differ from the builder's (5 December 2026: a gateway group with
#: thinking off, so the product's reads are not the builder's thinking calls).
CHECK_MODEL_SETTING = "GUARDKIT_FEATURE_CHECK_MODEL"


def factory_model_settings(
    model: Optional[str],
    environ: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """``FACTORY_MODEL_URL`` and ``FACTORY_MODEL_NAME`` for the check, or ``{}``.

    The address is ``OPENAI_BASE_URL`` from GuardKit's own environment, the
    one the builder calls; the name is ``GUARDKIT_FEATURE_CHECK_MODEL`` when
    that is set, otherwise the builder's model, either way a bare alias or
    ``openai:<alias>``. Nothing is set when either is missing, when the model
    goes to another client, when the address carries a user name or password,
    or when its host is not a local seat (``m0_fence.is_local_seat_host``).
    When the setting is set, the check is told its group even if the build
    named no model or a model for another client: the setting names the
    check's own group, so the builder's model does not decide it.
    """
    from urllib.parse import urlparse

    from guardkit.orchestrator.m0_fence import is_local_seat_host

    source = os.environ if environ is None else environ
    url = (source.get("OPENAI_BASE_URL") or "").strip()
    name = (source.get(CHECK_MODEL_SETTING) or "").strip() or (model or "").strip()
    client, colon, alias = name.partition(":")
    if colon:
        if client.strip().lower() != "openai":
            return {}
        name = alias.strip()
    if not url or not name:
        return {}
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        return {}
    if not is_local_seat_host((parsed.hostname or "").lower()):
        return {}
    return {MODEL_URL_SETTING: url, MODEL_NAME_SETTING: name}


def _held_back_note(
    cwd: Path,
    declaration: Any,
    env_extra: Optional[Dict[str, str]],
) -> str:
    """Which settings the check's environment held back, by name only."""
    try:
        return minimal_environment_note(
            _check_environment(cwd, declaration, env_extra)
        )
    except OSError:
        return ""


def run_feature_check_command(
    command: str,
    *,
    cwd: Path,
    timeout: int,
    env_extra: Optional[Dict[str, str]] = None,
    evidence: Optional[EvidenceRequest] = None,
    launch_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run the declared command in the feature worktree; report what happened.

    ``shell=True`` for the same reason the smoke gate uses it: the project
    wrote a command line, not an argv. The environment is built from nothing
    (``project_command_env``, 13 October 2026), never the daemon's own with
    its credentials: the four ``GUARDKIT_*`` names the check is promised are
    the factory's additions; no interpreter is put first on PATH.

    The result also carries ``run_evidence`` (repair 7): what the command ran
    against, recorded around the run and never read for the outcome.

    ``launch_root`` is the main checkout whose ``launch:`` block applies
    (read like the check command itself, never from the worktree); its
    settings and scratch folders (under ``cwd``'s scratch folder) are added
    on top. A malformed block or a scratch folder that cannot be prepared
    means the check could not start. ``None``, or no block: unchanged.
    """
    declared: Sequence[str] = ()
    declaration = None
    try:
        declaration = (
            load_launch_declaration(Path(launch_root))
            if launch_root is not None
            else None
        )
        declared = declaration.settings if declaration is not None else ()
        env = _check_environment(cwd, declaration, env_extra)
        launch_fault: Optional[OSError] = None
    except OSError as exc:
        launch_fault = exc

    if launch_fault is not None:
        # The command never runs, and nothing is run in its name either.
        record = start_command_evidence(
            evidence,
            command=command,
            execution_root=cwd,
            cwd=cwd,
            env=None,
            declared_settings=declared,
        )
        return {
            "exit_code": None,
            "timed_out": False,
            "stdout": "",
            "stderr": f"the feature check command could not start: {launch_fault}",
            "duration_seconds": 0.0,
            "run_evidence": record.finish(),
        }
    record = start_command_evidence(
        evidence,
        command=command,
        execution_root=cwd,
        cwd=cwd,
        env=env,
        declared_settings=declared,
    )
    started = time.monotonic()
    try:
        # A process group of its own (13 October 2026): a timeout ends
        # everything the check started (a server, a ``sleep``), not only the
        # shell, and never touches GuardKit's own group.
        proc = run_in_own_group(
            command,
            shell=True,
            cwd=str(cwd),
            env=env,
            timeout=timeout,
        )
    except CleanupUnavailableError:
        # The owning checkout lease must stay unavailable when child exit is unknown.
        raise
    except OSError as exc:
        duration = time.monotonic() - started
        # A command that cannot even start (no such shell, unreadable cwd) is
        # a failure of the check, never a silent skip.
        return {
            "exit_code": None,
            "timed_out": False,
            "stdout": "",
            "stderr": f"the feature check command could not start: {exc}",
            "duration_seconds": duration,
            "run_evidence": record.finish(),
        }
    duration = time.monotonic() - started
    if proc.timed_out:
        return {
            "exit_code": None,
            "timed_out": True,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "duration_seconds": duration,
            "run_evidence": record.finish(),
        }
    return {
        "exit_code": proc.returncode,
        "timed_out": False,
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
        "duration_seconds": duration,
        "run_evidence": record.finish(),
        # Names only, never values: what the factory held back, for the
        # failure detail of a command that did not pass.
        "environment_note": (
            _held_back_note(cwd, declaration, env_extra)
            if proc.returncode != 0
            else ""
        ),
    }


def _decode(stream: Any) -> str:
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return str(stream)


# =========================================================================
# The words the repair round is given
# =========================================================================


def scenario_titles(feature: Any) -> List[str]:
    """The feature's scenario titles, in the order the plan wrote them."""
    scenarios = getattr(feature, "scenarios", None) or {}
    if not isinstance(scenarios, dict):
        return []
    return [str(title) for title in scenarios]


def _request_words_from_document(text: str) -> str:
    """The block under "The words of the request this task serves", if any.

    Reads to the next Markdown heading. A task document without the heading
    contributes nothing — the heading is written by the planning leg and older
    documents simply do not have it.
    """
    lines = text.splitlines()
    collected: List[str] = []
    capturing = False
    for line in lines:
        if not capturing:
            if REQUEST_WORDS_HEADING.lower() in line.lower():
                capturing = True
            continue
        if line.lstrip().startswith("#"):
            break
        collected.append(line)
    return "\n".join(collected).strip()


def feature_request_words(feature: Any, worktree_root: Optional[Path] = None) -> str:
    """The person's own words, as the artifacts recorded them.

    The feature's description, then every task document's recorded request
    words. Never raises — an unreadable task document is simply not quoted.
    """
    parts: List[str] = []
    description = str(getattr(feature, "description", "") or "").strip()
    if description:
        parts.append(description)

    for task in getattr(feature, "tasks", None) or []:
        raw_path = getattr(task, "file_path", None)
        if not raw_path:
            continue
        candidates = [Path(raw_path)]
        if worktree_root is not None and not Path(raw_path).is_absolute():
            candidates.insert(0, Path(worktree_root) / raw_path)
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
                block = _request_words_from_document(
                    candidate.read_text(encoding="utf-8", errors="replace")
                )
            except Exception:  # noqa: BLE001 — quoting is best-effort
                continue
            if block and block not in parts:
                parts.append(block)
            break
    return "\n\n".join(parts).strip()


def _refusal_status(entry: Dict[str, Any]) -> str:
    status = entry.get("status")
    return str(status) if status is not None else "no reply"


def model_refusal_lines(model_calls: Optional[Dict[str, Any]]) -> List[str]:
    """The repair's paragraph on the check's refused model calls, or ``[]``.

    Plain words, the server's own message quoted whole (as the pass-through
    kept it), one line per different refusal with how often it came. Nothing
    is said when no call to the factory's model failed.
    """
    if not isinstance(model_calls, dict):
        return []
    refusals = [r for r in model_calls.get("refusals") or [] if isinstance(r, dict)]
    if not refusals:
        return []
    calls = int(model_calls.get("calls") or 0)
    failed = int(model_calls.get("failed") or 0)
    lines = [
        "THE FACTORY'S MODEL REFUSED CALLS DURING THIS CHECK.",
        "",
        f"The check called the model at FACTORY_MODEL_URL {calls} time(s), and "
        f"{failed} of those calls got an error reply. The factory passed every "
        "call on unchanged and kept each error reply. Below is the model "
        "server's own message for each, exactly as the server sent it; the "
        "check's output may word the same failure differently. A reply in the "
        "400s means the server refused the request as it was sent.",
    ]
    for entry in refusals:
        times = int(entry.get("count") or 1)
        lines.append(
            f"  - {_refusal_status(entry)} to {entry.get('method')} {entry.get('path')}"
            f" ({times} time{'s' if times != 1 else ''}): {entry.get('message')}"
        )
    not_kept = int(model_calls.get("refusals_not_kept") or 0)
    if not_kept:
        lines.append(f"  - and {not_kept} more error repl(ies) with other messages, not kept")
    return lines


#: How much of the server's message the owner's one-line reason carries.
OWNER_MESSAGE_LIMIT = 300


def model_refusal_sentence(model_calls: Optional[Dict[str, Any]]) -> Optional[str]:
    """One plain sentence for the owner when the check's model calls failed.

    ``None`` when none did. The server's message is passed through the
    publication scrub and bounded, because this sentence travels beyond the
    sandbox (the build's error and Forge's failure reason).
    """
    if not isinstance(model_calls, dict):
        return None
    refusals = [r for r in model_calls.get("refusals") or [] if isinstance(r, dict)]
    if not refusals:
        return None
    from guardkit.lib.secret_scrub import scrub_for_publication

    first = refusals[0]
    message = " ".join(str(first.get("message") or "").split())
    message = scrub_for_publication(message) or ""
    if len(message) > OWNER_MESSAGE_LIMIT:
        message = message[:OWNER_MESSAGE_LIMIT] + CUT_MARK
    others = len(refusals) - 1 + int(model_calls.get("refusals_not_kept") or 0)
    return (
        f"the factory's model refused {int(model_calls.get('failed') or 0)} of the "
        f"{int(model_calls.get('calls') or 0)} call(s) the check made in its last "
        f"attempt; the model server said: {_refusal_status(first)} {message}"
        + (f" (and {others} other different error repl(ies))" if others else "")
    )


def build_feature_check_feedback(
    attempt: FeatureCheckAttempt,
    *,
    request_words: str,
    titles: Sequence[str],
    build_files: Optional[Sequence[str]] = None,
    model_in_shell: bool = False,
) -> str:
    """Compose the Player-facing feedback for a failed whole-feature check.

    The words of the request and the scenario titles are in the feedback, not
    only the output tail: a Player told only "exit 1" will fix the command,
    not the feature. The project's check covers the whole product, so the
    feedback does not claim the failure is in this request's feature (5
    December 2026, fault 3 part 2: in 4 of 17 retries since 12 November the
    check failed on a feature the request never touched, and the old "the
    parts are right ... fix the feature" led FEAT-050F's builder to change
    product code its test-only request said stays as it is).

    12 December 2026 (ai-transition docs/designs/repair-after-failed-feature-
    check-2026-12-12.md). FEAT-A0B7's repair found the cause in the product's
    instructions to the model, written by an earlier task, left that file
    alone because it was "not in this task's file list", and made the check
    accept ``unknown`` for ``gap`` instead. So:

    * "you must not edit it" now names what is not to change: what the check
      expects and how strictly it compares. Some check faults are real (the
      same build's "stock or warehouse" miss was probably the check matching
      the wrong answer row), so another fault in the check may be corrected,
      said first in the report.
    * ``build_files`` (the files this build changed since its base, from git,
      less what the repair round refuses: ``build_changed_files``) are named,
      with the plain statement that this repair may change any of them
      whatever task wrote them. ``None`` leaves the paragraph out.
    * ``model_in_shell``: the repair's shell has ``FACTORY_MODEL_URL`` and
      ``FACTORY_MODEL_NAME`` (the check's own model settings), so it is told
      to run the check against that model before it finishes.
    """
    if attempt.timed_out:
        reason = "it timed out"
    elif attempt.exit_code is None:
        reason = "it could not run"
    else:
        reason = f"exit={attempt.exit_code}, expected=0"

    sections: List[str] = [
        "THE WHOLE-FEATURE CHECK FAILED.",
        "",
        "Every task passed its own checks, but the project's check of the "
        "finished product failed. That check covers the whole product, not "
        "only this request. Compare its failing lines with what this request "
        "asked for: if the failure is in what this request asked for, fix "
        "that; if it is in behaviour the request did not ask to change, do "
        "not change that code and say so in your report. Fix what the product "
        "does. What the check expects is the project's, and you must not edit "
        "it: the answers it expects, and how strictly it compares the "
        "product's answers with them, stay as they are unless the request's "
        "words ask for a change. If the check is wrong in some other way (for "
        "example it compared the wrong part of the product's answer), you may "
        "correct that one fault; say so first in your report, with the line "
        "and why. " + PROTECTED_FILE_CLAUSE,
        "",
        f"Check command:\n{attempt.command}",
        "",
        f"Result: {reason}",
    ]
    refusals = model_refusal_lines(getattr(attempt, "model_calls", None))
    if refusals:
        sections += ["", *refusals]

    output = "\n\n".join(
        part
        for part in (
            f"stdout (last {OUTPUT_TAIL_LINES} lines):\n{attempt.stdout_tail}"
            if attempt.stdout_tail
            else "",
            f"stderr (last {OUTPUT_TAIL_LINES} lines):\n{attempt.stderr_tail}"
            if attempt.stderr_tail
            else "",
        )
        if part
    )
    sections += ["", output or "(the check produced no output)"]

    if request_words:
        sections += ["", f"The words of the request this feature serves:\n{request_words}"]
    if titles:
        sections += [
            "",
            "The scenarios this feature promised:\n"
            + "\n".join(f"  - {title}" for title in titles),
        ]
    if build_files is not None:
        files = [str(name) for name in build_files if str(name).strip()]
        shown = files[:BUILD_FILES_SHOWN]
        more = len(files) - len(shown)
        sections += [
            "",
            "Any task of this build may have written the code at fault, not "
            "only the task this repair re-opens. This repair may change any "
            "of the files below, whichever task wrote it; its own task's "
            "file list does not limit it. The files this build changed "
            "(GuardKit's own records and the files a repair round protects "
            "are left out):\n"
            + ("\n".join(f"  - {name}" for name in shown) or "  (none)")
            + (f"\n  - and {more} more (git diff --name-only against the "
               "build's starting commit lists them all)" if more > 0 else ""),
        ]
    if model_in_shell:
        sections += [
            "",
            f"The model the check calls is set in your shell: "
            f"${MODEL_URL_SETTING}, model ${MODEL_NAME_SETTING}. Before you "
            "finish, run the check against it (only the part that failed, if "
            "the check can run one part on its own), and finish when it "
            "passes there.",
        ]
    return "\n".join(sections).strip()


__all__ = [
    "MAX_RETRIES_ENV",
    "DEFAULT_MAX_RETRIES",
    "RECEIPT_RELATIVE_PATH",
    "STDOUT_JSON_KEY",
    "OUTPUT_TAIL_LINES",
    "REQUEST_WORDS_HEADING",
    "OUTCOME_PASSED",
    "OUTCOME_FAILED",
    "OUTCOME_COULD_NOT_RUN",
    "COULD_NOT_RUN_WITHOUT_REASON",
    "MAX_OBSERVATIONS",
    "OBSERVATION_SIDE_LIMIT",
    "MAX_NOT_CHECKED_CARRIED",
    "CUT_MARK",
    "ProjectCheckLine",
    "cut",
    "merge_not_checked",
    "parse_project_check_line",
    "FeatureCheckAttempt",
    "FeatureCheckDeclaration",
    "FeatureCheckOutcome",
    "CHECK_MODEL_SETTING",
    "MODEL_NAME_SETTING",
    "MODEL_URL_SETTING",
    "build_feature_check_feedback",
    "factory_model_settings",
    "model_refusal_lines",
    "model_refusal_sentence",
    "candidate_sha",
    "feature_request_words",
    "load_feature_check_declaration",
    "parse_scenarios_covered",
    "read_feature_check_receipt",
    "resolve_max_retries",
    "run_feature_check_command",
    "scenario_titles",
    "tail_lines",
    "write_feature_check_receipt",
    "BUILD_FILES_SHOWN",
    "build_changed_files",
]
