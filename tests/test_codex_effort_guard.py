"""Codex token-spend guards: blank effort, Astra why, xhigh cap, hourly medium+ budget, launch-time quota."""
import asyncio
import time
from collections import deque

import pytest

import server


@pytest.fixture(autouse=True)
def iso(tmp_path, monkeypatch):
    state = tmp_path / "state"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(server, "CODEX_STATE_DIR", str(state), raising=False)
    monkeypatch.setattr(server, "CODEX_SESSIONS_DIR", str(sessions), raising=False)
    monkeypatch.setattr(server, "CODEX_STAGGER_S", 0.0)
    monkeypatch.setattr(server, "CODEX_MAX_CONCURRENT", 4)
    monkeypatch.setattr(server, "CODEX_MAX_PER_PROJECT", 4)
    monkeypatch.setattr(server, "CODEX_ALLOW_XHIGH", False)
    monkeypatch.setattr(server, "CODEX_MEDIUP_PER_HOUR", 20)
    monkeypatch.delenv("DELEGATE_ALLOWED_ROOT", raising=False)
    # The chain budget (64 per server process) is shared by the whole test run: isolate it.
    monkeypatch.setenv("DELEGATE_CHAIN_STATE_DIR", str(tmp_path / "chains"))
    monkeypatch.setenv("DELEGATE_CHAIN_BUDGET", "1000")

    async def version():
        return (0, 177, 1)

    monkeypatch.setattr(server, "_codex_installed_version", version)
    server._codex_jobs.clear()
    server._codex_rt.clear()
    server._codex_queue = deque()
    server._codex_loaded = False
    server._codex_ticker = None
    (tmp_path / "work").mkdir()
    yield tmp_path
    for j in list(server._codex_jobs.values()):
        server._codex_killpg(j.get("pid"))
    server._codex_jobs.clear()
    server._codex_rt.clear()
    server._codex_queue = deque()
    server._codex_loaded = False
    server._codex_ticker = None


def _quota(monkeypatch, pct):
    monkeypatch.setattr(server, "_codex_weekly_used_percent", lambda: pct)


def _validate(tmp, model, effort, why=None):
    return asyncio.run(server._validate_codex_request(
        "t", str(tmp / "work"), model, effort, "workspace-write", why=why))


# 1. blank effort
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_effort_becomes_low(iso, blank):
    err, (_, effort, _) = _validate(iso, "sol", blank)
    assert err is None, err
    assert effort == "low"


# 2. Astra needs why even at low
@pytest.mark.parametrize("model", ["astra", "gpt-6.3-astra", "gpt-6.2-astra", "6.2-astra"])
@pytest.mark.parametrize("why", [None, "", "  ", "x" * 301])
def test_astra_low_without_why_is_rejected(iso, model, why):
    err, _ = _validate(iso, model, "low", why=why)
    assert err is not None and err["success"] is False and "why" in err["error"]


@pytest.mark.parametrize("model", ["astra", "gpt-6.2-astra"])
def test_astra_low_with_why_and_blank_effort_with_why(iso, model):
    assert _validate(iso, model, "low", why="audit")[0] is None
    err, (_, effort, _) = _validate(iso, model, "", why="audit")
    assert err is None and effort == "low"


def test_sol_low_still_needs_no_why(iso):
    assert _validate(iso, "sol", "low")[0] is None


# 3. xhigh / max
@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_xhigh_and_max_downgrade_to_high_without_env(effort):
    got, warn = server._codex_xhigh_policy(effort, "job1")
    assert got == "high" and warn and "DELEGATE_CODEX_ALLOW_XHIGH" in warn


@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_xhigh_and_max_allowed_with_env(monkeypatch, effort):
    monkeypatch.setattr(server, "CODEX_ALLOW_XHIGH", True)
    assert server._codex_xhigh_policy(effort, "job1") == (effort, None)


def test_xhigh_without_why_still_fails(iso):
    err, _ = _validate(iso, "sol", "max")
    assert err is not None and "why" in err["error"]


async def test_direct_max_runs_as_high_with_warning(iso, monkeypatch):
    _quota(monkeypatch, 5)
    seen = []

    async def run(task, model, effort, *a, **k):
        seen.append(effort)
        return {"success": True, "final_response": "ok"}

    monkeypatch.setattr(server, "_run_codex_job", run)
    res = await server.delegate_to_codex("x", workdir=str(iso / "work"), effort="max", why="hard")
    assert res["success"] is True
    assert seen == ["high"]
    assert "xhigh" in res["warning"] or "max" in res["warning"]


async def test_submit_max_job_is_high_and_warns(iso, monkeypatch):
    _quota(monkeypatch, 5)

    async def run(*a, **k):
        return {"success": True, "final_response": "ok"}

    monkeypatch.setattr(server, "_run_codex_job", run)
    res = await server.submit_codex([{"task": "x", "workdir": str(iso / "work"), "effort": "max", "why": "hard"}])
    jid = res["jobs"][0]["id"]
    assert server._codex_jobs[jid]["effort"] == "high"
    assert "DELEGATE_CODEX_ALLOW_XHIGH" in res["warning"]
    for _ in range(100):
        if server._codex_jobs[jid]["status"] == "done":
            break
        await asyncio.sleep(0.05)
    assert server._codex_jobs[jid]["status"] == "done"


# 4. shared hourly budget
def test_budget_downgrades_after_limit_and_is_shared(monkeypatch):
    _quota(monkeypatch, 5)
    monkeypatch.setattr(server, "CODEX_MEDIUP_PER_HOUR", 2)
    assert server._codex_mediup_take() is True  # "another server" took one slot (same shared.json)
    assert server._codex_launch_policy("medium", False, "a") == ("medium", [])
    got, warns = server._codex_launch_policy("high", False, "b")
    assert got == "low" and any("presupuesto" in w for w in warns)


def test_low_jobs_do_not_consume_budget(monkeypatch):
    _quota(monkeypatch, 5)
    monkeypatch.setattr(server, "CODEX_MEDIUP_PER_HOUR", 1)
    for _ in range(5):
        assert server._codex_launch_policy("low", False, "l") == ("low", [])
    assert server._codex_launch_policy("medium", False, "m") == ("medium", [])


def test_budget_expires_after_an_hour_and_negative_is_unlimited(monkeypatch):
    _quota(monkeypatch, 5)
    monkeypatch.setattr(server, "CODEX_MEDIUP_PER_HOUR", 1)
    old = time.time() - 4000
    server._codex_shared_update(lambda st: st.__setitem__("mediup", [old, old]))
    assert server._codex_launch_policy("medium", False, "m")[0] == "medium"
    assert server._codex_launch_policy("medium", False, "n")[0] == "low"
    monkeypatch.setattr(server, "CODEX_MEDIUP_PER_HOUR", -1)
    assert all(server._codex_launch_policy("medium", False, "u")[0] == "medium" for _ in range(30))


async def test_direct_calls_over_budget_run_low(iso, monkeypatch):
    _quota(monkeypatch, 5)
    monkeypatch.setattr(server, "CODEX_MEDIUP_PER_HOUR", 1)
    seen = []

    async def run(task, model, effort, *a, **k):
        seen.append(effort)
        return {"success": True, "final_response": "ok"}

    monkeypatch.setattr(server, "_run_codex_job", run)
    first = await server.delegate_to_codex("x", workdir=str(iso / "work"), effort="medium", why="r")
    second = await server.delegate_to_codex("y", workdir=str(iso / "work"), effort="medium", why="r")
    assert seen == ["medium", "low"]
    assert "warning" not in first and "presupuesto" in second["warning"]


# 5. quota at launch
@pytest.mark.parametrize(("pct", "override", "expected"), [
    (69.9, False, "medium"), (70, False, "low"), (70, True, "medium"), (95, False, "low"),
    (None, False, "low"), (None, True, "medium"),
])
def test_launch_quota_threshold_and_unknown(monkeypatch, pct, override, expected):
    _quota(monkeypatch, pct)
    got, warns = server._codex_launch_policy("medium", override, "j")
    assert got == expected
    assert bool(warns) == (expected == "low")
    if pct is None and expected == "low":
        assert "desconocida" in warns[0]


def test_quota_gate_threshold_is_inclusive(monkeypatch):
    _quota(monkeypatch, 70)
    assert server._codex_quota_gate(False)[2] is True
    _quota(monkeypatch, 69.9)
    assert server._codex_quota_gate(False)[2] is False


async def test_quota_rechecked_right_before_launch(iso, monkeypatch):
    # Quota looks fine at submit, then crosses the threshold before the job launches.
    readings = iter([5.0])
    monkeypatch.setattr(server, "_codex_weekly_used_percent", lambda: next(readings, 90.0))
    seen = []

    async def run(task, model, effort, *a, **k):
        seen.append(effort)
        return {"success": True, "final_response": "ok"}

    monkeypatch.setattr(server, "_run_codex_job", run)
    res = await server.submit_codex([{"task": "x", "workdir": str(iso / "work"), "effort": "medium", "why": "r"}])
    jid = res["jobs"][0]["id"]
    assert server._codex_jobs[jid]["effort"] == "medium"
    for _ in range(100):
        if server._codex_jobs[jid]["status"] == "done":
            break
        await asyncio.sleep(0.05)
    assert seen == ["low"]
    assert server._codex_jobs[jid]["effort"] == "low"
    assert "cuota" in server._codex_jobs[jid]["policy_warning"]


# 6. Security LOW from #93: confined branch keeps native multi-agent off, before the "--" terminator
def test_confined_cmd_disables_multi_agent_before_terminator(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("DELEGATE_ALLOWED_ROOT", str(root))
    cmd = server._codex_cmd("gpt-6.2-sol", str(root), "workspace-write", "/o", "--rm -rf", "low")
    end = cmd.index("--")
    assert cmd[end + 1:] == ["--rm -rf"]
    head = cmd[:end]
    assert any(a.startswith("default_permissions=") for a in head), "confined branch not taken"
    assert "-s" not in head
    i = head.index("agents.enabled=false")
    assert head[i - 1] == "-c"
    for flag in ("multi_agent_v2", "multi_agent"):
        j = head.index(flag)
        assert head[j - 1] == "--disable"


# Security LOWs on #94: the budget fails closed
def _shared_path():
    return server._codex_state_dir() / "shared.json"


@pytest.mark.parametrize("content", ["{not json", '{"mediup": "oops"}', "[1, 2]"])
def test_corrupt_shared_state_exhausts_budget(monkeypatch, content):
    _quota(monkeypatch, 5)
    _shared_path().write_text(content)
    got, warns = server._codex_launch_policy("medium", False, "j")
    assert got == "low" and any("presupuesto" in w for w in warns)
    # the reset must not stick: the next launch is still over budget
    assert server._codex_launch_policy("high", False, "k")[0] == "low"


@pytest.mark.parametrize("exc", [server.CodexLockError("timeout"), OSError("disk"), RuntimeError("boom")])
def test_state_failure_in_launch_policy_runs_low(monkeypatch, exc):
    _quota(monkeypatch, 5)

    def boom(fn):
        raise exc

    monkeypatch.setattr(server, "_codex_shared_update", boom)
    got, warns = server._codex_launch_policy("medium", False, "j")
    assert got == "low" and any("presupuesto" in w for w in warns)


def test_mediup_cap_is_clamped_to_1000(monkeypatch):
    import os
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    monkeypatch.setenv("DELEGATE_CODEX_MEDIUP_PER_HOUR", "999999")
    out = subprocess.run([sys.executable, "-c", "import server; print(server.CODEX_MEDIUP_PER_HOUR)"],
                         cwd=root, capture_output=True, text=True, timeout=120)
    assert out.stdout.strip().splitlines()[-1] == "1000", out.stderr[-500:]


def test_corruption_marker_expires_after_an_hour(monkeypatch):
    _quota(monkeypatch, 5)
    _shared_path().write_text("{not json")
    assert server._codex_launch_policy("medium", False, "j")[0] == "low"
    old = time.time() - 3601
    server._codex_shared_update(lambda st: st.__setitem__("mediup", [old] * 1000))
    assert server._codex_launch_policy("medium", False, "k")[0] == "medium"
