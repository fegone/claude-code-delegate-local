"""Antigravity (agy) worker under the Codex host profile: the workdir must stay under DELEGATE_ALLOWED_ROOT
at submit and again right before spawn (phase D pilot, 2026-12-12). Isolates the root rule from the scratch rule."""
import asyncio
import os
import shutil

import pytest

import gemini_jobs as g


@pytest.fixture
def root_env(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    monkeypatch.setattr(g, "_scratch_allowed", lambda real: True)  # isolate the root rule from the scratch rule
    return root


# ── DELEGATE_ALLOWED_ROOT ─────────────────────────────────────────────────────────────

def test_workdir_inside_root_is_accepted(root_env):
    assert g._scratch_error(os.path.realpath(root_env / "a")) is None
    assert g._scratch_error(os.path.realpath(root_env)) is None


def test_no_root_means_no_extra_rule(root_env, monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT")
    assert g._scratch_error(os.path.realpath(root_env.parent / "outside")) is None


def test_workdir_outside_root_is_refused(root_env):
    err = g._scratch_error(os.path.realpath(root_env.parent / "outside"))
    assert err["failure_kind"] == "workdir_forbidden" and "DELEGATE_ALLOWED_ROOT" in err["error"]


def test_sibling_with_same_prefix_is_refused(root_env):
    sibling = root_env.parent / "root-evil"
    sibling.mkdir()
    assert g._scratch_error(os.path.realpath(sibling))["failure_kind"] == "workdir_forbidden"


def test_unusable_root_fails_closed(root_env, monkeypatch):
    for value in ("relative/root", str(root_env.parent / "missing")):
        monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", value)
        assert g._scratch_error(os.path.realpath(root_env / "a"))["failure_kind"] == "workdir_forbidden"


def test_symlink_out_of_root_is_refused(root_env):
    (root_env / "link").symlink_to(root_env.parent / "outside")
    # the caller's string is not its own realpath, and the realpath is outside the root
    assert g._scratch_error(str(root_env / "link"))["failure_kind"] == "workdir_forbidden"
    assert g._scratch_error(os.path.realpath(root_env / "link"))["failure_kind"] == "workdir_forbidden"


def test_validate_refuses_workdir_outside_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    work = tmp_path / "work"
    root.mkdir()
    work.mkdir()
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    monkeypatch.setattr(g, "_scratch_allowed", lambda real: True)
    err, _ = g.validate("t", str(work), "medium", 10, "sonnet", True)
    assert err and err["failure_kind"] == "workdir_forbidden"
    err, norm = g.validate("t", str(root), "medium", 10, "sonnet", True)
    assert err is None and norm["workdir"] == os.path.realpath(root)


def _no_spawn(monkeypatch, tmp_path):
    """run_agy with everything but the workdir checks stubbed out; spawning fails the test."""
    home = tmp_path / "agyhome"
    home.mkdir()
    monkeypatch.setattr(g, "agy_bin", lambda: "/bin/echo")
    monkeypatch.setattr(g, "sandbox_available", lambda: True)
    monkeypatch.setattr(g, "resolve_git_dirs", lambda wd: ((), None))
    monkeypatch.setattr(g, "make_agy_home", lambda: str(home))
    monkeypatch.setattr(g, "enforce_isolation", lambda p: p)

    async def fine(*a, **k):
        return None

    async def boom(*a, **k):
        raise AssertionError("agy must not be spawned")

    monkeypatch.setattr(g, "preflight", fine)
    monkeypatch.setattr(g, "_run_agy_jailed", boom)


def test_swap_to_symlink_outside_root_is_refused_before_spawn(root_env, tmp_path, monkeypatch):
    _no_spawn(monkeypatch, tmp_path)
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    stored = os.path.realpath(root_env / "a")
    norm = {"workdir": stored, "allow_danger": True, "model": "m", "effort": "low", "timeout_s": 5}
    shutil.move(str(root_env / "a"), str(root_env / "a.bak"))
    os.symlink(root_env.parent / "outside", root_env / "a")
    res = asyncio.run(g.run_agy("t", norm))
    assert res["success"] is False and res["failure_kind"] == "workdir_forbidden"


def test_swap_to_other_directory_inside_root_is_refused(root_env, tmp_path, monkeypatch):
    _no_spawn(monkeypatch, tmp_path)
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    (root_env / "b").mkdir()
    stored = os.path.realpath(root_env / "a")
    norm = {"workdir": stored, "allow_danger": True, "model": "m", "effort": "low", "timeout_s": 5}
    shutil.move(str(root_env / "a"), str(root_env / "a.bak"))
    os.symlink(root_env / "b", root_env / "a")
    assert asyncio.run(g.run_agy("t", norm))["failure_kind"] == "workdir_forbidden"


def test_root_is_checked_again_when_the_root_changes_after_submit(root_env, tmp_path, monkeypatch):
    """The environment may change between submit and spawn: the same check runs at both points."""
    _no_spawn(monkeypatch, tmp_path)
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    stored = os.path.realpath(root_env / "a")
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root_env.parent / "outside"))
    norm = {"workdir": stored, "allow_danger": True, "model": "m", "effort": "low", "timeout_s": 5}
    assert asyncio.run(g.run_agy("t", norm))["failure_kind"] == "workdir_forbidden"
