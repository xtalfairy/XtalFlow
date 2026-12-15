"""The database lives on local disk; the share keeps a copy."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path

import pytest

from xtalflow.domain import SWISSCI_MIDI_3_LENS
from xtalflow.infrastructure.local_storage import local_folder
from xtalflow.infrastructure.mirrored_database import (
    HomeCopyUnreadable,
    MirrorState,
    MirroredDatabase,
)
from xtalflow.viewer import main


def _database(path: Path, *rows: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("create table if not exists t(a text)")
    connection.executemany("insert into t values (?)", [(row,) for row in rows])
    connection.commit()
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
            ahead.serial + 5, "anode6", "2026-12-15T10:00:00+00:00", 0, ""
        ).as_json().encode("utf-8"),
        mirror.state_path,
    )

    again = _mirror(tmp_path)
    assert "from the other machine" in _rows(again.open())
    kept = list((tmp_path / "local").glob("*.superseded-*"))
    assert len(kept) == 1, kept
    assert "here" in _rows(kept[0])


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

    A SQLite connection is never opened on the share while this runs, so the
    share never sees a lock. What lands there is bytes under a temporary
    name and then a rename.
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
        MirrorState(1, "anode6", "2026-12-15T10:00:00+00:00", 0, "")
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
    assert any("anode6" in line for line in said), said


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
    os.utime(working, (a_month_ago, a_month_ago))

    mirror.keep_young()

    assert working.stat().st_mtime > a_month_ago + 24 * 60 * 60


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
