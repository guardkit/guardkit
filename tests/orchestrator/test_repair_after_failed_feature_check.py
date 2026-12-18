"""The repair after a failed whole-feature check (12 December 2026).

ai-transition docs/designs/repair-after-failed-feature-check-2026-12-12.md. FEAT-A0B7's
repair found the cause in the product's instructions to the model (an earlier task's file),
left it because it was "not in this task's file list", loosened the check instead, could not
reach the model to try anything, and was approved although its own run of the check failed.
These tests hold the four answers:

(a) the repair is told it may change any file this build changed, and they are named;
(b) it is told what the check expects is not to change, and the reviewer, which now reads a
    whole-feature repair turn, is told to report a turn that changed it;
(c) in a whole-feature repair round the builder's shell gets the check's model settings;
(d) a repair turn whose own run of the check failed goes back to the builder.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from guardkit.orchestrator import end_review
from guardkit.orchestrator.agent_invoker import AgentInvoker
from guardkit.orchestrator.feature_check import (
    BUILD_FILES_SHOWN,
    FeatureCheckAttempt,
    FeatureCheckRepair,
    build_changed_files,
    build_feature_check_feedback,
)
from guardkit.orchestrator.harness import AssistantMessageEvent, ResultMessageEvent
from tests.orchestrator.test_feature_check import (
    DOOR,
    REQUEST_WORDS,
    SCENARIO_TITLE,
    _WaveRecorder,
    _declaration,
    _git,
    _make_feature,
    _make_project,
    _run_build,
    _write,
)


def _attempt(**overrides: Any) -> FeatureCheckAttempt:
    values: Dict[str, Any] = dict(
        attempt=1,
        command="cd packages/agent && npm run live:check",
        candidate_sha="abc123",
        passed=False,
        exit_code=1,
        stdout_tail="assess: requirement 1 came back gap, which the example does not allow",
        failure_reason="exit=1, expected=0",
    )
    values.update(overrides)
    return FeatureCheckAttempt(**values)


# ---------------------------------------------------------------------------
# (a) and (b): what the repair is told
# ---------------------------------------------------------------------------


def test_released_callers_get_the_released_shape_with_the_narrower_rule() -> None:
    text = build_feature_check_feedback(_attempt(), request_words=REQUEST_WORDS, titles=[SCENARIO_TITLE])

    assert "must not edit it" in text
    assert "the answers it expects, and how strictly it compares" in text
    assert "you may correct that one fault; say so first in your report" in text
    assert "Any task of this build" not in text
    assert "FACTORY_MODEL_URL" not in text


def test_the_build_s_files_are_named_and_any_may_be_changed() -> None:
    files = ["packages/agent/src/work/assess-opportunity.ts", "packages/agent/scripts/live-model-check.ts"]

    text = build_feature_check_feedback(
        _attempt(), request_words=REQUEST_WORDS, titles=[], build_files=files
    )

    assert "Any task of this build may have written the code at fault" in text
    assert "its own task's file list does not limit it" in text
    for name in files:
        assert f"  - {name}" in text
    # The new paragraphs come after the request's words: what is above is as released.
    assert text.index(REQUEST_WORDS) < text.index("Any task of this build")


def test_a_long_list_is_cut_and_says_how_many_more() -> None:
    files = [f"src/file_{i}.txt" for i in range(BUILD_FILES_SHOWN + 7)]

    text = build_feature_check_feedback(_attempt(), request_words="", titles=[], build_files=files)

    assert f"  - src/file_{BUILD_FILES_SHOWN - 1}.txt" in text
    assert f"src/file_{BUILD_FILES_SHOWN}.txt" not in text
    assert "and 7 more" in text


def test_an_empty_list_says_none_and_an_unknown_list_says_nothing() -> None:
    empty = build_feature_check_feedback(_attempt(), request_words="", titles=[], build_files=[])
    unknown = build_feature_check_feedback(_attempt(), request_words="", titles=[], build_files=None)

    assert "  (none)" in empty
    assert "Any task of this build" not in unknown


def test_the_model_paragraph_only_when_the_shell_has_the_model() -> None:
    told = build_feature_check_feedback(_attempt(), request_words="", titles=[], model_in_shell=True)
    untold = build_feature_check_feedback(_attempt(), request_words="", titles=[], model_in_shell=False)

    assert "$FACTORY_MODEL_URL, model $FACTORY_MODEL_NAME" in told
    assert "finish when it passes there" in told
    assert "FACTORY_MODEL" not in untold


def _repo_with_history(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    _write(root, "README.md", "start\n")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True,
                          check=True).stdout.strip()
    _write(root, "src/assess.ts", "export const x = 1;\n")
    _write(root, "scripts/check.ts", "check\n")
    _write(root, ".guardkit/autobuild/FEAT-X/record.json", "{}\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "the build")
    return root, base


def test_the_build_s_files_come_from_git_without_guardkit_s_records(tmp_path: Path) -> None:
    root, base = _repo_with_history(tmp_path)

    assert build_changed_files(root, base) == ["scripts/check.ts", "src/assess.ts"]
    assert build_changed_files(root, None) is None
    assert build_changed_files(root, "0" * 40) is None


def test_the_list_leaves_out_what_the_repair_round_refuses(tmp_path: Path) -> None:
    """The design check of 12 December: the 0DC9 list named .env.example and
    the task files, which the repair round sends back (FEAT-6E4E, FEAT-5C77)."""
    root, base = _repo_with_history(tmp_path)
    _write(root, ".env.example", "MODEL_URL=\n")
    _write(root, "tasks/backlog/TASK-X-001.md", "---\nid: TASK-X-001\n---\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "more of the build")

    assert build_changed_files(root, base) == ["scripts/check.ts", "src/assess.ts"]


def test_the_list_keeps_the_build_s_files_when_protection_cannot_be_worked_out(
    tmp_path: Path, monkeypatch
) -> None:
    from guardkit.orchestrator import repair_round

    root, base = _repo_with_history(tmp_path)

    def broken(_worktree):
        raise OSError("unreadable")

    monkeypatch.setattr(repair_round, "protected_files", broken)
    assert build_changed_files(root, base) == ["scripts/check.ts", "src/assess.ts"]


def _feature_base(worktree: Path, base: str) -> None:
    _write(worktree, ".guardkit/autobuild/FEAT-TEST/feature_base.json",
           json.dumps({"feature_base_commit": base}))


def test_the_live_repair_is_told_the_build_s_files_and_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", DOOR)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    repo_root, worktree = _make_project(tmp_path, declaration=_declaration("sh qa/feature-check.sh"))
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, text=True,
                          check=True).stdout.strip()
    _write(worktree, "src/instructions.txt", "say gap or unknown\n")
    _feature_base(worktree, base)
    feature = _make_feature(worktree)
    recorder = _WaveRecorder(worktree)

    _run_build(repo_root, worktree, feature, recorder, orchestrator_kwargs={"model": "flash-next-t06"})

    repair = recorder.feedback[1]
    assert "  - src/instructions.txt" in repair
    assert ".guardkit/" not in repair.split("are left out):")[1]
    assert "$FACTORY_MODEL_URL, model $FACTORY_MODEL_NAME" in repair


def _capture_repair_records(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    from guardkit.orchestrator import feature_orchestrator

    made: List[Any] = []

    def _record(*args: Any, **kwargs: Any) -> Any:
        made.append(FeatureCheckRepair(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(feature_orchestrator, "FeatureCheckRepair", _record)
    return made


@pytest.mark.parametrize("door", [DOOR, "https://api.example.com/v1"])
def test_the_text_and_the_builder_s_shell_come_from_one_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    """The repair is told the model is in its shell exactly when the record
    carries the settings its shell is given, whatever the builder's own model
    name says."""
    monkeypatch.setenv("OPENAI_BASE_URL", door)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    made = _capture_repair_records(monkeypatch)
    repo_root, worktree = _make_project(tmp_path, declaration=_declaration("sh qa/feature-check.sh"))
    feature = _make_feature(worktree)
    recorder = _WaveRecorder(worktree)

    _run_build(repo_root, worktree, feature, recorder, orchestrator_kwargs={"model": "flash-next-t06"})

    told = "$FACTORY_MODEL_URL" in recorder.feedback[1]
    carried = made[0].shell_settings
    assert told == bool(carried)
    if door == DOOR:
        assert carried == {"FACTORY_MODEL_URL": DOOR, "FACTORY_MODEL_NAME": "flash-next-t06"}
    # The builder's shell takes the record's settings, not its own model name.
    assert _autobuild(made[0], None)._repair_model_settings() == carried


def test_without_the_model_the_live_repair_is_not_told_about_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", DOOR)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    repo_root, worktree = _make_project(tmp_path, declaration=_declaration("sh qa/feature-check.sh"))
    feature = _make_feature(worktree)
    recorder = _WaveRecorder(worktree)

    _run_build(repo_root, worktree, feature, recorder)

    assert "FACTORY_MODEL" not in recorder.feedback[1]
    assert "Any task of this build may have written the code at fault" in recorder.feedback[1]


# ---------------------------------------------------------------------------
# (c) the builder's shell in a whole-feature repair round
# ---------------------------------------------------------------------------


def _autobuild(repair: Any, model: Any):
    from guardkit.orchestrator.autobuild import AutoBuildOrchestrator

    orchestrator = AutoBuildOrchestrator.__new__(AutoBuildOrchestrator)
    orchestrator._feature_check_repair = repair
    orchestrator._model_name = model
    return orchestrator


def test_a_repair_round_s_builder_gets_the_check_s_model_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", DOOR)
    monkeypatch.setenv("GUARDKIT_FEATURE_CHECK_MODEL", "product-check")
    repair = FeatureCheckRepair(failed_attempt=_attempt())

    assert _autobuild(repair, "flash-next-t06")._repair_model_settings() == {
        "FACTORY_MODEL_URL": DOOR, "FACTORY_MODEL_NAME": "product-check",
    }
    assert _autobuild(None, "flash-next-t06")._repair_model_settings() == {}


def test_a_hosted_address_gives_the_repair_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.com/v1")
    repair = FeatureCheckRepair(failed_attempt=_attempt())

    assert _autobuild(repair, "flash-next-t06")._repair_model_settings() == {}


def test_settings_the_record_carries_win_over_the_builder_s_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", DOOR)
    monkeypatch.setenv("GUARDKIT_FEATURE_CHECK_MODEL", "product-check")
    carried = {"FACTORY_MODEL_URL": DOOR, "FACTORY_MODEL_NAME": "product-check"}

    with_settings = FeatureCheckRepair(failed_attempt=_attempt(), shell_settings=carried)
    assert _autobuild(with_settings, None)._repair_model_settings() == carried
    without = FeatureCheckRepair(failed_attempt=_attempt(), shell_settings={})
    assert _autobuild(without, "flash-next-t06")._repair_model_settings() == {}


def _bare_invoker(tmp_path: Path) -> AgentInvoker:
    invoker = AgentInvoker.__new__(AgentInvoker)
    invoker.worktree_path = tmp_path
    return invoker


def test_the_builder_s_harness_is_given_the_settings_only_when_set(tmp_path: Path) -> None:
    invoker = _bare_invoker(tmp_path)
    assert invoker._player_shell_kwargs() == {}, "an invoker built before the setting existed"

    invoker.player_shell_settings = {}
    assert invoker._player_shell_kwargs() == {}

    invoker.player_shell_settings = {"FACTORY_MODEL_URL": DOOR}
    assert invoker._player_shell_kwargs() == {"shell_settings": {"FACTORY_MODEL_URL": DOOR}}


def test_the_direct_builder_path_passes_the_settings_to_its_harness(tmp_path: Path) -> None:
    invoker = _bare_invoker(tmp_path)
    invoker.player_shell_settings = {"FACTORY_MODEL_URL": DOOR, "FACTORY_MODEL_NAME": "product-check"}
    invoker._last_session_id = None
    invoker.extract_acceptance_criteria = MagicMock(return_value=None)  # type: ignore[method-assign]
    invoker._build_player_prompt = MagicMock(return_value="prompt")  # type: ignore[method-assign]
    seen: List[Dict[str, Any]] = []

    async def _iwr(**kwargs):
        seen.append(kwargs)
        raise RuntimeError("stop here")

    invoker._invoke_with_role = _iwr  # type: ignore[method-assign]
    asyncio.run(invoker._invoke_player_direct(task_id="TASK-1", turn=1, requirements="r"))

    assert seen and seen[0]["shell_settings"] == invoker.player_shell_settings


# ---------------------------------------------------------------------------
# (b) the reviewer reads a whole-feature repair turn; (d) a failed own run goes back
# ---------------------------------------------------------------------------


def _record(**overrides: Any) -> Dict[str, Any]:
    record: Dict[str, Any] = {
        "command": "cd packages/agent && npm run live:check",
        "ran": True,
        "outcome": "failed",
        "exit_code": 1,
        "timed_out": False,
        "stdout_tail": "assess: requirement 1 came back gap\nlive model check: FAILED.",
        "stderr_tail": "",
        "candidate_sha": "def456",
        "skipped_reason": None,
        "previous_failed_attempt": {"outcome": "failed", "exit_code": 1, "stdout_tail": "before"},
        "request_words": REQUEST_WORDS,
    }
    record.update(overrides)
    return record


def _bundle(record: Any = None):
    from guardkit.orchestrator.quality_gates.coach_evidence import CoachEvidenceBundle

    bundle = CoachEvidenceBundle(gathering_status="complete")
    if record is not None:
        bundle.whole_feature_check = record
    return bundle


def _coach(tmp_path: Path, bundle, verdict: str = "approve"):
    invoker = _bare_invoker(tmp_path)
    invoker.sdk_timeout_seconds = 600
    invoker._calculate_sdk_timeout = MagicMock(return_value=600)  # type: ignore[method-assign]
    calls: List[Dict[str, Any]] = []

    async def _iwr(**kwargs):
        calls.append(kwargs)
        if not kwargs.get("synthesis"):
            return (None, [AssistantMessageEvent(text="nothing to add"), ResultMessageEvent(session_id=None)])
        text = ('```json\n{"task_id": "TASK-R-001", "turn": 1, "decision": "%s", '
                '"rationale": "read the repair", "issues": []}\n```' % verdict)
        return (None, [AssistantMessageEvent(text=text), ResultMessageEvent(session_id=None)])

    invoker._invoke_with_role = _iwr  # type: ignore[method-assign]
    result = asyncio.run(invoker.invoke_coach(
        task_id="TASK-R-001", turn=1, requirements="reqs",
        player_report={"files_modified": ["src/foo.py"]}, evidence_bundle=bundle,
    ))
    return result, calls


def test_the_reviewer_reads_a_whole_feature_repair_turn(tmp_path: Path) -> None:
    assert not end_review.per_task_review_on()

    result, calls = _coach(tmp_path, _bundle(_record(outcome="passed", exit_code=0)))

    assert [bool(c.get("synthesis")) for c in calls] == [False, True]
    assert result.report["decision"] == "approve"
    assert result.report["rationale"] == "read the repair"
    verdict_prompt = calls[1]["prompt"]
    assert "## The project's whole-feature check" in verdict_prompt
    assert "has not repaired the product" in verdict_prompt
    assert "is not OUTSIDE_TASK" in verdict_prompt


def test_an_ordinary_turn_still_gets_no_reviewer(tmp_path: Path) -> None:
    result, calls = _coach(tmp_path, _bundle())

    assert calls == []
    assert "end review" in result.report["rationale"]


def test_a_repair_whose_own_check_run_failed_goes_back(tmp_path: Path) -> None:
    result, _ = _coach(tmp_path, _bundle(_record()))

    assert result.report["decision"] == "feedback"
    first = result.report["issues"][0]
    assert first["category"] == "whole_feature_check"
    assert "still fails (exit=1, expected=0)" in first["description"]
    assert "live model check: FAILED." in first["test_output"]


def test_a_timed_out_own_run_goes_back_too(tmp_path: Path) -> None:
    result, _ = _coach(tmp_path, _bundle(_record(exit_code=None, timed_out=True, stdout_tail="")))

    assert result.report["decision"] == "feedback"
    assert "it timed out" in result.report["issues"][0]["description"]


@pytest.mark.parametrize(
    "record",
    [
        _record(outcome="passed", exit_code=0),
        _record(ran=False, outcome=None, exit_code=None, skipped_reason="parallel_wave"),
        _record(outcome="could_not_run", exit_code=0),
    ],
    ids=["passed", "not-run", "could-not-run"],
)
def test_only_a_run_that_failed_sends_the_turn_back(tmp_path: Path, record: Dict[str, Any]) -> None:
    result, _ = _coach(tmp_path, _bundle(record))

    assert result.report["decision"] == "approve"
    assert not any(i.get("category") == "whole_feature_check" for i in result.report["issues"])


# ---------------------------------------------------------------------------
# Version 2 (16 December 2026): rebuilt on the release that gives the repair the
# model server's refusal, and the reviewer is shown the same lines.
# ---------------------------------------------------------------------------

SERVER_SAYS = "System message must be at the beginning of the conversation."


def _model_calls(message: str = SERVER_SAYS, *, refusals: int = 1, calls: int = 3) -> Dict[str, Any]:
    return {
        "calls": calls,
        "failed": refusals,
        "refusals": [
            {"status": 400, "method": "POST", "path": "/v1/chat/completions",
             "message": message if refusals == 1 else f"{message} ({i})", "count": 1,
             "first_at": "2026-12-10T02:13:33Z"}
            for i in range(refusals)
        ],
        "refusals_not_kept": 0,
    }


def test_the_repair_text_keeps_both_the_released_lines_and_version_1_s() -> None:
    """The one conflict: main's protected-file clause and refusal lines stay where
    main puts them; version 1's rule replaces the old sentence and its paragraphs
    go at the end."""
    from guardkit.orchestrator.protected_paths import PROTECTED_FILE_CLAUSE

    text = build_feature_check_feedback(
        _attempt(model_calls=_model_calls()), request_words=REQUEST_WORDS, titles=[SCENARIO_TITLE],
        build_files=["src/assess.py"], model_in_shell=True,
    )

    assert "The check is the project's, and you must not edit it." not in text
    assert "and why. " + PROTECTED_FILE_CLAUSE in text
    order = [
        "the answers it expects, and how strictly it compares",
        PROTECTED_FILE_CLAUSE,
        "Check command:",
        "Result: exit=1, expected=0",
        "THE FACTORY'S MODEL REFUSED CALLS DURING THIS CHECK.",
        SERVER_SAYS,
        "stdout (last",
        REQUEST_WORDS,
        "Any task of this build may have written the code at fault",
        "$FACTORY_MODEL_URL, model $FACTORY_MODEL_NAME",
    ]
    positions = [text.index(piece) for piece in order]
    assert positions == sorted(positions)


def _section(record: Dict[str, Any]) -> str:
    return AgentInvoker._render_whole_feature_check_section(_bundle(record))


def _parts(section: str) -> tuple[str, str]:
    """This turn's part and the failed attempt's part of the section."""
    own, before = section.split("### On the code that failed before")
    return own.split("### On this turn's code")[1], before


def test_the_reviewer_sees_the_server_s_refusal_for_the_failed_attempt() -> None:
    previous = {"outcome": "failed", "exit_code": 1, "stdout_tail": "the model could not be reached",
                "model_calls": _model_calls()}
    own, before = _parts(_section(_record(outcome="passed", exit_code=0, previous_failed_attempt=previous,
                                          model_calls={"calls": 3, "failed": 0, "refusals": []})))

    assert "the factory's model server refused calls the check made" in before
    assert f"400 to POST /v1/chat/completions (1 time): {SERVER_SAYS}" in before
    assert "1 of those calls got an error reply" in before
    # The server's words come before the check's own wording of the failure.
    assert before.index(SERVER_SAYS) < before.index("the model could not be reached")
    assert "refused" not in own.lower()


def test_the_reviewer_sees_the_server_s_refusal_for_the_turn_s_own_run() -> None:
    own, before = _parts(_section(_record(model_calls=_model_calls())))

    assert f"400 to POST /v1/chat/completions (1 time): {SERVER_SAYS}" in own
    assert "THE FACTORY'S MODEL REFUSED CALLS DURING THIS CHECK." in own
    assert "refused" not in before.lower()


def test_no_refusal_means_the_section_is_as_released() -> None:
    plain = _section(_record())
    no_calls = _section(_record(model_calls={}))
    none_refused = _section(_record(
        model_calls={"calls": 4, "failed": 0, "refusals": [], "refusals_not_kept": 0},
        previous_failed_attempt={"outcome": "failed", "exit_code": 1, "stdout_tail": "before",
                                 "model_calls": {"calls": 2, "failed": 0, "refusals": []}},
    ))

    assert plain == no_calls == none_refused
    assert "refused" not in plain.lower()


def test_the_refusal_lines_share_the_run_s_size_limit() -> None:
    limit = AgentInvoker._COACH_WHOLE_FEATURE_OUTPUT_LIMIT
    long_output = "x" * (2 * limit)
    many = _model_calls("y" * 1500, refusals=20)
    own, _ = _parts(_section(_record(stdout_tail=long_output, stderr_tail="e" * 300, model_calls=many)))

    blocks = own.split("~~~text\n")[1:]
    refusal_block, stdout_block, stderr_block = (b.split("\n~~~")[0] for b in blocks)
    assert refusal_block.startswith("THE FACTORY'S MODEL REFUSED CALLS DURING THIS CHECK.")
    assert refusal_block.endswith("…[cut]")
    assert len(refusal_block) <= limit // 2 + len(" …[cut]")
    assert stderr_block == "e" * 300, "stderr keeps its floor"
    assert len(refusal_block) + len(stdout_block) + len(stderr_block) <= limit + len(" …[cut]")


def test_the_reviewer_s_prompt_carries_the_server_s_words(tmp_path: Path) -> None:
    previous = {"outcome": "failed", "exit_code": 1, "stdout_tail": "the model could not be reached",
                "model_calls": _model_calls()}
    _, calls = _coach(tmp_path, _bundle(_record(outcome="passed", exit_code=0,
                                                previous_failed_attempt=previous)))

    assert SERVER_SAYS in calls[1]["prompt"]
