"""A folder on this machine's own disk, for files that must not be on a share.

Every account's home here is ``dps005-data:/data`` over NFS, and a SQLite
file is the wrong thing to keep on one: the advisory locks SQLite takes for
every read and every write are unreliable over NFS - its own documentation
lists network filesystems among the ways a database file is corrupted - and
when this share stalls, which it has been doing since a storage reboot, an
open or a lock waits for as long as the stall lasts.

Not ``/dev/shm``, although it is the obvious place for something that should
not outlive the machine. A file there can be taken away under a running
program: systemd's ``RemoveIPC`` deletes a user's POSIX shared memory when
their last session ends, and this host's ``logind.conf`` leaves it at a
commented default that systemd 219 will not report. Nothing here needs a
reboot to clear it - a lock lives in the kernel, attached to the open file
and not to the file's contents, so a lock file left by a machine that is
gone is held by nobody and the next window takes it at once - and a file
that can vanish while it is in use is the one thing a lock must not be.

Per account and 0700. Eleven accounts have folders on the shares here and
four hold an XtalFlow database; one must not be able to read or hold
another's files.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path

__all__ = ["database_identity", "local_folder"]

# /var/tmp before /tmp: systemd sweeps /tmp at 10 days and /var/tmp at 30, by
# age, and a beamline can be quiet for a fortnight. Neither sweep loses
# anything that is not also on the share, but the longer one is cheaper.
BASES = ("/var/tmp", "/tmp")

# Where to put it instead, said outright. A site whose /var/tmp is not local,
# or a test run that must leave nothing behind on the machine it ran on.
FOLDER_VARIABLE = "XTALFLOW_LOCAL_DIR"


def _is_ours(folder: Path) -> bool:
    """Whether this folder is this account's own, and nobody else's way in.

    /var/tmp is writable by everyone, and the name is the account's user id,
    so another of the accounts on this machine can make the folder - or a
    link pointing somewhere of its choosing - before XtalFlow first runs.
    mkdir(exist_ok=True) accepts whatever it finds, and what it finds then
    holds the database and the lock. A directory of ours that somebody has
    opened up is closed again; anything else is refused and the next place
    on the list is tried.
    """
    try:
        about = folder.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(about.st_mode):
        return False  # A link, among other things.
    if about.st_uid != os.getuid():
        return False
    if about.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        try:
            folder.chmod(0o700)
        except OSError:
            return False
    return True


def local_folder() -> Path:
    """This account's folder on local storage, made if it is not there.

    ``XTALFLOW_LOCAL_DIR`` names it outright and nothing else is consulted.

    Raises OSError when there is nowhere local to write, which the caller
    decides what to do about: a lock that cannot be taken is not the same
    kind of problem as a database that cannot be put anywhere.
    """
    named = os.environ.get(FOLDER_VARIABLE)
    if named:
        folder = Path(named).expanduser()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return folder
    for name in (*BASES, tempfile.gettempdir()):
        base = Path(name)
        if not base.is_dir():
            continue
        folder = base / f"xtalflow-{os.getuid()}"
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            continue
        if _is_ours(folder) and os.access(folder, os.W_OK):
            return folder
    raise OSError("no folder on local storage this account can write to")


def database_identity(path: Path | str) -> str:
    """Name a database by its path, asking the filesystem nothing.

    os.path.realpath() was here, in two places - the single-instance lock
    and the mirror - and it is a filesystem call. On a home share that has
    stalled it does not raise and does not return: measured on anode7, the
    program sat in the constructor for as long as it was left, before any
    window and before any handler that could say so.

    A deadline on realpath cannot be made safe, which is the real reason
    this is lexical. A share that answers would hash the resolved path and
    a silent one the text, so one database would have two lock files, two
    working copies and two notes, with nothing to say they are the same
    database - two afternoons that never meet.

    The cost is real and is accepted: two paths to one file through
    different symlinks now read as two databases, so the lock no longer
    joins them and two windows could open one file. Nothing cheap fixes
    that - stat() blocks on a stalled share exactly as realpath() does - and
    at BL-5C both the icon and the default give the same path. A program
    that will not start at all is the worse trade.
    """
    text = os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
