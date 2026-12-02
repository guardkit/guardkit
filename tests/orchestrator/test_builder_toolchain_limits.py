"""The builder is told the toolchain settings' limits, and can repair a rejected block.

2 December 2026 (FEAT-DD93; ai-transition docs/designs/factory-faults-1-2-2026-12-02.md,
change L builder half and fault 2 b2). A builder raised ``feature_check_timeout``
past its limit; the whole ``toolchain:`` block was then rejected and the builder's
start-up refused, so it never saw the error and could not repair its own edit.

* The limits line is generated from the schema's own field bounds: these tests
  check it against what the schema really enforces, and that it follows a
  changed bound.
* The prompt carries the line, and the rejection reason when the working copy's
  block is rejected; a well-formed block adds no reason.
* The builder's start-up reads the task's pinned copy only when given a reader
  and only when the working copy is rejected (selector tests:
  ``tests/orchestrator/harness/test_selector.py``,
  ``TestRequiredPlayerSelection``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional

import pytest
from pydantic import BaseModel, ConfigDict, Field

from guardkit.orchestrator.agent_invoker import AgentInvoker
from guardkit.orchestrator.exceptions import AgentInvocationError
from guardkit.orchestrator.harness.selector import _parse_player_project_inputs
from guardkit.orchestrator.prompts import clear_cache
from guardkit.orchestrator.toolchain_declaration import (
    ToolchainDeclaration,
    _ToolchainCommands,
    builder_settings_section,
    parse_toolchain_block,
    toolchain_block_problem,
    toolchain_limits_text,
    toolchain_setting_limits,
    toolchain_snapshot_paths,
)

_OVER_LIMIT = "toolchain:\n  test: make check\n  feature_check_timeout: 16200\n"
_WELL_FORMED = "toolchain:\n  test: make check\n  feature_check_timeout: 900\n"


def _numeric_bounds(model: type) -> Dict[str, tuple]:
    """(lowest, highest) per bounded field, read independently of the code under test."""
    found = {}
    for name, info in model.model_fields.items():
        low = high = None
        for bound in info.metadata:
            low = getattr(bound, "ge", low)
            high = getattr(bound, "le", high)
        if low is not None or high is not None:
            found[name] = (low, high)
    return found


# ---------------------------------------------------------------------------
# The generated line
# ---------------------------------------------------------------------------


class TestLimitsLine:
    def test_feature_check_timeout_range_is_stated(self) -> None:
        text = toolchain_limits_text()
        assert "`feature_check_timeout`: from 1 to 3600 seconds" in text
        assert "reject the whole `toolchain:` block and stop the build" in text

    def test_every_bounded_setting_is_listed_with_the_bounds_the_schema_enforces(
        self,
    ) -> None:
        bounds = _numeric_bounds(_ToolchainCommands)
        assert "feature_check_timeout" in bounds  # the case that started this
        text = toolchain_limits_text()
        for name, (low, high) in bounds.items():
            assert f"`{name}`: from {low} to {high}" in text
            # What the line says is what the factory really accepts and refuses.
            parse_toolchain_block({"test": "make check", name: high})
            parse_toolchain_block({"test": "make check", name: low})
            with pytest.raises(ValueError):
                parse_toolchain_block({"test": "make check", name: high + 1})
            with pytest.raises(ValueError):
                parse_toolchain_block({"test": "make check", name: low - 1})

    def test_nothing_unbounded_is_listed(self) -> None:
        listed = {name for name, _, _ in toolchain_setting_limits()}
        assert listed == set(_numeric_bounds(_ToolchainCommands))

    def test_the_line_follows_a_changed_bound(self) -> None:
        class Wider(BaseModel):
            model_config = ConfigDict(extra="forbid")
            feature_check_timeout: int = Field(default=600, ge=1, le=7200)

        text = toolchain_limits_text(Wider)
        assert "`feature_check_timeout`: from 1 to 7200 seconds" in text
        assert "3600" not in text
        assert toolchain_limits_text(Wider) != toolchain_limits_text()

    def test_bounds_inside_nested_settings_are_found(self) -> None:
        class Part(BaseModel):
            retries: int = Field(default=1, ge=0, le=5)

        class Root(BaseModel):
            parts: Optional[Dict[str, Part]] = None

        assert toolchain_setting_limits(Root) == [("retries", "0", "5")]
        assert "`retries`: from 0 to 5\n" in toolchain_limits_text(Root)


# ---------------------------------------------------------------------------
# The rejection reason
# ---------------------------------------------------------------------------


class TestRejectionReason:
    def test_names_the_field_the_limit_and_the_value(self) -> None:
        problem = toolchain_block_problem(_OVER_LIMIT)
        assert problem is not None
        assert "feature_check_timeout" in problem
        assert "3600" in problem
        assert "16200" in problem

    @pytest.mark.parametrize(
        "text",
        [None, _WELL_FORMED, "autobuild: {}\n", "not: [valid", "- a list\n"],
    )
    def test_no_reason_when_the_block_loads_or_is_absent(
        self, text: Optional[str]
    ) -> None:
        assert toolchain_block_problem(text) is None

    def test_section_for_a_well_formed_copy_is_the_limits_only(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(_WELL_FORMED)
        assert builder_settings_section(tmp_path) == toolchain_limits_text()

    def test_section_for_a_rejected_copy_carries_the_reason(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(_OVER_LIMIT)
        section = builder_settings_section(tmp_path)
        assert "do not load" in section
        assert "pinned copy" in section
        assert "16200" in section
        assert section.endswith(toolchain_limits_text())


# ---------------------------------------------------------------------------
# The builder prompts
# ---------------------------------------------------------------------------


@pytest.fixture
def invoker(tmp_path: Path) -> AgentInvoker:
    clear_cache()
    worktree = tmp_path / "worktree"
    (worktree / ".guardkit").mkdir(parents=True)
    yield AgentInvoker(worktree_path=worktree)
    clear_cache()


class TestBuilderPrompts:
    def test_task_work_prompt_carries_the_limits(self, invoker: AgentInvoker) -> None:
        (invoker.worktree_path / ".guardkit" / "config.yaml").write_text(_WELL_FORMED)
        prompt = invoker._build_autobuild_implementation_prompt(
            task_id="TASK-1", requirements="Do the thing"
        )
        assert prompt.count(toolchain_limits_text()) == 1
        assert "do not load" not in prompt

    def test_task_work_prompt_carries_the_rejection(
        self, invoker: AgentInvoker
    ) -> None:
        (invoker.worktree_path / ".guardkit" / "config.yaml").write_text(_OVER_LIMIT)
        prompt = invoker._build_autobuild_implementation_prompt(
            task_id="TASK-1", requirements="Do the thing", turn=2, max_turns=5
        )
        assert "do not load" in prompt
        assert "16200" in prompt

    def test_direct_prompt_carries_the_limits_and_the_rejection(
        self, invoker: AgentInvoker
    ) -> None:
        (invoker.worktree_path / ".guardkit" / "config.yaml").write_text(_OVER_LIMIT)
        prompt = invoker._build_player_prompt("TASK-1", 2, "Do the thing", None)
        assert prompt.count(toolchain_limits_text()) == 1
        assert "16200" in prompt

    def test_pinned_reader_reads_the_task_snapshot(
        self, invoker: AgentInvoker
    ) -> None:
        assert invoker._pinned_toolchain_reader(None) is None
        reader = invoker._pinned_toolchain_reader("TASK-1")
        assert reader() is None  # nothing pinned yet
        paths = toolchain_snapshot_paths("TASK-1", invoker.worktree_path)
        paths["dir"].mkdir(parents=True, exist_ok=True)
        paths["file"].write_text(
            json.dumps(
                ToolchainDeclaration(test="make check").model_dump(mode="json")
            )
        )
        assert reader().test == "make check"


# ---------------------------------------------------------------------------
# The builder start-up's parser
# ---------------------------------------------------------------------------


def _parse(text: str, pinned=None) -> dict:
    return _parse_player_project_inputs(
        text,
        config_path=".guardkit/config.yaml",
        has_file=lambda _rel: False,
        pinned_toolchain=pinned,
    )


class TestStartUpParser:
    def test_rejected_block_still_refuses_without_a_pinned_reader(self) -> None:
        with pytest.raises(AgentInvocationError, match="feature_check_timeout"):
            _parse(_OVER_LIMIT)

    def test_rejected_block_starts_from_the_pinned_copy(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        pinned = ToolchainDeclaration(test="make pinned-check")
        with caplog.at_level("WARNING"):
            inputs = _parse(_OVER_LIMIT, pinned=lambda: pinned)
        assert inputs["declared_commands"] == (("test", "make pinned-check"),)
        assert "pinned copy" in caplog.text
        assert "16200" in caplog.text

    def test_rejected_block_with_nothing_pinned_declares_nothing(self) -> None:
        inputs = _parse(_OVER_LIMIT, pinned=lambda: None)
        assert inputs["declared_commands"] == ()

    def test_well_formed_block_never_reads_the_pinned_copy(self) -> None:
        def must_not_be_called():
            raise AssertionError("the pinned copy was read for a good block")

        with_reader = _parse(_WELL_FORMED, pinned=must_not_be_called)
        assert with_reader == _parse(_WELL_FORMED)
        assert with_reader["declared_commands"] == (("test", "make check"),)
