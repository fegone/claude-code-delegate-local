from contextlib import asynccontextmanager

import pytest

import server


def test_agent_definition_must_have_one_link(tmp_path, monkeypatch):
    agents = tmp_path / ".claude" / "agents"
    agents.mkdir(parents=True)
    monkeypatch.setattr(server, "AGENTS_DIR", tmp_path / "missing")
    original = tmp_path / "definition.md"
    original.write_text("agent instructions")
    definition = agents / "coder.md"
    definition.hardlink_to(original)

    assert server._load_agent("coder", str(tmp_path)) is None
    original.unlink()
    assert server._load_agent("coder", str(tmp_path)) == ({}, "agent instructions", "project-agent")


def test_agent_definition_accepts_at_most_64_kib(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "AGENTS_DIR", tmp_path)
    definition = tmp_path / "coder.md"
    body = "é" * (32 * 1024)
    definition.write_bytes(body.encode("utf-8"))
    assert server._load_agent("coder") == ({}, body, "global")

    with definition.open("ab") as file:
        file.write(b"x")
    assert server._load_agent("coder") is None


@pytest.mark.asyncio
async def test_explicit_default_alias_is_pinned_in_every_http_tool(tmp_path, monkeypatch):
    default_model = "local-test"
    coding_model = "glm-coding-plan"
    admitted = []
    requested = {}

    async def pool(model):
        admitted.append(model)
        return None, "test"

    @asynccontextmanager
    async def admit(*_args):
        yield

    async def backend(messages, system, model, **kwargs):
        requested[messages[0]["content"]] = model
        return {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"}

    async def validate_url(_url):
        return True, ""

    monkeypatch.setattr(server, "DEFAULT_MODEL", default_model)
    monkeypatch.setattr(server, "CODING_MODEL", coding_model)
    monkeypatch.setattr(server, "_load_agent", lambda *_args: ({}, "body", "global"))
    monkeypatch.setattr(server, "_get_provider_semaphore", pool)
    monkeypatch.setattr(server, "_provider_admission", admit)
    monkeypatch.setattr(server, "_call_backend", backend)
    monkeypatch.setattr(server, "_validate_provider_url", validate_url)
    monkeypatch.setattr(server, "_log_dispatch", lambda *_args: None)

    args = {"agent_name": "coder", "workdir": str(tmp_path), "max_turns": 1}
    assert (await server.delegate_to_local_agent(**args, task="single explicit", model=default_model))["success"]
    assert (await server.delegate_to_local_agent(**args, task="single omitted"))["success"]
    assert (await server.delegate_batch([
        dict(args, task="batch explicit", model=default_model),
        dict(args, task="batch omitted"),
        dict(args, task="batch noncoding", agent_name="reviewer"),
    ]))["success"]
    assert (await server.delegate_to_provider(
        **args, task="provider", provider_url="http://localhost", api_key="", model=default_model,
    ))["success"]

    assert requested == {
        "single explicit": default_model,
        "single omitted": coding_model,
        "batch explicit": default_model,
        "batch omitted": coding_model,
        "batch noncoding": default_model,
        "provider": default_model,
    }
    assert sorted(admitted) == sorted(requested.values())
