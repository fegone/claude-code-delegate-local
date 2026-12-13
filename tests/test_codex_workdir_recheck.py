"""The Codex workdir is re-checked right before spawn (symlink swap while a job waits)."""
import asyncio
import os
import shutil

import pytest

import server


@pytest.fixture(autouse=True)
def _no_spawn(monkeypatch):
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append((args, kwargs))
        raise AssertionError("codex must not be spawned")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(server, "_codex_installed_version", lambda: _version())

    async def no_stagger():
        return None

    monkeypatch.setattr(server, "_codex_stagger", no_stagger)
    return spawned


async def _version():
    return (0, 177, 1)


def _run(workdir, sandbox="workspace-write"):
    return asyncio.run(server._run_codex_job("t", "gpt-6.2-sol", "low", workdir, sandbox, 30))


def test_swap_to_symlink_outside_root_is_refused_before_spawn(tmp_path, monkeypatch):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    (root / "a").mkdir(parents=True)
    outside.mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    err, (_, _, stored) = asyncio.run(server._validate_codex_request(
        "t", str(root / "a"), "sol", "low", "workspace-write"))
    assert err is None, err
    # Swap after submit, before the job runs.
    shutil.move(str(root / "a"), str(root / "a.bak"))
    os.symlink(outside, root / "a")
    res = _run(stored)
    assert res["success"] is False
    assert res["failure_kind"] == "workdir_forbidden"


def test_swap_to_other_directory_inside_root_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    stored = os.path.realpath(root / "a")
    shutil.move(str(root / "a"), str(root / "a.bak"))
    os.symlink(root / "b", root / "a")
    res = _run(stored)
    assert res["failure_kind"] == "workdir_forbidden"
    assert "changed" in res["error"]


def test_swap_to_home_is_refused_even_without_root(tmp_path, monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    work = tmp_path / "work"
    work.mkdir()
    stored = os.path.realpath(work)
    work.rmdir()
    os.symlink(os.path.expanduser("~"), work)
    assert _run(stored)["failure_kind"] == "workdir_forbidden"


def test_removed_workdir_is_refused(tmp_path):
    work = tmp_path / "gone"
    assert _run(str(work))["failure_kind"] == "workdir_forbidden"


def test_validation_returns_the_resolved_path_for_both_entry_points(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    err, (_, _, wd) = asyncio.run(server._validate_codex_request(
        "t", str(tmp_path / "link"), "sol", "low", "read-only"))
    # delegate_to_codex and submit_codex both spawn in this path, so a later swap is detectable.
    assert err is None, err
    assert wd == os.path.realpath(real)


def test_delegate_to_codex_refuses_a_swapped_workdir(tmp_path, monkeypatch):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    (root / "a").mkdir(parents=True)
    outside.mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    # Fresh chain: other tests in the session share the default chain's job budget.
    state = tmp_path / "chain-state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(state))
    monkeypatch.setenv("DELEGATE_CHAIN_ID", "recheck-" + tmp_path.name.replace("_", "-"))
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "8")
    real_validate = server._validate_codex_request

    async def validate_then_swap(*args, **kwargs):
        out = await real_validate(*args, **kwargs)
        shutil.move(str(root / "a"), str(root / "a.bak"))
        os.symlink(outside, root / "a")
        return out

    monkeypatch.setattr(server, "_validate_codex_request", validate_then_swap)
    res = asyncio.run(server.delegate_to_codex("t", workdir=str(root / "a"), sandbox="workspace-write"))
    assert res["success"] is False
    assert res.get("failure_kind") == "workdir_forbidden"
