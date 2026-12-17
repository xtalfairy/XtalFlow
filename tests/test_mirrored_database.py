"""The database lives on local disk; the share keeps a copy."""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import time
from pathlib import Path

import pytest

from xtalflow.domain import SWISSCI_MIDI_3_LENS
from xtalflow.infrastructure.local_storage import local_folder
from xtalflow.infrastructure.mirrored_database import (
    CannotTellWhichCopyIsReal,
    HomeCopyUnreadable,
    MirrorState,
    MirroredDatabase,
    ShareCopy,
)
from xtalflow.viewer import main


def _database(path: Path, *rows: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("create table if not exists t(a text)")
    connection.executemany("insert into t values (?)", [(row,) for row in rows])
    connection.commit()
    connection.close()


def _not_this_machine() -> str:
    """A host name that is not this one, on whichever host this runs.

    The literal "anode6" is not that: on a machine actually called anode6
    the check being tested here is correctly quiet, and the test fails for
    being right.
    """
    return f"{socket.gethostname()}-not-this-one"


def _digest(path: Path) -> str:
    from xtalflow.infrastructure.mirrored_database import _digest_of

    return _digest_of(path)


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {
            name
            for (name,) in connection.execute(
                "select name from sqlite_master where type = 'table'"
            )
        }
    finally:
        connection.close()


def _rows(path: Path) -> list[str]:
    # Not mode=ro: a database in WAL mode cannot be opened read-only until
    # its -shm is there, and one of these tests hands over exactly that.
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("select a from t order by a")]
    finally:
        connection.close()


def _mirror(tmp_path: Path) -> MirroredDatabase:
    return MirroredDatabase(
        tmp_path / "share" / "reviews.sqlite3", folder=tmp_path / "local"
    )


def test_the_database_already_on_the_share_becomes_the_working_copy(
    tmp_path: Path,
) -> None:
    """What every account here has today, and nobody should have to move."""
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "kept")

    working = mirror.open()

    assert working == mirror.working_path
    assert working.parent == tmp_path / "local"
    assert _rows(working) == ["kept"]


def test_what_is_written_here_reaches_the_share(tmp_path: Path) -> None:
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    _database(mirror.open(), "second")

    assert mirror.snapshot(verify=True)

    assert _rows(mirror.home_path) == ["first", "second"]
    assert MirrorState.read(mirror.state_path).serial == 1


def test_a_database_nobody_touched_is_not_copied_again(tmp_path: Path) -> None:
    """Ten seconds apart, all day, over a share that stalls."""
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    mirror.open()

    assert mirror.snapshot()
    assert not mirror.snapshot()
    assert not mirror.changed()


def test_the_share_gives_the_database_back_when_the_machine_lost_it(
    tmp_path: Path,
) -> None:
    """A sweep, a rebuilt machine, a folder somebody cleared."""
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    _database(mirror.open(), "second")
    mirror.snapshot()
    mirror.working_path.unlink()
    mirror.local_state_path.unlink(missing_ok=True)

    again = _mirror(tmp_path)
    assert _rows(again.open()) == ["first", "second"]


def test_a_copy_that_is_ahead_is_not_chosen_without_saying_so(
    tmp_path: Path,
) -> None:
    """Another machine wrote the share, or somebody put a file back by hand.

    Whichever it was, one of the two is somebody's afternoon, so the one not
    used is kept rather than written over.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    _database(mirror.open(), "here")
    mirror.snapshot()
    # The share moves on without us: serial above ours, and other rows.
    _database(mirror.home_path, "from the other machine")
    ahead = MirrorState.read(mirror.state_path)
    mirror._put(
        MirrorState(
            ahead.serial + 5, _not_this_machine(), "2026-12-15T10:00:00+00:00", 0, ""
        ).as_json().encode("utf-8"),
        mirror.state_path,
    )

    said: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            said.append(record.getMessage())

    logger = logging.getLogger("xtalflow.operations")
    handler = Collect()
    logger.addHandler(handler)
    try:
        again = _mirror(tmp_path)
        assert "from the other machine" in _rows(again.open())
    finally:
        logger.removeHandler(handler)

    kept = list((tmp_path / "local").glob("*.superseded-*"))
    assert len(kept) == 1, kept
    assert "here" in _rows(kept[0])
    # The half the name is about, and which nothing here used to check.
    assert any("database-copy-is-ahead" in line for line in said), said


def test_a_share_copy_that_cannot_be_read_stops_everything(tmp_path: Path) -> None:
    """The one case where opening anyway is worse than not opening.

    There is no working copy, so a start that shrugged would make an empty
    database and the first copy ten seconds later would put it over the only
    other one there is.
    """
    mirror = _mirror(tmp_path)
    mirror.home_path.parent.mkdir(parents=True)
    mirror.home_path.write_bytes(b"this is not a database at all")

    with pytest.raises(HomeCopyUnreadable) as refused:
        mirror.open()

    assert "will not open" in str(refused.value)
    assert not mirror.working_path.exists()
    # And the file nobody could read is exactly as it was.
    assert mirror.home_path.read_bytes() == b"this is not a database at all"


def test_the_share_is_left_holding_a_database_and_nothing_else(
    tmp_path: Path,
) -> None:
    """No journal, no half-written temporary, no -wal.

    What this can see is what is left in the folder, which is the claim it
    makes: one self-contained database and its sidecar. That no lock is
    taken on the share while the window runs is a different claim, and a
    listing afterwards cannot see it - a connection opened and closed would
    leave the same two files.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    _database(mirror.open(), "second")
    mirror.snapshot(verify=True)

    assert sorted(entry.name for entry in mirror.home_path.parent.iterdir()) == [
        "reviews.sqlite3",
        "reviews.sqlite3.mirror",
    ]


def test_a_database_with_changes_still_in_a_journal_is_read_as_a_database(
    tmp_path: Path,
) -> None:
    """Which is why the share's copy is opened and not copied byte for byte.

    A database that stopped mid-transaction leaves a journal beside it, and
    a database in WAL mode keeps committed rows in one until it is
    checkpointed. The bytes of the main file alone are neither of those
    states: they are the half SQLite would have rolled away, or the half it
    had not folded in yet.
    """
    mirror = _mirror(tmp_path)
    mirror.home_path.parent.mkdir(parents=True)
    writer = sqlite3.connect(mirror.home_path)
    writer.execute("pragma journal_mode=wal")
    # No checkpoint, and the connection stays open, so the row is in the log
    # and nowhere else. Closing it would fold the log in and this test would
    # pass however the copy was made.
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("create table t(a text)")
    writer.execute("insert into t values ('in the journal')")
    writer.commit()
    assert Path(f"{mirror.home_path}-wal").stat().st_size > 0

    try:
        assert _rows(mirror.open()) == ["in the journal"]
    finally:
        writer.close()


def test_the_window_opens_the_working_copy_and_not_the_share(
    tmp_path: Path,
) -> None:
    """End to end: main() puts the database on local disk."""
    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "first")

    assert main(
        [
            "--root",
            str(tmp_path),
            "--allow-local-image-root",
            "--plate",
            "1070",
            "--plate-format",
            SWISSCI_MIDI_3_LENS.id,
            "--review-db",
            str(share),
        ]
    ) == 2

    working = list(local_folder().glob("*-reviews.sqlite3"))
    assert len(working) == 1, working
    assert "first" in _rows(working[0])
    # mirror.open() alone would make that file holding "first", so the two
    # assertions above pass whether or not the store was ever handed it.
    # What the store opened is what the store built its schema in. (The
    # share has it too by now, because closing copies the working file
    # there, which is the point of the whole arrangement.)
    assert "image_set_image_review" in _tables(working[0]), _tables(working[0])


def test_what_lands_on_the_share_is_one_self_contained_file(
    tmp_path: Path,
) -> None:
    """Even when the working copy keeps its committed rows in a -wal.

    A backup of a database in WAL mode is in WAL mode too. Sent to the
    share as bytes, without the log beside it, it would be a copy missing
    the rows that were only in the log.
    """
    mirror = _mirror(tmp_path)
    mirror.home_path.parent.mkdir(parents=True)
    mirror.working_path.parent.mkdir(parents=True)
    writer = sqlite3.connect(mirror.working_path)
    writer.execute("pragma journal_mode=wal")
    # Open and un-checkpointed throughout, rather than closed while a second
    # connection holds the log open: whether closing folds the log in
    # depends on the SQLite underneath, and the beamline's is 3.7.17, where
    # it did and this test's own setup fell apart.
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("create table t(a text)")
    writer.execute("insert into t values ('only in the log')")
    writer.commit()
    assert Path(f"{mirror.working_path}-wal").stat().st_size > 0

    try:
        assert mirror.snapshot(verify=True)
    finally:
        writer.close()

    assert sorted(entry.name for entry in mirror.home_path.parent.iterdir()) == [
        "reviews.sqlite3",
        "reviews.sqlite3.mirror",
    ]
    assert _rows(mirror.home_path) == ["only in the log"]
    # And in a journal mode that can be opened read-only, which a file still
    # marked WAL cannot be until somebody writes a -shm beside it.
    reading = sqlite3.connect(mirror.home_path)
    try:
        assert reading.execute("pragma journal_mode").fetchone()[0] == "delete"
    finally:
        reading.close()


def test_a_copy_another_machine_wrote_is_called_out_at_startup(
    tmp_path: Path,
) -> None:
    """The one thing this arrangement cannot do, said the moment it begins.

    Two machines running one account keep two databases and the share holds
    whichever wrote last. Not refused - nobody has decided yet whether
    XtalFlow runs anywhere but anode7 - but not silent either.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    mirror.open()
    mirror.snapshot()
    mirror._put(
        MirrorState(1, _not_this_machine(), "2026-12-15T10:00:00+00:00", 0, "")
        .as_json()
        .encode("utf-8"),
        mirror.state_path,
    )

    # A handler of our own and not caplog: the operations log stops
    # propagating to the root as soon as anything has configured it, and
    # the suite calls main() many times.
    said: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            said.append(record.getMessage())

    logger = logging.getLogger("xtalflow.operations")
    handler = Collect()
    logger.addHandler(handler)
    try:
        _mirror(tmp_path).open()
    finally:
        logger.removeHandler(handler)

    assert any("database-copy-from-another-machine" in line for line in said), said
    assert any(_not_this_machine() in line for line in said), said


def test_a_database_left_open_and_idle_is_kept_too_young_to_sweep(
    tmp_path: Path,
) -> None:
    """systemd-tmpfiles clears /var/tmp at thirty days, and runs here daily.

    A database in use is written constantly and is never a candidate. One
    belonging to a window left open and idle for a month would be, and
    losing it under a running program is the expensive way to lose it.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    a_month_ago = time.time() - 31 * 24 * 60 * 60
    # The note beside it as well. Swept on its own it leaves a working file
    # that cannot be compared with the copy on the share at all, which is
    # worse than either of them being old.
    for path in (working, mirror.local_state_path):
        assert path.exists()
        os.utime(path, (a_month_ago, a_month_ago))

    mirror.keep_young()

    for path in (working, mirror.local_state_path):
        assert path.stat().st_mtime > a_month_ago + 24 * 60 * 60, path


def test_a_working_copy_that_vanished_is_said_and_not_shrugged_at(
    tmp_path: Path,
) -> None:
    """Whatever took it - a sweep, a disk that filled, somebody tidying up.

    Everything written from here on reaches no copy. Reporting no change is
    what that looked like before: the copying stopped and nothing said so.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    mirror.open()
    mirror.snapshot()
    mirror.working_path.unlink()

    said: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            said.append(record.getMessage())

    logger = logging.getLogger("xtalflow.operations")
    handler = Collect()
    logger.addHandler(handler)
    try:
        assert not mirror.snapshot()
        assert not mirror.snapshot()
    finally:
        logger.removeHandler(handler)

    vanished = [line for line in said if "database-working-copy-vanished" in line]
    assert len(vanished) == 1, said


def test_the_share_is_not_read_as_a_read_only_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer killed inside a commit leaves a journal holding the pages it
    was replacing, and rolling that back means writing them back into the
    file. SQLite 3.7.17, which is what CentOS 7 has, refuses with "attempt
    to write a readonly database" and the window never opens.

    This is asserted on how the file is opened rather than on what happens,
    because what happens depends on the SQLite underneath: 3.51 rolls back
    in its own cache and reads a hot journal straight through, so the
    functional test below passes on a Mac whether this is fixed or not.
    This one fails anywhere.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    asked_for: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def watch(target, *args, **kwargs):  # type: ignore[no-untyped-def]
        asked_for.append((str(target), bool(kwargs.get("uri"))))
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", watch)
    mirror.open()

    home = [target for target, _ in asked_for if str(mirror.home_path) in target]
    assert home, f"the share was never opened at all: {asked_for}"
    assert not any("mode=ro" in target for target in home), home


def test_a_share_copy_with_a_hot_journal_still_opens(tmp_path: Path) -> None:
    """The whole of it, for the machine where the version makes it fail.

    An UPDATE over rows that already exist, killed before it commits: the
    journal then holds the original pages, so the rollback has to write
    them back. On this Mac's 3.51 this passes without the fix; on the
    beamline's 3.7.17 it does not, and the beamline is the one that counts.
    """
    import subprocess
    import sys

    mirror = _mirror(tmp_path)
    mirror.home_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sqlite3, os\n"
            f"c = sqlite3.connect({str(mirror.home_path)!r}, isolation_level=None)\n"
            "c.execute('pragma journal_mode=delete')\n"
            "c.execute('create table t(a text)')\n"
            "c.executemany('insert into t values (?)', [('x' * 500,)] * 2000)\n"
            "c.execute('begin')\n"
            "c.execute(\"update t set a = 'z'\")\n"
            "os.kill(os.getpid(), 9)\n",
        ],
        check=False,
    )
    assert Path(f"{mirror.home_path}-journal").exists(), "no hot journal: void"

    working = mirror.open()

    assert _rows(working) == ["x" * 500] * 2000


def test_work_written_straight_to_the_share_is_not_run_over(tmp_path: Path) -> None:
    """The serial counts this working file's own copies and nothing else.

    So a share copy written by something else carries the same serial and
    loses: the working file opens, and the first copy ten seconds later
    puts it over the newer one, with nothing said and nothing kept. Three
    things write the share that way, and one of them is XtalFlow's own
    fallback for when there is nowhere local to work.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work in the usual way")
    assert mirror.snapshot(verify=True)
    mirror.close(wait_seconds=1.0)

    _database(mirror.home_path, "written straight to the share")

    again = _mirror(tmp_path)
    opened = again.open()

    assert "written straight to the share" in _rows(opened)
    assert list(again.working_path.parent.glob("*.superseded-*"))
    again.snapshot(verify=True)
    assert "written straight to the share" in _rows(mirror.home_path)


def test_a_share_copy_that_cannot_be_read_at_all_stops_the_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cannot tell must not become fine to write over.

    Reading the share can fail for reasons that are not "it is not there":
    a stale handle after the server restarts, a share that went away
    mid-session. Treating that as "unchanged" is how an older database
    ends up over a newer one.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work")
    assert mirror.snapshot(verify=True)

    real_open = Path.open

    def refuse(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self == mirror.home_path:
            raise OSError(116, "Stale file handle")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse)

    with pytest.raises(HomeCopyUnreadable):
        _mirror(tmp_path).open()


def test_a_sidecar_full_of_nonsense_does_not_kill_the_opening(
    tmp_path: Path,
) -> None:
    """A number that is not one is still valid JSON.

    The int() calls sat outside the try, so {"serial": "abc"} raised out of
    open() past everything main() catches. The program is launched from an
    icon: there is no terminal for that traceback to land in, and the
    window simply never appears.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    mirror.state_path.parent.mkdir(parents=True, exist_ok=True)
    mirror.state_path.write_text('{"serial": "abc", "size": null}')

    assert _rows(mirror.open()) == ["first"]


def test_a_share_that_cannot_be_looked_at_does_not_become_an_empty_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """exists() answers False to every error, not only to "it is not there".

    A stale handle after the server restarts reads as "no database here",
    and the step after that answer is to open a new empty one and copy it
    over the real thing ten seconds later.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "the only copy")
    real_stat = Path.stat

    def stale(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self == mirror.home_path:
            raise OSError(116, "Stale file handle")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stale)

    with pytest.raises(HomeCopyUnreadable):
        mirror.open()
    assert not mirror.working_path.exists()


def test_another_database_copy_in_flight_is_left_alone(tmp_path: Path) -> None:
    """Two databases can be open at once: the lock is per database. And the
    share is shared, so a second machine's copy of this same database can
    be in flight in that folder while this one starts.

    The sweep took any *.tmp-* in either folder, so a window starting
    deleted the file another was between writing and renaming - and
    renaming nothing is what follows.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    from xtalflow.infrastructure.mirrored_database import _HOST

    mirror.home_path.parent.mkdir(parents=True, exist_ok=True)
    another_database = mirror.home_path.with_name(
        f"another.sqlite3.tmp-{_HOST}-9999-0"
    )
    another_database.write_bytes(b"a copy of a different database, in flight")
    another_machine = mirror.home_path.with_name(
        f"{mirror.home_path.name}.tmp-someotherhost-9999-0"
    )
    another_machine.write_bytes(b"the same database, from a machine that is not this one")
    ours = mirror.home_path.with_name(f"{mirror.home_path.name}.tmp-{_HOST}-9999-0")
    ours.write_bytes(b"ours, interrupted")

    mirror.open()

    assert another_database.exists(), "another database's copy in flight was deleted"
    assert another_machine.exists(), "another machine's copy in flight was deleted"
    assert not ours.exists(), "our own leftover was not cleared"


def test_the_local_sidecar_is_written_before_the_share_one(
    tmp_path: Path,
) -> None:
    """A kill between the two: the order decides which way it goes wrong.

    Share first left it claiming a serial this machine had not reached, so
    the next start read the true working file as superseded and set it
    aside. Local first is harmless - a local serial ahead of the share
    means the working file wins, which it should.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work")
    written: list[Path] = []
    put = MirroredDatabase._put

    def watch(payload: bytes, destination: Path) -> None:
        written.append(destination)
        put(payload, destination)

    object.__setattr__(mirror, "_put", watch)
    assert mirror.snapshot()

    assert written == [mirror.local_state_path, mirror.state_path], written


def test_the_backup_taken_before_a_schema_change_goes_to_the_share(
    tmp_path: Path,
) -> None:
    """"No backup, no upgrade" - and then the backup was put on local disk.

    Beside the working copy, where what clears /var/tmp reaches it after
    thirty days and the share never does. It is the only copy of the schema
    as it was before XtalFlow changed it.
    """
    from xtalflow.infrastructure.review_store import SQLiteReviewStore

    mirror = MirroredDatabase(tmp_path / "share" / "reviews.sqlite3")
    mirror.home_path.parent.mkdir(parents=True, exist_ok=True)
    older = SQLiteReviewStore(mirror.home_path)
    older.close()
    connection = sqlite3.connect(mirror.home_path)
    connection.execute("PRAGMA user_version = 1")  # an older schema
    connection.close()

    assert main(
        [
            "--root",
            str(tmp_path),
            "--allow-local-image-root",
            "--plate",
            "1070",
            "--plate-format",
            SWISSCI_MIDI_3_LENS.id,
            "--review-db",
            str(mirror.home_path),
        ]
    ) == 2

    on_the_share = list(mirror.home_path.parent.glob("*.bak"))
    assert on_the_share, "no backup was taken at all, so this proves nothing"
    assert not list(local_folder().glob("*.bak")), "the backup is on local disk"


def test_the_copy_that_loses_is_kept_where_the_sweep_cannot_reach_it(
    tmp_path: Path,
) -> None:
    """It is somebody's afternoon, and local disk is not where it belongs.

    What clears /var/tmp reaches it in thirty days, and a reinstalled
    machine sooner.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "the work that is about to lose")
    assert mirror.snapshot(verify=True)
    _database(mirror.home_path, "written straight to the share")

    _mirror(tmp_path).open()

    kept = list(mirror.home_path.parent.glob("*.superseded-*"))
    assert kept, "nothing was kept on the share"
    assert "the work that is about to lose" in _rows(kept[0])


def test_two_copies_never_run_at_the_same_time(tmp_path: Path) -> None:
    """close() starts a second copy while the ticker is still stuck.

    Which is what a stall produces, and the two used the same temporary
    names: each read the other's half-written file, each deleted the
    other's in its own finally, and whichever renamed first left the other
    writing into the live copy on the share.
    """
    import threading

    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work")
    inside: list[str] = []
    real_write_out = mirror._write_out

    def slow(source: Path, temporary: Path, destination: Path) -> None:
        inside.append("in")
        time.sleep(0.2)
        inside.append("out")
        real_write_out(source, temporary, destination)

    object.__setattr__(mirror, "_write_out", slow)
    both = [
        threading.Thread(target=lambda: mirror.snapshot()),
        threading.Thread(target=lambda: mirror.snapshot(verify=True)),
    ]
    for thread in both:
        thread.start()
    for thread in both:
        thread.join(timeout=5)

    # Asked, rather than assumed: join(timeout) returns either way, and a
    # second thread deadlocked before _write_out leaves ["in", "out"],
    # which would otherwise read as "one at a time, as intended".
    assert not any(thread.is_alive() for thread in both), "a copy is still stuck"
    # Never "in in". One "in out" is honest too: the second finds nothing
    # changed and says so, which it can only do after the first let go.
    assert inside in (["in", "out"], ["in", "out", "in", "out"]), inside


def test_the_score_file_is_looked_for_on_the_share(tmp_path: Path) -> None:
    """It holds one table nothing can rebuild, so not on swept local disk.

    mark_ordering is the order in force the first time each image was
    marked. The four accounts here have 1381 rows of it, in the home
    folder; looking beside the working copy finds nothing and starts again
    from empty.
    """
    from xtalflow.infrastructure.crystal_score_store import crystal_score_database
    from xtalflow.infrastructure.review_store import SQLiteReviewStore

    mirror = MirroredDatabase(tmp_path / "share" / "reviews.sqlite3")
    mirror.home_path.parent.mkdir(parents=True, exist_ok=True)
    working = mirror.open()
    store = SQLiteReviewStore(working, home_path=mirror.home_path)
    try:
        where = crystal_score_database(store.home_path, "crystal_scores.sqlite3")
    finally:
        store.close()

    assert where.parent == mirror.home_path.parent, where
    assert where.parent != mirror.working_path.parent


def test_the_window_is_told_when_the_database_under_it_has_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log line is not telling anybody: this is launched from an icon.

    And this particular line means every change made from here on will be
    lost when the window closes, which is worth a dialog in the way that
    almost nothing else is.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    mirror.open()
    mirror.snapshot()
    mirror.working_path.unlink()

    assert not mirror.snapshot()

    told = mirror.things_to_tell()
    assert [urgency for urgency, _ in told] == ["stop"], told
    assert str(mirror.working_path) in told[0][1]
    assert mirror.things_to_tell() == [], "said twice"


def test_a_share_that_will_not_take_the_copy_is_mentioned_once(
    tmp_path: Path,
) -> None:
    """Every ten seconds, for as long as a stall lasts, would be nagging.

    And it is the mild one: the working file is the real one and nothing is
    lost while the window stays open.
    """
    if os.getuid() == 0:
        pytest.skip("a mode of 0500 does not stop root, so this would prove nothing")
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work")
    mirror.home_path.parent.chmod(0o500)
    try:
        for _ in range(3):
            Path(working).touch()
            assert not mirror.snapshot()
    finally:
        mirror.home_path.parent.chmod(0o700)

    told = mirror.things_to_tell()
    assert len(told) == 1, told
    assert told[0][0] == "note"


def test_the_startup_message_reaches_the_window_and_not_only_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end, because queueing a sentence nobody collects is the same
    as the log line it replaced.

    The share holding a database this machine did not put there is decided
    in open(), before there is a window, so the window has to come and get
    it rather than wait for the first tick.
    """
    from xtalflow.ui.review_widgets import StatusMessageLabel

    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "first")
    first = MirroredDatabase(share)
    _database(first.open(), "what this machine held")
    assert first.snapshot(verify=True)
    first.close(wait_seconds=1.0)
    _database(share, "written by something else")

    shown: list[str] = []
    monkeypatch.setattr(
        StatusMessageLabel,
        "show_message",
        lambda self, message: shown.append(message),
    )

    assert main(
        [
            "--root",
            str(tmp_path),
            "--allow-local-image-root",
            "--plate",
            "1070",
            "--plate-format",
            SWISSCI_MIDI_3_LENS.id,
            "--review-db",
            str(share),
        ]
    ) == 2

    about_the_database = [
        message for message in shown if "had been changed by something other" in message
    ]
    assert about_the_database, shown


def test_a_working_file_with_no_note_beside_it_is_not_guessed_at(
    tmp_path: Path,
) -> None:
    """"No note" was being read as "serial 0", which loses every comparison.

    So whichever of the two copies is the newer gets set aside: a note
    swept on its own, or deleted, and the share's older database becomes
    the one in use.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work only this machine has")
    assert mirror.snapshot(verify=True)
    _database(mirror.home_path, "an older database put back by hand")
    mirror.local_state_path.unlink()

    with pytest.raises(CannotTellWhichCopyIsReal):
        _mirror(tmp_path).open()

    assert "work only this machine has" in _rows(mirror.working_path)
    assert not list(mirror.working_path.parent.glob("*.superseded-*"))


def test_a_working_file_has_a_note_from_the_moment_it_exists(
    tmp_path: Path,
) -> None:
    """Or a kill in the first ten seconds leaves one that cannot be judged.

    The note used to be written by the first copy, which is ten seconds
    after the working file appears.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")

    mirror.open()

    assert mirror.local_state_path.exists()
    here = MirrorState.read(mirror.local_state_path)
    assert here is not None and here.digest == _digest(mirror.home_path)


def test_a_share_copy_that_went_away_is_not_made_again_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between looking and opening, the file can go.

    A plain connect then makes an empty database at that path, backs it up
    here, and the schema and every later copy go over whatever the share
    was meant to hold.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    real_stat = Path.stat
    taken = {"away": False}

    def vanish(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        outcome = real_stat(self, *args, **kwargs)
        if self == mirror.home_path and not taken["away"]:
            taken["away"] = True
            mirror.home_path.unlink()
        return outcome

    monkeypatch.setattr(Path, "stat", vanish)

    with pytest.raises(HomeCopyUnreadable):
        mirror.open()
    assert not mirror.home_path.exists(), "an empty database was put on the share"


def test_a_share_with_no_note_beside_it_does_not_end_the_startup(
    tmp_path: Path,
) -> None:
    """A silent share is a share making no claim, which is a fair reading.

    A silent working file is not, and the two were being told apart by
    guards spread over four branches. One was missed: the conflict branch
    moved the working file aside and then read a serial off nothing, which
    ends an icon launch with no window and no message, and leaves no
    working file behind either.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    working = mirror.open()
    _database(working, "work this machine has")
    assert mirror.snapshot(verify=True)
    _database(mirror.home_path, "replaced on the share")
    mirror.state_path.unlink()

    again = _mirror(tmp_path)
    opened = again.open()

    assert "replaced on the share" in _rows(opened)
    assert again.working_path.exists(), "left with no working file at all"
    kept = list(again.working_path.parent.glob("*.superseded-*"))
    assert kept and "work this machine has" in _rows(kept[0])


def test_the_note_records_the_database_that_was_actually_taken(
    tmp_path: Path,
) -> None:
    """And not what the share's own note claims is sitting there.

    A share replaced without its note being updated leaves a stale digest.
    Copying that into the local note makes the next start read two
    identical databases as a conflict and set one aside for nothing.
    """
    mirror = _mirror(tmp_path)
    _database(mirror.home_path, "first")
    mirror.open()
    assert mirror.snapshot(verify=True)
    # The share moves on; its note is left saying what used to be there.
    _database(mirror.home_path, "replaced without touching the note")
    mirror.working_path.unlink()
    mirror.local_state_path.unlink()

    again = _mirror(tmp_path)
    again.open()

    here = MirrorState.read(again.local_state_path)
    assert here is not None
    assert here.digest == _digest(again.home_path)
    # Which is the point: nothing is set aside on the next start.
    third = _mirror(tmp_path)
    third.open()
    assert not list(third.working_path.parent.glob("*.superseded-*"))


def test_a_working_copy_left_under_the_old_name_is_taken_over(tmp_path: Path) -> None:
    """The afternoon that had not reached the share yet, after a rename.

    The working file was named after the resolved home path and is now
    named after the path as written. Without taking the old one over, the
    first start after that change looks where nothing has ever written,
    finds nothing, takes the copy from the share - and the real database,
    with the work that had not been copied yet, is left in the same folder
    under a name nobody looks for.
    """
    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "on the share")
    mirror = _mirror(tmp_path)
    mirror.folder.mkdir(parents=True, exist_ok=True)
    older = mirror.folder / f"{'a' * 16}-reviews.sqlite3"
    _database(older, "the afternoon nobody copied")
    (mirror.folder / f"{older.name}.mirror").write_text(
        MirrorState(7, _not_this_machine(), "", 0, "").as_json(), encoding="utf-8"
    )

    working = mirror.open()

    assert _rows(working) == ["the afternoon nobody copied"]
    assert not older.exists()
    assert MirrorState.read(mirror.local_state_path).serial == 7


def test_two_working_copies_of_one_name_are_not_guessed_between(
    tmp_path: Path,
) -> None:
    """Two homes with one filename land in one folder. Guessing opens the
    wrong afternoon, and the one not opened would be copied over."""
    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "on the share")
    mirror = _mirror(tmp_path)
    mirror.folder.mkdir(parents=True, exist_ok=True)
    for name in ("a" * 16, "b" * 16):
        _database(mirror.folder / f"{name}-reviews.sqlite3", f"from {name}")

    working = mirror.open()

    assert _rows(working) == ["on the share"]
    for name in ("a" * 16, "b" * 16):
        assert (mirror.folder / f"{name}-reviews.sqlite3").exists()
    assert any("more than one working copy" in said for _, said in mirror.things_to_tell())


def test_nothing_asks_the_filesystem_about_the_home_path_to_name_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Naming the working copy must not be a call that can hang.

    realpath() named it, and realpath() is a filesystem call. On a home
    share that has stalled it neither raises nor returns, and this
    constructor runs before the window, before the log, and before
    anything that could say what is happening. Measured on anode7 against
    a share stalled for real: the program sat here until it was killed.
    """
    import os.path

    def refuse(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("realpath was asked about a path that can stall")

    monkeypatch.setattr(os.path, "realpath", refuse)

    mirror = MirroredDatabase(
        tmp_path / "share" / "reviews.sqlite3", folder=tmp_path / "local"
    )

    assert mirror.working_path.name.endswith("-reviews.sqlite3")


# ---- saying so when the share has fallen behind -------------------------
#
# A stalled share is the one failure that announces nothing. It does not
# refuse and it does not answer, so there is no error to report, and the
# window goes on saying "Saved locally" - which is true and is the whole of
# what it knows. These pin the only sign there is: an attempt that started
# and has not come back.


def test_a_copy_in_flight_for_a_moment_is_not_news() -> None:
    """Every copy is in flight for the fraction of a second it takes."""
    standing = ShareCopy(reached_the_share=100.0, trying_since=109.0)

    assert standing.behind_for(now=110.0, patience=20.0) is None


def test_a_copy_still_in_flight_long_after_it_should_have_finished_is_news() -> None:
    standing = ShareCopy(reached_the_share=100.0, trying_since=110.0)

    assert standing.behind_for(now=140.0, patience=20.0) == pytest.approx(30.0)


def test_nothing_in_flight_is_the_ordinary_state_and_is_not_news() -> None:
    """Between ticks there is no copy running and the share is current."""
    standing = ShareCopy(reached_the_share=100.0, trying_since=None)

    assert standing.behind_for(now=10_000.0, patience=20.0) is None


def test_a_copy_that_came_back_with_an_error_is_news_without_waiting() -> None:
    """A refusal is known at once; only a stall has to be waited out."""
    standing = ShareCopy(reached_the_share=100.0, trying_since=None, failing=True)

    assert standing.behind_for(now=101.0, patience=20.0) == pytest.approx(1.0)
    # And when this window never managed one at all, it still speaks - the
    # caller tests for None, so nought seconds behind is still behind.
    never = ShareCopy(reached_the_share=None, trying_since=None, failing=True)
    assert never.behind_for(now=101.0, patience=20.0) is not None


def test_the_mirror_remembers_when_bytes_last_landed_on_the_share(
    tmp_path: Path,
) -> None:
    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "one")
    mirror = MirroredDatabase(share, folder=tmp_path / "local")
    working = mirror.open()
    _database(working, "two")

    before = time.time()
    assert mirror.snapshot()
    standing = mirror.share_copy()

    assert standing.trying_since is None
    assert standing.reached_the_share is not None
    assert standing.reached_the_share >= before
    assert standing.behind_for(time.time(), patience=20.0) is None


def test_a_stalled_copy_leaves_its_attempt_showing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only sign there is. Nothing raises, so nothing else can be read.

    Measured on anode7 against a share stalled for real: the copy neither
    raised nor returned, and the window went on reporting a healthy save for
    as long as it was left.
    """
    import threading

    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "one")
    mirror = MirroredDatabase(share, folder=tmp_path / "local", every_seconds=0.05)
    working = mirror.open()
    _database(working, "two")

    stuck = threading.Event()
    let_through = threading.Event()

    def never_finishes(*args, **kwargs):  # type: ignore[no-untyped-def]
        stuck.set()
        let_through.wait(30)

    monkeypatch.setattr(MirroredDatabase, "_write_out", staticmethod(never_finishes))
    mirror.start()
    try:
        assert stuck.wait(5), "the copy never started"
        standing = mirror.share_copy()
        assert standing.trying_since is not None
        assert standing.reached_the_share is None
        # patience=0 because the question here is whether the attempt shows
        # at all; how long to wait before saying so is the window's.
        assert standing.behind_for(time.time(), patience=0.0) is not None
    finally:
        # Stop the ticker before letting the stall go, or quiet() waits on a
        # loop that is still starting fresh copies every fifty milliseconds.
        mirror.close(wait_seconds=0.05)
        let_through.set()
        assert mirror.quiet(timeout=10.0)


def test_asking_how_the_share_copy_stands_does_not_wait_for_the_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which is why share_copy() takes no lock.

    The thread holding the copying lock is the one stuck on the share, so a
    reader that waited for it would wait out the stall - in the window, on
    the thread that paints, in the act of reporting that very stall.
    """
    import threading

    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "one")
    mirror = MirroredDatabase(share, folder=tmp_path / "local", every_seconds=0.05)
    working = mirror.open()
    _database(working, "two")

    stuck = threading.Event()
    let_through = threading.Event()

    def never_finishes(*args, **kwargs):  # type: ignore[no-untyped-def]
        stuck.set()
        let_through.wait(30)

    monkeypatch.setattr(MirroredDatabase, "_write_out", staticmethod(never_finishes))
    mirror.start()
    try:
        assert stuck.wait(5), "the copy never started"
        began = time.monotonic()
        for _ in range(5):
            mirror.share_copy()
        elapsed = time.monotonic() - began
        assert elapsed < 1.0, f"five reads took {elapsed:.1f}s behind the stall"
    finally:
        # Stop the ticker before letting the stall go, or quiet() waits on a
        # loop that is still starting fresh copies every fifty milliseconds.
        mirror.close(wait_seconds=0.05)
        let_through.set()
        assert mirror.quiet(timeout=10.0)


def test_a_real_window_says_on_the_screen_that_the_share_has_fallen_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real window, the real label, a real copy stuck on the share.

    A widget test is not a look at the window and a stub is not a stall, so
    this builds the window, lets one copy really reach the share, really
    jams the next one, and reads what the status bar actually says. The
    scene it stands for: a morning's work on a machine whose share stopped
    answering at nine, and nothing on the screen that says so.
    """
    import threading
    from datetime import datetime

    from PyQt5.QtWidgets import QApplication

    from xtalflow.infrastructure import RockMakerImageRepository
    from xtalflow.infrastructure.review_store import SQLiteReviewStore
    from xtalflow.viewer import ViewerWindow

    application = QApplication.instance() or QApplication([])
    assert application is not None

    share = tmp_path / "share" / "reviews.sqlite3"
    _database(share, "one")
    mirror = MirroredDatabase(share, folder=tmp_path / "local", every_seconds=0.05)
    working = mirror.open()
    store = SQLiteReviewStore(working, home_path=share)

    # One copy that really lands, so there is a time to report afterwards.
    _database(working, "two")
    assert mirror.snapshot()
    reached = mirror.share_copy().reached_the_share
    assert reached is not None

    window = ViewerWindow(
        RockMakerImageRepository(tmp_path / "images", require_network_mount=False),
        store,
    )
    window.database_mirror = mirror
    try:
        # Nothing wrong: the label stays out of the way. A line that is
        # always there is a line nobody reads.
        window._show_how_the_share_copy_stands()
        assert window.share_copy_status.isHidden()

        stuck = threading.Event()
        let_through = threading.Event()

        def never_finishes(*args, **kwargs):  # type: ignore[no-untyped-def]
            stuck.set()
            let_through.wait(30)

        monkeypatch.setattr(
            MirroredDatabase, "_write_out", staticmethod(never_finishes)
        )
        _database(working, "three")
        mirror.start()
        assert stuck.wait(5), "the copy never started"
        # Stuck is not yet late. The window waits twice the copying interval
        # before saying anything, because every copy is in flight for the
        # moment it takes and that is not news - so wait that out, in the
        # same terms the window uses, and then ask.
        time.sleep(mirror.every_seconds * 2 + 0.05)
        window._show_how_the_share_copy_stands()

        assert not window.share_copy_status.isHidden()
        said = window.share_copy_status.text()
        assert "Share copy stalled" in said
        assert datetime.fromtimestamp(reached).strftime("%H:%M") in said
        # The explanation goes in the tooltip, where there is room for it:
        # the line itself has to fit in a status bar beside three others.
        assert "none of it is lost" in window.share_copy_status.toolTip()
    finally:
        let_through.set()
        mirror.close(wait_seconds=0.05)
        assert mirror.quiet(timeout=10.0)
        store.close()
        window.deleteLater()
