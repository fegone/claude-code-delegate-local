"""Delegation policy across the provider entry points and server processes."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import delegate_policy
import server


@pytest.mark.parametrize(("role", "depth"), [("worker", "0"), ("host", "1"), ("host", "invalid")])
def test_recursive_or_malformed_environment_fails_closed(monkeypatch, role, depth):
    monkeypatch.setenv("DELEGATE_ROLE", role)
    monkeypatch.setenv("DELEGATE_DEPTH", depth)
    monkeypatch.setenv("DELEGATE_MAX_DEPTH", "1")
    monkeypatch.setenv("DELEGATE_ALLOW_NESTED", "0")
    with pytest.raises(ValueError):
        delegate_policy.check_submission()


@pytest.mark.parametrize("entrypoint", [
    "submit_claude", "submit_codex", "submit_gemini", "submit_dsh",
    "delegate_to_codex", "delegate_to_gemini", "delegate_to_local_agent",
    "delegate_to_provider", "delegate_batch",
])
async def test_provider_submission_from_worker_is_rejected(entrypoint, tmp_path, monkeypatch):
    def unexpected_dispatch(*args, **kwargs):
        pytest.fail("A worker reached subprocess or HTTP dispatch")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_dispatch)
    monkeypatch.setattr(server, "_get_http_client", unexpected_dispatch)
    monkeypatch.setenv("DELEGATE_ROLE", "worker")
    monkeypatch.setenv("DELEGATE_DEPTH", "1")
    monkeypatch.setenv("DELEGATE_MAX_DEPTH", "1")
    monkeypatch.setenv("DELEGATE_ALLOW_NESTED", "0")
    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(tmp_path / "chains"))
    task = {"task": "Synthetic delegation request", "workdir": str(tmp_path)}
    if entrypoint in {"delegate_to_local_agent", "delegate_to_provider", "delegate_batch"}:
        task["agent_name"] = "synthetic-agent"
    if entrypoint == "delegate_to_provider":
        monkeypatch.setattr(server, "_PROVIDER_ALLOWED_HOSTS", {"127.0.0.1"})
        task.update(provider_url="http://127.0.0.1:1", api_key="synthetic", model="synthetic")
    if entrypoint == "submit_dsh":
        task["model"] = "synthetic"

    call = getattr(server, entrypoint)
    takes_batch = entrypoint.startswith("submit_") or entrypoint == "delegate_batch"
    response = await call([task]) if takes_batch else await call(**task)
    assert response.get("success") is False, response
    assert "depth" in json.dumps(response).lower(), response
    assert not (tmp_path / "chains").exists()


@pytest.fixture
def host_chain(monkeypatch, tmp_path):
    chain_id = "4b9d1779c9984db29dfa6a0e60e27a63"
    monkeypatch.setenv("DELEGATE_ROLE", "host")
    monkeypatch.setenv("DELEGATE_DEPTH", "0")
    monkeypatch.setenv("DELEGATE_MAX_DEPTH", "1")
    monkeypatch.setenv("DELEGATE_ALLOW_NESTED", "0")
    monkeypatch.setenv("DELEGATE_CHAIN_ID", chain_id)
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "3")
    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(tmp_path / "chains"))
    monkeypatch.delenv("DELEGATE_PARENT_JOB_ID", raising=False)
    return chain_id


def test_child_receives_worker_markers_on_explicit_environment(host_chain, monkeypatch):
    monkeypatch.setenv("UNRELATED_SYNTHETIC_SECRET", "not-for-the-worker")
    original = {"PATH": "/usr/bin:/bin"}
    job_id = "cx-0123456789ab"
    child = delegate_policy.child_env(original, job_id=job_id, chain_id=host_chain)
    assert child["PATH"] == original["PATH"]
    assert child["DELEGATE_ROLE"] == "worker"
    assert child["DELEGATE_DEPTH"] == "1"
    assert child["DELEGATE_PARENT_JOB_ID"] == job_id
    assert child["DELEGATE_CHAIN_ID"] == host_chain
    assert "UNRELATED_SYNTHETIC_SECRET" not in child
    assert original == {"PATH": "/usr/bin:/bin"}


def _reserve_in_fresh_server(state_env, count):
    script = """
import json
import sys
import delegate_policy

try:
    chain = delegate_policy.reserve_jobs(int(sys.argv[1]))
except ValueError as exc:
    print(json.dumps({"error": str(exc)}))
else:
    print(json.dumps({"chain": chain}))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-S", "-c", script, str(count)],
        cwd=Path(delegate_policy.__file__).resolve().parent,
        env=state_env, capture_output=True, text=True, check=True, timeout=5,
    )
    return json.loads(result.stdout)


def test_implicit_chain_shares_budget_across_server_calls(host_chain, monkeypatch):
    monkeypatch.delenv("DELEGATE_CHAIN_ID")
    chain = delegate_policy.reserve_jobs(2)
    assert delegate_policy.child_env({})["DELEGATE_CHAIN_ID"] == chain
    with delegate_policy.chain_scope(host_chain):
        assert delegate_policy.current_chain_id() == host_chain
    assert delegate_policy.reserve_jobs(1) == chain
    with pytest.raises(ValueError, match="(?i)budget"):
        delegate_policy.reserve_jobs(1)


def test_chain_budget_is_atomic_and_persists_across_servers(host_chain, monkeypatch):
    env = {key: os.environ[key] for key in (
        "HOME", "DELEGATE_TEST_ISOLATION", "DELEGATE_TEST_ISOLATION_ROOT",
        "DELEGATE_ROLE", "DELEGATE_DEPTH", "DELEGATE_MAX_DEPTH", "DELEGATE_CHAIN_ID",
        "DELEGATE_CHAIN_BUDGET", "DELEGATE_CHAIN_STATE_DIR",
    )}
    assert delegate_policy.reserve_jobs(2) == host_chain
    with pytest.raises(ValueError, match="(?i)budget"):
        delegate_policy.reserve_jobs(2)
    assert _reserve_in_fresh_server(env, 1) == {"chain": host_chain}
    assert "budget" in _reserve_in_fresh_server(env, 1)["error"].lower()
    with pytest.raises(ValueError, match="(?i)budget"):
        delegate_policy.reserve_jobs(1)

    other_chain = "cd87b85824cc498bad1841406fed8d75"
    monkeypatch.setenv("DELEGATE_CHAIN_ID", other_chain)
    assert delegate_policy.reserve_jobs(3) == other_chain
