from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import time
from typing import Protocol

from xtalflow.domain import (
    CrystalImage,
    CalibrationMethod,
    ImageCalibration,
    ImageFilter,
    PlateImages,
    PlateFormat,
    Project,
    ProjectImageSet,
    ReviewPreferences,
    ReviewProgress,
    ReviewSession,
    TargetPoint,
    plate_format_by_id,
)
from xtalflow.domain.fragment_screening import CrystalTarget, SelectedCrystal

from .review_controller import ReviewController
from .review_port import ReviewPersistenceError


@dataclass(frozen=True)
class ProjectReviewStatistics:
    total_images: int
    reviewed_images: int
    target_images: int
    target_points: int
    reviewed_without_targets: int
    unreviewed_images: int


class TargetValidationIssue(str, Enum):
    CALIBRATION_MISSING = "calibration_missing"
    CALIBRATION_UNCONFIRMED = "calibration_unconfirmed"
    OUTSIDE_WELL = "outside_well"


# Without a confirmed boundary there are no millimetres to send an instrument,
# so these two stop a plan being built. A position beyond the boundary does
# not: the detected outline is often smaller than the well, and only the
# person looking at the image can say whether the position is where they
# meant it. The SHIFTER worksheet carries no coordinates at all, and the ECHO
# dispenses without touching the plate, so the cost of being wrong is a
# misplaced drop - the user's call to make, with the warning in front of them.
BLOCKING_ISSUES = (
    TargetValidationIssue.CALIBRATION_MISSING,
    TargetValidationIssue.CALIBRATION_UNCONFIRMED,
)


@dataclass(frozen=True)
class ProjectTargetSummary:
    image_set_id: str
    image: CrystalImage
    target_number: int
    target: TargetPoint
    calibration: ImageCalibration | None

    @property
    def validation_issues(self) -> tuple[TargetValidationIssue, ...]:
        calibration = self.calibration
        if calibration is None:
            return (TargetValidationIssue.CALIBRATION_MISSING,)
        issues: list[TargetValidationIssue] = []
        if not calibration.confirmed:
            issues.append(TargetValidationIssue.CALIBRATION_UNCONFIRMED)
        if not calibration.contains(self.target.x_px, self.target.y_px):
            issues.append(TargetValidationIssue.OUTSIDE_WELL)
        return tuple(issues)

    @property
    def is_ready(self) -> bool:
        return not self.validation_issues

    @property
    def blocks_planning(self) -> bool:
        """Whether this position stops the experiment being planned at all."""
        return any(issue in BLOCKING_ISSUES for issue in self.validation_issues)


@dataclass(frozen=True)
class ProjectWellSummary:
    """One selected well, with everything the dock says about it.

    The dock used to list one row per soaking position, which showed a well
    with three positions three times and made the list's length the number of
    positions rather than of wells. Two of the three problems it reports -
    a missing boundary and an unconfirmed one - belong to the well anyway;
    only a position outside the well belongs to a position.
    """

    image_set_id: str
    image: CrystalImage
    targets: tuple[TargetPoint, ...]
    calibration: ImageCalibration | None
    outside_count: int
    issues: tuple[TargetValidationIssue, ...]

    @property
    def is_ready(self) -> bool:
        return not self.issues

    @property
    def blocks_planning(self) -> bool:
        return any(issue in BLOCKING_ISSUES for issue in self.issues)

    @property
    def selected_at(self):
        """When the first position in this well was placed."""
        return min(target.selected_at for target in self.targets)

    @property
    def worst_issue(self) -> "TargetValidationIssue | None":
        """The one to show: what blocks the plan first, then what only warns."""
        for issue in (
            TargetValidationIssue.CALIBRATION_MISSING,
            TargetValidationIssue.CALIBRATION_UNCONFIRMED,
            TargetValidationIssue.OUTSIDE_WELL,
        ):
            if issue in self.issues:
                return issue
        return None


class ImageRepositoryPort(Protocol):
    def load_plate(self, plate_code: str, profile: str = "profileID_1") -> PlateImages: ...

    def load_plate_batch(
        self, plate_code: str, batch_id: int, profile: str = "profileID_1"
    ) -> PlateImages: ...


# How long a reading of a plate's images stands as the plate as it is.
# Opening an image set reads it off the share, because a batch still being
# imaged gains images while the window is open. But one reading is 97 folder
# reads and 98 further calls, each a packet and a wait over the share, and
# comparing two plates by switching between them paid for the whole of both
# at every switch - seconds at a time, with nothing changed in between.
PLATE_LISTING_IS_FRESH_SECONDS = 60.0


class ProjectController:
    """Manage project image-set membership and the active plate review."""

    def __init__(
        self,
        image_repository: ImageRepositoryPort,
        workspace_store=None,
        default_auto_advance_count: int = 1,
    ) -> None:
        self.image_repository = image_repository
        self.workspace_store = workspace_store
        self.projects: list[Project] = (
            list(workspace_store.load_projects()) if workspace_store is not None else []
        )
        self.last_open_project_id: str | None = (
            workspace_store.load_last_open_project()
            if workspace_store is not None
            else None
        )
        self.active_project: Project | None = None
        self.review_controller: ReviewController | None = None
        self.default_auto_advance_count = default_auto_advance_count
        # Scanning an image set walks every well folder on the RockMaker share.
        # Statistics and summaries run after each click, so reuse the listing
        # until the user opens that image set again.
        self._plate_cache: dict[tuple[str, int, str], PlateImages] = {}
        # The stored review of the plates nobody is working in: see
        # _review_material_for_reading.
        self._review_material_read: dict[tuple[str, str, int, str], tuple] = {}
        self._plate_read_at: dict[tuple[str, int, str], float] = {}
        # The review filter belongs to the user's pass through the workspace,
        # not to one plate, so it survives switching image sets.
        self._image_filter = ImageFilter.ALL
        # Review positions belong to the open experiment; "" is the shared
        # workspace review used before experiments owned their selection.
        self.experiment_id = ""

    def create_project(self, name: str) -> Project:
        self._checkpoint_active_review()
        project = Project.create(name)
        self.projects.append(project)
        self.active_project = project
        self._release_review_controller()
        self._save_project(project)
        self._save_last_open_project(project.id)
        return project

    def open_project(self, project_id: str) -> Project:
        project = self._project(project_id)
        self._checkpoint_active_review()
        self.active_project = project
        self._save_last_open_project(project.id)
        self._release_review_controller()
        if project.active_image_set_id is not None:
            self.activate_image_set(project.active_image_set_id)
        return project

    def add_latest_image_set(
        self, plate_code: str, plate_format: PlateFormat, profile: str = "profileID_1"
    ) -> ProjectImageSet:
        self._require_active_project()  # a plate is added to a project, not to nothing
        plate = self.image_repository.load_plate(plate_code, profile)
        self._cache_plate(plate)
        return self._add_loaded_image_set(plate, plate_format)

    def add_pinned_image_set(
        self,
        plate_code: str,
        batch_id: int,
        profile: str,
        plate_format: PlateFormat,
        plate: PlateImages | None = None,
    ) -> ProjectImageSet:
        """``plate`` is images already read, so the share is read only once."""
        if plate is None:
            plate = self.image_repository.load_plate_batch(plate_code, batch_id, profile)
        self._cache_plate(plate)
        return self._add_loaded_image_set(plate, plate_format)

    def _add_loaded_image_set(
        self, plate: PlateImages, plate_format: PlateFormat
    ) -> ProjectImageSet:
        project = self._require_active_project()
        plate = self._images_supported_by(plate, plate_format)
        existing = next(
            (
                item
                for item in project.active_image_sets
                if item.source_key == (plate.plate_code, plate.batch_id, plate.profile)
            ),
            None,
        )
        if existing is not None:
            if existing.plate_format_id != plate_format.id:
                raise ValueError(
                    "this image set already exists with a different plate format"
                )
            self.activate_image_set(existing.id)
            return existing
        image_set = project.add_image_set(
            plate.plate_code,
            plate.batch_id,
            plate.profile,
            plate.images[0].image_key,
            plate_format.id,
            plate_format.version,
        )
        self._save_project(project)
        self._activate_loaded_image_set(image_set, plate)
        return image_set

    @property
    def active_image_set(self) -> ProjectImageSet | None:
        project = self.active_project
        if project is None or project.active_image_set_id is None:
            return None
        return next(
            item for item in project.active_image_sets
            if item.id == project.active_image_set_id
        )

    def set_image_set_plate_format(
        self, image_set_id: str, plate_format: PlateFormat
    ) -> ProjectImageSet:
        project = self._require_active_project()
        image_set = next(
            (item for item in project.image_sets if item.id == image_set_id), None
        )
        if image_set is None:
            raise ValueError("image set is not in the active project")
        image_set.plate_format_id = plate_format.id
        image_set.plate_format_version = plate_format.version
        self._save_project(project)
        if project.active_image_set_id == image_set.id:
            self._checkpoint_active_review()
            plate = self._load_image_set_plate(image_set)
            self._activate_loaded_image_set(image_set, plate)
        return image_set

    @property
    def visible_projects(self) -> tuple[Project, ...]:
        return tuple(project for project in self.projects if not project.is_hidden)

    def rename_project(self, project_id: str, name: str) -> None:
        project = self._project(project_id)
        project.rename(name)
        self._save_project(project)

    def hide_project(self, project_id: str) -> None:
        """Take a workspace off the list; its plates and experiments stay stored."""
        project = self._project(project_id)
        if project.is_hidden:
            return
        if len(self.visible_projects) <= 1:
            raise ValueError("keep at least one workspace in the list")
        project.hidden_at = datetime.now(timezone.utc)
        self._save_project(project)

    def restore_project(self, project_id: str) -> None:
        project = self._project(project_id)
        project.hidden_at = None
        self._save_project(project)

    def activate_image_set(self, image_set_id: str) -> ProjectImageSet:
        project = self._require_active_project()
        image_set = next(
            (item for item in project.active_image_sets if item.id == image_set_id), None
        )
        if image_set is None:
            raise ValueError("image set is not in the active project")
        if self.review_controller is not None:
            current = self.review_controller.plate
            if (
                current.plate_code,
                current.batch_id,
                current.profile,
            ) == image_set.source_key:
                return image_set
        self._checkpoint_active_review()
        plate = self._load_image_set_plate(image_set, refresh=True)
        self._activate_loaded_image_set(image_set, plate)
        return image_set

    def move_across_image_sets(
        self, direction: int, image_filter: ImageFilter
    ) -> bool:
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or 1")
        project = self._require_active_project()
        controller = self.review_controller
        if controller is None or project.active_image_set_id is None:
            return False
        image_sets = project.active_image_sets
        current_set_index = next(
            index
            for index, image_set in enumerate(image_sets)
            if image_set.id == project.active_image_set_id
        )
        remaining = (
            image_sets[current_set_index + 1 :]
            if direction > 0
            else tuple(reversed(image_sets[:current_set_index]))
        )
        for image_set in remaining:
            plate = self._load_image_set_plate(image_set)
            candidate = self._filtered_destination(image_set, plate, image_filter, direction)
            if candidate is None:
                continue
            self._checkpoint_active_review()
            self._activate_loaded_image_set(
                image_set, plate, initial_image_key=plate.images[candidate].image_key
            )
            self.review_controller.image_filter = image_filter
            return True
        return False

    def has_adjacent_image_set(self, direction: int) -> bool:
        project = self.active_project
        if project is None or project.active_image_set_id is None:
            return False
        ids = [image_set.id for image_set in project.active_image_sets]
        current = ids.index(project.active_image_set_id)
        return current > 0 if direction < 0 else current < len(ids) - 1

    def project_review_statistics(self) -> ProjectReviewStatistics:
        per_image_set = self.image_set_review_statistics().values()
        return ProjectReviewStatistics(
            *(sum(getattr(item, field) for item in per_image_set)
              for field in ProjectReviewStatistics.__dataclass_fields__)
        )

    def image_set_review_statistics(
        self, listed_only: bool = False
    ) -> dict[str, ProjectReviewStatistics]:
        """Review progress of each active image set, keyed by image set ID.

        ``listed_only`` leaves out the image sets whose plate has not been
        read off the share yet, instead of reading it here. How many images
        a plate holds is a property of the share and of nothing else, so
        every plate in the project had to be listed to fill in the "n of N"
        beside it in the plate list: traced on the instrument, 1728 stat and
        1728 scandir calls on the window's own thread for eighteen plates,
        and every one of them would wait the full soft timeout with the
        share down. The window asks for what has been read, has the rest
        read on a thread, and asks again; until then the plate list says how
        many positions a plate holds and not how much of it has been seen.
        """
        project = self._require_active_project()
        statistics: dict[str, ProjectReviewStatistics] = {}
        for image_set in project.active_image_sets:
            if listed_only and not self.plate_listing_is_held(image_set):
                continue
            plate = self._load_image_set_plate(image_set)
            if (
                project.active_image_set_id == image_set.id
                and self.review_controller is not None
            ):
                session = self.review_controller.session
            else:
                session, _, _, _ = self._review_material_for_reading(
                    image_set, plate
                )
            target_images = target_points = reviewed_without = 0
            for image in plate.images:
                count = session.target_count_for(image)
                if count:
                    target_images += 1
                    target_points += count
                elif session.is_reviewed(image):
                    reviewed_without += 1
            total = len(plate.images)
            reviewed = session.reviewed_count
            statistics[image_set.id] = ProjectReviewStatistics(
                total, reviewed, target_images, target_points, reviewed_without,
                total - reviewed,
            )
        return statistics

    def plate_listing_is_held(self, image_set: ProjectImageSet) -> bool:
        """Whether this image set's plate has been read off the share already."""
        return image_set.source_key in self._plate_cache

    def image_sets_awaiting_targets(self) -> tuple[ProjectImageSet, ...]:
        """Image sets that may hold positions and have not been read yet."""
        return tuple(
            image_set
            for image_set in self.image_sets_awaiting_listing()
            if self._image_set_may_hold_targets(image_set)
        )

    def image_sets_awaiting_listing(self) -> tuple[ProjectImageSet, ...]:
        """The active image sets whose plate nobody has read yet."""
        project = self.active_project
        if project is None:
            return ()
        return tuple(
            image_set
            for image_set in project.active_image_sets
            if not self.plate_listing_is_held(image_set)
        )

    def read_plate_listing(self, image_set: ProjectImageSet) -> PlateImages:
        """Read one image set's plate off the share.

        Safe to call away from the window's thread: it reads the share and
        touches neither the database nor anything this object keeps. What
        comes back is given to keep_plate_listing on the window's thread.
        """
        return self.image_repository.load_plate_batch(
            image_set.plate_code, image_set.batch_id, image_set.profile
        )

    def keep_plate_listing(self, plate: PlateImages) -> None:
        """Keep a plate read elsewhere. The window's thread, like every write."""
        self._cache_plate(plate)

    def project_target_summaries(
        self, listed_only: bool = False
    ) -> tuple[ProjectTargetSummary, ...]:
        """Every position in the project, with the image and boundary it is on.

        ``listed_only`` leaves out the image sets whose plate has not been
        read off the share yet, rather than reading it here. Which image a
        position is on can only be answered by the share, so filling the
        panels asked for twelve plates - 1152 stat and 1152 scandir calls
        on the thread that draws, traced on the instrument, and ten seconds
        each with the share down.

        It is off by default and stays off for everything that has to be
        complete to be right: the plan, the worksheets, removing positions.
        A panel redrawn at every click can show what is known and be asked
        again; a worksheet missing a plate is a wrong worksheet.
        """
        project = self._require_active_project()
        summaries: list[ProjectTargetSummary] = []
        for image_set in project.active_image_sets:
            if listed_only and not self.plate_listing_is_held(image_set):
                continue
            if not self._image_set_may_hold_targets(image_set):
                # Nothing is selected in it, so it has nothing to contribute
                # here - and reading its images to find that out costs a
                # folder read per well of the plate. A workspace holds thirty
                # or more plates and an experiment works on a few of them, so
                # on the share this was most of the wait.
                continue
            plate = self._load_image_set_plate(image_set)
            if (
                project.active_image_set_id == image_set.id
                and self.review_controller is not None
            ):
                session = self.review_controller.session
                scoped_store = self.review_controller.store
            else:
                session, _, _, scoped_store = self._review_material_for_reading(
                    image_set, plate
                )
            for image in plate.images:
                targets = session.targets_for(image)
                if not targets:
                    continue
                calibration = (
                    scoped_store.load_calibration(image.image_key)
                    if scoped_store is not None
                    else None
                )
                summaries.extend(
                    ProjectTargetSummary(
                        image_set.id, image, number, target, calibration
                    )
                    for number, target in enumerate(targets, start=1)
                )
        return tuple(
            sorted(summaries, key=lambda summary: summary.target.selected_at)
        )

    def _image_set_may_hold_targets(self, image_set: ProjectImageSet) -> bool:
        """Whether this image set could contribute a selected well.

        A count in the database rather than a look at the plate: the store
        knows how many positions this experiment holds in this image set
        without anything being read off the share.

        The plate on screen is never skipped. Its session in memory is ahead
        of the database between a click and the checkpoint that follows, so
        a count would read as zero and the well just clicked would vanish
        out of the dock.
        """
        if self.workspace_store is None:
            return True
        project = self.active_project
        if project is not None and project.active_image_set_id == image_set.id:
            return True
        try:
            return self.workspace_store.target_count_for_image_set(
                image_set.id, self.experiment_id
            ) > 0
        except ReviewPersistenceError:
            # The count is here to save work. If it cannot be had, do the work.
            return True

    def project_well_summaries(
        self, listed_only: bool = False
    ) -> tuple[ProjectWellSummary, ...]:
        """Every selected well once, in the order its first position was placed.

        ``listed_only`` as in project_target_summaries, and off by default
        for the same reason.
        """
        grouped: dict[tuple[str, str], list[ProjectTargetSummary]] = {}
        for summary in self.project_target_summaries(listed_only):
            grouped.setdefault(
                (summary.image_set_id, summary.image.image_key), []
            ).append(summary)
        wells = [
            ProjectWellSummary(
                summaries[0].image_set_id,
                summaries[0].image,
                tuple(item.target for item in summaries),
                summaries[0].calibration,
                sum(
                    1 for item in summaries
                    if TargetValidationIssue.OUTSIDE_WELL in item.validation_issues
                ),
                tuple(
                    issue for issue in TargetValidationIssue
                    if any(issue in item.validation_issues for item in summaries)
                ),
            )
            for summaries in grouped.values()
        ]
        return tuple(sorted(wells, key=lambda well: well.selected_at))

    def selected_crystals_for_plan(
        self, skip_blocked: bool = False
    ) -> tuple[SelectedCrystal, ...]:
        """Return calibrated target images in first-selection order.

        ``skip_blocked`` leaves out a well whose boundary is not confirmed
        instead of refusing the whole selection. A plan that uses one well per
        condition can be made from the wells that are ready, and the caller
        says how many were left out; a plan that soaks every selected well
        cannot, so it asks for all of them and gets the refusal.

        A well is left out whole, never target by target: the positions in one
        drop are dispensed to together, and dropping one of them would change
        what the others receive.
        """
        project = self._require_active_project()
        image_sets = {item.id: item for item in project.active_image_sets}
        grouped: dict[str, list[ProjectTargetSummary]] = {}
        blocked: set[str] = set()
        for summary in self.project_target_summaries():
            if summary.blocks_planning:
                if not skip_blocked:
                    raise ValueError(
                        "all targets need a confirmed well boundary before planning"
                    )
                blocked.add(summary.image.image_key)
                continue
            grouped.setdefault(summary.image.image_key, []).append(summary)
        for image_key in blocked:
            grouped.pop(image_key, None)

        crystals: list[SelectedCrystal] = []
        for summaries in grouped.values():
            first = summaries[0]
            image_set = image_sets[first.image_set_id]
            plate_format = plate_format_by_id(
                image_set.plate_format_id, image_set.plate_format_version
            )
            if plate_format is None:
                raise ValueError("all target image sets need a supported plate format")
            address = str(
                plate_format.address_for(
                    first.image.well_number, first.image.drop_number
                )
            )
            targets = []
            for summary in summaries:
                calibration = summary.calibration
                if calibration is None:  # guarded by is_ready; keeps typing explicit
                    raise ValueError("target calibration is missing")
                x_mm, y_mm = calibration.pixel_to_mm(
                    summary.target.x_px, summary.target.y_px
                )
                targets.append(
                    CrystalTarget(
                        summary.target.id,
                        Decimal(str(x_mm)),
                        Decimal(str(y_mm)),
                        summary.target.selected_at,
                    )
                )
            crystals.append(
                SelectedCrystal(
                    first.image.image_key,
                    first.image.plate_code,
                    address,
                    tuple(targets),
                    plate_format.id,
                    str(first.image.path),
                    plate_format.version,
                    image_set.id,
                    image_set.batch_id,
                    image_set.profile,
                )
            )
        return tuple(crystals)

    def valid_unconfirmed_automatic_calibration_count(
        self, min_confidence: float = 0, image_set_id: str | None = None
    ) -> int:
        return len(self._valid_unconfirmed_automatic_calibrations(
            min_confidence, image_set_id
        ))

    def valid_unconfirmed_automatic_calibrations(
        self, min_confidence: float = 0, image_set_id: str | None = None
    ) -> tuple[tuple[str, ImageCalibration], ...]:
        """The automatic wells waiting on nothing but confirmation.

        Handed out and not only counted, because whoever asks the user about
        a number has to confirm the wells that number was taken from.
        Detection runs on a worker thread while the question is on screen,
        and gathering a second time after the answer finds wells the user was
        never shown a number for and never agreed to.
        """
        return self._valid_unconfirmed_automatic_calibrations(
            min_confidence, image_set_id
        )

    def confirm_automatic_calibrations(
        self, candidates: tuple[tuple[str, ImageCalibration], ...]
    ) -> int:
        """Confirm these wells and no others."""
        if not candidates:
            return 0
        if self.workspace_store is None:
            raise ReviewPersistenceError(
                "bulk calibration confirmation requires a persistent project database"
            )
        for candidate_image_set_id, calibration in candidates:
            confirmed = replace(
                calibration, confirmed=True, updated_at=datetime.now(timezone.utc)
            )
            self.workspace_store.scoped_to(
                candidate_image_set_id, self.experiment_id
            ).save_calibration(confirmed)
        return len(candidates)

    def confirm_valid_automatic_calibrations(
        self, min_confidence: float = 0, image_set_id: str | None = None
    ) -> int:
        """Gather automatic wells waiting only on confirmation, and confirm them.

        For the caller that asks the user nothing. Anything that puts a count
        on screen first gathers once with the method above and confirms that.

        A position outside its boundary does not keep a well out of this: the
        detected outline is often smaller than the well, the issue is a
        warning everywhere else, and leaving those wells out made the button
        say "Confirm detected boundaries (0)" while the list beside it showed
        wells waiting to be confirmed.
        """
        return self.confirm_automatic_calibrations(
            self._valid_unconfirmed_automatic_calibrations(
                min_confidence, image_set_id
            )
        )

    def _valid_unconfirmed_automatic_calibrations(
        self, min_confidence: float = 0, only_image_set_id: str | None = None,
    ) -> tuple[tuple[str, ImageCalibration], ...]:
        grouped: dict[tuple[str, str], list[ProjectTargetSummary]] = {}
        for summary in self.project_target_summaries():
            grouped.setdefault(
                (summary.image_set_id, summary.image.image_key), []
            ).append(summary)
        candidates: list[tuple[str, ImageCalibration]] = []
        for (candidate_image_set_id, _), summaries in grouped.items():
            if (
                only_image_set_id is not None
                and candidate_image_set_id != only_image_set_id
            ):
                continue
            calibration = summaries[0].calibration
            if (
                calibration is not None
                and calibration.method is CalibrationMethod.AUTO_CIRCLE
                and not calibration.confirmed
                and calibration.confidence >= min_confidence
                and all(
                    tuple(
                        issue for issue in summary.validation_issues
                        if issue in BLOCKING_ISSUES
                    ) == (TargetValidationIssue.CALIBRATION_UNCONFIRMED,)
                    for summary in summaries
                )
            ):
                candidates.append((candidate_image_set_id, calibration))
        return tuple(candidates)

    def remove_project_targets(self, target_ids: tuple[str, ...]) -> int:
        unique_ids = tuple(dict.fromkeys(target_ids))
        if not unique_ids:
            return 0
        summaries = self.project_target_summaries()
        existing_ids = {summary.target.id for summary in summaries}
        unknown = set(unique_ids) - existing_ids
        if unknown:
            raise ValueError("one or more selected targets no longer exist")
        if self.workspace_store is not None:
            self.workspace_store.delete_targets(unique_ids, self.experiment_id)
        if self.review_controller is not None:
            for target_id in unique_ids:
                self.review_controller.session.remove_target(target_id)
        return len(unique_ids)

    def _load_image_set_plate(
        self, image_set: ProjectImageSet, refresh: bool = False
    ) -> PlateImages:
        """The image set's images, off the share or off the last reading.

        ``refresh`` is what opening an image set asks for, because a batch
        still being imaged gains images while the window is open and the
        plate on screen has to be the plate as it is. It is honoured, but
        not more often than PLATE_LISTING_IS_FRESH_SECONDS: one reading is
        97 folder reads and 98 further calls, every one of them a packet and
        a wait over the share, and switching between two plates to compare
        them asked for the whole of both again at every switch.
        """
        plate_format = plate_format_by_id(
            image_set.plate_format_id, image_set.plate_format_version
        )
        if plate_format is None:
            raise ValueError("image set uses an unsupported plate format")
        if refresh and not self._plate_listing_is_fresh(image_set.source_key):
            plate = None
        else:
            plate = self._plate_cache.get(image_set.source_key)
        if plate is None:
            plate = self.image_repository.load_plate_batch(
                image_set.plate_code, image_set.batch_id, image_set.profile
            )
            self._cache_plate(plate)
        return self._images_supported_by(plate, plate_format)

    def _cache_plate(self, plate: PlateImages) -> None:
        key = (plate.plate_code, plate.batch_id, plate.profile)
        self._plate_cache[key] = plate
        self._plate_read_at[key] = time.monotonic()

    def _plate_listing_is_fresh(self, key: tuple[str, int, str]) -> bool:
        read_at = self._plate_read_at.get(key)
        return (
            read_at is not None
            and time.monotonic() - read_at < PLATE_LISTING_IS_FRESH_SECONDS
        )

    @staticmethod
    def _images_supported_by(
        plate: PlateImages, plate_format: PlateFormat
    ) -> PlateImages:
        supported_drops = {lens.drop_number for lens in plate_format.lenses}
        images = tuple(
            image for image in plate.images if image.drop_number in supported_drops
        )
        if not images:
            raise ValueError(
                f"no images match the selected format: {plate_format.display_name}"
            )
        return PlateImages(plate.plate_code, plate.batch_id, plate.profile, images)

    def move_image_set(self, image_set_id: str, offset: int) -> None:
        project = self._require_active_project()
        project.move_image_set(image_set_id, offset)
        self._save_project(project)

    def archive_image_set(self, image_set_id: str) -> None:
        project = self._require_active_project()
        was_active = project.active_image_set_id == image_set_id
        if was_active:
            self._checkpoint_active_review()
        project.archive_image_set(image_set_id)
        self._save_project(project)
        if was_active:
            self.review_controller = None
            if project.active_image_set_id is not None:
                self.activate_image_set(project.active_image_set_id)

    def restore_image_set(self, image_set_id: str) -> ProjectImageSet:
        project = self._require_active_project()
        image_set = project.restore_image_set(image_set_id)
        self._save_project(project)
        self.activate_image_set(image_set.id)
        return image_set

    def _activate_loaded_image_set(
        self,
        image_set: ProjectImageSet,
        plate: PlateImages,
        initial_image_key: str | None = None,
    ) -> None:
        project = self._require_active_project()
        # The plate that was open becomes one of the plates that are read
        # for counting, and the one opening stops being one.
        self._forget_read_review_material()
        previous_active_id = project.active_image_set_id
        previous_image_key = image_set.active_image_key
        session, progress, preferences, scoped_store = self._load_review_material(
            image_set, plate
        )
        if initial_image_key is not None:
            progress.move_to(initial_image_key)
        controller = ReviewController(
            plate, progress, preferences, session, scoped_store
        )
        controller.image_filter = (
            self.review_controller.image_filter
            if self.review_controller is not None
            else self._image_filter
        )
        try:
            controller.persist_state()
            project.activate(image_set.id)
            image_set.active_image_key = controller.current_image.image_key
            self._save_project(project)
        except (ReviewPersistenceError, ValueError):
            project.active_image_set_id = previous_active_id
            image_set.active_image_key = previous_image_key
            raise
        self.review_controller = controller

    def _review_material_for_reading(
        self, image_set: ProjectImageSet, plate: PlateImages
    ):
        """The stored review of a plate nobody is working in.

        Read once for a question rather than once for each questioner.
        Counting a project's wells asks every plate for its review, and so
        does counting its positions, and the window asks both of those more
        than once for one click on a plate. On the operating account's
        project - eighteen plates of 288 images - one click read a hundred
        and eight plates' worth of review out of the database and threw
        every one of them away: measured offscreen on that project, 0.42 s
        of a 0.95 s click.

        Reading only, and never the plate that is open: that one's review is
        the session the window is working in, and handing a copy of it out
        would make two owners of one plate's answers. Everything that writes
        writes through that session, so letting the whole lot go whenever
        the open plate changes, or its review is written down, is enough to
        keep this from answering with yesterday.
        """
        key = (image_set.id, plate.plate_code, plate.batch_id, plate.profile)
        held = self._review_material_read.get(key)
        if held is not None:
            return held
        material = self._load_review_material(image_set, plate)
        self._review_material_read[key] = material
        return material

    def _forget_read_review_material(self) -> None:
        """Let go of what was read for counting: something has been written."""
        self._review_material_read = {}

    def _load_review_material(self, image_set: ProjectImageSet, plate: PlateImages):
        scoped_store = (
            self.workspace_store.scoped_to(image_set.id, self.experiment_id)
            if self.workspace_store is not None
            else None
        )
        session = ReviewSession()
        plan_key = f"{plate.plate_code}:{plate.batch_id}:{plate.profile}"
        state = None
        if scoped_store is not None:
            image_keys = tuple(image.image_key for image in plate.images)
            session.restore_targets(scoped_store.load_images(image_keys))
            session.restore_reviewed(scoped_store.load_reviewed_images(image_keys))
            state = scoped_store.load_review_state(plan_key)
        if state is None:
            progress = ReviewProgress.create(
                plate.plate_code,
                plate.batch_id,
                plate.profile,
                image_set.active_image_key,
            )
            preferences = ReviewPreferences(self.default_auto_advance_count)
        else:
            progress, preferences = state
        return session, progress, preferences, scoped_store

    def _filtered_destination(
        self,
        image_set: ProjectImageSet,
        plate: PlateImages,
        image_filter: ImageFilter,
        direction: int,
    ) -> int | None:
        session, progress, preferences, _ = self._load_review_material(image_set, plate)
        controller = ReviewController(plate, progress, preferences, session)
        controller.image_filter = image_filter
        candidates = controller.filtered_indices
        if not candidates:
            return None
        return candidates[0] if direction > 0 else candidates[-1]

    def open_experiment(self, experiment_id: str) -> None:
        """Review and select positions for one experiment in the active workspace."""
        if experiment_id == self.experiment_id:
            return
        self._checkpoint_active_review()
        self._release_review_controller()
        self.experiment_id = experiment_id
        project = self.active_project
        if project is not None and project.active_image_set_id is not None:
            self.activate_image_set(project.active_image_set_id)

    def image_sets_in_experiment(self) -> set[str]:
        """Plates the open experiment has selected wells on, for its list."""
        if self.workspace_store is None or not self.experiment_id:
            return set()
        return self.workspace_store.image_sets_with_positions(self.experiment_id)

    def _release_review_controller(self) -> None:
        if self.review_controller is not None:
            self._image_filter = self.review_controller.image_filter
        self.review_controller = None

    def _checkpoint_active_review(self) -> None:
        if self.review_controller is not None:
            self.review_controller.checkpoint_current(mark_reviewed=True)
            self._forget_read_review_material()

    def _project(self, project_id: str) -> Project:
        project = next((item for item in self.projects if item.id == project_id), None)
        if project is None:
            raise ValueError("project does not exist")
        return project

    def _require_active_project(self) -> Project:
        if self.active_project is None:
            raise ValueError("no project is open")
        return self.active_project

    def _save_project(self, project: Project) -> None:
        if self.workspace_store is not None:
            self.workspace_store.save_project(project)

    def _save_last_open_project(self, project_id: str) -> None:
        self.last_open_project_id = project_id
        if self.workspace_store is not None:
            self.workspace_store.save_last_open_project(project_id)
