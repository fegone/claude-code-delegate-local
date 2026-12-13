"""Antigravity (agy) worker under the Codex host profile (phase D pilot, 2026-12-12): secret file
names, read-only mode and host-config files. Synthetic values only."""
import asyncio
import os
import re

import pytest

import gemini_jobs as g
import server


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


# ── secret file names ─────────────────────────────────────────────────────────────────

def _profile(tmp_path, **kw):
    wd = tmp_path / "wd"
    wd.mkdir(exist_ok=True)
    return g.build_profile(str(wd), home=str(tmp_path), tmp_dirs=(str(tmp_path / "t"),), **kw)


def test_server_shares_the_secret_regexes():
    assert server.HTTP_SECRET_SB_REGEXES is g.SECRET_SB_REGEXES


def test_agy_profile_from_run_agy_denies_secrets_last(tmp_path, monkeypatch):
    """run_agy must pass the secret names to the profile (the profile alone defaults to none)."""
    seen = {}
    real = g.build_profile

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)

    _no_spawn(monkeypatch, tmp_path)
    monkeypatch.setattr(g, "build_profile", spy)
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setattr(g, "_scratch_allowed", lambda real: True)
    wd = tmp_path / "wd"
    wd.mkdir()
    norm = {"workdir": os.path.realpath(wd), "allow_danger": True, "model": "m", "effort": "low", "timeout_s": 5}
    with pytest.raises(AssertionError, match="must not be spawned"):
        asyncio.run(g.run_agy("t", norm))
    assert seen["secret_regexes"] == g.SECRET_SB_REGEXES and seen["read_only"] is False


def test_profile_denies_secret_names_links_and_clones_after_every_allow(tmp_path):
    profile = _profile(tmp_path, secret_regexes=g.SECRET_SB_REGEXES)
    last_allow = profile.rindex("(allow ")
    for pattern in g.SECRET_SB_REGEXES:
        rule = f'(deny file-read* file-write* (regex #"{pattern}"))'
        assert profile.rindex(rule) > last_allow
    assert profile.rstrip().endswith("(deny file-link)\n(deny file-clone)")


@pytest.mark.parametrize("name,secret", [
    ("/p/.env", True), ("/p/.ENV.local", True), ("/p/config/phi.env", True), ("/p/certs/a.pem", True),
    ("/p/tls.KEY", True), ("/p/.netrc", True), ("/p/credentials.json", True), ("/p/id_ed25519.pub", True),
    ("/p/src/env.py", False), ("/p/docs/keys.md", False), ("/p/monkey.txt", False), ("/p/environment.py", False),
])
def test_secret_regexes_match_the_same_names_as_the_http_agent(name, secret):
    hit = any(re.search(p, name) for p in g.SECRET_SB_REGEXES)
    assert hit is secret
    if secret:
        assert server._HTTP_SECRET_NAME.match(os.path.basename(name))


# ── host files (instructions, settings, MCP) are never written ────────────────────────

def _host_rule(profile):
    line = next(x for x in profile.splitlines() if x.startswith("(deny file-write* (regex") and "[Aa][Gg]" in x)
    return re.search(r'#"(.*)"', line).group(1)


@pytest.mark.parametrize("rel,blocked", [
    ("AGENTS.md", True), ("agents.md", True), ("sub/AGENTS.md", True), (".codex/config.toml", True),
    (".claude/settings.json", True), ("a/.claude/x", True), (".mcp.json", True), (".gemini/settings.json", True),
    ("GEMINI.md", True), ("CLAUDE.md", True), ("a/CLAUDE.local.md", True), ("AGENTS.override.md", True),
    (".cursor/rules/x.mdc", True), (".vscode/tasks.json", True), ("claude.MD", True),
    ("src/main.py", False), ("docs/AGENTS.md.txt", False), ("README.md", False), ("codex/x", False),
])
def test_host_config_files_are_write_protected(tmp_path, rel, blocked):
    profile = _profile(tmp_path)
    pattern = _host_rule(profile)
    wd = os.path.realpath(tmp_path / "wd")
    assert bool(re.search(pattern, f"{wd}/{rel}")) is blocked
    # the deny comes after the workdir write allow, so it wins
    assert profile.index(pattern) > profile.index("(allow file-write*")


def test_host_file_rule_still_folds_case_when_the_workdir_has_a_bracket(tmp_path):
    wd = tmp_path / "wd[1]"
    wd.mkdir()
    profile = g.build_profile(str(wd), home=str(tmp_path), tmp_dirs=())
    pattern = _host_rule(profile)
    real = os.path.realpath(wd)
    for rel in ("agents.md", "Claude.MD", ".VSCODE/tasks.json", ".Codex/x"):
        assert re.search(pattern, f"{real}/{rel}"), rel
    assert not re.search(pattern, f"{real}/src/main.py")
    assert not re.search(pattern, f"{os.path.dirname(real)}/wd1/AGENTS.md")


def test_shell_profile_has_no_host_file_rule(tmp_path):
    assert "[Aa][Gg][Ee]" not in _profile(tmp_path, shell=True)


# ── read-only mode ────────────────────────────────────────────────────────────────────

def test_read_only_profile_does_not_allow_writing_the_workdir(tmp_path):
    wd = os.path.realpath(tmp_path / "wd")
    (tmp_path / "wd").mkdir()
    rw = g.build_profile(wd, home=str(tmp_path), tmp_dirs=(str(tmp_path / "t"),))
    ro = g.build_profile(wd, home=str(tmp_path), tmp_dirs=(str(tmp_path / "t"),), read_only=True)
    block = lambda p: p[p.index("(allow file-write*"):p.index("(literal \"/dev/null\")")]
    assert f'(subpath "{wd}")' in block(rw)
    assert f'(subpath "{wd}")' not in block(ro)
    assert f'(subpath "{wd}")' in ro  # still readable


def test_validate_read_only_must_be_a_bool(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setattr(g, "_scratch_allowed", lambda real: True)
    for bad in ("true", 1, None):
        err, _ = g.validate("t", str(work), "low", 5, "sonnet", True, bad)
        assert err and "read_only" in err["error"]
    err, norm = g.validate("t", str(work), "low", 5, "sonnet", True, True)
    assert err is None and norm["read_only"] is True
    assert g.validate("t", str(work), "low", 5, "sonnet", True)[1]["read_only"] is False


@pytest.mark.asyncio
async def test_submit_carries_read_only_to_the_run(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    state = tmp_path / "chain-state"
    state.mkdir(mode=0o700)
    seen = {}

    async def fake(task, norm, on_proc=None):
        seen.update(norm)
        return {"success": True, "response": "ok"}

    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(state))
    monkeypatch.setenv("DELEGATE_CHAIN_ID", "phase-d-" + tmp_path.name.replace("_", "-"))
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "8")
    monkeypatch.setenv(g.ALLOW_DANGER_ENV, "1")
    monkeypatch.setattr(g, "agy_bin", lambda: "fake")
    monkeypatch.setattr(g, "_scratch_allowed", lambda real: True)
    monkeypatch.setattr(g, "run_agy", fake)
    jobs = g.GeminiJobs()
    out = await jobs.submit([{"task": "t", "workdir": str(work), "allow_danger": True, "read_only": True,
                              "family": "sonnet"}])
    jid = out["jobs"][0]["id"]
    await asyncio.wait_for(jobs.rt[jid]["done"].wait(), 2)
    assert seen["read_only"] is True
    assert jobs.jobs[jid]["read_only"] is True


def test_agy_profile_denies_clipboard_and_signals(tmp_path):
    prof = _profile(tmp_path)
    assert '(deny mach-lookup (global-name "com.apple.pasteboard.1"))' in prof
    assert "(deny signal (target others))" in prof
    # both must come after the blanket (allow default)
    assert prof.index("(allow default)") < prof.index("com.apple.pasteboard.1")
