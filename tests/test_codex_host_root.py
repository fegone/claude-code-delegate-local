"""Codex workdir and sandbox confinement under the host profile (DELEGATE_ALLOWED_ROOT)."""
import asyncio

import pytest

import server


@pytest.fixture(autouse=True)
def _codex_version(monkeypatch):
    async def new():
        return (0, 177, 1)
    monkeypatch.setattr(server, "_codex_installed_version", new)


def _validate(workdir, sandbox="read-only"):
    return asyncio.run(server._validate_codex_request("hi", str(workdir), "sol", "low", sandbox))[0]


def test_workdir_inside_root_is_accepted(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    assert _validate(root) is None
    assert _validate(root / "sub") is None


def test_workdir_outside_root_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    err = _validate(other)
    assert err and err["failure_kind"] == "workdir_forbidden"
    assert "DELEGATE_ALLOWED_ROOT" in err["error"]


def test_symlink_pointing_outside_root_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "link").symlink_to(other)
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    assert _validate(root / "link")["failure_kind"] == "workdir_forbidden"


def test_sibling_with_same_prefix_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "root"
    sibling = tmp_path / "root-evil"
    root.mkdir()
    sibling.mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    assert _validate(sibling)["failure_kind"] == "workdir_forbidden"


def test_relative_or_missing_root_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", "relative/root")
    assert _validate(tmp_path)["failure_kind"] == "workdir_forbidden"
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(tmp_path / "missing"))
    assert _validate(tmp_path)["failure_kind"] == "workdir_forbidden"


def test_danger_full_access_refused_with_root_even_if_opted_in(tmp_path, monkeypatch):
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(tmp_path))
    monkeypatch.setattr(server, "CODEX_ALLOW_DANGER", True)
    err = _validate(tmp_path, "danger-full-access")
    assert err and err["failure_kind"] == "sandbox_forbidden"


def test_without_root_behaviour_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    monkeypatch.setattr(server, "CODEX_ALLOW_DANGER", False)
    assert _validate(tmp_path) is None
    assert "danger-full-access" in _validate(tmp_path, "danger-full-access")["error"]
    monkeypatch.setattr(server, "CODEX_ALLOW_DANGER", True)
    assert _validate(tmp_path, "danger-full-access") is None
