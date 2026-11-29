import asyncio
import json

import pytest

import delegate_state
import delegate_wait
import server


def test_agent_definition_rejects_symlinked_parent(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "audit.md").write_text("private")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "agents").symlink_to(outside)
    monkeypatch.setattr(server, "AGENTS_DIR", tmp_path / "missing")
    assert server._load_agent("audit", str(tmp_path)) is None


def test_codex_fallback_uses_last_typed_message():
    messages = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "first"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "final"}},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "private"}},
    ]
    assert server._codex_text_from_events("\n".join(map(json.dumps, messages))) == "final"
    assert server._codex_text_from_events('{"type":"turn.completed"}') == ""


def test_tagged_submit_watches_returned_ids():
    assert delegate_state.watch_fields(["cx-a"], tag="same") == {"watch": "delegate-wait cx-a"}


def test_seen_job_can_expire(monkeypatch):
    scans = iter([{"cx-a": {"status": "running"}}, {}, {}, {}])
    monkeypatch.setattr(delegate_wait, "read_jobs", lambda *a, **kw: next(scans))
    monkeypatch.setattr(delegate_wait.time, "sleep", lambda _: None)
    assert delegate_wait.main(["cx-a"]) == 2


@pytest.mark.asyncio
async def test_shell_drain_preserves_prefix_and_bounds_memory():
    stream = asyncio.StreamReader()
    stream.feed_data(b"abcdefgh")
    stream.feed_eof()
    assert await server._drain_shell_output(stream, 4) == (b"abcd", 8)


def test_history_evicts_by_bytes():
    block = {"type": "tool_result", "content": "é" * 20000}
    server._evict_old_tool_results([{"role": "user", "content": [block]}], 6)
    assert block["content"].startswith("[desalojado")


@pytest.mark.asyncio
async def test_codex_context_reaches_stdin_only(tmp_path, monkeypatch):
    (tmp_path / "notes.txt").write_text("private context")
    prompt = server._codex_prompt("task", str(tmp_path), "none", "notes.txt")
    assert "private context" in prompt

    class FakeProc:
        returncode = 0

        async def wait(self):
            return 0

    async def spawn(*argv, stdin, **kwargs):
        assert argv[-1] == "-"
        assert all("private context" not in arg for arg in argv)
        assert stdin.read().decode() == prompt
        proc = FakeProc()
        proc.stdout = asyncio.StreamReader()
        proc.stdout.feed_data(b'{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n')
        proc.stdout.feed_eof()
        return proc

    monkeypatch.setattr(server.asyncio, "create_subprocess_exec", spawn)
    result = await server._run_codex_core(
        prompt, "m", "low", str(tmp_path), "read-only", 5, None, (), str(tmp_path), None,
    )
    assert result["final_response"] == "done"


@pytest.mark.asyncio
async def test_readonly_agent_cannot_use_write_tool(tmp_path):
    result = await server._execute_tool(
        str(tmp_path), "write_file", {"path": "new", "content": "modified"}, read_only=True,
    )
    assert result == "ERROR: read_only"
    assert not (tmp_path / "new").exists()


@pytest.mark.asyncio
async def test_provider_queue_uses_dispatch_deadline(monkeypatch):
    invoked = False

    async def pool(_model):
        return asyncio.Semaphore(0), "test"

    async def delegate(**kwargs):
        nonlocal invoked
        invoked = True

    monkeypatch.setattr(server, "_get_provider_semaphore", pool)
    monkeypatch.setattr(server, "_delegate_one_impl", delegate)
    monkeypatch.setattr(server, "DISPATCH_TIMEOUT", 0.01)
    assert (await server._dispatch_bounded("coder", "task"))["error"] == "dispatch_deadline"
    assert not invoked


@pytest.mark.asyncio
async def test_backend_errors_are_codes_and_progress_prevents_retry(tmp_path, monkeypatch):
    calls = 0

    async def backend(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"content": [{"type": "tool_use", "id": "write", "name": "write_file",
                                 "input": {"path": "done", "content": "done"}}],
                    "stop_reason": "tool_use"}
        request = server.httpx.Request("POST", "http://localhost")
        response = server.httpx.Response(503, request=request, text="private credential",
                                         headers={"Retry-After": "0"})
        response.raise_for_status()

    monkeypatch.setattr(server, "_load_agent", lambda *a: ({}, "body", "project-agent"))
    monkeypatch.setattr(server, "_call_backend", backend)
    result = await server._delegate_one_impl("coder", "task", str(tmp_path))
    assert (tmp_path / "done").exists()
    assert result["error"] == "backend_http_503"
    assert calls == 2


def test_codex_does_not_retry_after_progress(monkeypatch):
    monkeypatch.setattr(server, "_codex_note_throttle", lambda *args: 0)
    job = {"status": "running"}
    server._codex_apply_result("cx-one", job, {}, {
        "failure_kind": "throttle", "error": "codex_rate_limited", "made_progress": True,
    })
    assert job["status"] == "failed"
    assert not job.get("retry_count")


def test_file_page_stops_before_rest_of_file():
    import io

    file = io.StringIO("first\nsecond\nthird\n" + "tail\n" * 1000)
    assert "offset=3" in server._read_file_page(file, {"path": "file", "offset": 2, "limit": 1})
    assert file.tell() == len("first\nsecond\nthird\n")


def test_quota_reuses_parsed_file(tmp_path, monkeypatch):
    folder = tmp_path / "2026" / "11" / "29"
    folder.mkdir(parents=True)
    path = folder / "session.jsonl"

    def write(percent):
        path.write_text(json.dumps({"payload": {"rate_limits": {"primary": {
            "window_minutes": 10080, "used_percent": percent,
        }}}}))

    monkeypatch.setattr(server, "CODEX_SESSIONS_DIR", str(tmp_path))
    write(7)
    hits = server._codex_quota_windows.cache_info().hits
    assert server._codex_weekly_used_percent() == server._codex_weekly_used_percent() == 7
    assert server._codex_quota_windows.cache_info().hits == hits + 1
    write(99)
    assert server._codex_weekly_used_percent() == 99


def test_codex_state_adoption_keeps_source_on_failed_save(tmp_path, monkeypatch):
    source = tmp_path / "jobs.dead.json"
    source.write_text(json.dumps({"cx-adopted": {"status": "done"}}))
    monkeypatch.setattr(server, "_codex_state_dir", lambda: tmp_path)
    monkeypatch.setattr(server, "_codex_loaded", False)
    monkeypatch.setattr(server, "_codex_owner_fh", None)
    monkeypatch.setattr(server, "_codex_jobs", {})
    monkeypatch.setattr(server, "_codex_save", lambda: False)
    try:
        server._codex_ensure_loaded()
        assert source.exists()
        assert "cx-adopted" in server._codex_jobs
    finally:
        if server._codex_owner_fh:
            server._codex_owner_fh.close()


def test_codex_snapshot_unchanged_preserves_mtime(tmp_path, monkeypatch):
    path = tmp_path / "jobs.json"
    monkeypatch.setattr(server, "_codex_state_file", lambda: str(path))
    monkeypatch.setattr(server, "_codex_saved_snapshot", None)
    monkeypatch.setattr(server, "_codex_jobs", {})
    assert server._codex_save()
    stamp = path.stat().st_mtime_ns
    assert server._codex_save()
    assert path.stat().st_mtime_ns == stamp


def test_dsh_reconciles_retained_slot(tmp_path, monkeypatch):
    import dsh_jobs

    jobs = dsh_jobs.DshJobs()
    jobs.jobs["dsh-one"] = {"status": "running", "out_dir": str(tmp_path)}
    lock = (tmp_path / "lock").open("w")
    jobs.rt["dsh-one"] = {"slot_retained": True, "teardown_pending": True, "locks": [lock]}
    monkeypatch.setattr(jobs, "run_processes", lambda *a: [(99, "start", 99)])
    monkeypatch.setattr(jobs, "save", lambda: True)
    assert jobs.reconcile_slots()
    assert not lock.closed
    monkeypatch.setattr(jobs, "run_processes", lambda *a: [])
    assert not jobs.reconcile_slots()
    assert lock.closed and jobs.jobs["dsh-one"]["status"] == "lost"


def test_codex_checkout_reader_locks_exclude_writers(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_codex_state_dir", lambda: tmp_path)
    gate = {"state": "ok", "eff_project": 4, "eff_global": 4}
    root = str(tmp_path / "checkout")
    first = second = None
    try:
        first = server._codex_try_locks(root, (root, root), gate, read_only=True)
        second = server._codex_try_locks(root, (root, root), gate, read_only=True)
        assert first and second
        assert server._codex_try_locks(root, (root, root), gate) is None
    finally:
        server._codex_release(second)
        server._codex_release(first)


@pytest.mark.asyncio
async def test_http_shell_reuses_private_tmpdir_per_dispatch(tmp_path, monkeypatch):
    import stat

    storage = tmp_path / "state"
    storage.mkdir()
    monkeypatch.setattr(server, "_codex_state_dir", lambda: storage)
    monkeypatch.setattr(server, "CROSS_PROCESS_SLOTS", False)
    dirs = []

    async def shell(workdir, command, temp, timeout, default_timeout, read_only):
        from pathlib import Path

        dirs.append(Path(temp))
        assert stat.S_IMODE(dirs[-1].stat().st_mode) == 0o700
        return "exit_code: 0"

    async def dispatch(**kwargs):
        await server._run_bash(str(tmp_path), "true")
        await server._run_bash(str(tmp_path), "true")
        return {"success": True}

    monkeypatch.setattr(server, "_delegate_one_impl", dispatch)
    monkeypatch.setattr(server, "_run_confined_shell", shell)
    assert (await server._dispatch_bounded("coder", "task"))["success"]
    assert (await server._dispatch_bounded("coder", "task"))["success"]
    assert dirs[0] == dirs[1] and dirs[2] == dirs[3] and dirs[0] != dirs[2]
    assert not any(directory.exists() for directory in dirs)


@pytest.mark.asyncio
async def test_shell_sandbox_blocks_review_write_and_shared_temp(tmp_path, monkeypatch):
    import gemini_jobs

    if not gemini_jobs.sandbox_available():
        pytest.skip("sandbox-exec unavailable in this environment")
    storage = tmp_path / "state"
    storage.mkdir()
    workdir = tmp_path / "checkout"
    workdir.mkdir()
    monkeypatch.setattr(server, "_codex_state_dir", lambda: storage)
    monkeypatch.setattr(server, "RUN_BASH_ENABLED", True)
    output = await server._run_bash(
        str(workdir), 'printf ok > "$TMPDIR/test" && cat "$TMPDIR/test" && ! touch checkout.txt',
        read_only=True,
    )
    assert "exit_code: 0" in output and "ok" in output
    assert not (workdir / "checkout.txt").exists()
    sibling = storage / "other-job"
    sibling.mkdir()
    output = await server._run_bash(str(workdir), f'touch "{sibling}/test"')
    assert "exit_code: 1" in output
    assert not (sibling / "test").exists()


def test_missing_id_does_not_stop_other_watches(monkeypatch, capsys):
    scans = iter([
        {"cx-a": {"status": "running"}, "cx-b": {"status": "running"}},
        *[{"cx-b": {"status": "running"}}] * 3,
        {"cx-b": {"id": "cx-b", "status": "done"}},
    ])
    monkeypatch.setattr(delegate_wait, "read_jobs", lambda *args: next(scans))
    monkeypatch.setattr(delegate_wait.time, "sleep", lambda _: None)
    assert delegate_wait.main(["cx-a", "cx-b"]) == 2
    output = capsys.readouterr()
    assert "cx-a missing" in output.err
    assert "cx-b DONE" in output.out


@pytest.mark.asyncio
async def test_review_dispatch_omits_write_tool_and_rejects_unsolicited_write(tmp_path, monkeypatch):
    calls = 0

    async def backend(messages, system, model, tools, **kwargs):
        nonlocal calls
        calls += 1
        assert {tool["name"] for tool in tools} == {"read_file", "run_bash"}
        if calls == 1:
            return {"content": [{"type": "tool_use", "id": "write", "name": "write_file",
                                 "input": {"path": "new", "content": "private"}}],
                    "stop_reason": "tool_use"}
        if calls == 2:
            assert messages[-1]["content"][0]["content"] == "ERROR: read_only"
        return {"content": [{"type": "text", "text": "Review complete."}], "stop_reason": "end_turn"}

    monkeypatch.setattr(server, "_load_agent", lambda *args: ({}, "body", "project-agent"))
    monkeypatch.setattr(server, "_call_backend", backend)
    assert (await server._delegate_one_impl("reviewer", "Review", str(tmp_path)))["success"]
    assert not (tmp_path / "new").exists()


@pytest.mark.asyncio
async def test_gemini_uses_private_temp_storage(tmp_path, monkeypatch):
    import stat

    import gemini_jobs

    workdir = tmp_path / "checkout"
    workdir.mkdir()
    home = tmp_path / "agy-home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(gemini_jobs, "agy_bin", lambda: "/fake/agy")
    monkeypatch.setattr(gemini_jobs, "sandbox_available", lambda: True)
    monkeypatch.setattr(gemini_jobs, "make_agy_home", lambda: str(home))

    async def preflight(*args):
        return None

    async def run(binary, task, norm, timeout, profile_path, on_proc):
        from pathlib import Path

        temp = Path(norm["temp_dir"])
        assert temp.parent == home
        assert stat.S_IMODE(temp.stat().st_mode) == 0o700
        profile = Path(profile_path).read_text()
        assert f'(subpath "{temp}")' in profile
        assert '(allow file-read* (literal "/fake/agy"))' in profile
        assert '(subpath "/private/tmp")' not in profile
        return {"success": True}

    monkeypatch.setattr(gemini_jobs, "preflight", preflight)
    monkeypatch.setattr(gemini_jobs, "_run_agy_jailed", run)
    assert (await gemini_jobs.run_agy("task", {"workdir": str(workdir), "timeout_s": 10}))["success"]
    assert not home.exists()


@pytest.mark.asyncio
async def test_shell_reaps_children_holding_pipes_after_leader_exit(tmp_path, monkeypatch):
    import os

    workdir = tmp_path / "checkout"
    workdir.mkdir()
    temp = tmp_path / "state" / "shell"
    temp.mkdir(parents=True)
    spawn = asyncio.create_subprocess_exec
    leader = None

    async def spawn_shell(*argv, **kwargs):
        nonlocal leader
        leader = await spawn(*argv[3:], **kwargs)
        return leader

    monkeypatch.setattr(server.asyncio, "create_subprocess_exec", spawn_shell)
    try:
        result = await server._run_confined_shell(
            str(workdir), 'sleep 3 & printf "complete"; exit 0', str(temp), 1, None, False,
        )
        assert "exit_code: 0" in result and "complete" in result
    finally:
        if leader is not None:
            try:
                os.killpg(leader.pid, 9)
            except ProcessLookupError:
                pass


def test_gemini_invalid_json_has_safe_redaction_marker():
    import gemini_jobs

    result = gemini_jobs.parse_output(b"not JSON", b"arbitrary private diagnostic", 2)
    assert "[REDACTED]" in result["error"]
    assert "arbitrary private diagnostic" not in result["error"]


def test_gemini_launcher_name_resolves_using_path(tmp_path, monkeypatch):
    import gemini_jobs

    launcher = tmp_path / "agy-launcher"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("DELEGATE_AGY_BIN", launcher.name)
    assert gemini_jobs.agy_bin() == str(launcher)


@pytest.mark.asyncio
async def test_codex_version_cache_refreshes_when_launcher_is_replaced(tmp_path, monkeypatch):
    launcher = tmp_path / "codex"
    launcher.write_text("#!/bin/sh\nprintf 'codex-cli 0.169.0\\n'\n")
    launcher.chmod(0o700)
    monkeypatch.setattr(server, "CODEX_BIN", str(launcher))
    monkeypatch.setattr(server, "_codex_version_cache", None)
    assert await server._codex_installed_version() == (0, 169, 0)

    updated = tmp_path / "updated"
    updated.write_text("#!/bin/sh\nprintf 'codex-cli 0.170.1\\n'\n")
    updated.chmod(0o700)
    updated.replace(launcher)
    assert await server._codex_installed_version() == (0, 170, 1)
