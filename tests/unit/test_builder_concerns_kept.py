"""The kept report carries the builder's own concerns (12 December 2026).

ai-transition docs/designs/builder-concerns-kept-2026-12-12.md. The report
GuardKit keeps for a task-work turn replaces the file the builder wrote, and
was rebuilt with ``"concerns": []``: in the 107 builder conversations kept
from 8 to 10 December the builder wrote concerns 58 times and the kept report
had lost them 54 times. TypeScript FEAT-75D2's TASK-WATCH-007 reported a
covered button that way, and the feature merged with it.
"""

import json

import pytest

from guardkit.orchestrator.agent_invoker import AgentInvoker, _read_builder_report
from guardkit.orchestrator.exceptions import TaskWorkResult
from guardkit.orchestrator.paths import TaskArtifactPaths

TASK = "TASK-WATCH-007"

#: TASK-WATCH-007's own report, FEAT-75D2 round 1 turn 1 (10 December 2026, from
#: its kept conversation), trimmed to the fields this test needs.
WATCH_007_CONCERNS = [
    "The ask button sits under the decorative circle of the empty state (`.am-empty--circles::before` overhangs "
    "the head by ~110px), so a real mouse event at the button's centre is hit-tested against the decoration and "
    "Playwright's actionability check refuses the click. The journey presses the control with "
    "`locator.dispatchEvent('click')`, which still runs the screen's own handler. This is a cosmetic overlap in "
    "the already-approved screen (apps/web/src/styles/components.css:1030), not in this task's files, so it is "
    "reported rather than changed.",
    "The failure sentence the screen shows is the API's mapped one — 'The list of organisations could not be "
    "built because the web search provider \"…\" answered none of its searches.' — not the agent package's "
    "SearchUnavailableError wording. The journey asserts the sentence equals the task record's own "
    "error.message, so it follows whatever the API publishes.",
]
WATCH_007_REPORT = {
    "task_id": TASK,
    "turn": 1,
    "tests_run": True,
    "tests_passed": True,
    "concerns": WATCH_007_CONCERNS,
    "requirements_remaining": [],
    "completion_promises": [{"criterion_id": "AC-001", "status": "complete", "evidence": "the journey passes"}],
}


@pytest.fixture
def worktree(tmp_path):
    path = tmp_path / "worktree"
    path.mkdir()
    return path


def rebuild(worktree, builder_file):
    """Run the rebuild as live: task-work's results already carry the promises.

    ``builder_file`` is the builder's own report (a dict), raw text, or None
    for no file at all. Returns the report GuardKit keeps.
    """
    autobuild = TaskArtifactPaths.ensure_autobuild_dir(TASK, worktree)
    (autobuild / "task_work_results.json").write_text(json.dumps({
        "completion_promises": WATCH_007_REPORT["completion_promises"],
        "tests_info": {"tests_run": True, "tests_passed": True, "output_summary": "3 specs passed"},
    }))
    path = TaskArtifactPaths.player_report_path(TASK, 1, worktree)
    if isinstance(builder_file, dict):
        path.write_text(json.dumps(builder_file))
    elif isinstance(builder_file, str):
        path.write_text(builder_file)
    invoker = AgentInvoker(worktree_path=worktree, max_turns_per_agent=30, sdk_timeout_seconds=60)
    invoker._create_player_report_from_task_work(TASK, 1, TaskWorkResult(success=True, output={}))
    return json.loads(path.read_text())


def test_task_7_concern_survives_the_rebuild(worktree):
    kept = rebuild(worktree, WATCH_007_REPORT)
    assert kept["concerns"] == WATCH_007_CONCERNS
    assert "components.css:1030" in kept["concerns"][0]
    assert kept["builder_report_file"] == "read"
    # The rest of the rebuild is as before: the promises came from task-work's results.
    assert kept["completion_promises"] == WATCH_007_REPORT["completion_promises"]
    assert kept["implementation_notes"].startswith("Implementation via task-work delegation")


def test_no_builder_file_still_makes_the_report(worktree):
    kept = rebuild(worktree, None)
    assert kept["concerns"] == []
    assert kept["builder_report_file"] == "missing"
    assert kept["completion_promises"] == WATCH_007_REPORT["completion_promises"]


def test_unreadable_builder_file_still_makes_the_report(worktree):
    kept = rebuild(worktree, '{"concerns": ["cut off')
    assert kept["concerns"] == []
    assert kept["builder_report_file"] == "unreadable"


def test_a_builder_file_that_is_not_an_object_is_unreadable(worktree):
    kept = rebuild(worktree, json.dumps(WATCH_007_CONCERNS))
    assert kept["concerns"] == []
    assert kept["builder_report_file"] == "unreadable"


def test_no_concerns_written_keeps_an_empty_list(worktree):
    report = {key: value for key, value in WATCH_007_REPORT.items() if key != "concerns"}
    kept = rebuild(worktree, report)
    assert kept["concerns"] == []
    assert kept["builder_report_file"] == "read"


@pytest.mark.parametrize("written, expected", [
    ("one concern as a sentence", ["one concern as a sentence"]),
    (["kept", "", "  ", None, [], {}], ["kept"]),
    ([{"id": "CONCERN-1", "title": "an object, as some builders write them"}],
     [{"id": "CONCERN-1", "title": "an object, as some builders write them"}]),
    ({"not": "a list"}, []),
])
def test_concerns_are_kept_as_the_builder_wrote_them(worktree, written, expected):
    kept = rebuild(worktree, {**WATCH_007_REPORT, "concerns": written})
    assert kept["concerns"] == expected


def test_a_cut_copy_is_passed_over_for_a_whole_one(tmp_path):
    """As the recovery of promises does: the worktree's copy cut off, the repository root's whole."""
    cut, whole = tmp_path / "worktree.json", tmp_path / "root.json"
    cut.write_text('{"concerns": ["cut off')
    whole.write_text(json.dumps(WATCH_007_REPORT))
    assert _read_builder_report([cut, whole]) == (WATCH_007_REPORT, "read")
    assert _read_builder_report([tmp_path / "none.json", cut]) == (None, "unreadable")
    assert _read_builder_report([tmp_path / "none.json"]) == (None, "missing")
