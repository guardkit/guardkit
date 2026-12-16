"""The builder gets the factory's web door; no other role does (12 December 2026).

ai-transition docs/designs/web-tools-and-sandbox-reach-2026-12-12.md. Forge
hands ``FACTORY_WEB_DOOR_URL`` into the sandbox. The agent invoker passes it to
the builder's harness, on both of its routes, and to nothing else: not the
review's look-up pass, not the verdict call. Unset, nobody gets it. Checked
through the real ``_invoke_with_role`` with only the harness selector replaced,
as ``test_builder_code_references_declaration.py`` does. Nothing reaches a
model or the web.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from guardkit.orchestrator.agent_invoker import WEB_DOOR_ENV, AgentInvoker, factory_web_door

from .test_builder_code_references_declaration import _StubHarness

_TASK = "TASK-WEB-001"
_DOOR = "http://192.0.2.1:31826"


async def _kwargs(worktree: Path, agent_type: str, *, synthesis: bool = False) -> Dict[str, Any]:
    seen: List[Dict[str, Any]] = []

    def _select(**kwargs: Any) -> _StubHarness:
        seen.append(kwargs)
        return _StubHarness()

    tools = ([] if synthesis else ["Read", "Search", "Grep", "Glob"] if agent_type == "coach"
             else ["Read", "Write", "Edit", "Bash", "Grep", "Glob"])
    invoker = AgentInvoker(worktree_path=worktree)
    with patch("guardkit.orchestrator.agent_invoker.select_harness", side_effect=_select):
        await invoker._invoke_with_role(
            prompt=f"{_TASK} one turn",
            agent_type=agent_type,  # type: ignore[arg-type]
            allowed_tools=tools,
            permission_mode="bypassPermissions" if agent_type == "coach" else "acceptEdits",
            task_id=_TASK,
            turn=1,
            synthesis=synthesis,
        )
    (kwargs,) = seen
    return kwargs


def test_the_setting_is_read_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(WEB_DOOR_ENV, raising=False)
    assert factory_web_door() is None
    monkeypatch.setenv(WEB_DOOR_ENV, "   ")
    assert factory_web_door() is None
    monkeypatch.setenv(WEB_DOOR_ENV, f" {_DOOR} ")
    assert factory_web_door() == _DOOR


@pytest.mark.asyncio
async def test_only_the_builder_gets_the_door(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WEB_DOOR_ENV, _DOOR)
    assert (await _kwargs(tmp_path, "player"))["web_door"] == _DOOR
    assert "web_door" not in await _kwargs(tmp_path, "coach")
    assert "web_door" not in await _kwargs(tmp_path, "coach", synthesis=True)


@pytest.mark.asyncio
async def test_without_the_setting_nobody_gets_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(WEB_DOOR_ENV, raising=False)
    assert "web_door" not in await _kwargs(tmp_path, "player")


@pytest.mark.asyncio
async def test_the_task_work_builder_gets_the_door_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WEB_DOOR_ENV, _DOOR)
    seen: List[Dict[str, Any]] = []

    class _Stop(Exception):
        pass

    def _select(**kwargs: Any) -> Any:
        seen.append(kwargs)
        raise _Stop()

    invoker = AgentInvoker(worktree_path=tmp_path)
    with patch("guardkit.orchestrator.agent_invoker.select_harness", side_effect=_select):
        # The stop comes back as a failed result; only the kwargs matter here.
        await invoker._invoke_task_work_implement(task_id=_TASK)
    assert seen and seen[0]["harness_role"] == "player"
    assert seen[0]["web_door"] == _DOOR
