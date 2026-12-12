"""D-5 and D-17. Simulate HTTP turns without contacting a provider."""
import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


@pytest.fixture
def execute(monkeypatch):
    monkeypatch.setattr(server, "GATEWAY", server.GATEWAY_LITELLM)
    monkeypatch.setattr(server, "_load_agent", lambda *a, **kw: ({}, "body", "global"))
    mock = AsyncMock(return_value="written")
    monkeypatch.setattr(server, "_execute_tool", mock)
    return mock


def test_complete_tool_turn_with_stop_finish_runs_the_tool(monkeypatch, tmp_path, execute):
    """oMLX ends a whole tool-call turn with finish_reason "stop" (Security L2)."""
    turns = iter(["stop", None])

    class Stream:
        def __init__(self, finish):
            self.finish = finish

        async def aiter_lines(self):
            if self.finish is None:
                yield "data: " + json.dumps({"choices": [{"delta": {"content": "done"}}]})
                yield ""
                yield "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
                yield ""
                return
            call = {"index": 0, "id": "w", "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": "x", "content": "data"})}}
            yield "data: " + json.dumps({"choices": [{"delta": {"tool_calls": [call]}}]})
            yield ""
            yield "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": self.finish}]})
            yield ""

    async def backend(*args, **kwargs):
        raw = await server._consume_openai_stream(Stream(next(turns)))
        return server._openai_to_anthropic_response(raw)

    monkeypatch.setattr(server, "_call_backend", backend)
    asyncio.run(server._delegate_one_impl("coder", "task", str(tmp_path), 3, "m"))
    execute.assert_called_once()


@pytest.mark.parametrize("finish", [
    None, "length", "max_tokens", "content_filter", "filtered", "unexpected", "tool_use",
])
def test_partial_stream_never_executes_pending_tools(monkeypatch, tmp_path, execute, finish):
    class Stream:
        async def aiter_lines(self):
            call = {"index": 0, "id": "w", "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": "x", "content": "data"})}}
            yield "data: " + json.dumps({"choices": [{"delta": {"tool_calls": [call]}}]})
            yield ""
            if finish is not None:
                yield "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": finish}]})
                yield ""

    async def backend(*args, **kwargs):
        raw = await server._consume_openai_stream(Stream())
        return server._openai_to_anthropic_response(raw)

    monkeypatch.setattr(server, "_call_backend", backend)
    result = asyncio.run(server._delegate_one_impl("coder", "task", str(tmp_path), 3, "m"))
    execute.assert_not_called()
    assert result["turns"] == 1 and result["incomplete"] and not result["success"]
    assert "pending tools skipped" in result["error"]


def test_empty_last_turn_fails_in_compact_batch(monkeypatch, tmp_path, execute):
    backend = AsyncMock(side_effect=[
        {"stop_reason": "tool_use", "content": [
            {"type": "text", "text": "I will write it"},
            {"type": "tool_use", "id": "w", "name": "write_file",
             "input": {"path": "x", "content": "data"}},
        ]},
        {"stop_reason": "end_turn", "content": [{"type": "text", "text": "  "}]},
    ])
    monkeypatch.setattr(server, "_call_backend", backend)
    monkeypatch.setattr(server, "_dispatch_bounded", server._delegate_one_impl)
    batch = asyncio.run(server.delegate_batch(tasks=[{
        "agent_name": "coder", "task": "task", "workdir": str(tmp_path),
        "max_turns": 3, "model": "m",
    }]))
    execute.assert_awaited_once()
    result = batch["results"][0]
    assert not batch["success"] and not result["success"] and result["incomplete"]
    assert result["terminal_text"] is False
    assert result["error"] == "empty terminal response"
    assert result["final_response"] == "I will write it"
