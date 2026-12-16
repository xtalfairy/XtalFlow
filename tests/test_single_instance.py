"""One window per database."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from xtalflow.infrastructure import local_storage
from xtalflow.infrastructure.single_instance import (
    SingleInstanceLock,
    lock_folder,
)
from xtalflow.domain import SWISSCI_MIDI_3_LENS
from xtalflow.viewer import main


def test_a_second_claim_on_one_database_is_refused_and_says_who_has_it(
    tmp_path: Path,
) -> None:
    """Two windows writing one SQLite file is how it is damaged."""
    database = tmp_path / "reviews.sqlite3"
    held = SingleInstanceLock(database)
    assert held.acquire() is None
    try:
        refused = SingleInstanceLock(database).acquire()
        assert refused is not None
        assert refused.pid == str(os.getpid())
        assert "already open" in refused.sentence()
    finally:
        held.release()


def test_the_next_window_opens_once_the_first_has_let_go(tmp_path: Path) -> None:
    database = tmp_path / "reviews.sqlite3"
    first = SingleInstanceLock(database)
    assert first.acquire() is None
    first.release()

    second = SingleInstanceLock(database)
    assert second.acquire() is None
    second.release()


def test_another_database_is_not_held_by_this_one(tmp_path: Path) -> None:
    """--review-db on another file is another database, not another window."""
    held = SingleInstanceLock(tmp_path / "reviews.sqlite3")
    assert held.acquire() is None
    try:
        other = SingleInstanceLock(tmp_path / "other.sqlite3")
        assert other.acquire() is None
        other.release()
    finally:
        held.release()


def test_the_lock_is_not_kept_beside_the_database(tmp_path: Path) -> None:
    """The one place it must not be.

    At this beamline the database is on NFS, where the advisory locks SQLite
    uses are unreliable and where an open or a lock stalls for a minute and a
    half when the share does. A lock that stalls, or that is silently not
    held, is worse than none: it is believed.
    """
    database = tmp_path / "reviews.sqlite3"
    lock = SingleInstanceLock(database)
    assert lock.acquire() is None
    try:
        assert tmp_path not in lock.lock_path.parents
        assert lock.lock_path.parent == lock_folder()
        # Readable by this account alone: every account here runs its own.
        assert oct(lock.lock_path.parent.stat().st_mode)[-3:] == "700"
    finally:
        lock.release()


def test_a_note_nobody_managed_to_write_still_refuses(tmp_path: Path) -> None:
    """The holder takes the lock first and describes itself after.

    An empty note is reported as empty rather than guessed at: the refusal is
    true either way and only the detail is missing.
    """
    database = tmp_path / "reviews.sqlite3"
    held = SingleInstanceLock(database)
    assert held.acquire() is None
    try:
        held.lock_path.write_text("")
        refused = SingleInstanceLock(database).acquire()
        assert refused is not None
        assert refused.host == "" and refused.pid == ""
        assert "already open on this computer." in refused.sentence()
    finally:
        held.release()


def test_starting_a_second_viewer_on_one_database_stops_before_it_opens(
    tmp_path: Path, capsys
) -> None:
    """And says so where a terminal would show it.

    A plate that is not there, so that a run which gets past the lock ends
    in the 2 of a missing plate instead of in the event loop. A test that
    hangs when the guard is taken away is no evidence that the guard is
    what stopped this.
    """
    database = tmp_path / "reviews.sqlite3"
    held = SingleInstanceLock(database)
    assert held.acquire() is None
    try:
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
                str(database),
            ]
        ) == 3
        assert "already open" in capsys.readouterr().err
        # Nothing was opened: no database file was made beside the lock.
        assert not database.exists()
    finally:
        held.release()



def test_the_lock_is_not_kept_where_a_logout_can_take_it(tmp_path: Path) -> None:
    """Not /dev/shm, obvious though it looks for something short-lived.

    systemd's RemoveIPC deletes a user's POSIX shared memory - which is what
    files there are - when their last session ends, and this host leaves the
    setting at a commented default that systemd 219 will not report. A lock
    file taken away under a running window is the one failure this cannot
    detect: the next window makes its own file and locks that, and both
    believe they are alone.

    Nothing here needs a reboot to clear it. The lock lives in the kernel,
    on the open file rather than on its contents, so a lock file left behind
    by a machine that is gone is held by nobody and the next window takes it
    at once.
    """
    # Asserted on the policy and not only on the path: this machine has no
    # /dev/shm, so a path test alone would pass here whatever the rule said.
    assert "/dev/shm" not in local_storage.BASES
    lock = SingleInstanceLock(tmp_path / "reviews.sqlite3")
    assert Path("/dev/shm") not in lock.lock_path.parents


def test_a_lock_held_for_a_month_is_kept_too_young_to_sweep(
    tmp_path: Path,
) -> None:
    """The note is written once at startup and never again.

    So a window open for a month holds a lock file a month old, and what
    clears /var/tmp of what nobody has touched for thirty days runs here
    every day. A lock file taken away under the window holding it is the
    one failure this design cannot detect.
    """
    lock = SingleInstanceLock(tmp_path / "reviews.sqlite3")
    assert lock.acquire() is None
    try:
        a_month_ago = time.time() - 31 * 24 * 60 * 60
        os.utime(lock.lock_path, (a_month_ago, a_month_ago))

        lock.keep_young()

        assert lock.lock_path.stat().st_mtime > a_month_ago + 24 * 60 * 60
    finally:
        lock.release()


def test_a_folder_another_account_left_behind_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/var/tmp is writable by everyone and the name is the account's uid.

    So another of the eleven accounts on this machine can make the folder,
    or a link pointing wherever it likes, before XtalFlow first runs there.
    What it leaves then holds the database and the lock.
    """
    monkeypatch.delenv(local_storage.FOLDER_VARIABLE, raising=False)
    refused, allowed = tmp_path / "refused", tmp_path / "allowed"
    refused.mkdir()
    allowed.mkdir()
    monkeypatch.setattr(local_storage, "BASES", (str(refused), str(allowed)))
    somebody_else = refused / f"xtalflow-{os.getuid()}"
    somebody_else.mkdir()
    real_lstat = Path.lstat

    def not_ours(self):  # type: ignore[no-untyped-def]
        about = real_lstat(self)
        if self == somebody_else:
            return os.stat_result(
                (about.st_mode, about.st_ino, about.st_dev, about.st_nlink,
                 about.st_uid + 1, about.st_gid, about.st_size,
                 int(about.st_atime), int(about.st_mtime), int(about.st_ctime))
            )
        return about

    monkeypatch.setattr(Path, "lstat", not_ours)

    assert local_storage.local_folder().parent == allowed


def test_a_folder_of_ours_that_is_open_to_everyone_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ours, so it is used - but not left readable by the other accounts."""
    monkeypatch.delenv(local_storage.FOLDER_VARIABLE, raising=False)
    monkeypatch.setattr(local_storage, "BASES", (str(tmp_path),))
    loose = tmp_path / f"xtalflow-{os.getuid()}"
    loose.mkdir(mode=0o777)

    folder = local_storage.local_folder()

    assert folder == loose
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_the_lock_is_let_go_when_the_opening_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way out of main(), not only the one that worked.

    The process ends a moment later and the kernel lets go of the
    descriptor either way, so this costs nothing in use. It costs in a
    test, and in anything that calls main() twice: the second call is
    refused by the first call's own lock.
    """
    share = tmp_path / "share" / "reviews.sqlite3"
    share.parent.mkdir(parents=True)
    share.write_bytes(b"this is not a database")

    arguments = [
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
    assert main(arguments) == 4

    # Not 3, which is what "another window already has this database" is.
    assert main(arguments) == 4


def test_the_lock_is_kept_while_a_copy_is_still_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock says this window owns the database. A thread still writing
    to the share owns it too.

    close() is bounded on purpose - a window is shutting down and somebody
    is waiting - so it can return with a copy still going. Letting the lock
    go then says the database is free while it is not. The process ending a
    moment later lets it go, and takes the thread with it.
    """
    import threading

    from xtalflow.infrastructure.mirrored_database import MirroredDatabase

    share = tmp_path / "share" / "reviews.sqlite3"
    share.parent.mkdir(parents=True)
    connection = sqlite3.connect(share)
    connection.execute("create table t(a text)")
    connection.commit()
    connection.close()

    mirror = MirroredDatabase(share, folder=tmp_path / "local", every_seconds=0.05)
    working = mirror.open()
    sqlite3.connect(working).close()
    Path(working).touch()
    stuck = threading.Event()

    def never_finishes(*args, **kwargs):  # type: ignore[no-untyped-def]
        stuck.set()
        time.sleep(30)

    monkeypatch.setattr(mirror, "_write_out", never_finishes)
    mirror.start()
    assert stuck.wait(5), "the copy never started"

    assert mirror.close(wait_seconds=0.5) is False


def test_the_window_does_not_let_the_lock_go_with_a_copy_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision is in closeEvent, so main() is what exercises it.

    A window closing while a copy is still writing to the share has not
    finished owning the database, and the lock is what says so. Letting it
    go there tells the next window the database is free while the old one
    is still writing to it. The process ending lets it go a moment later,
    and takes that thread with it.
    """
    from xtalflow.infrastructure.mirrored_database import MirroredDatabase

    share = tmp_path / "share" / "reviews.sqlite3"
    share.parent.mkdir(parents=True)
    connection = sqlite3.connect(share)
    connection.execute("create table t(a text)")
    connection.commit()
    connection.close()

    # Kept, so that the copying this test really starts can be stopped at
    # the end of it: the stub never sets the stop event, and a thread still
    # copying into a folder pytest is about to delete is a different test's
    # failure.
    made: list[MirroredDatabase] = []
    born, shut = MirroredDatabase.__init__, MirroredDatabase.close

    def remember(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        born(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(MirroredDatabase, "__init__", remember)
    monkeypatch.setattr(MirroredDatabase, "close", lambda self, **_: False)
    let_go: list[bool] = []
    monkeypatch.setattr(
        SingleInstanceLock, "release", lambda self: let_go.append(True)
    )

    try:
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

        assert let_go == [], "the lock was let go while a copy was still running"
    finally:
        for mirror in made:
            shut(mirror, wait_seconds=2.0)
            assert mirror.quiet(timeout=10.0)


def test_main_keeps_the_lock_when_the_store_refuses_with_a_copy_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window is not the only place the lock is let go.

    When the review store refuses to open, main() has a mirror that was
    opened and must be closed - and close() always starts the last copy,
    whether or not the periodic thread was ever running. That copy can
    stall on the share exactly as any other does, and main() was letting
    the lock go without looking at what close() answered. A second window
    then starts, takes the lock, and writes to the share while the first
    process is still writing to it.
    """
    import threading

    import xtalflow.viewer as viewer
    from xtalflow.application.review_port import ReviewPersistenceError
    from xtalflow.infrastructure.mirrored_database import MirroredDatabase

    share = tmp_path / "share" / "reviews.sqlite3"
    share.parent.mkdir(parents=True)
    connection = sqlite3.connect(share)
    connection.execute("create table t(a text)")
    connection.commit()
    connection.close()

    made: list[MirroredDatabase] = []
    born = MirroredDatabase.__init__

    def remember(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        born(self, *args, **kwargs)
        made.append(self)

    stuck = threading.Event()
    let_through = threading.Event()

    def never_finishes(*args, **kwargs):  # type: ignore[no-untyped-def]
        stuck.set()
        let_through.wait(30)

    def refuse(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise ReviewPersistenceError("the working copy could not be opened")

    monkeypatch.setattr(MirroredDatabase, "__init__", remember)
    monkeypatch.setattr(MirroredDatabase, "_write_out", staticmethod(never_finishes))
    monkeypatch.setattr(viewer, "SQLiteReviewStore", refuse)
    let_go: list[bool] = []
    monkeypatch.setattr(
        SingleInstanceLock, "release", lambda self: let_go.append(True)
    )

    try:
        assert main(
            [
                "--root",
                str(tmp_path),
                "--allow-local-image-root",
                "--review-db",
                str(share),
            ]
        ) == 2
        assert stuck.wait(5), "the last copy never started"
        assert let_go == [], "the lock was let go while a copy was still running"
    finally:
        let_through.set()
        for mirror in made:
            mirror.quiet(timeout=10.0)


def test_a_real_window_closing_over_a_real_stalled_copy_keeps_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole of it, with nothing about the copy pretended.

    The two tests above meet at a boolean: one proves a stalled copy makes
    close() answer False, the other proves closeEvent does not let the lock
    go when it is told False. Neither puts a real copy in flight through a
    real window, which is what a reader of their names assumes. This does,
    and what it asks at the end is the question that matters: can a second
    window take the database while the first is still writing to it.
    """
    import threading

    from PyQt5.QtWidgets import QApplication

    from xtalflow.infrastructure import RockMakerImageRepository
    from xtalflow.infrastructure.mirrored_database import MirroredDatabase
    from xtalflow.infrastructure.review_store import SQLiteReviewStore
    from xtalflow.viewer import ViewerWindow

    # A QWidget cannot be built before this exists; without it the
    # interpreter aborts outright rather than raising.
    application = QApplication.instance() or QApplication([])
    assert application is not None

    share = tmp_path / "share" / "reviews.sqlite3"
    share.parent.mkdir(parents=True)
    connection = sqlite3.connect(share)
    connection.execute("create table t(a text)")
    connection.commit()
    connection.close()

    mirror = MirroredDatabase(share, folder=tmp_path / "local", every_seconds=0.05)
    working = mirror.open()
    store = SQLiteReviewStore(working, home_path=share)

    stuck = threading.Event()
    let_through = threading.Event()

    def never_finishes(*args, **kwargs):  # type: ignore[no-untyped-def]
        stuck.set()
        let_through.wait(30)

    monkeypatch.setattr(MirroredDatabase, "_write_out", staticmethod(never_finishes))
    # The real close(), and the real decision inside it - only the budget is
    # shortened, because closeEvent asks for five seconds and a test that
    # waits them out is five seconds of every suite run from here on.
    shut = MirroredDatabase.close
    monkeypatch.setattr(
        MirroredDatabase, "close", lambda self, **_: shut(self, wait_seconds=0.2)
    )

    lock = SingleInstanceLock(share)
    assert lock.acquire() is None

    window = ViewerWindow(
        RockMakerImageRepository(tmp_path / "images", require_network_mount=False),
        store,
    )
    window.single_instance = lock
    window.database_mirror = mirror
    mirror.start()
    try:
        assert stuck.wait(5), "the copy never started"
        window.close()
        assert SingleInstanceLock(share).acquire() is not None, (
            "a second window could take the database while the first was "
            "still writing to the share"
        )
    finally:
        let_through.set()
        assert mirror.quiet(timeout=10.0)
        lock.release()
        window.deleteLater()


def test_the_lock_is_named_without_asking_the_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same hang, one constructor earlier than the mirror's.

    main() takes the lock before it opens the mirror, and naming the lock
    called realpath() on the database path. On a stalled home share that
    does not return, so the program never reached the handler that would
    have said so.
    """
    import os.path

    def refuse(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("realpath was asked about a path that can stall")

    monkeypatch.setattr(os.path, "realpath", refuse)

    lock = SingleInstanceLock(tmp_path / "share" / "reviews.sqlite3")

    assert lock.lock_path.name.endswith(".lock")
