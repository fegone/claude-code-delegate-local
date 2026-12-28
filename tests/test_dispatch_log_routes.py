"""One dispatch-log line per finished job, on every route, with a closed failure_kind.

Fake CLIs only: no model, no network.
"""
import asyncio
import json
import os
import stat
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dispatch_log  # noqa: E402
import dsh_jobs
import gemini_jobs
import server
from tests.test_codex_jobs import T as CT, _wait, fake  # noqa: F401 - fixture
from tests.test_dsh_jobs import T as DT, env, wait_status, workdir  # noqa: F401 - fixture

SECRET = "PRIVATE-TASK-TEXT"


@pytest.fixture(autouse=True)
def own_chain(monkeypatch):
    """The job budget is shared by the whole session: do not spend other tests' share."""
    monkeypatch.setenv("DELEGATE_CHAIN_ID", uuid.uuid4().hex)


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "dispatches.jsonl"
    monkeypatch.setenv("DELEGATE_LOG", "1")
    monkeypatch.setattr(dispatch_log, "LOG_PATH", path)
    monkeypatch.setattr(server, "_LOG_PATH", path)

    def read():
        if not path.exists():
            return []
        text = path.read_text()
        assert SECRET not in text and str(tmp_path) not in text
        return [json.loads(line) for line in text.splitlines()]
    read.path = path
    return read


@pytest.mark.parametrize(("error", "raw", "status", "kind"), [
    ("codex timeout tras 3s", None, "failed", "timeout"),
    ("límite del plan ChatGPT agotado (cuota semanal)", "quota", "failed", "quota"),
    (server.CODEX_AUTH_MESSAGE, "auth", "auth_failed", "auth"),
    ("codex throttled (429) con código 1", "throttle", "failed", "throttle"),
    ("el plan ChatGPT no permite el modelo 'x' vía Codex.", "other", "failed", "model_not_allowed"),
    ("codex binary no encontrado ('codex').", None, "failed", "binary_missing"),
    ("workdir demasiado amplio o sensible: /x", None, "failed", "workdir_rejected"),
    ("codex_missing_final_message", "infra", "failed", "empty_final_message"),
    ("cancelled", None, "cancelled", "cancelled"),
    ("owner server is gone", None, "lost", "lost"),
    ("something odd", None, "failed", "error"),
])
def test_failure_kinds(error, raw, status, kind):
    assert dispatch_log.classify(error, raw, status) == kind


def test_default_path_is_under_local_state_and_private(tmp_path, monkeypatch):
    assert dispatch_log.DEFAULT_PATH == "~/.local/state/claude-delegate-local/dispatches.jsonl"
    monkeypatch.setenv("DELEGATE_LOG", "1")
    target = tmp_path / "state-dir" / "d.jsonl"
    old = os.umask(0o022)
    try:
        dispatch_log.write({"route": "x"}, target)
    finally:
        os.umask(old)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


async def test_http_deadline_and_early_refusal_are_logged(tmp_path, monkeypatch, log):
    async def slow(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(server, "_delegate_one_impl", slow)
    monkeypatch.setattr(server, "DISPATCH_TIMEOUT", 0.05)
    out = await server._dispatch_bounded("coder", SECRET, str(tmp_path), model="glm-x")
    assert out["error"] == "dispatch_deadline"
    [rec] = log()
    assert (rec["route"], rec["status"], rec["failure_kind"]) == ("http", "timeout", "timeout")


async def test_http_cancel_is_logged_once(tmp_path, monkeypatch, log):
    async def slow(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(server, "_delegate_one_impl", slow)
    task = asyncio.create_task(server._dispatch_bounded("coder", SECRET, str(tmp_path), model="glm-x"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r["failure_kind"] for r in log()] == ["cancelled"]


async def test_codex_jobs_log_one_line_each(fake, log):
    r = await server.submit_codex([CT(fake[0], task="sleep=0.1;say=" + SECRET),
                                   CT(fake[1], task="exit=3"),
                                   CT(fake[2], task="sleep=30", timeout_s=1),
                                   CT(fake[3], task="sleep=30")])
    ids = [e["id"] for e in r["jobs"]]
    await server.cancel_codex(ids[3])
    await _wait(ids, lambda jobs: all(j["status"] not in ("queued", "running") for j in jobs))
    await server.poll_codex(ids)
    server._codex_save()
    rows = sorted((x["status"], x.get("failure_kind")) for x in log())
    assert rows == [("cancelled", "cancelled"), ("done", None), ("failed", "error"), ("timeout", "timeout")]
    assert {x["route"] for x in log()} == {"codex"}


async def test_codex_refusals_log_only_the_offending_tasks(fake, log):
    r = await server.submit_codex([CT(fake[0]), CT(fake[1], model="nope"), CT("/does/not/exist")])
    assert r["success"] is False
    assert [(x["status"], x["failure_kind"]) for x in log()] == [
        ("rejected", "model_not_allowed"), ("rejected", "workdir_rejected")]


@pytest.mark.parametrize(("task", "status", "kind"), [
    ("sleep=0;say=" + SECRET, "done", None),
    ("exit=3", "failed", "error"),
])
async def test_blocking_codex_logs_exactly_one_line(fake, log, task, status, kind):
    await server.delegate_to_codex(task=task, workdir=fake[0])
    [rec] = log()
    assert (rec["route"], rec["status"], rec.get("failure_kind")) == ("codex", status, kind)


async def test_blocking_codex_timeout_and_missing_binary_are_logged(fake, log, monkeypatch):
    await server.delegate_to_codex(task="sleep=30", workdir=fake[0], timeout_s=1)
    monkeypatch.setattr(server, "CODEX_BIN", "/does/not/exist/codex")
    await server.delegate_to_codex(task="x", workdir=fake[1])
    assert [x["failure_kind"] for x in log()] == ["timeout", "binary_missing"]


async def test_gemini_jobs_and_refusals_are_logged(tmp_path, monkeypatch, log):
    async def agy(task, norm, on_proc=None):
        return {"success": False, "status": "timeout", "error": "agy timeout tras 1s"}

    monkeypatch.setenv("DELEGATE_GEMINI_ALLOW_DANGER", "1")
    monkeypatch.setattr(gemini_jobs, "run_agy", agy)
    monkeypatch.setattr(gemini_jobs, "agy_bin", lambda: "/fake/agy")
    monkeypatch.setattr(gemini_jobs, "_scratch_error", lambda wd: None)
    jobs = gemini_jobs.JOBS
    r = await jobs.run_blocking(SECRET, str(tmp_path), "low", 5, allow_danger=True)
    assert r["success"] is False
    jobs.save()
    await jobs.submit([{"task": SECRET, "workdir": str(tmp_path), "family": "nope", "allow_danger": True}])
    assert [(x["route"], x["status"], x["failure_kind"]) for x in log()] == [
        ("gemini", "timeout", "timeout"), ("gemini", "rejected", "model_not_allowed")]


async def test_dsh_jobs_log_once_and_adoption_does_not_repeat_them(env, log):
    jobs = dsh_jobs.JOBS
    r = await jobs.submit([DT(workdir(env / "a"), "say=" + SECRET)])
    await wait_status(jobs, r["jobs"][0]["id"], {"done"})
    jobs.save()
    await jobs.submit([DT(env / "a", "x", model="nope")])
    jobs.owner_fh.close()
    dsh_jobs.DshJobs().ensure_loaded()
    assert [(x["route"], x["status"], x.get("failure_kind")) for x in log()] == [
        ("dsh", "done", None), ("dsh", "rejected", "model_not_allowed")]


async def test_a_broken_log_and_log_off_do_not_touch_the_job(env, log, monkeypatch):
    log.path.mkdir(parents=True)  # a directory: every write fails
    jobs = dsh_jobs.JOBS
    r = await jobs.submit([DT(workdir(env / "b"), "x")])
    assert (await wait_status(jobs, r["jobs"][0]["id"], {"done", "failed"}))["status"] == "done"
    log.path.rmdir()
    monkeypatch.setenv("DELEGATE_LOG", "0")
    await jobs.submit([DT(env / "b", "x", model="nope")])
    assert not log.path.exists()


async def test_dsh_rejected_export_keeps_reason_summary_and_tokens(env, log):
    jobs = dsh_jobs.JOBS
    r = await jobs.submit([DT(workdir(env / "c"), "status=rejected;rc=6;exit=1;say=kept summary")])
    v = await wait_status(jobs, r["jobs"][0]["id"], {"done", "failed"})
    assert (v["status"], v["failure_kind"]) == ("failed", "export_rejected")
    assert v["final_response"] == "kept summary" and v["tokens"] == 42
    assert "rejected" in v["error"] and "result.json" not in v["error"]
    [rec] = log()
    assert rec["failure_kind"] == "export_rejected"


GLM = "m5-glm-5-3-flash-low"
FREE = "m5-glm-5-3-flash-uncensored"


@pytest.fixture
def glm_models(tmp_path, monkeypatch):
    models = tmp_path / "glm-models.json"
    models.write_text(json.dumps({"models": [GLM, FREE, "local-x"]}))
    monkeypatch.setenv("DELEGATE_DSH_MODELS_FILE", str(models))
    variant = tmp_path / "variant"
    monkeypatch.setenv("DELEGATE_DSH_GLM_VARIANT_FILE", str(variant))
    return variant


@pytest.mark.parametrize(("word", "refused", "usable"), [
    ("sin-censura\n", GLM, FREE),
    ("normal\n", FREE, GLM),
])
def test_the_variant_that_is_not_loaded_is_refused(glm_models, word, refused, usable):
    glm_models.write_text(word)
    error = dsh_jobs.check_model(refused)
    assert error and f"use {usable}" in error
    assert dispatch_log.classify(error) == "model_not_allowed"
    assert dsh_jobs.check_model(usable) is None
    assert dsh_jobs.check_model("local-x") is None


@pytest.mark.parametrize("state", ["unset", "missing", "directory", "unknown", "binary"])
def test_without_a_known_variant_nothing_changes(glm_models, monkeypatch, state):
    if state == "unset":
        glm_models.write_text("sin-censura")
        monkeypatch.delenv("DELEGATE_DSH_GLM_VARIANT_FILE")
    elif state == "directory":
        glm_models.mkdir()
    elif state == "unknown":
        glm_models.write_text("other-word")
    elif state == "binary":
        glm_models.write_bytes(b"\xff\xfe")
    assert dsh_jobs.check_model(GLM) is None and dsh_jobs.check_model(FREE) is None


@pytest.mark.parametrize("kind", ["fifo", "symlink"])
def test_the_log_never_blocks_on_a_fifo_or_follows_a_link(tmp_path, monkeypatch, kind):
    # The test boundary resolves links before the open; production does not.
    monkeypatch.setattr(dispatch_log, "enforce_isolation", lambda p: p)
    path, other = tmp_path / "dispatches.jsonl", tmp_path / "other.txt"
    other.write_text("keep")
    other.chmod(0o644)
    os.mkfifo(path) if kind == "fifo" else path.symlink_to(other)
    dispatch_log.write({"route": "http"}, path=path)
    assert other.read_text() == "keep" and stat.S_IMODE(other.stat().st_mode) == 0o644


def test_free_text_from_caller_or_backend_stays_out_of_the_log(log):
    dispatch_log.refused("dsh", [{"model": "sk-abc123"}], {"success": False, "error": "modelo 'sk-abc123' no está en la allowlist dsh"})
    server._log_dispatch({"success": True, "fallback_note": SECRET, "failover_note": SECRET}, "m", "local", 0.0)
    assert log()[0]["requested_model"] == "unlisted"
    assert "sk-abc123" not in log.path.read_text()


async def test_cancel_does_not_wait_for_a_launcher_that_already_failed(env, monkeypatch):
    monkeypatch.setattr(dsh_jobs, "TERM_WAIT_S", 0.1)

    class Failed:
        returncode, pid = 3, None
    jobs = dsh_jobs.DshJobs()
    monkeypatch.setattr(jobs, "capture_launcher", lambda j, rt: None)

    async def teardown(j, rt):
        rt["teardown_confirmed"] = True
    monkeypatch.setattr(jobs, "teardown_processes", teardown)
    rt = {"proc": Failed(), "pid_deadline": dsh_jobs.time.monotonic() + 60}
    await asyncio.wait_for(jobs.stop_run({"out_dir": str(env / "failed-run" / "out")}, rt), timeout=2)
    assert rt["missing_launcher"]
