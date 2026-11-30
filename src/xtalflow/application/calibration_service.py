from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import hypot
from typing import Protocol

from xtalflow.domain import (
    CalibrationMethod,
    CrystalImage,
    ImageCalibration,
    WellBoundary,
)


class CalibrationDetectionError(RuntimeError):
    """A trustworthy well boundary could not be detected."""


class CalibrationImageUnreadable(CalibrationDetectionError):
    """The image itself could not be read, so nothing was decided about it.

    Apart from the base class because the two must not be remembered alike:
    "no circle here" is an answer about the image and the same every time,
    while "the file could not be read" is the share's answer at one moment,
    and every share here is unmounted by a reboot and mounted again by hand.
    """


class WellDetectorPort(Protocol):
    def detect(self, image: CrystalImage) -> WellBoundary: ...


class CalibrationStorePort(Protocol):
    def load_calibration(self, image_key: str) -> ImageCalibration | None: ...

    def save_calibration(self, calibration: ImageCalibration) -> None: ...


class WellCalibrationService:
    def __init__(
        self,
        detector: WellDetectorPort,
        physical_diameter_mm: float,
        store: CalibrationStorePort | None = None,
    ) -> None:
        if physical_diameter_mm <= 0:
            raise ValueError("physical diameter must be positive")
        self.detector = detector
        self.physical_diameter_mm = physical_diameter_mm
        self.store = store
        self._cache: dict[str, ImageCalibration] = {}
        # Why detection refused an image, against its key. Detection costs
        # about a tenth of a second and says the same thing every time about
        # the same file, so a well whose circle cannot be found used to pay
        # that again at every single visit. Kept in memory only, and never
        # for an unreadable file: see CalibrationImageUnreadable.
        self._refusals: dict[str, str] = {}

    def calibration_for(
        self, image: CrystalImage, force_detection: bool = False
    ) -> ImageCalibration:
        if not force_detection:
            held = self.held(image)
            if held is not None:
                return held
            refused = self.refusal_for(image)
            if refused is not None:
                raise CalibrationDetectionError(refused)
        try:
            boundary = self.detector.detect(image)
        except CalibrationImageUnreadable:
            raise
        except CalibrationDetectionError as error:
            self.refuse(image.image_key, str(error))
            raise
        return self.record(image, boundary)

    def record(self, image: CrystalImage, boundary: WellBoundary) -> ImageCalibration:
        """Keep a boundary, whoever detected it and whenever.

        Detection does not have to happen on the way to showing an image: it
        is the same answer whenever it is asked for, so it can be done ahead
        of the walk and handed here.
        """
        calibration = ImageCalibration(
            image.image_key,
            boundary.center_x_px,
            boundary.center_y_px,
            boundary.radius_x_px,
            boundary.radius_y_px,
            self.physical_diameter_mm,
            CalibrationMethod.AUTO_CIRCLE,
            boundary.confidence,
            False,
            datetime.now(timezone.utc),
        )
        self.save(calibration)
        return calibration

    def refuse(self, image_key: str, reason: str) -> None:
        """Remember that detection refused this image, so it is not asked again."""
        self._refusals[image_key] = reason

    def held(self, image: CrystalImage) -> ImageCalibration | None:
        """The boundary already known for this image, without detecting one."""
        cached = self._cache.get(image.image_key)
        if cached is not None and self._diameter_matches(cached):
            return cached
        if self.store is not None:
            stored = self.store.load_calibration(image.image_key)
            if stored is not None and self._diameter_matches(stored):
                self._cache[image.image_key] = stored
                return stored
        return None

    def decision_for(self, image: CrystalImage) -> ImageCalibration | None:
        """Any boundary stored for this image, whatever lens it was drawn for.

        ``held`` answers for this service's lens and nothing else, which is
        right for showing a boundary: a 2.8 mm circle is not an answer about
        a 2.77 mm lens. It is wrong for asking whether anybody has decided,
        because the row is keyed by image alone and writing to it replaces
        whatever is there. An image set whose plate format was changed has
        rows of the old lens's diameter, and a hand-drawn boundary among
        them was measurably taken back by a detection of the new one.
        """
        cached = self._cache.get(image.image_key)
        if cached is not None:
            return cached
        if self.store is not None:
            return self.store.load_calibration(image.image_key)
        return None

    def refusal_for(self, image: CrystalImage) -> str | None:
        """Why detection refused this image before, if it did."""
        return self._refusals.get(image.image_key)

    def _diameter_matches(self, calibration: ImageCalibration) -> bool:
        return abs(calibration.physical_diameter_mm - self.physical_diameter_mm) < 1e-9

    def save_manual_three_point(
        self,
        image: CrystalImage,
        points: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
    ) -> ImageCalibration:
        center_x, center_y, radius = circle_from_three_points(points)
        calibration = ImageCalibration(
            image.image_key,
            center_x,
            center_y,
            radius,
            radius,
            self.physical_diameter_mm,
            CalibrationMethod.MANUAL_THREE_POINT,
            1.0,
            True,
            datetime.now(timezone.utc),
        )
        self.save(calibration)
        return calibration

    def save(self, calibration: ImageCalibration) -> None:
        if self.store is not None:
            self.store.save_calibration(calibration)
        self._cache[calibration.image_key] = calibration
        # A boundary is an answer where there was none, whoever drew it.
        self._refusals.pop(calibration.image_key, None)

    def confirm(self, calibration: ImageCalibration) -> ImageCalibration:
        confirmed = replace(
            calibration, confirmed=True, updated_at=datetime.now(timezone.utc)
        )
        self.save(confirmed)
        return confirmed


def circle_from_three_points(
    points: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
) -> tuple[float, float, float]:
    (x1, y1), (x2, y2), (x3, y3) = points
    determinant = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(determinant) < 1e-6:
        raise ValueError("the three calibration points must not be collinear")
    x1_sq = x1 * x1 + y1 * y1
    x2_sq = x2 * x2 + y2 * y2
    x3_sq = x3 * x3 + y3 * y3
    center_x = (
        x1_sq * (y2 - y3) + x2_sq * (y3 - y1) + x3_sq * (y1 - y2)
    ) / determinant
    center_y = (
        x1_sq * (x3 - x2) + x2_sq * (x1 - x3) + x3_sq * (x2 - x1)
    ) / determinant
    radius = hypot(x1 - center_x, y1 - center_y)
    return center_x, center_y, radius


@dataclass(frozen=True)
class DetectedBoundary:
    """What detection made of one image: a boundary, or why there is none."""

    image: CrystalImage
    boundary: WellBoundary | None
    refusal: str = ""
    # False when the file could not be read, which says nothing about the
    # image and must not be remembered as a refusal.
    about_the_image: bool = True


def detect_boundaries(
    detector: WellDetectorPort,
    images: Sequence[CrystalImage],
    report: Callable[[DetectedBoundary], None],
    should_stop: Callable[[], bool] = lambda: False,
    is_decided: Callable[[CrystalImage], bool] = lambda image: False,
) -> None:
    """Detect each image in turn, reporting every one as it is finished.

    Written to be run off the thread that draws, so ``report`` is called from
    wherever this is: it is given something that can take a value from
    another thread, and never a window or a database. It asks ``should_stop``
    before each image rather than after, so that a plate which has been
    closed costs nothing more.

    ``is_decided`` is asked the same way, and for the same reason the other
    way round: the walk detects whatever it reaches before this does, so by
    the time this arrives the answer may already exist. Detecting it again
    would cost a tenth of a second of a core that the walk is competing for.
    Whatever answers it must be readable from this thread without touching a
    database or a window.
    """
    for image in images:
        if should_stop():
            return
        if is_decided(image):
            continue
        try:
            report(DetectedBoundary(image, detector.detect(image)))
        except CalibrationImageUnreadable as error:
            report(DetectedBoundary(image, None, str(error), False))
        except CalibrationDetectionError as error:
            report(DetectedBoundary(image, None, str(error)))
