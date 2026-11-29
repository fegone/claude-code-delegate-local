import fcntl
from pathlib import Path

import pytest

import delegate_state
import dsh_jobs
import gemini_jobs
import server


@pytest.mark.parametrize("provider", ["codex", "dsh", "gemini"])
@pytest.mark.parametrize("failure", ["contended", "unopenable"])
async def test_submit_requires_owner_lock_and_can_retry(provider, failure, tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    task = {"task": "test job", "workdir": str(workdir)}

    if provider == "codex":
        sid, base = server._codex_sid, server._codex_state_dir()
        jobs, queue, runtime = server._codex_jobs, server._codex_queue, server._codex_rt
        submit = server.submit_codex
        monkeypatch.setattr(server, "_codex_quota_gate", lambda _: (None, None, False))

        async def validate(*args, **kwargs):
            return None, ("gpt-6.2-sol", "low", str(workdir))

        monkeypatch.setattr(server, "_validate_codex_request", validate)
        monkeypatch.setattr(server, "_codex_try_locks", lambda *args, **kwargs: None)
    elif provider == "dsh":
        store = dsh_jobs.JOBS
        sid, base = store.sid, dsh_jobs.state_dir()
        jobs, queue, runtime = store.jobs, store.queue, store.rt
        submit = server.submit_dsh
        monkeypatch.setattr(dsh_jobs, "disabled", lambda: None)
        monkeypatch.setattr(store, "validate", lambda t: ({**t, "model": "test", "timeout_s": 30}, None))
        monkeypatch.setattr(store, "try_locks", lambda *args: None)
    else:
        store = gemini_jobs.JOBS
        sid, base = store.sid, gemini_jobs.state_dir()
        jobs, queue, runtime = store.jobs, store.queue, store.rt
        submit = server.submit_gemini
        monkeypatch.setattr(gemini_jobs, "agy_bin", lambda: "fake-agy")
        monkeypatch.setattr(gemini_jobs, "validate", lambda *args: (None, {
            "workdir": str(workdir), "model": "test", "effort": "low",
            "family": "gemini", "timeout_s": 30,
        }))
        monkeypatch.setattr(store, "_pump", lambda: None)

    lock = Path(base) / f"owner.{sid}.lock"
    if failure == "unopenable":
        lock.symlink_to(tmp_path / "missing")
        try:
            first = await submit([task])
        finally:
            lock.unlink()
    else:
        with lock.open("x") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            first = await submit([task])

    assert first["success"] is False
    assert first["error"] == f"{provider}_owner_lock_unavailable"
    assert not jobs and not queue and not runtime
    snapshot = Path(base) / f"jobs.{sid}.json"
    assert not snapshot.exists()

    second = await submit([task])
    jid = second["jobs"][0]["id"]
    assert list(queue) == [jid]
    assert jobs[jid]["status"] == "queued"
    assert snapshot.exists()
    assert delegate_state.owner_alive(Path(base), sid)
