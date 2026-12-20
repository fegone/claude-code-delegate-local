"""Shared admission and worker metadata for delegation chains."""
from __future__ import annotations

import fcntl
import os
import re
import stat
import tempfile
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import mini_suite_guard
from delegate_state import IsolationViolation, enforce_isolation, workdir_forbidden

_CHAIN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SERVER_CHAIN_ID = uuid.uuid4().hex
_chain = ContextVar("delegate_chain_id", default=None)
_CREDENTIAL_DIRS = (".ssh", ".gnupg", ".aws", ".config", ".claude", ".codex", "Library")


def _nonnegative_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, default))
        if value >= 0:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be a nonnegative integer")


def nested_allowed() -> bool:
    return os.getenv("DELEGATE_ALLOW_NESTED") == "1"


def worker_mcp_disabled() -> bool:
    worker = os.getenv("DELEGATE_ROLE") == "worker" or _nonnegative_int("DELEGATE_DEPTH", 0) > 0
    return worker and not nested_allowed()


def check_submission() -> None:
    depth = _nonnegative_int("DELEGATE_DEPTH", 0)
    if not depth and os.getenv("DELEGATE_ROLE") == "worker":
        raise ValueError("delegate worker depth is missing or zero")
    if depth >= _nonnegative_int("DELEGATE_MAX_DEPTH", 1) or (depth and not nested_allowed()):
        raise ValueError("delegate depth limit reached; nested delegation is disabled or exhausted")
    if depth and not os.getenv("DELEGATE_CHAIN_ID"):
        raise ValueError("delegate chain id is required at worker depth")


def current_chain_id() -> str:
    value = _chain.get() or os.getenv("DELEGATE_CHAIN_ID")
    if value is None:
        if _nonnegative_int("DELEGATE_DEPTH", 0):
            raise ValueError("delegate chain id is required at worker depth")
        return _SERVER_CHAIN_ID
    if not _CHAIN_ID.fullmatch(value):
        raise ValueError("invalid DELEGATE_CHAIN_ID")
    return value


@contextmanager
def chain_scope(value: str):
    token = _chain.set(value)
    try:
        yield
    finally:
        _chain.reset(token)


def chain_state_dir() -> Path:
    override = os.getenv("DELEGATE_CHAIN_STATE_DIR")
    base = Path(override) if override else Path.home() / ".delegate-chains"
    return Path(enforce_isolation(base.absolute()))


def reserve_jobs(count: int, *, chain_id: str | None = None) -> str:
    """Atomically charge admitted jobs against the shared chain, including retries."""
    check_submission()
    value = chain_id if chain_id is not None else current_chain_id()
    if not _CHAIN_ID.fullmatch(value):
        raise ValueError("invalid DELEGATE_CHAIN_ID")
    if type(count) is not int or count <= 0:
        raise ValueError("chain reservation must be a positive job count")
    limit = _nonnegative_int("DELEGATE_CHAIN_BUDGET", 64)
    if count > limit:
        raise ValueError("delegate chain job budget exhausted")
    try:
        base = chain_state_dir()
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = base.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("chain state directory must be private")
        ledger = base / f"{value}.count"
        lock = os.open(base / f"{value}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(lock, "rb") as owner:
            _require_private_file(owner.fileno())
            fcntl.flock(owner, fcntl.LOCK_EX)
            try:
                fd = os.open(ledger, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                used = 0
            else:
                with os.fdopen(fd, "rb") as file:
                    _require_private_file(file.fileno())
                    raw = file.read(64)
                if not raw.isdigit() or len(raw) == 64:
                    raise OSError("invalid chain counter")
                used = int(raw)
            if used + count > limit:
                raise ValueError("delegate chain job budget exhausted")
            fd, temporary = tempfile.mkstemp(dir=base, prefix=".count-")
            try:
                with os.fdopen(fd, "w", encoding="ascii") as file:
                    file.write(str(used + count))
                os.replace(temporary, ledger)
            finally:
                Path(temporary).unlink(missing_ok=True)
    except (OSError, IsolationViolation) as exc:
        raise ValueError("delegate chain budget storage unavailable") from exc
    return value


def _require_private_file(fd: int) -> None:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise OSError("chain state file must be private")


def child_env(env: dict[str, str], job_id: str | None = None, *, chain_id: str | None = None) -> dict[str, str]:
    """Add trusted chain markers to a provider's independently allowlisted environment."""
    markers = {
        "DELEGATE_ROLE": "worker",
        "DELEGATE_DEPTH": str(_nonnegative_int("DELEGATE_DEPTH", 0) + 1),
        "DELEGATE_MAX_DEPTH": str(_nonnegative_int("DELEGATE_MAX_DEPTH", 1)),
        "DELEGATE_CHAIN_BUDGET": str(_nonnegative_int("DELEGATE_CHAIN_BUDGET", 64)),
        "DELEGATE_CHAIN_STATE_DIR": str(chain_state_dir()),
        "DELEGATE_ALLOW_NESTED": "1" if nested_allowed() else "0",
        "DELEGATE_CHAIN_ID": chain_id if chain_id is not None else current_chain_id(),
        "DELEGATE_PARENT_JOB_ID": job_id or f"run-{uuid.uuid4().hex[:12]}",
    }
    return mini_suite_guard.guard_env(env | markers)


def validate_claude_workdir(workdir: str, *, write: bool = False) -> str:
    if not isinstance(workdir, str) or "\0" in workdir or not os.path.isabs(workdir):
        raise ValueError("Claude workdir must be an absolute directory")
    home = Path.home().resolve()
    try:
        path = Path(workdir).resolve(strict=True)
        protected = [home / name for name in _CREDENTIAL_DIRS]
        if (not path.is_dir() or path == home or path in home.parents
                or any(path.is_relative_to(root.resolve()) or path.is_relative_to(root) for root in protected)
                or workdir_forbidden(path)):
            raise ValueError("Claude workdir is forbidden")
        root = os.getenv("DELEGATE_ALLOWED_ROOT")
        if write and not root:
            raise ValueError("Claude writes require DELEGATE_ALLOWED_ROOT")
        if root is not None:
            allowed = Path(root)
            if not allowed.is_absolute() or not path.is_relative_to(allowed.resolve(strict=True)):
                raise ValueError("Claude workdir is outside DELEGATE_ALLOWED_ROOT")
    except (OSError, RuntimeError) as exc:
        raise ValueError("Claude workdir could not be resolved") from exc
    return str(path)
