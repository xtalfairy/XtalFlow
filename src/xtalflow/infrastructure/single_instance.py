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

What this does not catch, and nothing on a filesystem can: if the lock file
is deleted while a window holds it, the next window makes a new file and
takes a lock of its own, and each believes it is alone. The holder's lock is
on an inode no name leads to any more, and no stat can see that from
outside. The only protection is to keep the file where nothing deletes it -
which is why it is not in /dev/shm, where systemd can take a user's shared
memory away at logout. See ``local_storage``.

Nor does it catch: the database is on a share, so one account could
open it from two machines, and a lock on one machine's disk cannot see the
other. Everything here has run on anode7 - 467 log lines, one install - and
step two of this work puts the database on local disk, where one machine is
the whole truth. Until then that hole is open and known.
"""

from __future__ import annotations

import fcntl
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from xtalflow.infrastructure.local_storage import database_identity, local_folder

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
    """Where this account's locks are kept - see ``local_storage``."""
    return local_folder()


class SingleInstanceLock:
    """An exclusive claim on one database, for the life of this process."""

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)
        # Named after the database and not after the application: a session
        # opened with --review-db on another file is a different database and
        # must not be refused because the usual one is open.
        # Lexical, not resolved: realpath() is a filesystem call, and on a
        # stalled home share it never returns - which hung the program here,
        # before the window and before anything that could say so.
        self.lock_path = lock_folder() / f"{database_identity(self.database_path)}.lock"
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

    def keep_young(self) -> None:
        """Move this file's timestamps forward, so nothing sweeps it.

        The note is written once at startup and never again, so a window
        open for a month has a lock file a month old - and what clears
        /var/tmp of what nobody has touched for thirty days runs here every
        day. A lock file taken away under the window that holds it is the
        one failure this cannot detect.
        """
        if self._handle is not None:
            try:
                os.utime(self._handle)
            except OSError:
                pass

    def release(self) -> None:
        """Give the lock up. The kernel does this too, if we never get here."""
        if self._handle is not None:
            os.close(self._handle)
            self._handle = None

    def __enter__(self) -> SingleInstanceLock:
        return self

    def __exit__(self, *_exception: object) -> None:
        self.release()
