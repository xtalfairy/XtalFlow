"""The log has to hold up on the morning it is needed, which is a bad one."""

from __future__ import annotations

import getpass
import logging
import os
import socket
import threading
import time
from pathlib import Path

import pytest

from xtalflow.infrastructure import operations_log


@pytest.fixture(autouse=True)
def fresh_logger(monkeypatch):
    """Start each test with the module unconfigured and the logger empty."""
    logger = logging.getLogger(operations_log.LOGGER_NAME)
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    for filter_ in tuple(logger.filters):
        logger.removeFilter(filter_)
    monkeypatch.setattr(operations_log, "_configured", False)
    yield
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def _lines(directory: Path) -> list[str]:
    return (directory / "xtalflow.log").read_text(encoding="utf-8").splitlines()


def test_a_line_says_when_where_who_and_which_process(tmp_path: Path) -> None:
    """One line out of a mail has to stand on its own.

    Two accounts on one server write two files and two copies of the program
    in one account write the same one, so the account and the pid are on
    every line, not in a header nobody will have.
    """
    operations_log.configure(tmp_path)
    operations_log.event("share", key="echo650", mounted=False)
    line = _lines(tmp_path)[0]

    assert "share key=echo650 mounted=False" in line
    assert "pid=" in line
    assert "@" in line  # account@host
    # The offset, because the reader may be in another zone than the server.
    assert line[:4].isdigit()
    assert "+" in line.split()[1] or "-" in line.split()[1]


def test_the_log_never_brings_the_program_down(tmp_path: Path, monkeypatch) -> None:
    """A program that dies because it could not log is worse than a silent one.

    This is called from worker threads, from excepthooks and from the middle
    of a save, so there is no caller in a position to handle it.
    """
    operations_log.configure(tmp_path)

    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        logging.getLogger(operations_log.LOGGER_NAME), "info", explode
    )
    monkeypatch.setattr(
        logging.getLogger(operations_log.LOGGER_NAME), "error", explode
    )

    # None of these may raise.
    operations_log.event("share", key="echo650")
    operations_log.problem("mxlive-read", path="samples/BL-5C/")
    try:
        raise ValueError("nothing")
    except ValueError:
        operations_log.exception("unhandled-exception")


def test_a_folder_that_cannot_be_written_falls_back_and_says_so(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A read-only home is the case this has to survive, not the one it fails on.

    At BL-5C the home is network storage, so the folder this wants may be
    away exactly when a share going away is the thing worth recording.
    """
    refused = tmp_path / "refused"
    refused.write_text("not a directory", encoding="utf-8")
    fallback = tmp_path / "fallback"
    monkeypatch.setattr(operations_log, "default_log_directory", lambda: refused)
    monkeypatch.setattr(operations_log, "FALLBACK_ROOT", fallback)
    path = operations_log.configure()

    assert path is not None
    assert fallback in path.parents

    operations_log.event("startup")

    assert "startup" in _lines(path)[0]


def test_with_nowhere_to_write_the_program_goes_on_and_says_once(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """No log at all is survivable; an operator looking for the file is owed why."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(operations_log, "default_log_directory", lambda: blocked)
    monkeypatch.setattr(operations_log, "FALLBACK_ROOT", blocked)

    assert operations_log.configure() is None
    assert "without one" in capsys.readouterr().err

    operations_log.event("share", key="echo650")  # Must not raise.


@pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnhandledThreadExceptionWarning"
)
def test_a_worker_thread_that_dies_leaves_its_traceback(tmp_path: Path) -> None:
    """The one place a worker's traceback can be caught.

    A worker dying took its reason with it: the window showed a step that
    never finished and there was nothing to read afterwards.
    """
    operations_log.configure(tmp_path)
    before = threading.excepthook
    try:
        operations_log.install_exception_hooks()
        thread = threading.Thread(target=lambda: 1 / 0, name="share-reader")
        thread.start()
        thread.join()
    finally:
        threading.excepthook = before
    written = "\n".join(_lines(tmp_path))

    assert "unhandled-exception thread=share-reader" in written
    assert "ZeroDivisionError" in written


def test_a_field_with_a_space_is_still_one_field(tmp_path: Path) -> None:
    """grep for a path is the common way this is read."""
    operations_log.configure(tmp_path)
    operations_log.event("worksheet-file", path="/data/users/a b/x.csv", where="held")
    line = _lines(tmp_path)[0]

    assert 'path="/data/users/a b/x.csv"' in line
    assert "where=held" in line


def test_the_startup_line_names_the_build_and_the_profile(tmp_path: Path) -> None:
    """Half of diagnosing a report is knowing which build and which profile.

    The development settings create missing instrument folders and the
    operating ones refuse to, and the same symptom means different things
    under each.
    """
    from dataclasses import replace

    from xtalflow.settings import DEFAULT_SETTINGS

    operations_log.configure(tmp_path)
    operations_log.record_startup(
        replace(DEFAULT_SETTINGS, create_missing_instrument_roots=False),
        profile="operating",
    )
    written = "\n".join(_lines(tmp_path))

    assert "profile=operating" in written
    assert "setting name=create_missing_instrument_roots value=False" in written
    assert "instrument id=echo650" in written
    assert "commit=" in written


def test_no_key_and_no_signature_is_ever_written(tmp_path: Path) -> None:
    """MxLive is reached with the account's private key, signed into the URL.

    The log is the one place that must not hold it. Only the path of the key
    file is ever named, never what is in it.
    """
    from dataclasses import replace
    from pathlib import Path as _Path

    from xtalflow.settings import DEFAULT_SETTINGS

    operations_log.configure(tmp_path)
    operations_log.record_startup(
        replace(
            DEFAULT_SETTINGS,
            mxlive_key_path=_Path("/data/users/tester/.config/mxdc/keys.dsa"),
        )
    )
    written = "\n".join(_lines(tmp_path))

    assert "keys.dsa" in written  # The path is useful and safe.
    assert "BEGIN" not in written
    assert "PRIVATE" not in written


def test_diagnostics_can_be_copied_without_hunting_for_the_log(
    tmp_path: Path, monkeypatch
) -> None:
    """A report that says "it did not work this morning" cannot be acted on.

    So the build, the profile, the shares as last read and the end of the
    log go on the clipboard in one action, instead of somebody being asked
    to find and paste them by hand under time pressure.
    """
    from dataclasses import replace

    from PyQt5.QtWidgets import QApplication

    from xtalflow.infrastructure import RockMakerImageRepository, SQLiteReviewStore
    from xtalflow.infrastructure.mounts import ShareState
    from xtalflow.settings import DEFAULT_SETTINGS
    from xtalflow.viewer import ViewerWindow

    app = QApplication.instance() or QApplication([])
    operations_log.configure(tmp_path)
    operations_log.event("share", key="echo650", mounted=False, detail="not mounted")
    window = ViewerWindow(
        RockMakerImageRepository(tmp_path),
        SQLiteReviewStore(tmp_path / "reviews.sqlite3"),
        settings=replace(DEFAULT_SETTINGS, fragment_library_directory=tmp_path),
    )
    window._share_states = (
        ShareState("echo650", "ECHO 650", Path("/smbmount/echo"), False, "not mounted"),
    )
    window.copy_diagnostics()
    copied = QApplication.clipboard().text()

    assert "XtalFlow " in copied
    assert "echo650 mounted=False" in copied
    assert "/smbmount/echo" in copied
    # The log itself, so nobody has to be told where it is first.
    assert "share key=echo650" in copied
    assert str(tmp_path) in copied
    window.close()
    app.processEvents()


def test_with_no_log_the_folder_action_says_so_instead_of_opening_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    """Nothing opened and nothing said is the one answer that wastes time."""
    from dataclasses import replace

    from PyQt5.QtWidgets import QApplication, QMessageBox

    from xtalflow.infrastructure import RockMakerImageRepository, SQLiteReviewStore
    from xtalflow.settings import DEFAULT_SETTINGS
    from xtalflow.viewer import ViewerWindow

    app = QApplication.instance() or QApplication([])
    window = ViewerWindow(
        RockMakerImageRepository(tmp_path),
        SQLiteReviewStore(tmp_path / "reviews.sqlite3"),
        settings=replace(DEFAULT_SETTINGS, fragment_library_directory=tmp_path),
    )
    said: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "information",
        lambda *args, **kwargs: said.append(args[2] if len(args) > 2 else ""),
    )
    opened: list[object] = []
    monkeypatch.setattr(
        "xtalflow.viewer.QDesktopServices.openUrl", lambda url: opened.append(url)
    )
    window.open_log_folder()

    assert not opened
    assert said and "no operations log" in said[0].lower()
    # And the other action still works, which is what it points at.
    window.copy_diagnostics()

    assert "no log was opened" in QApplication.clipboard().text()
    window.close()
    app.processEvents()


def test_diagnostics_say_how_big_the_window_is(tmp_path: Path) -> None:
    """The one thing a report of cut-off text could not say.

    A user reported that the image filter and the well box were cut off.
    Finding the screen size then took a hunt through Xorg logs on the
    beamline server, which gave the console's mode - not the size of the
    window being looked at, and those differ whenever somebody is connected
    remotely. Every label here is laid out in pixels, so this is the first
    number anyone needs and it was the one number missing.

    Font and DPI are in the line too: the same label needs different widths
    in different fonts, which is why a measurement taken on a Mac does not
    settle what happens on CentOS.
    """
    from dataclasses import replace

    from PyQt5.QtWidgets import QApplication

    from xtalflow.infrastructure import RockMakerImageRepository, SQLiteReviewStore
    from xtalflow.settings import DEFAULT_SETTINGS
    from xtalflow.viewer import ViewerWindow

    app = QApplication.instance() or QApplication([])
    operations_log.configure(tmp_path)
    window = ViewerWindow(
        RockMakerImageRepository(tmp_path),
        SQLiteReviewStore(tmp_path / "reviews.sqlite3"),
        settings=replace(DEFAULT_SETTINGS, fragment_library_directory=tmp_path),
    )
    window.resize(1366, 800)
    window.show()
    app.processEvents()

    window.copy_diagnostics()
    copied = QApplication.clipboard().text()

    assert "window 1366x800" in copied
    assert "windowed" in copied
    for expected in ("screen ", "dpi", "ratio ", "font "):
        assert expected in copied, expected

    # Nothing about the person in this line: a diagnostic is pasted into a
    # message to somebody else, so what is added here is the shape of the
    # machine and not who is sitting at it. The log's own path is a separate
    # matter and has always been in here, deliberately.
    size_line = next(line for line in copied.splitlines() if line.startswith("window "))
    assert getpass.getuser() not in size_line

    window.close()
    app.processEvents()


def test_the_log_is_not_on_the_home_share(tmp_path: Path, monkeypatch) -> None:
    """The one thing this module says about itself, now true of it.

    "It is on local disk", says the docstring, because a log behind a share
    that dropped cannot record the share dropping. It was under
    ~/.local/state, which at BL-5C is the home share. A stalled hard mount
    does not raise - the mkdir that opens this log never returns - and the
    program hung in the first statement of main() with no window, no
    message and no log to say why. Measured on anode7 against a share
    stalled for real: forty seconds, nothing written anywhere.
    """
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("XTALFLOW_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))

    where = operations_log.default_log_directory()

    assert (tmp_path / "local") in where.parents
    assert (tmp_path / "home") not in where.parents


@pytest.fixture
def home_elsewhere(tmp_path: Path, monkeypatch):
    """A home that is not where the log is written, as at BL-5C."""
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    return tmp_path / "home" / ".local" / "state" / "XtalFlow" / "logs"


def _copies(directory: Path) -> list[Path]:
    return sorted(directory.glob("xtalflow-*.log"))


def test_the_copy_on_the_home_holds_this_session(
    tmp_path: Path, home_elsewhere: Path
) -> None:
    """/var/tmp is swept at thirty days; a beamtime is asked about later.

    The log stays on local disk, because that is the only place it can be
    written when the share it has to describe is the thing that stalled.
    This is the second place to read it, written at the end of the run.
    """
    operations_log.configure(tmp_path)
    operations_log.event("share", key="echo650", mounted=False)

    target = operations_log.keep_a_copy()

    assert target is not None
    assert target.parent == home_elsewhere
    text = target.read_text(encoding="utf-8")
    assert "share key=echo650 mounted=False" in text
    # The reader of a copy is owed the original's path and the fact that the
    # copy is complete; a process that exits mid-write leaves no other sign.
    assert str(tmp_path / "xtalflow.log") in text
    assert text.rstrip().endswith(f"--- end of copy pid={os.getpid()} ---")


def test_a_swept_local_log_cannot_empty_the_copy(
    tmp_path: Path, home_elsewhere: Path, monkeypatch
) -> None:
    """The loss this would have caused had it replaced one fixed name.

    /var/tmp is swept and the local log starts again empty. A copy that
    overwrote would put that empty file over the months it is there to
    keep - the copy would destroy exactly what it was added to save.
    """
    operations_log.configure(tmp_path)
    operations_log.event("first-run", well="A1")
    operations_log.keep_a_copy()

    # The sweep: the local log and everything in it, gone.
    for handler in tuple(logging.getLogger(operations_log.LOGGER_NAME).handlers):
        logging.getLogger(operations_log.LOGGER_NAME).removeHandler(handler)
        handler.close()
    (tmp_path / "xtalflow.log").unlink()
    monkeypatch.setattr(operations_log, "_configured", False)
    operations_log.configure(tmp_path)
    operations_log.event("second-run", well="B2")
    operations_log.keep_a_copy()

    assert len(_copies(home_elsewhere)) == 1
    kept = _copies(home_elsewhere)[0].read_text(encoding="utf-8")
    assert "first-run well=A1" in kept
    assert "second-run well=B2" in kept


def test_the_copy_is_named_after_the_machine_that_wrote_it(
    tmp_path: Path, home_elsewhere: Path
) -> None:
    """One account on two machines has two local logs and one home.

    Under a single shared name the two would take turns overwriting each
    other, and appending to one name from two NFS clients is not safe
    either. The host is in the filename, not only on every line.
    """
    operations_log.configure(tmp_path)
    operations_log.event("startup")

    target = operations_log.keep_a_copy()

    assert target is not None
    assert socket.gethostname() in target.name


def test_only_this_run_is_copied_not_the_whole_file(
    tmp_path: Path, home_elsewhere: Path, monkeypatch
) -> None:
    """Otherwise every exit appends the file again and the home grows square."""
    (tmp_path / "xtalflow.log").write_text(
        "an older run that was already copied\n", encoding="utf-8"
    )
    operations_log.configure(tmp_path)
    operations_log.event("this-run", well="C3")

    target = operations_log.keep_a_copy()

    assert target is not None
    text = target.read_text(encoding="utf-8")
    assert "this-run well=C3" in text
    assert "an older run" not in text


def test_nothing_is_copied_when_the_log_is_already_on_the_home(
    tmp_path: Path, monkeypatch
) -> None:
    """A site that named the directory outright already has it there.

    Copying a file onto itself is the one way this could lose the lot.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    where = operations_log.configure()
    assert where == tmp_path / "XtalFlow" / "logs"
    operations_log.event("startup")

    assert operations_log.keep_a_copy() is None
    assert _copies(where) == []


def test_the_copy_does_not_wait_for_a_stalled_home(
    tmp_path: Path, home_elsewhere: Path, monkeypatch
) -> None:
    """The home is the share, and a stalled share does not fail.

    Measured on anode7: a write to a share stalled for real neither raises
    nor returns. This runs after the window is gone, but it runs before the
    process exits, and an exit that never happens is a window that is still
    in the task list with nothing on the screen.
    """
    started = threading.Event()

    def never_finishes(target: Path, payload: bytes) -> bool:
        started.set()
        threading.Event().wait(30.0)
        return True

    monkeypatch.setattr(operations_log, "_append", never_finishes)
    operations_log.configure(tmp_path)
    operations_log.event("startup")

    began = time.monotonic()
    target = operations_log.keep_a_copy(within=0.2)
    elapsed = time.monotonic() - began

    assert started.wait(1.0)
    assert target is None
    assert elapsed < 2.0, f"waited {elapsed:.1f}s on a stalled home"
    # Said on the local log, which is the one that is certainly writable.
    assert any("home-copy-not-finished" in line for line in _lines(tmp_path))


def test_every_way_out_of_main_leaves_the_copy(
    tmp_path: Path, home_elsewhere: Path, monkeypatch
) -> None:
    """Which is why it is in main() and not in closeEvent.

    A run that never opened a window is the run most worth reading
    afterwards: a refused database, a second window, a bad argument. Had the
    copy hung off the window closing, those would be the ones it missed.
    """
    from xtalflow import viewer

    monkeypatch.setattr(operations_log, "_configured", False)
    monkeypatch.setattr(
        operations_log, "default_log_directory", lambda: tmp_path / "local"
    )

    # --plate without --plate-format: out of main() before any window shows.
    assert viewer.main(["--plate", "1234"]) == 2

    copies = _copies(home_elsewhere)
    assert len(copies) == 1
    assert "startup version=" in copies[0].read_text(encoding="utf-8")
