"""Proof that a refused call to the factory's model reaches the repair and the owner in the server's words.

Plain words (12 December 2026, FEAT-0DC9): the model server refused the
product's call during the whole-feature check ("System message must be at the
beginning"), the product printed only "the local model could not be reached",
and so the repair and the owner never saw the server's reason. GuardKit now
points the check at its own pass-through on this machine's loopback, which
sends every call on unchanged and keeps each error reply. These tests prove

1. the pass-through changes nothing a product sends or receives: status,
   body and a streamed reply come back as the server sent them;
2. it keeps the status, the call and the server's own message of each error
   reply, counted, and says when the address did not answer at all;
3. the repair's instructions, the record (whose attempt facts the reviewer
   is also handed) and the line Forge reads all carry the server's words; and
4. nothing is added when no call failed.

The stand-in model server below is plain HTTP on 127.0.0.1; no model is
called. The project's check is a one-line command that calls the address it
is given and, like the real product, prints only its own wording.
"""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List
from unittest.mock import patch

import pytest

from guardkit.orchestrator.feature_check import (
    FeatureCheckAttempt,
    build_feature_check_feedback,
    model_refusal_lines,
    model_refusal_sentence,
)
from guardkit.orchestrator.model_call_relay import (
    MESSAGE_LIMIT,
    ModelCallRelay,
    loopback_proxy_bypass,
    server_message,
    start_model_call_relay,
)

REFUSAL = "System message must be at the beginning."


class _StandIn:
    """An OpenAI-compatible stand-in that refuses a second system message."""

    def __init__(self) -> None:
        self.requests: List[dict] = []
        stand_in = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stand_in.requests.append(
                    {"path": self.path, "headers": dict(self.headers), "body": body}
                )
                data = json.loads(body or b"{}")
                if data.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for part in (b"data: one\n\n", b"data: two\n\n", b"data: [DONE]\n\n"):
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                    self.wfile.write(b"0\r\n\r\n")
                    return
                roles = [m.get("role") for m in data.get("messages", [])]
                if "system" in roles[1:]:
                    reply = json.dumps(
                        {"error": {"message": REFUSAL, "type": "BadRequestError", "code": 400}}
                    ).encode()
                    self.send_response(400)
                else:
                    reply = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stand_in():
    s = _StandIn()
    yield s
    s.close()


def _post(url: str, payload: dict, headers: dict | None = None):
    req = urllib.request.Request(
        url + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


TWO_SYSTEMS = {
    "model": "product-check",
    "messages": [
        {"role": "system", "content": "a"},
        {"role": "system", "content": "b"},
        {"role": "user", "content": "c"},
    ],
}
ONE_SYSTEM = {
    "model": "product-check",
    "messages": [{"role": "system", "content": "a"}, {"role": "user", "content": "c"}],
}


# ---------------------------------------------------------------------------
# 1 and 2. The pass-through itself
# ---------------------------------------------------------------------------


def test_the_relay_passes_calls_on_unchanged_and_keeps_the_refusal(stand_in) -> None:
    relay = ModelCallRelay(stand_in.url, timeout=10)
    try:
        assert relay.url.startswith("http://127.0.0.1:") and relay.url.endswith("/v1")
        ok_status, ok_body = _post(relay.url, ONE_SYSTEM, {"Authorization": "Bearer placeholder"})
        bad_status, bad_body = _post(relay.url, TWO_SYSTEMS)
        _post(relay.url, TWO_SYSTEMS)
    finally:
        record = relay.stop()

    # What the product receives is what the server sent.
    assert ok_status == 200 and json.loads(ok_body)["choices"][0]["message"]["content"] == "ok"
    assert bad_status == 400 and json.loads(bad_body)["error"]["message"] == REFUSAL
    # What the server received is what the product sent, key header included.
    assert json.loads(stand_in.requests[0]["body"]) == ONE_SYSTEM
    assert stand_in.requests[0]["path"] == "/v1/chat/completions"
    assert stand_in.requests[0]["headers"].get("Authorization") == "Bearer placeholder"
    # The record: three calls, two failed, one refusal kept with its count.
    assert record["calls"] == 3 and record["failed"] == 2
    assert len(record["refusals"]) == 1
    entry = record["refusals"][0]
    assert entry["status"] == 400
    assert entry["method"] == "POST" and entry["path"] == "/v1/chat/completions"
    assert entry["message"] == REFUSAL and entry["count"] == 2
    # Nothing of a request body is kept.
    assert "content" not in json.dumps(record)


def test_a_streamed_reply_is_passed_back_whole(stand_in) -> None:
    relay = ModelCallRelay(stand_in.url, timeout=10)
    try:
        status, body = _post(relay.url, dict(ONE_SYSTEM, stream=True))
    finally:
        record = relay.stop()
    assert status == 200
    assert body == b"data: one\n\ndata: two\n\ndata: [DONE]\n\n"
    assert record["calls"] == 1 and record["failed"] == 0 and record["refusals"] == []


def test_an_address_that_does_not_answer_is_said_so() -> None:
    closed = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = closed.server_address[1]
    closed.server_close()
    relay = ModelCallRelay(f"http://127.0.0.1:{port}/v1", timeout=5)
    try:
        status, body = _post(relay.url, ONE_SYSTEM)
    finally:
        record = relay.stop()
    assert status == 502
    assert "could not be reached" in json.loads(body)["error"]["message"]
    assert record["failed"] == 1
    assert record["refusals"][0]["status"] is None
    assert "could not be reached" in record["refusals"][0]["message"]


def test_the_server_s_message_is_read_from_the_body() -> None:
    assert server_message(b'{"error": {"message": " refused "}}') == "refused"
    assert server_message(b'{"error": "plain"}') == "plain"
    assert server_message(b'{"message": "top"}') == "top"
    assert server_message(b"Bad Gateway") == "Bad Gateway"
    long = server_message(b"x" * (MESSAGE_LIMIT + 50))
    assert long.endswith("…[cut]") and len(long) < MESSAGE_LIMIT + 20


def test_a_relay_that_cannot_start_leaves_the_address_alone() -> None:
    assert start_model_call_relay("not a url", timeout=5) is None


def test_the_proxy_is_told_to_leave_the_loopback_alone() -> None:
    assert loopback_proxy_bypass({}) == {}
    assert loopback_proxy_bypass({"HTTP_PROXY": "http://p:3128", "NO_PROXY": "127.0.0.1"}) == {}
    added = loopback_proxy_bypass({"https_proxy": "http://p:3128", "NO_PROXY": "a.example"})
    assert added == {"NO_PROXY": "a.example,127.0.0.1", "no_proxy": "a.example,127.0.0.1"}


# ---------------------------------------------------------------------------
# 3 and 4. Where the server's words go
# ---------------------------------------------------------------------------


REFUSED_CALLS = {
    "calls": 6,
    "failed": 1,
    "refusals": [
        {
            "status": 400,
            "method": "POST",
            "path": "/v1/chat/completions",
            "message": REFUSAL,
            "count": 1,
            "first_at": "2026-12-10T00:54:28Z",
        }
    ],
    "refusals_not_kept": 0,
}


def _attempt(model_calls: dict) -> FeatureCheckAttempt:
    return FeatureCheckAttempt(
        attempt=1,
        command="python3 scripts/live_check.py",
        candidate_sha="abc",
        passed=False,
        exit_code=1,
        stderr_tail="the model could not be reached",
        model_calls=model_calls,
    )


def test_the_repair_is_told_the_server_s_words() -> None:
    feedback = build_feature_check_feedback(
        _attempt(REFUSED_CALLS), request_words="assess an advert", titles=[]
    )
    assert "THE FACTORY'S MODEL REFUSED CALLS DURING THIS CHECK." in feedback
    assert f"400 to POST /v1/chat/completions (1 time): {REFUSAL}" in feedback
    assert "6 time(s), and 1 of those calls got an error reply" in feedback
    # It comes before the check's own output, which is still there whole.
    assert feedback.index("REFUSED CALLS") < feedback.index("the model could not be reached")


def test_nothing_is_added_when_no_call_failed() -> None:
    quiet = {"calls": 3, "failed": 0, "refusals": [], "refusals_not_kept": 0}
    with_record = build_feature_check_feedback(_attempt(quiet), request_words="x", titles=[])
    without = build_feature_check_feedback(_attempt({}), request_words="x", titles=[])
    assert with_record == without
    assert model_refusal_lines(quiet) == [] and model_refusal_sentence(quiet) is None


def test_the_owner_s_sentence_is_scrubbed_and_bounded() -> None:
    sentence = model_refusal_sentence(REFUSED_CALLS)
    assert sentence == (
        "the factory's model refused 1 of the 6 call(s) the check made in its "
        f"last attempt; the model server said: 400 {REFUSAL}"
    )
    noisy = json.loads(json.dumps(REFUSED_CALLS))
    noisy["refusals"][0]["message"] = "token sk-" + "a" * 40 + " " + "y" * 400
    noisy_sentence = model_refusal_sentence(noisy)
    assert "sk-" + "a" * 40 not in noisy_sentence
    assert noisy_sentence.endswith("…[cut]")


def test_the_record_carries_the_calls_only_when_there_were_any() -> None:
    assert _attempt(REFUSED_CALLS).to_dict()["model_calls"] == REFUSED_CALLS
    assert "model_calls" not in _attempt({}).to_dict()


# ---------------------------------------------------------------------------
# The whole path: a build whose check's model call is refused
# ---------------------------------------------------------------------------


CHECK_COMMAND = (
    "python3 -c \"import json,os,sys,urllib.request as u;"
    "b=json.dumps({'messages':[{'role':'system','content':'a'},{'role':'system','content':'b'}]}).encode();"
    "r=u.Request(os.environ['FACTORY_MODEL_URL']+'/chat/completions',data=b,"
    "headers={'Content-Type':'application/json'});\n"
    "try: u.urlopen(r,timeout=10)\n"
    "except Exception: print('the model could not be reached', file=sys.stderr); sys.exit(1)\""
)


def test_a_refused_call_reaches_the_repair_the_record_and_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stand_in
) -> None:
    from tests.orchestrator.test_feature_check import (
        _WaveRecorder,
        _make_feature,
        _make_project,
        _receipt,
        _run_build,
    )
    from guardkit.orchestrator.feature_check import STOPPED_BECAUSE_MARKER

    monkeypatch.setenv("OPENAI_BASE_URL", stand_in.url)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MAX_RETRIES", raising=False)
    repo_root, worktree = _make_project(tmp_path, declaration=None)
    (repo_root / ".guardkit").mkdir(parents=True, exist_ok=True)
    (repo_root / ".guardkit" / "config.yaml").write_text(
        "toolchain:\n  test: \"make test\"\n  feature_check: " + json.dumps(CHECK_COMMAND) + "\n",
        encoding="utf-8",
    )
    feature = _make_feature(worktree)
    recorder = _WaveRecorder(worktree)
    out = io.StringIO()
    with patch("sys.stdout", out):
        _, _, result = _run_build(
            repo_root, worktree, feature, recorder,
            orchestrator_kwargs={"model": "product-check"},
        )

    assert result.status == "failed"
    # The repair was told the server's words, not only the product's.
    assert len(recorder.feedback) == 2
    assert REFUSAL in recorder.feedback[1]
    assert "the model could not be reached" in recorder.feedback[1]
    # The record keeps them for every attempt.
    attempts = _receipt(worktree)["attempts"]
    assert [a["model_calls"]["refusals"][0]["message"] for a in attempts] == [REFUSAL, REFUSAL]
    # The build's own error and Forge's one line carry them to the owner.
    assert REFUSAL in (result.error or "")
    lines = [
        line for line in out.getvalue().splitlines()
        if line.startswith(STOPPED_BECAUSE_MARKER + " ")
    ]
    assert len(lines) == 1
    sentence = json.loads(lines[0][len(STOPPED_BECAUSE_MARKER) + 1:])["sentence"]
    assert sentence.startswith("the whole-feature check failed: the factory's model refused")
    assert REFUSAL in sentence
    # The server saw the product's own request.
    assert all(r["path"] == "/v1/chat/completions" for r in stand_in.requests)


def test_a_check_that_calls_no_model_prints_no_line_for_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stand_in
) -> None:
    from tests.orchestrator.test_feature_check import (
        _WaveRecorder,
        _declaration,
        _make_feature,
        _make_project,
        _receipt,
        _run_build,
    )
    from guardkit.orchestrator.feature_check import STOPPED_BECAUSE_MARKER

    monkeypatch.setenv("OPENAI_BASE_URL", stand_in.url)
    monkeypatch.delenv("GUARDKIT_FEATURE_CHECK_MODEL", raising=False)
    repo_root, worktree = _make_project(
        tmp_path, declaration=_declaration("sh qa/feature-check.sh")
    )
    feature = _make_feature(worktree)
    recorder = _WaveRecorder(worktree)
    out = io.StringIO()
    with patch("sys.stdout", out):
        _, _, result = _run_build(
            repo_root, worktree, feature, recorder,
            orchestrator_kwargs={"model": "product-check"},
        )
    assert result.status == "failed"
    assert "REFUSED CALLS" not in recorder.feedback[1]
    assert _receipt(worktree)["attempts"][0]["model_calls"]["calls"] == 0
    assert not [
        line for line in out.getvalue().splitlines()
        if line.startswith(STOPPED_BECAUSE_MARKER + " ")
    ]
