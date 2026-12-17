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
copy on the share is read as a database rather than copied as bytes, and
for writing. A database that stopped mid-transaction leaves a journal
beside it; bytes alone would give back the half of a change SQLite would
have rolled away, and a read-only open cannot roll it back at all on the
SQLite this beamline has - it refuses, and the window never opens. Opening
for writing lets the rollback happen. That is once, at startup, before
there is a window to stall.

What this cannot do: a working copy is on one machine's disk, so one
account running XtalFlow on two machines keeps two databases and the share
holds whichever wrote last. A copy on the share that is ahead of the local
one is caught and not chosen silently, and two machines taking turns are
not caught at all. Everything here has run on anode7 - 467 log lines, one
install - and if that stops being true the first startup says so in the
log, as ``database-copy-from-another-machine``. A beamline that really
works from several machines wants a database server and not a copy.

Which copy is the real one is decided by two things and not one: the serial
in each sidecar, which counts this working file's own copies, and the
digest of what we last put on the share. The serial alone cannot see a
share copy that something else wrote - an older build after a rollback, a
backup restored by hand, or XtalFlow's own fallback for when there is
nowhere local to work. All three carried the same serial and lost silently.

What is lost when a machine loses power: whatever changed in the last ten
seconds and had not been copied yet. Nothing is lost when a process dies, or
when the window is killed, because the working file is on disk and survives
both. That is why this is on /var/tmp and not in memory.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import shutil
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from xtalflow.infrastructure import operations_log
from xtalflow.infrastructure.local_storage import database_identity, local_folder

__all__ = ["MirroredDatabase", "MirrorState", "ShareCopy", "HomeCopyUnreadable"]

EVERY_SECONDS = 10.0


class CannotTellWhichCopyIsReal(RuntimeError):
    """A working file with nothing beside it to say what it is.

    Raised rather than guessed at: the guess being made - "no note means
    serial zero" - loses every comparison, and so sets aside whichever of
    the two copies is the newer.
    """


class HomeCopyUnreadable(RuntimeError):
    """The copy on the share is there and cannot be read as a database.

    Raised rather than started around, because starting around it means
    opening an empty database and copying that over the only other copy
    there is. A person has to look at it.
    """


@dataclass(frozen=True)
class ShareCopy:
    """How the copy on the share stands, as far as this window knows.

    Three remembered numbers and nothing else. Asking the share instead -
    stat the file, read its note - is the one thing that cannot be done
    here: the question is being asked because the share may have stalled,
    and on a hard mount that call neither raises nor returns. The window
    would hang in the act of reporting that something is wrong.
    """

    # When bytes last landed on the share, by this machine's clock, or None
    # when this window has not managed one yet.
    reached_the_share: float | None = None
    # When the attempt that has not finished started. None when none is in
    # flight, which is the ordinary state between ticks.
    trying_since: float | None = None
    # The last attempt came back with an error. A stall is not this: a
    # stalled share does not fail, which is why trying_since exists.
    failing: bool = False

    def behind_for(self, now: float, patience: float) -> float | None:
        """How long the share has been out of date, or None when it is not.

        Patience because a copy in flight is the normal state for the
        fraction of a second one takes; only one that is still in flight
        long after it should have finished means the share has stopped
        answering.
        """
        if self.failing:
            return now - (self.reached_the_share or now)
        if self.trying_since is None:
            return None
        waited = now - self.trying_since
        return waited if waited >= patience else None


@dataclass(frozen=True)
class MirrorState:
    """What the sidecar beside a copy says about it."""

    serial: int = 0
    host: str = ""
    written_at: str = ""
    size: int = 0
    digest: str = ""

    @classmethod
    def read(cls, path: Path) -> MirrorState | None:
        """What the sidecar says, or None when there is no answer.

        None and ``MirrorState()`` were the same thing, and they are not:
        serial 0 reads as "this side has never copied anything", which loses
        every comparison. A sidecar that was deleted, or could not be read,
        says nothing at all, and guessing from it is how the newer of the
        two copies gets set aside.
        """
        if not path.exists():
            return None
        state = cls._read(path)
        return state

    @classmethod
    def _read(cls, path: Path) -> MirrorState | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            return cls(
                int(payload.get("serial", 0) or 0),
                str(payload.get("host", "")),
                str(payload.get("written_at", "")),
                int(payload.get("size", 0) or 0),
                str(payload.get("digest", "")),
            )
        except (OSError, ValueError, TypeError, OverflowError):
            # Including the int() calls, which were outside this and turned
            # {"serial": "abc"} into a startup that died with nothing on
            # screen - the program is launched from an icon, so there is no
            # terminal for a traceback to land in.
            return None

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


# Hashed rather than stripped of punctuation: node-1 and node1 reduce to
# the same token that way, and the whole point of putting the host in the
# name is that one machine must not sweep another's copy in flight.
_HOST = hashlib.sha256(socket.gethostname().encode("utf-8")).hexdigest()[:8]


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
        # two databases of the same name must not share a working file. The
        # name is lexical - see database_identity - because realpath() is a
        # filesystem call and this constructor ran before anything that
        # could report a share which had stopped answering.
        self.identity = database_identity(self.home_path)
        self.folder = Path(folder) if folder is not None else local_folder()
        self.working_path = self.folder / f"{self.identity}-{self.home_path.name}"
        self.state_path = self.home_path.with_name(self.home_path.name + ".mirror")
        self.local_state_path = self.working_path.with_name(
            self.working_path.name + ".mirror"
        )
        self._serial = 0
        self._copied_from: tuple[float, int] | None = None
        # Wall clock, not monotonic: these are shown to somebody who is
        # deciding whether the copy on the share is worth opening on another
        # machine, and that decision is made against the clock on the wall.
        self._reached_the_share: float | None = None
        self._trying_since: float | None = None
        self._said_it_vanished = False
        self._copy_is_failing = False
        self._last: threading.Thread | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # close() starts a second copy when the ticker is still stuck on the
        # share, which is exactly what a stall produces. Both wrote the same
        # names, read each other's half-written files and deleted them in
        # their own finally - and whichever renamed first left the other
        # writing into the live copy on the share.
        self._copying = threading.Lock()
        # What the user has to be told, for a window to collect and show.
        # Everything here used to be a log line only, in a program started
        # from a desktop icon: nobody reads those, and one of them means
        # every change from now on will be lost.
        self._to_tell: list[tuple[str, str]] = []
        self._telling = threading.Lock()
        self._temporaries = itertools.count()

    # ---- opening -------------------------------------------------------

    def open(self) -> Path:
        """Decide which copy is the real one and return the path to open."""
        self._adopt_a_working_copy_under_the_old_name()
        self._sweep_leftovers()
        here = MirrorState.read(self.local_state_path)
        # Normalised here, once. A silent share means no claim to be ahead,
        # and zero is the right reading of that: the copy there may predate
        # all of this, or have been put back by hand. A silent local note
        # has no such reading, so that one stays None and is refused below.
        # The guards this replaces were spread over four branches and one
        # of them was missed, which crashed startup after the working file
        # had already been moved aside.
        there = MirrorState.read(self.state_path) or MirrorState()
        if not self.working_path.exists():
            if self._home_copy_is_there():
                self._take_from_home("the working copy was not here")
            self._serial = there.serial
            # Written now and not after the first copy ten seconds later. A
            # working file with no note beside it cannot be compared with
            # anything, and a kill inside those ten seconds used to leave
            # exactly that.
            # The digest of the file actually taken, not what the share's
            # note claims is there. A note left behind by a share that was
            # replaced without it says the wrong thing, and the next start
            # reads two identical databases as a conflict.
            self._write_state(self._serial, self._digest_of_home())
            return self.working_path
        if here is None:
            # A working file is here and nothing says what it is. Guessing
            # means reading "serial 0", which loses every comparison and so
            # sets aside whichever of the two copies is the newer. Neither
            # file is touched instead.
            raise CannotTellWhichCopyIsReal(
                f"There is a database at {self.working_path} and the note "
                f"saying what it is has gone from {self.local_state_path}. "
                f"Which of it and {self.home_path} is the newer cannot be "
                f"told from here, and choosing wrong loses whichever it is. "
                f"Nothing has been changed. Somebody has to look at the two "
                f"files and keep one."
            )
        if there.serial > here.serial:
            # The share has a copy nobody here made: another machine wrote
            # it, or this working file was put back by hand. Not chosen
            # silently either way - the loser of that choice is somebody's
            # afternoon.
            kept = self._set_aside()
            self._tell(
                "note",
                f"The database in {self.home_path.parent} was ahead of this "
                f"machine's copy - another machine wrote it, or it was put "
                f"back by hand - so it is the one now open. What this machine "
                f"held has been kept at {kept}.",
            )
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
        if self.working_path.exists() and self._home_is_not_what_we_left(here):
            # Serial numbers only count the copies this working file made.
            # They say nothing about a share copy that something else
            # wrote, and that copy then loses silently: the working file
            # is opened, and the first copy ten seconds later puts it over
            # the newer one. Three things write the share that way - the
            # fallback in main() when there is nowhere local, an older
            # build after a rollback, and a backup restored by hand - and
            # all three are afternoons.
            kept = self._set_aside()
            self._tell(
                "note",
                f"The database in {self.home_path.parent} had been changed by "
                f"something other than this machine's copy of it, so that one "
                f"is the one now open. What this machine held has been kept "
                f"at {kept}.",
            )
            operations_log.problem(
                "database-on-share-was-written-by-something-else",
                home=self.home_path,
                home_serial=there.serial,
                working_serial=here.serial,
                kept=kept,
            )
            self._take_from_home("the copy on the share had changed under it")
            self._serial = there.serial
            return self.working_path
        self._serial = max(here.serial, there.serial)
        self._say_if_another_machine_has_been_here(there)
        return self.working_path

    def _digest_of_home(self) -> str:
        try:
            return _digest_of(self.home_path)
        except OSError:
            return ""

    def _write_state(self, serial: int, digest: str) -> None:
        """Put the local note there, so the working file is never mute."""
        try:
            size = self.working_path.stat().st_size
        except OSError:
            size = 0
        self._put(
            MirrorState(
                serial,
                socket.gethostname(),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                size,
                digest,
            )
            .as_json()
            .encode("utf-8"),
            self.local_state_path,
        )

    def _home_copy_is_there(self) -> bool:
        """Whether the share holds a copy - and not whether we could look.

        Path.exists() answers False to every error, so a stale handle or a
        share that has gone away reads as "there is no database here". The
        next step after that answer is to open a new empty one, and the
        copy ten seconds later puts it over the real thing.
        """
        try:
            self.home_path.stat()
        except FileNotFoundError:
            return False
        except OSError as error:
            raise HomeCopyUnreadable(
                f"{self.home_path} cannot be looked at ({error}), so whether "
                f"a database is there is unknown. Nothing has been changed. "
                f"Starting now would make an empty one and could put it over "
                f"the only copy left."
            ) from error
        return True

    def _set_aside(self) -> Path:
        """Move the working file out of the way, under a name that keeps it.

        Renamed here first, because that is instant and cannot half-happen,
        and then copied to the share. Local disk alone is not where the
        losing copy of somebody's afternoon belongs: what clears /var/tmp
        reaches it in thirty days, and a reinstalled machine sooner. If the
        share cannot take it the local one stays and the log says where.
        """
        stamp = f".superseded-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        kept = self.working_path.with_name(self.working_path.name + stamp)
        self.working_path.replace(kept)
        on_the_share = self.home_path.with_name(self.home_path.name + stamp)
        try:
            self._write_out(kept, self._temporary(on_the_share), on_the_share)
        except OSError as error:
            operations_log.problem(
                "superseded-database-stayed-on-local-disk",
                kept=kept,
                reason=str(error),
            )
            return kept
        return on_the_share

    def _home_is_not_what_we_left(self, here: MirrorState) -> bool:
        """Whether the share holds something other than our last copy.

        The digest was being written into both sidecars and read by
        nobody. Read, it answers the one question the serial cannot: is
        this the file we put there?
        """
        if not here.digest:
            return False  # Nothing of ours has gone to the share yet.
        try:
            return _digest_of(self.home_path) != here.digest
        except FileNotFoundError:
            return False  # Gone is a different problem, handled above.
        except OSError as error:
            # Cannot tell. Which must not become "fine to write over".
            raise HomeCopyUnreadable(
                f"{self.home_path} cannot be read ({error}), so whether it "
                f"still holds what XtalFlow last put there is unknown. "
                f"Nothing has been changed. Opening now could put an older "
                f"database over a newer one."
            ) from error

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

        Not read-only, which is what this did first. A viewer killed inside
        a commit leaves a journal holding the pages it was replacing, and
        rolling that back means writing them back into the file. SQLite
        3.7.17, which is what CentOS 7 has, refuses: "attempt to write a
        readonly database", and the window never opened. Newer SQLite
        rolls back in its own cache and reads straight through, which is
        why a Mac said this was fine four times running. Opening for
        writing recovers it: the rollback happens, the journal goes, and
        this is the one moment the share is written to on purpose.
        """
        self.working_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self._temporary(self.working_path)
        try:
            # mode=rw, not a plain connect: writing, so the rollback can
            # happen, but never creating. A plain connect makes an empty
            # database if the file has gone between the look and the open,
            # and then that empty database is what goes back to the share.
            source = sqlite3.connect(f"file:{self.home_path}?mode=rw", uri=True)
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

    def _adopt_a_working_copy_under_the_old_name(self) -> None:
        """Take over the working copy this install left under its old name.

        The working file was named after the resolved home path and is now
        named after the path as written, because resolving it blocked the
        program on a share that had stopped answering. Without this, the
        first start after that change looks in a place nothing has ever
        written, finds nothing, and takes the copy from the share - while
        the real database, with whatever had not reached the share yet,
        sits in the same folder under a name nobody looks for.

        Local only: nothing here touches the share, so it runs even when
        the share is the reason we are here. And only when there is exactly
        one candidate - two databases of the same filename from two homes
        land in one folder, and guessing between them opens the wrong
        afternoon.
        """
        if self.working_path.exists():
            return
        try:
            strays = [
                entry
                for entry in self.folder.glob(f"*-{self.home_path.name}")
                if entry.name != self.working_path.name
                and len(entry.name) == len(self.working_path.name)
                and entry.is_file()
            ]
        except OSError:
            return
        if not strays:
            return
        if len(strays) > 1:
            operations_log.problem(
                "database-working-copy-ambiguous",
                folder=self.folder,
                found=len(strays),
            )
            self._tell(
                "note",
                f"There is more than one working copy of {self.home_path.name} "
                f"in {self.folder} and nothing says which belongs to this "
                "database, so none was taken. The copy on the share is being "
                "opened instead; nothing has been deleted.",
            )
            return
        stray = strays[0]
        try:
            stray.replace(self.working_path)
            note = stray.with_name(stray.name + ".mirror")
            if note.exists():
                note.replace(self.local_state_path)
        except OSError as error:
            operations_log.problem(
                "database-working-copy-not-adopted", was=stray, reason=str(error)
            )
            return
        operations_log.event(
            "database-working-copy-adopted", was=stray, now=self.working_path
        )

    def _sweep_leftovers(self) -> None:
        """Temporary files of a copy that was interrupted. Never the copy.

        Ours by name, not everything shaped like a temporary file. The
        earlier glob took any *.tmp-* in the share folder and in the local
        folder, which is another window's copy in flight when two databases
        are open at once - and deleting the file it is between writing and
        renaming leaves it renaming nothing.
        """
        ours = (
            self.working_path,
            self.local_state_path,
            self.home_path,
            self.state_path,
        )
        for path in ours:
            try:
                # This host's, because the share is shared: the file
                # another machine is between writing and renaming looks
                # exactly like our own interrupted one, and deleting it
                # leaves that machine renaming nothing.
                entries = list(path.parent.glob(f"{path.name}.tmp-{_HOST}-*"))
            except OSError:
                continue
            for entry in entries:
                try:
                    entry.unlink()
                except OSError:
                    pass

    # ---- copying -------------------------------------------------------

    def _temporary(self, beside: Path) -> Path:
        return beside.with_name(
            f"{beside.name}.tmp-{_HOST}-{os.getpid()}-{next(self._temporaries)}"
        )

    def _tell(self, urgency: str, sentence: str) -> None:
        """Queue something for the window to show. Any thread may call this."""
        with self._telling:
            self._to_tell.append((urgency, sentence))

    def share_copy(self) -> ShareCopy:
        """How the copy on the share stands. Touches no file and no lock.

        No lock deliberately. The thread that would be holding it is the one
        stuck on the share, so a reader that waited for it would wait as
        long as the stall - and this is called from the window, five seconds
        at a time, to report that very stall. Three independent reads of
        three attributes can disagree by one tick at the edges; a status
        line one tick behind is the whole cost, and it is the right one.
        """
        return ShareCopy(
            reached_the_share=self._reached_the_share,
            trying_since=self._trying_since,
            failing=self._copy_is_failing,
        )

    def things_to_tell(self) -> list[tuple[str, str]]:
        """Take what has been queued, in order. ``stop`` means interrupt."""
        with self._telling:
            waiting, self._to_tell = self._to_tell, []
        return waiting

    def quiet(self, timeout: float) -> bool:
        """Wait for the copying threads to actually finish. For tests.

        close() is deliberately bounded because a window is shutting down
        and somebody is waiting for it. A test is not, and a thread still
        writing into a folder pytest is about to delete is a different
        test's failure.
        """
        for thread in (self._thread, self._last):
            if thread is not None:
                thread.join(timeout=timeout)
        return not any(
            thread is not None and thread.is_alive()
            for thread in (self._thread, self._last)
        )

    def keep_young(self) -> None:
        """Move the working file's timestamps forward, so nothing sweeps it.

        systemd-tmpfiles clears /var/tmp of what has not been touched for
        thirty days, and it runs here daily. A database in use is written
        constantly and is never a candidate; one belonging to a window left
        open and idle for a month would be, and losing it under a running
        program is the expensive way. Reading the file does not help -
        relatime moves the access time at most once a day and the sweep
        wants all three timestamps fresh.

        The note beside it as well as the database. Touching only the
        database left the note to be swept on its own, and a working file
        whose note has gone cannot be compared with the copy on the share -
        which is the one thing this must never be unable to do.
        """
        for path in (self.working_path, self.local_state_path):
            try:
                os.utime(path)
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
                self._tell(
                    "stop",
                    f"The database this window is working in has gone from "
                    f"{self.working_path}. The window still has it open, so "
                    f"what is on screen is right, but nothing more can be "
                    f"copied to {self.home_path} and anything done from here "
                    f"on will be lost when the window closes. Save nothing "
                    f"further and tell whoever runs the beamline.",
                )
            return False
        self._said_it_vanished = False
        return self._copied_from != (stamp.st_mtime, stamp.st_size)

    def snapshot(self, *, verify: bool = False) -> bool:
        """Put the working file on the share. False when there was no need."""
        with self._copying:
            return self._snapshot(verify=verify)

    def _snapshot(self, *, verify: bool) -> bool:
        if not self.changed():
            return False
        try:
            stamp = self.working_path.stat()
        except OSError:
            return False
        here = self._temporary(self.working_path)
        there = self._temporary(self.home_path)
        # Before the attempt and cleared in its finally, so that a thread
        # which never comes back leaves this set - which is the only sign a
        # stall gives. Nothing raises to be caught.
        self._trying_since = time.time()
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
            # Here first. A kill between the two used to leave the share
            # claiming a serial this machine had not reached, so the next
            # start read the true working file as superseded and set it
            # aside. The other order is harmless: a local serial ahead of
            # the share just means the working file wins, which it should.
            for where in (self.local_state_path, self.state_path):
                self._put(state.as_json().encode("utf-8"), where)
        except (OSError, sqlite3.Error) as error:
            operations_log.problem(
                "database-copy-failed", home=self.home_path, reason=str(error)
            )
            if not self._copy_is_failing:
                self._copy_is_failing = True
                self._tell(
                    "note",
                    f"The copy in {self.home_path.parent} is not being kept up "
                    f"to date ({error}). Work carries on and nothing is lost "
                    f"while this window stays open.",
                )
            return False
        finally:
            here.unlink(missing_ok=True)
            there.unlink(missing_ok=True)
            self._trying_since = None
        self._copied_from = (stamp.st_mtime, stamp.st_size)
        self._reached_the_share = time.time()
        self._copy_is_failing = False
        return True

    @staticmethod
    def _write_out(source: Path, temporary: Path, destination: Path) -> None:
        """Bytes to a temporary name on the share, flushed, then renamed."""
        with source.open("rb") as reading, temporary.open("wb") as writing:
            shutil.copyfileobj(reading, writing)
            writing.flush()
            os.fsync(writing.fileno())
        temporary.replace(destination)

    @staticmethod
    def _put(payload: bytes, destination: Path) -> None:
        temporary = destination.with_name(
            f"{destination.name}.tmp-{_HOST}-{os.getpid()}-{uuid4().hex[:8]}"
        )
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

    def close(self, *, wait_seconds: float = 5.0) -> bool:
        """Stop copying, and put the last state of the database on the share.

        Bounded, and ``wait_seconds`` is the whole of it rather than each
        half: a share that is stalling takes a minute and a half, and the
        window is closing. Nothing is lost by giving up - the working file
        is on local disk and is still the real one - so this says so and
        lets go.

        Returns whether the copying had actually stopped. False means a
        thread is still in there somewhere, and the caller must not let go
        of the lock that says this window owns the database: the process
        ending does that, and by then the thread is gone with it.
        """
        started = time.monotonic()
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
        # What is left of the five seconds, not another five. The window is
        # shutting down on this thread and the person is waiting for it.
        left = max(0.0, wait_seconds - (time.monotonic() - started))
        self._last = closing
        if not finished.wait(left):
            operations_log.problem(
                "database-copy-unfinished",
                home=self.home_path,
                working=self.working_path,
            )
            return False
        return True
