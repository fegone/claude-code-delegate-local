"""Install the Mac mini test-runner hooks in delegated environments."""
import os
import pwd
from pathlib import Path

GUARDS_DIR = Path(__file__).resolve().parent / "guards"
NODE_GUARD = GUARDS_DIR / "node" / "refuse-test-runners.cjs"
PYTHON_GUARD_DIR = GUARDS_DIR / "python"


def enabled() -> bool:
    return os.environ.get("DELEGATE_MINI_SUITE_GUARD") == "1"


def override_path() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "mini-heavy-ok"


def guard_env(env: dict[str, str]) -> dict[str, str]:
    if not enabled():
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
