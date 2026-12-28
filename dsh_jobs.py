"""submit_dsh / poll_dsh / cancel_dsh: queued, capped, cross-process-safe dsh jobs.

Mirrors the submit_codex semantics (FIFO queue, global + per-project caps via flock, one job
per checkout, staggered start, timeout_s, owner/lost recovery) in a separate state dir and
with its own caps, because local models share ONE Mac Studio. Each job runs the launcher
`dsh-herdr.sh --cwd --model --task-file --out-dir` and reads `<out-dir>/result.json`.

No import of server.py: the MCP tools in server.py are thin wrappers over `DshJobs`.
"""
from __future__ import annotations

import asyncio
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from collections import deque
from contextlib import contextmanager

import delegate_policy
import dispatch_log
from delegate_state import enforce_isolation, isolation_environment, redacted_exception, safe_text, workdir_forbidden, METADATA_FIELDS, metadata, persist_failed, read_json, owner_alive, tag_recently_used, valid_tag, watch_fields

MAX_TIMEOUT_S = 7200
DEFAULT_TIMEOUT_S = 2400
POLL_WORDS = 300
POLL_CHARS = 4000
JOBS_KEEP = 200
MAX_RESULT_BYTES = 1024 * 1024
CANCEL_WAIT_S = 15
TERM_WAIT_S = 2
# How long the launcher may take to write launcher.pid. A loaded machine needs well over 30 s; a launcher
# that exits with an error is reported at once, so a generous default costs nothing there.
LAUNCHER_PID_WAIT_S = 120
LAUNCHER_PID_WAIT_RANGE = (10, 600)
# After dsh-run.sh (launcher.pid) exits, dsh-herdr.sh still has to notice result.json (DSH_POLL_S, 2 s),
# print it and exit 0. Tearing it down sooner SIGTERMs it (rc=-15) and a good run is called failed.
WAITER_EXIT_GRACE_S = 15
TERMINAL = frozenset({"done", "failed", "timeout", "cancelled", "lost"})
# Xiaomi Token Plan terms forbid automation: these aliases never run from submit_dsh.
REFUSED_AUTOMATED = ("mimo", "xiaomi")
# Aliases of the one model whose variant is swapped on the model host.
GLM_PREFIX = "m5-glm-"
DENIED_DIRS = (".ssh", ".gnupg", ".aws", ".config", ".claude", ".codex", ".gemini",
               ".azure", ".kube", ".docker", ".password-store", ".local/share/keyrings", "Library")
PUBLIC_FIELDS = ("id", "status", "model", "workdir", "timeout_s", "task_preview", "submitted_at",
                 "started_at", "finished_at", "pid", "error", "final_response", "project", "root",
                 "queue_reason", "exit_code", "diff_stat", "tokens", "wall_s", "out_dir", "ro_venv") + METADATA_FIELDS


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


class Config:
    """Read lazily so tests (and env changes) take effect without re-importing."""

    @property
    def state_dir(self) -> str:
        return enforce_isolation(os.getenv("DELEGATE_DSH_STATE_DIR") or os.path.expanduser("~/.dsh-jobs"))

    @property
    def max_concurrent(self) -> int:
        return _env_int("DELEGATE_DSH_MAX_CONCURRENT", 2)

    @property
    def max_per_project(self) -> int:
        return _env_int("DELEGATE_DSH_MAX_PER_PROJECT", 2)

    @property
    def venv_root(self) -> str:
        return os.path.expanduser(os.getenv("DELEGATE_DSH_VENV_ROOT") or "~/.cache/neola-dsh-venvs")

    @property
    def max_queue(self) -> int:
        return _env_int("DELEGATE_DSH_MAX_QUEUE", 16)

    @property
    def stagger_s(self) -> float:
        return float(os.getenv("DELEGATE_DSH_STAGGER_S", "5"))

    @property
    def kill_grace_s(self) -> float:
        return float(os.getenv("DELEGATE_DSH_KILL_GRACE_S", "60"))

    @property
    def launch_timeout_s(self) -> float:
        if not os.getenv("DELEGATE_DSH_LAUNCH_TIMEOUT_S"):
            return LAUNCHER_PID_WAIT_S
        low, high = LAUNCHER_PID_WAIT_RANGE
        return min(high, max(low, _env_int("DELEGATE_DSH_LAUNCH_TIMEOUT_S", LAUNCHER_PID_WAIT_S)))

    @property
    def launcher(self) -> str:
        # No default path: executing a file at a guessed location on another machine
        # (a planted script) is code execution. Unset = dsh tools disabled.
        v = os.getenv("DELEGATE_DSH_LAUNCHER", "").strip()
        return os.path.expanduser(v) if v else ""

    @property
    def models_file(self) -> str:
        return os.getenv("DELEGATE_DSH_MODELS_FILE") or os.path.expanduser(
            "~/.config/neola-lab/dsh-models.json")


CFG = Config()


DISABLED_MSG = ("dsh tools disabled: DELEGATE_DSH_LAUNCHER is not set. Point it at the "
                "dsh-herdr.sh launcher you trust to enable them.")


def disabled() -> dict | None:
    """Error payload when no launcher is configured, else None."""
    if not CFG.launcher:
        return {"success": False, "error": DISABLED_MSG}
    return None


class DshLockError(RuntimeError):
    """Lock storage unusable or caps invalid: callers fail closed."""


def truncate_words(text: str | None, limit: int = POLL_WORDS) -> str | None:
    if not text:
        return text
    words = text.split()
    if len(words) > limit:
        text = " ".join(words[:limit]) + f" … [truncated, {len(words)} words total]"
    if len(text) > POLL_CHARS:
        text = text[:POLL_CHARS] + f" … [truncated, {len(text)} chars total]"
    return text


def _flock_try(path: pathlib.Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    fh = os.fdopen(fd, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def _release(locks) -> None:
    for fh in locks or []:  # close only: LOCK_UN would drop the lock for the child sharing the fd
        try:
            fh.close()
        except OSError:
            pass


def child_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "TMPDIR") if k in os.environ}
    for k in ("NEOLA_DSH_PHI_URL", "NEOLA_DSH_PHI_KEY_FILE", "DELEGATE_BIFROST_URL"):
        if k in os.environ:
            env[k] = os.environ[k]
    return env | isolation_environment()


def state_dir() -> pathlib.Path:
    d = pathlib.Path(CFG.state_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError(f"state dir {d} is a symlink, not a directory or not ours")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)
    return d


def write_json_atomic(path, data) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def identity(workdir: str) -> tuple[str, str]:
    """(project, root): git common dir (all worktrees share one project cap) and checkout root."""
    real = os.path.realpath(workdir)
    try:
        r = subprocess.run(["git", "-C", real, "rev-parse", "--git-common-dir", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        lines = r.stdout.splitlines()
        if r.returncode == 0 and len(lines) >= 2:
            return os.path.realpath(os.path.join(real, lines[0])), os.path.realpath(lines[1])
    except (OSError, subprocess.SubprocessError):
        pass
    return real, real


def load_models() -> tuple[set[str], str | None]:
    """(allowed aliases, error). Accepts {"models": {alias: {"enabled": bool}}} (launcher
    models.json shape) or {"models": [alias, ...]}."""
    path = CFG.models_file
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError) as e:
        return set(), (f"allowlist de modelos dsh no disponible ({path}: {type(e).__name__}); "
                       "define DELEGATE_DSH_MODELS_FILE (ver examples/dsh-models.json)")
    models = data.get("models") if isinstance(data, dict) else None
    if isinstance(models, list):
        return {m for m in models if isinstance(m, str)}, None
    if isinstance(models, dict):
        return {k for k, v in models.items()
                if isinstance(v, dict) and v.get("enabled") is True}, None
    return set(), f"allowlist de modelos dsh mal formada ({path})"


def check_model(model) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return "model es obligatorio"
    low = model.strip().lower()
    if any(p in low for p in REFUSED_AUTOMATED):
        return (f"'{model}' rechazado: los términos del Token Plan de Xiaomi prohíben el envío "
                "automatizado (MiMo solo a mano, nunca por submit_dsh)")
    allowed, err = load_models()
    if err:
        return err
    if model not in allowed:
        return f"modelo '{model}' no está en la allowlist dsh (permitidos: {sorted(allowed) or 'ninguno'})"
    return _variant_error(model, allowed)


def _loaded_variant() -> str | None:
    """Word in DELEGATE_DSH_GLM_VARIANT_FILE, or None (unset, unreadable, not a regular file)."""
    path = os.getenv("DELEGATE_DSH_GLM_VARIANT_FILE", "").strip()
    if not path:
        return None
    try:
        fd = os.open(os.path.expanduser(path), os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            return fh.read(64).decode("utf-8").strip()
    except (OSError, ValueError):
        return None


def _variant_error(model: str, allowed: set[str]) -> str | None:
    """Refuse the GLM variant that is not loaded, so a job never triggers a model swap."""
    if not model.startswith(GLM_PREFIX):
        return None
    variant = _loaded_variant()
    if variant not in ("sin-censura", "normal"):
        return None
    uncensored = variant == "sin-censura"
    if ("uncensored" in model) == uncensored:
        return None
    usable = sorted(a for a in allowed
                    if a.startswith(GLM_PREFIX) and ("uncensored" in a) == uncensored)
    hint = ", ".join(usable) or f"an {GLM_PREFIX}* alias {'with' if uncensored else 'without'} 'uncensored'"
    return f"model '{model}' is not loaded (loaded variant: {variant}); use {hint}"


RO_VENV_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _ro_venv_path(name) -> tuple[str | None, str | None]:
    """Resolve a read-only venv NAME under the venv cache; dsh-run.sh validates it again."""
    root = os.path.realpath(CFG.venv_root)
    if not isinstance(name, str) or not RO_VENV_NAME.fullmatch(name):
        return None, f"ro_venv inválido: nombre [A-Za-z0-9][A-Za-z0-9_-]* bajo {root}"
    path = os.path.join(root, name)
    if os.path.islink(path) or os.path.realpath(path) != path or not os.path.isfile(os.path.join(path, "pyvenv.cfg")):
        return None, f"ro_venv inválido: {name!r} no es un venv en {root}"
    return path, None


def _workdir_error(real: str) -> str | None:
    if workdir_forbidden(real):
        return "workdir_forbidden: workdir overlaps a protected job-state directory"
    home = os.path.expanduser("~")
    protected = [os.path.join(home, d) for d in DENIED_DIRS]
    protected.extend(os.path.expanduser(os.environ[k]) for k in
                     ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "GNUPGHOME",
                      "AZURE_CONFIG_DIR", "DOCKER_CONFIG", "CLOUDSDK_CONFIG", "GH_CONFIG_DIR")
                     if os.getenv(k))
    # Case aliases can name the same directory on macOS.
    folded = real.casefold()
    for path in protected:
        store = os.path.realpath(path).casefold()
        if os.path.commonpath((folded, store)) in (folded, store):
            return "workdir_forbidden: workdir overlaps a protected credential directory"
    return None


@contextmanager
def _directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise PermissionError("unsafe dsh directory")
        yield fd
    finally:
        os.close(fd)


def _read_artifact(run_dir, name, limit):
    with (_directory(run_dir.parent) as runs, _directory(run_dir.name, runs) as run,
          _directory("out", run) as out):
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=out)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fd)
            # Detached launchers may publish a readable PID. Only the owner
            # may write it. Results must also be unreadable by other users.
            denied = 0o022 if name == "launcher.pid" else 0o077
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid()
                    or st.st_mode & denied or st.st_size > limit):
                raise ValueError("unsafe dsh artifact")
            data = fh.read(limit + 1)
            if len(data) > limit:
                raise ValueError("oversized dsh artifact")
            return data


def _valid_result(res):
    if not isinstance(res, dict) or res.get("status") not in ("ok", "failed", "error", "lost", "timeout", "cancelled",
                                                               "rejected"):
        return False
    for key, types in (("summary", (str,)), ("diff_stat", (str, dict, list)),
                       ("tokens", (int, dict)), ("wall_s", (int, float)), ("rc", (int,))):
        value = res.get(key)
        if value is not None and type(value) not in types:
            return False
    try:
        # Reject non-finite numbers in nested metrics as well as invalid text.
        json.dumps(res, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return False
    return True


def _prune_run(jid):
    # Never derive deletion targets from an external out_dir. A reviewer can
    # place .keep in runs/<id> to retain the artifacts beyond history expiry.
    if not re.fullmatch(r"dsh-[0-9a-f]{12}", jid):
        return
    try:
        with _directory(state_dir() / "runs") as runs:
            with _directory(jid, runs) as run:
                try:
                    os.stat(".keep", dir_fd=run, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    return
            shutil.rmtree(jid, dir_fd=runs)
    except OSError:
        pass


def _process_info(pid: int) -> tuple[str, bool] | None:
    """Start time and zombie flag; None only for a confirmed absent process."""
    if sys.platform == "darwin":
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(136)  # struct proc_bsdinfo (PROC_PIDTBSDINFO)
        size = lib.proc_pidinfo(pid, 3, 0, buf, len(buf))
        if size == len(buf):
            start = buf.raw[120:136].hex()  # timeval seconds + microseconds
            zombie = int.from_bytes(buf.raw[4:8], sys.byteorder) == 5
            return start, zombie
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            return None
        raise OSError(error, "cannot inspect launcher")
    try:
        fields = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19], fields[0] == "Z"
    except FileNotFoundError:
        return None


def _lost_error(rc: int | None, stderr: bytes | None) -> str:
    """Identify known launcher errors without returning launcher output."""
    reason = " (herdr server not reachable)" if b"herdr server not reachable" in (stderr or b"") else ""
    return f"launcher.pid no apareció; run lost (launcher rc={rc})" + reason


async def _wait_with_stderr(proc):
    tail = b""
    while chunk := await proc.stderr.read(65536):
        tail = (tail + chunk)[-500:]
    await proc.wait()
    return tail


class DshJobs:
    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.queue: deque = deque()
        self.rt: dict[str, dict] = {}  # id -> {task, proc, atask, locks}
        self.loaded = False
        self.sid = f"{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.owner_fh = None
        self.ticker: asyncio.Task | None = None
        self.saved_snapshot: tuple | None = None

    # ── caps / locks ──────────────────────────────────────────────────────────────
    def caps(self) -> tuple[int, int]:
        g, p = CFG.max_concurrent, CFG.max_per_project
        if g <= 0 or p <= 0 or p > g:
            raise DshLockError(f"caps inválidos: global={g} por proyecto={p} (deben ser >0 y proyecto<=global)")
        return g, p

    def try_locks(self, project: str, root: str) -> list | None:
        g, p = self.caps()
        held: list = []
        try:
            base = state_dir()
            slots = enforce_isolation(base / "slots")
            slots.mkdir(mode=0o700, exist_ok=True)
            enforce_isolation(base / "wd").mkdir(mode=0o700, exist_ok=True)
            proj = enforce_isolation(slots / f"proj-{hashlib.sha1(project.encode()).hexdigest()}")
            proj.mkdir(mode=0o700, exist_ok=True)
            wd = _flock_try(base / "wd" / f"{hashlib.sha1(root.encode()).hexdigest()}.lock")
            if wd is None:
                return None
            held.append(wd)
            for d, n in ((proj, p), (slots, g)):
                for i in range(n):
                    slot = _flock_try(d / f"slot-{i}")
                    if slot is not None:
                        held.append(slot)
                        break
                else:
                    _release(held)
                    return None
        except OSError as e:
            _release(held)
            raise DshLockError(f"almacén de locks dsh no disponible: {redacted_exception(e)}") from e
        return held

    async def stagger(self) -> None:
        gap = CFG.stagger_s
        if gap <= 0:
            return
        f = state_dir() / "launch.lock"
        fd = os.open(f, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                last = float(fh.read().strip() or 0)
            except ValueError:
                last = 0.0
            now = time.time()
            start = max(now, last + gap)
            fh.seek(0)
            fh.truncate()
            fh.write(str(start))
            fh.flush()
        if start > now:
            await asyncio.sleep(start - now)

    # ── persistence / owner semantics ───────────────────────────────────────────────
    def state_file(self) -> str:
        return str(state_dir() / f"jobs.{self.sid}.json")

    def save(self) -> bool:
        for jid, j in list(self.jobs.items()):
            # Held locks mean the run is still shown as running (teardown unconfirmed).
            if not self.rt.get(jid, {}).get("locks"):
                dispatch_log.finished("dsh", j)
        try:
            fin = sorted((j for j in self.jobs.values() if j["status"] in TERMINAL
                          and not self.rt.get(j["id"], {}).get("locks")),
                         key=lambda j: j.get("finished_at") or 0)
            expired = {j["id"] for j in fin[:-JOBS_KEEP]}
            for j in self.jobs.values():
                j.update(metadata(j, truncate_words))
            visible = (self.visible_job(j) for j in self.jobs.values() if j["id"] not in expired)
            data = {"v": 1, "server": {"sid": self.sid, "pid": os.getpid(), "saved_at": time.time()},
                    "jobs": {j["id"]: {k: (truncate_words(j.get(k)) if k == "final_response" else j.get(k))
                                       for k in PUBLIC_FIELDS} for j in visible}}
            for jid, rt in self.rt.items():
                if rt.get("groups") and jid in data["jobs"]:
                    data["jobs"][jid]["processes"] = {
                        "groups": [[pid, info[0]] for pid, info in rt["groups"].items() if info],
                        "launcher": rt.get("launcher_identity"),
                    }
            path = self.state_file()
            snapshot = (path, data["jobs"])
            if snapshot != self.saved_snapshot or not os.path.exists(path):
                write_json_atomic(path, data)
                self.saved_snapshot = snapshot
            # Preserve records for retry if the snapshot replacement failed.
            for jid in expired:
                self.jobs.pop(jid, None)
                self.rt.pop(jid, None)
                _prune_run(jid)
            for job in self.jobs.values():
                job.pop("persist_error", None)
            return True
        except OSError as e:
            persist_failed(self.jobs, "dsh", e)
            return False

    def ensure_loaded(self) -> bool:
        """Take our liveness lock; adopt job files of DEAD sessions (owner lock free) marking
        queued/running as `lost`. Live sessions' files are never touched."""
        if self.loaded and self.owner_fh is not None and not self.owner_fh.closed:
            return True
        self.loaded = False
        try:
            base = state_dir()
            self.owner_fh = _flock_try(base / f"owner.{self.sid}.lock")
        except OSError:
            return False
        if self.owner_fh is None:
            return False
        self.loaded = True
        for f in sorted(base.glob("jobs.*.json")):
            sid = f.name[len("jobs."):-len(".json")]
            if sid == self.sid:
                continue
            try:
                lk = _flock_try(base / f"owner.{sid}.lock")
            except OSError:
                continue
            if lk is None:
                continue  # owner alive
            try:
                try:
                    prev = read_json(f)
                    raw = prev["jobs"] if isinstance(prev.get("jobs"), dict) else {}
                except (OSError, ValueError, AttributeError, KeyError):
                    continue
                for jid, rj in raw.items():
                    if not isinstance(rj, dict) or not isinstance(jid, str) or jid in self.jobs:
                        continue
                    j = {k: rj.get(k) for k in PUBLIC_FIELDS}
                    j["id"] = jid
                    if j["status"] in ("queued", "running"):
                        self.recover(j, rj.get("processes"))
                    elif j["status"] not in TERMINAL:
                        continue
                    else:
                        dispatch_log.mark_seen("dsh", jid)
                    self.jobs[jid] = j
                if self.save():
                    try:
                        f.unlink()
                    except OSError:
                        pass
            finally:
                lk.close()

        return True

    def recover(self, j: dict, processes=None) -> None:
        running = j["status"] == "running"
        j.update(status="lost", finished_at=time.time(),
                 error="server restarted/died while the job was queued or running; result unknown (check the workdir)")
        if not running or not isinstance(processes, dict):
            return
        j["error"] += "; launcher teardown unconfirmed"
        # Never signal a recycled PID or trust a command substring after restart.
        groups = processes.get("groups")
        if not isinstance(groups, list):
            return
        launcher = processes.get("launcher")
        for identity in groups + ([] if launcher in groups else [launcher]):
            if not isinstance(identity, list) or len(identity) != 2:
                continue
            pid, started = identity
            if type(pid) is not int or not 1 < pid < 2**31 or pid == os.getpid():
                continue
            try:
                if _process_info(pid) != (started, False):
                    continue
                pgid = os.getpgid(pid)
                if pgid == os.getpgrp():
                    continue
                if identity in groups and pgid == pid:
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except OSError:
                continue

    def remote_views(self, ids: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        if not ids:
            return out
        try:
            base = state_dir()
        except OSError:
            return out
        for f in base.glob("jobs.*.json"):
            sid = f.name[len("jobs."):-len(".json")]
            if sid == self.sid:
                continue
            try:
                raw = json.loads(f.read_text()).get("jobs", {})
            except (OSError, ValueError, AttributeError):
                continue
            alive = None
            for jid in ids:
                rj = raw.get(jid) if isinstance(raw, dict) else None
                if isinstance(rj, dict):
                    if alive is None:
                        alive = owner_alive(base, sid)
                    v = self.view({k: rj.get(k) for k in PUBLIC_FIELDS} | {"id": jid})
                    v["owner"] = {"sid": sid, "alive": alive}
                    if not alive and v["status"] in ("queued", "running"):
                        v["status"], v["error"] = "lost", "owner server is gone; result unknown"
                    out[jid] = v
        return out

    # ── view ─────────────────────────────────────────────────────────────────────
    def visible_job(self, j: dict) -> dict:
        if j["status"] in TERMINAL and self.rt.get(j["id"], {}).get("locks"):
            return {**j, "status": "running", "finished_at": None}
        return j

    def view(self, j: dict) -> dict:
        now = time.time()
        v = {k: j.get(k) for k in ("id", "status", "model", "workdir", "task_preview", "error",
                                    "exit_code", "diff_stat", "tokens", "wall_s", "out_dir")}
        if j.get("ro_venv"):
            v["ro_venv"] = j["ro_venv"]
        st = j.get("started_at")
        if st:
            v["elapsed_s"] = round((j.get("finished_at") or now) - st, 1)
        if j.get("status") == "queued":
            v["queued_s"] = round(now - (j.get("submitted_at") or now), 1)
            v["queue_reason"] = j.get("queue_reason")
        if j.get("final_response"):
            v["final_response"] = truncate_words(j["final_response"])
        v.update(metadata(j, truncate_words))
        v["summary_untrusted"] = True
        v["owner"] = {"sid": self.sid, "pid": os.getpid(), "alive": True}
        return v

    # ── submit ───────────────────────────────────────────────────────────────────
    def validate(self, t) -> tuple[dict | None, str | None]:
        if not isinstance(t, dict):
            return None, "elemento no es un objeto"
        if "tag" in t and not valid_tag(t["tag"]):
            return None, "tag inválido"
        task = t.get("task")
        if not isinstance(task, str) or not task.strip():
            return None, "task vacío"
        merr = check_model(t.get("model"))
        if merr:
            return None, merr
        timeout_s = t.get("timeout_s", DEFAULT_TIMEOUT_S)
        if (not isinstance(timeout_s, int) or isinstance(timeout_s, bool)
                or not 1 <= timeout_s <= MAX_TIMEOUT_S):
            return None, f"timeout_s inválido (1..{MAX_TIMEOUT_S})"
        wd = t.get("workdir", ".")
        if not isinstance(wd, str) or not os.path.isdir(os.path.expanduser(wd)):
            return None, f"workdir no es un directorio existente: {wd!r}"
        real = os.path.realpath(os.path.expanduser(wd))
        if error := _workdir_error(real):
            return None, error
        plan = {"task": task, "model": t["model"], "timeout_s": timeout_s, "workdir": real}
        if "tag" in t:
            plan["tag"] = t["tag"]
        if t.get("ro_venv") is not None:
            venv, err = _ro_venv_path(t["ro_venv"])
            if err:
                return None, err
            plan["ro_venv"] = venv
        return plan, None

    @dispatch_log.logs_refusals("dsh")
    async def submit(self, tasks) -> dict:
        try:
            delegate_policy.check_submission()
        except ValueError as e:
            return {"success": False, "error": str(e)}
        if (off := disabled()):
            return off
        if not isinstance(tasks, list) or not tasks:
            return {"success": False, "error": "tasks debe ser una lista no vacía"}
        if not self.ensure_loaded():
            return {"success": False, "error": "dsh_owner_lock_unavailable"}
        planned, errors = [], []
        for i, t in enumerate(tasks):
            p, err = self.validate(t)
            if not err and (tag := p.get("tag")) and tag_recently_used(tag):
                err = f"tag '{tag}' was used in the last 10 minutes; pick a unique tag"
            if err:
                errors.append({"index": i, "error": err,
                               **({"failure_kind": "workdir_forbidden"}
                                  if err.startswith("workdir_forbidden:") else {})})
            else:
                p["index"] = i
                p["ident"] = identity(p["workdir"])
                planned.append(p)
        if errors:
            bad = {e["index"]: e for e in errors}
            return {"success": False,
                    "error": "submit rechazado: ningún job se lanzó porque hay tareas inválidas",
                    "jobs": [bad.get(i, {"index": i}) for i in range(len(tasks))]}
        reserved: list = [None] * len(planned)
        try:
            self.caps()
            self.pump()  # older queued jobs go first
            if not self.queue:
                for i, p in enumerate(planned):
                    reserved[i] = self.try_locks(*p["ident"])
        except DshLockError as e:
            for locks in reserved:
                _release(locks)
            return {"success": False, "error": f"admisión cerrada (fail closed): {redacted_exception(e)}"}
        waiting = len(self.queue) + sum(1 for r in reserved if r is None)
        if waiting > CFG.max_queue:
            for r in reserved:
                _release(r)
            return {"success": False, "error": f"cola llena ({CFG.max_queue} en espera); reintenta luego"}
        try:
            chain_id = delegate_policy.reserve_jobs(len(planned))
        except ValueError as e:
            for locks in reserved:
                _release(locks)
            return {"success": False, "error": str(e)}
        out = []
        for p, locks in zip(planned, reserved):
            jid = "dsh-" + uuid.uuid4().hex[:12]
            self.jobs[jid] = {
                "id": jid, "status": "queued", "model": p["model"], "workdir": p["workdir"],
                "timeout_s": p["timeout_s"], "task_preview": p["task"].strip()[:80],
                "submitted_at": time.time(), "started_at": None, "finished_at": None,
                "pid": None, "error": None, "final_response": None,
                "project": p["ident"][0], "root": p["ident"][1], "queue_reason": None,
                "ro_venv": p.get("ro_venv"),
            }
            if "tag" in p:
                self.jobs[jid]["tag"] = p["tag"]
            self.rt[jid] = {"chain_id": chain_id, "task": p["task"], "proc": None,
                            "atask": None, "locks": None}
            if locks is not None:
                self.start(jid, locks)
            else:
                self.queue.append(jid)
            out.append({"index": p["index"], "id": jid})
        self.pump()
        for e in out:
            e["status"] = self.jobs[e["id"]]["status"]
        saved = self.save()
        result = {"jobs": out, "max_concurrent": CFG.max_concurrent,
                  "max_per_project": CFG.max_per_project, **watch_fields(e["id"] for e in out)}
        if not saved:
            result.update(success=False, error="dsh_snapshot_unavailable")
        return result

    # ── scheduling ─────────────────────────────────────────────────────────────────
    def start(self, jid: str, locks: list) -> None:
        j, rt = self.jobs[jid], self.rt[jid]
        j["status"], j["started_at"], j["queue_reason"] = "running", time.time(), None
        rt["locks"] = locks
        atask = asyncio.get_running_loop().create_task(self.runner(jid))
        rt["atask"] = atask
        atask.add_done_callback(lambda _t, _j=jid: self.on_done(_j))

    def on_done(self, jid: str) -> None:
        j, rt = self.jobs.get(jid), self.rt.get(jid)
        if j is None or rt is None:
            return
        unknown_run = (rt.get("proc") is not None and not rt.get("launcher_identity")
                       and not rt.get("teardown_confirmed"))
        if rt.get("teardown_pending") or unknown_run or self.launcher_alive(rt):
            rt["slot_retained"] = True
            if j["status"] in TERMINAL:
                rt["terminal_outcome"] = (j["status"], j.get("error"), j.get("finished_at"))
            j.update(status="running", finished_at=None,
                     error="launcher teardown unconfirmed; slot retained")
            self.save()
            self.ensure_ticker()
            return
        if j["status"] == "running":
            j["status"], j["error"], j["finished_at"] = "cancelled", "cancelled before the runner finished", time.time()
        rt["proc"] = None
        rt["task"] = ""
        _release(rt.pop("locks", None))
        self.save()
        self.pump()

    def reconcile_slots(self) -> bool:
        pending = False
        for jid, rt in list(self.rt.items()):
            if not rt.get("slot_retained") or not rt.get("locks"):
                continue
            j = self.jobs[jid]
            try:
                proc = rt.get("proc")
                if j.get("out_dir"):
                    self.capture_launcher(j, rt)
                if ((proc is not None and getattr(proc, "returncode", None) is None) or self.launcher_alive(rt)
                        or rt.get("launcher_inspection_failed") or not j.get("out_dir") or self.run_processes(j, rt)):
                    pending = True
                    continue
            except (OSError, subprocess.SubprocessError):
                pending = True
                continue
            status, error, finished = rt.pop("terminal_outcome", ("lost", "launcher exited after unconfirmed teardown", None))
            j.update(status=status, finished_at=finished or time.time(), error=error)
            rt.update(proc=None, task="", teardown_confirmed=True, teardown_pending=False, slot_retained=False)
            _release(rt.pop("locks"))
            self.save()
        return pending

    def pump(self) -> None:
        pending = self.reconcile_slots()
        try:
            self.caps()
        except DshLockError as e:
            while self.queue:
                jid = self.queue.popleft()
                self.jobs[jid].update(status="failed", error=f"admisión cerrada: {redacted_exception(e)}", finished_at=time.time())
            return
        started = False
        for jid in list(self.queue):
            j = self.jobs[jid]
            try:
                locks = self.try_locks(j["project"], j["root"])
            except DshLockError as e:
                self.queue.remove(jid)
                j.update(status="failed", error=f"admisión cerrada: {redacted_exception(e)}", finished_at=time.time())
                continue
            if locks is None:
                j["queue_reason"] = "waiting_for_slot"
                continue
            self.queue.remove(jid)
            self.start(jid, locks)
            started = True
        if self.queue or pending:
            self.ensure_ticker()
        if started:
            self.save()

    def ensure_ticker(self) -> None:
        if self.ticker is None or self.ticker.done():
            try:
                self.ticker = asyncio.get_running_loop().create_task(self._tick())
            except RuntimeError:
                pass

    async def _tick(self) -> None:
        while self.queue or self.reconcile_slots():
            await asyncio.sleep(2)
            self.pump()

    # ── running one job ──────────────────────────────────────────────────────────
    async def runner(self, jid: str) -> None:
        j, rt = self.jobs[jid], self.rt[jid]
        run_dir = enforce_isolation(state_dir() / "runs" / jid)
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        task_file = run_dir / "task.md"
        fd = os.open(task_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(rt["task"])
        j["out_dir"] = str(run_dir / "out")
        cmd = [CFG.launcher, "--project", os.path.basename(j["root"]) or "dsh", "--cwd", j["workdir"],
               "--model", j["model"], "--task-file", str(task_file), "--out-dir", j["out_dir"],
               "--timeout", str(j["timeout_s"]), "--wait-timeout", str(j["timeout_s"] + 30)]
        if j.get("ro_venv"):
            cmd += ["--ro-venv", j["ro_venv"]]
        proc = None
        waiter_killed = False
        communication = None
        try:
            if not rt.get("cancel_requested"):
                await self.stagger()
            if rt.get("cancel_requested"):
                j.update(status="cancelled", error="cancelled before launch")
                return
            # A queued directory may have been replaced with a credential-store alias.
            current = os.path.realpath(j["workdir"])
            if current != j["workdir"] or _workdir_error(current):
                j.update(status="failed", failure_kind="workdir_forbidden",
                         error="workdir changed or became protected before launch")
                return
            j["started_at"] = time.time()  # timeout counts from the real launch
            env = delegate_policy.child_env(child_env(), jid, chain_id=rt.get("chain_id"))
            lock_fds = tuple(fh.fileno() for fh in rt["locks"] or [])
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, env=env, start_new_session=True,
                pass_fds=lock_fds, umask=0o077)
            rt["proc"] = proc
            j["pid"] = proc.pid
            rt["groups"] = {proc.pid: _process_info(proc.pid)}
            pid_deadline = time.monotonic() + CFG.launch_timeout_s
            rt["pid_deadline"] = pid_deadline
            self.save()
            communication = asyncio.create_task(_wait_with_stderr(proc))

            async def read_stderr() -> bytes:
                try:
                    return await asyncio.wait_for(communication, timeout=TERM_WAIT_S + 1)
                except TimeoutError:
                    return b""

            rt["cancel_requested"] = rt.get("cancel_requested", False)
            deadline = time.monotonic() + j["timeout_s"] + CFG.kill_grace_s
            while True:
                self.capture_launcher(j, rt)
                # An error exit before launcher.pid means nothing started: do not wait out the deadline.
                # A signal death (negative rc) proves nothing, the pane command may still run.
                died = proc.returncode is not None and proc.returncode > 0 and not rt.get("launcher_identity")
                if died:
                    self.capture_launcher(j, rt)  # the file may have landed just before the exit
                    died = not rt.get("launcher_identity") and not rt.get("launcher_inspection_failed")
                    if died:
                        rt["pid_deadline"] = time.monotonic()
                if not rt.get("launcher_identity") and (died or time.monotonic() >= pid_deadline):
                    await self.stop_run(j, rt)
                    if rt.get("teardown_pending"):
                        return
                    werr = await read_stderr()
                    j.update(status="lost", error=_lost_error(proc.returncode, werr))
                    return
                if rt.get("launcher_identity") and not self.launcher_alive(rt):
                    # Let dsh-herdr.sh exit by itself first; only kill it if it hangs.
                    await asyncio.wait({communication}, timeout=WAITER_EXIT_GRACE_S)
                    waiter_killed = proc.returncode is None
                    await self.teardown_processes(j, rt)
                    if rt.get("teardown_pending"):
                        return
                    break
                if rt["cancel_requested"] or time.monotonic() >= deadline:
                    status = "cancelled" if rt["cancel_requested"] else "timeout"
                    await self.stop_run(j, rt)
                    if rt.get("teardown_pending"):
                        return
                    await read_stderr()
                    if rt.get("missing_launcher"):
                        status = "lost"
                    j.update(status=status, error="launcher.pid no apareció; run lost" if status == "lost" else status)
                    self.read_result(j, run_dir, force_status=status)
                    return
                await asyncio.sleep(0.05)
            await read_stderr()
            self.read_result(j, run_dir, rc=proc.returncode, waiter_killed=waiter_killed)
        except asyncio.CancelledError:
            if proc is not None:
                await self.stop_run(j, rt)
                if not rt.get("teardown_pending") and proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=TERM_WAIT_S + 1)
                    except TimeoutError:
                        rt["teardown_pending"] = True
            j["status"], j["error"] = "cancelled", "cancelled"
            raise
        except FileNotFoundError as e:
            j.update(status="failed", error=f"launcher no encontrado: {redacted_exception(e)}")
        except Exception as e:  # noqa: BLE001 - a job error must never kill the server
            j.update(status="failed", error=redacted_exception(e))
        finally:
            if proc is not None and not rt.get("teardown_confirmed"):
                await self.teardown_processes(j, rt)
            if communication is not None and not communication.done():
                communication.cancel()
                await asyncio.gather(communication, return_exceptions=True)
            j["finished_at"] = time.time()
            rt["task"] = ""
            try:
                (run_dir / "task.md").unlink()
            except OSError:
                pass

    def capture_launcher(self, j: dict, rt: dict) -> None:
        if rt.get("launcher_identity"):
            return
        rt["launcher_inspection_failed"] = False
        try:
            pid = int(_read_artifact(pathlib.Path(j["out_dir"]).parent, "launcher.pid", 32))
            if not 1 < pid < 2**31:
                return
            info = _process_info(pid)
            if info and not info[1]:
                pgid = os.getpgid(pid)
                rt.setdefault("groups", {})[pgid] = _process_info(pgid)
            rt["launcher_identity"] = (pid, info[0] if info else "exited")
            self.save()
        except (FileNotFoundError, ValueError, KeyError):
            pass
        except OSError:
            rt["launcher_inspection_failed"] = True

    def launcher_alive(self, rt: dict) -> bool:
        identity = rt.get("launcher_identity")
        if not identity:
            proc = rt.get("proc")
            return proc is not None and getattr(proc, "returncode", None) is None and not rt.get("teardown_confirmed")
        pid, started = identity
        try:
            info = _process_info(pid)
        except OSError:
            return True  # Unknown is not proof of teardown.
        return info is not None and info[0] == started and not info[1]

    def signal_launcher(self, rt: dict, sig: int) -> None:
        identity = rt.get("launcher_identity")
        if identity:
            try:
                info = _process_info(identity[0])
                if info is not None and info[0] == identity[1] and not info[1]:
                    os.kill(identity[0], sig)
            except OSError:
                pass

    def run_processes(self, j: dict, rt: dict) -> list[tuple[int, str, int]]:
        """Inspect all run groups plus escaped launchers/proxies; errors fail closed."""
        rows = []
        if sys.platform == "darwin":
            lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            size = lib.proc_listpids(1, 0, None, 0)
            if size <= 0:
                raise OSError("cannot enumerate processes")
            pids = (ctypes.c_int * (size // 4 + 1024))()
            count = lib.proc_listpids(1, 0, pids, ctypes.sizeof(pids))
            if count <= 0:
                raise OSError("cannot enumerate processes")
            libc = ctypes.CDLL(None, use_errno=True)
            for pid in pids[:count // 4]:
                if pid <= 1:
                    continue
                buf = ctypes.create_string_buffer(136)
                if lib.proc_pidinfo(pid, 3, 0, buf, len(buf)) != len(buf):
                    # Protected processes outside our child sessions are not inspectable.
                    continue
                pgid = int.from_bytes(buf.raw[100:104], sys.byteorder)
                if int.from_bytes(buf.raw[20:24], sys.byteorder) != os.getuid():
                    continue
                argv = ctypes.create_string_buffer(1024 * 1024)
                length = ctypes.c_size_t(len(argv))
                mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
                if libc.sysctl(mib, 3, argv, ctypes.byref(length), None, 0) != 0:
                    if pgid in rt.get("groups", {}):
                        info = _process_info(pid)
                        if info and not info[1]:
                            raise OSError("cannot inspect run process argv")
                    continue
                rows.append((pid, pgid, argv.raw[4:length.value].replace(b"\0", b" ").decode("utf-8", "replace")))
        else:
            for entry in pathlib.Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    if entry.stat().st_uid != os.getuid():
                        continue
                    fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                    rows.append((int(entry.name), int(fields[2]),
                                 (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")))
                except FileNotFoundError:
                    continue
        groups = set()
        for pgid, original in rt.get("groups", {}).items():
            current = _process_info(pgid)
            # A reused group leader belongs to a different run.
            if original and (current is None or current[0] == original[0]):
                groups.add(pgid)
        found = []
        for pid, pgid, command in rows:
            scoped = j["out_dir"] in command and any(
                name in command for name in ("dsh-run.sh", "dsh-herdr.sh", "gateway-proxy.py")
            )
            if pgid not in groups and not scoped:
                continue
            if pid == os.getpid() or pgid == os.getpgrp():
                continue
            info = _process_info(pid)
            if info and not info[1]:
                found.append((pid, info[0], pgid))
        return found

    def signal_run(self, j: dict, rt: dict, sig: int) -> None:
        members = self.run_processes(j, rt)
        signalled = set()
        for pid, started, pgid in members:
            info = _process_info(pid)
            if info is None or info[0] != started or info[1]:
                continue
            if os.getpgid(pid) != pgid:
                continue
            original = rt.get("groups", {}).get(pgid)
            leader = _process_info(pgid) if original else None
            group_matches = original and (leader is None or leader[0] == original[0])
            if group_matches and pgid not in signalled:
                try:
                    os.killpg(pgid, sig)
                    signalled.add(pgid)
                except ProcessLookupError:
                    pass
            else:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass

    async def teardown_processes(self, j: dict, rt: dict) -> None:
        rt["teardown_pending"] = True
        try:
            self.signal_launcher(rt, signal.SIGTERM)
            self.signal_run(j, rt, signal.SIGTERM)
            deadline = time.monotonic() + TERM_WAIT_S
            while self.run_processes(j, rt) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            self.signal_launcher(rt, signal.SIGKILL)
            self.signal_run(j, rt, signal.SIGKILL)
            deadline = time.monotonic() + TERM_WAIT_S + 1
            while self.run_processes(j, rt) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if (not self.run_processes(j, rt) and not rt.get("launcher_inspection_failed")
                    and (not rt.get("launcher_identity") or not self.launcher_alive(rt))):
                rt["teardown_pending"] = False
                rt["teardown_confirmed"] = True
        except (OSError, subprocess.SubprocessError):
            pass  # No proof of teardown: retain the slot.

    async def stop_run(self, j: dict, rt: dict) -> None:
        rt["teardown_pending"] = True
        out = pathlib.Path(enforce_isolation(j["out_dir"]))
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(out / "cancel", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        deadline = time.monotonic() + CANCEL_WAIT_S if rt.get("launcher_identity") else time.monotonic()
        pid_deadline = rt.get("pid_deadline", time.monotonic() + CFG.launch_timeout_s)
        while time.monotonic() < deadline or (not rt.get("launcher_identity") and time.monotonic() < pid_deadline):
            self.capture_launcher(j, rt)
            if rt.get("launcher_identity") and not self.launcher_alive(rt):
                break
            waiter = rt.get("proc")
            if (waiter is not None and (waiter.returncode or 0) > 0 and not rt.get("launcher_identity")
                    and not rt.get("launcher_inspection_failed")):
                break  # It failed on its own before any pid: nothing left to wait for.
            await asyncio.sleep(0.05)
        rt["missing_launcher"] = not rt.get("launcher_identity")
        await self.teardown_processes(j, rt)

    def read_result(self, j: dict, run_dir: pathlib.Path, rc: int | None = None,
                    force_status: str | None = None, waiter_killed: bool = False) -> None:
        j["exit_code"] = rc
        res = None
        try:
            res = json.loads(_read_artifact(run_dir, "result.json", MAX_RESULT_BYTES))
        except (OSError, ValueError, RecursionError):
            pass
        if not _valid_result(res):
            if force_status:
                return
            j["status"] = "failed"
            j["error"] = f"launcher salió con rc={rc} y sin result.json válido y privado"
            return
        j["final_response"] = res.get("summary") if isinstance(res.get("summary"), str) else None
        j["diff_stat"] = res.get("diff_stat") if isinstance(res.get("diff_stat"), (str, dict, list)) else None
        j["tokens"] = res.get("tokens") if isinstance(res.get("tokens"), (int, dict)) else None
        j["wall_s"] = res.get("wall_s") if isinstance(res.get("wall_s"), (int, float)) else None
        if isinstance(res.get("rc"), int):
            j["exit_code"] = res["rc"]
        if force_status:
            return
        st = res.get("status")
        # result.json is written last and atomically: "ok" is the source of truth. The launcher's own rc
        # only vetoes it when dsh-herdr.sh exited by itself with an error; a waiter we had to kill
        # (negative rc) after the result was already on disk does not.
        if st == "ok" and isinstance(res.get("rc"), int) and res["rc"] != 0:
            j.update(status="failed", failure_kind="nonzero_rc", error=f"dsh status=ok but dsh rc={res['rc']}")
        elif st == "ok" and (rc == 0 or waiter_killed):
            j["status"] = "done"
        elif st == "rejected":
            # The launcher blocked the patch export: keep its reason, summary and tokens.
            reason = res.get("error")
            reason = safe_text(reason, 200) if isinstance(reason, str) and reason else "patch export rejected"
            j.update(status="failed", failure_kind="export_rejected", error=f"dsh rejected the run: {reason}")
        elif st == "cancelled":
            j["status"], j["error"] = "cancelled", "dsh reportó cancelled"
        elif st == "timeout":
            j["status"], j["error"] = "timeout", "dsh reportó timeout"
        else:
            j["status"] = "failed"
            dsh_rc = res["rc"] if isinstance(res.get("rc"), int) else None
            status = st if st in ("ok", "failed", "error", "lost") else "unknown"
            j["error"] = f"dsh status={status!r} dsh rc={dsh_rc}; launcher rc={rc}"

    # ── poll / cancel ────────────────────────────────────────────────────────────────
    async def poll(self, ids) -> dict:
        if (off := disabled()):
            return off
        self.ensure_loaded()
        if not isinstance(ids, list):
            return {"success": False, "error": "ids debe ser una lista"}
        remote = self.remote_views([i for i in ids if isinstance(i, str) and i not in self.jobs])
        out = []
        for jid in ids:
            j = self.jobs.get(jid) if isinstance(jid, str) else None
            out.append(self.view(self.visible_job(j)) if j else (remote.get(jid) or {"id": jid, "status": "unknown"}))
        return {"jobs": out, "max_concurrent": CFG.max_concurrent}

    async def cancel(self, jid) -> dict:
        if (off := disabled()):
            return off
        self.ensure_loaded()
        j = self.jobs.get(jid) if isinstance(jid, str) else None
        if j is None:
            return {"id": jid, "status": "unknown"}
        if j["status"] == "queued":
            try:
                self.queue.remove(jid)
            except ValueError:
                pass
            j.update(status="cancelled", error="cancelled", finished_at=time.time())
            self.save()
            self.pump()
        elif j["status"] == "running":
            atask = self.rt[jid].get("atask")
            if atask is not None:
                self.rt[jid]["cancel_requested"] = True
                await asyncio.shield(atask)
        return self.view(j)

    def kill_all(self) -> None:
        for jid, rt in list(self.rt.items()):
            if rt.get("proc") is not None:
                try:
                    self.signal_launcher(rt, signal.SIGKILL)
                    self.signal_run(self.jobs[jid], rt, signal.SIGKILL)
                except (OSError, subprocess.SubprocessError):
                    pass


JOBS = DshJobs()
