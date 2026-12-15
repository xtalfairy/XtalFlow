import getpass
import os

# Decide the installation before anything imports xtalflow: settings read the
# environment once, when the module is first imported. The operating server
# exports XTALFLOW_SETTINGS=operating for every login, so a run there would
# otherwise point the suite at the real image share and write worksheets into
# the instrument folders, which marks wells on the shared source plates.
os.environ.pop("XTALFLOW_SETTINGS", None)

import pytest


@pytest.fixture(autouse=True)
def _keep_the_error_hook_to_one_test():
    """Put ``sys.excepthook`` back after every test.

    ``viewer.main`` installs the window's own handler there and nothing takes
    it off again, which is right for the program and wrong for a suite: once
    one test has called ``main``, every later test runs under the handler of
    a window that has been closed. An exception inside a Qt slot does not
    return to its caller - PyQt5 would end the process, which is loud - but
    that leaked handler instead opened a modal error box, with no one to
    close it, and the run stopped where it stood. It took a sampled stack of
    a wedged process to find out why, because a hung run says nothing at all.

    Restoring it does not make slot exceptions harmless. It makes them loud
    again, which is the point.
    """
    import sys

    original = sys.excepthook
    try:
        yield
    finally:
        sys.excepthook = original


@pytest.fixture(autouse=True)
def _no_worker_outlives_its_test():
    """Stop any window's background work when the test that made it ends.

    A window detects its plate's wells ahead of the walk on a thread, and a
    test that never closes its window leaves that thread running: 192
    images, about half a minute, into a window nobody is looking at. One per
    test, all at once, and the suite ends up with a dozen of them competing
    for the cores the tests are being timed on - and, left running while Qt
    is torn down, aborting the process outright.

    The program closes its window; the suite often does not, because a test
    is over when its assertions are.
    """
    yield
    from PyQt5.QtWidgets import QApplication

    application = QApplication.instance()
    if application is None:
        return
    workers = []
    for widget in application.topLevelWidgets():
        if not hasattr(widget, "_calibration_prefetch_worker"):
            continue
        widget._calibration_prefetch_stop = True
        widget._crystal_stop_scoring = True
        widget._plate_listing_stop = True
        widget._closing = True
        # The timers as well as the threads, and before them: a poll left
        # running fires inside the NEXT test and writes this one's answers
        # into this one's database, which pytest is about to delete; and the
        # restart timer, left armed, starts a brand new worker and clears
        # the stop flag that was just set. Named rather than swept, so that
        # a timer added later is a name error here and not a quiet leak.
        for timer in (
            "_calibration_prefetch_poll",
            "_calibration_prefetch_restart",
            "_plate_listing_poll",
            "_crystal_scoring_timer",
            "_share_check_timer",
            "_keep_local_files_young",
            "_mirror_has_something_to_say",
        ):
            held = getattr(widget, timer, None)
            if held is not None:
                held.stop()
        workers.append(getattr(widget, "_calibration_prefetch_worker", None))
        # Scoring's thread is kept in a local that only its poll lambda
        # holds, so there is nothing here to join: the flag above stops it
        # between images, and its poll is stopped with the others.
        workers.append(getattr(widget, "_share_worker", None))
        workers.append(getattr(widget, "_plate_listing_worker", None))
        # And the copying, which is a thread of its own writing into the
        # folder pytest is about to delete. Its own close() joins it.
        mirror = getattr(widget, "database_mirror", None)
        if mirror is not None:
            mirror.close(wait_seconds=2.0)
            # And then waited for properly. close() is bounded on purpose
            # because a window is shutting down; a test is not, and a copy
            # still running writes into the folder pytest is about to take
            # away.
            assert mirror.quiet(timeout=10.0), "a copy outlived its test"
    for worker in workers:
        if worker is not None and worker.is_alive():
            # One image's detection is about a seventh of a second, and the
            # door is checked between images.
            worker.join(timeout=5.0)


def pytest_configure(config) -> None:
    """Refuse to run against any folder outside the repository."""
    from xtalflow.settings import DEFAULT_SETTINGS, PROJECT_ROOT

    outside = [
        path
        for path in (
            DEFAULT_SETTINGS.rmserver_root,
            # None asks for a folder of the running account's own, which is
            # never a folder of this repository's.
            DEFAULT_SETTINGS.worksheet_staging_directory or PROJECT_ROOT / "x",
            *(item.output_directory for item in DEFAULT_SETTINGS.instruments),
        )
        if PROJECT_ROOT not in path.parents
    ]
    if outside:
        raise pytest.UsageError(
            "the tests would read and write outside the repository: "
            + " · ".join(str(path) for path in outside)
        )


@pytest.fixture(autouse=True)
def isolated_user_config(tmp_path_factory, monkeypatch):
    """Keep viewer tests from reading or writing the developer's own files.

    XDG_STATE_HOME as well as XDG_CONFIG_HOME: main() opens the operations
    log, and the suite calls main() many times, so a run wrote the
    developer's real ~/.local/state and left the log of a test run where
    somebody would later read it as the log of a real session.

    XTALFLOW_LOCAL_DIR for the same reason one step further out: the working
    database and the lock are on local disk now, so without this a run left
    a file in /var/tmp for every database any test opened - 81 of them after
    one afternoon - and two runs at once would take each other's locks.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))
    monkeypatch.setenv(
        "XTALFLOW_LOCAL_DIR", str(tmp_path_factory.mktemp("local"))
    )


@pytest.fixture(autouse=True)
def fixed_local_user(monkeypatch):
    """Answer the same account name whoever runs the suite.

    The login name decides the MxLive identity and the folder worksheets are
    written to, and root is deliberately refused an upload until it is mapped
    to a real account, so a run as root would otherwise fail where a run as a
    researcher passes.
    """
    monkeypatch.setattr(getpass, "getuser", lambda: "tester")
