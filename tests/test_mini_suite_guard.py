import os
import shutil
import subprocess
import sys

import pytest

import delegate_policy
import mini_suite_guard


REFUSAL = (
    "mini-suite-guard: test suites do not run on the Mac mini. "
    "Use: suite-dispatch --mem 12G <repo> -- <command>  (or CI). "
    "Override only by Felix: touch ~/.claude/mini-heavy-ok\n"
)
MINI_ONLY = pytest.mark.skipif(
    not os.uname().nodename.split(".")[0].lower().startswith("mac-mini-2"),
    reason="runner refusal is specific to the Mac mini",
)


@pytest.mark.parametrize("setting", [None, "0"])
def test_guard_env_disabled(monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("DELEGATE_MINI_SUITE_GUARD", raising=False)
    else:
        monkeypatch.setenv("DELEGATE_MINI_SUITE_GUARD", setting)

    env = {"PATH": "/usr/bin", "DELEGATE_MINI_SUITE_GUARD": "1"}
    assert mini_suite_guard.guard_env(env) == env


def test_guard_env_preserves_existing_options(monkeypatch, tmp_path):
    monkeypatch.setenv("DELEGATE_MINI_SUITE_GUARD", "1")
    node_guard = tmp_path / "space in path" / "guard.cjs"
    monkeypatch.setattr(mini_suite_guard, "NODE_GUARD", node_guard)
    env = {"NODE_OPTIONS": "--no-warnings", "PYTHONPATH": "existing", "PATH": "/usr/bin"}

    guarded = mini_suite_guard.guard_env(env)

    assert guarded == {
        "NODE_OPTIONS": f'--no-warnings --require="{node_guard}"',
        "PYTHONPATH": f"{mini_suite_guard.PYTHON_GUARD_DIR}{os.pathsep}existing",
        "PATH": "/usr/bin",
        "DELEGATE_MINI_SUITE_GUARD": "1",
    }
    assert env == {"NODE_OPTIONS": "--no-warnings", "PYTHONPATH": "existing", "PATH": "/usr/bin"}


def test_child_env_installs_guard(monkeypatch, tmp_path):
    monkeypatch.setenv("DELEGATE_MINI_SUITE_GUARD", "1")
    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(tmp_path / "chains"))
    env = delegate_policy.child_env({"PATH": "/usr/bin"}, "test-job", chain_id="test-chain")

    assert env["DELEGATE_PARENT_JOB_ID"] == "test-job"
    assert env["DELEGATE_MINI_SUITE_GUARD"] == "1"
    assert env["NODE_OPTIONS"].removeprefix("--require=").strip('"') == str(mini_suite_guard.NODE_GUARD)
    assert env["PYTHONPATH"] == str(mini_suite_guard.PYTHON_GUARD_DIR)


@pytest.fixture
def guarded_env(monkeypatch):
    monkeypatch.setenv("DELEGATE_MINI_SUITE_GUARD", "1")
    env = {key: value for key, value in os.environ.items() if key not in ("NODE_OPTIONS", "PYTHONPATH")}
    return mini_suite_guard.guard_env(env)


def _run(argv, env, cwd):
    return subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=10)


@MINI_ONLY
def test_node_refuses_jest_and_allows_other_processes(monkeypatch, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")

    hook = tmp_path / "path with spaces" / "guard.cjs"
    hook.parent.mkdir()
    shutil.copyfile(mini_suite_guard.NODE_GUARD, hook)
    monkeypatch.setattr(mini_suite_guard, "NODE_GUARD", hook)
    monkeypatch.setenv("DELEGATE_MINI_SUITE_GUARD", "1")
    env = mini_suite_guard.guard_env({"PATH": os.environ["PATH"]})

    jest = tmp_path / "node_modules" / "jest" / "bin" / "jest.js"
    jest.parent.mkdir(parents=True)
    jest.write_text("console.log('OK')\n")
    package_script = jest.with_name("run.js")
    package_script.write_text("console.log('OK')\n")
    for entry in (jest, package_script):
        result = _run([node, str(entry)], env, tmp_path)
        assert (result.returncode, result.stdout, result.stderr) == (3, "", REFUSAL)

    worker = jest.parent.parent / "node_modules" / "jest-worker" / "processChild.js"
    worker.parent.mkdir(parents=True)
    worker.write_text("console.log(1)\n")
    for args in ([str(worker)], ["-e", "console.log(1)"]):
        result = _run([node, *args], env, tmp_path)
        assert (result.returncode, result.stdout, result.stderr) == (0, "1\n", "")


@MINI_ONLY
@pytest.mark.parametrize("args", [("-m", "pytest", "--version"), ("-Bm", "py.test")])
def test_python_refuses_pytest(guarded_env, tmp_path, args):
    result = _run([sys.executable, *args], guarded_env, tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (3, "", REFUSAL)


@MINI_ONLY
def test_python_refuses_pytest_script_and_allows_other_code(guarded_env, tmp_path):
    script = tmp_path / "pytest"
    script.write_text("print('OK')\n")
    result = _run([sys.executable, str(script)], guarded_env, tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (3, "", REFUSAL)

    result = _run([sys.executable, "-c", "print(1)", "-m", "pytest"], guarded_env, tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (0, "1\n", "")


def test_guard_fails_open_when_files_missing(monkeypatch, tmp_path, capsys):
    import mini_suite_guard as m
    monkeypatch.setenv("DELEGATE_MINI_SUITE_GUARD", "1")
    monkeypatch.setattr(m, "NODE_GUARD", tmp_path / "missing.cjs")
    monkeypatch.setattr(m, "_WARNED", False)
    env = {"NODE_OPTIONS": "--max-old-space-size=512"}
    assert m.guard_env(env) == env
    assert "WITHOUT the guard" in capsys.readouterr().err
