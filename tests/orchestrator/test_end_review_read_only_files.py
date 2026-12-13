"""Faults the end review places in files the builder may not change (13 December 2026).

FEAT-52B0's request asked for a note in two saved files under ``fixtures/``, which the project
declares read-only for the builder (``autobuild.player.protected_paths``). The end review named the
note twice; both repairs were told "Fix every one of them"; the builder's tools refused the files,
the guard put them back, and the build merged with a summary saying it completed cleanly.

What is checked here, with no model called anywhere:

- the repair text tells the builder the truth: a fault in a file that existed at the feature's
  starting commit under a read-only path carries one plain sentence; with no such fault the text is
  byte-for-byte what it was;
- only a repeat is held back: a later round's fault on a read-only file already sent to a repair,
  with the file still unchanged, is not sent again; when nothing else is left there is no repair;
- the record's ``not_done`` says what is still open, or what a final repair that nothing reviewed
  was sent, and that sentence reaches the build's notes for the merge card and the summary, which
  then does not say the build completed cleanly;
- the two repair routes that do not name files carry one general clause.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from guardkit.orchestrator import end_review
from guardkit.orchestrator.build_review import NOT_DONE_KEY, NOTES_RELATIVE_PATH, write_feature_notes
from guardkit.orchestrator.feature_check import FeatureCheckAttempt, build_feature_check_feedback
from guardkit.orchestrator.feature_orchestrator import (
    FeatureOrchestrationResult,
    TaskExecutionResult,
    WaveExecutionResult,
    end_root_check_feedback,
)
from guardkit.orchestrator.protected_paths import PROTECTED_FILE_CLAUSE, protected_files_at_commit
from guardkit.orchestrator.review_summary import ReviewSummaryGenerator

FEATURE_ID = "FEAT-RO1"
CONFIG = "autobuild:\n  player:\n    protected_paths:\n      - fixtures\n"
CODE = "FAULT src/app.py:3 :: the count is off by one :: GET /count after adding a user"
NOTE_A = "FAULT fixtures/a.json:1 :: the saved answer has no note :: read fixtures/a.json"
NOTE_B = "FAULT ./fixtures/b.json:2 :: the saved answer has no note :: read fixtures/b.json"
OTHER = "FAULT src/other.py:9 :: the total is wrong :: GET /total"


@pytest.fixture(autouse=True)
def _default_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(end_review.PER_TASK_REVIEW_ENV, raising=False)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True,
                          text=True).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _project(path: Path, config: Optional[str] = CONFIG) -> Path:
    """A worktree whose starting commit declares ``fixtures`` read-only and holds two files there."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    if config is not None:
        _write(path, ".guardkit/config.yaml", config)
    _write(path, "src/app.py", "count = 0\n")
    _write(path, "fixtures/a.json", "{}\n")
    _write(path, "fixtures/b.json", "{}\n")
    base = _commit(path, "start")
    _write(path, f".guardkit/autobuild/{FEATURE_ID}/feature_base.json",
           json.dumps({"feature_base_commit": base}))
    _commit(path, "feature base")
    return path


def _feature():
    tasks = [SimpleNamespace(id=f"TASK-RO-00{n}", name=f"task {n}", file_path=f"tasks/TASK-RO-00{n}.md",
                             status="completed") for n in (1, 2)]
    return SimpleNamespace(id=FEATURE_ID, name="Notes on saved answers", description="Add the note.",
                           feature_files=[], file_path=f".guardkit/features/{FEATURE_ID}.yaml", tasks=tasks,
                           orchestration=SimpleNamespace(parallel_groups=[[t.id for t in tasks]]))


class _Builder:
    """The builder's repair turn: commits a change (optionally to a read-only file)."""

    def __init__(self, worktree: Path, touch: Optional[List[Optional[str]]] = None) -> None:
        self.worktree = worktree
        self.touch = list(touch or [])
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, wave, task_ids, feature, worktree, seed_feedback=None, attempt=0):
        self.calls.append({"feedback": seed_feedback, "attempt": attempt})
        _write(self.worktree, f"src/repair-{len(self.calls)}.py", "fixed\n")
        touched = self.touch.pop(0) if self.touch else None
        if touched:
            _write(self.worktree, touched, '{"note": "changed"}\n')
        _commit(self.worktree, f"repair {len(self.calls)}")
        return WaveExecutionResult(wave_number=wave, task_ids=list(task_ids), results=[], all_succeeded=True)


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: List[Any],
         touch: Optional[List[Optional[str]]] = None, config: Optional[str] = CONFIG):
    worktree = _project(tmp_path / "wt", config)
    builder = _Builder(worktree, touch)
    seen: List[int] = []

    def _fake(orchestrator, feature, wt, base, request, round_number, seconds):
        seen.append(round_number)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return {"answer": answer, "seconds": 1.0, "prompt_chars": 10}

    monkeypatch.setattr(end_review, "_review_once", _fake)
    orchestrator = SimpleNamespace(repo_root=tmp_path / "main", resume=False, fresh=False, _execute_wave=builder)
    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])
    out = end_review.record_dir(tmp_path / "main", FEATURE_ID)
    record = json.loads((out / "end_review.json").read_text())
    return worktree, builder, seen, out, record


def _released(faults: List[Dict[str, Any]]) -> str:
    """The repair text as released before 13 December 2026, written out here on purpose."""
    lines = [
        "The finished feature was reviewed as a whole, and the review found these faults by reading "
        "and running it. Fix every one of them. Each entry gives the place and how to trigger the "
        "fault; make it stop happening and keep everything else working, then run the project's check.",
        "",
    ]
    lines.extend(f"- {f['file']}:{f['line']}: {f['what']} (how to trigger it: {f['trigger']})" for f in faults)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Which files are read-only
# ---------------------------------------------------------------------------


def test_the_read_only_files_are_those_that_existed_at_the_starting_commit(tmp_path: Path) -> None:
    worktree = _project(tmp_path / "wt")
    base = json.loads((worktree / f".guardkit/autobuild/{FEATURE_ID}/feature_base.json").read_text())[
        "feature_base_commit"]
    _write(worktree, "fixtures/new.json", "{}\n")
    _commit(worktree, "a new file under the read-only folder")
    assert protected_files_at_commit(worktree, base) == ("fixtures/a.json", "fixtures/b.json")
    assert end_review.read_only_files(worktree, base) == frozenset({"fixtures/a.json", "fixtures/b.json"})


def test_with_nothing_declared_no_file_is_read_only(tmp_path: Path) -> None:
    worktree = _project(tmp_path / "wt", config=None)
    assert protected_files_at_commit(worktree, _git(worktree, "rev-parse", "HEAD")) == ()
    assert end_review.read_only_files(worktree, None) == frozenset()
    assert end_review.read_only_files(tmp_path / "not-a-repo", "abc123") == frozenset()


# ---------------------------------------------------------------------------
# The repair text
# ---------------------------------------------------------------------------


def test_with_no_read_only_fault_the_repair_text_is_byte_for_byte_the_released_one() -> None:
    faults = end_review.parse_faults("\n".join([CODE, OTHER]))
    assert end_review.repair_feedback(faults) == _released(faults)
    assert end_review.repair_feedback(faults, frozenset({"fixtures/a.json"})) == _released(faults)


def test_a_fault_in_a_read_only_file_carries_the_sentence_and_no_other_does() -> None:
    faults = end_review.parse_faults("\n".join([CODE, NOTE_A, NOTE_B]))
    text = end_review.repair_feedback(faults, frozenset({"fixtures/a.json", "fixtures/b.json"}))
    lines = text.splitlines()
    assert lines[:2] == _released(faults).splitlines()[:2]
    assert lines[2] == _released(faults).splitlines()[2]
    for line in lines[3:]:
        assert line.endswith(" " + end_review.READ_ONLY_SENTENCE)
    assert "do not work round the guard" in end_review.READ_ONLY_SENTENCE
    assert "changing other files, do that" in end_review.READ_ONLY_SENTENCE


# ---------------------------------------------------------------------------
# The rounds
# ---------------------------------------------------------------------------


def test_the_feat_52b0_shape_one_repair_then_the_repeat_is_held_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree, builder, seen, out, record = _run(
        tmp_path, monkeypatch, ["\n".join([CODE, NOTE_A, NOTE_B]), "\n".join([NOTE_A, NOTE_B])])

    assert seen == [1, 2]
    assert len(builder.calls) == 1, "the repeat of a read-only fault is not sent to a second repair"
    sent = builder.calls[0]["feedback"]
    assert "src/app.py:3: the count is off by one" in sent
    assert sent.count(end_review.READ_ONLY_SENTENCE) == 2
    assert not (out / "repair-2-feedback.txt").exists()
    first, second = record["rounds"]
    assert first["read_only_faults"] == ["fixtures/a.json:1", "fixtures/b.json:2"]
    assert "held_back" not in first
    assert [f["file"] for f in second["held_back"]] == ["fixtures/a.json", "./fixtures/b.json"]
    assert all(f["reason"] == end_review.ALREADY_SENT for f in second["held_back"])
    assert "repair" not in second
    assert record["status"] == "finished"
    assert record["last_commit"] == _git(worktree, "rev-parse", "HEAD")
    said = record["not_done"]
    assert len(said["open"]) == 2 and said["sent_unreviewed"] == []
    assert said["sentence"].startswith("Not done: the end review placed 2 faults in files the project declares "
                                       "read-only for the builder, and they are still open")
    assert "fixtures/a.json:1 (the saved answer has no note)" in said["sentence"]
    assert "Not checked" not in said["sentence"]
    assert end_review.not_done_from_records(tmp_path / "main", FEATURE_ID) == said


def test_a_read_only_file_the_repair_did_change_is_sent_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, builder, _, out, record = _run(tmp_path, monkeypatch, [NOTE_A, NOTE_A], touch=["fixtures/a.json"])

    assert len(builder.calls) == 2
    assert end_review.READ_ONLY_SENTENCE in builder.calls[1]["feedback"]
    assert "held_back" not in record["rounds"][1]
    # The last repair was sent the fault, but the file it names was changed: no claim is made.
    assert "not_done" not in record


def test_a_new_fault_beside_a_repeat_is_repaired_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, builder, seen, out, record = _run(tmp_path, monkeypatch, [NOTE_A, "\n".join([NOTE_A, OTHER])])

    assert seen == [1, 2] and len(builder.calls) == 2
    second = builder.calls[1]["feedback"]
    assert "src/other.py:9" in second and "fixtures/a.json" not in second
    assert second == _released(end_review.parse_faults(OTHER))
    said = record["not_done"]
    assert [f["file"] for f in said["open"]] == ["fixtures/a.json"]
    assert said["sent_unreviewed"] == []


def test_a_final_repair_nothing_reviewed_is_not_called_done_or_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, builder, seen, _, record = _run(tmp_path, monkeypatch, [NOTE_A, RuntimeError("the review stopped")])

    assert seen == [1, 2] and len(builder.calls) == 1
    said = record["not_done"]
    assert said["open"] == []
    assert [f["file"] for f in said["sent_unreviewed"]] == ["fixtures/a.json"]
    assert said["sentence"].startswith("Not checked: the last repair was sent 1 fault the end review placed in "
                                       "files the project declares read-only for the builder; the files named "
                                       "were not changed, and no review read the result")
    assert "fixed" not in said["sentence"] and "succeeded" not in said["sentence"]


def test_a_read_only_fault_in_the_last_round_s_repair_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Round 2 names a read-only file for the first time; repair 2 is the last, and nothing reviews it.
    _, builder, _, _, record = _run(tmp_path, monkeypatch, [CODE, NOTE_B])

    assert len(builder.calls) == 2
    said = record["not_done"]
    assert said["open"] == [] and [f["line"] for f in said["sent_unreviewed"]] == [2]


def test_without_read_only_files_the_rounds_and_record_are_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, builder, seen, _, record = _run(tmp_path, monkeypatch, [NOTE_A, NOTE_A], config=None)

    assert seen == [1, 2] and len(builder.calls) == 2
    assert all(call["feedback"] == _released(end_review.parse_faults(NOTE_A)) for call in builder.calls)
    assert all("held_back" not in r and "read_only_faults" not in r for r in record["rounds"])
    assert "not_done" not in record


def test_a_record_that_cannot_be_read_gives_no_not_done(tmp_path: Path) -> None:
    out = end_review.record_dir(tmp_path, FEATURE_ID)
    out.mkdir(parents=True)
    (out / "end_review.json").write_text("{not json", encoding="utf-8")
    assert end_review.not_done_from_records(tmp_path, FEATURE_ID) is None
    assert end_review.not_done_from_records(tmp_path / "nowhere", FEATURE_ID) is None
    assert end_review.not_done(None, tmp_path, None) is None


# ---------------------------------------------------------------------------
# The notes for the merge card, and the summary
# ---------------------------------------------------------------------------

SAID = {"open": [], "sent_unreviewed": [], "sentence": "Not done: the end review placed 1 fault in files ..."}


def test_the_notes_carry_the_sentence_for_the_merge_card(tmp_path: Path) -> None:
    path = write_feature_notes(FEATURE_ID, [], tmp_path, not_done=SAID)
    assert json.loads(path.read_text())[NOT_DONE_KEY] == SAID
    path = write_feature_notes(FEATURE_ID, [], tmp_path)
    assert NOT_DONE_KEY not in json.loads((tmp_path / NOTES_RELATIVE_PATH).read_text())


def _result(success: bool = True) -> FeatureOrchestrationResult:
    task = TaskExecutionResult(task_id="TASK-RO-001", success=True, total_turns=1, final_decision="approved",
                               sdk_total_invocations=1, sdk_turns_per_invocation=[1])
    wave = WaveExecutionResult(wave_number=1, task_ids=["TASK-RO-001"], results=[task], all_succeeded=True)
    return FeatureOrchestrationResult(feature_id=FEATURE_ID, success=success, status="completed", total_tasks=1,
                                      tasks_completed=1, tasks_failed=0, wave_results=[wave], worktree=None)


def test_the_summary_says_not_done_and_never_completed_cleanly_while_a_fault_is_open(tmp_path: Path) -> None:
    out = tmp_path / "end_review"
    out.mkdir()
    (out / "end_review.json").write_text(json.dumps({"feature": FEATURE_ID, "not_done": SAID}))
    text = ReviewSummaryGenerator(tmp_path)._render_key_findings(_result())
    assert SAID["sentence"] in text
    assert "completed cleanly" not in text


def test_with_the_end_review_switched_off_an_earlier_builds_sentence_is_not_used(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = end_review.record_dir(tmp_path, FEATURE_ID)
    out.mkdir(parents=True)
    (out / "end_review.json").write_text(json.dumps({"feature": FEATURE_ID, "not_done": SAID}))
    assert end_review.not_done_from_records(tmp_path, FEATURE_ID) == SAID
    monkeypatch.setenv(end_review.PER_TASK_REVIEW_ENV, "1")
    assert end_review.not_done_from_records(tmp_path, FEATURE_ID) is None
    text = ReviewSummaryGenerator(out.parent)._render_key_findings(_result())
    assert SAID["sentence"] not in text
    assert "All tasks completed cleanly with no issues." in text


@pytest.mark.parametrize("single_task", [True, False], ids=["one named task", "whole feature"])
def test_a_build_of_one_named_task_reads_nothing_from_an_earlier_end_review_record(
        tmp_path: Path, single_task: bool) -> None:
    from guardkit.orchestrator.feature_orchestrator import FeatureOrchestrator
    from guardkit.worktrees import Worktree

    repo_root, worktree_path = tmp_path / "main", tmp_path / "worktree"
    worktree_path.mkdir()
    out = end_review.record_dir(repo_root, FEATURE_ID)
    out.mkdir(parents=True)
    # What an earlier full build of the same feature left.
    (out / "end_review.json").write_text(json.dumps({"feature": FEATURE_ID, "rounds": [], "not_done": SAID}))
    orchestrator = FeatureOrchestrator(repo_root=repo_root, max_turns=1, worktree_manager=MagicMock(), quiet=True)
    orchestrator._single_task_build = single_task
    feature = SimpleNamespace(id=FEATURE_ID, tasks=[], execution=SimpleNamespace())
    worktree = Worktree(task_id=FEATURE_ID, branch_name=f"autobuild/{FEATURE_ID}", path=worktree_path,
                        base_branch="main")
    earlier_unreviewed = {"sentence": "an earlier build's changes no review read"}
    with patch.object(orchestrator, "_write_code_checks_summary"), \
            patch.object(orchestrator, "_last_look", return_value=None), \
            patch.object(orchestrator, "_display_summary"), \
            patch("guardkit.orchestrator.feature_orchestrator.FeatureLoader.save_feature"), \
            patch("guardkit.orchestrator.feature_orchestrator.feature_check_candidate_sha", return_value="abc"), \
            patch.object(end_review, "unreviewed_from_records", return_value=earlier_unreviewed) as older:
        orchestrator._finalize_phase(feature, [], worktree)

    notes = json.loads((worktree_path / NOTES_RELATIVE_PATH).read_text())
    summary = (out.parent / ReviewSummaryGenerator.FILENAME).read_text()
    if single_task:
        assert NOT_DONE_KEY not in notes and "unreviewed" not in notes
        older.assert_not_called()
        assert SAID["sentence"] not in summary
    else:
        assert notes[NOT_DONE_KEY] == SAID and notes["unreviewed"] == earlier_unreviewed
        assert SAID["sentence"] in summary
        assert "completed cleanly" not in summary


def test_a_cut_fault_text_ends_at_a_whole_word() -> None:
    what = ("the product-shape saved search-results note does not say the data is in the product's own shape, "
            "not Parallel's, and does not say which fields")
    said = end_review._short(what)
    assert said == ("the product-shape saved search-results note does not say the data is in the product's own "
                    "shape, not Parallel's, and...")
    assert what.startswith(said[:-3]) and what[len(said) - 3] == " "
    assert end_review._short("word " * 24 + "w") == ("word " * 24).rstrip() + "..."
    assert end_review._short("x" * 130) == "x" * 120 + "..."   # one word longer than the limit
    assert end_review._short("short text") == "short text"


def test_without_the_sentence_the_summary_is_as_before(tmp_path: Path) -> None:
    assert "All tasks completed cleanly with no issues." in ReviewSummaryGenerator(tmp_path)._render_key_findings(
        _result())
    (tmp_path / "end_review").mkdir()
    (tmp_path / "end_review" / "end_review.json").write_text("{not json")
    assert "All tasks completed cleanly with no issues." in ReviewSummaryGenerator(tmp_path)._render_key_findings(
        _result())


# ---------------------------------------------------------------------------
# The two repair routes that do not name files
# ---------------------------------------------------------------------------


def test_the_root_check_and_whole_feature_check_repairs_carry_the_general_clause() -> None:
    root = end_root_check_feedback(SimpleNamespace(status="failed", detail="exit 1", failing_output=["x"]))
    assert PROTECTED_FILE_CLAUSE in root
    whole = build_feature_check_feedback(
        FeatureCheckAttempt(attempt=1, command="sh qa/check.sh", candidate_sha="abc", passed=False, exit_code=1,
                            stderr_tail="boom", failure_reason="exit=1, expected=0"),
        request_words="", titles=[])
    assert PROTECTED_FILE_CLAUSE in whole
    assert whole.index(PROTECTED_FILE_CLAUSE) < whole.index("Check command:")
