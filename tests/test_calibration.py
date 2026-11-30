from pathlib import Path
import sqlite3

import pytest

from xtalflow.application import (
    CalibrationDetectionError,
    CalibrationImageUnreadable,
    WellCalibrationService,
    circle_from_three_points,
    detect_boundaries,
)
from xtalflow.domain import (
    CalibrationMethod,
    CrystalImage,
    ImageCalibration,
    Project,
    WellBoundary,
)
from xtalflow.infrastructure import (
    OpenCVWellDetector,
    RockMakerImageRepository,
    SQLiteReviewStore,
)
from xtalflow.settings import DEFAULT_SETTINGS


FIXTURE_ROOT = DEFAULT_SETTINGS.rmserver_root


def test_three_point_circle_and_physical_coordinate_conversion() -> None:
    center_x, center_y, radius = circle_from_three_points(
        ((10, 0), (0, 10), (-10, 0))
    )
    calibration = ImageCalibration.automatic(
        "image", center_x, center_y, radius, 0.9, 2.77
    )

    assert center_x == pytest.approx(0)
    assert center_y == pytest.approx(0)
    assert radius == pytest.approx(10)
    assert calibration.pixel_to_mm(0, 0) == pytest.approx((0, 0))
    assert calibration.pixel_to_mm(10, 0) == pytest.approx((1.385, 0))
    assert calibration.pixel_to_mm(0, 10) == pytest.approx((0, 1.385))


def test_collinear_manual_points_are_rejected() -> None:
    with pytest.raises(ValueError):
        circle_from_three_points(((0, 0), (1, 1), (2, 2)))


def test_calibration_is_persisted_per_project_image_set(tmp_path: Path) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    project = Project.create("Calibration")
    image_set = project.add_image_set("1070", 5947, "profileID_1", "image")
    store.workspace.save_project(project)
    scoped = store.workspace.scoped_to(image_set.id)
    image = CrystalImage("1070", 5947, 1, 1, "profileID_1", Path("image.jpg"))

    service = WellCalibrationService(OpenCVWellDetector(), 2.77, scoped)
    saved = service.save_manual_three_point(
        image, ((110, 100), (100, 110), (90, 100))
    )
    restored = scoped.load_calibration(image.image_key)

    assert restored == saved
    assert restored.method is CalibrationMethod.MANUAL_THREE_POINT
    assert restored.confirmed
    store.close()


def test_automatic_calibration_can_be_explicitly_confirmed(tmp_path: Path) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    project = Project.create("Confirmation")
    image_set = project.add_image_set("1070", 5947, "profileID_1", "image")
    store.workspace.save_project(project)
    scoped = store.workspace.scoped_to(image_set.id)
    service = WellCalibrationService(OpenCVWellDetector(), 2.77, scoped)
    automatic = ImageCalibration.automatic("image", 100, 100, 50, 0.9, 2.77)
    service.save(automatic)

    confirmed = service.confirm(automatic)

    assert confirmed.confirmed
    assert confirmed.method is CalibrationMethod.AUTO_CIRCLE
    assert scoped.load_calibration("image") == confirmed
    store.close()


def test_schema_v7_corrects_previous_3_8_mm_calibration(tmp_path: Path) -> None:
    database_path = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewStore(database_path)
    project = Project.create("Old diameter")
    image_set = project.add_image_set("1070", 5947, "profileID_1", "image")
    store.workspace.save_project(project)
    old = ImageCalibration.automatic("image", 100, 100, 50, 0.9, 3.8)
    store.workspace.scoped_to(image_set.id).save_calibration(old)
    store.close()
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA user_version = 6")
    connection.commit()
    connection.close()

    migrated = SQLiteReviewStore(database_path)
    calibration = migrated.workspace.scoped_to(image_set.id).load_calibration("image")

    assert calibration.physical_diameter_mm == 2.77
    migrated.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_detector_finds_outer_well_on_real_fixture() -> None:
    image = RockMakerImageRepository(FIXTURE_ROOT).load_plate("2070").images[0]

    boundary = OpenCVWellDetector().detect(image)

    assert boundary.confidence > 0.8
    assert 600 < boundary.center_x_px < 680
    assert 480 < boundary.center_y_px < 550
    assert 460 < boundary.radius_x_px < 510


def test_the_boundary_line_puts_the_exception_before_the_score() -> None:
    """The count of positions outside is the one thing that must survive.

    The line is drawn by a plain QLabel, which clips without an ellipsis,
    and the beamline measured what it is given: the sentence needs 749px
    and gets 436 with a panel open, so it stops inside "auto, outline fit"
    every time. Written with the count last, the only news in the line was
    the one thing never drawn, and what was drawn read as a finished
    sentence. Nothing fits that width, so the order is the whole defence.
    """
    from dataclasses import replace

    from xtalflow.ui.calibration_inspector import calibration_status

    confirmed = replace(
        ImageCalibration.automatic("image", 100.0, 100.0, 50.0, 0.95, 2.77),
        confirmed=True,
    )

    text, kind = calibration_status(confirmed, positions_outside=3)
    assert kind == "attention"
    assert "3 positions outside boundary" in text
    assert text.index("3 positions outside") < text.index("outline fit"), text
    # The words "confirmed" cost more room than the line has. The beamline
    # took that trade knowingly: the Accept button beside this line is gone
    # once the boundary is confirmed, so its absence says it instead.
    assert "confirmed" not in text, text

    one, _ = calibration_status(confirmed, positions_outside=1)
    assert "1 position outside boundary" in one
    assert one.index("1 position outside") < one.index("outline fit"), one


class _CountingDetector:
    """Answers as told and says how often it was asked."""

    def __init__(self, answers) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    def detect(self, image: CrystalImage):
        self.asked.append(image.image_key)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _image(well: int = 1) -> CrystalImage:
    return CrystalImage("1070", 5947, well, 1, "profileID_1", Path(f"{well}.jpg"))


def test_an_image_detection_refused_is_not_detected_again() -> None:
    """Detection is a tenth of a second and the same answer every time.

    A well whose circle cannot be found used to pay that again at every
    visit, and a plate has wells that are visited many times.
    """
    detector = _CountingDetector([CalibrationDetectionError("no circle here")])
    service = WellCalibrationService(detector, 2.77)
    image = _image()

    for _ in range(3):
        with pytest.raises(CalibrationDetectionError, match="no circle here"):
            service.calibration_for(image)

    assert detector.asked == [image.image_key]
    # Asking again on purpose still asks.
    with pytest.raises(CalibrationDetectionError):
        service.calibration_for(image, force_detection=True)
    assert len(detector.asked) == 2


def test_an_unreadable_image_is_asked_again_when_the_share_comes_back() -> None:
    """A file that could not be read is the share's answer, not the image's.

    Every share here is unmounted by a reboot and mounted again by hand, so
    remembering that refusal would leave the well without a boundary for the
    rest of the session, long after the images came back.
    """
    found = WellBoundary(612.0, 512.0, 480.0, 480.0, 0.9)
    detector = _CountingDetector(
        [CalibrationImageUnreadable("cannot read calibration image: 1.jpg"), found]
    )
    service = WellCalibrationService(detector, 2.77)
    image = _image()

    with pytest.raises(CalibrationImageUnreadable):
        service.calibration_for(image)
    calibration = service.calibration_for(image)

    assert len(detector.asked) == 2
    assert calibration.radius_x_px == 480.0


def test_a_boundary_detected_ahead_of_the_walk_is_kept_as_our_own() -> None:
    detector = _CountingDetector([CalibrationDetectionError("never asked")])
    service = WellCalibrationService(detector, 2.77)
    image = _image()

    recorded = service.record(image, WellBoundary(600.0, 500.0, 470.0, 470.0, 0.8))

    assert service.held(image) == recorded
    assert service.calibration_for(image) == recorded
    assert recorded.method is CalibrationMethod.AUTO_CIRCLE
    assert not recorded.confirmed, "nobody has looked at it yet"
    assert detector.asked == [], "it was already known"


def test_a_boundary_drawn_by_hand_takes_back_an_earlier_refusal() -> None:
    detector = _CountingDetector([CalibrationDetectionError("no circle here")])
    service = WellCalibrationService(detector, 2.77)
    image = _image()
    with pytest.raises(CalibrationDetectionError):
        service.calibration_for(image)

    drawn = service.save_manual_three_point(
        image, ((110, 100), (100, 110), (90, 100))
    )

    assert service.calibration_for(image) == drawn


def test_detection_ahead_reports_every_image_and_stops_when_told() -> None:
    images = [_image(well) for well in (1, 2, 3, 4)]
    found = WellBoundary(612.0, 512.0, 480.0, 480.0, 0.9)
    detector = _CountingDetector([found])
    reported: list = []

    detect_boundaries(
        detector, images, reported.append, lambda: len(reported) >= 2
    )

    assert len(reported) == 2, "it asks before each image, not after"
    assert [result.image.well_number for result in reported] == [1, 2]
    assert all(result.boundary == found for result in reported)


def test_detection_ahead_tells_a_refusal_from_an_unreadable_file() -> None:
    """The caller has to know which to remember and which to ask again."""
    images = [_image(1), _image(2)]
    detector = _CountingDetector(
        [
            CalibrationDetectionError("well-circle confidence is too low (30%)"),
            CalibrationImageUnreadable("cannot read calibration image: 2.jpg"),
        ]
    )
    reported: list = []

    detect_boundaries(detector, images, reported.append)

    assert [result.about_the_image for result in reported] == [True, False]
    assert all(result.boundary is None for result in reported)
    assert "too low" in reported[0].refusal


def test_a_file_that_cannot_be_read_is_refused_as_the_share_and_not_the_image(
    tmp_path: Path,
) -> None:
    """Which kind it raises decides whether the well is asked about again."""
    missing = CrystalImage(
        "1070", 5947, 1, 1, "profileID_1", tmp_path / "not-there.jpg"
    )

    with pytest.raises(CalibrationImageUnreadable):
        OpenCVWellDetector().detect(missing)


def test_detection_ahead_leaves_out_what_something_else_already_decided() -> None:
    """The walk reaches wells before this does and detects them itself.

    Detecting one again costs a tenth of a second of a core the walk is
    competing for, and on the instrument that made the worst step of a walk
    at full speed 217 ms against 140 ms with no worker at all.
    """
    images = [_image(well) for well in (1, 2, 3)]
    found = WellBoundary(612.0, 512.0, 480.0, 480.0, 0.9)
    detector = _CountingDetector([found])
    decided = {_image(2).image_key}
    reported: list = []

    detect_boundaries(
        detector, images, reported.append, lambda: False,
        lambda image: image.image_key in decided,
    )

    assert [result.image.well_number for result in reported] == [1, 3]
    assert detector.asked == [_image(1).image_key, _image(3).image_key]
