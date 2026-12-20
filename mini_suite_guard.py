"""Install the Mac mini test-runner hooks in delegated environments."""
import os
import pwd
import sys
from pathlib import Path

GUARDS_DIR = Path(__file__).resolve().parent / "guards"
NODE_GUARD = GUARDS_DIR / "node" / "refuse-test-runners.cjs"
PYTHON_GUARD_DIR = GUARDS_DIR / "python"


def enabled() -> bool:
    return os.environ.get("DELEGATE_MINI_SUITE_GUARD") == "1"


def override_path() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "mini-heavy-ok"


_WARNED = False


def guards_available() -> bool:
    return (NODE_GUARD.is_file() and os.access(NODE_GUARD, os.R_OK)
            and (PYTHON_GUARD_DIR / "sitecustomize.py").is_file()
            and os.access(PYTHON_GUARD_DIR / "sitecustomize.py", os.R_OK))


def _warn_once() -> None:
    global _WARNED
    if not _WARNED:
        _WARNED = True
        print(f"mini-suite-guard: guard files missing or unreadable under {GUARDS_DIR}; "
              "delegated jobs run WITHOUT the guard", file=sys.stderr)


def guard_env(env: dict[str, str]) -> dict[str, str]:
    if not enabled():
        return env

    if not guards_available():
        # A --require of a missing file aborts every Node process: fail open, say it once.
        _warn_once()
        return env

    # NODE_OPTIONS parses double quotes and backslash escapes inside them.
    node_guard = str(NODE_GUARD)
    if any(char.isspace() or char in '"\\' for char in node_guard):
        node_guard = '"' + node_guard.replace("\\", "\\\\").replace('"', '\\"') + '"'
    node_options = env.get("NODE_OPTIONS", "")
    python_path = env.get("PYTHONPATH", "")
    return env | {
        "NODE_OPTIONS": " ".join(filter(None, (node_options, f"--require={node_guard}"))),
        "PYTHONPATH": os.pathsep.join(filter(None, (str(PYTHON_GUARD_DIR), python_path))),
        "DELEGATE_MINI_SUITE_GUARD": "1",
    }
