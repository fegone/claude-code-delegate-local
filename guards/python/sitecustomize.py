"""Refuse pytest at interpreter startup on the Mac mini."""
import os
import sys

_RUNNERS = {"pytest", "py.test"}
_MESSAGE = (
    b"mini-suite-guard: test suites do not run on the Mac mini. "
    b"Use: suite-dispatch --mem 12G <repo> -- <command>  (or CI). "
    b"Override only by Felix: touch ~/.claude/mini-heavy-ok\n"
)


def _runs_pytest():
    orig_argv = getattr(sys, "orig_argv", None)
    if orig_argv is None:
        return bool(sys.argv) and os.path.basename(sys.argv[0]) in _RUNNERS

    args = iter(orig_argv[1:])
    for arg in args:
        if arg == "-":
            return False
        if arg == "--":
            return os.path.basename(next(args, "")) in _RUNNERS
        if not arg.startswith("-"):
            return os.path.basename(arg) in _RUNNERS
        if arg == "--check-hash-based-pycs":
            next(args, None)
            continue
        if arg.startswith("--"):
            continue
        for index, option in enumerate(arg[1:], start=2):
            if option == "c":
                return False
            if option == "m":
                return (arg[index:] or next(args, "")) in _RUNNERS
            if option in ("W", "X"):
                if not arg[index:]:
                    next(args, None)
                break
    return False


def _locally_allowed():
    import pwd
    import stat
    import time

    try:
        # Worker jails can replace HOME. Use the account home for both exceptions.
        home = pwd.getpwuid(os.getuid()).pw_dir
        crm = os.path.realpath(os.path.join(home, "develop", "NeolaDental", "call-crm"))
        cwd = os.path.realpath(os.getcwd())
        if cwd == crm or cwd.startswith(crm + os.sep):
            return True

        marker = os.stat(os.path.join(home, ".claude", "mini-heavy-ok"))
        age = time.time() - marker.st_mtime
        return stat.S_ISREG(marker.st_mode) and 0 <= age < 4 * 60 * 60
    except (KeyError, OSError):
        return False


try:
    if (os.uname().nodename.split(".")[0].lower().startswith("mac-mini-2")
            and _runs_pytest() and not _locally_allowed()):
        try:
            os.write(2, _MESSAGE)
        finally:
            os._exit(3)
except Exception:
    pass



def _chain_next_sitecustomize():
    """Run the next sitecustomize on sys.path (Homebrew Python ships one that fixes its prefixes)."""
    import importlib.util

    here = os.path.dirname(os.path.abspath(__file__))
    for entry in sys.path:
        if not entry or os.path.abspath(entry) == here:
            continue
        candidate = os.path.join(entry, "sitecustomize.py")
        if os.path.isfile(candidate):
            spec = importlib.util.spec_from_file_location("_chained_sitecustomize", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return


try:
    _chain_next_sitecustomize()
except Exception:
    pass
