"""A repair round keeps the earlier round's turn files (18 October 2026).

Each repair round numbers its turns from 1 again and writes the same file
names, so FEAT-15DD's repair round overwrote the first round's approving
``coach_turn_1.json`` and ``player_turn_1.json``. Now, when a gate re-opens an
approved task, its ``*_turn_*.json`` files are MOVED, names unchanged, into
``round-<N>/`` beside them, in every folder the task writes to. The live names
are always the latest round, so every writer and reader is unchanged.

Driven through the real re-open in ``FeatureOrchestrator._execute_wave_parallel``
and the real ``_execute_task`` (which moves the files under the checkout's
writer lease), with only ``_execute_task_owned`` standing in for the repair
round's turns.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List
from unittest.mock import MagicMock, patch

import pytest

from guardkit.orchestrator.code_checks import latest_review_record
from guardkit.orchestrator.feature_orchestrator import (
    FeatureOrchestrator,
    TaskExecutionResult,
)
from guardkit.orchestrator.turn_rounds import archive_turn_files
from guardkit.worktrees import Worktree

TASK_ID = "TASK-RND-001"
FEATURE_ID = "FEAT-RND"


class _Layout:
    """The three folders a feature-mode task writes turn files into."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo = tmp_path / "main"
        self.worktree = self.repo / ".guardkit" / "worktrees" / FEATURE_ID
        # The task runs as the checkout's writer, which reads its git identity.
        from tests.task_scope_fixtures import init_checkout

        init_checkout(self.worktree)
        # turn_state the late-approval reader looks for, in the main checkout
        self.root_public = self.repo / ".guardkit" / "autobuild" / TASK_ID
        # the Player's records, in the build's worktree
        self.wt_public = self.worktree / ".guardkit" / "autobuild" / TASK_ID
        # the Coach's records, outside the shared worktree
        self.private = self.repo / ".guardkit" / "autobuild-private" / TASK_ID
        for folder in (self.root_public, self.wt_public, self.private):
            folder.mkdir(parents=True, exist_ok=True)

    def write_round(self, label: str, turns: int) -> Dict[str, bytes]:
        written: Dict[str, bytes] = {}
        for turn in range(1, turns + 1):
            files = {
                self.root_public / f"turn_state_turn_{turn}.json": {"turn_number": turn},
                self.wt_public / f"player_turn_{turn}.json": {"turn": turn},
                self.wt_public / f"turn_state_turn_{turn}.json": {"turn_number": turn},
                self.private / f"coach_turn_{turn}.json": {"decision": "approve"},
                self.private / f"coach_evidence_turn_{turn}.json": {"turn": turn},
            }
            for path, body in files.items():
                body = dict(body, round=label)
                data = (json.dumps(body, indent=2) + "\n").encode()
                path.write_bytes(data)
                written[str(path)] = data
        # Not turn files: they stay where they are.
        (self.wt_public / "task_work_results.json").write_text("{}")
        (self.wt_public / "checkpoints.json").write_text("[]")
        return written

    def folders(self) -> List[Path]:
        return [self.root_public, self.wt_public, self.private]


def _feature() -> MagicMock:
    feature = MagicMock()
    feature.id = FEATURE_ID
    task = MagicMock()
    task.id = TASK_ID
    task.status = "completed"
    task.dependencies = []
    task.turns_completed = 3
    task.estimated_minutes = None
    feature.tasks = [task]
    return feature


def _reopen(
    layout: _Layout, feature: MagicMock, repair_turns: int, label: str,
    status: str = "completed", round_writes=None,
) -> None:
    """Run the real gate-driven re-entry; the repair round writes its turns.

    ``status="failed"`` runs the failed-task re-entry instead (the once-per-
    wave retry and the end review's repair). ``round_writes`` is called as
    the round starts, standing in for whatever else its turns write.
    """
    fo = FeatureOrchestrator(
        repo_root=layout.repo, worktree_manager=MagicMock(), quiet=True
    )
    worktree = Worktree(
        task_id=FEATURE_ID, branch_name="autobuild/FEAT-RND",
        path=layout.worktree, base_branch="main",
    )

    def _execute_task_owned(task, feature_, worktree_, **_kwargs):
        if round_writes is not None:
            round_writes(label)
        layout.write_round(label, repair_turns)
        return TaskExecutionResult(
            task_id=task.id, success=True, total_turns=repair_turns,
            final_decision="approved",
        )

    feature.tasks[0].status = status
    with patch.object(fo, "_execute_task_owned", side_effect=_execute_task_owned), \
            patch("guardkit.orchestrator.feature_orchestrator.FeatureLoader.find_task",
                  side_effect=lambda f, tid: f.tasks[0]), \
            patch("guardkit.orchestrator.feature_orchestrator.FeatureLoader.save_feature"), \
            patch("guardkit.orchestrator.feature_orchestrator.TaskLoader.load_task",
                  side_effect=Exception("no task file")), \
            patch.object(fo, "_update_task_started"), \
            patch.object(fo, "_update_feature"):
        asyncio.run(
            fo._execute_wave_parallel(
                1, [TASK_ID], feature, worktree, seed_feedback="the gate failed"
            )
        )
    return fo


class TestTheEarlierRoundIsKept:
    def test_round_1_holds_the_first_round_byte_identical(self, tmp_path: Path) -> None:
        layout = _Layout(tmp_path)
        first = layout.write_round("first", 3)
        feature = _feature()
        _reopen(layout, feature, repair_turns=1, label="repair-1")

        for path_str, data in first.items():
            path = Path(path_str)
            archived = path.parent / "round-1" / path.name
            assert archived.read_bytes() == data, archived
        for folder in layout.folders():
            live = sorted(p.name for p in folder.glob("*_turn_*.json"))
            # Only the repair round's one turn is live.
            assert all("_turn_1.json" in name for name in live), live
            for path in folder.glob("*_turn_*.json"):
                assert json.loads(path.read_text())["round"] == "repair-1"
        # Files that are not turn files never move.
        assert (layout.wt_public / "task_work_results.json").exists()
        assert (layout.wt_public / "checkpoints.json").exists()
        assert not (layout.wt_public / "round-1" / "checkpoints.json").exists()

    def test_a_second_repair_round_makes_round_2(self, tmp_path: Path) -> None:
        layout = _Layout(tmp_path)
        layout.write_round("first", 3)
        feature = _feature()
        _reopen(layout, feature, repair_turns=2, label="repair-1")
        _reopen(layout, feature, repair_turns=1, label="repair-2")
        for folder in layout.folders():
            assert sorted(p.name for p in folder.iterdir() if p.is_dir()) == [
                "round-1", "round-2",
            ]
            round_2 = sorted(p.name for p in (folder / "round-2").iterdir())
            assert any("_turn_2.json" in name for name in round_2), round_2
            for path in (folder / "round-2").iterdir():
                assert json.loads(path.read_text())["round"] == "repair-1"
            for path in (folder / "round-1").iterdir():
                assert json.loads(path.read_text())["round"] == "first"

    def test_every_listed_reader_returns_the_repair_round(self, tmp_path: Path) -> None:
        layout = _Layout(tmp_path)
        layout.write_round("first", 3)
        fo = _reopen(layout, _feature(), repair_turns=1, label="repair-1")

        # The latest-Coach-turn reader.
        latest = fo._latest_coach_turn_path(TASK_ID)
        assert latest == layout.private / "coach_turn_1.json"
        assert json.loads(latest.read_text())["round"] == "repair-1"
        # The turn-state recovery: the repair round's one turn, not turn 3.
        assert fo._read_total_turns(TASK_ID) == 1
        # The code-checks reader.
        review = latest_review_record(layout.private)
        assert review == layout.private / "coach_evidence_turn_1.json"

    def test_a_task_that_is_not_reopened_keeps_its_files(self, tmp_path: Path) -> None:
        """No gate re-entry (seed_feedback None): nothing is moved."""
        layout = _Layout(tmp_path)
        first = layout.write_round("first", 2)
        fo = FeatureOrchestrator(repo_root=layout.repo, worktree_manager=MagicMock(), quiet=True)
        feature = _feature()
        with patch("guardkit.orchestrator.feature_orchestrator.FeatureLoader.find_task",
                   side_effect=lambda f, tid: f.tasks[0]):
            asyncio.run(
                fo._execute_wave_parallel(
                    1, [TASK_ID], feature,
                    Worktree(task_id=FEATURE_ID, branch_name="b", path=layout.worktree,
                             base_branch="main"),
                )
            )
        for path_str in first:
            assert Path(path_str).exists()
        assert not any((f / "round-1").exists() for f in layout.folders())


class TestAFailedMoveNeverStopsTheRound:
    def test_a_failed_move_leaves_todays_behaviour(self, tmp_path: Path) -> None:
        layout = _Layout(tmp_path)
        layout.write_round("first", 1)
        feature = _feature()
        with patch("guardkit.orchestrator.turn_rounds.shutil.move",
                   side_effect=OSError("read-only")):
            _reopen(layout, feature, repair_turns=1, label="repair-1")
        # The round still ran and wrote its files over the old names, as today.
        assert json.loads(
            (layout.private / "coach_turn_1.json").read_text()
        )["round"] == "repair-1"

    def test_the_helper_never_raises(self, tmp_path: Path) -> None:
        assert archive_turn_files(TASK_ID, [tmp_path / "missing"]) is None
        with patch("guardkit.orchestrator.turn_rounds._unique_folders",
                   side_effect=RuntimeError("boom")):
            assert archive_turn_files(TASK_ID, [tmp_path]) is None

    def test_an_empty_folder_makes_no_round(self, tmp_path: Path) -> None:
        folder = tmp_path / "TASK"
        folder.mkdir()
        assert archive_turn_files(TASK_ID, [folder]) is None
        assert not (folder / "round-1").exists()


@dataclass
class _Said:
    """One recorded event (the recorder writes a dataclass's fields)."""

    said: str


class TestTheModelRecordMovesWithItsRound:
    """5 December 2026: the task's model record (``sdk_debug/``) is numbered
    by turn too, and a re-entry's turn 1 wiped the earlier round's
    ``sdk_debug/turn_1/``. It now moves into the same ``round-<N>/``."""

    @staticmethod
    def _record(layout: _Layout, label: str) -> None:
        from guardkit.orchestrator import sdk_debug

        for role in ("player", "coach"):
            debug_dir = sdk_debug.preserve_prompt(
                layout.worktree, TASK_ID, 1, role, f"{label} prompt", None
            )
            assert debug_dir is not None
            sdk_debug.preserve_event(debug_dir, _Said(f"{label} {role}"))

    @staticmethod
    def _said(debug_dir: Path) -> List[str]:
        lines = (debug_dir / "messages.jsonl").read_text().splitlines()
        return [json.loads(line)["said"] for line in lines]

    @pytest.mark.parametrize("status", ["completed", "failed"])
    def test_the_earlier_rounds_record_survives_the_new_turn_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
    ) -> None:
        monkeypatch.setenv("GUARDKIT_AUTOBUILD_PRESERVE_DEBUG", "1")
        layout = _Layout(tmp_path)
        layout.write_round("first", 1)
        self._record(layout, "first")

        _reopen(
            layout, _feature(), repair_turns=1, label="repair-1", status=status,
            round_writes=lambda label: self._record(layout, label),
        )

        kept = layout.wt_public / "round-1" / "sdk_debug" / "turn_1"
        assert self._said(kept) == ["first player"]
        assert self._said(kept / "coach") == ["first coach"]
        assert (kept / "prompt.txt").read_text() == "first prompt"
        live = layout.wt_public / "sdk_debug" / "turn_1"
        assert self._said(live) == ["repair-1 player"]
        assert self._said(live / "coach") == ["repair-1 coach"]
        # The turn files of that round went to the same folder.
        assert (layout.wt_public / "round-1" / "player_turn_1.json").exists()

    def test_a_record_alone_still_makes_a_round(self, tmp_path: Path) -> None:
        """An attempt cut off before any turn file was written still leaves
        its record, and that record is kept."""
        folder = tmp_path / TASK_ID
        record = folder / "sdk_debug" / "turn_1"
        record.mkdir(parents=True)
        (record / "messages.jsonl").write_text('{"said": "cut off"}\n')

        assert archive_turn_files(TASK_ID, [folder]) == 1
        kept = folder / "round-1" / "sdk_debug" / "turn_1" / "messages.jsonl"
        assert kept.read_text() == '{"said": "cut off"}\n'
        assert not (folder / "sdk_debug").exists()


class TestTheReviewDiffMovesWithItsRound:
    """13 December 2026: the review's whole diff of each turn
    (``review_diff_turn_<n>.diff``, written where ``build_review.diff_path``
    says) is numbered by turn like the turn files, but only ``*.json`` moved:
    a re-entry's turn 1 overwrote the earlier round's turn-1 diff, and the
    earlier round's later diffs stayed under the new round's names
    (FEAT-A0B7's last task kept its first review in ``round-1/`` but not the
    change it reviewed). The diffs now move into the same ``round-<N>/``."""

    @staticmethod
    def _diffs(layout: _Layout, label: str, turns: int) -> Dict[int, str]:
        from guardkit.orchestrator.build_review import diff_path

        written: Dict[int, str] = {}
        for turn in range(1, turns + 1):
            path = diff_path(TASK_ID, turn, layout.worktree)
            path.parent.mkdir(parents=True, exist_ok=True)
            written[turn] = f"diff --git a/{label}-{turn} b/{label}-{turn}\n"
            path.write_text(written[turn])
        return written

    @pytest.mark.parametrize("status", ["completed", "failed"])
    def test_each_round_keeps_its_own_diffs(self, tmp_path: Path, status: str) -> None:
        layout = _Layout(tmp_path)
        layout.write_round("first", 2)
        first = self._diffs(layout, "first", 2)
        # The diffs are written to the task's private folder, the one the
        # reviewer's records live in.
        assert (layout.private / "review_diff_turn_1.diff").read_text() == first[1]
        feature = _feature()

        repairs: Dict[str, Dict[int, str]] = {}
        _reopen(layout, feature, repair_turns=1, label="repair-1", status=status,
                round_writes=lambda label: repairs.update({label: self._diffs(layout, label, 1)}))
        _reopen(layout, feature, repair_turns=1, label="repair-2", status=status,
                round_writes=lambda label: repairs.update({label: self._diffs(layout, label, 1)}))

        round_1 = layout.private / "round-1"
        assert (round_1 / "review_diff_turn_1.diff").read_text() == first[1]
        assert (round_1 / "review_diff_turn_2.diff").read_text() == first[2]
        assert (round_1 / "coach_turn_2.json").exists()
        round_2 = layout.private / "round-2"
        assert (round_2 / "review_diff_turn_1.diff").read_text() == repairs["repair-1"][1]
        assert sorted(p.name for p in round_2.glob("*.diff")) == ["review_diff_turn_1.diff"]
        # The live names are the latest round's only.
        live = sorted(p.name for p in layout.private.glob("*.diff"))
        assert live == ["review_diff_turn_1.diff"]
        assert (layout.private / "review_diff_turn_1.diff").read_text() == repairs["repair-2"][1]

    def test_a_diff_alone_still_makes_a_round(self, tmp_path: Path) -> None:
        folder = tmp_path / TASK_ID
        folder.mkdir()
        (folder / "review_diff_turn_1.diff").write_text("diff --git a/x b/x\n")

        assert archive_turn_files(TASK_ID, [folder]) == 1
        assert (folder / "round-1" / "review_diff_turn_1.diff").read_text() == "diff --git a/x b/x\n"
        assert not (folder / "review_diff_turn_1.diff").exists()
