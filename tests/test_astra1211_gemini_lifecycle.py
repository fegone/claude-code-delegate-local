import asyncio

import pytest

import gemini_jobs as g


@pytest.fixture
def runner(monkeypatch, tmp_path):
    gate = asyncio.Event()

    async def simulate(*args):
        await gate.wait()
        return {"success": True, "response": "ok"}

    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setenv("DELEGATE_GEMINI_MAX_CONCURRENT", "1")
    monkeypatch.setattr(g, "agy_bin", lambda: "fake")
    monkeypatch.setattr(g, "run_agy", simulate)

    def task(name):
        path = tmp_path / name
        path.mkdir(exist_ok=True)
        return {"task": "test", "workdir": str(path), "allow_danger": True}

    return gate, task


def test_checkout_exclusion(tmp_path):
    (tmp_path / ".git").touch()
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    locks, reason = g._claim_slots(g._checkout_root(tmp_path / "a"), 2)
    try:
        assert reason is None
        assert g._claim_slots(g._checkout_root(tmp_path / "b"), 2) == ([], "workspace_busy")
    finally:
        for lock in locks:
            lock.close()


@pytest.mark.asyncio
async def test_early_cancel_advances_queue(runner):
    gate, task = runner
    store = g.JOBS
    first, second = (await store.submit([task("a"), task("b")]))["jobs"]
    assert first["status"] == "running" and second["status"] == "queued"
    await store.cancel(first["id"])
    assert store.rt[first["id"]]["done"].is_set()
    assert store.jobs[second["id"]]["status"] == "running"
    gate.set()
    await asyncio.wait_for(store.rt[second["id"]]["done"].wait(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("directory,reason", [("a", "workspace_busy"), ("b", "global_cap")])
async def test_other_server_wakes_without_poll(runner, directory, reason):
    gate, task = runner
    other = g.GeminiJobs()
    try:
        first = (await other.submit([task("a")]))["jobs"][0]["id"]
        second = (await g.JOBS.submit([task(directory)]))["jobs"][0]["id"]
        assert g.JOBS.jobs[second]["queue_reason"] == reason
        gate.set()
        await asyncio.wait_for(other.rt[first]["done"].wait(), 2)
        await asyncio.wait_for(g.JOBS.rt[second]["done"].wait(), 3)
        assert g.JOBS.jobs[second]["status"] == "done"
    finally:
        if other.owner_fh:
            other.owner_fh.close()


def test_recovery_never_assumes_group_termination():
    old = g.GeminiJobs()
    assert old.ensure_loaded()
    old.jobs.update({"gm-one": {"status": "running", "pid": 123},
                     "gm-two": {"status": "queued"}})
    assert old.save()
    old.owner_fh.close()
    assert g.JOBS.ensure_loaded()
    assert g.JOBS.jobs["gm-one"]["status"] == "lost"
    assert g.JOBS.jobs["gm-two"]["status"] == "lost"
