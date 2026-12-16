"""Unit tests for :func:`select_harness` and the LangGraph kwarg translator.

Tests TASK-HMIG-006 Phase 3c:

* Env-var dispatch (default ``"sdk"``, explicit ``"sdk"`` /
  ``"langgraph"`` / unsupported value).
* Lazy-import semantics for the langgraph branch — the SDK default path
  must not attempt to import guardkitfactory.
* :func:`_translate_kwargs_for_langgraph` correctly drops every SDK-only
  kwarg and forwards ``model``.

Each test uses the ``env_var=`` parameter of :func:`select_harness` to
avoid cross-test contamination from process-wide
``GUARDKIT_HARNESS`` state.

Coverage Target: >=85% line, >=80% branch on
``guardkit.orchestrator.harness.selector``.
"""

from __future__ import annotations

import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import pytest

from guardkit.orchestrator.exceptions import AgentInvocationError
from guardkit.orchestrator.harness import selector as selector_module
from guardkit.orchestrator.harness.selector import (
    _build_backend_with_optional_cap,
    _factory_accepts_kwarg,
    _translate_kwargs_for_langgraph,
    select_harness,
)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


_TEST_ENV_VAR = "GUARDKIT_HARNESS_TEST_ONLY"


@pytest.fixture(autouse=True)
def _routine_fleet_route(m0_routine_fleet_route: str) -> None:
    """Declare the routine local-fleet route so the M0 fence lets construction run.

    Leg-invocation stage-2 §3 put an effective-seat fence at the top of
    :func:`select_harness`: a bare model alias (which is what
    :func:`_sdk_kwargs` carries, and what the CLI's ``--model`` produces) is
    auto-prefixed to ``openai:`` by the langgraph translator, so it is only a
    local seat when ``OPENAI_BASE_URL`` names a non-vendor host.

    These tests are about **dispatch and kwarg translation**, not about M0, so
    they state the estate's routine condition (``tests/conftest.py``) rather
    than reach for ``GUARDKIT_ALLOW_FRONTIER``, which would switch the fence off
    wholesale and hide a future regression. The fence's own behaviour is driven
    in ``tests/unit/test_m0_effective_seat_fence.py``.
    """


def _has_guardkitfactory() -> bool:
    """True iff guardkitfactory is importable.

    The langgraph-branch dispatch tests construct a real ``LangGraphHarness``
    (``from guardkitfactory.harness import ...``), so they require
    guardkitfactory. They are skipped in CI's tests.yml (which does not
    install it) and run locally / in the seam suite. The SDK-default and
    error-path tests in this module need no such guard.
    """
    try:
        import importlib.util

        return importlib.util.find_spec("guardkitfactory") is not None
    except Exception:
        return False


_requires_guardkitfactory = pytest.mark.skipif(
    not _has_guardkitfactory(),
    reason="constructs LangGraphHarness; requires guardkitfactory installed",
)


def _sdk_kwargs(**overrides: Any) -> dict[str, Any]:
    """Build the canonical SDK-shaped kwarg bag the orchestrator forwards.

    Mirrors the call site in
    ``agent_invoker._invoke_with_role`` (lines 2489-2501): every kwarg
    the orchestrator passes is included so the translator and the SDK
    branch both see the realistic shape.
    """
    base: dict[str, Any] = {
        "sdk_timeout_seconds": 60,
        "allowed_tools": ["Read", "Write"],
        "permission_mode": "acceptEdits",
        "max_turns": 30,
        "model": "claude-sonnet-4-5",
        "resume_session_id": None,
        "sdk_debug_dir": None,
        "cleanup_handler_installer": lambda: None,
    }
    base.update(overrides)
    return base


# ----------------------------------------------------------------------
# Translator tests
# ----------------------------------------------------------------------


class TestTranslateKwargsForLangGraph:
    """Unit tests for :func:`_translate_kwargs_for_langgraph`."""

    def test_drops_all_sdk_only_kwargs(self) -> None:
        """Every SDK-only kwarg must be filtered out."""
        translated = _translate_kwargs_for_langgraph(_sdk_kwargs())

        assert "sdk_timeout_seconds" not in translated
        assert "allowed_tools" not in translated
        assert "permission_mode" not in translated
        assert "max_turns" not in translated
        assert "resume_session_id" not in translated
        assert "sdk_debug_dir" not in translated
        assert "cleanup_handler_installer" not in translated

    def test_keeps_model_kwarg(self) -> None:
        """``model`` must survive translation."""
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(model="openai:gpt-4o-mini")
        )

        assert translated == {"model": "openai:gpt-4o-mini"}

    def test_bare_alias_auto_prefixed_with_openai(self) -> None:
        """``qwen36-workhorse`` → ``openai:qwen36-workhorse``.

        TASK-FIX-MODELPLUMB: bare aliases without a provider prefix need
        ``openai:`` for DeepAgents' ``init_chat_model`` to route via the
        OpenAI provider (llama-swap speaks the OpenAI API).
        """
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(model="qwen36-workhorse")
        )

        assert translated == {"model": "openai:qwen36-workhorse"}

    def test_model_alias_with_colon_in_name_auto_prefixed(self) -> None:
        """``gemma4:26b`` (colon-in-name) → ``openai:gemma4:26b``.

        TASK-FIX-COACHBUDG01 follow-up (run-7 line 205): the original
        ``":" not in model`` check was too naive — it treated any colon
        as a provider prefix. ``gemma4:26b`` slipped through unchanged
        and ``init_chat_model("gemma4:26b")`` failed with "Unable to
        infer model provider". Fixed by checking the first segment
        against a known-providers set.
        """
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(model="gemma4:26b")
        )

        assert translated == {"model": "openai:gemma4:26b"}

    def test_already_prefixed_model_unchanged(self) -> None:
        """``anthropic:claude-sonnet-4-5`` already carries a known provider
        prefix — translator must NOT prepend ``openai:`` on top.
        """
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(model="anthropic:claude-sonnet-4-5")
        )

        assert translated == {"model": "anthropic:claude-sonnet-4-5"}

    def test_openai_prefixed_colon_in_name_unchanged(self) -> None:
        """``openai:gemma4:26b`` is the canonical post-prefix form — translator
        must not re-prefix or strip the colon-in-name segment.
        """
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(model="openai:gemma4:26b")
        )

        assert translated == {"model": "openai:gemma4:26b"}

    def test_missing_model_yields_none(self) -> None:
        """If the caller omits ``model``, translator returns ``{"model": None}``."""
        translated = _translate_kwargs_for_langgraph({})

        assert translated == {"model": None}

    def test_extra_unknown_kwarg_is_dropped(self) -> None:
        """Future-proof: any unrecognised key falls out at the boundary."""
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(some_future_kwarg="future-value")
        )

        assert "some_future_kwarg" not in translated
        assert set(translated.keys()) == {"model"}

    def test_resume_session_id_is_dropped_even_when_truthy(self) -> None:
        """Explicit non-None ``resume_session_id`` must still be dropped."""
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(resume_session_id="sess-abc123")
        )

        assert "resume_session_id" not in translated

    def test_drops_setting_sources(self) -> None:
        """TASK-HMIG-006.4 AC-002: pre-loop ``setting_sources`` is dropped.

        DeepAgents has no settings-layer analogue, so the kwarg is a no-op
        on the LangGraph path — ``model`` is the only surviving key.
        """
        translated = _translate_kwargs_for_langgraph(
            _sdk_kwargs(setting_sources=["project"])
        )

        assert "setting_sources" not in translated
        assert set(translated.keys()) == {"model"}

    def test_pre_loop_kwarg_bag_reduces_to_model(self) -> None:
        """The full pre-loop kwarg bag (TASK-HMIG-006.4) reduces to ``model``."""
        pre_loop_bag = {
            "sdk_timeout_seconds": 1200,
            "allowed_tools": ["Read", "Write", "Edit", "Bash", "Grep", "Glob"],
            "permission_mode": "acceptEdits",
            "max_turns": 25,
            "setting_sources": ["project"],
        }

        translated = _translate_kwargs_for_langgraph(pre_loop_bag)

        assert translated == {"model": None}


# ----------------------------------------------------------------------
# Dispatch tests
# ----------------------------------------------------------------------


class TestSelectHarnessDispatch:
    """Env-var-driven dispatch behaviour for :func:`select_harness`."""

    @_requires_guardkitfactory
    def test_default_returns_langgraph_harness(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """Default (env-var unset) → LangGraphHarness.

        TASK-HMIG-011 cutover (2026-06-16): the default flipped ``"sdk"`` ->
        ``"langgraph"``. The SDK path is now an opt-in fallback (see
        ``test_explicit_sdk_returns_claude_sdk_harness``).
        """
        monkeypatch.delenv(_TEST_ENV_VAR, raising=False)

        from guardkitfactory.harness import LangGraphHarness

        harness = select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path
        )

        assert isinstance(harness, LangGraphHarness)

    @pytest.mark.personal_run
    def test_sdk_fallback_does_not_import_guardkitfactory(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit SDK fallback must NOT touch guardkitfactory — AC-003 lazy-import.

        TASK-HMIG-011 cutover (2026-06-16): the lazy-import invariant moved
        from the (former ``"sdk"``) default to the explicit ``GUARDKIT_HARNESS=sdk``
        fallback. The default path now intentionally imports guardkitfactory
        (it routes to LangGraph).
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        original = sys.modules.get("guardkitfactory")
        original_harness = sys.modules.get("guardkitfactory.harness")

        # If guardkitfactory.harness is already cached from a previous test we
        # can't observe a fresh import, so we test the next-best invariant:
        # the explicit SDK path returns the SDK harness without consulting the
        # langgraph branch (which would raise without a cwd= kwarg).
        try:
            harness = select_harness(env_var=_TEST_ENV_VAR, **_sdk_kwargs())
            from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

            assert isinstance(harness, ClaudeSDKHarness)
        finally:
            if original is None:
                sys.modules.pop("guardkitfactory", None)
            if original_harness is None:
                sys.modules.pop("guardkitfactory.harness", None)

    @pytest.mark.personal_run
    def test_explicit_sdk_returns_claude_sdk_harness(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``GUARDKIT_HARNESS=sdk`` → ClaudeSDKHarness."""
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

        harness = select_harness(env_var=_TEST_ENV_VAR, **_sdk_kwargs())

        assert isinstance(harness, ClaudeSDKHarness)

    @pytest.mark.personal_run
    def test_sdk_receives_env_overrides(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``env=`` reaches the SDK harness (the Coach's per-call PYTHONPATH/PATH)."""
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        harness = select_harness(
            env_var=_TEST_ENV_VAR, env={"PYTHONPATH": "/wt"}, **_sdk_kwargs()
        )

        assert harness._env == {"PYTHONPATH": "/wt"}

    @pytest.mark.personal_run
    def test_sdk_receives_role_and_language_servers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """31 October 2026: the role and the declared servers reach the SDK
        harness (the reviewer's enforced tools, Claude Code's LSP tool)."""
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")
        servers = [{"command": ["gopls"], "files": ["**/*.go"]}]

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            harness_role="coach",
            language_servers=servers,
            **_sdk_kwargs(),
        )

        assert harness._harness_role == "coach"
        assert harness._language_servers == servers

    @pytest.mark.personal_run
    def test_explicit_sdk_case_insensitive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``GUARDKIT_HARNESS=SDK`` (uppercase) still routes to SDK."""
        monkeypatch.setenv(_TEST_ENV_VAR, "SDK")

        from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

        harness = select_harness(env_var=_TEST_ENV_VAR, **_sdk_kwargs())

        assert isinstance(harness, ClaudeSDKHarness)

    @_requires_guardkitfactory
    def test_langgraph_returns_langgraph_harness(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """``GUARDKIT_HARNESS=langgraph`` → :class:`LangGraphHarness`."""
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        from guardkitfactory.harness import LangGraphHarness

        # Build a minimal stub model so LangGraphHarness construction
        # succeeds. The harness does not invoke .invoke() during
        # selection — it only stores the model attribute — so any
        # non-None object is fine here.
        stub_model = MagicMock()

        # TASK-FIX-002R-CONSUME: langgraph branch requires a worktree
        # cwd to construct the LocalShellBackend.
        harness = select_harness(
            env_var=_TEST_ENV_VAR, model=stub_model, cwd=tmp_path
        )

        assert isinstance(harness, LangGraphHarness)
        assert harness.model is stub_model

    @_requires_guardkitfactory
    def test_langgraph_forwards_on_model_activity(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """TASK-FIX-SPECINVOKE01: ``on_model_activity`` reaches LangGraphHarness.

        The orchestrator threads ``AgentInvoker._bump_activity`` here so the
        no-model-activity specialist watchdog measures real model progress
        through the harness's await-then-yield event cadence.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        from guardkitfactory.harness import LangGraphHarness

        sentinel = lambda: None  # noqa: E731 — minimal callable sink

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            on_model_activity=sentinel,
        )

        assert isinstance(harness, LangGraphHarness)
        assert harness.on_model_activity is sentinel

    @pytest.mark.personal_run
    def test_sdk_pops_on_model_activity(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """TASK-FIX-SPECINVOKE01: the SDK harness never sees ``on_model_activity``.

        It already streams events incrementally, so the kwarg is LangGraph-only
        and must be popped before ``ClaudeSDKHarness(**harness_kwargs)`` (which
        has no such parameter) — otherwise selection raises ``TypeError``.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            on_model_activity=lambda: None,
            **_sdk_kwargs(),
        )

        assert isinstance(harness, ClaudeSDKHarness)
        assert not hasattr(harness, "on_model_activity")

    def test_langgraph_when_guardkitfactory_unimportable_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ImportError on guardkitfactory.harness → AgentInvocationError with hint."""
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        # Force the import to fail by mapping the module to None in
        # sys.modules (Python interprets this as "explicitly unimportable").
        monkeypatch.setitem(sys.modules, "guardkitfactory.harness", None)

        with pytest.raises(AgentInvocationError) as exc_info:
            select_harness(env_var=_TEST_ENV_VAR, model=MagicMock())

        msg = str(exc_info.value)
        assert "guardkitfactory" in msg
        # Install-hint diagnostic must be surfaced verbatim per OQ-3.
        assert "pip install guardkitfactory" in msg

    def test_unknown_value_raises_naming_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unsupported env-var value names itself in the error message."""
        monkeypatch.setenv(_TEST_ENV_VAR, "totally_invalid_harness")

        with pytest.raises(AgentInvocationError) as exc_info:
            select_harness(env_var=_TEST_ENV_VAR, **_sdk_kwargs())

        msg = str(exc_info.value)
        assert "totally_invalid_harness" in msg
        assert "sdk" in msg
        assert "langgraph" in msg

    @_requires_guardkitfactory
    def test_langgraph_translates_kwargs_so_no_typeerror(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """SDK-shaped kwarg bag must reach LangGraphHarness without TypeError.

        Regression for the bare ``LangGraphHarness(**harness_kwargs)``
        bug — every SDK-only kwarg would have raised
        ``TypeError: __init__() got an unexpected keyword argument ...``.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        from guardkitfactory.harness import LangGraphHarness

        # Pass the full orchestrator-side bag (every SDK kwarg present)
        # plus the TASK-FIX-002R-CONSUME ``cwd`` kwarg.
        harness = select_harness(
            env_var=_TEST_ENV_VAR, cwd=tmp_path, **_sdk_kwargs()
        )

        assert isinstance(harness, LangGraphHarness)

    @_requires_guardkitfactory
    def test_langgraph_accepts_setting_sources_without_typeerror(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """TASK-HMIG-006.4 AC-002: pre-loop ``setting_sources`` must not break langgraph.

        The pre-loop design phase forwards ``setting_sources=["project"]``.
        The translator drops it, so ``LangGraphHarness(**translated)`` must
        not raise ``TypeError`` on the new kwarg.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        from guardkitfactory.harness import LangGraphHarness

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            cwd=tmp_path,
            **_sdk_kwargs(setting_sources=["project"]),
        )

        assert isinstance(harness, LangGraphHarness)

    # ------------------------------------------------------------------
    # TASK-FIX-002R-CONSUME regression tests
    # ------------------------------------------------------------------

    def test_langgraph_wires_backend_and_permissions(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """AC-005: langgraph branch wires factory-built backend + permissions.

        Confirms the falsifier from TASK-REV-HM09 §7.1 Wave 1: the
        ``LangGraphHarness`` returned by ``select_harness(langgraph,
        cwd=...)`` has non-None ``.backend`` and non-None ``.permissions``,
        both of types from :mod:`guardkitfactory.harness`. Before
        TASK-FIX-002R-CONSUME, both attributes defaulted to ``None``
        because the selector built ``LangGraphHarness(model=...)`` only.
        """
        # guardkitfactory pins requires-python >= 3.11; guardkit may
        # run its unit suite on 3.10. Skip rather than fail when the
        # cross-repo dependency is not importable.
        pytest.importorskip("guardkitfactory.harness")

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        from guardkitfactory.harness import LangGraphHarness
        from deepagents.backends.local_shell import LocalShellBackend
        from guardkitfactory.harness.permissions import FilesystemPermission
        from deepagents.backends.composite import CompositeBackend

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
        )

        assert isinstance(harness, LangGraphHarness)
        assert harness.backend is not None
        # TASK-HMIG-002R-SUMM-ROOT wraps the LocalShellBackend in a
        # CompositeBackend (to carry artifacts_root for summarisation
        # re-rooting). TASK-FIX-WTESCAPE01 then interposed a
        # PathConfinedBackend as the composite ``default`` (write/edit
        # confinement to the worktree); the LocalShellBackend sits one
        # level down at ``default._inner`` and every non-write attribute
        # delegates through.
        assert isinstance(harness.backend, CompositeBackend)
        assert isinstance(harness.backend.default._inner, LocalShellBackend)
        assert harness.backend.default.cwd == tmp_path.resolve()
        # The permissions factory is wired (returns a list). Note: under
        # TASK-HMIG-002R-NOPERMS the deny-rule list is intentionally EMPTY
        # (filesystem confinement moved to virtual_mode/operator-trust, see
        # backend_config module docstring), so we no longer assert non-empty
        # — only that the list is wired and every element (if any) is a
        # FilesystemPermission. (Test updated under TASK-PERF-COACHSYNTH.)
        assert harness.permissions is not None
        assert isinstance(harness.permissions, list)
        assert all(
            isinstance(p, FilesystemPermission) for p in harness.permissions
        )

    def test_langgraph_missing_cwd_raises_with_actionable_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-002 boundary: langgraph without ``cwd=`` raises a diagnostic.

        The error message must name the caller (``_invoke_with_role``)
        and the kwarg (``cwd``) so operators can act on it without
        spelunking through the selector. Requires guardkitfactory to be
        importable so the cwd-missing branch is the one that fires (not
        the import-error branch).
        """
        pytest.importorskip("guardkitfactory.harness")

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        with pytest.raises(AgentInvocationError) as exc_info:
            # No cwd= kwarg.
            select_harness(env_var=_TEST_ENV_VAR, model=MagicMock())

        msg = str(exc_info.value)
        assert "cwd" in msg
        assert "build_autobuild_backend" in msg
        assert "_invoke_with_role" in msg

    @pytest.mark.personal_run
    def test_sdk_path_ignores_cwd_kwarg(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """AC-003: SDK harness must accept and ignore the ``cwd=`` kwarg.

        ``ClaudeSDKHarness.__init__`` has no ``cwd`` parameter (it takes
        cwd later via :meth:`invoke`). The selector pops the kwarg before
        delegating so callers can pass ``cwd`` unconditionally without a
        ``TypeError``.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

        harness = select_harness(
            env_var=_TEST_ENV_VAR, cwd=tmp_path, **_sdk_kwargs()
        )

        assert isinstance(harness, ClaudeSDKHarness)

    # ------------------------------------------------------------------
    # TASK-PERF-COACHSYNTH: gather-bound kwargs (recursion_limit,
    # max_tool_result_chars). LangGraph-only; dropped on the SDK path.
    # ------------------------------------------------------------------

    def test_langgraph_forwards_recursion_limit(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """The gather's recursion ceiling must reach the LangGraphHarness —

        it is the ONLY hard tool-cycle bound on that substrate (max_turns is
        dropped). Without it the gather can balloon past the model window (F20).
        """
        pytest.importorskip("guardkitfactory.harness")
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            recursion_limit=7,
        )
        assert harness.recursion_limit == 7

    def test_langgraph_forwards_tool_result_cap(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """A non-None max_tool_result_chars wraps the backend in a

        TruncatingBackend so single tool results cannot blow the window.
        """
        pytest.importorskip("guardkitfactory.harness")
        from guardkitfactory.harness.backend_config import TruncatingBackend

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            max_tool_result_chars=4096,
        )
        assert isinstance(harness.backend.default, TruncatingBackend)

    def test_langgraph_default_no_bounds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """Player/synthesis paths (no gather kwargs) are unchanged: LangGraph

        default recursion (None) and an unwrapped backend.
        """
        pytest.importorskip("guardkitfactory.harness")
        from guardkitfactory.harness.backend_config import TruncatingBackend

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        harness = select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path
        )
        assert harness.recursion_limit is None
        assert not isinstance(harness.backend.default, TruncatingBackend)

    @pytest.mark.personal_run
    def test_sdk_path_drops_gather_bounds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """The SDK harness has no recursion_limit / tool-result-cap params;

        the selector must pop them so callers can pass them unconditionally
        without a TypeError (the SDK bounds cycles via max_turns instead).
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")
        from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            cwd=tmp_path,
            recursion_limit=5,
            max_tool_result_chars=1234,
            **_sdk_kwargs(),
        )
        assert isinstance(harness, ClaudeSDKHarness)

    @pytest.mark.personal_run
    def test_sdk_path_threads_setting_sources(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TASK-HMIG-006.4: the SDK harness records the forwarded ``setting_sources``."""
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            **_sdk_kwargs(setting_sources=["project"]),
        )

        # ClaudeSDKHarness stores the value for use in invoke()'s
        # ClaudeAgentOptions construction.
        assert harness._setting_sources == ["project"]


# ----------------------------------------------------------------------
# TASK-FIX-BACKENDKWARG: selector <-> guardkitfactory signature compat
# ----------------------------------------------------------------------
#
# These tests exercise Shape 2 — the selector's defensive introspection of
# ``build_autobuild_backend``'s signature before forwarding
# ``max_tool_result_chars``. They inject a *fake* ``guardkitfactory.harness``
# into ``sys.modules`` so the selector's lazy ``from guardkitfactory.harness
# import (...)`` resolves to controllable stubs. This means the tests run
# WITHOUT the real guardkitfactory installed (it is not a guardkit unit-suite
# dependency) and let us pin both signature shapes: the stale "old" factory
# that crashed run-24 and the current "new" factory that honours the cap.


def _install_fake_guardkitfactory(
    monkeypatch: pytest.MonkeyPatch,
    build_autobuild_backend: Any,
) -> dict[str, Any]:
    """Inject a stub ``guardkitfactory.harness`` module into ``sys.modules``.

    ``build_autobuild_backend`` is the caller-supplied stub whose *signature*
    is under test (old vs new). Returns a dict that captures the constructed
    stub harness under key ``"harness"`` for assertions.
    """
    captured: dict[str, Any] = {}

    class _StubLangGraphHarness:
        def __init__(
            self,
            *,
            model: Any,
            backend: Any,
            permissions: Any,
            recursion_limit: Any = None,
        ) -> None:
            self.model = model
            self.backend = backend
            self.permissions = permissions
            self.recursion_limit = recursion_limit
            captured["harness"] = self

    def _build_autobuild_permissions() -> list[Any]:
        return []

    fake = ModuleType("guardkitfactory.harness")
    fake.LangGraphHarness = _StubLangGraphHarness  # type: ignore[attr-defined]
    fake.build_autobuild_backend = build_autobuild_backend  # type: ignore[attr-defined]
    fake.build_autobuild_permissions = (  # type: ignore[attr-defined]
        _build_autobuild_permissions
    )
    fake.build_player_config = MagicMock(name="build_player_config")  # type: ignore[attr-defined]

    # Seed the parent package defensively so the import machinery never tries
    # to locate the real (uninstalled) distribution. The leaf lookup
    # short-circuits on the cached child, but a present parent is harmless.
    if "guardkitfactory" not in sys.modules:
        monkeypatch.setitem(
            sys.modules, "guardkitfactory", ModuleType("guardkitfactory")
        )
    monkeypatch.setitem(sys.modules, "guardkitfactory.harness", fake)
    return captured


def _old_factory_no_cap(worktree: Any) -> Any:
    """Stale ``build_autobuild_backend`` — the pre-COACHSYNTH signature that
    crashed run-24 (no ``max_tool_result_chars`` parameter)."""
    return MagicMock(name="composite-backend", _worktree=worktree)


class TestRequiredPlayerSelection:
    """Project configuration reaches the sole normal dcode Player path."""

    @pytest.fixture(autouse=True)
    def _no_process_profile_yet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Start each test as a fresh process would: no dcode profile chosen.

        The selector keeps the first profile it makes for the rest of the
        process, and a test that names its own ``DEEPAGENTS_HOME`` is refused
        if an earlier test in the same run (a real dcode Player run, such as
        ``test_failed_graph_debug.py``) already made one.
        """
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)

    def test_normal_launch_defaults_are_process_scoped_and_thread_safe(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "worktree"
        profile = tmp_path / "profile"
        worktree.mkdir()
        profile.mkdir()
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        monkeypatch.setattr(
            selector_module.tempfile,
            "mkdtemp",
            lambda **_kwargs: str(profile),
        )
        for name in (
            "DEEPAGENTS_HOME",
            "DEEPAGENTS_CODE_OFFLINE",
            "LANGCHAIN_TRACING",
            "LANGCHAIN_TRACING_V2",
            "LANGSMITH_TRACING",
        ):
            monkeypatch.delenv(name, raising=False)

        with ThreadPoolExecutor(max_workers=4) as pool:
            selected = tuple(
                pool.map(
                    lambda _index: selector_module._configure_dcode_launch(worktree),
                    range(8),
                )
            )

        assert selected == (profile.resolve(),) * 8
        assert selector_module._configure_dcode_launch(worktree) == profile.resolve()
        assert os.environ["DEEPAGENTS_HOME"] == str(profile.resolve())
        assert os.environ["DEEPAGENTS_CODE_OFFLINE"] == "1"
        assert all(os.environ[name] == "false" for name in selector_module._DCODE_TRACE_VARS)

    @pytest.mark.parametrize(
        ("name", "value", "message"),
        [
            ("DEEPAGENTS_CODE_OFFLINE", "0", "must be exactly '1'"),
            ("LANGSMITH_TRACING", "true", "must be disabled"),
            ("DEEPAGENTS_HOME", "", "cannot be empty"),
        ],
    )
    def test_explicit_invalid_launch_settings_fail_closed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        name: str,
        value: str,
        message: str,
    ) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        for variable in (
            "DEEPAGENTS_HOME",
            "DEEPAGENTS_CODE_OFFLINE",
            "LANGCHAIN_TRACING",
            "LANGCHAIN_TRACING_V2",
            "LANGSMITH_TRACING",
        ):
            monkeypatch.delenv(variable, raising=False)
        monkeypatch.setenv(name, value)

        with pytest.raises(AgentInvocationError, match=message):
            selector_module._configure_dcode_launch(worktree)

    @staticmethod
    def _install_factory(
        monkeypatch: pytest.MonkeyPatch,
        *,
        accepts_player_config: bool = True,
        accepts_required_documents: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        import guardkitfactory.harness as factory_harness

        constructions: list[dict[str, Any]] = []
        config_calls: list[dict[str, Any]] = []
        backend_calls: list[dict[str, Any]] = []
        sentinel = object()

        if accepts_player_config:

            class CapturingHarness:
                def __init__(
                    self,
                    *,
                    model: Any,
                    backend: Any,
                    permissions: Any,
                    recursion_limit: Any,
                    on_model_activity: Any = None,
                    player_config: Any = None,
                ) -> None:
                    constructions.append(locals().copy())

        else:

            class CapturingHarness:  # type: ignore[no-redef]
                def __init__(
                    self,
                    *,
                    model: Any,
                    backend: Any,
                    permissions: Any,
                    recursion_limit: Any,
                    on_model_activity: Any = None,
                ) -> None:
                    constructions.append(locals().copy())

        if accepts_required_documents:

            def build_player_config(**kwargs: Any) -> Any:
                config_calls.append(kwargs)
                return sentinel

        else:
            # A stale installed factory: its signature has no seat for the
            # project-declared required documents.
            def build_player_config(  # type: ignore[misc]
                *,
                cwd: Any,
                dcode_home: Any,
                skills: Any = (),
                memory: Any = (),
                repository_instructions: Any = (),
                declared_commands: Any = (),
                protected_paths: Any = (),
            ) -> Any:
                config_calls.append(
                    {
                        "cwd": cwd,
                        "dcode_home": dcode_home,
                        "skills": skills,
                        "memory": memory,
                        "repository_instructions": repository_instructions,
                        "declared_commands": declared_commands,
                        "protected_paths": protected_paths,
                    }
                )
                return sentinel

        def build_backend(worktree: Path, **kwargs: Any) -> Any:
            backend_calls.append({"worktree": worktree, **kwargs})
            return worktree

        monkeypatch.setattr(factory_harness, "LangGraphHarness", CapturingHarness)
        monkeypatch.setattr(factory_harness, "build_player_config", build_player_config)
        monkeypatch.setattr(factory_harness, "build_autobuild_backend", build_backend)
        monkeypatch.setattr(
            factory_harness, "build_autobuild_permissions", lambda: ["permissions"]
        )
        return constructions, config_calls, backend_calls

    @_requires_guardkitfactory
    def test_project_context_commands_and_protection_reach_factory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        (tmp_path / "skills").mkdir()
        (tmp_path / "verification").mkdir()
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "CLAUDE.md").write_text("# Repository guidance\n")
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n"
            "  player:\n"
            "    skills: [skills/]\n"
            "    protected_paths: [verification/]\n"
            "toolchain:\n"
            "  test: './qa/run-suite.sh --exact'\n"
        )
        constructions, config_calls, backend_calls = self._install_factory(monkeypatch)

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls == [
            {
                "cwd": tmp_path,
                "dcode_home": profile.resolve(),
                "skills": ("skills/",),
                "memory": (),
                "repository_instructions": (".claude/CLAUDE.md",),
                "declared_commands": (("test", "./qa/run-suite.sh --exact"),),
                "protected_paths": ("verification/",),
                "required_documents": (),
            }
        ]
        assert backend_calls[0]["protected_paths"] == ("verification/",)
        assert "player_config" in constructions[0]
        assert constructions[0]["player_config"] is not None

    @_requires_guardkitfactory
    def test_declared_required_documents_reach_the_factory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A project-declared required document is passed like protected_paths."""

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        # Test-only isolation: ``_configure_dcode_launch`` pins one profile per
        # process, so a whole-directory run otherwise refuses this test's own
        # fresh profile. monkeypatch restores the module global afterwards.
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        (tmp_path / "skills").mkdir()
        (tmp_path / "references").mkdir()
        (tmp_path / "references" / "project-conventions.md").write_text("# rules\n")
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n"
            "  player:\n"
            "    skills: [skills/]\n"
            "    required_documents: [references/project-conventions.md]\n"
        )
        _, config_calls, _ = self._install_factory(monkeypatch)

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls[0]["required_documents"] == (
            "references/project-conventions.md",
        )

    @_requires_guardkitfactory
    def test_declared_required_documents_suit_a_non_python_project(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A Makefile project declaring a plain-text document, no Python default."""

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        # Test-only isolation: ``_configure_dcode_launch`` pins one profile per
        # process, so a whole-directory run otherwise refuses this test's own
        # fresh profile. monkeypatch restores the module global afterwards.
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        (tmp_path / "skills").mkdir()
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "conventions.txt").write_text("Use make check.\n")
        (tmp_path / "Makefile").write_text("check:\n\t./qa/run-suite.sh\n")
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n"
            "  player:\n"
            "    skills: [skills/]\n"
            "    required_documents:\n"
            "      - docs/conventions.txt\n"
            "toolchain:\n"
            "  test: 'make check'\n"
        )
        _, config_calls, _ = self._install_factory(monkeypatch)

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls[0]["required_documents"] == ("docs/conventions.txt",)
        assert config_calls[0]["declared_commands"] == (("test", "make check"),)

    @_requires_guardkitfactory
    @pytest.mark.parametrize("pinned_given", [True, False])
    def test_rejected_toolchain_block_starts_from_the_pinned_copy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pinned_given: bool
    ) -> None:
        """2 December 2026 (FEAT-DD93): a working copy over a limit no longer
        stops the builder's start when the task's pinned copy is given; the
        builder starts from it. Without the reader it refuses, as before."""
        from guardkit.orchestrator.toolchain_declaration import ToolchainDeclaration

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "toolchain:\n  test: 'make check'\n  feature_check_timeout: 16200\n"
        )
        constructions, config_calls, _ = self._install_factory(monkeypatch)
        extra = (
            {"pinned_toolchain": lambda: ToolchainDeclaration(test="make pinned")}
            if pinned_given
            else {}
        )

        if not pinned_given:
            with pytest.raises(AgentInvocationError, match="feature_check_timeout"):
                select_harness(
                    env_var=_TEST_ENV_VAR,
                    model=MagicMock(),
                    cwd=tmp_path,
                    harness_role="player",
                )
            assert config_calls == []
            return
        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
            **extra,
        )
        assert config_calls[0]["declared_commands"] == (("test", "make pinned"),)
        assert constructions

    @_requires_guardkitfactory
    @pytest.mark.parametrize(
        "declaration",
        [
            "    required_documents: references/project-conventions.md\n",
            "    required_documents: [/etc/passwd]\n",
            "    required_documents: ['']\n",
        ],
    )
    def test_malformed_required_documents_are_left_out(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, declaration: str
    ) -> None:
        """A required_documents entry that is not a list of repository-relative
        paths is left out; the Player is still selected."""
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        monkeypatch.setenv("DEEPAGENTS_HOME", str(tmp_path.parent))
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n  player:\n" + declaration
        )
        constructions, config_calls, _ = self._install_factory(monkeypatch)

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls[0]["required_documents"] == ()
        assert constructions

    @_requires_guardkitfactory
    def test_stale_factory_refuses_declared_required_documents_loudly(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A factory that cannot require the documents must not silently drop them."""

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        # Test-only isolation: ``_configure_dcode_launch`` pins one profile per
        # process, so a whole-directory run otherwise refuses this test's own
        # fresh profile. monkeypatch restores the module global afterwards.
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        (tmp_path / "skills").mkdir()
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "conventions.txt").write_text("Use make check.\n")
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n"
            "  player:\n"
            "    skills: [skills/]\n"
            "    required_documents: [docs/conventions.txt]\n"
        )
        _, config_calls, _ = self._install_factory(
            monkeypatch, accepts_required_documents=False
        )

        with pytest.raises(
            AgentInvocationError, match="cannot require them"
        ):
            select_harness(
                env_var=_TEST_ENV_VAR,
                model=MagicMock(),
                cwd=tmp_path,
                harness_role="player",
            )
        assert config_calls == []

    @_requires_guardkitfactory
    def test_stale_factory_still_runs_without_a_declaration(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Positive control: no declaration, stale factory, unchanged behaviour."""

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        # Test-only isolation: ``_configure_dcode_launch`` pins one profile per
        # process, so a whole-directory run otherwise refuses this test's own
        # fresh profile. monkeypatch restores the module global afterwards.
        monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
        (tmp_path / "skills").mkdir()
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n  player:\n    skills: [skills/]\n"
        )
        _, config_calls, _ = self._install_factory(
            monkeypatch, accepts_required_documents=False
        )

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls[0]["skills"] == ("skills/",)
        assert "required_documents" not in config_calls[0]

    @_requires_guardkitfactory
    def test_skills_selection_is_independent_of_optional_memory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        profile = tmp_path.parent / f"{tmp_path.name}-profile"
        profile.mkdir()
        monkeypatch.setenv("DEEPAGENTS_HOME", str(profile))
        (tmp_path / "skills").mkdir()
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(
            "autobuild:\n  player:\n    skills: [skills/]\n"
        )
        _, config_calls, _ = self._install_factory(monkeypatch)

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls[0]["skills"] == ("skills/",)
        assert config_calls[0]["memory"] == ()

    @_requires_guardkitfactory
    @pytest.mark.parametrize(
        "content",
        [
            "autobuild: []\n",
            "autobuild:\n  player:\n    skills: skills/\n",
            "autobuild:\n  player:\n    unknown: true\n",
        ],
    )
    def test_malformed_project_player_config_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str
    ) -> None:
        """A player section of the wrong shape, a non-list path entry and an
        unknown key are ignored; the Player is still selected."""
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        monkeypatch.setenv("DEEPAGENTS_HOME", str(tmp_path.parent))
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text(content)
        constructions, config_calls, _ = self._install_factory(monkeypatch)

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            harness_role="player",
        )

        assert config_calls[0]["skills"] == ()
        assert "unknown" not in config_calls[0]
        assert constructions

    @_requires_guardkitfactory
    def test_missing_player_config_seam_refuses_native_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        self._install_factory(monkeypatch, accepts_player_config=False)

        with pytest.raises(AgentInvocationError, match="native Player fallback is not permitted"):
            select_harness(
                env_var=_TEST_ENV_VAR,
                model=MagicMock(),
                cwd=tmp_path,
                harness_role="player",
            )

    @_requires_guardkitfactory
    @pytest.mark.parametrize("harness_role", ["coach", None])
    def test_nonplayer_path_does_not_require_player_declarations(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        harness_role: Any,
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        (tmp_path / ".guardkit").mkdir()
        (tmp_path / ".guardkit" / "config.yaml").write_text("autobuild: []\n")
        constructions, config_calls, _ = self._install_factory(
            monkeypatch, accepts_player_config=False
        )
        kwargs = {"env_var": _TEST_ENV_VAR, "model": MagicMock(), "cwd": tmp_path}
        if harness_role is not None:
            kwargs["harness_role"] = harness_role

        select_harness(**kwargs)

        assert config_calls == []
        assert "player_config" not in constructions[0]

    @pytest.mark.personal_run
    def test_sdk_player_remains_separate_from_dcode_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "sdk")

        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            harness_role="player",
            **_sdk_kwargs(),
        )

        assert harness._allowed_tools == ["Read", "Write"]
        assert harness._permission_mode == "acceptEdits"
        assert not hasattr(harness, "harness_role")


class TestFactoryAcceptsKwarg:
    """Unit tests for the :func:`_factory_accepts_kwarg` signature probe."""

    def test_named_keyword_param_is_accepted(self) -> None:
        def factory(worktree: Any, *, max_tool_result_chars: int | None = None) -> None:
            ...

        assert _factory_accepts_kwarg(factory, "max_tool_result_chars") is True

    def test_missing_param_is_rejected(self) -> None:
        def factory(worktree: Any) -> None:
            ...

        assert _factory_accepts_kwarg(factory, "max_tool_result_chars") is False

    def test_var_keyword_catch_all_is_accepted(self) -> None:
        def factory(worktree: Any, **kwargs: Any) -> None:
            ...

        assert _factory_accepts_kwarg(factory, "max_tool_result_chars") is True

    def test_uninspectable_factory_is_conservatively_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When ``inspect.signature`` raises (C builtins, degenerate stubs),
        the probe reports ``False`` so the caller drops the kwarg rather than
        risk a ``TypeError`` — the crash-avoiding choice."""

        def _boom(_factory: Any) -> None:
            raise ValueError("no signature available")

        monkeypatch.setattr(selector_module.inspect, "signature", _boom)

        assert (
            _factory_accepts_kwarg(lambda w: None, "max_tool_result_chars")
            is False
        )


class TestBuildBackendWithOptionalCap:
    """Direct unit tests for :func:`_build_backend_with_optional_cap`."""

    def test_supported_factory_receives_cap(self) -> None:
        received: dict[str, Any] = {}

        def new_factory(
            worktree: Any, *, max_tool_result_chars: int | None = None
        ) -> str:
            received["worktree"] = worktree
            received["cap"] = max_tool_result_chars
            return "backend"

        result = _build_backend_with_optional_cap(
            new_factory, Path("/tmp/wt"), 4096
        )

        assert result == "backend"
        assert received["cap"] == 4096
        assert received["worktree"] == Path("/tmp/wt")

    def test_stale_factory_drops_cap_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            result = _build_backend_with_optional_cap(
                _old_factory_no_cap, Path("/tmp/wt"), 4096
            )

        assert result is not None  # no TypeError
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "max_tool_result_chars" in msg
        assert "BACKENDKWARG" in msg
        assert "4096" in msg

    def test_stale_factory_none_cap_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A ``None`` cap disables nothing, so dropping it must NOT warn."""
        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            result = _build_backend_with_optional_cap(
                _old_factory_no_cap, Path("/tmp/wt"), None
            )

        assert result is not None
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []

    def test_scratch_folder_reaches_a_factory_that_accepts_it(self) -> None:
        received: dict[str, Any] = {}

        def new_factory(worktree: Any, **kwargs: Any) -> str:
            received.update(kwargs)
            return "backend"

        _build_backend_with_optional_cap(
            new_factory, Path("/tmp/wt"), None, (), Path("/tmp/git/scratch")
        )

        assert received["scratch_root"] == Path("/tmp/git/scratch")

    def test_stale_factory_runs_without_the_scratch_folder_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            result = _build_backend_with_optional_cap(
                _old_factory_no_cap, Path("/tmp/wt"), None, (), Path("/tmp/s")
            )

        assert result is not None  # no TypeError
        warnings = [r.getMessage() for r in caplog.records]
        assert any("scratch folder" in m for m in warnings)

    def test_shell_settings_reach_a_factory_that_accepts_them(self) -> None:
        """12 December 2026: the end review's model address and name."""
        received: dict[str, Any] = {}

        def new_factory(worktree: Any, **kwargs: Any) -> str:
            received.update(kwargs)
            return "backend"

        settings = {"FACTORY_MODEL_URL": "http://127.0.0.1:9/v1", "FACTORY_MODEL_NAME": "product-check"}
        _build_backend_with_optional_cap(new_factory, Path("/tmp/wt"), None, shell_settings=settings)
        assert received["shell_settings"] == settings

        received.clear()
        _build_backend_with_optional_cap(new_factory, Path("/tmp/wt"), None)
        assert "shell_settings" not in received

    def test_stale_factory_runs_without_the_shell_settings_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            result = _build_backend_with_optional_cap(
                _old_factory_no_cap, Path("/tmp/wt"), None,
                shell_settings={"FACTORY_MODEL_URL": "http://127.0.0.1:9/v1"},
            )

        assert result is not None  # no TypeError
        warnings = [r.getMessage() for r in caplog.records]
        assert any("cannot set FACTORY_MODEL_URL in the shell" in m for m in warnings)


class TestProvidedScratchRoot:
    """3 October 2026: the scratch folder counts only when the backend says
    it allows it."""

    def test_reads_the_folder_the_backend_accepted(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from guardkit.orchestrator.harness.selector import provided_scratch_root

        harness = SimpleNamespace(
            backend=SimpleNamespace(default=SimpleNamespace(scratch_root=tmp_path))
        )
        assert provided_scratch_root(harness) == tmp_path.resolve()

    def test_none_without_a_backend_or_an_accepted_folder(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from guardkit.orchestrator.harness.selector import provided_scratch_root

        assert provided_scratch_root(SimpleNamespace()) is None  # SDK harness
        refused = SimpleNamespace(
            backend=SimpleNamespace(default=SimpleNamespace(scratch_root=None))
        )
        assert provided_scratch_root(refused) is None
        old_factory = SimpleNamespace(backend=SimpleNamespace(default=object()))
        assert provided_scratch_root(old_factory) is None
        assert provided_scratch_root(MagicMock()) is None


class TestSelectHarnessBackendKwargCompat:
    """End-to-end :func:`select_harness` Shape-2 behaviour (AC-2..AC-5)."""

    def test_stale_factory_drops_cap_with_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC-2: a stale guardkitfactory (no ``max_tool_result_chars`` param)
        must construct the harness WITHOUT crashing, dropping the kwarg and
        emitting a loud WARNING (not silently)."""
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        received: dict[str, Any] = {}

        def old_factory(worktree: Any) -> Any:
            received["worktree"] = worktree
            return MagicMock(name="composite-backend")

        _install_fake_guardkitfactory(monkeypatch, old_factory)

        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            harness = select_harness(
                env_var=_TEST_ENV_VAR,
                model=MagicMock(),
                cwd=tmp_path,
                max_tool_result_chars=4096,
            )

        assert harness is not None
        # Factory was called WITHOUT the unsupported kwarg.
        assert received["worktree"] == Path(tmp_path)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("max_tool_result_chars" in r.getMessage() for r in warnings)
        assert any("BACKENDKWARG" in r.getMessage() for r in warnings)

    def test_run24_reproducer_no_typeerror(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """AC-3 (run-24 regression reproducer).

        Pre-fix, ``select_harness`` called
        ``build_autobuild_backend(Path(cwd), max_tool_result_chars=...)``
        unconditionally. Against a stale factory that signature raises
        ``TypeError: ... unexpected keyword argument 'max_tool_result_chars'``
        — the crash that killed every SDK invocation 25s into run-24. Shape 2
        must make this construction succeed.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        _install_fake_guardkitfactory(monkeypatch, _old_factory_no_cap)

        # Sanity: the stale factory genuinely rejects the kwarg, proving this
        # test exercises the real incompatibility (the exact call shape the
        # pre-Shape-2 selector made unconditionally → the run-24 TypeError).
        with pytest.raises(TypeError):
            _old_factory_no_cap(tmp_path, max_tool_result_chars=4096)  # type: ignore[call-arg]

        # Yet select_harness must now construct the harness without raising.
        harness = select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            max_tool_result_chars=4096,
        )
        assert harness is not None

    def test_current_factory_receives_cap_and_no_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC-4 / AC-5: a current guardkitfactory whose signature accepts the
        cap must RECEIVE ``max_tool_result_chars`` (the COACHSYNTH Lever-2
        truncation stays active, not silently disabled) and emit NO warning.
        """
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        received: dict[str, Any] = {}

        def new_factory(
            worktree: Any,
            *,
            max_tool_result_chars: int | None = None,
            shell_role: str | None = None,  # current since 19 October 2026
        ) -> Any:
            received["worktree"] = worktree
            received["cap"] = max_tool_result_chars
            return MagicMock(name="composite-backend")

        _install_fake_guardkitfactory(monkeypatch, new_factory)

        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            harness = select_harness(
                env_var=_TEST_ENV_VAR,
                model=MagicMock(),
                cwd=tmp_path,
                max_tool_result_chars=4096,
            )

        assert harness is not None
        assert received["cap"] == 4096  # forwarded → truncation active
        assert [
            r for r in caplog.records if r.levelno == logging.WARNING
        ] == []

    def test_current_factory_none_cap_forwarded_without_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Player/synthesis default (``None`` cap) on a current factory: the
        ``None`` is forwarded explicitly and nothing is warned about."""
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")

        received: dict[str, Any] = {}

        def new_factory(
            worktree: Any,
            *,
            max_tool_result_chars: int | None = None,
            shell_role: str | None = None,  # current since 19 October 2026
        ) -> Any:
            received["cap"] = max_tool_result_chars
            return MagicMock(name="composite-backend")

        _install_fake_guardkitfactory(monkeypatch, new_factory)

        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            harness = select_harness(
                env_var=_TEST_ENV_VAR,
                model=MagicMock(),
                cwd=tmp_path,
            )

        assert harness is not None
        assert received["cap"] is None
        assert [
            r for r in caplog.records if r.levelno == logging.WARNING
        ] == []


# ----------------------------------------------------------------------
# resolve_harness_name — the one place that answers "which harness?"
# (2026-09-11)
# ----------------------------------------------------------------------


class TestResolveHarnessName:
    """The helper the CLI's pre-flight check asks before requiring the SDK.

    It exists so the default lives in exactly one place: guardkit's autobuild
    CLI has to know which harness a run will use, and re-reading the
    environment variable there would be a second copy of the default, free to
    drift from this module's.
    """

    def test_unset_returns_the_module_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(_TEST_ENV_VAR, raising=False)

        assert (
            selector_module.resolve_harness_name(_TEST_ENV_VAR)
            == selector_module.DEFAULT_HARNESS
        )

    def test_default_is_the_factory_harness(self) -> None:
        """The default is the guardkit factory, not the Claude Agents SDK."""
        assert selector_module.DEFAULT_HARNESS == "langgraph"

    def test_set_value_wins_and_is_lowercased(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "SDK")

        assert selector_module.resolve_harness_name(_TEST_ENV_VAR) == "sdk"

    def test_unknown_value_is_returned_not_corrected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A typo comes back as itself, so a caller can name it in a refusal."""
        monkeypatch.setenv(_TEST_ENV_VAR, "banana")

        name = selector_module.resolve_harness_name(_TEST_ENV_VAR)

        assert name == "banana"
        assert name not in selector_module.SUPPORTED_HARNESSES

    def test_select_harness_refuses_the_same_unknown_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refusal the CLI pre-empts still reads the same here."""
        monkeypatch.setenv(_TEST_ENV_VAR, "banana")

        with pytest.raises(AgentInvocationError) as exc:
            select_harness(env_var=_TEST_ENV_VAR, **_sdk_kwargs())

        assert "Unknown GUARDKIT_HARNESS value: 'banana'" in str(exc.value)
        assert "Expected 'sdk' or 'langgraph'." in str(exc.value)


@_requires_guardkitfactory
def test_langgraph_forwards_progressive_native_tool_sink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
    from guardkitfactory.harness import LangGraphHarness

    sentinel = lambda _event: None  # noqa: E731
    harness = select_harness(
        env_var=_TEST_ENV_VAR,
        model=MagicMock(),
        cwd=tmp_path,
        on_native_tool_event=sentinel,
    )

    assert isinstance(harness, LangGraphHarness)
    assert harness.on_native_tool_event is sentinel


@pytest.mark.personal_run
def test_sdk_drops_progressive_native_tool_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_TEST_ENV_VAR, "sdk")
    from guardkit.orchestrator.harness.sdk_harness import ClaudeSDKHarness

    harness = select_harness(
        env_var=_TEST_ENV_VAR,
        on_native_tool_event=lambda _event: None,
        **_sdk_kwargs(),
    )

    assert isinstance(harness, ClaudeSDKHarness)
    assert not hasattr(harness, "on_native_tool_event")


class TestLaunchDeclarationReachesTheBackend:
    """12 October 2026: the task's pinned ``launch:`` block reaches the shell.

    The selector hands its names to ``build_autobuild_backend`` for every
    role, prepares the worktree's scratch folder when scratch names are
    declared and the caller had none, and never drops the block silently.
    """

    @staticmethod
    def _checkout(tmp_path: Path) -> Path:
        worktree = tmp_path / "wt"
        (worktree / ".git").mkdir(parents=True)
        return worktree

    @staticmethod
    def _recording_factory(received: dict[str, Any]) -> Any:
        def new_factory(worktree: Any, **kwargs: Any) -> Any:
            received["worktree"] = worktree
            received.update(kwargs)
            return MagicMock(name="composite-backend")

        return new_factory

    def test_names_and_scratch_folder_reach_a_non_player_backend(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from guardkit.orchestrator.launch_declaration import LaunchDeclaration
        from guardkit.orchestrator.paths import builder_scratch_dir

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        worktree = self._checkout(tmp_path)
        received: dict[str, Any] = {}
        _install_fake_guardkitfactory(monkeypatch, self._recording_factory(received))

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=worktree,
            harness_role="coach",
            launch_declaration=LaunchDeclaration(
                settings=("BROWSERS_AT",), scratch=("TOOL_CACHE",)
            ),
        )

        assert received["launch_environment"] == {
            "settings": ["BROWSERS_AT"],
            "scratch": ["TOOL_CACHE"],
        }
        # Handed over only as the place the names resolve: the Coach's file
        # tools get no write root for it (B5).
        assert received["launch_scratch_root"] == Path(
            os.path.realpath(builder_scratch_dir(worktree))
        )
        assert "scratch_root" not in received

    def test_a_player_with_its_own_scratch_folder_uses_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from guardkit.orchestrator.launch_declaration import LaunchDeclaration
        from guardkit.orchestrator.paths import prepare_builder_scratch_dir

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        worktree = self._checkout(tmp_path)
        folder = prepare_builder_scratch_dir(worktree)
        received: dict[str, Any] = {}
        _install_fake_guardkitfactory(monkeypatch, self._recording_factory(received))

        class _PlayerCapableHarness:
            def __init__(self, *, player_config: Any = None, **kwargs: Any) -> None:
                self.kwargs = kwargs

        monkeypatch.setattr(
            sys.modules["guardkitfactory.harness"],
            "LangGraphHarness",
            _PlayerCapableHarness,
        )
        monkeypatch.setattr(
            selector_module, "_load_player_project_inputs",
            lambda _wt, **_kwargs: {"protected_paths": (), "required_documents": ()},
        )
        monkeypatch.setattr(
            selector_module, "_configure_dcode_launch", lambda _wt: tmp_path
        )

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=worktree,
            harness_role="player",
            scratch_root=folder,
            launch_declaration=LaunchDeclaration(scratch=("TOOL_CACHE",)),
        )

        assert received["scratch_root"] == folder
        assert "launch_scratch_root" not in received

    def test_settings_only_needs_no_scratch_folder(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from guardkit.orchestrator.launch_declaration import LaunchDeclaration

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        received: dict[str, Any] = {}
        _install_fake_guardkitfactory(monkeypatch, self._recording_factory(received))

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            launch_declaration=LaunchDeclaration(settings=("BROWSERS_AT",)),
        )

        assert received["launch_environment"]["settings"] == ["BROWSERS_AT"]
        assert "scratch_root" not in received

    def test_no_declaration_leaves_the_backend_call_unchanged(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        received: dict[str, Any] = {}
        _install_fake_guardkitfactory(monkeypatch, self._recording_factory(received))

        select_harness(
            env_var=_TEST_ENV_VAR,
            model=MagicMock(),
            cwd=tmp_path,
            launch_declaration=None,
        )

        # The shell role is always named (19 October 2026); nothing else.
        assert set(received) == {"worktree", "max_tool_result_chars", "shell_role"}
        assert received["shell_role"] == "specialist"

    def test_declared_scratch_without_a_scratch_folder_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from guardkit.orchestrator.launch_declaration import LaunchDeclaration

        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        _install_fake_guardkitfactory(
            monkeypatch, self._recording_factory({})
        )

        with pytest.raises(AgentInvocationError, match="no scratch folder"):
            select_harness(
                env_var=_TEST_ENV_VAR,
                model=MagicMock(),
                cwd=tmp_path,  # not a git checkout
                launch_declaration=LaunchDeclaration(scratch=("TOOL_CACHE",)),
            )

    def test_a_stale_factory_cannot_drop_the_block(self) -> None:
        with pytest.raises(AgentInvocationError, match="cannot be dropped"):
            _build_backend_with_optional_cap(
                _old_factory_no_cap,
                Path("/tmp/wt"),
                None,
                (),
                None,
                {"settings": ["BROWSERS_AT"], "scratch": []},
            )
        with pytest.raises(AgentInvocationError, match="outside the project"):
            _build_backend_with_optional_cap(
                lambda worktree, *, launch_environment=None: None,
                Path("/tmp/wt"),
                None,
                (),
                None,
                {"settings": [], "scratch": ["TOOL_CACHE"]},
                Path("/tmp/git/scratch"),
            )


# ----------------------------------------------------------------------
# 18 October 2026 (build FEAT-05EE, FEAT-B463): GuardKit asks the factory to
# lock the dcode profile it made itself, and only that one.
# ----------------------------------------------------------------------


def _own_profile_at(monkeypatch: pytest.MonkeyPatch, made: Path) -> None:
    """Make the selector's own profile at ``made``; other temporary folders as usual."""

    real = selector_module.tempfile.mkdtemp

    def mkdtemp(**kwargs: Any) -> str:
        if not str(kwargs.get("prefix", "")).startswith("guardkit-dcode-"):
            return real(**kwargs)
        made.mkdir()
        return str(made)

    monkeypatch.setattr(selector_module.tempfile, "mkdtemp", mkdtemp)


def test_an_old_factory_gets_no_lock_and_keeps_todays_behaviour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """New GuardKit with a released guardkitfactory that has no lock_profile_identity."""

    pytest.importorskip("guardkitfactory")
    monkeypatch.setattr(selector_module, "_AUTO_DCODE_PROFILE", None)
    for name in ("DEEPAGENTS_HOME", "DEEPAGENTS_CODE_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    made = tmp_path / "auto-profile"
    _own_profile_at(monkeypatch, made)
    monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
    constructions, config_calls, _backend_calls = TestRequiredPlayerSelection._install_factory(
        monkeypatch, accepts_required_documents=False
    )

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=worktree, harness_role="player")

    assert len(config_calls) == 1 and "lock_profile_identity" not in config_calls[0]
    assert config_calls[0]["dcode_home"] == made.resolve()
    assert constructions


# ----------------------------------------------------------------------
# 19 October 2026: the factory is told which agent a shell is for, so the
# builder's and the checker's shells get their own home and temporary
# folders and the builder cannot change what the checker runs.
# ----------------------------------------------------------------------


class TestShellRoleReachesTheBackend:
    @staticmethod
    def _recording_factory(received: dict[str, Any]) -> Any:
        def new_factory(worktree: Any, **kwargs: Any) -> Any:
            received.update(kwargs)
            return MagicMock(name="composite-backend")

        return new_factory

    @pytest.mark.parametrize(
        "harness_role, shell_role",
        [("player", "builder"), ("coach", "checker"), (None, "specialist"),
         ("design", "specialist")],
    )
    def test_each_harness_role_names_its_shell(
        self, harness_role: Any, shell_role: str
    ) -> None:
        from guardkit.orchestrator.harness.selector import shell_role_for

        assert shell_role_for(harness_role) == shell_role

    @pytest.mark.parametrize(
        "harness_role, shell_role", [("coach", "checker"), (None, "specialist")]
    )
    def test_select_harness_hands_the_role_to_the_factory(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        harness_role: Any,
        shell_role: str,
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        received: dict[str, Any] = {}
        _install_fake_guardkitfactory(monkeypatch, self._recording_factory(received))

        select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
            harness_role=harness_role,
        )

        assert received["shell_role"] == shell_role

    def test_the_role_is_forwarded_to_a_factory_that_takes_it(self) -> None:
        received: dict[str, Any] = {}
        _build_backend_with_optional_cap(
            self._recording_factory(received), Path("/tmp/wt"), None,
            shell_role="builder",
        )
        assert received["shell_role"] == "builder"

    def test_an_older_factory_still_builds_and_the_drop_is_said(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(
            logging.WARNING, logger="guardkit.orchestrator.harness.selector"
        ):
            result = _build_backend_with_optional_cap(
                lambda worktree, *, max_tool_result_chars=None: "backend",
                Path("/tmp/wt"), None, shell_role="checker",
            )
        assert result == "backend"
        assert "checker's shell its own home" in caplog.text

    def test_no_role_passes_nothing(self) -> None:
        received: dict[str, Any] = {}
        _build_backend_with_optional_cap(
            self._recording_factory(received), Path("/tmp/wt"), None
        )
        assert "shell_role" not in received


class TestTheEndReviewsClockReachesTheHarness:
    """24 November 2026 (ai-transition docs/designs/end-review-time-2026-11-24.md, arm
    2): ``review_clock`` (the end review's only) reaches ``LangGraphHarness``; an
    older guardkitfactory that cannot take it still runs, with a warning; it is
    never passed when not asked for."""

    @_requires_guardkitfactory
    def test_the_real_harness_receives_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        asked = select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
            harness_role="coach", review_clock=True,
        )
        plain = select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path, harness_role="coach",
        )
        assert asked.review_clock is True
        assert plain.review_clock is False

    def test_an_older_factory_runs_without_it_and_says_so(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        seen: list[dict[str, Any]] = []

        class _Older:
            def __init__(self, *, model: Any, backend: Any, permissions: Any,
                         recursion_limit: Any) -> None:
                seen.append({"model": model})

        _install_fake_guardkitfactory(monkeypatch, lambda worktree, **kwargs: worktree)
        sys.modules["guardkitfactory.harness"].LangGraphHarness = _Older  # type: ignore[attr-defined]
        with caplog.at_level(logging.WARNING, logger=selector_module.__name__):
            select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                           harness_role="coach", review_clock=True)
        assert len(seen) == 1
        assert any("cannot give the end review its clock" in r.getMessage()
                   for r in caplog.records)

    def test_not_asked_for_is_not_passed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        seen: list[dict[str, Any]] = []

        class _Harness:
            def __init__(self, **kwargs: Any) -> None:
                seen.append(kwargs)

        _install_fake_guardkitfactory(monkeypatch, lambda worktree, **kwargs: worktree)
        sys.modules["guardkitfactory.harness"].LangGraphHarness = _Harness  # type: ignore[attr-defined]
        select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                       harness_role="coach")
        select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                       harness_role="coach", review_clock=False)
        select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                       harness_role="coach", review_clock=True)
        assert ["review_clock" in kwargs for kwargs in seen] == [False, False, True]
        assert seen[2]["review_clock"] is True


class TestLanguageServersReachTheHarness:
    """29 October 2026: the task's pinned ``language_servers`` reach
    ``LangGraphHarness`` (the invoker passes them for the builder's
    ``code_references``); an older guardkitfactory that cannot take them
    still runs, without the tool. The selector itself does not look at the
    role."""

    _PINNED = [{"command": ["gopls"], "files": ["**/*.go"]}]

    @_requires_guardkitfactory
    def test_the_real_harness_receives_them(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        harness = select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
            harness_role="coach", language_servers=self._PINNED,
        )
        assert harness.language_servers == self._PINNED

    def test_an_older_factory_runs_without_them(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        captured = _install_fake_guardkitfactory(
            monkeypatch, lambda worktree, **kwargs: worktree
        )
        with caplog.at_level(logging.INFO, logger=selector_module.__name__):
            select_harness(
                env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                harness_role="coach", language_servers=self._PINNED,
            )
        assert "harness" in captured
        assert any("cannot take language_servers" in r.getMessage()
                   for r in caplog.records)

    def test_none_is_not_passed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        seen: list[dict[str, Any]] = []

        class _Harness:
            def __init__(self, **kwargs: Any) -> None:
                seen.append(kwargs)

        _install_fake_guardkitfactory(monkeypatch, lambda worktree, **kwargs: worktree)
        sys.modules["guardkitfactory.harness"].LangGraphHarness = _Harness  # type: ignore[attr-defined]
        select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                       harness_role="coach", language_servers=None)
        assert "language_servers" not in seen[0]


class TestWebDoorReachesTheHarness:
    """12 December 2026 (ai-transition docs/designs/web-tools-and-sandbox-reach-2026-12-12.md):
    the factory's web door address reaches ``LangGraphHarness`` when the
    invoker passes it; an older guardkitfactory that cannot take it still
    runs, without the web tools; ``None`` is never passed."""

    _DOOR = "http://192.0.2.1:31826"

    @_requires_guardkitfactory
    def test_the_real_harness_receives_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from guardkitfactory.harness import LangGraphHarness

        if not selector_module._factory_accepts_kwarg(LangGraphHarness, "web_door"):
            pytest.skip("the installed guardkitfactory predates web_door")
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        harness = select_harness(
            env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
            harness_role="coach", web_door=self._DOOR,
        )
        assert harness.web_door == self._DOOR

    def test_an_older_factory_runs_without_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        captured = _install_fake_guardkitfactory(
            monkeypatch, lambda worktree, **kwargs: worktree
        )
        # The reviewer role: a factory this old has no Player seam at all, so
        # a builder could not start on it whatever the door; the selector's
        # web_door handling is the same for every role.
        with caplog.at_level(logging.INFO, logger=selector_module.__name__):
            select_harness(
                env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                harness_role="coach", web_door=self._DOOR,
            )
        assert "harness" in captured
        assert any("cannot take web_door" in r.getMessage() for r in caplog.records)

    def test_none_is_not_passed_and_a_door_is(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_TEST_ENV_VAR, "langgraph")
        seen: list[dict[str, Any]] = []

        class _Harness:
            def __init__(self, *, web_door: Any = None, **kwargs: Any) -> None:
                seen.append({**kwargs, **({"web_door": web_door} if web_door else {})})

        _install_fake_guardkitfactory(monkeypatch, lambda worktree, **kwargs: worktree)
        sys.modules["guardkitfactory.harness"].LangGraphHarness = _Harness  # type: ignore[attr-defined]
        select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                       harness_role="coach", web_door=None)
        select_harness(env_var=_TEST_ENV_VAR, model=MagicMock(), cwd=tmp_path,
                       harness_role="player", web_door=self._DOOR)
        assert "web_door" not in seen[0]
        assert seen[1]["web_door"] == self._DOOR
