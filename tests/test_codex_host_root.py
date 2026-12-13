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
    work = tmp_path / "work"  # pytest's tmp_path itself overlaps the session's job-state dir
    work.mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(work))
    monkeypatch.setattr(server, "CODEX_ALLOW_DANGER", True)
    err = _validate(work, "danger-full-access")
    assert err and err["failure_kind"] == "sandbox_forbidden"


def test_without_root_behaviour_is_unchanged(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    monkeypatch.setattr(server, "CODEX_ALLOW_DANGER", False)
    assert _validate(work) is None
    assert "danger-full-access" in _validate(work, "danger-full-access")["error"]
    monkeypatch.setattr(server, "CODEX_ALLOW_DANGER", True)
    assert _validate(work, "danger-full-access") is None


def test_worker_command_disables_connectors_and_user_config(monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOW_NESTED", raising=False)
    cmd = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s")
    assert "--ignore-user-config" in cmd
    for feature in ("apps", "plugins", "hooks"):
        assert cmd[cmd.index(feature) - 1] == "--disable"
    assert 'forced_login_method="chatgpt"' in cmd


def test_host_command_uses_confined_permission_profile(monkeypatch):
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", "/tmp/root")
    monkeypatch.delenv("DELEGATE_ALLOW_NESTED", raising=False)
    ro = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s")
    assert "-s" not in ro
    assert 'default_permissions="delegate-host"' in ro
    assert 'permissions.delegate-host.filesystem={":minimal"="read", ":project_roots"={"."="read"}}' in ro
    rw = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "workspace-write", "/tmp/o", "-", "low", "/tmp/s")
    assert '{"."="write"}' in " ".join(rw)


def test_without_root_the_stock_sandbox_flag_is_kept(monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    cmd = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s")
    assert cmd[cmd.index("-s") + 1] == "read-only"
    assert not any("default_permissions" in c for c in cmd)


def test_worker_command_disables_both_delegate_server_names(monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOW_NESTED", raising=False)
    cmd = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s")
    for name in ("claude-delegate-local", "delegate-local"):
        assert f'mcp_servers.{name}={{command="/usr/bin/false",enabled=false}}' in cmd
