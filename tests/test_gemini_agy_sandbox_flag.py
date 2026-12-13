"""agy's own --sandbox stays ON by default (its shell is then broken, rc 71, but the worker cannot read the
keychain). Turning it off is an explicit opt-in because the shell can then run /usr/bin/security."""
import pytest

import gemini_jobs as g


def _cmd(monkeypatch, flag, profile):
    monkeypatch.setattr(g, "AGY_SANDBOX_FLAG", flag)
    return g._build_cmd("/bin/agy", "m", 5, profile)


@pytest.mark.parametrize("raw,want", [(None, True), ("", True), ("1", True), ("yes", True), ("true", True),
                                      ("0", False), ("no", False), ("false", False), (" 0 ", False)])
def test_parse_sandbox_flag(raw, want):
    assert g.parse_sandbox_flag(raw) is want


def test_jailed_default_keeps_own_sandbox(monkeypatch):
    cmd = _cmd(monkeypatch, True, "/p.sb")
    assert cmd[:3] == [g.SANDBOX_EXEC, "-f", "/p.sb"]
    assert "--sandbox" in cmd


def test_jailed_opt_in_drops_flag(monkeypatch):
    cmd = _cmd(monkeypatch, False, "/p.sb")
    assert "--sandbox" not in cmd and cmd[0] == g.SANDBOX_EXEC


def test_no_jail_keeps_own_sandbox(monkeypatch):
    cmd = _cmd(monkeypatch, True, None)
    assert cmd[0] == "/bin/agy" and g.SANDBOX_EXEC not in cmd and "--sandbox" in cmd


def test_no_jail_and_flag_off_is_refused(monkeypatch):
    with pytest.raises(ValueError):
        _cmd(monkeypatch, False, None)
