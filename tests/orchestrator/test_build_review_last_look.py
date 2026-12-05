"""One last look at the build reviewer's notes before the merge card (Rich,
3 November 2026, decision 5).

TypeScript C (FEAT-8AB6) did finished, correct work and was declined at merge
over four notes written before later tasks changed the code: one untrue, one
settled by a later task's full check, two minor. Now, when every task
completed and a note exists, a task review's look-up pass reads the
feature's change once and answers each numbered note STILL TRUE or NO LONGER
APPLIES (since 7 November 2026; before, it wrote findings that were matched
back to the notes). A note answered NO LONGER APPLIES leaves the card and is
counted; every other note stays. Any failure leaves the notes file exactly as
before.

Async calls use ``asyncio.run`` to stay free of a pytest-asyncio dependency.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from guardkit.orchestrator import build_review
from guardkit.orchestrator.agent_invoker import AgentInvoker
from guardkit.orchestrator.harness import AssistantMessageEvent, ResultMessageEvent
from guardkit.orchestrator.paths import TaskArtifactPaths

FEATURE = "FEAT-LL1"
NOTES = {
    "TASK-LL1-001": [
        {"pattern": "NOT_TESTED", "location": "src/a.ts:14",
         "description": "no test covers the empty list"},
        {"pattern": "STUB", "location": "src/b.ts:3",
         "description": "count() returns a fixed answer"},
    ],
    "TASK-LL1-002": [
        {"pattern": "OUTSIDE_TASK", "location": "scripts/check.sh:9",
         "description": "lint and typecheck never ran"},
    ],
}
TASKS = [*NOTES, "TASK-LL1-003"]


def _seed(root: Path, notes: Dict[str, List[Dict[str, str]]] = NOTES) -> None:
    for task_id, left in notes.items():
        folder = TaskArtifactPaths.task_private_dir(task_id, root)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "coach_turn_1.json").write_text(
            json.dumps({"decision": "approve", build_review.LEFTOVERS_KEY: left}),
            encoding="utf-8",
        )


def _events(text: Optional[str]):
    if text is None:
        return (None, [ResultMessageEvent(session_id=None)])
    return (None, [AssistantMessageEvent(text=text), ResultMessageEvent(session_id=None)])


def _reviewer(root: Path, lookup: Any):
    """A real AgentInvoker whose model calls are faked: ``lookup`` answers the
    look-up pass (an exception is raised)."""
    invoker = AgentInvoker.__new__(AgentInvoker)
    invoker.worktree_path = root
    invoker.sdk_timeout_seconds = 600
    invoker._calculate_sdk_timeout = MagicMock(return_value=600)  # type: ignore[method-assign]
    calls: List[Dict[str, Any]] = []

    async def _iwr(**kwargs):
        calls.append(kwargs)
        if isinstance(lookup, BaseException):
            raise lookup
        return _events(lookup)

    invoker._invoke_with_role = _iwr  # type: ignore[method-assign]

    def look(notes):
        return asyncio.run(
            invoker.invoke_last_look(feature_id=FEATURE, base=None, notes=notes)
        )

    return look, calls


def _today(root: Path) -> bytes:
    """What write_feature_notes wrote before the last look existed."""
    path = build_review.write_feature_notes(FEATURE, TASKS, root)
    return path.read_bytes()


@pytest.fixture(autouse=True)
def _default_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GUARDKIT_COACH_CONTRACT", raising=False)


def test_each_note_is_answered_by_its_number(tmp_path: Path) -> None:
    _seed(tmp_path)
    look, calls = _reviewer(
        tmp_path,
        "I checked the three notes.\n"
        "1 NO LONGER APPLIES: TASK-LL1-003 added the empty-list test\n"
        "2 STILL TRUE src/b.ts:7: count() still returns a fixed answer\n"
        "3 NO LONGER APPLIES: only says lint never ran\n",
    )

    path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look)

    record = json.loads(path.read_text())
    assert record["notes"] == [{"task_id": "TASK-LL1-001", **NOTES["TASK-LL1-001"][1]}]
    assert record["total"] == 1
    assert record["rechecked"] == {"still_true": 1, "no_longer_apply": 2}
    # One look-up pass with read-only tools, and no verdict call.
    assert len(calls) == 1 and not calls[0].get("synthesis")
    assert calls[0]["allowed_tools"] == list(build_review.LOOKUP_TOOLS)
    lookup_prompt = calls[0]["prompt"]
    assert build_review.MERGE_CHECK_RULE in lookup_prompt
    numbered = [note for left in NOTES.values() for note in left]
    for n, note in enumerate(numbered, 1):
        assert f"{n}. {note['pattern']} {note['location']}: {note['description']}" in lookup_prompt


def test_a_note_left_unanswered_stays(tmp_path: Path) -> None:
    """Only a note answered NO LONGER APPLIES leaves the card: the replay of
    5 November 2026 lost 26 of 120 true notes to the old matching."""
    _seed(tmp_path)
    look, _calls = _reviewer(tmp_path, "3 NO LONGER APPLIES: lint runs at merge\n")

    record = json.loads(
        build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look).read_text()
    )

    assert [n["pattern"] for n in record["notes"]] == ["NOT_TESTED", "STUB"]
    assert record["rechecked"] == {"still_true": 2, "no_longer_apply": 1}


def test_every_note_answered_no_longer_applies_empties_the_card(tmp_path: Path) -> None:
    _seed(tmp_path)
    look, _calls = _reviewer(
        tmp_path,
        "- **1** NO LONGER APPLIES: fixed\n2. no longer applies: fixed\n"
        "**Note 3** — NO LONGER APPLIES: runs at merge\n",
    )

    record = json.loads(
        build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look).read_text()
    )

    assert record["notes"] == []
    assert record["total"] == 0
    assert record["rechecked"] == {"still_true": 0, "no_longer_apply": 3}


def test_a_note_answered_both_ways_stays() -> None:
    answers = build_review.last_look_answers(
        "2 NO LONGER APPLIES: fixed\n2 STILL TRUE src/b.ts:7: on second look, not\n"
        "9 NO LONGER APPLIES: no such note\n",
        3,
    )

    assert answers == {2: True}


@pytest.mark.parametrize(
    "lookup",
    [
        pytest.param("", id="empty-lookup"),
        pytest.param(None, id="no-text"),
        pytest.param(RuntimeError("model unreachable"), id="lookup-fails"),
        pytest.param("NO FINDINGS", id="old-form-answer"),
        pytest.param("STUB src/b.ts:7: still a fixed answer", id="findings-not-numbers"),
        pytest.param("The notes look fine to me.", id="no-note-answered"),
    ],
)
def test_a_reviewer_that_answers_no_note_leaves_the_notes_byte_identical(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, lookup: Any
) -> None:
    _seed(tmp_path)
    today = _today(tmp_path)
    look, calls = _reviewer(tmp_path, lookup)

    with caplog.at_level(logging.WARNING, logger=build_review.logger.name):
        path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look)

    assert path.read_bytes() == today
    assert len(calls) == 1
    assert len([r for r in caplog.records if r.name == build_review.logger.name]) == 1


def test_a_last_look_that_raises_leaves_the_notes_byte_identical(tmp_path: Path) -> None:
    _seed(tmp_path)
    today = _today(tmp_path)

    def broken(_notes):
        raise RuntimeError("event loop already running")

    path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=broken)

    assert path.read_bytes() == today


def test_no_notes_means_no_extra_review(tmp_path: Path) -> None:
    _seed(tmp_path, {"TASK-LL1-001": []})
    look = MagicMock()

    record = json.loads(
        build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look).read_text()
    )

    look.assert_not_called()
    assert record == {"feature": FEATURE, "notes": [], "total": 0}


def test_the_feature_hands_the_reviewer_its_starting_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The feature orchestrator's hook: a task review's model and time, the
    feature's recorded starting commit, the notes as given."""
    from types import SimpleNamespace

    from guardkit.orchestrator.feature_orchestrator import FeatureOrchestrator
    from guardkit.orchestrator.seam_checks import feature_base_path

    base = feature_base_path(tmp_path, FEATURE)
    base.parent.mkdir(parents=True)
    base.write_text(json.dumps({"feature_base_commit": "c0ffee" * 6}), encoding="utf-8")
    seen: Dict[str, Any] = {}

    async def _fake(self, **kwargs):
        seen.update(kwargs, invoker=self)
        return []

    monkeypatch.setattr(AgentInvoker, "invoke_last_look", _fake)
    orchestrator = FeatureOrchestrator.__new__(FeatureOrchestrator)
    orchestrator.sdk_timeout = None
    orchestrator.timeout_multiplier = 1.0
    orchestrator.model = "m"
    orchestrator.coach_model = "c"
    orchestrator._emitter = None
    notes = [{"pattern": "STUB", "location": "src/b.ts:3", "description": "x"}]

    found = orchestrator._last_look(
        SimpleNamespace(id=FEATURE), SimpleNamespace(path=tmp_path)
    )(notes)

    assert found == []
    assert seen["feature_id"] == FEATURE
    assert seen["base"] == "c0ffee" * 6
    assert seen["notes"] == notes
    assert seen["invoker"].worktree_path == tmp_path


def test_a_last_look_past_its_time_leaves_the_notes_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole last look has one fixed time limit; past it the notes stay."""
    from types import SimpleNamespace

    from guardkit.orchestrator.feature_orchestrator import FeatureOrchestrator

    _seed(tmp_path)
    today = _today(tmp_path)

    async def _slow(self, **kwargs):
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(AgentInvoker, "invoke_last_look", _slow)
    monkeypatch.setattr(build_review, "LAST_LOOK_TIMEOUT_SECONDS", 0.05)
    orchestrator = FeatureOrchestrator.__new__(FeatureOrchestrator)
    orchestrator.sdk_timeout = None
    orchestrator.timeout_multiplier = 1.0
    orchestrator.model = "m"
    orchestrator.coach_model = "c"
    orchestrator._emitter = None
    look = orchestrator._last_look(SimpleNamespace(id=FEATURE), SimpleNamespace(path=tmp_path))

    path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look)

    assert path.read_bytes() == today


def test_the_lookup_is_shown_the_change_to_the_files_the_notes_name() -> None:
    """FEAT-FF29's whole change was 307 KB; the prompt showed its first 40,000
    characters, whatever files they held."""
    section = "diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n-old\n+new\n"
    text = section.format("docs/big.md") + section.format("src/b.ts") + section.format("x.ts")
    change = build_review.ReviewChange(text, Path("/w/change.diff"), "abc")
    notes = [{"pattern": "STUB", "location": "./src/b.ts:3", "description": "x"}]

    prompt = build_review.build_last_look_prompt(FEATURE, notes, change)

    assert "+++ b/src/b.ts" in prompt
    assert "+++ b/docs/big.md" not in prompt
    assert "2 other changed files, not shown: docs/big.md, x.ts" in prompt
    assert "Only the parts for the files the notes name are shown" in prompt

    unnamed = [{"pattern": "STUB", "location": "lib/c.ts:3", "description": "x"}]
    prompt = build_review.build_last_look_prompt(FEATURE, unnamed, change)
    assert "+++ b/docs/big.md" in prompt
    assert "Only the parts" not in prompt


def test_the_lookup_gets_its_own_time(tmp_path: Path) -> None:
    """Most of the last look's time, not a task review's 40% slice."""
    _seed(tmp_path)
    look, _calls = _reviewer(tmp_path, "1 STILL TRUE src/a.ts:14: still untested")
    seen: List[int] = []
    original = AgentInvoker._invoke_coach_gather

    async def _spy(self, **kwargs):
        seen.append(kwargs["gather_timeout"])
        return await original(self, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(AgentInvoker, "_invoke_coach_gather", _spy)
        build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look)

    assert seen == [build_review.LAST_LOOK_LOOKUP_SECONDS]


def test_the_task_lookup_prompt_is_unchanged() -> None:
    """The last look must not change what the per-task review is asked: its
    look-up prompt is pinned. Since 6 November 2026 it says what runs at merge
    (b1's stage-checks experiment, which decided it); nothing else changed."""
    prompts = []
    for change in (
        build_review.ReviewChange("diff --git a/x b/x\n+1\n", Path("/r/review.diff"), "a" * 40),
        build_review.ReviewChange("", None, "b" * 40),
    ):
        prompts.append(build_review.build_lookup_prompt(
            task_id="TASK-PIN-001", turn=2, requirements="Do the thing.",
            acceptance_criteria=[{"id": "AC-001", "text": "It works."}],
            change=change, check_section="check ran: 3 passed",
            player_report={"concerns": ["c"]},
            sent_back=[{"pattern": "STUB", "location": "src/a.py:3",
                        "description": "fixed answer"}],
            document_paths=["docs/a.md"], other_tasks="\n## Other tasks\n\nx\n",
        ))

    assert [hashlib.sha256(p.encode()).hexdigest() for p in prompts] == [
        "16be44de1a06d3e417d7d509bf712a488ba4bd8bfec495fac24f8b8ebb3eaafc",
        "26d86605218cd9b5e4ea7ef270139bdc40a9a0b1a60a5c82d3ce5bdb0cc655f6",
    ]
    assert all(build_review.MERGE_CHECK_RULE in p for p in prompts)


# --- what no review read, for the card (5 December 2026; 23 November 2026 before) ---------------

_UNREVIEWED = {
    "reviewed": True, "from": "a" * 40, "to": "b" * 40, "commits": ["b" * 40],
    "files": ["src/app.py"], "steps": [], "unexplained_commits": [], "checks_passed": [],
    "sentence": "Not reviewed: after the last review, the end review's last repair changed 1 file.",
}


def test_what_no_review_read_is_written_beside_the_notes_and_the_last_look_never_sees_it(tmp_path: Path) -> None:
    _seed(tmp_path)
    seen: List[List[Dict[str, str]]] = []

    def look(notes):
        seen.append(list(notes))
        return None  # an unusable answer leaves the notes as they were

    path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, last_look=look,
                                            unreviewed=_UNREVIEWED)
    record = json.loads(path.read_text())

    assert record[build_review.UNREVIEWED_KEY] == _UNREVIEWED
    # The notes are the tasks' own, as before: no "end review" note any more.
    assert record["notes"] == [{"task_id": t, **n} for t, left in NOTES.items() for n in left]
    assert record["total"] == 3
    assert all("Not reviewed" not in str(n) for n in seen[0])


def test_without_unreviewed_changes_the_notes_are_as_before(tmp_path: Path) -> None:
    _seed(tmp_path)
    before = _today(tmp_path)
    path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, unreviewed=None)
    assert path.read_bytes() == before


def test_unreviewed_changes_with_no_task_notes_are_still_written(tmp_path: Path) -> None:
    path = build_review.write_feature_notes(FEATURE, TASKS, tmp_path, unreviewed=_UNREVIEWED)
    record = json.loads(path.read_text())
    assert record["notes"] == [] and record["total"] == 0
    assert record[build_review.UNREVIEWED_KEY]["sentence"] == _UNREVIEWED["sentence"]
