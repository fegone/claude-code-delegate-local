import os
import tempfile

import pytest

import gemini_jobs as g


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    path = tmp_path / "scratch"
    path.mkdir()
    return path


def validate(path, **options):
    return g.validate("hello", str(path), "medium", 10, **options)


def test_both_gates_require_explicit_consent(scratch, monkeypatch):
    assert validate(scratch)[0]
    for value in (None, False, "true", 1):
        assert validate(scratch, allow_danger=value)[0]
    assert validate(scratch, allow_danger=True)[1]["workdir"] == str(scratch.resolve())
    monkeypatch.delenv(g.ALLOW_DANGER_ENV)
    assert g.ALLOW_DANGER_ENV in validate(scratch, allow_danger=True)[0]["error"]


def test_scratch_boundary(scratch, monkeypatch):
    alias = scratch.parent / "alias"
    alias.symlink_to(os.path.expanduser("~"))
    for path in (".", "/", "/etc", tempfile.gettempdir(), alias):
        assert validate(path, allow_danger=True)[0]
    monkeypatch.chdir(scratch)
    assert validate(scratch, allow_danger=True)[0]


def test_git_worktree_is_allowed(scratch):
    # Antigravity small fixes run in project worktrees (Felix 2026-11-29).
    (scratch / ".git").write_text("gitdir: /elsewhere\n")
    (scratch / ".env.example").touch()
    assert validate(scratch, allow_danger=True)[0] is None


@pytest.mark.parametrize("store", [".codex", ".ssh", ".aws", ".config", ".claude"])
def test_reject_credential_stores(tmp_path, monkeypatch, store):
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    inside = tmp_path / store / "work"
    inside.mkdir(parents=True)
    assert validate(inside, allow_danger=True)[0]["failure_kind"] == "workdir_forbidden"
    assert validate(tmp_path / store, allow_danger=True)[0]["failure_kind"] == "workdir_forbidden"


def test_reject_alias_into_home(scratch, monkeypatch):
    alias = scratch / "alias"
    alias.symlink_to(os.path.expanduser("~"))
    assert validate(alias, allow_danger=True)[0]


@pytest.mark.asyncio
async def test_no_implicit_batch_or_blocking_opt_in(scratch):
    task = {"task": "hello", "workdir": str(scratch)}
    result = await g.JOBS.submit([{**task, "allow_danger": True}, task])
    assert result["jobs"][0]["index"] == 1
    assert not g.JOBS.jobs
    result = await g.JOBS.run_blocking("hello", str(scratch), "medium", 10)
    assert "allow_danger" in result["error"]
    assert not g.JOBS.jobs


@pytest.mark.parametrize("alias", [".SSH", ".Codex", ".CONFIG/gh", ".Claude"])
def test_reject_credential_store_case_alias(tmp_path, monkeypatch, alias):
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    real = tmp_path / alias.split("/")[0].lower() / ("gh" if "/" in alias else "")
    real.mkdir(parents=True, exist_ok=True)
    if not (tmp_path / alias).exists():
        pytest.skip("case-sensitive filesystem")
    assert validate(tmp_path / alias, allow_danger=True)[0]["failure_kind"] == "workdir_forbidden"


def test_profile_denies_credential_stores_last(tmp_path):
    wd = tmp_path / "wd"
    wd.mkdir()
    profile = g.build_profile(str(wd), home=str(tmp_path))
    tail = profile.strip().splitlines()[-len([d for d in g.DENIED_DIRS if d != "Library"]):]
    for name in g.DENIED_DIRS:
        if name != "Library":
            assert any(f"/{name}" in line and line.startswith("(deny file-read* file-write*") for line in tail)
