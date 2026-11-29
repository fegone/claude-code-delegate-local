import os
import stat
from pathlib import Path

import pytest

import server


@pytest.mark.parametrize("tool", ["read_file", "write_file"])
async def test_native_files_deny_state_inside_checkout(tmp_path, monkeypatch, tool):
    root = tmp_path / "checkout"
    private = root / "private-state"
    private.mkdir(parents=True)
    secret = private / "secret"
    secret.write_text("private job data")
    monkeypatch.setenv("DELEGATE_GEMINI_STATE_DIR", str(private))
    result = await server._execute_tool(
        str(root), tool, {"path": "private-state/secret", "content": "overwrite"},
    )
    assert result.startswith("ERROR:")
    assert "private job data" not in result
    assert secret.read_text() == "private job data"


@pytest.mark.parametrize("target", [".git", "nested/.git", ".git/config"])
async def test_native_writes_deny_git_metadata(tmp_path, target):
    root = tmp_path / "checkout"
    root.mkdir()
    result = await server._execute_tool(str(root), "write_file", {"path": target, "content": "data"})
    assert result.startswith("ERROR:")
    assert not (root / target).exists()


@pytest.mark.parametrize("tool", ["read_file", "write_file"])
async def test_native_open_rejects_swapped_parent(tmp_path, monkeypatch, tool):
    root = tmp_path / "checkout"
    parent = root / "parent"
    parent.mkdir(parents=True)
    (parent / "file").write_text("inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "file"
    secret.write_text("private")
    original_open = os.open
    swapped = False

    def swap_before_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        # Also interpose on the old absolute leaf open, after its path validation.
        if not swapped and os.fspath(path) in {"parent", str(parent / "file")}:
            swapped = True
            parent.rename(root / "moved")
            parent.symlink_to(outside, target_is_directory=True)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    if tool == "write_file":
        # The former write path used builtins.open, bypassing os.open entirely.
        original_resolve = Path.resolve

        def swap_after_resolve(path, *args, **kwargs):
            nonlocal swapped
            result = original_resolve(path, *args, **kwargs)
            if not swapped and path == parent / "file":
                swapped = True
                parent.rename(root / "moved")
                parent.symlink_to(outside, target_is_directory=True)
            return result

        monkeypatch.setattr(Path, "resolve", swap_after_resolve)
    monkeypatch.setattr(os, "open", swap_before_open)
    result = await server._execute_tool(
        str(root), tool, {"path": "parent/file", "content": "overwrite"},
    )
    assert swapped
    assert result.startswith("ERROR:")
    assert secret.read_text() == "private"


async def test_native_open_rejects_hardlinks_before_truncation(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    secret = tmp_path / "secret"
    secret.write_text("private")
    os.link(secret, root / "alias")
    for tool in ("read_file", "write_file"):
        result = await server._execute_tool(
            str(root), tool, {"path": "alias", "content": "overwrite"},
        )
        assert result.startswith("ERROR:")
    assert secret.read_text() == "private"


async def test_native_file_tools_can_create_and_page_checkout_files(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    result = await server._execute_tool(
        str(root), "write_file", {"path": "nested/notes", "content": "first\nsecond\n"},
    )
    assert result.startswith("OK:")
    result = await server._execute_tool(
        str(root), "read_file", {"path": str(root / "nested/notes"), "offset": 2},
    )
    assert "2\tsecond" in result
    assert "first" not in result


async def test_shell_secret_script_keeps_stdin_closed_and_out_of_argv(tmp_path, monkeypatch, shell_runtime):
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(server, "RUN_BASH_ENABLED", True)
    secret = "sensitive_command_text"
    original_spawn = server.asyncio.create_subprocess_exec

    async def inspect_spawn(*argv, **kwargs):
        assert all(secret not in os.fspath(arg) for arg in argv)
        script = Path(argv[-1])
        assert stat.S_IMODE(script.stat().st_mode) == 0o600
        assert secret in script.read_text()
        return await original_spawn(*argv, **kwargs)

    monkeypatch.setattr(server.asyncio, "create_subprocess_exec", inspect_spawn)
    result = await server._run_bash(
        str(root), f'if read line; then exit 9; fi\nprintf "%s" {secret}',
    )
    assert "exit_code: 0" in result and secret in result


async def test_native_only_reads_verified_root_git_metadata(tmp_path):
    import subprocess

    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    nested = root / "nested" / ".git"
    nested.mkdir(parents=True)
    (nested / "config").write_text("[credential]\n    helper = !secret\n")
    verified = await server._execute_tool(str(root), "read_file", {"path": ".git/config"})
    assert "[core]" in verified
    denied = await server._execute_tool(str(root), "read_file", {"path": "nested/.git/config"})
    assert denied.startswith("ERROR:")
    assert "!secret" not in denied


def test_http_git_preflight_uses_pinned_root_after_swap(tmp_path):
    from contextlib import ExitStack
    import subprocess

    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    with (root / ".git" / "config").open("a") as config:
        config.write("[credential]\n    helper = !secret\n")
    replacement = tmp_path / "replacement"
    subprocess.run(["git", "init", "-q", str(replacement)], check=True)
    policy = server._HTTPFilePolicy(str(root))
    with ExitStack() as stack:
        fd = policy.open_root(stack)
        root.rename(tmp_path / "original")
        replacement.rename(root)
        with pytest.raises(ValueError, match="shell_git_config"):
            policy.git_dirs(fd)


def test_http_git_preflight_keeps_verified_linked_worktrees_readable(tmp_path):
    from contextlib import ExitStack
    import subprocess

    main = tmp_path / "main"
    root = tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        ["git", "-C", str(main), "-c", "user.name=Test", "-c", "user.email=test@example.test",
         "commit", "-qm", "initial", "--allow-empty"], check=True,
    )
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-qb", "linked", str(root)], check=True)
    policy = server._HTTPFilePolicy(str(root))
    with ExitStack() as stack:
        assert policy.git_dirs(policy.open_root(stack)) == (
            str(root / ".git"), str(main / ".git"), str(main / ".git" / "worktrees" / "linked"),
        )
    # A valid checkout pointer must never turn a custom commondir into an allow rule.
    (main / ".git" / "worktrees" / "linked" / "commondir").write_text(str(tmp_path))
    with ExitStack() as stack, pytest.raises(ValueError, match="shell_git_config"):
        policy.git_dirs(policy.open_root(stack))
