"""agy's own --sandbox must not be passed when agy runs inside our Seatbelt jail: macOS refuses a nested
sandbox_apply() under a profile with deny rules, which breaks every agy shell command (rc 71)."""
import gemini_jobs as g


def _cmd(monkeypatch, flag, profile):
    monkeypatch.setattr(g, "AGY_SANDBOX_FLAG", flag)
    return g._build_cmd("/bin/agy", "m", 5, profile)


def test_jailed_default_has_no_own_sandbox(monkeypatch):
    cmd = _cmd(monkeypatch, None, "/p.sb")
    assert cmd[:3] == [g.SANDBOX_EXEC, "-f", "/p.sb"]
    assert "--sandbox" not in cmd


def test_jailed_override_on_adds_flag(monkeypatch):
    assert "--sandbox" in _cmd(monkeypatch, True, "/p.sb")


def test_jailed_override_off_has_no_flag(monkeypatch):
    assert "--sandbox" not in _cmd(monkeypatch, False, "/p.sb")


def test_without_jail_default_keeps_own_sandbox(monkeypatch):
    cmd = _cmd(monkeypatch, None, None)
    assert cmd[0] == "/bin/agy" and g.SANDBOX_EXEC not in cmd
    assert "--sandbox" in cmd


def test_env_parsing(monkeypatch):
    import importlib
    try:
        for val, want in (("", None), ("1", True), ("yes", True), ("0", False), ("no", False)):
            monkeypatch.setenv("DELEGATE_GEMINI_AGY_SANDBOX_FLAG", val)
            importlib.reload(g)
            assert g.AGY_SANDBOX_FLAG is want, val
    finally:
        monkeypatch.delenv("DELEGATE_GEMINI_AGY_SANDBOX_FLAG", raising=False)
        importlib.reload(g)
