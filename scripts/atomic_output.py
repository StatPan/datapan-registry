"""Crash-safe local output on Linux. Writers serialize on the parent directory."""
import ctypes
import fcntl
import os
import re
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


CATALOGUE_REPORTS = {"evidence.json", "promotion-diff.json", "holds.md", "release-diff-stat.txt",
                     "release-diff-numstat.txt", "release-sha256.txt", "candidate.registry.json"}


def publish_catalogue(target: Path, reports: dict[str, bytes]) -> None:
    """Switch one complete report set, retaining the workflow's resumable inputs."""
    core = {"evidence.json", "promotion-diff.json", "holds.md"}
    candidate = {"candidate.registry.json"}
    groups = (candidate | {"evidence.json"}, core, core | candidate,
              CATALOGUE_REPORTS - candidate, CATALOGUE_REPORTS)
    if (not target.name or target.name == ".." or reports.keys() not in groups
            or target.resolve() in (Path.cwd(), *Path.cwd().parents)):
        raise ValueError("invalid catalogue output")
    stage = target.with_name(f".{target.name}.datapan-stage")
    partials = {temporary_name(name) for name in CATALOGUE_REPORTS}

    def entries(root):
        if root.is_symlink() or not root.is_dir():
            raise ValueError("invalid catalogue directory")
        for path in root.iterdir():
            if path.name == "details" and not path.is_symlink() and path.is_dir():
                for detail in path.iterdir():
                    if detail.is_symlink() or not detail.is_file():
                        raise ValueError("invalid detail file")
                    yield detail.relative_to(root)
            elif path.is_symlink() or not path.is_file() or path.name == "details":
                raise ValueError("unexpected catalogue entry")
            else:
                yield Path(path.name)

    def owned(path):
        # On resume, checkpoints can advance and content-addressed details can
        # be pruned before the next exchange. Only these names may lose a link.
        mutable = {"checkpoint.json", "previous-checkpoint.json", "detail-rotation.json",
                   "detail-rotation-cursor.jsonl"}
        if str(path) in CATALOGUE_REPORTS | partials | mutable or re.fullmatch(r"details/[0-9a-f]{64}\.json", str(path)):
            return True
        original = target / path
        return original.exists() and (stage / path).samefile(original)

    def cleanup():
        if not stage.exists() and not stage.is_symlink():
            return
        paths = list(entries(stage))
        # Never delete an unrelated file in a pre-existing staging directory.
        for path in paths:
            if not owned(path):
                raise ValueError("unowned catalogue staging entry")
        for path in paths:
            (stage / path).unlink()
        if (stage / "details").exists():
            (stage / "details").rmdir()
        stage.rmdir()

    target.parent.mkdir(parents=True, exist_ok=True)
    with locked_directory(target.parent) as parent:
        paths = list(entries(target)) if target.exists() or target.is_symlink() else []
        cleanup()
        stage.mkdir(mode=target.stat().st_mode & 0o777 if target.exists() else 0o755)
        try:
            if (target / "details").exists():
                (stage / "details").mkdir()
            for path in paths:
                if str(path) not in CATALOGUE_REPORTS | partials:
                    os.link(target / path, stage / path, follow_symlinks=False)
            if (stage / "details").exists():
                with locked_directory(stage / "details") as details:
                    os.fsync(details)
            for name, raw in reports.items():
                atomic_write(stage / name, raw)
            activate_directory(stage, target)
            os.fsync(parent)
        finally:
            cleanup()
