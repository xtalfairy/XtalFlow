"""Detect whether an instrument folder is backed by a mounted network share.

An unmounted mountpoint is still an ordinary empty directory, so writing to it
would succeed locally while the instrument never receives the worksheet.
"""

from __future__ import annotations

import os
import pty
import re
import select
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path


# Looked up on PATH by name, so a test can put its own in front of it.
_SU = "su"

NETWORK_FILESYSTEMS = frozenset({"cifs", "smb3", "smbfs", "nfs", "nfs4"})
LINUX_MOUNT_TABLE = Path("/proc/self/mounts")


def is_network_mount(path: Path, mount_table: str | None = None) -> bool:
    real_path = os.path.realpath(path)
    if mount_table is None:
        mount_table = _system_mount_table()
        if mount_table is None:
            return False
    filesystem = _filesystem_type(real_path, mount_table)
    return filesystem in NETWORK_FILESYSTEMS


def _filesystem_type(real_path: str, mount_table: str) -> str | None:
    best_mountpoint = ""
    best_type = None
    for line in mount_table.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        mountpoint = _decode_mount_field(fields[1])
        if _is_within(real_path, mountpoint) and len(mountpoint) >= len(best_mountpoint):
            best_mountpoint = mountpoint
            best_type = fields[2]
    return best_type


def _is_within(path: str, mountpoint: str) -> bool:
    if mountpoint == "/":
        return True
    return path == mountpoint or path.startswith(mountpoint.rstrip("/") + "/")


def _decode_mount_field(value: str) -> str:
    # /proc/self/mounts escapes spaces, tabs, newlines, and backslashes as octal.
    for escaped, character in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        value = value.replace(escaped, character)
    return value


_BSD_MOUNT_LINE = re.compile(r"^(?P<device>.+) on (?P<mountpoint>.+) \((?P<type>[^,)]+)")


def _system_mount_table() -> str | None:
    try:
        return LINUX_MOUNT_TABLE.read_text(encoding="utf-8")
    except OSError:
        pass
    try:
        # macOS and other BSDs: "//user@host/share on /Volumes/share (smbfs, ...)".
        output = subprocess.run(
            ["mount"], capture_output=True, text=True, check=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return bsd_mount_table(output)


def bsd_mount_table(output: str) -> str:
    """Convert BSD ``mount`` output to the /proc/self/mounts field layout."""
    lines = []
    for line in output.splitlines():
        match = _BSD_MOUNT_LINE.match(line)
        if match:
            mountpoint = match["mountpoint"].replace("\\", "\\134").replace(" ", "\\040")
            lines.append(f"device {mountpoint} {match['type']}")
    return "\n".join(lines)


IMAGE_SHARE = "rmserver"
IMAGE_SHARE_LABEL = "RMServer"


@dataclass(frozen=True)
class ShareState:
    """One share as it looks from this machine, right now.

    Mounted or not: there is nothing in between to act on.  A folder that is
    there but is not a mounted share is no more usable than a folder that is
    missing - worse, in fact, because writing into it succeeds locally while
    the instrument never sees the file.  Why it is not mounted belongs in the
    detail, where someone fixing it will look, not in the mark.
    """

    key: str
    label: str
    path: Path
    mounted: bool
    detail: str
    # Whether the folder is there at all, apart from whether it is a share.
    # A folder that is missing is unusable everywhere; one that is merely
    # local is unusable only where a mounted share is required, and the two
    # cannot be told apart from ``mounted`` alone.
    exists: bool = True
    # What kind of share this is, for a panel that would otherwise lay the
    # lamps out in the order they arrive and split the harvesting stations
    # across two rows. "image" for the image server, and otherwise the
    # worksheet kind, so a station the site file adds is grouped with the
    # stations without anything being told about it.
    group: str = ""

    @property
    def state(self) -> str:
        """"ok" or "error", as the theme names its marks."""
        return "ok" if self.mounted else "error"


def share_state(
    key: str, label: str, path: Path, mount_table=None, group: str = ""
) -> ShareState:
    """Look at one share. Slow enough on a dropped mount to belong off the GUI thread.

    ``mount_table`` is a holder for the system's mount list, shared by a whole
    reading so that finding it - a subprocess on macOS - is paid once, and
    only by the first share that gets as far as needing it.
    """
    try:
        if not path.is_dir():
            return ShareState(
                key, label, path, False, "the folder is not there",
                exists=False, group=group,
            )
        if mount_table is None:
            mounted = is_network_mount(path)
        else:
            # A table that could not be read is an answer, not a missing one.
            # Passing None on would read as "not supplied" and send every
            # share off to run ``mount`` again - "once per reading" failing
            # in exactly the case it was meant to hold for.
            text = mount_table.text()
            mounted = text is not None and is_network_mount(path, text)
    except OSError as error:
        return ShareState(
            key, label, path, False, str(error), exists=False, group=group
        )
    return ShareState(
        key, label, path, mounted,
        "mounted" if mounted else "a local folder, not a mounted share",
        group=group,
    )


NOT_ANSWERING = "not answering"
LOOK_DEADLINE_SECONDS = 5.0


def _shares_wanted(settings, image_root: Path | None = None):
    """Every share to look at, the image share first.

    ``image_root`` is the folder the images are actually being read from,
    which is the repository's, not the configuration's. They are the same
    thing on an operating workstation and need not be: a window given a
    repository on one folder while the settings name another would have had
    its image share read - and refused - at the folder nothing was reading.
    """
    root = settings.rmserver_root if image_root is None else image_root
    wanted = [(IMAGE_SHARE, IMAGE_SHARE_LABEL, root, "image")]
    wanted.extend(
        (item.instrument, item.label, item.output_directory, item.worksheet.value)
        for item in settings.instruments
    )
    return wanted


def share_states(
    settings, image_root: Path | None = None
) -> tuple[ShareState, ...]:
    """Every share this installation depends on, one after another.

    Kept for callers outside the window, where waiting is what is wanted.
    The window uses :class:`ShareReader`, which will not wait for a share
    that has stopped answering.
    """
    table = _MountTable()
    return tuple(
        share_state(key, label, path, table, group=group)
        for key, label, path, group in _shares_wanted(settings, image_root)
    )


class ShareReader:
    """Looks at every share at once and never waits longer than a deadline.

    One thread each, because in a row a dropped mount's minute is paid again
    by every share behind it: one instrument away left the whole panel - the
    image share included - several minutes out of date.

    The deadline is how long the reading waits, not how long a look runs. A
    thread stuck inside ``is_dir`` on a hard mount cannot be stopped and may
    never return, so a share whose look is still out is not looked at again.
    That, not the deadline, is what keeps one dead share from piling threads
    up; and it is why a reading can always finish, where waiting for every
    share meant one that never answered stopped the readings for good.

    A share that has not answered is reported as not answering rather than
    with the answer it gave last. Not knowing has to read as "away": the
    screen then holds a worksheet back and the save, which asks the real
    folder at the moment it writes, has the last word.
    """

    def __init__(self, deadline_seconds: float = LOOK_DEADLINE_SECONDS) -> None:
        self._deadline = deadline_seconds
        self._lock = threading.Lock()
        self._looking: dict[str, threading.Thread] = {}
        self._answers: dict[str, ShareState] = {}

    def read(
        self,
        settings,
        deadline_seconds: float | None = None,
        wait_for: tuple[str, ...] | None = None,
        image_root: Path | None = None,
    ) -> tuple[ShareState, ...]:
        """Look at every share, waiting at most the deadline for the lot.

        ``deadline_seconds`` shortens the wait for one reading. The window
        takes one before it opens a plate, where the whole of startup is
        waiting on it, and the usual deadline is longer than startup should
        be. A share still out when the reading ends is reported as not
        answering and is not looked at again until its look returns, so a
        shorter wait here costs nothing later.

        ``wait_for`` names the shares worth waiting for. Every share is
        still looked at, but a reading taken because one of them is about to
        be read must not be held up by the others: the ECHO PC is switched
        off most days on purpose, and waiting for it would put its deadline
        into startup for everybody. A share not waited for is reported as
        not answering, as any share whose look is still out is.
        """
        wanted = _shares_wanted(settings, image_root)
        table = _MountTable()
        started = []
        for key, label, path, group in wanted:
            looking = self._looking.get(key)
            if looking is not None and looking.is_alive():
                continue
            with self._lock:
                self._answers.pop(key, None)
            thread = threading.Thread(
                target=self._look, args=(key, label, path, table, group),
                name=f"xtalflow-share-{key}", daemon=True,
            )
            self._looking[key] = thread
            if wait_for is None or key in wait_for:
                started.append(thread)
            thread.start()
        deadline = time.monotonic() + (
            self._deadline if deadline_seconds is None else deadline_seconds
        )
        for thread in started:
            thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            return tuple(
                self._answers.get(key)
                or ShareState(
                    key, label, path, False, NOT_ANSWERING,
                    exists=False, group=group,
                )
                for key, label, path, group in wanted
            )

    def _look(
        self, key: str, label: str, path: Path, table, group: str = ""
    ) -> None:
        state = share_state(key, label, path, table, group=group)
        with self._lock:
            self._answers[key] = state


class _MountTable:
    """The system's mount list, found once and only if something asks for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._text: str | None = None
        self._read = False

    def text(self) -> str | None:
        with self._lock:
            if not self._read:
                self._text = _system_mount_table()
                self._read = True
            return self._text


MOUNT_DEADLINE_SECONDS = 25.0
# An option that carries a secret, in any of the spellings mount.cifs takes.
# Scrubbed from everything shown or written down: a mount command's own
# arguments are the likeliest place a password appears, and a failing mount
# is the likeliest moment somebody copies the message into a ticket.
_SECRET_OPTION = re.compile(
    r"(?i)\b(pass|passwd|password|sec|credentials)=([^,\s]*)"
)


def without_credentials(text: str) -> str:
    """``text`` with any password-bearing option blanked out."""
    return _SECRET_OPTION.sub(r"\1=***", text)


@dataclass(frozen=True)
class MountAttempt:
    """What the site's mount command did. Not what is now mounted.

    Those are two questions and the second is not this one's to answer: a
    command can exit 0 having mounted something other than the share, and
    an unmounted mountpoint is an ordinary writable folder either way. The
    share is read again afterwards, by the same reading the lamps use, and
    that reading has the last word.
    """

    share: str
    ran: bool
    detail: str
    seconds: float
    exit_status: int | None = None


def mount_share(
    command,
    path: Path,
    deadline_seconds: float = MOUNT_DEADLINE_SECONDS,
) -> MountAttempt:
    """Run one share's mount command. Slow; belongs off the GUI thread.

    Without a shell, so nothing in the command is split or expanded, and
    with no input: a command that stops to ask for a password - ``sudo``
    without NOPASSWD, most likely - then fails at once instead of holding a
    worker thread for as long as the window is open. A GUI has nothing to
    answer such a prompt with, and a site whose command needs one has to fix
    that in sudoers or in fstab, which the message says.

    A mountpoint that already carries a network mount is left alone. A
    share can be mounted and still not answer - the host is off, and every
    read of it ends in EHOSTDOWN after the soft timeout - and that share's
    lamp is red for a reason that mounting cannot fix. Mounting it again
    succeeds and stacks a second mount on the same mountpoint, where the
    only thing that changes is that somebody now has to take two down
    instead of none. It has already happened on the beamline's own machine:
    the by-hand script was re-run without an umount, and the image share
    stands mounted twice.
    """
    started = time.monotonic()
    try:
        if is_network_mount(path):
            return MountAttempt(
                command.share,
                False,
                "the share is already mounted and is not answering, so "
                "mounting it again would only stack a second mount on it. "
                "It has to be taken down first.",
                time.monotonic() - started,
            )
    except OSError as error:
        return MountAttempt(
            command.share, False,
            f"what is mounted could not be read: {error}",
            time.monotonic() - started,
        )
    try:
        finished = subprocess.run(
            list(command.argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=deadline_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return MountAttempt(
            command.share,
            False,
            f"the mount command did not finish within {deadline_seconds:.0f} s",
            time.monotonic() - started,
        )
    except OSError as error:
        return MountAttempt(
            command.share,
            False,
            without_credentials(f"the mount command could not be run: {error}"),
            time.monotonic() - started,
        )
    seconds = time.monotonic() - started
    if finished.returncode == 0:
        return MountAttempt(command.share, True, "mounted", seconds, 0)
    said = _last_line(finished.stderr) or _last_line(finished.stdout)
    detail = f"the mount command failed ({finished.returncode})"
    if said:
        detail += f": {said}"
    return MountAttempt(
        command.share, False, without_credentials(detail), seconds,
        finished.returncode,
    )


def _last_line(output: str | None, limit: int = 200) -> str:
    """The last thing the command said, which is what went wrong."""
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[-1][:limit]


ROOT_USER = "root"


def mount_share_as_root(
    command,
    path: Path,
    password: str,
    deadline_seconds: float = MOUNT_DEADLINE_SECONDS,
) -> MountAttempt:
    """Run the command as root, answering ``su``'s prompt with ``password``.

    Mounting cifs needs CAP_SYS_ADMIN, which means root, and the window does
    not run as root. ``sudo`` is the ordinary way across and is no way at all
    here: the operating accounts have no sudoers rule for mount, so sudo
    refuses whatever password it is handed. ``su`` asks for root's own
    password instead - and insists on a terminal to ask on. Given a pipe it
    says "must be run from a terminal" and stops, so one is made for it.

    The password goes to that terminal and nowhere else. Not into the
    command's arguments, where /proc shows them to every local user for as
    long as the process runs; not to disk; not to the log; and scrubbed out
    of whatever the command said before any of that is shown.

    The command itself is this site's, as written. It is quoted into one
    string because that is what ``su -c`` takes, with each argument quoted
    on its own, so a mountpoint with a space in it stays one argument.
    """
    started = time.monotonic()
    try:
        if is_network_mount(path):
            return MountAttempt(
                command.share,
                False,
                "the share is already mounted and is not answering, so "
                "mounting it again would only stack a second mount on it. "
                "It has to be taken down first.",
                time.monotonic() - started,
            )
    except OSError as error:
        return MountAttempt(
            command.share, False,
            f"what is mounted could not be read: {error}",
            time.monotonic() - started,
        )
    argv = [_SU, ROOT_USER, "-c", shlex.join(command.argv)]
    try:
        pid, handle = pty.fork()
    except OSError as error:
        return MountAttempt(
            command.share, False,
            f"no terminal could be made to ask for the password: {error}",
            time.monotonic() - started,
        )
    if pid == 0:  # pragma: no cover - the child never returns
        try:
            os.execvp(argv[0], argv)
        finally:
            os._exit(127)
    said, status = _answer_the_password_prompt(
        pid, handle, password, started + deadline_seconds
    )
    seconds = time.monotonic() - started
    # Whatever came back, with the password taken out of it: su turns the
    # terminal's echo off while it asks, but a su that never got as far as
    # asking leaves it on, and then the first thing in there is the password.
    said = without_credentials(said.replace(password, "***") if password else said)
    if status is None:
        return MountAttempt(
            command.share, False,
            f"the mount command did not finish within {deadline_seconds:.0f} s",
            seconds,
        )
    if status == 0:
        return MountAttempt(command.share, True, "mounted", seconds, 0)
    last = _last_line(said)
    detail = f"the mount command failed ({status})"
    if "uthentication" in said or "incorrect password" in said.casefold():
        detail = "the root password was not accepted"
    elif last:
        detail += f": {last}"
    return MountAttempt(command.share, False, detail, seconds, status)


def _answer_the_password_prompt(
    pid: int, handle: int, password: str, deadline: float
) -> tuple[str, int | None]:
    """Read the terminal, answer the prompt once, and reap the child.

    Returns what was said and the child's exit status, or None for a child
    that outlived the deadline and was killed.
    """
    said: list[str] = []
    answered = not password
    status: int | None = None
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                ready, _, _ = select.select([handle], [], [], min(left, 0.2))
            except OSError:
                break
            if ready:
                try:
                    chunk = os.read(handle, 4096)
                except OSError:
                    # The child closed its end: it has finished talking.
                    chunk = b""
                if chunk:
                    said.append(chunk.decode("utf-8", "replace"))
                    if not answered and "assword" in said[-1]:
                        try:
                            os.write(handle, password.encode("utf-8") + b"\n")
                        except OSError:
                            break
                        answered = True
                    continue
            waited, raw = os.waitpid(pid, os.WNOHANG)
            if waited:
                status = os.waitstatus_to_exitcode(raw)
                break
    finally:
        if status is None:
            # Out of time, or the terminal broke. Either way the child is
            # not ours to leave behind: a su waiting on a prompt nobody is
            # reading would sit there for as long as the window is open.
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except OSError:
                pass
        try:
            os.close(handle)
        except OSError:
            pass
    return "".join(said), status
