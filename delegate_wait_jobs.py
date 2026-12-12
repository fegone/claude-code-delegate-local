"""Async MCP wait over the same job snapshots used by delegate-wait."""
from __future__ import annotations

import asyncio
import re

import delegate_wait
from delegate_state import TERMINAL, provider_state_dir, remote_jobs

_JOB_ID = re.compile(r"(?:cx|cl|gm|dsh)-[a-zA-Z0-9-]{1,64}")
_SCAN_INTERVAL_S = 0.25


def _read_jobs(ids: list[str]) -> dict:
    claude = {jid for jid in ids if jid.startswith("cl-")}
    views = delegate_wait.read_jobs([jid for jid in ids if jid not in claude])
    if claude:
        views.update(remote_jobs(provider_state_dir("CLAUDE"), claude))
    return views


async def wait_jobs(ids: list[str], timeout_s: int = 25, wait_all: bool = False) -> dict:
    """Wait for one or all delegate jobs. The deadline (0–600 seconds) only limits this wait."""
    if not isinstance(ids, list) or not ids or any(
        not isinstance(jid, str) or not _JOB_ID.fullmatch(jid) for jid in ids
    ):
        return {"success": False, "error": "ids must be a non-empty list of cx-, cl-, gm-, or dsh- job IDs"}
    if type(timeout_s) is not int or not 0 <= timeout_s <= 600:
        return {"success": False, "error": "timeout_s must be an integer between 0 and 600"}
    pending = list(dict.fromkeys(ids))
    completed, unknown, seen, missing = {}, set(), set(), {}
    loop = asyncio.get_running_loop()
    started = loop.time()
    while True:
        jobs = await asyncio.to_thread(_read_jobs, pending)
        elapsed = loop.time() - started
        for jid in pending:
            job = jobs.get(jid)
            if job is None:
                missing[jid] = missing.get(jid, 0) + 1
                if missing[jid] >= delegate_wait.MISSING_SCANS and (
                    jid in seen or elapsed >= delegate_wait.UNKNOWN_GRACE_S
                ):
                    unknown.add(jid)
            else:
                missing.pop(jid, None)
                seen.add(jid)
                if job["status"] in TERMINAL:
                    completed[jid] = {"id": jid, "status": job["status"]}
        pending = [jid for jid in pending if jid not in completed and jid not in unknown]
        waiting = bool(pending) and (wait_all or not completed)
        if not waiting or elapsed >= timeout_s:
            return {
                "completed": list(completed.values()),
                "pending": pending,
                "unknown": list(dict.fromkeys(jid for jid in ids if jid in unknown)),
                "timed_out": waiting,
            }
        await asyncio.sleep(min(_SCAN_INTERVAL_S, timeout_s - elapsed))
