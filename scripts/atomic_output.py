"""Crash-safe local output on Linux. Writers serialize on the parent directory."""
import ctypes
import fcntl
import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def locked_directory(directory: Path):
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def temporary_name(name: str) -> str:
    return f".{name}.datapan-partial"


def atomic_write(path: Path, content: bytes) -> None:
    with locked_directory(path.parent) as directory:
        temp = path.with_name(temporary_name(path.name))
        if any(p.is_symlink() or (p.exists() and not p.is_file()) for p in (path, temp)):
            raise ValueError("expected regular output and temporary files")
        # Reserved exclusively for this output; a previous process may have died.
        temp.unlink(missing_ok=True)
        with temp.open("xb") as stream:
            try:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temp, path)
                os.fsync(directory)
            finally:
                temp.unlink(missing_ok=True)


def activate_directory(stage: Path, target: Path) -> None:
    if not target.exists():
        os.replace(stage, target)
        return
    # POSIX replace cannot overwrite a populated directory. Never fall back to
    # two renames, which would leave a missing generation after a crash.
    exchange = ctypes.CDLL(None, use_errno=True).renameat2
    exchange.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    at_fdcwd, rename_exchange = -100, 2
    if exchange(at_fdcwd, os.fsencode(stage), at_fdcwd, os.fsencode(target), rename_exchange):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
