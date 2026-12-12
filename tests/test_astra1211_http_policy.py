import asyncio
import os
from types import SimpleNamespace

import pytest

import server


@pytest.mark.parametrize("name", [".ssh", ".gnupg", ".aws", ".config", ".claude", ".codex", "Library"])
def test_http_policy_rejects_home_stores_and_aliases(tmp_path, monkeypatch, name):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    store = home / name
    nested = store / "nested"
    nested.mkdir(parents=True)
    alias = tmp_path / "checkout-alias"
    alias.symlink_to(store, target_is_directory=True)
    sibling = home / f"{name}-project"
    sibling.mkdir()

    for workdir in (store, nested, alias, alias / "nested"):
        with pytest.raises(ValueError, match="workdir forbidden"):
            server._HTTPFilePolicy(str(workdir))
    server._HTTPFilePolicy(str(sibling))


def test_http_policy_rejects_canonical_target_of_symlinked_store(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    checkout = tmp_path / "checkout"
    secrets = checkout / "private"
    secrets.mkdir(parents=True)
    (home / ".codex").symlink_to(secrets, target_is_directory=True)

    with pytest.raises(ValueError, match="workdir forbidden"):
        server._HTTPFilePolicy(str(secrets))
    policy = server._HTTPFilePolicy(str(checkout))
    with pytest.raises(ValueError, match="protected path"):
        policy.target("private/secret", write=False)


async def test_http_dispatch_rejects_sensitive_workdir_before_loading_agent(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "Library" / "nested"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(server, "GATEWAY", server.GATEWAY_LITELLM)

    def unexpected_agent_load(*args):
        pytest.fail("agent lookup must not use a credential store")

    monkeypatch.setattr(server, "_load_agent", unexpected_agent_load)
    result = await server._delegate_one_impl("agent", "task", str(project))
    assert result["success"] is False
    assert result["failure_kind"] == "workdir_forbidden"


async def test_codex_version_probe_uses_minimal_environment(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.touch()
    monkeypatch.setattr(server.shutil, "which", lambda _: str(binary))
    monkeypatch.setattr(server, "_codex_version_cache", None)
    monkeypatch.setattr(server, "_ENV_PASSTHROUGH", ("DELEGATE_BIFROST_VK_CODE",))
    monkeypatch.setenv("DELEGATE_BIFROST_VK_CODE", "fixture-credential")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    async def spawn(*argv, env, **kwargs):
        assert argv == (str(binary), "--version")
        assert env == {"LC_ALL": "C", "PATH": os.environ.get("PATH", os.defpath)}
        stdout = asyncio.StreamReader()
        stdout.feed_data(b"codex-cli 0.177.0\n")
        stdout.feed_eof()
        return SimpleNamespace(stdout=stdout)

    async def collect(proc, read_output, *, timeout):
        return (await read_output,)

    monkeypatch.setattr(server._gemini_jobs, "start_managed_process", spawn)
    monkeypatch.setattr(server._gemini_jobs, "collect_process_output", collect)
    assert await server._codex_installed_version() == (0, 177, 0)
