from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

from xtalflow.domain import CrystalImage, PlateImages
from xtalflow.infrastructure.mounts import is_network_mount


class InvalidPlateCodeError(ValueError):
    """Raised when a plate code cannot be interpreted."""


class PlateImagesNotFoundError(FileNotFoundError):
    """Raised when no usable images exist for a plate/profile."""


class ImageSourceUnavailable(OSError):
    """The image share itself cannot be read, so no plate can be found on it.

    An unmounted mountpoint is an ordinary empty folder, so a missing plate and
    a dropped share look alike until the root itself is checked. Callers that
    catch OSError keep catching this; callers that can offer to look again
    catch it by name.
    """

    def __init__(self, root: Path, reason: str) -> None:
        super().__init__(f"plate images on {root} cannot be read: {reason}")
        self.root = root
        self.reason = reason


def natural_name_key(value: str) -> tuple:
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", value)
    )


def latest_image_source(repository, plate_code: str) -> tuple[int, str]:
    """Return the newest batch that already has images and its highest profile.

    RockMaker creates batch folders for scheduled inspections before imaging, so
    the newest folder alone may still be empty.
    """
    batches = repository.available_batches(plate_code)
    if not batches:
        raise PlateImagesNotFoundError(f"no batches found for plate {plate_code}")
    for batch_id in sorted(batches, reverse=True):
        profiles = repository.available_profiles(plate_code, batch_id)
        if profiles:
            return batch_id, max(profiles, key=natural_name_key)
    raise PlateImagesNotFoundError(f"no imaged batches found for plate {plate_code}")


class RockMakerImageRepository:
    """Read crystal images from the legacy RockMaker directory layout."""

    _BATCH_PATTERN = re.compile(r"^batchID_(\d+)$")
    _WELL_PATTERN = re.compile(r"^wellNum_(\d+)$")
    _IMAGE_PATTERN = re.compile(r"^d(\d+)_.*_ef\.jpg$", re.IGNORECASE)
    _REVISION_PATTERN = re.compile(r"_r(\d+)_", re.IGNORECASE)

    def __init__(
        self,
        root: Path | str,
        require_network_mount: bool = False,
        mount_table: str | None = None,
        share_is_answering: "Callable[[], bool] | None" = None,
    ) -> None:
        self.root = Path(root).expanduser()
        # Operating installations read a mounted share; a folder in its place
        # means the share is gone, not that every plate has been deleted.
        self.require_network_mount = require_network_mount
        self.mount_table = mount_table
        # Whether the share is answering at all, from whoever is already
        # asking it off the window's thread. See _refuse_while_share_is_away.
        self.share_is_answering = share_is_answering
        # Told when a read of the share failed on the share's own account, so
        # that whoever answers the question above can learn it from the
        # failure instead of from a reading that has not come round yet.
        # Called on whatever thread was reading, so it must only record.
        self.share_failed: Callable[[], None] | None = None

    def _share_has_failed(self) -> None:
        """Say that the share itself would not be read. Never for a refusal.

        A refusal is this object repeating what it was told; a failure is
        news. Told apart because the news is what lets the next read be
        refused at once: with the share gone mid-session, the first read
        pays its ten seconds and every one after it is free.
        """
        if self.share_failed is not None:
            self.share_failed()

    def _refuse_while_share_is_away(self) -> None:
        """Say no without asking, while the share is known not to answer.

        One ``is_dir`` on a dropped cifs mount returns EHOSTDOWN after ten
        seconds exactly, and the caller is usually the thread that draws:
        opening a plate froze the window for ten seconds, and a step of the
        walk for ten more. The ten seconds buy nothing - the answer is the
        same answer the share gave the last time anything asked it.

        So the one caller that can afford to wait does the asking: the
        window reads every share on worker threads with a deadline, for the
        lamps in its panel, and hands that reading in here. Refusing from it
        costs nothing and cannot block.

        Unknown reads as answering. A guess may never refuse a read that
        would have worked, and no reading has come back yet when the window
        is still being built.
        """
        answering = self.share_is_answering
        if answering is not None and not answering():
            raise ImageSourceUnavailable(self.root, "the share is not answering")

    def _entries(self, directory) -> tuple[os.DirEntry, ...]:
        """A folder's contents; a share that drops mid-read says so.

        scandir rather than iterdir because of what it hands back: an entry
        that already knows whether it is a file or a folder, from the same
        read that found it. Asking a Path the same question is a separate
        trip to the filesystem, and over the beamline's share every trip is
        a packet and a wait. Loading one plate asked 97 folders for their
        contents and then made 386 further calls to ask what the entries
        were; the folder reads are the work, and the rest is now free.

        Takes a Path or an entry from another listing: an entry carries its
        own path, which is what lets a batch folder found here be read here.
        """
        self._refuse_while_share_is_away()
        try:
            with os.scandir(directory) as entries:
                return tuple(entries)
        except OSError as error:
            self._share_has_failed()
            raise ImageSourceUnavailable(self.root, str(error)) from error

    def _explain_missing(self, path: Path, plate_code: str = "") -> Exception:
        """Why ``path`` is not there: the share, or the plate itself.

        ``plate_code`` is given when the plate's own folder is missing, so the
        window can say which plate is not there rather than quoting a path.
        """
        try:
            self._refuse_while_share_is_away()
            root_is_there = self.root.is_dir()
        except ImageSourceUnavailable as away:
            return away
        except OSError as error:
            self._share_has_failed()
            return ImageSourceUnavailable(self.root, str(error))
        if not root_is_there:
            self._share_has_failed()
            return ImageSourceUnavailable(self.root, "the folder is missing")
        if self.require_network_mount and not is_network_mount(self.root, self.mount_table):
            self._share_has_failed()
            return ImageSourceUnavailable(self.root, "the network share is not mounted")
        missing = PlateImagesNotFoundError(f"plate directory does not exist: {path}")
        missing.plate_code = plate_code
        return missing

    @staticmethod
    def shard_for(plate_code: str | int) -> str:
        """The folder RockMaker files a plate under: the code's last three digits.

        Read off the share itself, against all 1705 plate folders at BL-5C on
        2026-10-19: every one of them sits under ``str(code % 1000)``, written
        without leading zeros. So 2164 and 1164 share "164", 2002 and 1002
        share "2", 2000 is in "0", and a code below 1000 is its own folder.

        The rule here used to be copied from XtalViewer 2.0's utils/func.py,
        which sent 2100 and up to a folder named after the whole code, and
        1002 and 2002 to "02". Ninety-three of the plates on the share could
        not be found that way, plate 2164 among them.
        """
        code = str(plate_code).strip()
        if not code.isdigit():
            raise InvalidPlateCodeError(f"invalid plate code: {plate_code!r}")
        return str(int(code) % 1000)

    def plate_directory(self, plate_code: str | int) -> Path:
        code = str(plate_code).strip()
        self._refuse_while_share_is_away()
        shard = self.shard_for(code)
        shard_dir = self.root / shard
        underscored = shard_dir / f"plateID_{code}"
        compact = shard_dir / f"plateID{code}"
        # Guarded, because these two are the first thing a read of any plate
        # does and the share answers them with EHOSTDOWN after ten seconds
        # when it is gone. Unguarded, that came out as a bare OSError -
        # "[Errno 112] Host is down" where the window wanted to say the
        # share could not be read - and, worse, said nothing to anybody, so
        # the next plate opened paid the same ten seconds again.
        try:
            if underscored.is_dir() or not compact.is_dir():
                return underscored
        except OSError as error:
            self._share_has_failed()
            raise ImageSourceUnavailable(self.root, str(error)) from error
        return compact

    def load_plate(self, plate_code: str | int, profile: str = "profileID_1") -> PlateImages:
        code = str(plate_code).strip()
        plate_dir = self.plate_directory(code)
        candidates: list[tuple[int, tuple[CrystalImage, ...]]] = []

        if not plate_dir.is_dir():
            raise self._explain_missing(plate_dir, code)

        for batch_dir in self._entries(plate_dir):
            match = self._BATCH_PATTERN.fullmatch(batch_dir.name)
            if not match or not batch_dir.is_dir():
                continue
            batch_id = int(match.group(1))
            images = self._images_in_batch(code, batch_id, batch_dir, profile)
            if images:
                candidates.append((batch_id, images))

        if not candidates:
            raise PlateImagesNotFoundError(
                f"no original images for plate {code} and profile {profile}"
            )

        batch_id, images = max(candidates, key=lambda item: item[0])
        return PlateImages(code, batch_id, profile, images)

    def available_batches(self, plate_code: str | int) -> tuple[int, ...]:
        code = str(plate_code).strip()
        plate_dir = self.plate_directory(code)
        if not plate_dir.is_dir():
            raise self._explain_missing(plate_dir, code)
        return tuple(
            sorted(
                int(match.group(1))
                for batch_dir in self._entries(plate_dir)
                if batch_dir.is_dir()
                and (match := self._BATCH_PATTERN.fullmatch(batch_dir.name))
            )
        )

    def load_plate_batch(
        self,
        plate_code: str | int,
        batch_id: int,
        profile: str = "profileID_1",
    ) -> PlateImages:
        code = str(plate_code).strip()
        plate_dir = self.plate_directory(code)
        if batch_id < 0:
            raise ValueError("batch_id must be non-negative")
        batch_dir = plate_dir / f"batchID_{batch_id}"
        if not batch_dir.is_dir():
            raise self._explain_missing(batch_dir)
        images = self._images_in_batch(code, batch_id, batch_dir, profile)
        if not images:
            raise PlateImagesNotFoundError(
                f"no original images for plate {code}, batch {batch_id}, profile {profile}"
            )
        return PlateImages(code, batch_id, profile, images)

    def available_profiles(
        self, plate_code: str | int, batch_id: int
    ) -> tuple[str, ...]:
        code = str(plate_code).strip()
        batch_dir = self.plate_directory(code) / f"batchID_{batch_id}"
        if not batch_dir.is_dir():
            raise self._explain_missing(batch_dir)
        profiles = {
            profile_dir.name
            for well_dir in self._entries(batch_dir)
            if well_dir.is_dir() and self._WELL_PATTERN.fullmatch(well_dir.name)
            for profile_dir in self._entries(well_dir)
            if profile_dir.is_dir() and profile_dir.name.startswith("profileID_")
        }
        return tuple(sorted(profiles))

    def _images_in_batch(
        self,
        plate_code: str,
        batch_id: int,
        batch_dir,
        profile: str,
    ) -> tuple[CrystalImage, ...]:
        selected: dict[tuple[int, int], tuple[int, Path]] = {}

        for well_dir in self._entries(batch_dir):
            well_match = self._WELL_PATTERN.fullmatch(well_dir.name)
            if not well_match or not well_dir.is_dir():
                continue
            well_number = int(well_match.group(1))
            profile_dir = Path(well_dir) / profile
            if not profile_dir.is_dir():
                continue

            for image_path in self._entries(profile_dir):
                image_match = self._IMAGE_PATTERN.fullmatch(image_path.name)
                if not image_match or not image_path.is_file():
                    continue
                drop_number = int(image_match.group(1))
                revision_match = self._REVISION_PATTERN.search(image_path.name)
                revision = int(revision_match.group(1)) if revision_match else -1
                key = (well_number, drop_number)
                current = selected.get(key)
                if current is None or (revision, image_path.name) > (
                    current[0], current[1].name
                ):
                    selected[key] = (revision, Path(image_path))

        return tuple(
            CrystalImage(
                plate_code=plate_code,
                batch_id=batch_id,
                well_number=well_number,
                drop_number=drop_number,
                profile=profile,
                path=path,
            )
            for (well_number, drop_number), (_, path) in sorted(selected.items())
        )
