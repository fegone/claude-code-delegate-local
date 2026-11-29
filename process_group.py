"""Run a command under a supervisor that owns the process group it signals."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import os
import selectors
import signal
import subprocess
import sys


class ManagedProcess:
    def __init__(self, process, control, status):
        self._process = process
        self._control = control
        self._status = status
        self._returncode = None
        self.pid = process.pid
        self.stdout = process.stdout
        self.stderr = process.stderr

    def kill(self):
        # EOF asks the live group leader to kill its own group. No numeric PID
        # from the parent's process table is used, even after exit or a retry.
        self._control.close()

    @property
    def returncode(self):
        supervisor_code = self._process.returncode
        if supervisor_code is not None and self._returncode is None:
            self._control.close()
            with self._status as status:
                raw = status.read(4)
            self._returncode = int.from_bytes(raw, "big", signed=True) if len(raw) == 4 else supervisor_code
        return self._returncode

    async def wait(self):
        await self._process.wait()
        return self.returncode


async def start_managed_process(*argv, cwd_fd=None, stdin=None, **kwargs):
    """Start a private session. Closing the control pipe also covers parent exit."""
    with ExitStack() as setup, ExitStack() as child_fds:
        control_read, control_write = os.pipe()
        child_fds.callback(os.close, control_read)
        control = os.fdopen(control_write, "wb", buffering=0)
        setup.callback(control.close)
        status_read, status_write = os.pipe()
        child_fds.callback(os.close, status_write)
        status = os.fdopen(status_read, "rb", buffering=0)
        setup.callback(status.close)
        pass_fds = [control_read, status_write]
        if cwd_fd is not None:
            cwd_fd = os.dup(cwd_fd)
            pass_fds.append(cwd_fd)
            child_fds.callback(os.close, cwd_fd)
        # The caller may close its descriptor immediately if cancelled during spawn.
        if stdin is not None and stdin != asyncio.subprocess.DEVNULL:
            stdin = os.dup(stdin if isinstance(stdin, int) else stdin.fileno())
            child_fds.callback(os.close, stdin)
        startup_fds = child_fds.pop_all()

        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", os.path.abspath(__file__),
            str(control_read), str(status_write), str(cwd_fd if cwd_fd is not None else -1),
            *argv, stdin=stdin, pass_fds=tuple(pass_fds), start_new_session=True, **kwargs,
        ))
        # Also close inherited descriptors if the event loop cancels spawn
        # before the subprocess coroutine starts.
        spawn.add_done_callback(lambda _: startup_fds.close())
        try:
            process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            spawn.add_done_callback(_consume_spawn_result)
            raise
        setup.pop_all()
        return ManagedProcess(process, control, status)


def _consume_spawn_result(task):
    if not task.cancelled():
        task.exception()


def _supervise(control_fd, status_fd, cwd_fd, argv):
    """The supervisor stays in the group through SIGKILL, anchoring its PGID."""
    group = os.getpid()
    if os.getpgrp() != group:
        raise RuntimeError("supervisor must lead its own process group")
    try:
        if cwd_fd >= 0:
            os.fchdir(cwd_fd)
            os.close(cwd_fd)
        with selectors.DefaultSelector() as selector:
            selector.register(control_fd, selectors.EVENT_READ)
            if selector.select(0):
                return
            try:
                child = subprocess.Popen(argv)
            except OSError as exc:
                print(f"process launch failed: {exc.__class__.__name__}", file=sys.stderr, flush=True)
                code = 127
            else:
                while (code := child.poll()) is None:
                    if selector.select(0.05):
                        return
            os.write(status_fd, code.to_bytes(4, "big", signed=True))
    finally:
        os.killpg(group, signal.SIGKILL)


if __name__ == "__main__":
    _supervise(*map(int, sys.argv[1:4]), sys.argv[4:])
