"""Exercise Claude job plumbing with a local synthetic terminal executable."""
import asyncio
import fcntl
import json
import re
import sys
from itertools import takewhile
from pathlib import Path

import pytest

import claude_jobs
import delegate_wait
import server


FAKE_CLAUDE = '''
import fcntl
import json
import os
import sys
import time
from pathlib import Path

root = Path(__file__).parent
prompt = sys.stdin.read()
with (root / "invocations.jsonl").open("a") as log:
    print(json.dumps({"argv": sys.argv[1:], "prompt": prompt, "env": sorted(os.environ),
                      "role": os.getenv("DELEGATE_ROLE"), "depth": os.getenv("DELEGATE_DEPTH"),
                      "parent": os.getenv("DELEGATE_PARENT_JOB_ID"), "cwd": os.getcwd()}), file=log)

if prompt == "partial exit":
    print('{"type":"result","result":"partial')
    sys.exit(7)
if prompt == "bad json":
    print('{"type":"result"')
    sys.exit(0)
if prompt == "large json":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "x" * (8 * 1024 * 1024)}))
    sys.exit(0)
if prompt == "auth error":
    print("Not logged in. Please run /login", file=sys.stderr)
    sys.exit(1)
if prompt == "hold group":
    if os.fork() == 0:
        with (root / "descendant.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (root / "descendant-ready").touch()
            time.sleep(15)
        os._exit(0)
    time.sleep(15)

print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "SYNTHETIC-CLAUDE-OK", "num_turns": 1,
                  "session_id": "synthetic-session", "total_cost_usd": 0,
                  "usage": {"input_tokens": 9, "output_tokens": 5}}))
'''


@pytest.fixture
async def fake_claude(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
    exe.chmod(0o700)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("DELEGATE_CLAUDE_BIN", str(exe))
    monkeypatch.setenv("DELEGATE_CLAUDE_STATE_DIR", str(tmp_path / "claude-state"))
    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(tmp_path / "chains"))
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(project))
    monkeypatch.setenv("DELEGATE_CLAUDE_AUTH", "subscription")
    monkeypatch.setenv("DELEGATE_CLAUDE_MAX_TIMEOUT_S", "180")
    monkeypatch.setenv("DELEGATE_CLAUDE_MAX_TURNS", "3")
    monkeypatch.setenv("DELEGATE_CLAUDE_MAX_QUEUE", "4")
    monkeypatch.setenv("DELEGATE_ROLE", "host")
    monkeypatch.setenv("DELEGATE_DEPTH", "0")
    monkeypatch.setenv("DELEGATE_MAX_DEPTH", "1")
    monkeypatch.setenv("DELEGATE_ALLOW_NESTED", "0")
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "4")
    monkeypatch.delenv("DELEGATE_CHAIN_ID", raising=False)
    monkeypatch.delenv("DELEGATE_PARENT_JOB_ID", raising=False)
    jobs = claude_jobs.ClaudeJobs()
    monkeypatch.setattr(claude_jobs, "JOBS", jobs)
    yield project, bin_dir
    await jobs.shutdown()


async def _submit(project, task, **options):
    submitted = await claude_jobs.submit_claude([{"workdir": str(project), "task": task, **options}])
    assert submitted["success"], submitted
    job, = submitted["jobs"]
    assert re.fullmatch(r"cl-[a-f0-9]{12}", job["id"])
    return job["id"]


async def _finished(job_id):
    waited = await server.wait_jobs([job_id], timeout_s=5)
    assert not waited["timed_out"], waited
    assert waited["pending"] == []
    job, = (await claude_jobs.poll_claude([job_id], full=True))["jobs"]
    assert (job["id"], job["status"]) == (job_id, waited["completed"][0]["status"])
    return job


async def test_success_stdin_and_subscription_environment(fake_claude, monkeypatch):
    project, bin_dir = fake_claude
    secrets = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY",
               "GOOGLE_API_KEY", "DELEGATE_BIFROST_VK_LOCAL", "DELEGATE_BIFROST_VK_CODE",
               "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_HOME", "UNRELATED_SYNTHETIC_SETTING")
    for key in secrets:
        monkeypatch.setenv(key, "synthetic-sentinel")
    prompt = "Analyze synthetic text. Literal shell characters: $(echo hi) ; ' < >"
    job_id = await _submit(project, prompt, model="sonnet-5-5", effort="low", max_turns=1)
    job = await _finished(job_id)
    assert job["status"] == "done"
    assert job["final_response"] == "SYNTHETIC-CLAUDE-OK"
    assert job["num_turns"] == 1
    assert job["usage"] == {"input_tokens": 9, "output_tokens": 5}

    record = json.loads((bin_dir / "invocations.jsonl").read_text())
    argv = record["argv"]
    assert record["prompt"] == prompt
    assert Path(record["cwd"]) == project.resolve()
    assert not any(prompt in arg for arg in argv)
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert argv[argv.index("--effort") + 1] == "low"
    assert argv[argv.index("--permission-mode") + 1] == "plan"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--tools") + 1] == "Read"
    assert argv[argv.index("--disallowedTools") + 1] == "mcp__*"
    assert argv[argv.index("--max-turns") + 1] == "1"
    assert "--strict-mcp-config" in argv
    assert "--no-session-persistence" in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    for rule in ("Read(**/.env)", "Read(**/.env.*)", "Read(**/*.pem)", "Read(**/id_rsa*)", "Read(~/.ssh/**)"):
        assert rule in argv[argv.index("--disallowedTools") + 1:]
    assert not set(secrets).intersection(record["env"])
    assert {"HOME", "PATH", "DELEGATE_CHAIN_ID"} <= set(record["env"])
    assert (record["role"], record["depth"], record["parent"]) == ("worker", "1", job_id)


@pytest.mark.parametrize(("alias", "model"), [
    ("opus", "claude-opus-5-5"),
    ("sonnet", "claude-sonnet-5-5"),
    ("haiku", "claude-haiku-5-5"),
    ("fable", "claude-fable-5-2"),
])
async def test_model_aliases_and_explicit_workspace_write(fake_claude, alias, model):
    project, bin_dir = fake_claude
    job_id = await _submit(project, "synthetic workspace-write task", model=alias,
                           effort="medium", sandbox="workspace-write")
    assert (await _finished(job_id))["status"] == "done"
    argv = json.loads((bin_dir / "invocations.jsonl").read_text())["argv"]
    assert argv[argv.index("--model") + 1] == model
    assert argv[argv.index("--effort") + 1] == "medium"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--tools") + 1] == "Read,Edit,Write"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Edit,Write"


@pytest.mark.parametrize("nested", ["0", "1"])
@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
async def test_claude_denies_edits_to_delegation_config(fake_claude, monkeypatch, nested, sandbox):
    project, bin_dir = fake_claude
    monkeypatch.setenv("DELEGATE_ALLOW_NESTED", nested)
    job_id = await _submit(project, "synthetic permission check", sandbox=sandbox)
    assert (await _finished(job_id))["status"] == "done"

    argv = json.loads((bin_dir / "invocations.jsonl").read_text())["argv"]
    start = argv.index("--disallowedTools") + 1
    rules = set(takewhile(lambda arg: not arg.startswith("--"), argv[start:]))
    assert ("mcp__*" in rules) == (nested == "0")
    for tool in ("Edit", "Write"):
        for path in (".codex/**", ".mcp.json", "AGENTS.md", ".claude/**", ".gemini/**"):
            assert {f"{tool}(./{path})", f"{tool}(**/{path})"} & rules, (tool, path)


@pytest.mark.parametrize("allowed_root", [None, ""], ids=["unset", "empty"])
async def test_workspace_write_requires_an_allowed_root(fake_claude, monkeypatch, allowed_root):
    project, bin_dir = fake_claude
    if allowed_root is None:
        monkeypatch.delenv("DELEGATE_ALLOWED_ROOT")
    else:
        monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", allowed_root)

    result = await claude_jobs.submit_claude([
        {"task": "synthetic write task", "workdir": str(project), "sandbox": "workspace-write"},
    ])
    assert result["success"] is False
    assert "DELEGATE_ALLOWED_ROOT" in result["error"]
    assert not claude_jobs.JOBS.jobs
    assert not (bin_dir / "invocations.jsonl").exists()


async def test_read_only_allows_an_unset_root(fake_claude, monkeypatch):
    project, _ = fake_claude
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT")
    job_id = await _submit(project, "synthetic read task", sandbox="read-only")
    assert (await _finished(job_id))["status"] == "done"


@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
async def test_configured_root_rejects_sibling_and_symlink_escape(fake_claude, sandbox):
    project, bin_dir = fake_claude
    sibling = project.with_name(f"{project.name}-other")
    sibling.mkdir()
    symlink = project / "outside-project"
    symlink.symlink_to(sibling, target_is_directory=True)

    for workdir in (sibling, symlink):
        result = await claude_jobs.submit_claude([
            {"task": "synthetic task", "workdir": str(workdir), "sandbox": sandbox},
        ])
        assert result["success"] is False
        assert "DELEGATE_ALLOWED_ROOT" in result["error"]
    assert not claude_jobs.JOBS.jobs
    assert not (bin_dir / "invocations.jsonl").exists()


@pytest.mark.parametrize(("prompt", "status", "failure_kind"), [
    ("partial exit", "failed", "infra"),
    ("bad json", "failed", "invalid_output"),
    ("large json", "failed", "invalid_output"),
])
async def test_cli_failure_is_explicit(fake_claude, prompt, status, failure_kind):
    project, _ = fake_claude
    job = await _finished(await _submit(project, prompt))
    assert job["status"] == status
    assert job["failure_kind"] == failure_kind
    assert job["error"]


async def test_auth_failure_closes_admission(fake_claude):
    project, bin_dir = fake_claude
    job = await _finished(await _submit(project, "auth error"))
    assert job["status"] == "auth_failed"
    assert job["failure_kind"] == "auth"
    rejected = await claude_jobs.submit_claude([{"task": "try again", "workdir": str(project)}])
    assert rejected["success"] is False
    assert "auth" in rejected["error"].lower()
    assert len((bin_dir / "invocations.jsonl").read_text().splitlines()) == 1


async def test_budget_rejected_before_batch_launch(fake_claude, monkeypatch):
    project, bin_dir = fake_claude
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "1")
    rejected = await claude_jobs.submit_claude([
        {"task": "first", "workdir": str(project)},
        {"task": "second", "workdir": str(project)},
    ])
    assert rejected["success"] is False
    assert "budget" in rejected["error"].lower()
    assert not (bin_dir / "invocations.jsonl").exists()
    assert (await _finished(await _submit(project, "replacement")))["status"] == "done"


async def test_claude_and_http_spend_the_same_chain_budget(fake_claude, monkeypatch):
    project, bin_dir = fake_claude
    monkeypatch.setenv("DELEGATE_CHAIN_ID", "synthetic-shared-budget")
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "2")

    async def fake_http_dispatch(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(server, "_dispatch_with_admission", fake_http_dispatch)
    assert (await _finished(await _submit(project, "synthetic CLI task")))["status"] == "done"
    http = await server.delegate_to_local_agent("synthetic-agent", "synthetic HTTP task", str(project))
    assert http["success"] is True

    rejected = await claude_jobs.submit_claude([{"task": "over budget", "workdir": str(project)}])
    assert rejected["success"] is False
    assert "budget" in rejected["error"].lower()
    assert len((bin_dir / "invocations.jsonl").read_text().splitlines()) == 1


async def test_sensitive_workdir_rejected_before_launch(fake_claude, monkeypatch, tmp_path):
    project, bin_dir = fake_claude
    home = tmp_path / "home"
    sensitive = home / ".codex"
    sensitive.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(sensitive))
    result = await claude_jobs.submit_claude([{"task": "invalid", "workdir": str(sensitive)}])
    assert result["success"] is False
    assert not (bin_dir / "invocations.jsonl").exists()

    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(project))
    symlink = project / "config-link"
    symlink.symlink_to(sensitive, target_is_directory=True)
    result = await claude_jobs.submit_claude([
        {"task": "valid", "workdir": str(project)},
        {"task": "invalid", "workdir": str(symlink)},
    ])
    assert result["success"] is False
    assert not claude_jobs.JOBS.jobs
    assert not (bin_dir / "invocations.jsonl").exists()


async def test_wait_timeout_leaves_job_running_and_cancel_stops_descendant(fake_claude, tmp_path):
    project, bin_dir = fake_claude
    job_id = await _submit(project, "hold group", sandbox="workspace-write", timeout_s=10)
    async with asyncio.timeout(4):
        while not (bin_dir / "descendant-ready").exists():
            await asyncio.sleep(0.01)

    codex_id = "cx-0123456789ab"
    _write_snapshot(tmp_path / "codex", codex_id, "done")
    unknown = "cl-000000000000"
    ids = [job_id, unknown, codex_id, codex_id]
    first = await server.wait_jobs(ids, timeout_s=0)
    assert first["timed_out"] is False
    assert first["completed"] == [{"id": codex_id, "status": "done"}]
    assert set(first["pending"]) == {job_id, unknown}

    waited = await server.wait_jobs(ids, timeout_s=0, wait_all=True)
    assert waited["timed_out"] is True
    assert waited["completed"] == first["completed"]
    assert set(waited["pending"]) == {job_id, unknown}
    assert waited["unknown"] == []
    before, = (await claude_jobs.poll_claude([job_id]))["jobs"]
    assert before["status"] == "running"

    with (bin_dir / "descendant.lock").open("r+") as lock:
        with pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (await claude_jobs.cancel_claude(job_id))["status"] == "cancelled"
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    assert (await claude_jobs.cancel_claude(job_id))["status"] == "cancelled"
    replacement = await _finished(await _submit(project, "replacement job"))
    assert replacement["status"] == "done"


def _write_snapshot(state, job_id, status):
    state.mkdir(mode=0o700, exist_ok=True)
    path = state / "jobs.synthetic-dead-owner.json"
    snapshot = {"v": 1, "server": {"pid": 0}, "jobs": {job_id: {"id": job_id, "status": status}}}
    path.write_text(json.dumps(snapshot))
    path.chmod(0o600)


async def test_dead_owner_snapshot_is_terminal(fake_claude, tmp_path):
    job_id = "cl-0123456789ab"
    _write_snapshot(tmp_path / "claude-state", job_id, "running")
    assert (await _finished(job_id))["status"] in {"lost", "killed_on_restart"}


async def test_wait_reports_unknown_after_grace_and_rejects_excessive_timeout(fake_claude, monkeypatch):
    monkeypatch.setattr(delegate_wait, "UNKNOWN_GRACE_S", 0)
    monkeypatch.setattr(delegate_wait, "MISSING_SCANS", 1)
    unknown = "cl-000000000000"
    waited = await server.wait_jobs([unknown], timeout_s=1)
    assert waited == {"completed": [], "pending": [], "unknown": [unknown], "timed_out": False}
    assert (await server.wait_jobs([unknown], timeout_s=601))["success"] is False
