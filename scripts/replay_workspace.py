"""Own disposable replay storage and bound independent local replay owners.

Only outer test fixtures and regeneration take slots. Their generator children
are part of the same replay, not new owners. Nested fixtures in the same main
thread reuse the outer slot. CI keeps its existing scheduling.

SIGINT/SIGTERM/SIGHUP unwind owned resources. SIGKILL, a host crash, or a child
that detaches its own session can leave scratch behind; there is no scavenger.
The OS releases flock locks when their last descriptor closes. Never unlink the
slot files: another process might still have the same inode open.
"""

from __future__ import annotations

import atexit
import errno
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from contextlib import ExitStack, contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # non-POSIX: keep cleanup and checks, without host locking
    fcntl = None


_depth = 0
_defer = 0
_pending_signal: int | None = None


class ReplayInterrupted(KeyboardInterrupt):
    def __init__(self, signum: int) -> None:
        super().__init__(f"replay interrupted by {signal.Signals(signum).name}")
        self.signum = signum


@contextmanager
def _defer_interruptions():
    """Close the gap between allocation and registering its cleanup."""
    global _defer, _pending_signal
    _defer += 1
    try:
        yield
    finally:
        _defer -= 1
        if not _defer and _pending_signal is not None:
            signum, _pending_signal = _pending_signal, None
            raise ReplayInterrupted(signum)


@contextmanager
def _interruptible():
    interrupted = False

    def interrupt(signum, _frame):
        nonlocal interrupted
        global _pending_signal
        # Let the first signal unwind; a repeated signal must not interrupt
        # cleanup or release the slot while a child is still being reaped.
        if not interrupted:
            interrupted = True
            if _defer:
                _pending_signal = signum
            else:
                raise ReplayInterrupted(signum)

    with ExitStack() as restore:
        for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
            if sig is None:
                continue
            old = signal.getsignal(sig)
            if old != signal.SIG_IGN:
                restore.callback(signal.signal, sig, old)
                signal.signal(sig, interrupt)
        yield


def _slot_directory() -> Path:
    # Do not use TMPDIR: independent worktrees may use different scratch roots.
    return Path("/tmp") / f"datapan-registry-replay-{os.getuid()}"


@contextmanager
def _local_slot():
    if os.environ.get("CI", "").lower() in {"true", "1"} or os.environ.get("GITHUB_ACTIONS") == "true":
        yield
        return
    if fcntl is None:
        warnings.warn("local Registry replay slots require POSIX flock; continuing without a slot", RuntimeWarning)
        yield
        return

    directory = _slot_directory()
    directory.mkdir(mode=0o700, exist_ok=True)
    with ExitStack() as files:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        files.callback(os.close, directory_fd)
        owner = os.fstat(directory_fd)
        if owner.st_uid != os.getuid() or stat.S_IMODE(owner.st_mode) != 0o700:
            raise PermissionError(f"expected private, user-owned Registry replay slot directory: {directory}")
        slots = []
        for number in range(2):
            fd = os.open(
                f"slot-{number}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600, dir_fd=directory_fd,
            )
            files.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"expected a regular Registry replay slot file in {directory}")
            slots.append(fd)
        waiting = False
        while True:
            for fd in slots:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise
                else:
                    yield
                    return
            if not waiting:
                print("Waiting for a local Registry replay slot (limit: 2)", file=sys.stderr, flush=True)
                waiting = True
            time.sleep(0.1)


@contextmanager
def replay_slot():
    """Acquire before allocation; hold through cleanup, including nested work."""
    global _depth
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("own Registry replay slots from the main thread")
    if _depth:
        yield
        return
    with _interruptible(), _local_slot():
        _depth = 1
        try:
            yield
        finally:
            _depth = 0


@contextmanager
def replay_workspace(*, prefix: str, dir: Path | None = None):
    with replay_slot():
        scratch = None
        try:
            with _defer_interruptions():
                scratch = tempfile.TemporaryDirectory(prefix=prefix, dir=dir)
            yield Path(scratch.name)
        finally:
            if scratch is not None:
                with _defer_interruptions():
                    scratch.cleanup()


def enter_fixture(add_cleanup, context):
    """Register before setup; unittest can bypass cleanups on KeyboardInterrupt."""
    stack = ExitStack()

    def cleanup():
        with _defer_interruptions():
            atexit.unregister(cleanup)
            stack.close()

    add_cleanup(cleanup)
    atexit.register(cleanup)
    try:
        return stack.enter_context(context)
    except BaseException:
        cleanup()
        raise


@contextmanager
def replay_child(command, **kwargs):
    """Stop and reap an interrupted child before its workspace is removed."""
    if os.name == "posix":
        kwargs["start_new_session"] = True
    with ExitStack() as resources:
        def stop(child):
            with _defer_interruptions():
                if os.name == "posix":
                    # A reaped leader can still have group members. A live
                    # process at a reaped leader's PID is not ours; do not
                    # signal that ID if it has already been reused.
                    try:
                        if child.returncode is not None:
                            try:
                                os.getpgid(child.pid)
                            except ProcessLookupError:
                                pass
                            else:
                                return
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                elif child.returncode is None:
                    child.kill()
                child.wait()

        with _defer_interruptions():
            child = resources.enter_context(subprocess.Popen(command, **kwargs))
            resources.callback(stop, child)
        yield child


def run_replay(command, *, check=False, capture_output=False, **kwargs):
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with replay_child(command, **kwargs) as child:
        stdout, stderr = child.communicate()
        result = subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result
