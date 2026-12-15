"""One window per database, held where the lock can be trusted.

XtalFlow has no guard against being opened twice. Two windows of one account
write one SQLite database, and at this beamline that database is on NFS -
``dps005-data:/data``, every home folder - where SQLite's own documentation
puts network filesystems on the list of ways to corrupt a database file,
because the advisory locks it relies on are so often broken there. The two
windows have not met yet. That is luck, and SQLite corruption is quiet: it is
found the next time the file is opened, not when it is caused.

So the lock is not kept beside the database. A lock on the filesystem whose
locking is the problem is the one place it must not be: it stalls when the
share stalls, or it is silently not held, and a lock nobody can trust is
worse than no lock, because it is believed. It is kept on a local filesystem
instead, named after the database it stands for.

``flock`` and not a file holding a process id: the kernel drops it when the
process dies, however it dies. Two viewers were force-killed on this beamline
in one week, and neither left anything behind that somebody has to know to
delete.

What this does not catch: the database is on a share, so one account could
open it from two machines, and a lock on one machine's disk cannot see the
other. Everything here has run on anode7 - 467 log lines, one install - and
step two of this work puts the database on local disk, where one machine is
the whole truth. Until then that hole is open and known.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import socket
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

__all__ = ["AlreadyOpen", "SingleInstanceLock", "lock_folder"]


@dataclass(frozen=True)
class AlreadyOpen:
    """Who is holding the database, as far as the lock file says.

    ``host`` and ``pid`` are empty when the holder had not written its note
    yet - it takes the lock first and describes itself after, so there is a
    moment where the file is empty. Empty is reported as empty rather than
    guessed at: the refusal is true either way, and only the detail is
    missing.
    """

    lock_path: Path
    host: str = ""
    pid: str = ""
    since: str = ""

    def sentence(self) -> str:
        """Why this window will not open, for somebody who sees no terminal."""
        who = ""
        if self.host and self.pid:
            who = f" ({self.host}, process {self.pid}"
            who += f", since {self.since})" if self.since else ")"
        return (
            f"XtalFlow is already open on this computer{who}. Two windows "
            f"writing one database can damage it, so this one will not open. "
            f"Use the window that is already running."
        )


def lock_folder() -> Path:
    """A local folder for this account's locks, made if it is not there.

    ``/dev/shm`` first, where there is one: it is cleared by a reboot, so a
    lock can never outlive the machine that took it, and it is on no share.
    The system temporary folder otherwise - a Mac has no ``/dev/shm``.

    Per account and 0700, because every account on this beamline runs its own
    XtalFlow and one must not be able to hold another's lock or read where it
    is running.
    """
    for base in (Path("/dev/shm"), Path(tempfile.gettempdir())):
        if not base.is_dir():
            continue
        folder = base / f"xtalflow-{os.getuid()}"
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            continue
        if os.access(folder, os.W_OK):
            return folder
    raise OSError("no local folder to keep a lock in")


class SingleInstanceLock:
    """An exclusive claim on one database, for the life of this process."""

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)
        # Named after the database and not after the application: a session
        # opened with --review-db on another file is a different database and
        # must not be refused because the usual one is open.
        resolved = os.path.realpath(self.database_path)
        digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
        self.lock_path = lock_folder() / f"{digest}.lock"
        self._handle: int | None = None

    def acquire(self) -> AlreadyOpen | None:
        """Take the lock, or say who has it. None means it is ours."""
        handle = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = self._holder()
            os.close(handle)
            return holder
        self._handle = handle
        note = (
            f"{socket.gethostname()} {os.getpid()} "
            f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
        )
        try:
            os.ftruncate(handle, 0)
            os.write(handle, note.encode("utf-8"))
            os.fsync(handle)
        except OSError:
            # The lock is held, which is the whole job. A note nobody could
            # write only costs the next window its detail.
            pass
        return None

    def _holder(self) -> AlreadyOpen:
        try:
            with open(self.lock_path, encoding="utf-8") as stream:
                parts = stream.read().split()
        except OSError:
            parts = []
        host, pid, since = (parts + ["", "", ""])[:3]
        return AlreadyOpen(self.lock_path, host, pid, since)

    def release(self) -> None:
        """Give the lock up. The kernel does this too, if we never get here."""
        if self._handle is not None:
            os.close(self._handle)
            self._handle = None

    def __enter__(self) -> SingleInstanceLock:
        return self

    def __exit__(self, *_exception: object) -> None:
        self.release()
