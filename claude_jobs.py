"""Bounded Claude Code print-mode jobs. CLI permissions are not an OS sandbox."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import fcntl
import json
import math
import os
import re
import shutil
import stat
import tempfile
import time
import uuid

import dispatch_log
from delegate_policy import check_submission, child_env, nested_allowed, reserve_jobs, validate_claude_workdir
from delegate_state import (
    TERMINAL, enforce_isolation, isolation_environment, metadata, persist_failed,
    provider_state_dir, remote_jobs, safe_text, tag_recently_used, valid_tag,
)
from process_group import start_managed_process

CLAUDE_MODELS = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_DENIED_WRITES = tuple(
    f"{tool}(**/{pattern})"
    for pattern in (".codex/**", ".mcp.json", "AGENTS.md", ".claude/**", ".gemini/**")
    for tool in ("Edit", "Write")
)
# The worker loads no settings file (--setting-sources ""), so the secret-read denials that normally come
# from the user's settings are passed on the command line instead (Security MEDIUM, 2026-12-12).
_DENIED_SECRET_FILES = tuple(
    f"{tool}({pattern})"
    for pattern in (".env", ".env.*", "**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx",
                    "**/id_rsa*", "**/id_ed25519*", "**/id_ecdsa*", "**/id_neola*",
                    "~/.ssh/**", "~/.aws/**", "~/.gnupg/**", "~/.codex/**", "~/.claude.json")
    for tool in ("Read", "Edit", "Write")
)
MAX_OUTPUT = 1024 * 1024
MAX_RESPONSE = 16000
_SECRET = re.compile(
    r"(?i)\bbearer\s+\S+|(?:token|api[_-]?key|secret|password|authorization)\b[\"']?\s*[=:]\s*\S+"
    r"|\b(?:sk-|ghp_|gho_|xox[bap]-|AIza|ya29\.)[\w.-]{8,}"
)


def _limit(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv("DELEGATE_CLAUDE_MAX_" + name, default)))
    except ValueError:
        return default


def validate(task: dict) -> dict:
    if not isinstance(task, dict):
        raise ValueError("each task must be an object")
    if task.keys() - {"task", "workdir", "model", "effort", "sandbox", "timeout_s", "max_turns", "tag"}:
        raise ValueError("unsupported Claude task field")
    prompt = task.get("task")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
        raise ValueError("task must contain 1–100000 characters")
    if not isinstance(task.get("workdir"), str) or not task["workdir"].strip():
        raise ValueError("workdir is required")
    model = task.get("model", "sonnet")
    if not isinstance(model, str):
        raise ValueError("invalid model")
    model = CLAUDE_MODELS.get(model, model)
    if "claude-" + model in CLAUDE_MODELS.values():
        model = "claude-" + model
    if model not in CLAUDE_MODELS.values():
        raise ValueError("invalid model")
    effort = task.get("effort", "low")
    if effort not in CLAUDE_EFFORTS:
        raise ValueError("invalid effort")
    sandbox = task.get("sandbox", "read-only")
    if sandbox not in ("read-only", "workspace-write"):
        raise ValueError("invalid sandbox")
    workdir = validate_claude_workdir(task["workdir"], write=sandbox != "read-only")
    fields = dict(workdir=workdir, model=model, effort=effort, sandbox=sandbox)
    for key, limit in (("timeout_s", _limit("TIMEOUT_S", 180)), ("max_turns", _limit("TURNS", 3))):
        value = task.get(key, limit)
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError(f"{key} must be an integer from 1 to {limit}")
        fields[key] = value
    if "tag" in task:
        if not valid_tag(task["tag"]) or tag_recently_used(task["tag"]):
            raise ValueError("invalid or recently used tag")
        fields["tag"] = task["tag"]
    return fields


def _build_cmd(binary: str, job: dict) -> list[str]:
    write = job["sandbox"] == "workspace-write"
    tools = "Read,Edit,Write" if write else "Read"
    cmd = [binary, "-p", "--output-format", "json", "--model", job["model"],
           "--effort", job["effort"], "--max-turns", str(job["max_turns"]),
           "--permission-mode", "acceptEdits" if write else "plan",
           "--permission-prompts", "none", "--tools", tools, "--allowedTools", tools,
           "--restricted", "--safe-mode", "--disable-slash-commands",
           "--no-session-persistence", "--add-dir", job["workdir"],
           # Load no settings file at all: --safe-mode still reads user settings, whose env/apiKeyHelper
           # (e.g. a local router on 127.0.0.1:3456) would replace the claude.ai login, and a project
           # .claude/settings.json in an untrusted workdir could redirect ANTHROPIC_BASE_URL.
           "--setting-sources", ""]
    denied = list(_DENIED_WRITES) + list(_DENIED_SECRET_FILES)
    if not nested_allowed():
        cmd.extend(["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'])
        denied.insert(0, "mcp__*")
    cmd.extend(["--disallowedTools", *denied])
    return cmd


def _failure(kind: str) -> dict:
    return {"status": {"auth": "auth_failed", "timeout": "timeout"}.get(kind, "failed"),
            "failure_kind": kind, "error": f"Claude job failed ({kind})"}


def parse_output(stdout: bytes, stderr: bytes, rc: int) -> dict:
    if len(stdout) > MAX_OUTPUT:
        return _failure("invalid_output")
    try:
        data = json.loads(stdout)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        data = {}
    response = data.get("result")
    if (rc or data.get("is_error", False) is not False or data.get("error")
            or data.get("type", "result") != "result" or data.get("subtype", "success") != "success"
            or not isinstance(response, str) or not response.strip()):
        # Never echo raw diagnostics (may include credentials or the prompt).
        diagnostic = (stdout[:8192] + stderr).decode("utf-8", "replace").lower()
        for kind, terms in (
            ("auth", ("authentication", "not logged in", "invalid api key", "unauthorized", "401")),
            ("quota", ("quota", "usage limit", "credit balance")),
            ("throttle", ("rate limit", "rate_limit", "429", "overloaded")),
            ("budget", ("budget", "max_turns")),
            ("permission", ("denied", "permission")),
        ):
            if any(term in diagnostic for term in terms):
                return _failure(kind)
        return _failure("infra" if rc else "invalid_output")
    text = _SECRET.sub("[REDACTED]", response)
    result = {"status": "done", "final_response": text[:MAX_RESPONSE]}
    if len(text) > MAX_RESPONSE:
        result.update(truncated=True, final_response_length=len(text))
    for key in ("num_turns", "total_cost_usd"):
        value = data.get(key)
        if type(value) in (int, float) and 0 <= value <= 1e15 and math.isfinite(value):
            result[key] = value
    if isinstance(data.get("usage"), dict):
        result["usage"] = {k: v for k, v in data["usage"].items()
                           if k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                    "cache_read_input_tokens") and type(v) is int and 0 <= v <= 1e15}
    if isinstance(data.get("session_id"), str):
        result["session_id"] = safe_text(_SECRET.sub("[REDACTED]", data["session_id"]), 128)
    models = data.get("modelUsage")
    observed = data.get("model") or (next(iter(models)) if isinstance(models, dict) and len(models) == 1 else None)
    if isinstance(observed, str) and re.fullmatch(r"claude-[a-zA-Z0-9.-]{1,80}", observed):
        result["observed_model"] = observed
    return result


async def _drain(stream, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(65536):
        if len(data) < limit:
            data.extend(chunk[:limit - len(data)])
    return bytes(data)


class ClaudeJobs:
    def __init__(self):
        self.sid = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self.owner_fh = None
        self.base = None
        self.jobs = {}
        self.tasks = {}
        self.processes = {}
        self.slots = asyncio.Semaphore(_limit("CONCURRENT", 1))
        self.blocked = None

    def recover(self) -> bool:
        # remote_jobs reports interrupted snapshots as lost using the owner lock.
        # Never replay a prompt, adopt another owner's PID or rewrite its file.
        base = provider_state_dir("CLAUDE")
        if self.owner_fh:
            return base == self.base
        try:
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = base.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                raise OSError("unsafe Claude state directory")
            if stat.S_IMODE(st.st_mode) != 0o700:
                raise OSError("Claude state directory must have mode 0700")
            fd = os.open(base / f"owner.{self.sid}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.owner_fh = os.fdopen(fd, "r+")
            except OSError:
                os.close(fd)
                raise
            self.base = base
            return True
        except OSError as exc:
            persist_failed(self.jobs, "claude", exc)
            return False

    def save(self) -> bool:
        for job in list(self.jobs.values()):
            dispatch_log.finished("claude", job)
        try:
            base = enforce_isolation(self.base)
            server = dict(sid=self.sid, pid=os.getpid(), saved_at=time.time())
            fd, tmp = tempfile.mkstemp(prefix=".jobs-", dir=base)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(dict(v=1, server=server, jobs=self.jobs), f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, base / f"jobs.{self.sid}.json")
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return True
        except OSError as exc:
            persist_failed(self.jobs, "claude", exc)
            return False

    @dispatch_log.logs_refusals("claude")
    async def submit(self, tasks: list[dict]) -> dict:
        try:
            check_submission()
            if self.blocked:
                raise ValueError(f"Claude admission paused ({self.blocked})")
            if not isinstance(tasks, list) or not tasks:
                raise ValueError("tasks must be a nonempty list")
            if len(self.tasks) + len(tasks) > _limit("QUEUE", 4):
                raise ValueError("Claude queue full")
            planned = [validate(t) for t in tasks]
            binary = shutil.which(os.getenv("DELEGATE_CLAUDE_BIN") or "claude")
            if not binary:
                raise ValueError("claude binary not found")
            binary = os.path.abspath(binary)
            if not self.recover():
                raise ValueError("claude_owner_lock_unavailable")
            chain = reserve_jobs(len(planned))
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        queued_at = asyncio.get_running_loop().time()
        out = []
        for index, fields in enumerate(planned):
            jid = "cl-" + uuid.uuid4().hex[:12]
            self.jobs[jid] = dict(fields, id=jid, status="queued", submitted_at=time.time())
            out.append(dict(index=index, id=jid, status="queued"))
        for jid in list(self.jobs):
            if len(self.jobs) <= 128:
                break
            if self.jobs[jid]["status"] in TERMINAL:
                del self.jobs[jid]
        if not self.save():
            for entry in out:
                del self.jobs[entry["id"]]
            return {"success": False, "error": "claude_snapshot_unavailable"}
        for entry in out:
            jid = entry["id"]
            prompt = tasks[entry["index"]]["task"]
            deadline = queued_at + self.jobs[jid]["timeout_s"]
            self.tasks[jid] = asyncio.create_task(self._run(self.jobs[jid], binary, prompt, chain, deadline))
        return {"success": True, "jobs": out}

    @asynccontextmanager
    async def _workspace(self, job):
        """Pin the directory and coordinate readers/writers across Claude servers."""
        cwd_fd = os.open(job["workdir"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(cwd_fd)
            path = enforce_isolation(self.base) / f"workspace.{info.st_dev}.{info.st_ino}.lock"
            mode = fcntl.LOCK_SH if job["sandbox"] == "read-only" else fcntl.LOCK_EX
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "r+") as lock:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("unsafe workspace lock")
                while True:
                    async with self.slots:
                        try:
                            fcntl.flock(lock, mode | fcntl.LOCK_NB)
                        except BlockingIOError:
                            pass
                        else:
                            workdir = validate_claude_workdir(
                                job["workdir"], write=job["sandbox"] != "read-only"
                            )
                            if workdir != job["workdir"] or not os.path.samefile(cwd_fd, workdir):
                                raise ValueError("workdir changed")
                            yield cwd_fd
                            return
                    # A busy checkout must not occupy a slot for unrelated projects.
                    await asyncio.sleep(0.1)
        finally:
            os.close(cwd_fd)

    async def _execute(self, job, binary, prompt, chain, cwd_fd, timer):
        jid = job["id"]
        # USER/LOGNAME: the claude.ai login lives in the macOS keychain, which claude -p cannot find without them.
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
        env.update(isolation_environment())
        env = child_env(env, jid, chain_id=chain)
        with tempfile.TemporaryFile(dir=enforce_isolation(self.base)) as stdin:
            stdin.write(prompt.encode())
            stdin.seek(0)
            spawn = asyncio.create_task(start_managed_process(
                *_build_cmd(binary, job), stdin=stdin, cwd_fd=cwd_fd, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE))
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                # Keep the workspace locked until even a late spawn has exited.
                if not timer.expired():
                    timer.reschedule(None)
                proc = await spawn
                proc.kill()
                await asyncio.gather(proc.wait(), _drain(proc.stdout, 0), _drain(proc.stderr, 0))
                raise
        self.processes[jid] = proc
        drains = asyncio.gather(_drain(proc.stdout, MAX_OUTPUT + 1), _drain(proc.stderr, 16384))
        try:
            rc = await proc.wait()
            stdout, stderr = await asyncio.shield(drains)
            return dict(parse_output(stdout, stderr, rc), exit_code=rc)
        finally:
            # Explicit cancellation near the deadline must not be interrupted by
            # another cancellation from the timeout while reaping the group.
            if not timer.expired():
                timer.reschedule(None)
            proc.kill()
            await proc.wait()
            await drains
            self.processes.pop(jid, None)

    async def _run(self, job, binary, prompt, chain, deadline):
        try:
            async with asyncio.timeout_at(deadline) as timer, self._workspace(job) as cwd_fd:
                if self.blocked:
                    job.update(_failure(self.blocked))
                else:
                    job.update(status="running", started_at=time.time())
                    if not self.save():
                        raise OSError("snapshot unavailable")
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError
                    job.update(await self._execute(job, binary, prompt, chain, cwd_fd, timer))
                    if job.get("failure_kind") in ("auth", "quota"):
                        self.blocked = job["failure_kind"]
        except asyncio.CancelledError:
            job.update(status="cancelled", error="cancelled")
        except TimeoutError:
            job.update(_failure("timeout"))
        except Exception:
            job.update(_failure("infra"))
        finally:
            self._finish(job)

    def _finish(self, job):
        self.tasks.pop(job["id"], None)
        job["finished_at"] = time.time()
        self.save()

    async def poll(self, ids: list[str], full=False) -> dict:
        if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
            return {"success": False, "error": "ids must be a list of strings"}
        missing = set(ids) - self.jobs.keys()
        remote = remote_jobs(provider_state_dir("CLAUDE"), missing, self.sid) if missing else {}
        out = []
        for jid in ids:
            job = self.jobs.get(jid) or remote.get(jid)
            if not job:
                out.append({"id": jid, "status": "unknown"})
                continue
            keys = ("id", "status", "model", "error", "tag", "failure_kind", "owner")
            if full:
                keys += ("workdir", "sandbox", "effort", "timeout_s", "max_turns", "exit_code",
                         "session_id", "usage", "num_turns", "total_cost_usd", "observed_model")
            view = {k: job[k] for k in keys if job.get(k) is not None}
            view.setdefault("owner", dict(pid=os.getpid(), sid=self.sid, alive=True))
            start = job.get("started_at") or job.get("submitted_at") or time.time()
            view["elapsed_s"] = round(max(0, (job.get("finished_at") or time.time()) - start), 1)
            if job.get("final_response"):
                view["final_response"] = job["final_response"][:MAX_RESPONSE if full else 2000]
            view.update(metadata(job, lambda text: view.get("final_response")))
            if not full and view.get("warnings") == ["very_short_run"]:
                del view["warnings"]
            out.append(view)
        return {"jobs": out}

    async def cancel(self, jid: str) -> dict:
        task = self.tasks.get(jid)
        if task:
            if not task.cancelling():
                task.cancel()
            await asyncio.wait({task})
            if jid in self.tasks:  # cancelled before the coroutine's first instruction
                job = self.jobs[jid]
                job.update(status="cancelled", error="cancelled")
                self._finish(job)
        return (await self.poll([jid]))["jobs"][0]

    def kill_all(self):
        for proc in self.processes.values():
            proc.kill()

    async def shutdown(self):
        await asyncio.gather(*(self.cancel(jid) for jid in list(self.tasks)))
        if self.owner_fh:
            self.owner_fh.close()
            self.owner_fh = None


JOBS = ClaudeJobs()


async def submit_claude(tasks: list[dict]) -> dict:
    """Queue code-only Claude jobs. Never send PHI or PII. Use wait_jobs with the returned IDs.

    Each object requires task and absolute workdir. Optional fields are model (sonnet
    by default, opus, haiku or fable), effort, timeout_s, max_turns, tag and sandbox
    (read-only by default, workspace-write for edits). Writes require DELEGATE_ALLOWED_ROOT.
    When set, it limits all workdirs. CLI permissions are not an OS jail.
    """
    return await JOBS.submit(tasks)


async def poll_claude(ids: list[str], full: bool = False) -> dict:
    """Read bounded, untrusted Claude results. Use full for details or wait_jobs to wait."""
    return await JOBS.poll(ids, full=full)


async def cancel_claude(id: str) -> dict:
    """Cancel a Claude job owned by this server and wait for its process group to stop."""
    return await JOBS.cancel(id)
