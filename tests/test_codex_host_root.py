"""Codex confinement: host profile (DELEGATE_ALLOWED_ROOT) and default profile (closed home directory)."""
import asyncio
import os
import tomllib
from types import SimpleNamespace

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


def _filesystem(cmd, profile="delegate-default"):
    prefix = f"permissions.{profile}.filesystem="
    return tomllib.loads("f=" + next(c for c in cmd if c.startswith(prefix))[len(prefix):])["f"]


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for name in (".claude", ".ssh", ".brand-new-store", "develop", "dev"):
        (home / name).mkdir(parents=True)
    (home / ".claude.json").write_text("{}")
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    monkeypatch.setattr(server.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(home)))
    return home


def test_without_root_the_home_directory_is_closed(fake_home):
    cmd = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s")
    assert "-s" not in cmd and 'default_permissions="delegate-default"' in cmd
    fs = _filesystem(cmd)
    for name in (".claude", ".ssh", ".brand-new-store", ".claude.json", ".codex", ".config", ".zshrc"):
        assert fs[str(fake_home / name)] == "none", name
    # The directory itself stays reachable, or git fails inside worktrees.
    assert str(fake_home) not in fs
    assert fs[str(fake_home / "develop")] == "read"
    assert fs[str(fake_home / ".claude/skills")] == "read"
    assert fs[":project_roots"]["."] == "read"
    assert ":tmpdir" not in fs and ":slash_tmp" not in fs


def test_without_root_secret_files_are_closed_in_code_folders(fake_home):
    fs = _filesystem(server._codex_cmd("gpt-6.2-sol", "/tmp/w", "workspace-write", "/tmp/o", "-", "low", "/tmp/s"))
    for glob in ("**/.env", "**/.env.staging*", "**/*.pem"):
        assert fs[":project_roots"][glob] == "none"
        assert fs[str(fake_home / "develop" / glob)] == "none"
    assert fs[":project_roots"]["."] == "write" and fs[":project_roots"][".git"] == "read"
    assert fs[":tmpdir"] == fs[":slash_tmp"] == "write"


def test_unlistable_home_is_closed_whole(fake_home, monkeypatch):
    def refuse(_path):
        raise PermissionError
    monkeypatch.setattr(server.os, "listdir", refuse)
    assert tomllib.loads("f=" + server._codex_default_filesystem("read-only", "/tmp/w"))["f"][str(fake_home)] == "none"


def test_worker_command_disables_both_delegate_server_names(monkeypatch):
    monkeypatch.delenv("DELEGATE_ALLOW_NESTED", raising=False)
    cmd = server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s")
    for name in ("claude-delegate-local", "delegate-local"):
        assert f'mcp_servers.{name}={{command="/usr/bin/false",enabled=false}}' in cmd


def test_named_env_globs_only_spare_the_flutter_file():
    import fnmatch
    globs = [g.removeprefix("**/") for g in server._codex_named_env_globs()]
    closed = lambda name: any(fnmatch.fnmatchcase(name, g) for g in globs)
    for name in ("resend.env", "cloudflare.env", "production.env", "integration.env", "my-integration.env", "a.env"):
        assert closed(name), name
    assert not closed("flutter_native_integration.env")
    assert not closed("app.env.example") and not closed("env.py")


def test_stores_outside_home_and_private_repos_are_closed(fake_home):
    fs = _filesystem(server._codex_cmd("gpt-6.2-sol", "/tmp/w", "read-only", "/tmp/o", "-", "low", "/tmp/s"))
    for path in ("/Volumes", f"/private/tmp/claude-{os.getuid()}", "/opt/homebrew/etc/wireguard",
                 str(fake_home / "develop/NeolaDental/CPA"), str(fake_home / "develop/NeolaDental/HR-Neola")):
        assert fs[path] == "none", path
    repo = fake_home / "develop/NeolaDental/CPA"
    repo.mkdir(parents=True)
    own = _filesystem(server._codex_cmd("gpt-6.2-sol", str(repo), "read-only", "/tmp/o", "-", "low", "/tmp/s"))
    assert str(repo) not in own
