"""The end review is shown what the builders reported (12 December 2026).

ai-transition docs/designs/builder-concerns-kept-2026-12-12.md. TypeScript watch
(FEAT-75D2) merged with its ask button covered by a decorative circle. The
builder of its browser test met the cover, pressed the button with a dispatched
event and wrote the cover into its report's concerns; the end review was never
shown that. The review's prompt now carries every builder's concerns after the
change, with one lead sentence, in a bounded section. No model is called here.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from guardkit.orchestrator import end_review
from guardkit.orchestrator.agent_invoker import AgentInvoker

#: The real one review, kept before the suite's fence (tests/conftest.py) replaces it for every test.
_REAL_REVIEW_ONCE = end_review._review_once

#: TASK-WATCH-007's own concern, FEAT-75D2 round 1 turn 1 (10 December 2026).
COVERED_BUTTON = (
    "The ask button sits under the decorative circle of the empty state (`.am-empty--circles::before` overhangs "
    "the head by ~110px), so a real mouse event at the button's centre is hit-tested against the decoration and "
    "Playwright's actionability check refuses the click. The journey presses the control with "
    "`locator.dispatchEvent('click')`, which still runs the screen's own handler. This is a cosmetic overlap in "
    "the already-approved screen (apps/web/src/styles/components.css:1030), not in this task's files, so it is "
    "reported rather than changed."
)


def _feature(*ids: str) -> SimpleNamespace:
    return SimpleNamespace(id="FEAT-75D2", tasks=[SimpleNamespace(id=i, name=f"the {i} task") for i in ids])


def _report(worktree: Path, rel: str, concerns: Any) -> None:
    path = worktree / ".guardkit" / "autobuild" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"concerns": concerns}), encoding="utf-8")


def test_the_covered_button_concern_reaches_the_review_s_section(tmp_path: Path) -> None:
    # FEAT-75D2's round 2: task 7's first build is in round-1/, its repair (no concerns) at the top.
    _report(tmp_path, "TASK-WATCH-007/round-1/player_turn_1.json", [COVERED_BUTTON])
    _report(tmp_path, "TASK-WATCH-007/player_turn_1.json", [])
    _report(tmp_path, "TASK-WATCH-006/player_turn_1.json", [])

    section = end_review.builder_concerns_section(_feature("TASK-WATCH-006", "TASK-WATCH-007"), tmp_path)

    assert section.startswith("\n## What the builders reported\n\n" + end_review.BUILDER_CONCERNS_LEAD + "\n")
    assert "TASK-WATCH-007 (the TASK-WATCH-007 task):" in section
    assert "components.css:1030" in section
    assert "TASK-WATCH-006" not in section, "a task with no concerns gets no heading"


def test_the_lead_is_one_sentence_naming_no_tool() -> None:
    lead = end_review.BUILDER_CONCERNS_LEAD
    assert lead.count(".") == 1 and lead.endswith(".")
    assert "leads to check for yourself" in lead and "not findings" in lead and "pass over a fault" in lead
    for tool in ("Playwright", "dispatch", "pytest", "click", "browser"):
        assert tool.lower() not in lead.lower()


def test_no_concerns_anywhere_leaves_the_prompt_as_released(tmp_path: Path) -> None:
    _report(tmp_path, "TASK-A/player_turn_1.json", [])
    _report(tmp_path, "TASK-B/player_turn_2.json", ["", "   ", None])
    assert end_review.builder_concerns_section(_feature("TASK-A", "TASK-B", "TASK-C"), tmp_path) == ""
    assert end_review.builder_concerns_section(_feature(), tmp_path) == ""


def test_every_round_and_turn_counts_oldest_first_each_concern_once(tmp_path: Path) -> None:
    _report(tmp_path, "TASK-A/round-2/player_turn_1.json", ["second round"])
    _report(tmp_path, "TASK-A/round-1/player_turn_2.json", ["first round, turn 2", "said twice"])
    _report(tmp_path, "TASK-A/round-1/player_turn_1.json", ["first round, turn 1", "said   twice"])
    _report(tmp_path, "TASK-A/player_turn_1.json", "the repair, written as one sentence")

    section = end_review.builder_concerns_section(_feature("TASK-A"), tmp_path)

    shown = [line[2:] for line in section.splitlines() if line.startswith("- ")]
    assert shown == ["first round, turn 1", "said twice", "first round, turn 2", "second round",
                     "the repair, written as one sentence"]


def test_a_concern_written_as_an_object_is_shown_as_written(tmp_path: Path) -> None:
    _report(tmp_path, "TASK-A/player_turn_1.json", [{"id": "CONCERN-1", "title": "off by one"}])
    section = end_review.builder_concerns_section(_feature("TASK-A"), tmp_path)
    assert '- {"id": "CONCERN-1", "title": "off by one"}' in section


def test_an_unreadable_report_or_a_missing_folder_is_passed_over(tmp_path: Path) -> None:
    broken = tmp_path / ".guardkit" / "autobuild" / "TASK-A" / "player_turn_1.json"
    broken.parent.mkdir(parents=True)
    broken.write_text('{"concerns": ["cut', encoding="utf-8")
    _report(tmp_path, "TASK-A/player_turn_2.json", ["readable"])
    _report(tmp_path, "TASK-B/player_turn_1.json", {"not": "a list"})

    section = end_review.builder_concerns_section(_feature("TASK-A", "TASK-B", "TASK-GONE"), tmp_path)

    assert "- readable" in section and "TASK-B" not in section and "TASK-GONE" not in section


def test_thirty_tasks_of_long_concerns_stay_within_the_bound(tmp_path: Path) -> None:
    ids = [f"TASK-{n:03d}" for n in range(30)]
    for task in ids:
        _report(tmp_path, f"{task}/player_turn_1.json", [f"{task} " + "x" * 900, "second " + "y" * 900, "third"])

    section = end_review.builder_concerns_section(_feature(*ids), tmp_path)

    assert len(section) <= end_review.BUILDER_CONCERNS_CHARS, "the whole section, headings and lead included"
    assert all(f"{task} (the {task} task):\n- {task} x" in section for task in ids), \
        "every task keeps its heading and first concern"
    assert section.rstrip().endswith("(60 more concern(s) left out for length.)")


def test_very_many_tasks_still_stay_within_the_bound_and_count_the_rest(tmp_path: Path) -> None:
    ids = [f"TASK-{n:03d}" for n in range(100)]
    for task in ids:
        _report(tmp_path, f"{task}/player_turn_1.json", [f"{task} " + "x" * 900])

    section = end_review.builder_concerns_section(_feature(*ids), tmp_path)

    assert len(section) <= end_review.BUILDER_CONCERNS_CHARS
    shown = [task for task in ids if f"{task} (" in section]
    assert shown == ids[: len(shown)] and 0 < len(shown) < 100, "tasks in order, the rest counted"
    assert section.rstrip().endswith(f"({100 - len(shown)} more concern(s) left out for length.)")


def test_the_closing_count_is_every_concern_not_shown_and_no_more(tmp_path: Path) -> None:
    """Each concern is counted once: a task whose later concerns were skipped, and which then does not fit."""
    ids = [f"TASK-{n:03d}" for n in range(100)]
    for task in ids:
        _report(tmp_path, f"{task}/player_turn_1.json", [f"{task} " + "x" * 900, "second " + "y" * 900])

    section = end_review.builder_concerns_section(_feature(*ids), tmp_path)

    assert len(section) <= end_review.BUILDER_CONCERNS_CHARS
    shown = sum(1 for line in section.splitlines() if line.startswith("- "))
    assert 0 < shown < 200
    assert section.rstrip().endswith(f"({200 - shown} more concern(s) left out for length.)")


def test_one_task_s_concern_is_cut_to_the_concern_limit(tmp_path: Path) -> None:
    _report(tmp_path, "TASK-A/player_turn_1.json", ["z" * 5000])
    section = end_review.builder_concerns_section(_feature("TASK-A"), tmp_path)
    (line,) = [line for line in section.splitlines() if line.startswith("- ")]
    assert len(line[2:]) == end_review.CONCERN_CHARS and line.endswith("…")
    assert "left out" not in section


def test_a_section_that_cannot_be_made_is_left_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _report(tmp_path, "TASK-A/player_turn_1.json", ["a concern"])

    def _broken(task_dir: Path):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(end_review, "_task_concerns", _broken)
    assert end_review.builder_concerns_section(_feature("TASK-A"), tmp_path) == ""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True).stdout.strip()


def test_one_review_s_prompt_carries_the_section_after_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _git(worktree, "init", "-q", "-b", "main")
    _git(worktree, "config", "user.email", "test@example.com")
    _git(worktree, "config", "user.name", "Test")
    (worktree / "README.md").write_text("a project\n")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-q", "-m", "start")
    base = _git(worktree, "rev-parse", "HEAD")
    (worktree / "app.css").write_text(".circle { top: -110px; }\n")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-q", "-m", "a task's checkpoint")
    # The reports are in the worktree and not committed, as in a build.
    _report(worktree, "TASK-WATCH-007/round-1/player_turn_1.json", [COVERED_BUTTON])
    seen: Dict[str, Any] = {}

    async def _session(self, feature_id, round_number, prompt, seconds, grace_seconds, **_):
        seen["prompt"] = prompt
        seen["reports_in_copy"] = (Path(self.worktree_path) / ".guardkit" / "autobuild").exists()
        return "NO FAULTS"

    monkeypatch.setattr(AgentInvoker, "invoke_end_review", _session)
    orchestrator = SimpleNamespace(sdk_timeout=None, timeout_multiplier=1.0, model=None, coach_model=None,
                                   _emitter=None, repo_root=str(tmp_path))
    _REAL_REVIEW_ONCE(orchestrator, _feature("TASK-WATCH-007"), SimpleNamespace(path=worktree), base,
                      "Ask for organisations.", 2, 60)

    prompt = seen["prompt"]
    assert "+.circle { top: -110px; }" in prompt
    assert prompt.index("+.circle") < prompt.index("## What the builders reported") < prompt.index("## What to do")
    assert "components.css:1030" in prompt
    assert not seen["reports_in_copy"], "the review's copy holds the code only, as before"
