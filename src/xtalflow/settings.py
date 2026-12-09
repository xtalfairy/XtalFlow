"""Site-specific filesystem defaults for XtalFlow.

Edit this file when installing XtalFlow at a new beamline or workstation.  Command
line arguments may override the defaults without changing source code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from xtalflow.domain.instruments import (
    ECHO_650,
    INSTRUMENT_LABELS,
    SHIFTER_0,
    SHIFTER_1,
    SHIFTER_2,
    WorksheetKind,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Site configuration sits beside the installed version, not inside it, so that
# upgrading means putting the next version folder next to this one and removing
# the whole XtalFlow folder removes the installation with it:
#
#   /usr/local/fbdd_apps/XtalFlow/xtalflow.toml   <- instruments, MxLive accounts
#   /usr/local/fbdd_apps/XtalFlow/0.9/            <- this source tree
#
# A missing file is not an error: the built-in instruments and the local user
# name are used instead.
SITE_CONFIG_PATH = PROJECT_ROOT.parent / "xtalflow.toml"


@dataclass(frozen=True)
class InstrumentDestination:
    """A folder an instrument reads worksheets from, and the format it reads."""

    instrument: str
    worksheet: WorksheetKind
    output_directory: Path
    label: str = ""

    def __post_init__(self) -> None:
        if not self.instrument.strip() or any(c in self.instrument for c in "/\\"):
            raise ValueError(f"invalid instrument id: {self.instrument!r}")
        object.__setattr__(self, "worksheet", WorksheetKind(self.worksheet))
        object.__setattr__(self, "output_directory", Path(self.output_directory))
        if not self.label:
            object.__setattr__(
                self, "label", INSTRUMENT_LABELS.get(self.instrument, self.instrument)
            )


@dataclass(frozen=True)
class MountCommand:
    """What this site runs to mount one share, read from its config file.

    Never a command this program composes. A cifs mount needs the server,
    the share name, the account and its password, and all four are facts
    about the site, not about XtalFlow; a command built here would be
    guessing at every one of them and would carry a credential in its
    source. So the site writes the command it already runs by hand, and
    this carries it.

    ``argv``, not a command line: it is run without a shell, so nothing in
    it is split, expanded or interpreted. A mountpoint with a space in it
    stays one argument, and a share name cannot end a command and start
    another.
    """

    share: str
    argv: tuple[str, ...]
    # Whether running it needs root's password asked for. Mounting cifs
    # needs CAP_SYS_ADMIN and the window does not run as root; a site whose
    # account cannot be given the one command any other way says so here.
    as_root: bool = False

    def __post_init__(self) -> None:
        if not self.share.strip():
            raise ValueError("a mount command needs the share it mounts")
        object.__setattr__(self, "argv", tuple(str(part) for part in self.argv))
        if not self.argv or not self.argv[0].strip():
            raise ValueError(f"mount command for {self.share!r} is empty")


def standard_instruments(
    echo_directory: Path,
    shifter1_directory: Path,
    shifter2_directory: Path,
    *,
    shifter0_directory: Path | None = None,
) -> tuple[InstrumentDestination, ...]:
    """The BL-5C set: one ECHO 650 and the SHIFTER harvesting stations.

    A third station arrived in November 2026 and is numbered 0, so it is
    placed first among the stations: the order of this tuple is the order of
    the lamps, of the Worksheets table, and of the output rows a save
    records, and a numbered set reads from 0.

    It is taken last and by keyword only, for two reasons. Positionally it
    would read as the fourth station while being returned as the first, and
    the forty-odd calls in the tests pass three directories and say nothing
    about a third station, so a required argument would mean editing all of
    them to say what they do not care about. Every caller that describes the
    real beamline passes it.
    """
    stations = [] if shifter0_directory is None else [
        InstrumentDestination(SHIFTER_0, WorksheetKind.SHIFTER, shifter0_directory)
    ]
    return (
        InstrumentDestination(ECHO_650, WorksheetKind.ECHO, echo_directory),
        *stations,
        InstrumentDestination(SHIFTER_1, WorksheetKind.SHIFTER, shifter1_directory),
        InstrumentDestination(SHIFTER_2, WorksheetKind.SHIFTER, shifter2_directory),
    )


@dataclass(frozen=True)
class ApplicationSettings:
    rmserver_root: Path
    fragment_library_directory: Path
    # Where worksheets are built before they are copied to the instruments.
    # None asks for a scratch folder of the running account's own, which is
    # what a machine with many researchers on it needs: a folder below one
    # they share would be created by whoever saves first, and that account's
    # umask would then decide whether anybody else can save at all.
    worksheet_staging_directory: Path | None
    instruments: tuple[InstrumentDestination, ...]
    create_missing_instrument_roots: bool
    # Where a worksheet waits when its instrument cannot be reached, so that
    # the experiment can still run on the instruments that are up. None keeps
    # it in the account's own home, which survives a reboot; a temporary
    # folder would not.
    pending_worksheet_directory: Path | None = None
    # The shared record of which source plate wells are taken. It used to sit
    # under the ECHO folder, for no reason beyond everyone already being able
    # to write there, and it went away with that share - taking the booking of
    # shared source wells with it. Everyone plans from the one workstation, so
    # a group-writable folder on its own disk meets the same requirement and
    # has the availability of the application itself. None keeps the old place
    # under the ECHO folder, which is what an unmigrated site still has.
    source_plate_record_directory: Path | None = None
    require_network_instrument_mounts: bool = False
    require_network_image_root: bool = False
    review_database_filename: str = "reviews.sqlite3"
    # The crystal classifier, exported by codex/export_crystal_onnx.py. None
    # leaves the whole feature absent: no ordering, no plate map, no scoring.
    # The weights are copied in by hand, so a site without them is ordinary.
    crystal_model_path: Path | None = None
    # Beside the review database, never inside it: scores are derived data,
    # and a schema change there would stop an older XtalFlow opening plates
    # this one has opened.
    crystal_score_database_filename: str = "crystal_scores.sqlite3"
    mxlive_base_url: str | None = None
    mxlive_beamline: str = "BL-5C"
    mxlive_key_path: Path | None = None
    mxlive_ca_bundle: Path | None = None
    mxlive_timeout_seconds: float = 10.0
    # Whether this site's MxLive applies a labwork update to the one record
    # it looked up, rather than to every record of the experiment whose well
    # has the same name. False, the default, is the server as it was written:
    # its lookup filters on plate_code and its update does not, so it reads a
    # whole address and writes by half of it, and one harvest overwrites the
    # other plates' rows column for column. An experiment whose wells repeat
    # across plates is refused outright while this is false, which is every
    # multi-plate experiment, because every plate is numbered the same way.
    #
    # Those rows are not one address. Plate 2211 well A03d and plate 2212
    # well A03d are two addresses holding two crystals, the way two streets
    # each have a number 1; the server losing the street is the defect, and
    # nothing is wrong with the data. So where this is true, a repeated well
    # is not reported at all.
    #
    # A site sets it true only after proving its own server: write a harvest
    # onto one plate of a throwaway experiment whose well name is on two
    # plates, and read the other back. BL-5C proved it on 2026-12-09 after
    # one line of remote/views.py was changed to filter(pk=labwork.pk).
    #
    # It is not taken on trust even then - see the first-write check in
    # application/harvest_review.py, which bounds what a stale "true" costs
    # to one well instead of all of them.
    mxlive_updates_match_plate: bool = False
    mxlive_config_path: Path | None = None
    examples_directory: Path | None = None
    # What to run when someone asks for a share to be mounted, one command
    # per share, from the site's config file. Empty leaves the lamps as a
    # reading and nothing else, which is every site that has not written
    # them down. See MountCommand.
    mount_commands: tuple[MountCommand, ...] = ()

    def __post_init__(self) -> None:
        ids = [destination.instrument for destination in self.instruments]
        if len(ids) != len(set(ids)):
            raise ValueError("instrument ids must be unique")
        shares = [command.share for command in self.mount_commands]
        if len(shares) != len(set(shares)):
            raise ValueError("a share can have only one mount command")

    def mount_command(self, share: str) -> MountCommand | None:
        return next(
            (item for item in self.mount_commands if item.share == share), None
        )

    def instrument(self, instrument_id: str) -> InstrumentDestination | None:
        return next(
            (item for item in self.instruments if item.instrument == instrument_id),
            None,
        )

    def with_instrument_directory(
        self, instrument_id: str, output_directory: Path
    ) -> ApplicationSettings:
        if self.instrument(instrument_id) is None:
            raise ValueError(f"instrument {instrument_id!r} is not configured")
        return replace(
            self,
            instruments=tuple(
                replace(item, output_directory=Path(output_directory))
                if item.instrument == instrument_id else item
                for item in self.instruments
            ),
        )


DEVELOPMENT_SETTINGS = ApplicationSettings(
    # Development default. Override with --root on an operating workstation.
    rmserver_root=PROJECT_ROOT / "tests" / "fixtures" / "rmserver",
    fragment_library_directory=PROJECT_ROOT / "chems",
    worksheet_staging_directory=PROJECT_ROOT / "tests" / "runtime" / "worksheets",
    pending_worksheet_directory=PROJECT_ROOT / "tests" / "runtime" / "pending",
    instruments=standard_instruments(
        PROJECT_ROOT / "tests" / "runtime" / "smbmount" / "echo650",
        PROJECT_ROOT / "tests" / "runtime" / "smbmount" / "shifter1",
        PROJECT_ROOT / "tests" / "runtime" / "smbmount" / "shifter2",
        # Three here as well, so that practising on a laptop and running the
        # beamline are the same shape. These folders are made on the way up
        # rather than kept in the repository, so a third costs nothing.
        shifter0_directory=(
            PROJECT_ROOT / "tests" / "runtime" / "smbmount" / "shifter0"
        ),
    ),
    create_missing_instrument_roots=True,
    source_plate_record_directory=PROJECT_ROOT / "tests" / "runtime" / "source-plates",
    # No model by default, even here: the weights are copied in by hand and
    # are not in the repository, so a path would point at nothing on a fresh
    # clone. Turn it on with --crystal-model models/crystal3.onnx.
    crystal_model_path=None,
)


OPERATING_SERVER_SETTINGS = ApplicationSettings(
    rmserver_root=Path("/smbmount/rmserver/RockMakerStorage/WellImages"),
    fragment_library_directory=PROJECT_ROOT / "chems",
    # Many researchers share this machine, so each gets a folder of their own.
    worksheet_staging_directory=None,
    # Three stations since November 2026. The beamline's own file names them
    # too, and that file is what actually runs; this is what runs when it is
    # missing, renamed or read with --mxlive-config pointed elsewhere. The
    # two must agree, because disagreeing here does not fail - it quietly
    # writes a plan's worksheets to two stations instead of three.
    instruments=standard_instruments(
        Path("/smbmount/echo650"),
        Path("/smbmount/shifter1"),
        Path("/smbmount/shifter2"),
        shifter0_directory=Path("/smbmount/shifter0"),
    ),
    create_missing_instrument_roots=False,
    # Installed beside the versions, like the config file, so a new version
    # folder does not mean copying 16 MB of weights again.
    crystal_model_path=PROJECT_ROOT.parent / "models" / "crystal3.onnx",
    # Kept under the ECHO folder, and None is what asks for that. A folder on
    # this machine would survive the share dropping, but every researcher has
    # an account of their own and a group of their own, so one of them would
    # have to be told who may append - a group made and joined, an ACL, or the
    # whole machine. The share answers that for free: everyone reaches it as
    # the mount's own identity. What it costs is paid at the other end, where
    # a record that cannot be reached now holds its entries and merges them
    # back, and names a fresh plate so nothing is booked blind. Set
    # --source-plate-dir to move it the day that trade stops being worth it.
    require_network_instrument_mounts=True,
    require_network_image_root=True,
    mxlive_base_url="https://mxlive.postech.ac.kr",
    mxlive_ca_bundle=Path("/etc/pki/tls/certs/ca-bundle.crt"),
    mxlive_config_path=SITE_CONFIG_PATH,
    # Legacy resolves /data/users/{username}/.config/mxdc/keys.dsa. Supply the
    # user-specific path with --mxlive-key rather than embedding an account.
)


SETTINGS_VARIABLE = "XTALFLOW_SETTINGS"
SETTINGS_CHOICES = {
    "development": DEVELOPMENT_SETTINGS,
    "operating": OPERATING_SERVER_SETTINGS,
}


def settings_from_environment(name: str | None = None) -> ApplicationSettings:
    """The installation this run belongs to, named by XTALFLOW_SETTINGS.

    An operating server exports XTALFLOW_SETTINGS=operating once, for every
    user, instead of each of them repeating the beamline paths on the command
    line. Nothing else has to be edited, so an installed version stays the
    same files as the commit it came from.
    """
    choice = (name if name is not None else os.environ.get(SETTINGS_VARIABLE, "")).strip().lower()
    if not choice:
        return DEVELOPMENT_SETTINGS
    if choice not in SETTINGS_CHOICES:
        raise ValueError(
            f"{SETTINGS_VARIABLE} must be one of "
            f"{', '.join(sorted(SETTINGS_CHOICES))}; got {choice!r}"
        )
    return SETTINGS_CHOICES[choice]


# Command line path arguments still override individual directories.
DEFAULT_SETTINGS = settings_from_environment()


def with_network_path_policy(
    settings: ApplicationSettings,
    allow_local_instrument_directories: bool = False,
    allow_local_image_root: bool = False,
) -> ApplicationSettings:
    """Treat folders outside this repository as real network shares.

    Development defaults create missing folders under ``tests/runtime`` and read
    images from a fixture folder. Keeping that for operating paths given on the
    command line would write worksheets to local disk when a share is not
    mounted, and would call a dropped image share a missing plate.
    """
    if allow_local_instrument_directories:
        settings = replace(
            settings,
            create_missing_instrument_roots=True,
            require_network_instrument_mounts=False,
        )
    elif not all(
        _is_within_project(destination.output_directory)
        for destination in settings.instruments
    ):
        settings = replace(
            settings,
            create_missing_instrument_roots=False,
            require_network_instrument_mounts=True,
        )
    if not allow_local_image_root and not _is_within_project(settings.rmserver_root):
        settings = replace(settings, require_network_image_root=True)
    return settings


def _is_within_project(path: Path) -> bool:
    """Whether a path is one of the repository's own, decided without asking.

    Without asking the filesystem, which is the whole point. This runs over
    every instrument root before the window opens, and resolve() walks a
    path one component at a time: on the instrument, with one cifs mount
    unreachable, a single lstat of it returned EHOSTDOWN after exactly ten
    seconds, twice, and the window took 25 s to appear instead of three.
    A share that is down must make the program say so, not wait for it.

    PROJECT_ROOT is resolved where it is defined, off this module's own file
    and so off local disk. What is left is arithmetic on the text of the
    path, with abspath for a relative one given on the command line. A
    symlink from inside the repository out to a share would now be called
    one of ours; nothing makes one, and no answer here is worth ten seconds
    of a window that will not open.
    """
    try:
        Path(os.path.abspath(path)).relative_to(PROJECT_ROOT)
    except ValueError:
        return False
    return True
