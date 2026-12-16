"""The end review of the finished feature, in place of a model review of each task
(Rich, 12 November 2026: "yes agreed please proceed").

What is checked here, with no model called anywhere:

- the request is found in the build's own history (the ``planning: feature plan`` commit and
  ``feature_spec_inputs/<correlation id>.md``), or else from the feature file and its
  ``.feature`` files, and the record says which;
- by default the per-task reviewer makes no model call, and ``GUARDKIT_PER_TASK_REVIEW=1``
  brings it back (and turns the end review off);
- the end review is skipped when a task did not complete, and a single ``--task`` run never
  starts it;
- at most two repair rounds, stopping at ``NO FAULTS``; the record is written after every step
  and a resumed build carries on from it with the same budget;
- the whole-feature check runs after the end review's repairs, so a repair that breaks it
  fails the build;
- the fault parser.

Async calls use ``asyncio.run`` to stay free of a pytest-asyncio dependency.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from guardkit.orchestrator import end_review
from guardkit.orchestrator.agent_invoker import AgentInvoker
from guardkit.orchestrator.feature_orchestrator import WaveExecutionResult
from guardkit.orchestrator.harness import AssistantMessageEvent, ResultMessageEvent

FEATURE_ID = "FEAT-ER1"
#: The real one review, kept before the suite's fence replaces it for every test.
_REAL_REVIEW_ONCE = end_review._review_once
_REAL_MODEL_CALL_PASS = end_review._model_call_pass
CORRELATION = "511b7cf1-7110-432b-a28a-eb085d51003f"


@pytest.fixture(autouse=True)
def _default_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The estate's own environment must not decide what these tests prove."""
    monkeypatch.delenv(end_review.PER_TASK_REVIEW_ENV, raising=False)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MAX_RETRIES", raising=False)
    # 12 December 2026: the model-call pass runs only when these two give the check's model settings.
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True,
                          text=True).stdout.strip()


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


#: The date every commit made by ``_commit`` carries (16 December 2026). Git puts the date in
#: the commit ID, so with the clock's date two rounds that commit the same things got different
#: IDs whenever they fell in different seconds, and a test comparing their prompts failed at
#: random. With one date a commit's ID depends only on what is committed.
_COMMIT_DATE = "2026-01-01T00:00:00+00:00"


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=str(root), check=True,
                   capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_DATE": _COMMIT_DATE, "GIT_COMMITTER_DATE": _COMMIT_DATE})
    return _git(root, "rev-parse", "HEAD")


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _write(path, "README.md", "a project\n")
    _commit(path, "start")
    return path


def _feature(tasks: int = 2, statuses: Optional[List[str]] = None, feature_files: Optional[List[str]] = None):
    task_list = [
        SimpleNamespace(id=f"TASK-ER-00{n}", name=f"task {n}", file_path=f"tasks/TASK-ER-00{n}.md",
                        status=(statuses or ["completed"] * tasks)[n - 1])
        for n in range(1, tasks + 1)
    ]
    return SimpleNamespace(
        id=FEATURE_ID,
        name="Daily count of new users",
        description="Show me how many users were created per day.",
        feature_files=feature_files or [],
        file_path=".guardkit/features/FEAT-ER1.yaml",
        tasks=task_list,
        orchestration=SimpleNamespace(parallel_groups=[[t.id for t in task_list]]),
    )


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


def test_the_request_is_found_by_the_planning_commit(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    _write(worktree, f"feature_spec_inputs/{CORRELATION}.md", "# The request\n\nCount users per day.\n")
    _commit(worktree, f"planning: add feature_spec_inputs/{CORRELATION}.md (Mode P planned handoff)")
    _write(worktree, ".guardkit/features/FEAT-ER1.yaml", "id: FEAT-ER1\n")
    plan = _commit(worktree, f"planning: feature plan {FEATURE_ID} for {CORRELATION} (Lane B 008)")
    _write(worktree, "src/app.py", "print('built')\n")
    _commit(worktree, "a task's checkpoint")

    text, source = end_review.find_request(_feature(), worktree)

    assert text == "# The request\n\nCount users per day.\n"
    assert source == {"source": "planning commit", "commit": plan, "correlation_id": CORRELATION,
                      "path": f"feature_spec_inputs/{CORRELATION}.md"}


def test_another_feature_s_planning_commit_is_not_taken(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    _write(worktree, f"feature_spec_inputs/{CORRELATION}.md", "someone else's request\n")
    _commit(worktree, f"planning: feature plan FEAT-OTHER for {CORRELATION} (Lane B 008)")

    _, source = end_review.find_request(_feature(), worktree)

    assert source["source"] == "feature file"


def test_without_a_planning_commit_the_feature_file_is_the_request(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    spec = "features/daily-count/daily-count.feature"
    _write(worktree, spec, "Feature: Daily count\n  Scenario: Seeing the daily count\n")
    _commit(worktree, "plan without Forge")

    text, source = end_review.find_request(_feature(feature_files=[spec, "features/gone.feature"]), worktree)

    assert source == {"source": "feature file", "feature_files": [spec],
                      "feature_files_missing": ["features/gone.feature"]}
    assert text.startswith("# Daily count of new users\n\nShow me how many users were created per day.")
    assert "Scenario: Seeing the daily count" in text


def test_a_planning_commit_whose_request_is_not_at_head_falls_back(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    _git(worktree, "commit", "-q", "--allow-empty", "-m",
         f"planning: feature plan {FEATURE_ID} for {CORRELATION} (Lane B 008)")

    _, source = end_review.find_request(_feature(), worktree)

    assert source["source"] == "feature file"


def test_not_a_git_checkout_still_gives_the_feature_file(tmp_path: Path) -> None:
    text, source = end_review.find_request(_feature(), tmp_path)

    assert source["source"] == "feature file"
    assert "Daily count of new users" in text


# ---------------------------------------------------------------------------
# The fault parser
# ---------------------------------------------------------------------------


def test_the_fault_parser_keeps_only_located_triggerable_faults() -> None:
    answer = "\n".join([
        "I ran the service and tried a closed port.",
        "FAULT src/app.py:42 :: the error is swallowed :: GET /count with the database stopped",
        "- FAULT src/app.py:42 :: The error is swallowed :: again, a duplicate",
        "FAULT src/b.py :: no line :: something",
        "FAULT src/c.py:7 :: no trigger",
        "* fault pkg/x.go:3 :: wrong status :: send an empty body",
        "1. FAULT numbered/x.go:3 :: a numbered line is not read :: as measured",
    ])

    assert end_review.parse_faults(answer) == [
        {"file": "src/app.py", "line": 42, "what": "the error is swallowed",
         "trigger": "GET /count with the database stopped"},
        {"file": "pkg/x.go", "line": 3, "what": "wrong status", "trigger": "send an empty body"},
    ]
    assert end_review.parse_faults("NO FAULTS") == []
    assert end_review.parse_faults(None) == []


def test_the_switch() -> None:
    assert end_review.per_task_review_on({}) is False
    assert end_review.enabled({}) is True
    for word in ("1", "true", "Yes", " on "):
        assert end_review.per_task_review_on({end_review.PER_TASK_REVIEW_ENV: word}) is True
        assert end_review.enabled({end_review.PER_TASK_REVIEW_ENV: word}) is False
    assert end_review.per_task_review_on({end_review.PER_TASK_REVIEW_ENV: "0"}) is False


# ---------------------------------------------------------------------------
# The per-task reviewer: no model call by default, back with the setting
# ---------------------------------------------------------------------------


def _bundle():
    from guardkit.orchestrator.quality_gates.coach_evidence import CoachEvidenceBundle

    return CoachEvidenceBundle(gathering_status="complete")


def _coach(tmp_path: Path):
    invoker = AgentInvoker.__new__(AgentInvoker)
    invoker.worktree_path = tmp_path
    invoker.sdk_timeout_seconds = 600
    invoker._calculate_sdk_timeout = MagicMock(return_value=600)  # type: ignore[method-assign]
    calls: List[Dict[str, Any]] = []

    async def _iwr(**kwargs):
        calls.append(kwargs)
        if not kwargs.get("synthesis"):
            return (None, [AssistantMessageEvent(text="1. STUB src/foo.py:10: fixed answer"),
                           ResultMessageEvent(session_id=None)])
        verdict = ('```json\n{"task_id": "TASK-ER-001", "turn": 1, "decision": "approve", '
                   '"rationale": "looked", "issues": []}\n```')
        return (None, [AssistantMessageEvent(text=verdict), ResultMessageEvent(session_id=None)])

    invoker._invoke_with_role = _iwr  # type: ignore[method-assign]
    result = asyncio.run(invoker.invoke_coach(
        task_id="TASK-ER-001", turn=1, requirements="reqs",
        player_report={"files_modified": ["src/foo.py"]}, evidence_bundle=_bundle(),
    ))
    return result, calls


def test_by_default_the_per_task_reviewer_makes_no_model_call(tmp_path: Path) -> None:
    result, calls = _coach(tmp_path)

    assert calls == []
    assert result.success is True
    assert result.report["decision"] == "approve"
    assert result.report["issues"] == []
    assert "end review" in result.report["rationale"]


def test_the_setting_brings_the_per_task_reviewer_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(end_review.PER_TASK_REVIEW_ENV, "1")

    result, calls = _coach(tmp_path)

    assert [bool(c.get("synthesis")) for c in calls] == [False, True]
    assert result.report["rationale"] == "looked"


def test_with_no_reviewer_a_failing_project_check_still_sends_the_turn_back(tmp_path: Path) -> None:
    """The guards after the verdict still run: the experiment's empty-approval path."""
    invoker = AgentInvoker.__new__(AgentInvoker)
    invoker.worktree_path = tmp_path
    invoker.sdk_timeout_seconds = 600
    invoker._calculate_sdk_timeout = MagicMock(return_value=600)  # type: ignore[method-assign]
    invoker._invoke_with_role = MagicMock(side_effect=AssertionError("no model call"))  # type: ignore[method-assign]
    seen: List[str] = []

    def _guard(*, decision, **_kwargs):
        seen.append(decision["decision"])
        decision["decision"] = "feedback"
        decision["issues"] = [{"description": "the project's tests failed"}]

    invoker._apply_independent_test_code_failure_guard = _guard  # type: ignore[method-assign]
    result = asyncio.run(invoker.invoke_coach(
        task_id="TASK-ER-001", turn=1, requirements="reqs", player_report={}, evidence_bundle=_bundle(),
    ))

    assert seen == ["approve"]
    assert result.report["decision"] == "feedback"


def test_with_no_reviewer_the_last_look_has_no_notes_and_makes_no_call(tmp_path: Path) -> None:
    from guardkit.orchestrator import build_review

    last_look = MagicMock(side_effect=AssertionError("no model call"))
    # The no-reviewer verdict leaves nothing on the task's record for the card.
    _, _ = _coach(tmp_path)
    path = build_review.write_feature_notes(FEATURE_ID, ["TASK-ER-001"], tmp_path, last_look=last_look)

    assert json.loads(path.read_text())["notes"] == []
    last_look.assert_not_called()


# ---------------------------------------------------------------------------
# The review's copy of the code
# ---------------------------------------------------------------------------


def test_the_review_s_copy_is_a_separate_repository_at_the_same_commit(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    _git(worktree, "checkout", "-q", "-b", "autobuild/FEAT-ER1")
    _write(worktree, "src/app.py", "print('built')\n")
    head = _commit(worktree, "a task's checkpoint")
    _write(worktree, "uncommitted.txt", "not part of the copy\n")
    (tmp_path / "copy").mkdir()

    code = end_review._copy_of(worktree, tmp_path / "copy")

    assert _git(code, "rev-parse", "HEAD") == head
    assert _git(code, "rev-parse", "--abbrev-ref", "HEAD") == "autobuild/FEAT-ER1"
    assert _git(code, "merge-base", "--is-ancestor", base, "HEAD") == ""
    assert (code / "src/app.py").read_text() == "print('built')\n"
    assert not (code / "uncommitted.txt").exists()
    assert (code / ".git").is_dir(), "its own repository, not a worktree linked to the build's"
    assert _git(code, "status", "--porcelain") == ""
    assert not (tmp_path / "copy" / "history.bundle").exists()


def test_one_review_runs_in_the_copy_with_the_request_and_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/app.py", "print('built')\n")
    _commit(worktree, "a task's checkpoint")
    seen: Dict[str, Any] = {}

    async def _session(self, feature_id, round_number, prompt, seconds, grace_seconds):
        seen.update(cwd=Path(self.worktree_path), prompt=prompt, seconds=seconds, grace=grace_seconds,
                    files=(Path(self.worktree_path) / "src/app.py").exists())
        return "NO FAULTS"

    monkeypatch.setattr(AgentInvoker, "invoke_end_review", _session)
    orchestrator = SimpleNamespace(sdk_timeout=None, timeout_multiplier=1.0, model=None, coach_model=None,
                                   _emitter=None)

    reviewed = _REAL_REVIEW_ONCE(orchestrator, _feature(), SimpleNamespace(path=worktree), base,
                                 "Count users per day.", 1, 3600)

    assert reviewed["answer"] == "NO FAULTS"
    assert seen["files"] and seen["cwd"] != worktree
    assert not seen["cwd"].exists(), "the copy is removed afterwards"
    assert (seen["seconds"], seen["grace"]) == (3600, end_review.ANSWER_GRACE_SECONDS)
    assert "## The whole request\n\nCount users per day." in seen["prompt"]
    assert "+print('built')" in seen["prompt"]
    assert "FAULT path/to/file.ext:LINE :: what goes wrong :: how to trigger it" in seen["prompt"]


# ---------------------------------------------------------------------------
# The rounds
# ---------------------------------------------------------------------------


class _Builder:
    """Stands in for the builder's repair turn: commits a change, says whether it succeeded."""

    def __init__(self, worktree: Path, succeed: bool = True) -> None:
        self.worktree = worktree
        self.succeed = succeed
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, wave, task_ids, feature, worktree, seed_feedback=None, attempt=0):
        self.calls.append({"wave": wave, "tasks": list(task_ids), "feedback": seed_feedback, "attempt": attempt})
        _write(self.worktree, f"repair-{len(self.calls)}.txt", "fixed\n")
        _commit(self.worktree, f"repair {len(self.calls)}")
        for task in feature.tasks:
            if task.id in task_ids:
                task.status = "completed" if self.succeed else "failed"
        return WaveExecutionResult(wave_number=wave, task_ids=list(task_ids), results=[],
                                   all_succeeded=self.succeed)


def _orchestrator(repo_root: Path, worktree: Path, builder: Optional[_Builder] = None, resume: bool = False):
    return SimpleNamespace(repo_root=repo_root, resume=resume, fresh=False,
                           _execute_wave=builder or _Builder(worktree))


def _answers(monkeypatch: pytest.MonkeyPatch, answers: List[Any]) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def _fake(orchestrator, feature, worktree, base, request, round_number, seconds):
        seen.append({"round": round_number, "request": request, "seconds": seconds})
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return {"answer": answer, "seconds": 1.0, "prompt_chars": 10}

    monkeypatch.setattr(end_review, "_review_once", _fake)
    return seen


FAULT = "FAULT src/app.py:3 :: the count is off by one :: GET /count after adding a user"


def _record(repo_root: Path) -> Dict[str, Any]:
    return json.loads((end_review.record_dir(repo_root, FEATURE_ID) / "end_review.json").read_text())


def test_no_faults_ends_after_one_review_with_no_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder(worktree)
    seen = _answers(monkeypatch, ["NO FAULTS"])

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert len(seen) == 1 and seen[0]["seconds"] == end_review.DEFAULT_REVIEW_SECONDS
    assert builder.calls == []
    out = end_review.record_dir(tmp_path / "main", FEATURE_ID)
    record = _record(tmp_path / "main")
    assert record["status"] == "finished"
    assert record["request"]["source"] == "feature file"
    assert record["pre_commit"] == (out / "pre_commit.txt").read_text().strip() == _git(worktree, "rev-parse", "HEAD")
    assert [r["faults"] for r in record["rounds"]] == [[]]
    assert (out / "review-1-answer.txt").read_text() == "NO FAULTS"


def test_at_most_two_repair_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder(worktree)
    seen = _answers(monkeypatch, [FAULT, FAULT, FAULT])
    wave_results: List[Any] = []
    feature = _feature()

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), feature,
                              SimpleNamespace(path=worktree), wave_results)

    assert [s["round"] for s in seen] == [1, 2]
    assert [(c["wave"], c["tasks"], c["attempt"]) for c in builder.calls] == [
        (1, ["TASK-ER-002"], end_review.REPAIR_ATTEMPT + 1),
        (1, ["TASK-ER-002"], end_review.REPAIR_ATTEMPT + 2),
    ]
    assert "src/app.py:3: the count is off by one" in builder.calls[0]["feedback"]
    assert len(wave_results) == 2
    record = _record(tmp_path / "main")
    assert record["status"] == "finished"
    assert [r["repair"]["succeeded"] for r in record["rounds"]] == [True, True]
    assert record["last_commit"] == _git(worktree, "rev-parse", "HEAD")
    out = end_review.record_dir(tmp_path / "main", FEATURE_ID)
    assert sorted(p.name for p in out.iterdir()) == [
        "end_review.json", "pre_commit.txt", "repair-1-feedback.txt", "repair-2-feedback.txt",
        "review-1-answer.txt", "review-2-answer.txt",
    ]


class _Builder2(_Builder):
    """A builder whose repair turns succeed or fail in the order given."""

    def __init__(self, worktree: Path, outcomes: List[bool]) -> None:
        super().__init__(worktree)
        self.outcomes = outcomes

    def __call__(self, *args, **kwargs):
        self.succeed = self.outcomes.pop(0)
        return super().__call__(*args, **kwargs)


def test_a_failed_repair_repaired_again_leaves_only_the_latest_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder2(worktree, [False, True])
    _answers(monkeypatch, [FAULT, FAULT])
    earlier = WaveExecutionResult(wave_number=1, task_ids=["TASK-ER-001", "TASK-ER-002"], results=[],
                                  all_succeeded=True)
    wave_results: List[Any] = [earlier]

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), wave_results)

    assert len(wave_results) == 2 and wave_results[0] is earlier
    assert wave_results[1].all_succeeded is True
    assert [r["repair"]["succeeded"] for r in _record(tmp_path / "main")["rounds"]] == [False, True]


def test_a_failed_repair_not_repaired_again_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder2(worktree, [False])
    _answers(monkeypatch, [FAULT, "NO FAULTS"])
    wave_results: List[Any] = []

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), wave_results)

    assert [r.all_succeeded for r in wave_results] == [False]


def test_a_repair_then_no_faults_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder(worktree)
    seen = _answers(monkeypatch, [FAULT, "NO FAULTS"])

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert [s["round"] for s in seen] == [1, 2]
    assert len(builder.calls) == 1
    assert [bool(r.get("repair")) for r in _record(tmp_path / "main")["rounds"]] == [True, False]


def test_a_review_that_fails_repairs_nothing_and_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder(worktree)
    _answers(monkeypatch, [TimeoutError("the review ran out of time")])

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert builder.calls == []
    record = _record(tmp_path / "main")
    assert record["rounds"][0]["error"].startswith("TimeoutError")
    assert record["status"] == "finished"


def test_skipped_when_a_task_did_not_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder(worktree)
    seen = _answers(monkeypatch, [FAULT])

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder),
                              _feature(statuses=["completed", "failed"]), SimpleNamespace(path=worktree), [])

    assert seen == [] and builder.calls == []
    assert _record(tmp_path / "main")["status"].startswith("skipped: not every task completed")


def test_the_request_found_is_the_one_reviewed_and_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    _write(worktree, f"feature_spec_inputs/{CORRELATION}.md", "Count users per day, please.\n")
    _commit(worktree, f"planning: feature plan {FEATURE_ID} for {CORRELATION} (Lane B 008)")
    seen = _answers(monkeypatch, ["NO FAULTS"])

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert seen[0]["request"] == "Count users per day, please.\n"
    assert _record(tmp_path / "main")["request"]["source"] == "planning commit"


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


def test_a_resumed_build_carries_on_with_the_same_two_round_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    main = tmp_path / "main"

    class _Interrupted(BaseException):
        """What a killed process looks like to the code after it: nothing more runs."""

    builder = _Builder(worktree)
    # First run: review 1 finds a fault, repair 1 completes, then the build is stopped during review 2.
    _answers(monkeypatch, [FAULT, _Interrupted()])
    with pytest.raises(_Interrupted):
        end_review.run_end_review(_orchestrator(main, worktree, builder), _feature(),
                                  SimpleNamespace(path=worktree), [])
    first = _record(main)
    pre_commit = first["pre_commit"]
    assert first["status"] == "running"
    assert len(first["rounds"]) == 2 and first["rounds"][0]["repair"]["succeeded"] is True
    assert not first["rounds"][1].get("reviewed")

    # Resumed: review 2 runs (not review 1 again), its repair is the last one.
    seen = _answers(monkeypatch, [FAULT, FAULT])
    end_review.run_end_review(_orchestrator(main, worktree, builder, resume=True), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert [s["round"] for s in seen] == [2]
    assert len(builder.calls) == 2
    record = _record(main)
    assert record["status"] == "finished" and record["resumed"] == 1
    assert record["pre_commit"] == pre_commit
    assert (end_review.record_dir(main, FEATURE_ID) / "review-1-answer.txt").exists()

    # Resumed again after it finished: nothing more runs.
    seen = _answers(monkeypatch, [FAULT])
    end_review.run_end_review(_orchestrator(main, worktree, builder, resume=True), _feature(),
                              SimpleNamespace(path=worktree), [])
    assert seen == [] and len(builder.calls) == 2


def test_a_build_that_is_not_resumed_starts_a_new_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    main = tmp_path / "main"
    _answers(monkeypatch, [FAULT, FAULT])
    end_review.run_end_review(_orchestrator(main, worktree), _feature(), SimpleNamespace(path=worktree), [])
    assert _record(main)["status"] == "finished"

    seen = _answers(monkeypatch, ["NO FAULTS"])
    end_review.run_end_review(_orchestrator(main, worktree), _feature(), SimpleNamespace(path=worktree), [])

    assert [s["round"] for s in seen] == [1]
    assert len(_record(main)["rounds"]) == 1
    out = end_review.record_dir(main, FEATURE_ID)
    assert not (out / "review-2-answer.txt").exists() and not (out / "repair-1-feedback.txt").exists()


def test_a_resume_onto_different_code_starts_a_new_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    main = tmp_path / "main"
    _answers(monkeypatch, [FAULT, FAULT])
    end_review.run_end_review(_orchestrator(main, worktree), _feature(), SimpleNamespace(path=worktree), [])

    other = _repo(tmp_path / "other")  # a new worktree: the earlier record's commits are not in it
    seen = _answers(monkeypatch, ["NO FAULTS"])
    end_review.run_end_review(_orchestrator(main, other, resume=True), _feature(), SimpleNamespace(path=other), [])

    assert [s["round"] for s in seen] == [1]
    assert _record(main)["pre_commit"] == _git(other, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# Where the end review sits in the build
# ---------------------------------------------------------------------------


def _orchestrate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, specific_task: Optional[str] = None):
    from guardkit.orchestrator.feature_orchestrator import FeatureOrchestrator

    orchestrator = FeatureOrchestrator.__new__(FeatureOrchestrator)
    feature, worktree = _feature(), SimpleNamespace(path=tmp_path)
    order: List[Any] = []
    orchestrator._setup_phase = lambda fid, base: (feature, worktree)  # type: ignore[method-assign]
    orchestrator._pinned_feature_branch = lambda wt: "autobuild/x"  # type: ignore[method-assign]
    orchestrator._wave_phase = lambda f, w, feature_check=True: order.append(("waves", feature_check)) or []  # type: ignore[method-assign]
    orchestrator._execute_single_task = lambda f, w, t: order.append(("one task", t)) or []  # type: ignore[method-assign]
    orchestrator._run_feature_check = lambda f, w, r: order.append("feature check")  # type: ignore[method-assign]
    orchestrator._finalize_phase = lambda f, r, w: order.append("finish") or SimpleNamespace(  # type: ignore[method-assign]
        status="completed", tasks_completed=2, total_tasks=2)
    monkeypatch.setattr(end_review, "run_end_review", lambda *a: order.append("end review"))
    orchestrator.orchestrate(FEATURE_ID, specific_task=specific_task)
    return order


def test_the_end_review_runs_after_the_waves_and_before_the_feature_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _orchestrate(tmp_path, monkeypatch) == [("waves", False), "end review", "feature check", "finish"]


def test_with_the_per_task_reviewer_back_the_build_is_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(end_review.PER_TASK_REVIEW_ENV, "1")

    assert _orchestrate(tmp_path, monkeypatch) == [("waves", True), "finish"]


def test_a_single_task_run_has_no_end_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _orchestrate(tmp_path, monkeypatch, specific_task="TASK-ER-001") == [("one task", "TASK-ER-001"), "finish"]


def test_repair_1_fails_repair_2_succeeds_and_the_feature_check_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex, 12 November 2026: a superseded failed repair must not let the build finish
    without its whole-feature check. Repair 1 fails, repair 2 succeeds but leaves the
    feature broken: the check runs, fails, and the build does not complete."""
    from tests.orchestrator.test_feature_check import (
        _common_patches,
        _declaration,
        _make_feature,
        _make_orchestrator,
        _make_project,
        _make_worktree,
        _receipt,
        _WaveRecorder,
    )
    from guardkit.orchestrator.task_work_scope import register_fresh_checkout

    monkeypatch.setenv("GUARDKIT_FEATURE_CHECK_MAX_RETRIES", "0")
    repo_root, worktree_path = _make_project(tmp_path, declaration=_declaration("sh qa/feature-check.sh"))
    _write(worktree_path, "THE_FEATURE_IS_FIXED", "yes\n")
    _commit(worktree_path, "the finished feature")
    register_fresh_checkout(worktree_path, "HEAD")
    feature = _make_feature(worktree_path)
    feature.feature_files = []

    def _break(_index: int) -> None:
        (worktree_path / "THE_FEATURE_IS_FIXED").unlink(missing_ok=True)

    recorder = _WaveRecorder(worktree_path, on_reentry=_break)
    calls = {"n": 0}

    def _builder(wave_number, task_ids, feature_obj, worktree, seed_feedback=None, attempt=0):
        result = recorder(wave_number, task_ids, feature_obj, worktree, seed_feedback=seed_feedback,
                          attempt=attempt)
        calls["n"] += 1
        if calls["n"] == 2:  # the first repair turn fails
            for task in feature_obj.tasks:
                if task.id in task_ids:
                    task.status = "failed"
            return result.__class__(wave_number=wave_number, task_ids=list(task_ids),
                                    results=result.results, all_succeeded=False)
        return result

    _answers(monkeypatch, [FAULT, FAULT])
    orchestrator = _make_orchestrator(repo_root)
    worktree = _make_worktree(worktree_path)
    with ExitStack() as stack:
        for cm in _common_patches(orchestrator):
            stack.enter_context(cm)
        stack.enter_context(patch.object(orchestrator, "_execute_wave", side_effect=_builder))
        stack.enter_context(patch.object(orchestrator, "_display_summary"))
        stack.enter_context(patch.object(orchestrator, "_setup_phase", return_value=(feature, worktree)))
        result = orchestrator.orchestrate("FEAT-TEST")

    assert calls["n"] == 3, "the wave, then two repair turns"
    assert feature.tasks[0].status == "completed", "the second repair succeeded"
    assert _receipt(worktree_path)["status"] == "failed", "the whole-feature check ran on the repaired code"
    assert result.status == "failed"


def test_a_repair_that_breaks_the_feature_check_fails_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole-feature check runs on the repaired code, so a repair that breaks it is not merged."""
    from tests.orchestrator.test_feature_check import (
        _common_patches,
        _declaration,
        _make_feature,
        _make_orchestrator,
        _make_project,
        _make_worktree,
        _receipt,
        _WaveRecorder,
    )
    from guardkit.orchestrator.task_work_scope import register_fresh_checkout

    monkeypatch.setenv("GUARDKIT_FEATURE_CHECK_MAX_RETRIES", "0")
    repo_root, worktree_path = _make_project(tmp_path, declaration=_declaration("sh qa/feature-check.sh"))
    # The feature works when the tasks finish: the project's check passes on it.
    _write(worktree_path, "THE_FEATURE_IS_FIXED", "yes\n")
    _commit(worktree_path, "the finished feature")
    register_fresh_checkout(worktree_path, "HEAD")
    feature = _make_feature(worktree_path)
    feature.feature_files = []

    def _break(_index: int) -> None:
        (worktree_path / "THE_FEATURE_IS_FIXED").unlink(missing_ok=True)

    recorder = _WaveRecorder(worktree_path, on_reentry=_break)
    _answers(monkeypatch, [FAULT, "NO FAULTS"])
    orchestrator = _make_orchestrator(repo_root)
    worktree = _make_worktree(worktree_path)
    with ExitStack() as stack:
        for cm in _common_patches(orchestrator):
            stack.enter_context(cm)
        stack.enter_context(patch.object(orchestrator, "_execute_wave", side_effect=recorder))
        stack.enter_context(patch.object(orchestrator, "_display_summary"))
        stack.enter_context(patch.object(orchestrator, "_setup_phase", return_value=(feature, worktree)))
        result = orchestrator.orchestrate("FEAT-TEST")

    assert recorder.feedback[0] is None, "the wave ran as usual"
    assert recorder.feedback[1].startswith("The finished feature was reviewed as a whole")
    assert _receipt(worktree_path)["status"] == "failed"
    assert result.status == "failed"


def test_end_review_calls_reach_the_call_record_as_a_named_specialist(tmp_path: Path) -> None:
    """The end review's model calls are recorded (15 November 2026: they were labelled
    ``end_review``, which the call record's role list refuses, so each one was dropped with a
    warning and the review's tokens and time never reached the record)."""
    invoker = AgentInvoker(worktree_path=tmp_path, max_turns_per_agent=1, sdk_timeout_seconds=10)
    emitted: List[Any] = []

    class _Emitter:
        async def emit(self, event: Any) -> None:
            emitted.append(event)

    invoker._emitter = _Emitter()

    async def _session(**kwargs: Any) -> None:
        # What _invoke_with_role does with these labels when the call ends.
        invoker._emit_llm_call_event(
            agent_type=kwargs["event_role"], model=None, latency_ms=1.0, response_messages=[],
            status="ok", error=None, task_id=kwargs["task_id"],
            agent_name=kwargs.get("event_agent_name"),
        )
        await asyncio.sleep(0)
        return None

    with patch.object(invoker, "_invoke_with_role", side_effect=_session):
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "review the feature", 60, 5))

    assert [(e.agent_role, e.agent_name, e.task_id) for e in emitted] == [
        ("specialist", "end_review", FEATURE_ID)
    ]


# --- the code that merges was not reviewed (23 November 2026) ------------------------------------
# ai-transition docs/designs/end-review-refused-call-2026-11-23.md: FEAT-D925 and FEAT-B15C merged
# after a refused model call stopped their reviews, with records saying only "finished".

REFUSED = RuntimeError(
    "AgentInvocationError: SDK invocation failed for coach (LangGraphHarnessError): Error code: 400 - "
    "string argument should contain only ASCII characters"
)


def test_a_refused_review_says_the_feature_was_not_reviewed_and_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    orchestrator = _orchestrator(tmp_path / "main", worktree)
    _answers(monkeypatch, [REFUSED])

    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])

    record = _record(tmp_path / "main")
    reason = ("the finished feature was not reviewed as a whole, because the model server refused "
              "one of its calls")
    assert record["status"] == "finished"  # a resumed build still does not review again
    assert record["not_reviewed"] == reason
    # The card (5 December 2026): no review read the feature, and why.
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))
    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={})
    assert found["reviewed"] is False
    assert found["sentence"].startswith(
        "Not reviewed: no review has read this feature, because the model server refused one of its calls."
    )


def test_a_round_two_that_cannot_run_says_the_repair_was_not_reviewed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    orchestrator = _orchestrator(tmp_path / "main", worktree)
    _answers(monkeypatch, [FAULT, TimeoutError("out of time")])

    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])

    assert _record(tmp_path / "main")["not_reviewed"] == (
        "the repaired code was not reviewed again, because it ran out of time"
    )
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))
    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={})
    assert "the repair after the end review's first round (the review after it ran out of time)" in found["sentence"]


def test_a_last_repair_after_the_last_round_is_left_to_the_card_s_own_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 24 November 2026: Go FEAT-63E9, TypeScript FEAT-3CCF and Python FEAT-C62E merged with a
    # second repair no review looked at, and the card said nothing. Since 5 December 2026 the
    # card's sentence about it comes from end_review.unreviewed (tests below), which compares
    # the commit each review copied with the commit offered; the record keeps those commits.
    worktree = _repo(tmp_path / "wt")
    orchestrator = _orchestrator(tmp_path / "main", worktree)
    seen = _answers(monkeypatch, [FAULT, FAULT, FAULT])
    start = _git(worktree, "rev-parse", "HEAD")

    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])

    record = _record(tmp_path / "main")
    assert len(seen) == end_review.REPAIR_ROUNDS  # no third review was asked for
    assert record["status"] == "finished"
    assert "not_reviewed" not in record
    assert [r["reviewed_commit"] for r in record["rounds"]] == [
        start, record["rounds"][0]["repair"]["after_commit"]]
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))
    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={})
    assert "the repair after the end review's second and last round" in found["sentence"]


def test_a_repair_that_the_next_round_passes_has_no_not_reviewed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    orchestrator = _orchestrator(tmp_path / "main", worktree)
    _answers(monkeypatch, [FAULT, "NO FAULTS"])

    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])

    assert "not_reviewed" not in _record(tmp_path / "main")
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))
    assert end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={}) is None


def test_a_review_that_answers_has_no_not_reviewed_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    orchestrator = _orchestrator(tmp_path / "main", worktree)
    _answers(monkeypatch, ["NO FAULTS"])

    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])

    assert "not_reviewed" not in _record(tmp_path / "main")
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))
    assert end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={}) is None


def test_a_skipped_review_has_no_not_reviewed_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    orchestrator = _orchestrator(tmp_path / "main", worktree)
    _answers(monkeypatch, [])

    end_review.run_end_review(orchestrator, _feature(statuses=["completed", "failed"]),
                              SimpleNamespace(path=worktree), [])

    assert "not_reviewed" not in _record(tmp_path / "main")
    # The card (5 December 2026): the approved part says no review read it.
    head = _git(worktree, "rev-parse", "HEAD")
    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={})
    assert found["sentence"].startswith(
        "Not reviewed: no review has read this code. The end review reads a feature only when every "
        "task has finished, and here a task failed."
    )


# --- the tools match the instructions, and the review knows its time (24 November 2026) ----------
# ai-transition docs/designs/end-review-time-2026-11-24.md, arm 2: the prompt said to write stubs
# under /tmp, which the file tool refuses; the shell stops what a command leaves running, which the
# prompt did not say; the review was never told the time left; and a round stopped by the clock lost
# every fault it had found.


def test_the_copy_has_a_scratch_folder_that_git_there_ignores(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    (tmp_path / "copy").mkdir()

    code = end_review._copy_of(worktree, tmp_path / "copy")

    scratch = code / end_review.SCRATCH_FOLDER
    assert scratch.is_dir()
    (scratch / "stub.mjs").write_text("// a stub\n")
    (scratch / end_review.FINDINGS_FILE).write_text(FAULT + "\n")
    assert _git(code, "status", "--porcelain") == ""
    # Only the top-level folder is ignored: a project folder of the same name deeper down is not.
    _write(code, "src/.review-scratch/kept.txt", "x\n")
    assert _git(code, "status", "--porcelain") == "?? src/"


def test_the_prompt_names_the_scratch_folder_the_shell_rule_the_time_and_the_findings_file() -> None:
    prompt = end_review.build_prompt(_feature(), "Count users per day.", "## The change", 1)

    assert "/tmp" not in prompt
    assert "in the folder `.review-scratch/` at the top of this copy" in prompt
    assert "never report a fault in it" in prompt
    assert "Your shell stops anything a command leaves running" in prompt
    assert "as soon as that command returns" in prompt
    assert "start a stub and the call that uses it in the same command" in prompt
    assert "Use the time you have to check the feature thoroughly" in prompt
    assert "In the last ten minutes before your tool use stops, each tool result ends with the minutes left" in prompt
    assert "plan your work to fit the time" not in prompt
    assert "append its line" in prompt and "`.review-scratch/findings.txt`" in prompt
    assert "Your final answer must still list every fault" in prompt
    # The answer's form is unchanged and still last.
    assert prompt.rstrip().endswith("Do not write any other lines after the list.")


# --- a screen the request names is opened as a new user meets it (12 December 2026) -----------------------
# ai-transition docs/designs/end-review-first-visit-2026-12-12.md: FEAT-75D2 merged with its ask button covered on a
# first visit; the review that missed it never pressed the button with a real click, the one that caught it did.


def test_the_prompt_asks_for_a_first_visit_and_a_real_click_where_the_request_names_a_screen() -> None:
    prompt = end_review.build_prompt(_feature(), "Count users per day.", "## The change", 1)

    assert prompt.count(end_review.FIRST_VISIT) == 1
    assert end_review.FIRST_VISIT.startswith("Where the request names a screen and a control a person uses on it")
    # The state a new user is in when the control is first offered: what the screen needs first (a profile,
    # say) is set up, but the feature itself has never run. FEAT-75D2's round 2 opened the screen with
    # nothing set up, where the button is not shown at all.
    assert "a fresh start where the feature has never run" in end_review.FIRST_VISIT
    assert "set up with only what must exist before the control is shown" in end_review.FIRST_VISIT
    assert "the same tool and set-up the project's own screen tests use" in end_review.FIRST_VISIT
    assert "fails if anything covers or disables it, never a dispatched event or a direct call" in end_review.FIRST_VISIT
    # One sentence, naming no tool or framework.
    assert end_review.FIRST_VISIT.count(". ") == 0 and end_review.FIRST_VISIT.endswith(".")
    for name in ("playwright", "cypress", "selenium", "puppeteer", "chromium", "react", "flutter"):
        assert name not in end_review.FIRST_VISIT.lower()
    # It sits after the shell rule (a browser and the product it opens start in one command) and before the time.
    assert (prompt.index("to use in a later command.") < prompt.index(end_review.FIRST_VISIT)
            < prompt.index("Use the time you have"))
    # Round 2 gets it too, and the answer's form is unchanged and still last.
    assert end_review.FIRST_VISIT in end_review.build_prompt(_feature(), "Count users per day.", "## The change", 2)
    assert prompt.rstrip().endswith("Do not write any other lines after the list.")


def _stopped_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, findings: Optional[str],
                    ends: Any) -> Dict[str, Any]:
    """One real ``_review_once`` whose model session writes ``findings`` to its findings file
    (``None`` = writes none), then ends with ``ends``: an exception to raise, or an answer."""
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/app.py", "print('built')\n")
    _commit(worktree, "a task's checkpoint")
    seen: Dict[str, Any] = {}

    async def _session(self, feature_id, round_number, prompt, seconds, grace_seconds):
        seen["cwd"] = Path(self.worktree_path)
        if findings is not None:
            (seen["cwd"] / end_review.SCRATCH_FOLDER / end_review.FINDINGS_FILE).write_text(findings)
        if isinstance(ends, BaseException):
            raise ends
        return ends

    monkeypatch.setattr(AgentInvoker, "invoke_end_review", _session)
    orchestrator = SimpleNamespace(sdk_timeout=None, timeout_multiplier=1.0, model=None, coach_model=None,
                                   _emitter=None)
    try:
        return _REAL_REVIEW_ONCE(orchestrator, _feature(), SimpleNamespace(path=worktree), base,
                                 "Count users per day.", 1, 3600)
    finally:
        assert not seen["cwd"].exists(), "the copy is removed afterwards"


SECOND = "FAULT src/app.py:9 :: an empty name is accepted :: POST /users with name ''"


def test_a_review_stopped_by_the_clock_keeps_the_faults_in_its_findings_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from guardkit.orchestrator.exceptions import SDKTimeoutError

    findings = f"checked the count\n{FAULT}\n  {SECOND}\nnot a fault line\n{FAULT}\n"
    reviewed = _stopped_review(tmp_path, monkeypatch, findings,
                               SDKTimeoutError("Agent invocation exceeded 3900s timeout"))

    assert reviewed["answer"].splitlines() == [FAULT, SECOND]  # fault lines only, once each
    assert reviewed["faults_from"] == "findings file"
    assert reviewed["stopped_without_answer"].startswith("SDKTimeoutError: Agent invocation exceeded")
    assert len(end_review.parse_faults(reviewed["answer"])) == 2


def test_a_review_with_an_empty_answer_keeps_the_faults_in_its_findings_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = _stopped_review(tmp_path, monkeypatch, FAULT + "\n", None)

    assert reviewed["answer"] == FAULT
    assert reviewed["faults_from"] == "findings file"
    assert reviewed["stopped_without_answer"] == "the review gave no answer"


def test_with_no_fault_in_the_findings_file_a_stopped_review_fails_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for findings in (None, "nothing confirmed yet\n"):
        with pytest.raises(TimeoutError):
            _stopped_review(tmp_path / str(findings is None), monkeypatch, findings, TimeoutError("late"))
    reviewed = _stopped_review(tmp_path / "empty", monkeypatch, None, None)
    assert reviewed["answer"] is None and "faults_from" not in reviewed


def test_an_answer_wins_over_the_findings_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reviewed = _stopped_review(tmp_path, monkeypatch, f"{FAULT}\n{SECOND}\n", SECOND)

    assert reviewed["answer"] == SECOND
    assert "faults_from" not in reviewed


def test_faults_from_the_findings_file_are_repaired_and_the_record_says_where_they_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    builder = _Builder(worktree)
    rounds = iter([
        {"answer": FAULT, "faults_from": "findings file", "stopped_without_answer": "SDKTimeoutError: late",
         "seconds": 3900.0, "prompt_chars": 10},
        {"answer": "NO FAULTS", "seconds": 1.0, "prompt_chars": 10},
    ])
    monkeypatch.setattr(end_review, "_review_once", lambda *args, **kwargs: next(rounds))

    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    record = _record(tmp_path / "main")
    first, second = record["rounds"]
    assert first["faults"] == end_review.parse_faults(FAULT)
    assert first["faults_from"] == "findings file"
    assert first["stopped_without_answer"] == "SDKTimeoutError: late"
    assert first["answered"] is False and first["reviewed"] is True
    assert len(builder.calls) == 1 and FAULT.split(" :: ")[1] in builder.calls[0]["feedback"]
    assert second["answered"] is True and "faults_from" not in second
    assert record["status"] == "finished" and "not_reviewed" not in record


def test_the_end_review_asks_for_the_harness_clock(tmp_path: Path) -> None:
    invoker = AgentInvoker(worktree_path=tmp_path, max_turns_per_agent=1, sdk_timeout_seconds=10)
    with patch.object(invoker, "_invoke_with_role", return_value=None) as invoke:
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "review the feature", 60, 5))
    assert invoke.call_args.kwargs["review_clock"] is True


def test_the_clock_reaches_the_real_harness_for_the_end_review_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real invoker and selector to guardkitfactory's harness, stopped once it is
    built: the end review's harness has the clock; another reviewer's call through the same
    invoker does not."""
    factory = pytest.importorskip("guardkitfactory.harness")
    from guardkit.orchestrator.harness import selector
    from tests.conftest import M0_FLEET_SEAT

    built: List[Any] = []

    class _Stop(Exception):
        pass

    class _Recording(factory.LangGraphHarness):  # type: ignore[name-defined, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self.review_clock)
            raise _Stop()

    monkeypatch.setattr(factory, "LangGraphHarness", _Recording)
    monkeypatch.setattr(selector, "_AUTO_DCODE_PROFILE", None)
    monkeypatch.setenv("GUARDKIT_HARNESS", "langgraph")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    worktree = _repo(tmp_path / "wt")
    invoker = AgentInvoker(worktree_path=worktree, max_turns_per_agent=1, sdk_timeout_seconds=60,
                           model_name=M0_FLEET_SEAT)

    with pytest.raises(Exception):  # noqa: B017 - stopped on purpose once the harness is built
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "review the feature", 60, 5))
    with pytest.raises(Exception):  # noqa: B017
        asyncio.run(invoker._invoke_with_role(
            prompt="x", agent_type="coach", allowed_tools=["Read", "Write", "Bash"],
            permission_mode="bypassPermissions", task_id="TASK-ER-001", turn=1))

    assert built == [True, False]


# --- what no review read, for the merge card (5 December 2026) -----------------------------------
# ai-transition docs/designs/merge-card-late-fixes-2026-12-05.md: 25 of 65 merged builds carried
# commits no review read (the end review's last repair, and repairs after the root check or the
# whole-feature check failed); the card said nothing in 7 and too little in 5.


def _private(worktree: Path, root_runs: List[Dict[str, Any]], attempts: List[Dict[str, Any]],
             feature_status: str = "passed") -> None:
    """The root check's and the whole-feature check's records, where the build writes them."""
    folder = worktree / ".guardkit" / "autobuild-private"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "root_check.json").write_text(json.dumps({"feature_id": FEATURE_ID, "runs": root_runs}))
    (folder / "feature_check.json").write_text(
        json.dumps({"feature": FEATURE_ID, "status": feature_status, "attempts": attempts}))


def _passed_at(commit: str, ran_at: str = "2026-12-05T10:00:00") -> tuple:
    return ([{"run": 1, "status": "passed", "candidate_sha": commit, "ran_at": ran_at, "repair": None}],
            [{"attempt": 1, "candidate_sha": commit, "passed": True, "outcome": "passed", "ran_at": ran_at + ".5"}])


def test_two_rounds_with_faults_name_the_end_review_s_last_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, FAULT])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])
    record = _record(tmp_path / "main")
    reviewed = record["rounds"][1]["reviewed_commit"]
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))

    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={})

    assert found["from"] == reviewed and found["to"] == head
    assert found["commits"] == [head] and found["files"] == ["repair-2.txt"]
    assert [s["kind"] for s in found["steps"]] == [end_review.END_REVIEW_REPAIR]
    assert found["unexplained_commits"] == []
    assert found["sentence"] == (
        "Not reviewed: 1 file changed after the end review last read this feature. One repair made the "
        "changes: the repair after the end review's second and last round. The project's full check and "
        "its check of the finished feature then passed, but no review has read the changes. The files: "
        f"repair-2.txt. Commits {reviewed[:8]} to {head[:8]}."
    )


def test_the_recorded_review_commits_agree_with_those_worked_out_for_older_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The records check can only exercise the older shape; on an ordinary build the two agree.
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, FAULT])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])
    record = _record(tmp_path / "main")
    older = {**record, "rounds": [{k: v for k, v in r.items() if k != "reviewed_commit"} for r in record["rounds"]]}

    assert end_review._reviewed_commits(record) == end_review._reviewed_commits(older)
    assert all(end_review._reviewed_commits(record))


def test_a_repair_the_next_round_reviewed_gives_no_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, "NO FAULTS"])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))

    assert end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={}) is None


def _checks_history(worktree: Path) -> tuple:
    """A build whose one review found nothing, then a root check repair and a whole-feature
    repair of two commits. The check records name no commit after a repair: the next check
    run's commit shows it."""
    reviewed = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/lint.py", "x = 1\n")
    root_fix = _commit(worktree, "root check repair")
    _write(worktree, "src/feature.py", "a\n")
    first = _commit(worktree, "whole-feature repair, first commit")
    _write(worktree, "src/feature.py", "b\n")
    _write(worktree, "tests/test_feature.py", "ok\n")
    second = _commit(worktree, "whole-feature repair, second commit")
    record = {"feature": FEATURE_ID, "status": "finished", "pre_commit": reviewed,
              "rounds": [{"round": 1, "reviewed": True, "faults": []}]}
    root_runs = [
        {"run": 1, "status": "failed", "candidate_sha": reviewed, "ran_at": "2026-12-05T10:00:00",
         "repair": {"task": "TASK-ER-002", "succeeded": True}},
        {"run": 2, "status": "passed", "candidate_sha": root_fix, "ran_at": "2026-12-05T11:00:00", "repair": None},
        {"run": 3, "status": "passed", "candidate_sha": second, "ran_at": "2026-12-05T13:00:00", "repair": None},
    ]
    attempts = [
        {"attempt": 1, "candidate_sha": root_fix, "passed": False, "outcome": "failed",
         "ran_at": "2026-12-05T11:30:00"},
        {"attempt": 2, "candidate_sha": second, "passed": True, "outcome": "passed", "ran_at": "2026-12-05T13:30:00"},
    ]
    return record, root_runs, attempts, reviewed, [root_fix, first, second]


def test_a_root_check_repair_and_a_whole_feature_repair_are_each_named_with_their_commits(
    tmp_path: Path
) -> None:
    worktree = _repo(tmp_path / "wt")
    record, root_runs, attempts, reviewed, commits = _checks_history(worktree)

    found = end_review.unreviewed(record, root_runs, attempts, commits[-1], worktree)

    assert found["from"] == reviewed and found["commits"] == commits
    assert [(s["kind"], s["commits"]) for s in found["steps"]] == [
        (end_review.ROOT_CHECK_REPAIR, commits[:1]),
        (end_review.FEATURE_CHECK_REPAIR, commits[1:]),
    ]
    assert found["unexplained_commits"] == []
    assert found["checks_passed"] == [end_review.FULL_CHECK, end_review.FEATURE_CHECK]
    assert found["sentence"] == (
        "Not reviewed: 3 files changed after the end review last read this feature. Two repairs made the "
        "changes: a repair after the project's full check failed, and a repair after the project's check of "
        "the finished feature failed. The project's full check and its check of the finished feature then "
        "passed, but no review has read the changes. The files: src/feature.py, src/lint.py, "
        f"tests/test_feature.py. Commits {reviewed[:8]} to {commits[-1][:8]}."
    )


def test_a_commit_no_build_record_explains_is_counted(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    reviewed = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/stray.py", "x\n")
    stray = _commit(worktree, "a commit no step made")
    record = {"feature": FEATURE_ID, "status": "finished",
              "rounds": [{"round": 1, "reviewed": True, "reviewed_commit": reviewed, "faults": []}]}

    found = end_review.unreviewed(record, *_passed_at(stray), stray, worktree)

    assert found["steps"] == [] and found["unexplained_commits"] == [stray]
    assert found["sentence"].startswith(
        "Not reviewed: 1 file changed after the end review last read this feature. No build record "
        "explains these commits. The project's full check"
    )


def test_a_review_stopped_before_it_answered_still_counts_and_its_repair_says_so(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    reviewed = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/fix.py", "x\n")
    repaired = _commit(worktree, "repair of the faults the review wrote down")
    record = {"feature": FEATURE_ID, "status": "finished", "rounds": [
        {"round": 1, "reviewed": True, "answered": True, "reviewed_commit": "0" * 40, "faults": [{}],
         "repair": {"after_commit": "0" * 40}},
        {"round": 2, "reviewed": True, "answered": False, "faults_from": "findings file",
         "reviewed_commit": reviewed, "faults": [{}], "repair": {"after_commit": repaired}},
    ]}

    found = end_review.unreviewed(record, *_passed_at(repaired), repaired, worktree)

    assert found["from"] == reviewed
    assert ("One repair made the changes: the repair after the end review's second and last round (that "
            "review was stopped before it finished, and the faults it had written down were repaired).") in found["sentence"]


def test_a_round_that_ran_out_of_time_names_the_repair_before_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, TimeoutError("out of time")])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])
    head = _git(worktree, "rev-parse", "HEAD")
    _private(worktree, *_passed_at(head))

    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={})

    assert found["sentence"].startswith(
        "Not reviewed: 1 file changed after the end review last read this feature. One repair made the "
        "changes: the repair after the end review's first round (the review after it ran out of time)."
    )


def _feature_base(worktree: Path, base: str) -> None:
    _write(worktree, f".guardkit/autobuild/{FEATURE_ID}/feature_base.json", json.dumps({"feature_base_commit": base}))


def test_the_approved_part_of_an_unfinished_feature_says_no_review_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/a.py", "a\n")
    _commit(worktree, "task 1")
    _write(worktree, "src/b.py", "b\n")
    approved = _commit(worktree, "task 2")
    _answers(monkeypatch, [])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree),
                              _feature(statuses=["completed", "failed"]), SimpleNamespace(path=worktree), [])
    _feature_base(worktree, base)

    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, approved, env={})

    assert found["reviewed"] is False and found["from"] == base
    assert found["sentence"] == (
        "Not reviewed: no review has read this code. The end review reads a feature only when every task "
        "has finished, and here a task failed. Neither the project's full check nor its check of the finished "
        f"feature ran on it. It changes 2 files in 2 commits ({base[:8]} to {approved[:8]})."
    )


def test_a_finished_feature_whose_end_review_could_not_run_says_why_and_what_the_checks_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FEAT-2A16 (endings row 11): round 1 ran out of time, then both checks ran on the result.
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/a.py", "a\n")
    finished = _commit(worktree, "the feature")
    _answers(monkeypatch, [TimeoutError("out of time")])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])
    _feature_base(worktree, base)
    _private(worktree, *_passed_at(finished))

    found = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, finished, env={})

    assert found["sentence"] == (
        "Not reviewed: no review has read this feature, because the end review ran out of time. It changes "
        f"1 file in 1 commit ({base[:8]} to {finished[:8]}). The project's full check and its check of the "
        "finished feature passed on the result."
    )


def test_an_end_review_the_model_server_refused_says_so_in_the_because_clause(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/a.py", "a\n")
    finished = _commit(worktree, "the feature")
    record = {"feature": FEATURE_ID, "status": "finished",
              "rounds": [{"round": 1, "reviewed": False, "error": "BadRequestError: Error code: 400"}]}

    found = end_review.unreviewed(record, *_passed_at(finished), finished, worktree, base)

    assert found["sentence"].startswith(
        "Not reviewed: no review has read this feature, because the model server refused one of its calls. "
        "It changes 1 file in 1 commit"
    )


@pytest.mark.parametrize("which", ["whole-feature check", "full check"])
def test_a_final_check_that_could_not_run_is_never_said_to_have_failed(tmp_path: Path, which: str) -> None:
    # A whole-feature check that could not run leaves the build's result alone, so a card is still
    # offered; the card must not tell the local judge that the check failed.
    worktree = _repo(tmp_path / "wt")
    reviewed = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/a.py", "a\n")
    head = _commit(worktree, "a late commit")
    record = {"feature": FEATURE_ID, "status": "finished",
              "rounds": [{"round": 1, "reviewed": True, "reviewed_commit": reviewed, "faults": []}]}
    root_runs, attempts = _passed_at(head)
    if which == "whole-feature check":
        attempts = [{**attempts[0], "passed": False, "outcome": "could_not_run"}]
        said = "The project's full check passed on the result. The project's check of the finished feature could not run on the result."
    else:
        root_runs = [{**root_runs[0], "status": "unverified"}]
        said = "The project's full check could not run on the result. The project's check of the finished feature passed on the result."

    found = end_review.unreviewed(record, root_runs, attempts, head, worktree)

    assert f"{said} No review has read the changes." in found["sentence"]
    assert "did not pass" not in found["sentence"]
    assert found["checks_passed"] == [end_review.FULL_CHECK if which == "whole-feature check" else end_review.FEATURE_CHECK]


def test_a_project_with_no_whole_feature_check_is_said_plainly(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    reviewed = _git(worktree, "rev-parse", "HEAD")
    _write(worktree, "src/a.py", "a\n")
    head = _commit(worktree, "a late commit")
    record = {"feature": FEATURE_ID, "status": "finished",
              "rounds": [{"round": 1, "reviewed": True, "reviewed_commit": reviewed, "faults": []}]}

    found = end_review.unreviewed(record, _passed_at(head)[0], [], head, worktree, feature_declared=False)

    assert ("The project's full check passed on the result. This project declares no check of the finished "
            "feature. No review has read the changes.") in found["sentence"]


def test_more_than_twelve_files_are_counted_after_the_twelfth(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    reviewed = _git(worktree, "rev-parse", "HEAD")
    for n in range(14):
        _write(worktree, f"src/f{n:02d}.py", "x\n")
    head = _commit(worktree, "a wide repair")
    record = {"feature": FEATURE_ID, "status": "finished", "pre_commit": reviewed,
              "rounds": [{"round": 1, "reviewed": True, "faults": [], "reviewed_commit": reviewed}]}

    found = end_review.unreviewed(record, *_passed_at(head), head, worktree)

    assert "src/f11.py, and 2 more. Commits" in found["sentence"]
    assert "src/f12.py" not in found["sentence"]


def test_when_the_list_cannot_be_worked_out_the_card_says_so(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    reviewed = _git(worktree, "rev-parse", "HEAD")
    record = {"feature": FEATURE_ID, "status": "finished",
              "rounds": [{"round": 1, "reviewed": True, "reviewed_commit": reviewed, "faults": []}]}

    missing = end_review.unreviewed(record, [], [], "f" * 40, worktree)  # a commit git does not have
    assert missing["sentence"] == end_review.COULD_NOT_WORK_OUT
    assert "git could not list" in missing["error"]

    out = end_review.record_dir(tmp_path / "main", FEATURE_ID)
    out.mkdir(parents=True)
    (out / "end_review.json").write_text("{ not json")
    unreadable = end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, reviewed, env={})
    assert unreadable["sentence"] == end_review.COULD_NOT_WORK_OUT


def test_with_the_per_task_reviewer_back_the_rule_stands_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, FAULT])
    end_review.run_end_review(_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])
    head = _git(worktree, "rev-parse", "HEAD")

    assert end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head,
                                              env={end_review.PER_TASK_REVIEW_ENV: "1"}) is None


def test_without_an_end_review_record_nothing_is_claimed(tmp_path: Path) -> None:
    worktree = _repo(tmp_path / "wt")
    head = _git(worktree, "rev-parse", "HEAD")
    assert end_review.unreviewed_from_records(tmp_path / "main", worktree, FEATURE_ID, head, env={}) is None
    assert end_review.unreviewed(None, [], [], head, worktree) is None


@dataclass
class _Said:
    """One recorded event (the recorder writes a dataclass's fields)."""

    said: str


def test_a_review_cut_off_by_the_clock_keeps_its_model_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5 December 2026: with the recorder on, the review's model record is written in the
    throwaway copy as it runs; before the copy is deleted it moves to the build's own folder in
    the builder's record layout, also when the review was cut off, and a second run of the
    round does not replace the first's."""
    from guardkit.orchestrator import sdk_debug
    from guardkit.orchestrator.exceptions import SDKTimeoutError

    monkeypatch.setenv(sdk_debug.ENV_VAR, "1")
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    repo_root = tmp_path / "repo"
    copies: List[Path] = []

    async def _session(self, feature_id, round_number, prompt, seconds, grace_seconds):
        copies.append(Path(self.worktree_path))
        debug_dir = sdk_debug.preserve_prompt(self.worktree_path, feature_id, round_number, "coach",
                                              prompt, None)
        sdk_debug.preserve_event(debug_dir, _Said(f"looked {len(copies)}"))
        raise SDKTimeoutError("Agent invocation exceeded 3900s timeout")

    monkeypatch.setattr(AgentInvoker, "invoke_end_review", _session)
    orchestrator = SimpleNamespace(sdk_timeout=None, timeout_multiplier=1.0, model=None, coach_model=None,
                                   _emitter=None, repo_root=repo_root)
    for _ in range(2):
        with pytest.raises(SDKTimeoutError):
            _REAL_REVIEW_ONCE(orchestrator, _feature(), SimpleNamespace(path=worktree), base,
                              "Count users per day.", 1, 3600)

    kept = repo_root / ".guardkit" / "autobuild" / FEATURE_ID / "sdk_debug"
    for name, said in (("turn_1", "looked 1"), ("turn_1-2", "looked 2")):
        record = kept / name / "coach"
        assert json.loads((record / "messages.jsonl").read_text())["said"] == said
        assert "## The whole request" in (record / "prompt.txt").read_text()
    assert not any(copy.exists() for copy in copies), "the copies are removed afterwards"


def test_keeping_the_model_record_never_fails_the_review(tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    (copy / "code" / ".guardkit" / "autobuild" / FEATURE_ID / "sdk_debug").mkdir(parents=True)
    # No repo_root: the record cannot be placed, and nothing is raised.
    end_review._keep_model_record(copy, SimpleNamespace(), _feature(), 1)
    assert (copy / "code" / ".guardkit" / "autobuild" / FEATURE_ID / "sdk_debug").is_dir()


# --- settings for one shell: the route (12 December 2026) ----------------------------------------
# ai-transition docs/designs/end-review-model-call-pass-2026-12-12.md: the end review's model-call
# pass gets the whole-feature check's FACTORY_MODEL_URL and FACTORY_MODEL_NAME in its shell alone.
# The invoker forwards them to the selector, which hands them to guardkitfactory's backend.

LOCAL_MODEL_URL = "http://127.0.0.1:9/v1"


def test_the_end_review_session_passes_its_shell_settings_to_the_harness(tmp_path: Path) -> None:
    invoker = AgentInvoker(worktree_path=tmp_path, max_turns_per_agent=1, sdk_timeout_seconds=10)
    settings = {"FACTORY_MODEL_URL": LOCAL_MODEL_URL, "FACTORY_MODEL_NAME": "product-check"}
    with patch.object(invoker, "_invoke_with_role", return_value=None) as invoke:
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "check the model call", 60, 5, shell_settings=settings))
    assert invoke.call_args.kwargs["shell_settings"] == settings
    with patch.object(invoker, "_invoke_with_role", return_value=None) as invoke:
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "review the feature", 60, 5))
    assert invoke.call_args.kwargs["shell_settings"] is None


def test_shell_settings_reach_the_real_shell_of_that_session_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real invoker and selector to guardkitfactory's backend, stopped once the
    harness is built: the session given the settings has the two and no key; another session
    through the same invoker has neither."""
    factory = pytest.importorskip("guardkitfactory.harness")
    from guardkit.orchestrator.harness import selector
    from tests.conftest import M0_FLEET_SEAT

    shells: List[Dict[str, str]] = []

    class _Stop(Exception):
        pass

    class _Recording(factory.LangGraphHarness):  # type: ignore[name-defined, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            shells.append(dict(kwargs["backend"].default._env))
            raise _Stop()

    monkeypatch.setattr(factory, "LangGraphHarness", _Recording)
    monkeypatch.setattr(selector, "_AUTO_DCODE_PROFILE", None)
    monkeypatch.setenv("GUARDKIT_HARNESS", "langgraph")
    monkeypatch.setenv("OPENAI_BASE_URL", LOCAL_MODEL_URL)
    monkeypatch.setenv("OPENAI_API_KEY", "local-fleet-placeholder")
    worktree = _repo(tmp_path / "wt")
    invoker = AgentInvoker(worktree_path=worktree, max_turns_per_agent=1, sdk_timeout_seconds=60,
                           model_name=M0_FLEET_SEAT)
    settings = {"FACTORY_MODEL_URL": LOCAL_MODEL_URL, "FACTORY_MODEL_NAME": "product-check"}

    with pytest.raises(Exception):  # noqa: B017 - stopped on purpose once the harness is built
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "check the model call", 60, 5, shell_settings=settings))
    with pytest.raises(Exception):  # noqa: B017
        asyncio.run(invoker.invoke_end_review(FEATURE_ID, 1, "review the feature", 60, 5))

    given, other = shells
    assert {k: given[k] for k in settings} == settings
    assert "OPENAI_API_KEY" not in given and "OPENAI_BASE_URL" not in given
    assert not set(settings) & set(other)


# --- the model-call pass after each round's review (12 December 2026) ----------------------------
# ai-transition docs/designs/end-review-model-call-pass-2026-12-12.md: FEAT-1E7B merged with a model
# call the local model server refuses ("System message must be at the beginning"). A short pass after
# each round's review makes each new or changed model call once to the real model and reports refused
# calls only; its faults join the round's. The review itself, its prompt and its shell are unchanged.

#: The sentence that found the refused call in 3 of 3 replay runs, kept word for word in the pass.
FOUND_IT = ("Where this change adds or changes a call to the model, make that call once, through the product's "
            "own code, to `$FACTORY_MODEL_URL` as model `$FACTORY_MODEL_NAME` (both are set in your shell) with the "
            "smallest real input, and if the server refuses it or answers with an error, report a fault quoting the "
            "server's own words (from the error the call raises, where the product's own message hides them); do "
            "not judge what the model answers, and make no other call to it.")
REFUSED_CALL = ("FAULT src/assess.py:12 :: the model server refuses the assessment call: \"System message must be at the "
           "beginning\" :: assess one listing through the product's own path")
SETTINGS = {"FACTORY_MODEL_URL": LOCAL_MODEL_URL, "FACTORY_MODEL_NAME": "product-check"}


def _given_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", LOCAL_MODEL_URL)
    monkeypatch.setenv("GUARDKIT_FEATURE_CHECK_MODEL", "product-check")


def _passes(monkeypatch: pytest.MonkeyPatch, answers: List[Any]) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def _fake(orchestrator, feature, worktree, base, request, round_number, settings, seconds=0):
        seen.append({"round": round_number, "request": request, "settings": dict(settings)})
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return {"answer": answer, "seconds": 2.0, "prompt_chars": 20}

    monkeypatch.setattr(end_review, "_model_call_pass", _fake)
    return seen


def _model_orchestrator(repo_root: Path, worktree: Path, builder: Optional[_Builder] = None):
    orchestrator = _orchestrator(repo_root, worktree, builder)
    orchestrator.model = "openai:qwen36-workhorse"
    return orchestrator


def test_the_pass_is_told_one_job_in_the_words_that_found_it() -> None:
    prompt = end_review.build_model_call_prompt("Count users per day.", "## The change\n\n+print('built')")

    assert FOUND_IT in prompt
    assert "## The whole request\n\nCount users per day." in prompt and "+print('built')" in prompt
    assert "If it adds or changes no call to a model, answer the single line `NO MODEL CALL` and stop." in prompt
    assert "report nothing else" in prompt and "Only a call to the model that the server refused" in prompt
    assert f"You have {end_review.MODEL_CALL_SECONDS // 60} minutes of tool use" in prompt
    assert f"`{end_review.SCRATCH_FOLDER}/{end_review.FINDINGS_FILE}`" in prompt
    assert "FAULT path/to/file.ext:LINE :: what goes wrong, with the server's own words :: how to trigger it" in prompt
    assert prompt.rstrip().endswith("Do not write any other lines after the list.")
    # The least it needs: not the review's plan, questions or stub rule.
    assert "## The plan" not in prompt and "Ask three questions" not in prompt
    # Nothing about a language, a framework or a package manager: the pass decides from the change.
    import re
    assert not re.search(r"\b(python|pytest|pip|uv|npm|node|typescript|javascript|go|cargo|maven)\b", prompt, re.I)


def test_without_the_model_settings_no_pass_runs_and_the_record_is_as_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, "NO FAULTS"])
    passes = _passes(monkeypatch, [])
    builder = _Builder(worktree)

    end_review.run_end_review(_model_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert passes == []
    record = _record(tmp_path / "main")
    assert all("model_call" not in r for r in record["rounds"])
    assert [len(r["faults"]) for r in record["rounds"]] == [1, 0]
    assert not list(end_review.record_dir(tmp_path / "main", FEATURE_ID).glob("*model-call*"))


def test_the_no_model_call_line_counts_wherever_it_stands_in_the_answer() -> None:
    """The first real build with the pass: the evidence came first and the line last."""
    explained = ("I verified the complete change set against the starting commit:\n\n"
                 "- no model adapter, prompt builder or CV-read path is touched.\n\n"
                 "Since no call to the model is added or modified, no model call was made.\n\nNO MODEL CALL\n")
    assert end_review.said_no_model_call(explained) is True
    assert end_review.said_no_model_call("NO MODEL CALL") is True
    assert end_review.said_no_model_call("  no model call  \n") is True
    assert end_review.said_no_model_call("`NO MODEL CALL`") is True
    assert end_review.said_no_model_call("NO FAULTS") is False
    assert end_review.said_no_model_call("There was no model call to make, I think.") is False
    assert end_review.said_no_model_call(REFUSED_CALL) is False
    assert end_review.said_no_model_call("") is False


def test_a_refused_call_the_pass_found_sends_a_round_the_review_passed_to_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _given_the_settings(monkeypatch)
    worktree = _repo(tmp_path / "wt")
    reviews = _answers(monkeypatch, ["NO FAULTS", "NO FAULTS"])
    passes = _passes(monkeypatch, [REFUSED_CALL, "NO MODEL CALL"])
    builder = _Builder(worktree)

    end_review.run_end_review(_model_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert [r["round"] for r in reviews] == [1, 2] and [p["round"] for p in passes] == [1, 2]
    assert all(p["settings"] == SETTINGS for p in passes)
    assert len(builder.calls) == 1
    assert "System message must be at the beginning" in builder.calls[0]["feedback"]
    record = _record(tmp_path / "main")
    first, second = record["rounds"]
    assert first["faults"] == end_review.parse_faults(REFUSED_CALL) and first["repair"]["succeeded"] is True
    assert first["model_call"] == {"settings_given": ["FACTORY_MODEL_NAME", "FACTORY_MODEL_URL"], "seconds": 2.0,
                                   "prompt_chars": 20, "faults": end_review.parse_faults(REFUSED_CALL),
                                   "answered": True, "no_model_call": False}
    assert second["faults"] == [] and second["model_call"]["no_model_call"] is True
    out = end_review.record_dir(tmp_path / "main", FEATURE_ID)
    assert (out / "review-1-answer.txt").read_text() == "NO FAULTS"
    assert (out / "review-1-model-call-answer.txt").read_text() == REFUSED_CALL
    assert record["status"] == "finished"


def test_the_pass_s_faults_join_the_review_s_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _given_the_settings(monkeypatch)
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, "NO FAULTS"])
    _passes(monkeypatch, [f"{FAULT}\n{REFUSED_CALL}", "NO FAULTS"])
    builder = _Builder(worktree)

    end_review.run_end_review(_model_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    first = _record(tmp_path / "main")["rounds"][0]
    assert first["faults"] == end_review.parse_faults(f"{FAULT}\n{REFUSED_CALL}")
    feedback = builder.calls[0]["feedback"]
    assert feedback.count("the count is off by one") == 1 and "System message must be" in feedback


def test_a_pass_that_fails_is_recorded_and_the_round_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _given_the_settings(monkeypatch)
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [FAULT, "NO FAULTS"])
    _passes(monkeypatch, [RuntimeError("the pass's model session failed"), "NO MODEL CALL"])
    builder = _Builder(worktree)

    end_review.run_end_review(_model_orchestrator(tmp_path / "main", worktree, builder), _feature(),
                              SimpleNamespace(path=worktree), [])

    record = _record(tmp_path / "main")
    first = record["rounds"][0]
    assert first["model_call"] == {"settings_given": ["FACTORY_MODEL_NAME", "FACTORY_MODEL_URL"],
                                   "error": "RuntimeError: the pass's model session failed"}
    assert first["faults"] == end_review.parse_faults(FAULT) and len(builder.calls) == 1
    assert record["status"] == "finished" and "not_reviewed" not in record


def test_a_review_that_fails_has_no_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _given_the_settings(monkeypatch)
    worktree = _repo(tmp_path / "wt")
    _answers(monkeypatch, [RuntimeError("Error code: 400")])
    passes = _passes(monkeypatch, [])

    end_review.run_end_review(_model_orchestrator(tmp_path / "main", worktree), _feature(),
                              SimpleNamespace(path=worktree), [])

    assert passes == [] and "model_call" not in _record(tmp_path / "main")["rounds"][0]


def test_a_resumed_round_runs_its_pass_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The build stopped after round 1's review was saved and before its pass: on resume the pass
    runs (not the review again); once the pass is recorded it does not run again."""
    _given_the_settings(monkeypatch)
    worktree = _repo(tmp_path / "wt")
    main = tmp_path / "main"

    class _Interrupted(BaseException):
        """What a killed process looks like to the code after it: nothing more runs."""

    builder = _Builder(worktree)
    _answers(monkeypatch, ["NO FAULTS"])
    _passes(monkeypatch, [_Interrupted()])
    orchestrator = _model_orchestrator(main, worktree, builder)
    with pytest.raises(_Interrupted):
        end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])
    assert _record(main)["rounds"][0]["reviewed"] and "model_call" not in _record(main)["rounds"][0]

    reviews = _answers(monkeypatch, ["NO FAULTS"])
    passes = _passes(monkeypatch, [REFUSED_CALL, "NO MODEL CALL"])
    orchestrator.resume = True
    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])
    assert [r["round"] for r in reviews] == [2] and [p["round"] for p in passes] == [1, 2]
    assert len(builder.calls) == 1 and "System message must be" in builder.calls[0]["feedback"]


def _sessions(monkeypatch: pytest.MonkeyPatch, pass_answers: List[str]) -> List[Dict[str, Any]]:
    """Both real sessions' calls, with the model replaced: the review answers NO FAULTS, each pass
    the next of ``pass_answers``."""
    calls: List[Dict[str, Any]] = []

    async def _session(self, feature_id, round_number, prompt, seconds, grace_seconds, **kwargs):
        code = Path(self.worktree_path)
        calls.append({"prompt": prompt.replace(str(code.parent), "<copy>"), "kwargs": kwargs, "code": code,
                      "seconds": seconds, "grace": grace_seconds})
        return pass_answers.pop(0) if prompt.startswith("You check one thing") else "NO FAULTS"

    monkeypatch.setattr(AgentInvoker, "invoke_end_review", _session)
    monkeypatch.setattr(end_review, "_review_once", _REAL_REVIEW_ONCE)
    monkeypatch.setattr(end_review, "_model_call_pass", _REAL_MODEL_CALL_PASS)
    return calls


def _one_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, pass_answers: List[str]) -> tuple:
    worktree = _repo(tmp_path / name / "wt")
    _feature_base(worktree, _git(worktree, "rev-parse", "HEAD"))
    _write(worktree, "src/app.py", "print('built')\n")
    _commit(worktree, "a task's checkpoint")
    calls = _sessions(monkeypatch, pass_answers)
    builder = _Builder(worktree)
    orchestrator = _model_orchestrator(tmp_path / name / "main", worktree, builder)
    orchestrator.__dict__.update(sdk_timeout=None, timeout_multiplier=1.0, coach_model=None, _emitter=None)
    end_review.run_end_review(orchestrator, _feature(), SimpleNamespace(path=worktree), [])
    return calls, builder, _record(tmp_path / name / "main")


def test_with_the_model_settings_the_review_s_prompt_and_call_are_byte_for_byte_as_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real review and the real pass, the model replaced. With the settings the review's
    prompt and its call are exactly those of a build without them (the copy's folder name
    aside), the prompt is the released build_prompt's, and only the pass's call carries the
    settings, from its own copy."""
    without, _, plain = _one_round(tmp_path, monkeypatch, "without", [])
    _given_the_settings(monkeypatch)
    with_settings, builder, record = _one_round(tmp_path, monkeypatch, "with", [REFUSED_CALL, "NO MODEL CALL"])

    assert len(without) == 1 and len(with_settings) == 4, "review; then review and pass in each of two rounds"
    review, model_pass, again, _ = with_settings
    assert review["prompt"] == without[0]["prompt"]
    assert review["kwargs"] == without[0]["kwargs"] == {}
    assert (review["seconds"], review["grace"]) == (without[0]["seconds"], without[0]["grace"])
    request = plain["request_text"]
    section = review["prompt"].split("\n\n## The change\n\n", 1)[1].split("\n\n## What to do\n\n", 1)[0]
    assert review["prompt"] == end_review.build_prompt(_feature(), request, f"## The change\n\n{section}", 1)

    assert model_pass["kwargs"] == {"shell_settings": SETTINGS}
    assert (model_pass["seconds"], model_pass["grace"]) == (end_review.MODEL_CALL_SECONDS,
                                                            end_review.ANSWER_GRACE_SECONDS)
    assert model_pass["code"] != review["code"] and not model_pass["code"].exists()
    assert f"## The change\n\n{section}" in model_pass["prompt"]
    assert again["kwargs"] == {} and len(builder.calls) == 1
    assert record["rounds"][0]["faults"] == end_review.parse_faults(REFUSED_CALL)
    assert "model_call" not in plain["rounds"][0]


def test_the_pass_keeps_its_findings_when_stopped_and_its_record_beside_the_review_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from guardkit.orchestrator import sdk_debug
    from guardkit.orchestrator.exceptions import SDKTimeoutError

    monkeypatch.setenv(sdk_debug.ENV_VAR, "1")
    worktree = _repo(tmp_path / "wt")
    base = _git(worktree, "rev-parse", "HEAD")
    repo_root = tmp_path / "repo"
    kept = repo_root / ".guardkit" / "autobuild" / FEATURE_ID / "sdk_debug"
    (kept / "turn_1" / "coach").mkdir(parents=True)
    (kept / "turn_1" / "coach" / "prompt.txt").write_text("the review's own record")

    async def _session(self, feature_id, round_number, prompt, seconds, grace_seconds, **kwargs):
        debug_dir = sdk_debug.preserve_prompt(self.worktree_path, feature_id, round_number, "coach", prompt, None)
        sdk_debug.preserve_event(debug_dir, _Said("called the model"))
        findings = Path(self.worktree_path) / end_review.SCRATCH_FOLDER / end_review.FINDINGS_FILE
        findings.write_text(REFUSED_CALL + "\n")
        raise SDKTimeoutError("Agent invocation exceeded 1500s timeout")

    monkeypatch.setattr(AgentInvoker, "invoke_end_review", _session)
    orchestrator = SimpleNamespace(sdk_timeout=None, timeout_multiplier=1.0, model=None, coach_model=None,
                                   _emitter=None, repo_root=repo_root)

    done = _REAL_MODEL_CALL_PASS(orchestrator, _feature(), SimpleNamespace(path=worktree), base,
                                 "Count users per day.", 1, SETTINGS)

    assert end_review.parse_faults(done["answer"]) == end_review.parse_faults(REFUSED_CALL)
    assert done["faults_from"] == end_review.FAULTS_FROM_FINDINGS
    assert (kept / "turn_1" / "coach" / "prompt.txt").read_text() == "the review's own record"
    record = kept / "turn_1-model-call" / "coach"
    assert json.loads((record / "messages.jsonl").read_text())["said"] == "called the model"
    assert (record / "prompt.txt").read_text().startswith("You check one thing")
