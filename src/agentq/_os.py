"""Operating-system differences: file locks, process trees and detached processes."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

WINDOWS = os.name == "nt"

if WINDOWS:
    import msvcrt

    import psutil
else:
    import fcntl


@contextmanager
def file_lock(path: Path):
    """Hold an exclusive lock on a file, waiting as long as needed."""
    with open(path, "a+b") as f:
        if not WINDOWS:
            fcntl.flock(f, fcntl.LOCK_EX)  # released when the file is closed
            yield
            return
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.02)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def retry_sharing(fn):
    """Retry for a moment: Windows refuses to read or replace a file another process has open."""
    for _ in range(100 if WINDOWS else 0):
        try:
            return fn()
        except PermissionError:
            time.sleep(0.02)
    return fn()


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if WINDOWS:  # os.kill(pid, 0) is not a harmless check on Windows
        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_tree(pid: int, force: bool = False) -> None:
    """Stop a process and everything it started. Windows always stops them forcibly."""
    if not WINDOWS:
        try:
            os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
        except OSError:
            pass
        return
    try:
        parent = psutil.Process(pid)
        procs = [*parent.children(recursive=True), parent]
    except psutil.Error:
        return
    for p in procs:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(procs, timeout=5)


def agent_popen_args() -> dict:
    """Give the agent its own process group, without a console window on Windows."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def spawn_detached(cmd: list[str], stderr) -> None:
    """Start a background process that does not depend on this one."""
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr, **agent_popen_args())
    if WINDOWS:
        try:
            # Leave the MCP client's job object, if it allows that, so the job outlives the client
            subprocess.Popen(cmd, **{**kw, "creationflags": kw["creationflags"] | subprocess.CREATE_BREAKAWAY_FROM_JOB})
            return
        except OSError:
            pass
    subprocess.Popen(cmd, **kw)
