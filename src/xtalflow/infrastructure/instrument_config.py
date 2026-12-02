"""Read the instruments that receive worksheets from the site TOML file."""

from __future__ import annotations

import sys
from pathlib import Path

from xtalflow.domain.instruments import WorksheetKind
from xtalflow.settings import InstrumentDestination, MountCommand

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.9/3.10 servers
    import tomli as tomllib


class InstrumentConfigurationError(ValueError):
    """The site instrument configuration is invalid."""


def _site_document(config_path: Path | None) -> dict | None:
    """The site file as it stands, or None when there is no file to read."""
    if config_path is None or not config_path.is_file():
        return None
    try:
        with config_path.open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise InstrumentConfigurationError(
            f"cannot read instrument configuration {config_path}: {error}"
        ) from error


def load_instrument_destinations(
    config_path: Path | None,
) -> tuple[InstrumentDestination, ...] | None:
    """Return configured instruments, or None when the file configures none.

    Each ``[[instruments]]`` table needs ``id``, ``worksheet`` ("echo" or
    "shifter"), and ``directory``; ``label`` is optional.
    """
    document = _site_document(config_path)
    entries = document.get("instruments") if document is not None else None
    if entries is None:
        return None
    if not isinstance(entries, list) or not entries:
        raise InstrumentConfigurationError(
            "instruments must be a non-empty array of [[instruments]] tables"
        )
    destinations = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise InstrumentConfigurationError(f"instruments[{index}] must be a table")
        missing = [key for key in ("id", "worksheet", "directory") if not entry.get(key)]
        if missing:
            raise InstrumentConfigurationError(
                f"instruments[{index}] is missing {', '.join(missing)}"
            )
        try:
            destinations.append(
                InstrumentDestination(
                    str(entry["id"]).strip(),
                    WorksheetKind(str(entry["worksheet"]).strip().lower()),
                    Path(str(entry["directory"])).expanduser(),
                    str(entry.get("label") or "").strip(),
                )
            )
        except ValueError as error:
            raise InstrumentConfigurationError(
                f"instruments[{index}] is invalid: {error}"
            ) from error
    ids = [item.instrument for item in destinations]
    duplicates = sorted({item for item in ids if ids.count(item) > 1})
    if duplicates:
        raise InstrumentConfigurationError(
            f"instrument ids must be unique: {', '.join(duplicates)}"
        )
    return tuple(destinations)


def load_mount_commands(config_path: Path | None) -> tuple[MountCommand, ...]:
    """The commands this site mounts its shares with, from ``[[mounts]]``.

    Each table needs ``share`` - the id the lamps use, "rmserver" or an
    instrument id - and ``command``, an array of arguments. A string is
    refused rather than split: splitting a command line is where a quoted
    mountpoint becomes two arguments, and a site that wrote one would find
    out by having the wrong thing mounted.

    ``as_root`` asks for root's password when the command is run, for a site
    where mounting needs root and nothing lets the account do it.

    Empty when the file has no such section, which is every site that has
    not written its commands down. Nothing is invented for them.
    """
    document = _site_document(config_path)
    entries = document.get("mounts") if document is not None else None
    if entries is None:
        return ()
    if not isinstance(entries, list) or not entries:
        raise InstrumentConfigurationError(
            "mounts must be a non-empty array of [[mounts]] tables"
        )
    commands = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise InstrumentConfigurationError(f"mounts[{index}] must be a table")
        share = str(entry.get("share") or "").strip()
        argv = entry.get("command")
        if not share:
            raise InstrumentConfigurationError(f"mounts[{index}] is missing share")
        if isinstance(argv, str):
            raise InstrumentConfigurationError(
                f"mounts[{index}].command must be an array of arguments, not a "
                "string: a command line split here would split a mountpoint "
                f'with a space in it. Write command = ["mount", "{share}"].'
            )
        if not isinstance(argv, list) or not argv:
            raise InstrumentConfigurationError(
                f"mounts[{index}].command must be a non-empty array of arguments"
            )
        as_root = entry.get("as_root", False)
        if not isinstance(as_root, bool):
            raise InstrumentConfigurationError(
                f"mounts[{index}].as_root must be true or false"
            )
        try:
            commands.append(
                MountCommand(share, tuple(str(part) for part in argv), as_root)
            )
        except ValueError as error:
            raise InstrumentConfigurationError(
                f"mounts[{index}] is invalid: {error}"
            ) from error
    shares = [item.share for item in commands]
    duplicates = sorted({item for item in shares if shares.count(item) > 1})
    if duplicates:
        raise InstrumentConfigurationError(
            f"a share can have only one mount command: {', '.join(duplicates)}"
        )
    return tuple(commands)
