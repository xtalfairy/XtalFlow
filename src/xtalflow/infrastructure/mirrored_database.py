"""A database kept on local disk, copied to the share it used to live on.

Every account's home here is NFS, and SQLite on NFS is the arrangement its
own documentation warns about: the advisory locks it takes for every read and
every write are unreliable there, and this share stalls for a minute and a
half at a time, several times a day, during which an open or a lock waits.
The window took those waits on its own thread, because that is where the
database is read.

So the database the program opens is on this machine's disk, and the share
holds a copy of it:

    working   /var/tmp/xtalflow-<uid>/reviews.sqlite3   opened, written, read
    home      ~/.local/share/.../reviews.sqlite3        a copy, every 10 s

The copy is made with SQLite's backup API into a second local file and then
sent to the share as bytes - written to a temporary name, flushed, renamed.
No SQLite connection is ever opened on the share while the program runs, so
no lock is ever taken there. A rename is not a lock, and the share answers
it or it is retried later.

One exception, and it is the only one: when the local file is missing, the
copy on the share has to be read as a database rather than copied as bytes.
A database that stopped mid-transaction leaves a journal beside it, and bytes
alone would give back the half of a change that SQLite would have rolled
away. That open happens once, at startup, when there is nothing else to do.

What this cannot do: a working copy is on one machine's disk, so one
account running XtalFlow on two machines keeps two databases and the share
holds whichever wrote last. A copy on the share that is ahead of the local
one is caught and not chosen silently, and two machines taking turns are
not caught at all. Everything here has run on anode7 - 467 log lines, one
install - and if that stops being true the first startup says so in the
log, as ``database-copy-from-another-machine``. A beamline that really
works from several machines wants a database server and not a copy.

What is lost when a machine loses power: whatever changed in the last ten
seconds and had not been copied yet. Nothing is lost when a process dies, or
when the window is killed, because the working file is on disk and survives
both. That is why this is on /var/tmp and not in memory.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from xtalflow.infrastructure import operations_log
from xtalflow.infrastructure.local_storage import local_folder

__all__ = ["MirroredDatabase", "MirrorState", "HomeCopyUnreadable"]

EVERY_SECONDS = 10.0


class HomeCopyUnreadable(RuntimeError):
    """The copy on the share is there and cannot be read as a database.

    Raised rather than started around, because starting around it means
    opening an empty database and copying that over the only other copy
    there is. A person has to look at it.
    """


@dataclass(frozen=True)
class MirrorState:
    """What the sidecar beside a copy says about it."""

    serial: int = 0
    host: str = ""
    written_at: str = ""
    size: int = 0
    digest: str = ""

    @classmethod
    def read(cls, path: Path) -> MirrorState:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(payload, dict):
            return cls()
        return cls(
            int(payload.get("serial", 0) or 0),
            str(payload.get("host", "")),
            str(payload.get("written_at", "")),
            int(payload.get("size", 0) or 0),
            str(payload.get("digest", "")),
        )

    def as_json(self) -> str:
        return json.dumps(
            {
                "serial": self.serial,
                "host": self.host,
                "written_at": self.written_at,
                "size": self.size,
                "digest": self.digest,
            },
            indent=2,
        ) + "\n"


def _digest_of(path: Path) -> str:
    reader = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            reader.update(block)
    return reader.hexdigest()


class MirroredDatabase:
    """One database: a working file here, a copy on the share."""

    def __init__(
        self,
        home_path: Path | str,
        *,
        folder: Path | None = None,
        every_seconds: float = EVERY_SECONDS,
    ) -> None:
        self.home_path = Path(home_path).expanduser()
        self.every_seconds = every_seconds
        # Named after the whole path and not the filename: two installs with
        # two databases of the same name must not share a working file.
        digest = hashlib.sha256(
            os.path.realpath(self.home_path).encode("utf-8")
        ).hexdigest()[:16]
        self.folder = Path(folder) if folder is not None else local_folder()
        self.working_path = self.folder / f"{digest}-{self.home_path.name}"
        self.state_path = self.home_path.with_name(self.home_path.name + ".mirror")
        self.local_state_path = self.working_path.with_name(
            self.working_path.name + ".mirror"
        )
        self._serial = 0
        self._copied_from: tuple[float, int] | None = None
        self._said_it_vanished = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- opening -------------------------------------------------------

    def open(self) -> Path:
        """Decide which copy is the real one and return the path to open."""
        self._sweep_leftovers()
        here, there = MirrorState.read(self.local_state_path), MirrorState.read(
            self.state_path
        )
        if not self.working_path.exists():
            if self.home_path.exists():
                self._take_from_home("the working copy was not here")
            self._serial = there.serial
            return self.working_path
        if there.serial > here.serial:
            # The share has a copy nobody here made: another machine wrote
            # it, or this working file was put back by hand. Not chosen
            # silently either way - the loser of that choice is somebody's
            # afternoon.
            kept = self.working_path.with_name(
                self.working_path.name
                + f".superseded-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
            )
            self.working_path.replace(kept)
            operations_log.problem(
                "database-copy-is-ahead",
                home=self.home_path,
                home_serial=there.serial,
                home_host=there.host or "-",
                working_serial=here.serial,
                kept=kept,
            )
            self._take_from_home("the copy on the share was ahead of it")
            self._serial = there.serial
            return self.working_path
        self._serial = max(here.serial, there.serial)
        self._say_if_another_machine_has_been_here(there)
        return self.working_path

    def _say_if_another_machine_has_been_here(self, there: MirrorState) -> None:
        """Make the one thing this arrangement cannot do visible when it starts.

        A working copy is on one machine's disk, so two machines running
        XtalFlow for one account keep two databases and the share holds
        whichever wrote last. The serial catches the case where the other
        machine is ahead, and it does not catch two that take turns.

        Everything has run on anode7 so far. If that stops being true this
        is where it shows, from the first startup, in the log - rather than
        in a week's work that turns out to be on the other machine.
        """
        here = socket.gethostname()
        if there.host and there.host != here:
            operations_log.problem(
                "database-copy-from-another-machine",
                home=self.home_path,
                written_by=there.host,
                this_machine=here,
            )

    def _take_from_home(self, why: str) -> None:
        """Read the share's copy as a database and write it here.

        As a database and not as bytes: one that stopped mid-transaction has
        a journal beside it, and the bytes of the file alone are the half of
        a change SQLite would have rolled away.
        """
        self.working_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self._temporary(self.working_path)
        try:
            source = sqlite3.connect(f"file:{self.home_path}?mode=ro", uri=True)
            try:
                target = sqlite3.connect(temporary)
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()
        except (OSError, sqlite3.Error) as error:
            temporary.unlink(missing_ok=True)
            raise HomeCopyUnreadable(
                f"{self.home_path} cannot be read as a database ({error}). "
                f"Nothing has been changed. Until somebody looks at it, "
                f"XtalFlow will not open: starting without it would put an "
                f"empty database over the only copy left."
            ) from error
        temporary.replace(self.working_path)
        operations_log.event(
            "database-taken-from-share",
            home=self.home_path,
            working=self.working_path,
            reason=why,
        )

    def _sweep_leftovers(self) -> None:
        """Temporary files of a copy that was interrupted. Never the copy."""
        for folder in {self.working_path.parent, self.home_path.parent}:
            try:
                entries = list(folder.glob("*.tmp-*"))
            except OSError:
                continue
            for entry in entries:
                try:
                    entry.unlink()
                except OSError:
                    pass

    # ---- copying -------------------------------------------------------

    def _temporary(self, beside: Path) -> Path:
        return beside.with_name(f"{beside.name}.tmp-{os.getpid()}")

    def keep_young(self) -> None:
        """Move the working file's timestamps forward, so nothing sweeps it.

        systemd-tmpfiles clears /var/tmp of what has not been touched for
        thirty days, and it runs here daily. A database in use is written
        constantly and is never a candidate; one belonging to a window left
        open and idle for a month would be, and losing it under a running
        program is the expensive way. Reading the file does not help -
        relatime moves the access time at most once a day and the sweep
        wants all three timestamps fresh.
        """
        try:
            os.utime(self.working_path)
        except OSError:
            pass

    def changed(self) -> bool:
        """Whether the working file has moved on since the last copy."""
        try:
            stamp = self.working_path.stat()
        except OSError:
            # Not "nothing to do". The database the program has open is
            # gone from its name - swept, cleared out, a disk that filled -
            # and everything written to it from here on reaches no copy.
            # Said once, because this is asked every ten seconds.
            if not self._said_it_vanished:
                self._said_it_vanished = True
                operations_log.problem(
                    "database-working-copy-vanished",
                    working=self.working_path,
                    home=self.home_path,
                )
            return False
        self._said_it_vanished = False
        return self._copied_from != (stamp.st_mtime, stamp.st_size)

    def snapshot(self, *, verify: bool = False) -> bool:
        """Put the working file on the share. False when there was no need."""
        if not self.changed():
            return False
        try:
            stamp = self.working_path.stat()
        except OSError:
            return False
        here = self._temporary(self.working_path)
        there = self._temporary(self.home_path)
        try:
            source = sqlite3.connect(f"file:{self.working_path}?mode=ro", uri=True)
            try:
                target = sqlite3.connect(here)
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()
            # One file, whatever the working copy is. A backup of a database
            # in WAL mode is in WAL mode too, and then its committed rows
            # are partly in a -wal beside it - which is not what is sent to
            # the share, so the copy there would be missing them. Turning
            # the journal back to DELETE folds the log in and leaves one
            # self-contained file; the -shm goes with it.
            settle = sqlite3.connect(here)
            try:
                settle.execute("PRAGMA journal_mode=DELETE")
            finally:
                settle.close()
            for leftover in (f"{here}-wal", f"{here}-shm"):
                Path(leftover).unlink(missing_ok=True)
            digest = _digest_of(here)
            self.home_path.parent.mkdir(parents=True, exist_ok=True)
            self._write_out(here, there, self.home_path)
            if verify and _digest_of(self.home_path) != digest:
                operations_log.problem(
                    "database-copy-does-not-match", home=self.home_path
                )
                return False
            self._serial += 1
            state = MirrorState(
                self._serial,
                socket.gethostname(),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                here.stat().st_size,
                digest,
            )
            for where in (self.state_path, self.local_state_path):
                self._put(state.as_json().encode("utf-8"), where)
        except (OSError, sqlite3.Error) as error:
            operations_log.problem(
                "database-copy-failed", home=self.home_path, reason=str(error)
            )
            return False
        finally:
            here.unlink(missing_ok=True)
            there.unlink(missing_ok=True)
        self._copied_from = (stamp.st_mtime, stamp.st_size)
        return True

    @staticmethod
    def _write_out(source: Path, temporary: Path, destination: Path) -> None:
        """Bytes to a temporary name on the share, flushed, then renamed."""
        with source.open("rb") as reading, temporary.open("wb") as writing:
            shutil.copyfileobj(reading, writing)
            writing.flush()
            os.fsync(writing.fileno())
        temporary.replace(destination)

    @classmethod
    def _put(cls, payload: bytes, destination: Path) -> None:
        temporary = destination.with_name(f"{destination.name}.tmp-{os.getpid()}")
        with temporary.open("wb") as writing:
            writing.write(payload)
            writing.flush()
            os.fsync(writing.fileno())
        temporary.replace(destination)

    # ---- the thread ----------------------------------------------------

    def start(self) -> None:
        """Copy to the share from here on, on a thread of its own.

        Its own thread because the share stalls: a copy that waits ninety
        seconds must wait somewhere that is not the window.
        """
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._keep_copying, name="xtalflow-mirror", daemon=True
        )
        self._thread.start()

    def _keep_copying(self) -> None:
        while not self._stop.wait(self.every_seconds):
            try:
                self.snapshot()
            except Exception as error:  # noqa: BLE001 - a thread that dies is silent
                operations_log.problem(
                    "database-copy-failed", home=self.home_path, reason=str(error)
                )

    def close(self, *, wait_seconds: float = 5.0) -> None:
        """Stop copying, and put the last state of the database on the share.

        Bounded: a share that is stalling takes a minute and a half, and the
        window is closing. Nothing is lost by giving up - the working file
        is on local disk and is still the real one - so this says so and
        lets go.
        """
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=wait_seconds)
        finished = threading.Event()

        def last() -> None:
            try:
                self.snapshot(verify=True)
            except Exception as error:  # noqa: BLE001
                operations_log.problem(
                    "database-copy-failed", home=self.home_path, reason=str(error)
                )
            finally:
                finished.set()

        closing = threading.Thread(
            target=last, name="xtalflow-mirror-last", daemon=True
        )
        closing.start()
        if not finished.wait(wait_seconds):
            operations_log.problem(
                "database-copy-unfinished",
                home=self.home_path,
                working=self.working_path,
            )
