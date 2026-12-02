import threading
import time
from pathlib import Path

from xtalflow.infrastructure import mounts
from xtalflow.infrastructure.mounts import is_network_mount


MOUNT_TABLE = """\
/dev/sda1 / xfs rw 0 0
/dev/sdb1 /data xfs rw 0 0
//echo650/share /smbmount/echo650 cifs rw 0 0
//shifter/share\\040one /smbmount/shifter\\0401 smb3 rw 0 0
"""


def test_only_directories_inside_a_network_mount_are_accepted() -> None:
    assert is_network_mount(Path("/smbmount/echo650"), MOUNT_TABLE)
    assert is_network_mount(Path("/smbmount/echo650/scientist"), MOUNT_TABLE)
    assert is_network_mount(Path("/smbmount/shifter 1"), MOUNT_TABLE)
    assert not is_network_mount(Path("/smbmount/shifter2"), MOUNT_TABLE)
    assert not is_network_mount(Path("/smbmount/echo6500"), MOUNT_TABLE)
    assert not is_network_mount(Path("/data/echo650"), MOUNT_TABLE)


def test_bsd_mount_output_is_understood() -> None:
    from xtalflow.infrastructure.mounts import bsd_mount_table

    table = bsd_mount_table(
        "/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)\n"
        "//fbdd@echo650/share on /Volumes/echo 650 (smbfs, nodev, nosuid, mounted by fbdd)\n"
    )

    assert is_network_mount(Path("/Volumes/echo 650/scientist"), table)
    assert not is_network_mount(Path("/Users/fbdd/echo650"), table)


def test_a_share_is_mounted_or_it_is_not(tmp_path, monkeypatch) -> None:
    """Two states: a folder that is there but is not a share is no more usable."""
    from dataclasses import replace

    from xtalflow.infrastructure import mounts
    from xtalflow.settings import DEFAULT_SETTINGS, standard_instruments

    mounted = tmp_path / "echo650"
    local = tmp_path / "shifter1"
    for directory in (mounted, local):
        directory.mkdir()
    monkeypatch.setattr(
        mounts, "is_network_mount", lambda path, table=None: path == mounted
    )
    settings = replace(
        DEFAULT_SETTINGS,
        rmserver_root=mounted,
        instruments=standard_instruments(mounted, local, tmp_path / "gone"),
    )

    states = {state.key: state for state in mounts.share_states(settings)}

    assert [state.key for state in mounts.share_states(settings)] == [
        "rmserver", "echo650", "shifter1", "shifter2"
    ]
    assert states["echo650"].state == "ok"
    assert states["echo650"].detail == "mounted"
    # There, writable, and the instrument would never see the file: not usable,
    # so not a different state from missing. Only the reason differs.
    assert states["shifter1"].state == "error"
    assert "not a mounted share" in states["shifter1"].detail
    assert states["shifter2"].state == "error"
    assert states["shifter2"].detail == "the folder is not there"
    assert states["rmserver"].label == "RMServer"


def test_a_share_that_cannot_be_asked_is_not_called_mounted(tmp_path, monkeypatch) -> None:
    """A dropped mount raises instead of answering; that is not a green light."""
    from xtalflow.infrastructure import mounts

    share = tmp_path / "echo650"
    share.mkdir()

    def refuse(path, table=None):
        raise OSError(112, "Host is down")

    monkeypatch.setattr(mounts, "is_network_mount", refuse)

    state = mounts.share_state("echo650", "ECHO 650", share)

    assert not state.mounted
    assert state.state == "error"
    assert "Host is down" in state.detail


def test_a_mount_table_that_cannot_be_read_is_looked_for_once(monkeypatch) -> None:
    """The one reading must not send every share off to run ``mount`` again.

    A table that comes back empty is an answer. Handed on as None it reads as
    "not supplied", and each share looks for it afresh - the cost this holder
    exists to pay once, paid per share in exactly the case it was built for.
    """
    from dataclasses import replace

    from xtalflow.settings import DEFAULT_SETTINGS, standard_instruments

    looked = []
    monkeypatch.setattr(
        mounts, "_system_mount_table", lambda: looked.append(1) or None
    )
    root = Path(__file__).parent
    settings = replace(
        DEFAULT_SETTINGS,
        rmserver_root=root,
        instruments=standard_instruments(root, root, root),
    )

    states = mounts.share_states(settings)

    assert len(looked) == 1
    assert [state.mounted for state in states] == [False] * len(states)
    # The folders are all there; only the mount answer is missing.
    assert all(state.exists for state in states)


def test_a_share_that_never_answers_does_not_stop_the_others(monkeypatch) -> None:
    """One dead mount must not hold the whole reading, or end the readings.

    A look that is still out is not started again, so a share nothing will
    ever hear from costs one stranded thread, not one per minute - and the
    reading still finishes, which is what lets the next one happen at all.
    """
    from dataclasses import replace

    from xtalflow.settings import DEFAULT_SETTINGS, standard_instruments

    never = Path("/never-answers")
    looks = []
    forever = threading.Event()
    real_is_dir = Path.is_dir

    def hanging_is_dir(self):
        if never == self:
            looks.append(self)
            # A hard mount: this call may never return. Bounded only so
            # that a reading which waits for it fails the clock below
            # instead of hanging the suite.
            forever.wait(30)
            return False
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", hanging_is_dir)
    here = Path(__file__).parent
    settings = replace(
        DEFAULT_SETTINGS,
        rmserver_root=here,
        instruments=standard_instruments(never, here, here),
    )
    reader = mounts.ShareReader(deadline_seconds=0.3)

    try:
        started = time.monotonic()
        first = reader.read(settings)
        # The reading finished without the dead share. This is the guarantee
        # the whole class exists for: a reading that cannot finish stops
        # every later one, and the lamps freeze at values nothing dates.
        assert time.monotonic() - started < 2.0
        # The others answered; the dead one is reported as what it is.
        assert {state.key: state.detail for state in first}["echo650"] == (
            mounts.NOT_ANSWERING
        )
        assert [state.mounted for state in first].count(False) == len(first)
        assert any(state.key == "shifter1" and state.exists for state in first)

        # A second reading still happens, and does not start a second look.
        second = reader.read(settings)
        assert len(looks) == 1
        assert {state.key: state.detail for state in second}["echo650"] == (
            mounts.NOT_ANSWERING
        )
    finally:
        forever.set()


def test_a_third_station_gets_its_own_lamp_and_its_own_reason(
    tmp_path: Path, monkeypatch
) -> None:
    """The panel shows what it is given, which is the whole point.

    Nothing in the panel or in this reading names a station, so a station the
    site file introduces is shown without either being told about it. Held
    here because the request that brought SHIFTER 0 asked for its connection
    to be visible, and because the station a lamp would be missing for is the
    one nobody has the habit of checking yet.

    The reason matters as much as the lamp. An instrument mountpoint is a
    writable directory when nothing is mounted on it, and the beamline's
    third station is mounted by a script rather than from fstab, so "there
    but not a share" is its likely way of being wrong - and it looks exactly
    like being fine until the reason is read.
    """
    from dataclasses import replace

    from xtalflow.settings import DEFAULT_SETTINGS, standard_instruments

    mounted = tmp_path / "mounted"
    mounted.mkdir()
    unmounted = tmp_path / "shifter0"
    unmounted.mkdir()
    monkeypatch.setattr(
        mounts, "is_network_mount", lambda path, table=None: path != unmounted
    )
    settings = replace(
        DEFAULT_SETTINGS,
        rmserver_root=mounted,
        instruments=standard_instruments(
            mounted, mounted, mounted, shifter0_directory=unmounted
        ),
    )

    states = mounts.share_states(settings)

    assert [state.key for state in states] == [
        "rmserver", "echo650", "shifter0", "shifter1", "shifter2"
    ], "one lamp per share, in the order the instruments are configured"
    by_key = {state.key: state for state in states}
    assert by_key["shifter0"].label == "SHIFTER 0", "the lamp is labelled, not idd"
    assert by_key["shifter0"].state == "error"
    assert "not a mounted share" in by_key["shifter0"].detail
    # The stations that answered are not dragged down with it.
    assert by_key["shifter1"].state == "ok"
    assert by_key["shifter2"].state == "ok"


def test_a_reading_taken_for_one_share_does_not_wait_for_the_rest(
    tmp_path: Path, monkeypatch
) -> None:
    """Waiting for the image share must not mean waiting for the ECHO PC.

    The ECHO PC is switched off most days on purpose, and its mountpoint
    then takes ten seconds to answer. A reading taken because a plate is
    about to be read waits for the image share and no other, or every
    startup carries the deadline of a machine nobody meant to use.

    The shares not waited for are still looked at; the look that is out
    answers for them when it returns, and until then they read as away -
    which is what not knowing has to read as everywhere else here too.
    """
    from dataclasses import replace

    from xtalflow.settings import DEFAULT_SETTINGS, standard_instruments

    image = tmp_path / "rmserver"
    image.mkdir()
    slow = tmp_path / "echo650"
    slow.mkdir()
    settings = replace(
        DEFAULT_SETTINGS,
        rmserver_root=image,
        instruments=standard_instruments(slow, tmp_path, tmp_path),
    )
    answers = Path.is_dir

    def is_dir(self: Path) -> bool:
        if self == slow:
            time.sleep(2.0)
        return answers(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: True)
    reader = mounts.ShareReader()

    started = time.monotonic()
    states = reader.read(settings, wait_for=(mounts.IMAGE_SHARE,))
    waited = time.monotonic() - started

    assert waited < 1.0, f"it waited {waited:.2f} s for a share nobody asked about"
    by_key = {state.key: state for state in states}
    assert by_key["rmserver"].mounted, "the share that was asked for was not read"
    assert by_key["echo650"].detail == mounts.NOT_ANSWERING
    assert not by_key["echo650"].exists, "not knowing has to read as away"


def test_a_share_already_mounted_is_not_mounted_again(
    tmp_path: Path, monkeypatch
) -> None:
    """A share can be mounted and still not answer; mounting it again stacks.

    It has happened on the beamline's own machine: the by-hand script was
    re-run without an umount and the image share stands mounted twice. The
    lamp is red because the host is off, which is not something a second
    mount fixes - it only leaves two to take down instead of none.
    """
    from xtalflow.settings import MountCommand

    ran = []
    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: True)
    monkeypatch.setattr(
        mounts.subprocess, "run", lambda *args, **kwargs: ran.append(args)
    )

    attempt = mounts.mount_share(MountCommand("rmserver", ("true",)), tmp_path)

    assert ran == [], "it ran the mount command on a mountpoint already mounted"
    assert not attempt.ran
    assert "already mounted" in attempt.detail
    assert "taken down first" in attempt.detail


def test_a_mount_command_is_run_without_a_shell_and_without_input(
    tmp_path: Path, monkeypatch
) -> None:
    """No shell, and no stdin: a sudo prompt must fail, not wait for ever.

    A GUI has nothing to answer a password prompt with. Given a terminal it
    would hold a worker thread for as long as the window is open; given
    nothing it fails at once and the message can say what the administrator
    has to allow.
    """
    from xtalflow.settings import MountCommand

    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: False)
    seen = {}

    class Finished:
        returncode = 0
        stdout = ""
        stderr = ""

    def run(argv, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return Finished()

    monkeypatch.setattr(mounts.subprocess, "run", run)

    attempt = mounts.mount_share(
        MountCommand("echo650", ("sudo", "-n", "xtalflow-mount", "echo 650")), tmp_path
    )

    assert seen["argv"] == ["sudo", "-n", "xtalflow-mount", "echo 650"], (
        "the mountpoint with a space in it was split"
    )
    assert "shell" not in seen, "it was given a shell"
    assert seen["stdin"] is mounts.subprocess.DEVNULL
    assert seen["timeout"] == mounts.MOUNT_DEADLINE_SECONDS
    assert attempt.ran and attempt.exit_status == 0


def test_what_a_failed_mount_says_never_carries_the_password(
    tmp_path: Path, monkeypatch
) -> None:
    """mount.cifs --verbose echoes the options it was given, password and all."""
    from xtalflow.settings import MountCommand

    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: False)

    class Finished:
        returncode = 32
        stdout = ""
        stderr = (
            "mount.cifs kernel mount options: ip=192.168.124.101,unc=\\\\h\\ECHO,"
            "user=bl5c,pass=hunter2\nmount error(13): Permission denied"
        )

    monkeypatch.setattr(mounts.subprocess, "run", lambda *a, **k: Finished())

    attempt = mounts.mount_share(MountCommand("echo650", ("mount",)), tmp_path)

    assert "hunter2" not in attempt.detail
    assert "Permission denied" in attempt.detail
    assert attempt.exit_status == 32
    # And the whole of it, wherever it is quoted from.
    assert "hunter2" not in mounts.without_credentials(Finished.stderr)
    assert "pass=***" in mounts.without_credentials(Finished.stderr)


def _fake_su(directory: Path, right_password: str) -> Path:
    """A stand-in for ``su``: insists on a terminal, then asks for a password."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "su"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, subprocess\n"
        "if not os.isatty(0):\n"
        "    sys.stderr.write('su: must be run from a terminal\\n')\n"
        "    raise SystemExit(1)\n"
        "sys.stdout.write('Password: ')\n"
        "sys.stdout.flush()\n"
        "given = sys.stdin.readline().strip()\n"
        "sys.stdout.write('\\n')\n"
        f"if given != {right_password!r}:\n"
        "    sys.stdout.write('su: Authentication failure\\n')\n"
        "    raise SystemExit(1)\n"
        "command = sys.argv[sys.argv.index('-c') + 1]\n"
        "raise SystemExit(subprocess.run(command, shell=True).returncode)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_the_root_password_mounts_what_sudo_cannot(
    tmp_path: Path, monkeypatch
) -> None:
    """su is the only way across here, and su insists on a terminal.

    The operating accounts have no sudoers rule for mount, so sudo refuses
    whatever password it is handed; su asks for root's own password instead.
    Given a pipe it says "must be run from a terminal" and stops, so the
    mount runs on a pseudo-terminal - which is the whole reason this is not
    simply subprocess.run with the password on stdin.
    """
    from xtalflow.settings import MountCommand

    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: False)
    monkeypatch.setattr(mounts, "_SU", str(_fake_su(tmp_path / "bin", "s3cret")))
    landed = tmp_path / "mounted by the command"

    attempt = mounts.mount_share_as_root(
        MountCommand("echo650", ("touch", str(landed))), tmp_path, "s3cret"
    )

    assert attempt.ran, attempt.detail
    assert attempt.exit_status == 0
    # One argument, though the path has two spaces in it.
    assert landed.is_file(), "the command did not run, or its path was split"


def test_a_wrong_root_password_says_so_and_not_something_about_mount(
    tmp_path: Path, monkeypatch
) -> None:
    from xtalflow.settings import MountCommand

    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: False)
    monkeypatch.setattr(mounts, "_SU", str(_fake_su(tmp_path / "bin", "s3cret")))

    attempt = mounts.mount_share_as_root(
        MountCommand("echo650", ("true",)), tmp_path, "wrong"
    )

    assert not attempt.ran
    assert attempt.detail == "the root password was not accepted"


def test_the_root_password_is_never_in_what_comes_back(
    tmp_path: Path, monkeypatch
) -> None:
    """A terminal still echoing hands the password straight back.

    su turns the echo off while it asks, and a su that is wrapped, replaced
    or simply misbehaving may not. The first thing in the transcript is then
    the password itself. Whatever is shown or logged has it taken out.
    """
    from xtalflow.settings import MountCommand

    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: False)
    echoing = tmp_path / "bin"
    echoing.mkdir(parents=True)
    script = echoing / "su"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "sys.stdout.write('Password: ')\n"
        "sys.stdout.flush()\n"
        "given = sys.stdin.readline()\n"
        "sys.stdout.write(given)\n"  # the echo a terminal would have made
        "sys.stdout.write('su: something else went wrong\\n')\n"
        "raise SystemExit(3)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(mounts, "_SU", str(script))

    attempt = mounts.mount_share_as_root(
        MountCommand("echo650", ("true",)), tmp_path, "s3cret-in-the-clear"
    )

    assert "s3cret-in-the-clear" not in attempt.detail, attempt.detail
    assert attempt.exit_status == 3


def test_a_root_mount_that_never_finishes_is_killed(
    tmp_path: Path, monkeypatch
) -> None:
    """A su waiting on a prompt nobody reads would sit there all session."""
    from xtalflow.settings import MountCommand

    monkeypatch.setattr(mounts, "is_network_mount", lambda path, table=None: False)
    waiting = tmp_path / "bin"
    waiting.mkdir(parents=True)
    script = waiting / "su"
    script.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(mounts, "_SU", str(script))

    started = time.monotonic()
    attempt = mounts.mount_share_as_root(
        MountCommand("echo650", ("true",)), tmp_path, "s3cret", deadline_seconds=1.0
    )
    waited = time.monotonic() - started

    assert not attempt.ran
    assert "did not finish within" in attempt.detail
    assert waited < 5.0, f"it waited {waited:.1f} s past its own deadline"
