"""
Integration Tests for Parallel Wave Coach Test Isolation (TASK-ABFIX-005)

Exercises the integration seam: FeatureOrchestrator → AutoBuild(wave_size) →
CoachValidator(wave_size) → is_parallel → _classify_test_failure.

Scenarios:
    1. Coach tests isolated from concurrent worktree mutations via tempdir copy
    2. parallel_contention classification for code failures in parallel waves
    3. Serial tasks (wave_size=1) unaffected by parallel wave mechanisms

Coverage Target: >=80%

Run with:
    pytest tests/integration/test_parallel_wave_isolation.py -v
"""

import subprocess
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, Mock, patch, call

import pytest

from guardkit.orchestrator.autobuild import (
    AutoBuildOrchestrator,
    TurnRecord,
)
from guardkit.orchestrator.agent_invoker import (
    AgentInvocationResult,
    DEFAULT_SDK_TIMEOUT,
)
from guardkit.orchestrator.quality_gates.coach_validator import (
    CoachValidator,
    IndependentTestResult,
)
from guardkit.worktrees import Worktree


# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def mock_worktree(tmp_path):
    """Create a mock Worktree."""
    wt = Mock(spec=Worktree)
    wt.task_id = "TASK-PAR-001"
    wt.path = tmp_path / "worktree"
    wt.path.mkdir(parents=True, exist_ok=True)
    wt.branch_name = "autobuild/TASK-PAR-001"
    wt.base_branch = "main"
    return wt


@pytest.fixture
def mock_progress_display():
    """Mock ProgressDisplay as context manager."""
    display = Mock()
    display.__enter__ = Mock(return_value=display)
    display.__exit__ = Mock(return_value=False)
    display.start_turn = Mock()
    display.complete_turn = Mock()
    display.console = Mock()
    display.console.print = Mock()
    return display


@pytest.fixture
def mock_worktree_manager(mock_worktree):
    """Mock WorktreeManager."""
    mgr = Mock()
    mgr.create.return_value = mock_worktree
    mgr.preserve_on_failure.return_value = None
    mgr.worktrees_dir = mock_worktree.path.parent
    return mgr


def _make_validator(tmp_path: Path, wave_size: int = 1) -> CoachValidator:
    """Create a CoachValidator with specified wave_size."""
    validator = CoachValidator(
        worktree_path=str(tmp_path),
        task_id="TASK-PAR-001",
        test_command="pytest tests/ -v",
        wave_size=wave_size,
    )
    # Force subprocess execution so isolation path is reachable
    return validator


def _make_completed_process(
    returncode: int = 0,
    stdout: str = "5 passed",
    stderr: str = "",
) -> subprocess.CompletedProcess:
    """Create a mock CompletedProcess result."""
    proc = MagicMock(spec=subprocess.CompletedProcess)
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


# ============================================================================
# Tests: Parallel vs Serial Classification
# ============================================================================


@pytest.mark.integration
class TestParallelClassificationIntegration:
    """Test that wave_size flows through and affects failure classification."""

    def test_parallel_wave_classifies_unmatched_failure_as_contention(self, tmp_path):
        """
        Verify that in a parallel wave (wave_size > 1), unmatched test
        failures are classified as ('parallel_contention', 'high')
        instead of ('code', 'n/a').
        """
        validator = _make_validator(tmp_path, wave_size=3)
        assert validator.is_parallel is True

        # Classify a generic test failure (no infrastructure pattern match)
        failure_class, confidence = validator._classify_test_failure(
            "FAILED: tests/test_feature.py::test_something - ValueError: custom error"
        )

        assert failure_class == "parallel_contention"
        assert confidence == "high"

    def test_a_wave_whose_tasks_do_not_share_the_working_copy_is_not_parallel(self, tmp_path):
        """5 December 2026 (fault 3): under the checkout lock the build loop
        says the tasks do not share the working copy, so a wave of three is
        not parallel and an unmatched failure is a code failure."""
        validator = CoachValidator(
            worktree_path=str(tmp_path),
            task_id="TASK-PAR-001",
            test_command="pytest tests/ -v",
            wave_size=3,
            shares_working_copy=False,
        )
        assert validator.is_parallel is False
        assert validator._classify_test_failure(
            "FAILED: tests/test_feature.py::test_something - ValueError: custom error"
        ) == ("code", "n/a")
        assert validator._classify_test_failure("") == ("code", "n/a")

    def test_a_wave_whose_tasks_share_the_working_copy_is_parallel(self, tmp_path):
        validator = CoachValidator(
            worktree_path=str(tmp_path),
            task_id="TASK-PAR-001",
            test_command="pytest tests/ -v",
            wave_size=3,
            shares_working_copy=True,
        )
        assert validator.is_parallel is True
        assert validator._classify_test_failure(
            "FAILED: tests/test_feature.py::test_something - ValueError: custom error"
        ) == ("parallel_contention", "high")

    def test_one_task_is_never_parallel_whatever_it_is_told(self, tmp_path):
        validator = CoachValidator(
            worktree_path=str(tmp_path), task_id="TASK-PAR-001",
            wave_size=1, shares_working_copy=True,
        )
        assert validator.is_parallel is False

    def test_serial_task_classifies_unmatched_failure_as_code(self, tmp_path):
        """
        Verify that in serial execution (wave_size=1), the same unmatched
        test failure is classified as ('code', 'n/a').
        """
        validator = _make_validator(tmp_path, wave_size=1)
        assert validator.is_parallel is False

        failure_class, confidence = validator._classify_test_failure(
            "FAILED: tests/test_feature.py::test_something - ValueError: custom error"
        )

        assert failure_class == "code"
        assert confidence == "n/a"

    def test_infrastructure_failure_not_reclassified_in_parallel(self, tmp_path):
        """
        Verify that infrastructure failures (e.g., connection errors)
        retain their classification regardless of wave_size.
        """
        validator = _make_validator(tmp_path, wave_size=3)

        # Infrastructure-pattern failure (connection error)
        failure_class, confidence = validator._classify_test_failure(
            "FAILED: tests/test_api.py - ConnectionRefusedError: "
            "[Errno 111] Connection refused"
        )

        # Should remain infrastructure, NOT reclassified as parallel_contention
        assert failure_class == "infrastructure"
        assert confidence == "high"


# ============================================================================
# Tests: Isolation Routing
# ============================================================================


@pytest.mark.integration
class TestIsolationRoutingIntegration:
    """Test that parallel waves route to isolated test execution."""

# ============================================================================
# Run Tests
# ============================================================================


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short", "-m", "integration"])
