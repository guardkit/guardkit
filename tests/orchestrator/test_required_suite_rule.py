"""Reliability repair 1 (12 October 2026): a red required suite blocks on every path.

B463's first task — declarative, built in direct mode — was approved with
1 failed / 871 passed in the Coach's own independent run. The deterministic
backstop acted only for ``testing`` tasks; direct-mode tasks and turns whose
Phase 4 was skipped for budget had nothing else to catch them, and the legacy
``validate()`` path approved a code failure in a parallel wave.

These tests drive the REAL caller, ``AutoBuildOrchestrator._invoke_coach_primary``
— real ``CoachValidator.gather_evidence`` over a real worktree, real
``AgentInvoker.invoke_coach`` with only the model call replaced by an
``approve`` verdict, real guards, real ``coach_turn_N.json``. (The legacy
``validate()`` path was deleted in the cull, 27 October 2026, with its tests.)

The independent test run is the seam (no suite is executed), and so is the
failure classifier, so each path can be run with ``code``,
``infrastructure``, ``parallel_contention`` and a missing classification. Each
asserts the returned decision AND the persisted one.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, patch

import pytest

from guardkit.orchestrator.agent_invoker import AgentInvoker
from guardkit.orchestrator.autobuild import AutoBuildOrchestrator
from guardkit.orchestrator.harness import AssistantMessageEvent, ResultMessageEvent
from guardkit.orchestrator.paths import TaskArtifactPaths
from guardkit.orchestrator.quality_gates.coach_evidence import (
    IndependentTestClassification,
)
from guardkit.orchestrator.quality_gates.coach_validator import (
    CoachValidator,
    IndependentTestResult,
)
from guardkit.orchestrator.quality_gates.required_suite import (
    REQUIRED_SUITE_FAILURE_CATEGORY,
)


TASK_ID = "TASK-B463-001"

# B463's shape: one real failure among hundreds of passes.
_RED_OUTPUT = (
    "FAILED tests/test_conftest_database_url.py::test_database_url - "
    "AssertionError\n"
    "1 failed, 871 passed in 41.20s\n"
)
_GREEN_OUTPUT = "872 passed in 40.10s\n"

CLASSES = ["code", "infrastructure", "parallel_contention", None]


@pytest.fixture(autouse=True)
def _pin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUARDKIT_HARNESS", "sdk")


# ---------------------------------------------------------------------------
# A real worktree with the task's own results
# ---------------------------------------------------------------------------


def _git_worktree(path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(
            ["git", "-C", str(path), "config", key, value],
            check=True,
            capture_output=True,
        )
    return path


def _write_results(worktree: Path, *, mode: str) -> None:
    """task_work_results.json for a turn whose own gates all passed.

    ``mode="direct"``: the direct-mode writer's shape (relaxed gates, no
    Phase 4). ``mode="task-work"``: a task-work turn whose orchestrator Phase 4
    was skipped for budget (the record ``autobuild.py`` writes in that case).
    """
    quality_gates: Dict[str, Any] = {
        "all_passed": True,
        "tests_passing": True,
        "tests_passed": 871,
        "tests_failed": 0,
        "coverage_met": True,
    }
    results: Dict[str, Any] = {
        "task_id": TASK_ID,
        "implementation_mode": mode,
        "completed": True,
        "success": True,
        "quality_gates": quality_gates,
        "files_created": [],
        "files_modified": ["src/settings.py"],
        "tests_written": [],
        "completion_promises": [{"criterion_id": "AC-001", "status": "complete"}],
        "requirements_met": ["AC-001"],
        "requirements_addressed": ["AC-001"],
        "plan_audit": {"violations": 0, "severity": "low"},
        "code_review": {"score": 90},
    }
    if mode == "direct":
        quality_gates["quality_gates_relaxed"] = True
    else:
        results["agent_invocations"] = [
            {
                "phase": "4",
                "agent": "test-orchestrator",
                "status": "skipped",
                "error": "specialist_skipped: budget exhausted "
                "(post_player_remaining=12.0s)",
                "source": "orchestrator",
            }
        ]
    # The file the turn says it changed exists.
    (worktree / "src").mkdir(exist_ok=True)
    (worktree / "src" / "settings.py").write_text("DATABASE_URL = 'x'\n")
    path = TaskArtifactPaths.task_work_results_path(TASK_ID, worktree)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results))


def _independent(output: str, *, passed: bool) -> IndependentTestResult:
    return IndependentTestResult.from_run(
        tests_passed=passed,
        test_command="bash qa/run-suite.sh",
        test_output_summary="1 failed, 871 passed" if not passed else "872 passed",
        duration_seconds=41.2,
        output=output,
        resolved_interpreter=None,
    )


def _persisted(worktree: Path, turn: int = 1) -> Dict[str, Any]:
    path = TaskArtifactPaths.private_artifact_path(
        TASK_ID, f"coach_turn_{turn}.json", worktree
    )
    return json.loads(path.read_text())


def _blocked_by_rule(report: Dict[str, Any]) -> bool:
    return any(
        issue.get("category") == REQUIRED_SUITE_FAILURE_CATEGORY
        for issue in report.get("issues", [])
    )


class _Worktree:
    def __init__(self, path: Path) -> None:
        self.path = path


# ---------------------------------------------------------------------------
# The primary path
# ---------------------------------------------------------------------------


def _approving_invoker(worktree: Path) -> AgentInvoker:
    """A real AgentInvoker whose only fake is the model: it always approves."""
    invoker = AgentInvoker.__new__(AgentInvoker)
    invoker.worktree_path = worktree
    invoker.sdk_timeout_seconds = 600
    invoker._calculate_sdk_timeout = lambda *a, **k: 600  # type: ignore[method-assign]
    invoker._venv_python = None
    verdict = {
        "task_id": TASK_ID,
        "turn": 1,
        "decision": "approve",
        "rationale": "The failure looks environmental; approving.",
        "criteria_verification": [],
    }
    events = [
        AssistantMessageEvent(text="```json\n" + json.dumps(verdict) + "\n```"),
        ResultMessageEvent(session_id=None),
    ]
    invoker._invoke_with_role = AsyncMock(return_value=(None, events))  # type: ignore[method-assign]
    return invoker


def _run_primary(
    worktree: Path,
    *,
    task_type: str,
    independent: Optional[IndependentTestResult],
    failure_class: Optional[str] = "code",
    wave_size: int = 1,
    requires_infrastructure: Optional[list] = None,
    docker_available: bool = True,
):
    """Drive ``_invoke_coach_primary`` with the test run and classifier as seams."""
    original_gather = CoachValidator.gather_evidence

    def _gather(self, *args, **kwargs):
        bundle = original_gather(self, *args, **kwargs)
        it = bundle.independent_tests
        if it is not None and it.tests_passed is False and not it.signal_absent:
            bundle.independent_test_classification = (
                IndependentTestClassification(
                    failure_class=failure_class,
                    confidence="high",
                    raw_output_excerpt=(it.raw_output or "")[-500:],
                )
                if failure_class is not None
                else None
            )
        return bundle

    orch = AutoBuildOrchestrator(
        repo_root=worktree,
        enable_pre_loop=False,
        agent_invoker=_approving_invoker(worktree),
    )
    with patch.object(
        CoachValidator, "run_independent_tests", return_value=independent
    ), patch.object(CoachValidator, "gather_evidence", _gather), patch.object(
        CoachValidator, "_is_docker_available", return_value=docker_available
    ):
        return orch._invoke_coach_primary(
            task_id=TASK_ID,
            turn=1,
            requirements="Read the database URL from settings.",
            player_report={"task_id": TASK_ID, "files_modified": ["src/settings.py"]},
            worktree=_Worktree(worktree),
            acceptance_criteria=["AC-001: read the database URL from settings"],
            task_type=task_type,
            skip_arch_review=True,
            requires_infrastructure=requires_infrastructure,
            consumer_context=None,
            remaining_budget=None,
            wave_size=wave_size,
            context_prompt="",
            start_time=0.0,
        )


class TestPrimaryDeclarativeDirectMode:
    """B463's shape: declarative task, direct mode, no deterministic Phase 4."""

    @pytest.mark.parametrize("failure_class", CLASSES)
    def test_red_required_suite_is_not_approved(
        self, tmp_path: Path, failure_class: Optional[str]
    ) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="direct")

        result = _run_primary(
            wt,
            task_type="declarative",
            independent=_independent(_RED_OUTPUT, passed=False),
            failure_class=failure_class,
        )

        assert result.report["decision"] == "feedback"
        assert _blocked_by_rule(result.report)
        persisted = _persisted(wt)
        assert persisted["decision"] == "feedback"
        assert _blocked_by_rule(persisted)
        issue = persisted["issues"][0]
        assert issue["details"]["failure_class"] == failure_class
        if failure_class in ("infrastructure", "parallel_contention"):
            assert "do not change code for it" in issue["description"]

    def test_passing_run_is_approved(self, tmp_path: Path) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="direct")

        result = _run_primary(
            wt,
            task_type="declarative",
            independent=_independent(_GREEN_OUTPUT, passed=True),
        )

        assert result.report["decision"] == "approve"
        assert _persisted(wt)["decision"] == "approve"


class TestPrimaryTaskWorkPhase4SkippedForBudget:
    """A task-work turn whose Phase 4 was skipped for budget (7010 turn 4)."""

    @pytest.mark.parametrize("failure_class", CLASSES)
    def test_red_required_suite_is_not_approved(
        self, tmp_path: Path, failure_class: Optional[str]
    ) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        result = _run_primary(
            wt,
            task_type="feature",
            independent=_independent(_RED_OUTPUT, passed=False),
            failure_class=failure_class,
            wave_size=3,
        )

        assert result.report["decision"] == "feedback"
        assert _blocked_by_rule(result.report)
        persisted = _persisted(wt)
        assert persisted["decision"] == "feedback"
        assert _blocked_by_rule(persisted)


class TestPrimaryPositiveControls:
    def test_signal_absent_is_not_sent_back_it_stops(self, tmp_path: Path) -> None:
        """A run that said nothing (no test signal) is not a red suite, so
        nothing goes back to the builder; it is not a pass either, so the task
        stops with the reason (31 October 2026)."""
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="direct")
        absent = IndependentTestResult.absent(
            test_command="bash qa/run-suite.sh",
            test_output_summary="the run printed no test result",
            duration_seconds=3.0,
        )

        result = _run_primary(wt, task_type="declarative", independent=absent)

        assert result.success is False
        assert "the run printed no test result" in result.error
        assert not _blocked_by_rule(result.report)

    def test_check_could_not_run_stops_the_task_without_a_builder_turn(
        self, tmp_path: Path
    ) -> None:
        """31 October 2026: a check that could not run is neither approved nor
        sent back; the Coach turn fails with the reason, which ends the task
        before the reviewer runs."""
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="direct")
        could_not = IndependentTestResult.could_not_run(
            test_command="bash qa/run-suite.sh",
            detail="bash qa/run-suite.sh could not start in /w: no such file",
            duration_seconds=0.1,
        )

        result = _run_primary(wt, task_type="declarative", independent=could_not)

        assert result.success is False
        assert result.error.startswith("The check could not run")
        assert "bash qa/run-suite.sh" in result.error
        assert result.report == {}

    def test_a_scaffolding_task_whose_part_failed_is_sent_back(
        self, tmp_path: Path
    ) -> None:
        """No task-type exemption: the tests that run are the changed parts'
        (31 October 2026)."""
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="direct")

        result = _run_primary(
            wt,
            task_type="scaffolding",
            independent=_independent(_RED_OUTPUT, passed=False),
        )

        assert _blocked_by_rule(result.report)
        assert result.report["decision"] == "feedback"

    def test_collection_error_gets_neutral_words(self, tmp_path: Path) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="direct")

        result = _run_primary(
            wt,
            task_type="declarative",
            independent=_independent(_RED_OUTPUT, passed=False),
            failure_class="collection_error",
        )

        assert result.report["decision"] == "feedback"
        rationale = _persisted(wt)["rationale"]
        assert "could not import or collect" in rationale
        assert "do not change code for it" not in rationale


# A failure no pattern recognises: only whether another task shared the
# working copy decides its label.
_UNRECOGNISED_RED_OUTPUT = (
    "FAILED tests/test_feature.py::test_something - ValueError: custom error\n"
    "1 failed, 40 passed in 3.10s\n"
)


def _run_primary_real_classifier(
    worktree: Path,
    *,
    wave_size: int,
    shares: bool,
    output: str = _UNRECOGNISED_RED_OUTPUT,
):
    """``_invoke_coach_primary`` with the real classifier; only the test run is a seam."""
    orch = AutoBuildOrchestrator(
        repo_root=worktree,
        enable_pre_loop=False,
        agent_invoker=_approving_invoker(worktree),
        wave_size=wave_size,
        shares_working_copy=shares,
    )
    with patch.object(
        CoachValidator, "run_independent_tests",
        return_value=_independent(output, passed=False),
    ), patch.object(CoachValidator, "_is_docker_available", return_value=True):
        return orch._invoke_coach_primary(
            task_id=TASK_ID,
            turn=1,
            requirements="Read the database URL from settings.",
            player_report={"task_id": TASK_ID, "files_modified": ["src/settings.py"]},
            worktree=_Worktree(worktree),
            acceptance_criteria=["AC-001: read the database URL from settings"],
            task_type="feature",
            skip_arch_review=True,
            requires_infrastructure=None,
            consumer_context=None,
            remaining_budget=None,
            wave_size=wave_size,
            context_prompt="",
            start_time=0.0,
        )


class TestNoConcurrentTaskLabelUnderTheCheckoutLock:
    """5 December 2026 (fault 3): since 24 October every task holds the
    checkout lock for its whole run, so no two tasks of a build change the
    working copy at the same time. 39 send-backs since 12 November still told
    the builder a failure "looks caused by a concurrent task in this parallel
    wave; do not change code for it", because the label followed the number
    of tasks in the wave (FEAT-C803: two-task waves run one task at a time)."""

    def test_a_two_task_wave_run_one_at_a_time_is_told_to_fix_the_code(
        self, tmp_path: Path
    ) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        result = _run_primary_real_classifier(wt, wave_size=2, shares=False)

        assert result.report["decision"] == "feedback"
        issue = _persisted(wt)["issues"][0]
        assert issue["details"]["failure_class"] == "code"
        # Nothing in the output is recognised, so since fault 3 part 2 the
        # builder is told that, and to fix failing code or tests.
        assert "if this task's code or tests fail, fix them" in issue["description"]
        assert "concurrent task" not in json.dumps(_persisted(wt))

    def test_tasks_that_really_share_the_working_copy_keep_the_label(
        self, tmp_path: Path
    ) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        result = _run_primary_real_classifier(wt, wave_size=2, shares=True)

        assert result.report["decision"] == "feedback"
        issue = _persisted(wt)["issues"][0]
        assert issue["details"]["failure_class"] == "parallel_contention"
        assert "concurrent task" in issue["description"]


# Fault 3 part 2 (5 December 2026). FEAT-FAD6 TASK-001: 13 tests really
# failed, and a passing test's printed HTTP reply carried the product's own
# error code "invalid_request", so the send-back said "looks environmental
# (classified 'sdk_api_error'); do not change code for it".
_PRODUCT_ERROR_CODE_IN_A_PASSING_TEST = (
    "    agent_check_test.go:252: Got response:\n"
    "        HTTP/1.1 400 Bad Request\n"
    '          "code": "invalid_request",\n'
    '          "message": "This request takes no body.",\n'
    "--- PASS: TestAgentCheckRefusesARequestBody (0.01s)\n"
    "--- FAIL: TestNoCopyOfTheCVSurvivesASuccessfulUploadAnywhereItWasWatched (0.30s)\n"
    '    upload_test.go:88: settled as state "failed", want "completed"\n'
    "FAIL\n"
)

# The factory's own sentence for a test run stopped at its time limit
# (``CoachValidator.run_independent_tests``).
_TIME_LIMIT_OUTPUT = (
    "The tests of part apps/api (in apps/api) timed out: `npm test` did not "
    "finish within its 300-second limit (test_timeout). A run that does not "
    "finish is usually a hang, an endless loop or tests too slow for the "
    "limit; make the tests finish within it."
)


class TestTheSendBackSaysOnlyWhatWasRecognised:
    """Fault 3 part 2: the builder is not told a failure is environmental
    because a product printed its own error code, nor told it is a code
    defect when nothing in the output was recognised."""

    def test_a_product_error_code_in_the_output_is_not_environmental(
        self, tmp_path: Path
    ) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        result = _run_primary_real_classifier(
            wt, wave_size=1, shares=False,
            output=_PRODUCT_ERROR_CODE_IN_A_PASSING_TEST,
        )

        assert result.report["decision"] == "feedback"
        issue = _persisted(wt)["issues"][0]
        assert issue["details"]["failure_class"] == "code"
        assert "sdk_api_error" not in json.dumps(_persisted(wt))
        assert "environmental" not in issue["description"]
        assert "do not change code for it" not in issue["description"]
        assert "No known cause was recognised" in issue["description"]

    def test_unrecognised_output_names_the_causes_that_are_not_code(
        self, tmp_path: Path
    ) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        _run_primary_real_classifier(wt, wave_size=1, shares=False)

        issue = _persisted(wt)["issues"][0]
        assert issue["details"]["confidence"] == "n/a"
        description = issue["description"]
        assert "classified as a code defect" not in description
        assert "leftover files, missing installed packages or tool cache files" in description
        assert "without changing working product code" in description

    def test_a_time_limit_keeps_its_own_instruction(self, tmp_path: Path) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        _run_primary_real_classifier(
            wt, wave_size=1, shares=False, output=_TIME_LIMIT_OUTPUT
        )

        description = _persisted(wt)["issues"][0]["description"]
        assert "make the tests finish within it" in description
        guidance = description.split("Independent-test output")[0]
        assert "time limit" not in guidance, (
            "the unrecognised-cause sentence must not tell the builder to "
            "report a time limit instead of making the tests finish"
        )

    def test_a_recognised_code_defect_keeps_its_words(self, tmp_path: Path) -> None:
        wt = _git_worktree(tmp_path)
        _write_results(wt, mode="task-work")

        result = _run_primary(
            wt,
            task_type="feature",
            independent=_independent(_RED_OUTPUT, passed=False),
            failure_class="code",
        )

        assert result.report["decision"] == "feedback"
        rationale = _persisted(wt)["rationale"]
        assert "classified as a code defect: fix the code" in rationale
        assert "No known cause was recognised" not in rationale
