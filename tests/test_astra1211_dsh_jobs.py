import asyncio
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import dsh_jobs as dsh


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("DELEGATE_DSH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DELEGATE_DSH_LAUNCHER", "stub")
    return dsh.DshJobs()


@pytest.mark.parametrize("store", [".codex", ".gemini", ".docker", ".aws", ".ssh"])
def test_protected_store_realpath(jobs, tmp_path, monkeypatch, store):
    monkeypatch.setattr(dsh, "check_model", lambda model: None)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    secret = tmp_path / "secret"
    (secret / "nested").mkdir(parents=True)
    (home / store).symlink_to(secret)
    for wd in (secret, home / store, secret / "nested"):
        plan, err = jobs.validate({"model": "x", "task": "x", "workdir": str(wd)})
        assert plan is None and err.startswith("workdir_forbidden:")


def test_recovery_checks_persisted_identities(jobs, monkeypatch):
    job = {"id": "x", "status": "running"}
    jobs.jobs["x"] = job
    jobs.rt["x"] = {"groups": {101: ("initial", False), 102: ("group", False), 99: ("own", False)},
                    "launcher_identity": (103, "launcher")}
    assert jobs.save()
    processes = json.loads(Path(jobs.state_file()).read_text())["jobs"]["x"]["processes"]
    starts = {99: "own", 101: "reused", 102: "group", 103: "launcher"}
    monkeypatch.setattr(dsh, "_process_info", lambda pid: (starts[pid], False))
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "getpgrp", lambda: 99)
    monkeypatch.setattr(os, "killpg", Mock(side_effect=PermissionError))
    monkeypatch.setattr(os, "kill", Mock())
    jobs.recover(job, processes)
    os.killpg.assert_called_once_with(102, signal.SIGKILL)
    os.kill.assert_called_once_with(103, signal.SIGKILL)
    assert job["status"] == "lost" and "unconfirmed" in job["error"]


def test_reconcile_late_launcher(jobs, tmp_path, monkeypatch):
    out = tmp_path / "run" / "out"
    out.mkdir(parents=True)
    (out / "launcher.pid").write_text("123")
    (out / "launcher.pid").chmod(0o644)
    jobs.jobs["x"] = {"id": "x", "status": "running", "out_dir": str(out)}
    jobs.rt["x"] = {"proc": SimpleNamespace(returncode=0), "slot_retained": True, "locks": [Mock()]}
    monkeypatch.setattr(dsh, "_process_info", lambda pid: ("start", False))
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(jobs, "run_processes", lambda *_: [])
    assert jobs.reconcile_slots()
    assert jobs.rt["x"]["launcher_identity"] == (123, "start")


def test_reconcile_without_launcher_checks_remaining_processes(jobs, monkeypatch, tmp_path):
    lock = Mock()
    jobs.jobs["x"] = {"id": "x", "status": "running", "out_dir": str(tmp_path / "out")}
    jobs.rt["x"] = {"proc": SimpleNamespace(returncode=0), "slot_retained": True, "locks": [lock]}
    monkeypatch.setattr(jobs, "run_processes", Mock(side_effect=[OSError(), [(11, "start", 11)], []]))
    assert jobs.reconcile_slots()
    assert jobs.reconcile_slots()
    lock.close.assert_not_called()
    assert not jobs.reconcile_slots()
    lock.close.assert_called_once()
    assert jobs.jobs["x"]["status"] == "lost"


async def test_cancel_during_stagger(jobs, tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def stagger():
        entered.set()
        await release.wait()

    monkeypatch.setattr(jobs, "stagger", stagger)
    monkeypatch.setattr(jobs, "ensure_loaded", lambda: True)
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    jobs.jobs["x"] = {"id": "x", "root": str(tmp_path), "workdir": str(tmp_path),
                      "timeout_s": 10, "model": "x"}
    jobs.rt["x"] = {"task": "test"}
    jobs.start("x", [Mock()])
    await entered.wait()
    cancel = asyncio.create_task(jobs.cancel("x"))
    await asyncio.sleep(0)
    release.set()
    assert (await cancel)["status"] == "cancelled"
    spawn.assert_not_awaited()


@pytest.mark.parametrize("case", ["private", "public", "symlink", "hardlink", "fifo", "oversize", "schema", "out_link"])
def test_artifact_validation(jobs, tmp_path, case):
    run = tmp_path / "run"
    out = run / "out"
    out.mkdir(parents=True)
    result = out / "result.json"
    result.write_text(json.dumps({"status": "ok", "summary": "sensitive", "rc": False if case == "schema" else 0}))
    result.chmod(0o644 if case == "public" else 0o600)
    if case == "symlink":
        result.symlink_to(result.rename(run / "other"))
    elif case == "out_link":
        out.symlink_to(out.rename(run / "other"))
    elif case == "hardlink":
        os.link(result, run / "other")
    elif case == "fifo":
        result.unlink()
        os.mkfifo(result, 0o600)
    elif case == "oversize":
        with result.open("ab") as fh:
            fh.write(b" " * dsh.MAX_RESULT_BYTES)
    job = {}
    jobs.read_result(job, run, rc=0)
    if case == "private":
        assert job["status"] == "done" and job["final_response"] == "sensitive"
    else:
        assert job["status"] == "failed" and "final_response" not in job


def test_prune_only_expired_unpinned_runs(jobs, monkeypatch):
    monkeypatch.setattr(dsh, "JOBS_KEEP", 1)
    paths = []
    for i in range(4):
        jid = f"dsh-{i:012x}"
        run = dsh.state_dir() / "runs" / jid
        (run / "out").mkdir(parents=True)
        paths.append(run)
        jobs.jobs[jid] = {"id": jid, "status": "done", "finished_at": i}
        if i == 0:
            jobs.rt[jid] = {"locks": [Mock()]}
        elif i == 1:
            (run / ".keep").touch()
    assert jobs.save()
    assert [run.exists() for run in paths] == [True, True, False, True]
