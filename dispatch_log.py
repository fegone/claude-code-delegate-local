"""The dispatch log: one line per finished job, for every route. Metadata only.

Unit of record: one JOB (what the caller submitted), not one attempt. A throttle
retry or a provider failover stays one line (`retries`, `failed_over_from`). A task
refused before it ran (model not allowed, workdir rejected, missing binary...)
also gets one line, with status `rejected` when the refusal is about the request.

Privacy: never the task, the answer, a path or any error text. Error text is only
read to pick a `failure_kind` out of a closed list. Writing is best-effort: a
broken log never breaks a job.
"""
from __future__ import annotations

import functools
import inspect
import json
import os
import pathlib
import re
import stat
import time

from delegate_state import IsolationViolation, TERMINAL, enforce_isolation

DEFAULT_PATH = "~/.local/state/claude-delegate-local/dispatches.jsonl"
LOG_PATH = pathlib.Path(enforce_isolation(
    os.getenv("DELEGATE_LOG_PATH") or os.path.expanduser(DEFAULT_PATH)
))
LOG_MAX_BYTES = int(os.getenv("DELEGATE_LOG_MAX_BYTES", str(8 * 1024 * 1024)))

FAILURE_KINDS = frozenset({
    "timeout", "quota", "auth", "throttle", "model_not_allowed", "binary_missing",
    "workdir_rejected", "empty_final_message", "cancelled", "lost", "export_rejected",
    "nonzero_rc", "turn_limit", "budget", "permission", "sandbox_forbidden",
    "invalid_output", "invalid_request", "queue_full", "disabled", "infra", "error",
})
_REJECTIONS = frozenset({
    "model_not_allowed", "binary_missing", "workdir_rejected", "sandbox_forbidden",
    "invalid_request", "queue_full", "disabled",
})
_RAW_KINDS = {
    "workdir_forbidden": "workdir_rejected", "jail_git_config": "workdir_rejected",
    "other": None, "infra": None,
}
# First match wins. Matched against error text, which is never written.
_PATTERNS = tuple((kind, re.compile(pattern, re.I)) for kind, pattern in (
    ("empty_final_message", r"missing_final_message|without a final message"),
    ("disabled", r"tools disabled|Deshabilitado|DELEGATE_GEMINI_ALLOW_DANGER|allow_danger"),
    ("binary_missing", r"binary no encontrado|binary not found|launcher no encontrado"),
    ("model_not_allowed", r"allowlist|no está en|no permite el modelo|modelo no permitido|invalid model"
                          r"|family inválido|no está en los permitidos|los términos del Token Plan|is not loaded"),
    ("workdir_rejected", r"workdir|work tree"),
    ("queue_full", r"cola llena|queue full"),
    ("budget", r"budget|chain"),
    ("timeout", r"timeout|timed out|dispatch_deadline|sin slot"),
    ("quota", r"quota|cuota|usage limit"),
    ("auth", r"backend_http_40[13]\b|codex login|authentication failed|not logged in|admission paused \(auth\)"),
    ("throttle", r"\b429\b|throttl|rate[ _-]?limit"),
    ("infra", r"backend_|backend unavailable|lock|snapshot"),
    ("invalid_request", r"inválid|invalid|vacío|obligatorio|debe |must |requieren|no encontrado|no existe|tag "),
))
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}")
_logged: set[tuple[str, str]] = set()


def safe_name(value) -> str | None:
    """Model and agent names come from the caller: keep only what looks like a name."""
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def classify(error=None, raw_kind=None, status=None) -> str:
    """Closed-vocabulary failure kind for a job that did not succeed."""
    if status in ("cancelled", "lost", "timeout"):
        return status
    if status == "killed_on_restart":
        return "lost"
    if status == "auth_failed":
        return "auth"
    mapped = _RAW_KINDS.get(raw_kind, raw_kind) if isinstance(raw_kind, str) else None
    if mapped in FAILURE_KINDS:
        return mapped
    if isinstance(error, str):
        for kind, pattern in _PATTERNS:
            if pattern.search(error):
                return kind
    return "infra" if raw_kind == "infra" else "error"


def status_for(kind: str) -> str:
    """Status of a result that carries no job state of its own."""
    if kind in ("timeout", "cancelled"):
        return kind
    return "rejected" if kind in _REJECTIONS else "failed"


def write(record: dict, path=None, max_bytes: int | None = None) -> None:
    """Append one line. Best-effort: only an isolation violation (tests) escapes."""
    try:
        if os.getenv("DELEGATE_LOG", "1") == "0":
            return
        target = LOG_PATH if path is None else path
        log_path = pathlib.Path(enforce_isolation(target))
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        rec.update((k, v) for k, v in record.items() if v is not None)
        line = (json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode("utf-8", "replace")
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only tighten the folder that is ours by default, never one the user pointed at.
        if os.path.realpath(log_path.parent) == os.path.realpath(os.path.dirname(os.path.expanduser(DEFAULT_PATH))):
            os.chmod(log_path.parent, 0o700)
        try:
            limit = LOG_MAX_BYTES if max_bytes is None else max_bytes
            if log_path.exists() and log_path.stat().st_size > limit:
                log_path.replace(log_path.with_suffix(".jsonl.1"))
        except OSError:
            pass
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.fchmod(fd, 0o600)
                os.write(fd, line)
        finally:
            os.close(fd)
    except IsolationViolation:
        raise
    except Exception:  # noqa: BLE001 - telemetry never breaks a job
        pass


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _span(start, end):
    if _number(start) is None or _number(end) is None:
        return None
    return round(max(0.0, end - start), 1)


def _tokens(job: dict) -> tuple:
    usage = job.get("usage") if isinstance(job.get("usage"), dict) else job.get("tokens")
    if not isinstance(usage, dict):
        return None, None
    return tuple(next((_number(usage[k]) for k in keys if _number(usage.get(k)) is not None), None)
                 for keys in (("input_tokens", "input"), ("output_tokens", "output")))


def mark_seen(route: str, job_id) -> None:
    """An adopted job that was already finished was logged by the server that ran it."""
    _logged.add((route, str(job_id)))


def finished(route: str, job: dict, path=None, max_bytes: int | None = None) -> None:
    """Log a job once it reaches a terminal state. Safe to call on every save."""
    try:
        status = job.get("status")
        key = (route, str(job.get("id")))
        if status not in TERMINAL or key in _logged:
            return
        _logged.add(key)
        kind = None
        if status != "done":
            raw = "quota" if job.get("quota_exhausted") else job.get("failure_kind")
            kind = classify(job.get("error"), raw, status)
        elif not str(job.get("final_response") or "").strip():
            kind = "empty_final_message"
        submitted, started, ended = job.get("submitted_at"), job.get("started_at"), job.get("finished_at")
        tokens_in, tokens_out = _tokens(job)
        record = {
            "route": route, "bucket": route, "status": status, "success": status == "done",
            "failure_kind": kind,
            "requested_model": safe_name(job.get("model")), "model": safe_name(job.get("model")),
            "effort": safe_name(job.get("effort")), "family": safe_name(job.get("family")),
            "queued_s": _span(submitted, started if _number(started) is not None else ended),
            "elapsed_s": _span(started, ended),
            "exit_code": _number(job.get("exit_code")),
            "retries": _number(job.get("retry_count")) or None,
            "tokens_in": tokens_in, "tokens_out": tokens_out,
        }
    except Exception:  # noqa: BLE001
        return
    write(record, path, max_bytes)


def refused(route: str, tasks, result) -> None:
    """One line per task that a submit call turned down (no job was created for it)."""
    try:
        if not isinstance(result, dict) or result.get("success") is not False:
            return
        items = tasks if isinstance(tasks, list) else []
        entries = result.get("jobs")
        if isinstance(entries, list):
            # Entries without an error of their own were only dropped with the batch.
            turned_down = [(e.get("index"), e) for e in entries
                           if isinstance(e, dict) and e.get("error") and not e.get("id")]
        else:
            turned_down = [(i, result) for i in range(len(items) or 1)]
        records = []
        for index, entry in turned_down:
            task = items[index] if isinstance(index, int) and 0 <= index < len(items) else None
            task = task if isinstance(task, dict) else {}
            kind = classify(entry.get("error"), entry.get("failure_kind"))
            # A refused model is free text from the caller: it could be anything, even a key.
            name = "unlisted" if kind == "model_not_allowed" else safe_name(task.get("model") or task.get("family"))
            records.append({
                "route": route, "bucket": route, "status": status_for(kind), "success": False,
                "failure_kind": kind, "requested_model": name,
            })
    except Exception:  # noqa: BLE001
        return
    for record in records:
        write(record)


def logs_refusals(route: str):
    """Wrap a `submit(tasks)` coroutine so that refused tasks are logged."""
    def decorate(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            result = await fn(*args, **kwargs)
            try:
                tasks = signature.bind(*args, **kwargs).arguments.get("tasks")
            except TypeError:
                tasks = None
            refused(route, tasks, result)
            return result
        return wrapper
    return decorate
