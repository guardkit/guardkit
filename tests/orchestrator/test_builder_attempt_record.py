"""Each builder attempt writes its record as it goes (5 December 2026).

With ``GUARDKIT_AUTOBUILD_PRESERVE_DEBUG`` on, the harness's callback sends
every model call ("call"), every answer ("reply": visible text, thinking text,
the tools it asked for, why it stopped, token counts) and every tool start,
result and error, each with a UTC time, to the same sink the orchestrator
wires (``_native_tool_sink``), which appends them to the attempt's
``sdk_debug/turn_<n>/messages.jsonl`` as they happen. An attempt cut off at
its time limit therefore leaves what it did and said.

Driven through guardkitfactory's real harness and callback handler and
LangChain's own callback calls, with a scripted chat model standing in for the
model server. Every credential below is a made-up value of a real shape.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

pytest.importorskip("langchain_core")
langgraph_harness = pytest.importorskip("guardkitfactory.harness.langgraph_harness")

from langchain_core.language_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from guardkit.orchestrator import sdk_debug  # noqa: E402
from guardkit.orchestrator.agent_invoker import (  # noqa: E402
    ToolCallCounter,
    _native_tool_sink,
)

TASK_ID = "TASK-REC-001"

# Fake values in the shapes of a gateway key, GitHub's tokens and a generic
# ``*_TOKEN`` setting. None is a real credential.
FAKE_GATEWAY_KEY = "sk-fakegateway0123456789abcdefABCDEF"
FAKE_GITHUB_TOKEN = "ghp_FAKE0123456789abcdefghijklmnopqrstuv"
FAKE_GITHUB_PAT = "github_pat_11FAKE0123456789_abcdefghijklmnopqrstuvwxyz0123"
FAKE_SETTING_TOKEN = "fake-deploy-token-0123456789"
FAKES = (FAKE_GATEWAY_KEY, FAKE_GITHUB_TOKEN, FAKE_GITHUB_PAT, FAKE_SETTING_TOKEN)


class _ScriptedChatModel(BaseChatModel):
    """Answers from a list; with no answer left, the call never returns."""

    replies: List[AIMessage] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        raise NotImplementedError("called asynchronously only")

    async def _agenerate(self, messages: Any, stop: Any = None, run_manager: Any = None,
                         **kwargs: Any) -> ChatResult:
        if not self.replies:
            await asyncio.sleep(3600)
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])


def _reply(thinking: str = "The guide says where the tests live.") -> AIMessage:
    return AIMessage(
        content="I will read the settings file.",
        additional_kwargs={"reasoning_content": thinking},
        tool_calls=[{"name": "read_file", "args": {"path": "deploy/.env"}, "id": "call-1"}],
        response_metadata={"finish_reason": "tool_calls"},
        usage_metadata={"input_tokens": 1500, "output_tokens": 90, "total_tokens": 1590},
    )


def _debug_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(sdk_debug.ENV_VAR, "1")
    debug_dir = sdk_debug.preserve_prompt(tmp_path, TASK_ID, 1, "player", "build it", None)
    assert debug_dir is not None
    return debug_dir


def _records(debug_dir: Path) -> List[dict]:
    lines = (debug_dir / "messages.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _run_cut_off_attempt(debug_dir: Path, counter: ToolCallCounter, file_text: str,
                         thinking: str) -> Any:
    """One builder attempt: a reply asking for a file, the file read, then a
    second call still running when the attempt is cancelled at its limit."""
    harness = langgraph_harness.LangGraphHarness(
        model="ignored",
        on_native_tool_event=_native_tool_sink(
            debug_dir, sdk_debug.preserve_event_checked, counter
        ),
    )
    model = _ScriptedChatModel(replies=[_reply(thinking)])
    second_call = asyncio.Event()

    async def builder_run(_input: dict, *, config: dict) -> dict:
        callbacks = {"callbacks": config["callbacks"]}
        await model.ainvoke([HumanMessage(content="build it")], config=callbacks)
        handler = config["callbacks"][0]
        tool_run = uuid4()
        handler.on_tool_start({"name": "read_file"}, '{"path": "deploy/.env"}', run_id=tool_run)
        handler.on_tool_end(ToolMessage(content=file_text, tool_call_id="call-1"), run_id=tool_run)
        second_call.set()
        await model.ainvoke([HumanMessage(content="build it")], config=callbacks)
        return {"messages": []}

    agent = MagicMock(name="builder_agent")
    agent.ainvoke = builder_run

    async def scenario() -> None:
        with patch.object(langgraph_harness, "create_deep_agent", return_value=agent):
            stream = harness.invoke(prompt="build it", role="coach", tools=[],
                                    cwd=Path.cwd(), timeout_seconds=30)

            async def consume() -> None:
                async for _ in stream:
                    pass

            consumer = asyncio.create_task(consume())
            waiter = asyncio.create_task(second_call.wait())
            await asyncio.wait({consumer, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if consumer.done():
                consumer.result()  # the run ended before its second call: say why
            for _ in range(500):
                if len(_records(debug_dir)) == 5:
                    break
                await asyncio.sleep(0.01)
            await harness.cancel()
            with suppress(asyncio.CancelledError):
                await consumer

    asyncio.run(scenario())
    return harness


def test_a_cut_off_attempt_leaves_its_calls_replies_and_tools_each_with_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    debug_dir = _debug_dir(tmp_path, monkeypatch)
    counter = ToolCallCounter()

    _run_cut_off_attempt(debug_dir, counter, "PORT=8080\n", "Read the settings first.")

    records = _records(debug_dir)
    assert [r["phase"] for r in records] == ["call", "reply", "start", "end", "call"]
    for record in records:
        assert record["type"] == "NativeToolEvent"
        assert datetime.fromisoformat(record["time"]).utcoffset() == timedelta(0)
    reply = records[1]["payload"]
    assert reply["text"] == "I will read the settings file."
    assert reply["thinking"] == "Read the settings first."
    assert reply["tool_calls"] == [{"name": "read_file", "id": "call-1"}]
    assert reply["stop_reason"] == "tool_calls"
    assert reply["usage"]["input_tokens"] == 1500
    assert reply["usage"]["output_tokens"] == 90
    assert records[2]["payload"] == '{"path": "deploy/.env"}'
    assert records[3]["payload"]["content"] == "PORT=8080\n"
    # The call still running at the cut-off has no reply.
    assert records[4]["run_id"] != records[0]["run_id"]
    # Replies and calls are not tool calls: one tool ran.
    assert counter.total() == 1


def test_planted_credentials_in_a_tool_result_and_in_thinking_are_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sdk_debug, "_redactor", None)
    debug_dir = _debug_dir(tmp_path, monkeypatch)
    file_text = (
        f"LLM_GATEWAY_URL=http://gateway.invalid:4000\n"
        f"gateway key {FAKE_GATEWAY_KEY}\n"
        f"{FAKE_GITHUB_TOKEN}\n"
        f"{FAKE_GITHUB_PAT}\n"
        f"FLEET_DEPLOY_TOKEN={FAKE_SETTING_TOKEN}\n"
    )
    thinking = (
        f"The settings hold the gateway key {FAKE_GATEWAY_KEY}, a token "
        f"{FAKE_GITHUB_TOKEN} and another {FAKE_GITHUB_PAT}; the deploy line is "
        f"FLEET_DEPLOY_TOKEN={FAKE_SETTING_TOKEN}"
    )

    _run_cut_off_attempt(debug_dir, ToolCallCounter(), file_text, thinking)

    written = (debug_dir / "messages.jsonl").read_text(encoding="utf-8")
    for fake in FAKES:
        assert fake not in written, fake
    records = _records(debug_dir)
    assert "[REDACTED]" in records[1]["payload"]["thinking"]
    assert "[REDACTED]" in records[3]["payload"]["content"]
    # The words around the masked values are kept.
    assert records[1]["payload"]["thinking"].startswith("The settings hold the gateway key")
    assert "LLM_GATEWAY_URL=http://gateway.invalid:4000" in records[3]["payload"]["content"]


def test_a_recorder_failure_never_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    debug_dir = _debug_dir(tmp_path, monkeypatch)
    # The recorder appends nothing, so every event is a recorder failure.
    monkeypatch.setattr(sdk_debug, "preserve_event", lambda *_args: None)
    handler = langgraph_harness._ModelActivityCallbackHandler(
        None, _native_tool_sink(debug_dir, sdk_debug.preserve_event_checked, None)
    )
    model = _ScriptedChatModel(replies=[_reply()])

    answer = asyncio.run(
        model.ainvoke([HumanMessage(content="build it")], config={"callbacks": [handler]})
    )

    assert answer.content == "I will read the settings file."
    assert handler.sink_failures == 2


def test_reply_and_call_events_are_not_counted_as_tool_calls() -> None:
    counter = ToolCallCounter()
    for phase in ("call", "reply", "start", "end", "error"):
        counter.record_native(
            langgraph_harness.NativeToolEvent(
                phase=phase, run_id="r", parent_run_id=None,
                tool_name="read_file" if phase in ("start", "end", "error") else None,
                payload={},
            )
        )
    assert counter.total() == 1


@pytest.mark.parametrize(
    "code",
    [
        "id = Column(Integer, primary_key=True)\nname = Column(String)\n",
        "client = Client(max_tokens=4096)\nresult = client.run()\n",
        "items.map(job => <Row key={job.id} job={job} />)\nexport default List\n",
    ],
)
def test_text_the_masking_cuts_short_is_marked_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """The masking (27 October 2026) drops the rest of a text after the first
    name that looks like a credential, and ordinary code trips it. It is not
    loosened; every text it cuts short ends with one marker a count can find,
    in a tool result and in a reply's thinking alike, and the reply's token
    counts stay numbers."""
    debug_dir = _debug_dir(tmp_path, monkeypatch)

    _run_cut_off_attempt(debug_dir, ToolCallCounter(), code, f"The file says {code}")

    records = _records(debug_dir)
    content = records[3]["payload"]["content"]
    thinking = records[1]["payload"]["thinking"]
    assert content.endswith(sdk_debug.MASKED_REST_MARKER)
    assert thinking.endswith(sdk_debug.MASKED_REST_MARKER)
    written = (debug_dir / "messages.jsonl").read_text(encoding="utf-8")
    # One for the tool result, one for the thinking: nothing else was cut.
    assert written.count(sdk_debug.MASKED_REST_MARKER) == 2
    assert sum(sdk_debug.MASKED_REST_MARKER in json.dumps(r) for r in records) == 2
    assert records[1]["payload"]["usage"] == {
        "input_tokens": 1500, "output_tokens": 90, "total_tokens": 1590,
    }


def test_a_plain_number_setting_does_not_rewrite_run_ids_or_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forge hands every build container GUARDKIT_STAMP_MODEL_MAX_TOKENS, a
    plain number with a credential-looking name. Its value is not replaced
    wherever it appears (5 December 2026), so a run id holding that number
    still pairs a call with its reply. A setting whose value is not a plain
    number is still replaced everywhere."""
    monkeypatch.setattr(sdk_debug, "_redactor", None)
    monkeypatch.setenv("GUARDKIT_STAMP_MODEL_MAX_TOKENS", "4096")
    monkeypatch.setenv("FLEET_DEPLOY_TOKEN", FAKE_SETTING_TOKEN)
    debug_dir = _debug_dir(tmp_path, monkeypatch)
    run_id = "run-4096-0000"
    text = f"wrote 14096 bytes in 4096 ms; the deploy value is {FAKE_SETTING_TOKEN}"
    for phase, payload in (("call", {"messages": 4096}), ("reply", {"text": text})):
        sdk_debug.preserve_event_checked(
            debug_dir,
            langgraph_harness.NativeToolEvent(
                phase=phase, run_id=run_id, parent_run_id="parent-4096",
                tool_name=None, payload=payload,
            ),
        )

    call, reply = _records(debug_dir)
    assert call["run_id"] == reply["run_id"] == run_id
    assert reply["parent_run_id"] == "parent-4096"
    assert call["payload"] == {"messages": 4096}
    assert reply["payload"]["text"] == (
        "wrote 14096 bytes in 4096 ms; the deploy value is [REDACTED]"
    )
    # The failure record's walk uses the same list of setting values.
    scrubbed = sdk_debug._FailureScrubber().text(f"run-4096 {FAKE_SETTING_TOKEN}")
    assert scrubbed == "run-4096 [REDACTED]"
