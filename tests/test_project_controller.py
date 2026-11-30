from pathlib import Path

import pytest

from dataclasses import replace

from xtalflow.application import project_controller
from xtalflow.application import (
    ProjectController,
    ProjectTargetSummary,
    ReviewPersistenceError,
    TargetValidationIssue,
)
from xtalflow.domain import (
    CrystalImage,
    ImageCalibration,
    ImageFilter,
    SWISSCI_MIDI_3_LENS,
    TargetPoint,
)
from xtalflow.infrastructure import RockMakerImageRepository, SQLiteReviewStore
from xtalflow.settings import DEFAULT_SETTINGS


FIXTURE_ROOT = DEFAULT_SETTINGS.rmserver_root


def test_target_validation_reports_calibration_and_boundary_problems() -> None:
    image = CrystalImage("1070", 1, 1, 1, "profileID_1", Path("image.jpg"))
    inside = TargetPoint("inside", image.image_key, 100, 100)
    # Just past the fitted outline: inside the well as closely as the outline
    # is known, so not a warning. 1.02 of the radius is the tolerance itself.
    at_the_edge = TargetPoint("edge", image.image_key, 151, 100)
    outside = TargetPoint("outside", image.image_key, 156, 100)
    automatic = ImageCalibration.automatic("image", 100, 100, 50, 0.9, 2.77)
    confirmed = replace(automatic, confirmed=True)

    missing = ProjectTargetSummary("set", image, 1, inside, None)
    unconfirmed = ProjectTargetSummary("set", image, 1, inside, automatic)
    edge_well = ProjectTargetSummary("set", image, 1, at_the_edge, confirmed)
    outside_well = ProjectTargetSummary("set", image, 1, outside, confirmed)

    assert missing.validation_issues == (
        TargetValidationIssue.CALIBRATION_MISSING,
    )
    assert unconfirmed.validation_issues == (
        TargetValidationIssue.CALIBRATION_UNCONFIRMED,
    )
    assert edge_well.validation_issues == ()
    assert outside_well.validation_issues == (TargetValidationIssue.OUTSIDE_WELL,)
    # Reported against the outline itself, not against the tolerance.
    assert confirmed.distance_beyond_mm(156, 100) == pytest.approx(0.166, abs=0.001)
    # A missing or unconfirmed boundary blocks; being outside only warns.
    assert missing.blocks_planning
    assert unconfirmed.blocks_planning
    assert not outside_well.blocks_planning


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_project_controller_switches_pinned_image_sets_and_restores_active(tmp_path: Path) -> None:
    database_path = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewStore(database_path)
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    project = workspace.create_project("FBDD")
    first = workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    second = workspace.add_latest_image_set("1100", SWISSCI_MIDI_3_LENS)

    assert workspace.review_controller.plate.batch_id == 6088
    workspace.activate_image_set(first.id)
    assert workspace.review_controller.plate.batch_id == 5947
    assert project.active_image_set_id == first.id
    store.close()

    restored_store = SQLiteReviewStore(database_path)
    restored = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), restored_store.workspace)
    restored.open_project(project.id)
    assert restored.review_controller.plate.plate_code == "1070"
    assert [item.plate_code for item in restored.active_project.active_image_sets] == [
        "1070",
        "1100",
    ]
    restored_store.close()


def test_project_controller_remembers_last_open_project(tmp_path: Path) -> None:
    database_path = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewStore(database_path)
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    workspace.create_project("First")
    last_project = workspace.create_project("Last opened")
    store.close()

    restored_store = SQLiteReviewStore(database_path)
    restored = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), restored_store.workspace)

    assert restored.last_open_project_id == last_project.id
    restored.open_project(restored.last_open_project_id)
    assert restored.active_project.name == "Last opened"
    restored_store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_project_navigation_crosses_plate_boundary_in_project_order(tmp_path: Path) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    workspace.create_project("Cross-plate")
    first = workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    workspace.add_latest_image_set("1100", SWISSCI_MIDI_3_LENS)
    workspace.activate_image_set(first.id)
    workspace.review_controller.move_to(len(workspace.review_controller.plate.images) - 1)

    assert workspace.move_across_image_sets(1, ImageFilter.ALL)
    assert workspace.review_controller.plate.plate_code == "1100"
    assert workspace.review_controller.image_index == 0
    assert workspace.move_across_image_sets(-1, ImageFilter.ALL)
    assert workspace.review_controller.plate.plate_code == "1070"
    assert workspace.review_controller.image_index == len(workspace.review_controller.plate.images) - 1
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_project_navigation_uses_target_filter_and_reports_totals(tmp_path: Path) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    workspace.create_project("Filtered")
    first = workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    workspace.add_latest_image_set("1100", SWISSCI_MIDI_3_LENS)
    target_image_key = workspace.review_controller.current_image.image_key
    workspace.review_controller.add_target(10, 10, 100, 100)
    workspace.review_controller.checkpoint_current()
    workspace.activate_image_set(first.id)

    assert workspace.move_across_image_sets(1, ImageFilter.WITH_TARGETS)
    assert workspace.review_controller.current_image.image_key == target_image_key
    statistics = workspace.project_review_statistics()
    assert statistics.total_images > 1
    assert statistics.reviewed_images >= 1
    assert statistics.target_images == 1
    assert statistics.target_points == 1
    assert statistics.unreviewed_images == statistics.total_images - statistics.reviewed_images
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_failed_cross_plate_activation_keeps_original_plate(tmp_path: Path) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    workspace.create_project("Failure")
    first = workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    second = workspace.add_latest_image_set("1100", SWISSCI_MIDI_3_LENS)
    workspace.activate_image_set(first.id)
    store._connection.execute(
        f"""
        CREATE TRIGGER reject_second_state BEFORE UPDATE ON image_set_review_state
        WHEN NEW.image_set_id = '{second.id}'
        BEGIN SELECT RAISE(ABORT, 'test failure'); END
        """
    )

    with pytest.raises(ReviewPersistenceError):
        workspace.move_across_image_sets(1, ImageFilter.ALL)

    assert workspace.active_project.active_image_set_id == first.id
    assert workspace.review_controller.plate.plate_code == "1070"
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_target_summary_preserves_selection_order_instead_of_well_order(
    tmp_path: Path,
) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    workspace.create_project("Selection order")
    workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    review = workspace.review_controller

    review.move_to(3)
    first_selected_key = review.current_image.image_key
    review.add_target(10, 10, 100, 100)
    review.move_to(0)
    second_selected_key = review.current_image.image_key
    review.add_target(20, 20, 100, 100)

    summaries = workspace.project_target_summaries()
    assert [summary.image.image_key for summary in summaries] == [
        first_selected_key,
        second_selected_key,
    ]
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_project_totals_reuse_image_listings_until_image_set_is_reopened(
    tmp_path: Path, monkeypatch
) -> None:
    """One reading of a plate serves every click until it is out of date.

    Opening an image set reads it off the share, because a batch still being
    imaged gains images while the window is open. But one reading walks
    every well folder - 97 folder reads and 98 further calls for a plate of
    192 images, each a packet and a wait over the share - so comparing two
    plates by switching between them must not pay for the whole of both at
    every switch.
    """
    class CountingRepository(RockMakerImageRepository):
        scans: list[tuple[str, int]] = []

        def load_plate_batch(self, plate_code, batch_id, profile="profileID_1"):
            self.scans.append((plate_code, batch_id))
            return super().load_plate_batch(plate_code, batch_id, profile)

    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    repository = CountingRepository(FIXTURE_ROOT)
    workspace = ProjectController(repository, store.workspace)
    workspace.create_project("FBDD")
    first = workspace.add_pinned_image_set("1070", 5947, "profileID_1", SWISSCI_MIDI_3_LENS)
    second = workspace.add_pinned_image_set(
        "1100", 6088, "profileID_1", SWISSCI_MIDI_3_LENS
    )
    repository.scans.clear()

    for _ in range(3):
        workspace.project_review_statistics()
        workspace.project_target_summaries()
    assert repository.scans == []

    # Opening one is where the share used to be read again, every time. The
    # reading from adding the plate is seconds old and stands.
    workspace.activate_image_set(first.id)
    workspace.activate_image_set(second.id)
    workspace.activate_image_set(first.id)
    assert repository.scans == [], "a reading seconds old is the plate as it is"

    # Old enough to have missed an imaging run, and opening it reads again.
    # What this gives up is narrow: a new imaging run writes a new batch, and
    # a new batch is a plate this has never read, so adding or opening the
    # plate takes it at once. Only images appearing in the batch already open
    # wait, and only for as long as this.
    monkeypatch.setattr(project_controller, "PLATE_LISTING_IS_FRESH_SECONDS", 0.0)
    repository.scans.clear()
    workspace.activate_image_set(second.id)
    assert repository.scans == [("1100", 6088)]
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_image_filter_survives_image_set_and_workspace_switches(tmp_path: Path) -> None:
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    project = workspace.create_project("Filtered review")
    first = workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    workspace.add_latest_image_set("1100", SWISSCI_MIDI_3_LENS)
    workspace.review_controller.change_image_filter(ImageFilter.UNREVIEWED)

    workspace.activate_image_set(first.id)
    assert workspace.review_controller.image_filter is ImageFilter.UNREVIEWED

    workspace.create_project("Other")
    workspace.open_project(project.id)
    assert workspace.review_controller.image_filter is ImageFilter.UNREVIEWED
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_wells_are_summarised_once_each_with_their_worst_problem(
    tmp_path: Path,
) -> None:
    """The dock lists wells, not positions: three positions are one row."""
    from xtalflow.application import TargetValidationIssue

    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    workspace = ProjectController(RockMakerImageRepository(FIXTURE_ROOT), store.workspace)
    workspace.create_project("Wells")
    workspace.add_latest_image_set("1070", SWISSCI_MIDI_3_LENS)
    review = workspace.review_controller

    review.move_to(3)
    for offset in range(3):
        review.add_target(10 + offset, 10 + offset, 100, 100)
    review.move_to(0)
    review.add_target(20, 20, 100, 100)

    wells = workspace.project_well_summaries()
    targets = workspace.project_target_summaries()

    assert len(targets) == 4
    assert len(wells) == 2
    assert [len(well.targets) for well in wells] == [3, 1]
    for well in wells:
        same = [
            item for item in targets
            if (item.image_set_id, item.image.image_key)
            == (well.image_set_id, well.image.image_key)
        ]
        # A well's problems are its positions' problems, together.
        assert set(well.issues) == {
            issue for item in same for issue in item.validation_issues
        }
        assert well.outside_count == sum(
            1 for item in same
            if TargetValidationIssue.OUTSIDE_WELL in item.validation_issues
        )
        assert well.is_ready == (not well.issues)
    # Wells come in the order their first position was placed, not well order.
    assert [well.selected_at for well in wells] == sorted(
        well.selected_at for well in wells
    )
    # The worst problem is the one to show.
    missing = TargetValidationIssue.CALIBRATION_MISSING
    assert all(
        well.worst_issue is missing or well.worst_issue is None
        or well.worst_issue in well.issues
        for well in wells
    )
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_a_plate_with_nothing_selected_in_it_is_not_read_at_all(
    tmp_path: Path,
) -> None:
    """The dock asked every plate of the workspace for its images.

    A workspace holds thirty or more plates and an experiment works on a
    few. Reading one plate is 97 folder reads and 98 further calls over the
    share, and the dock is filled again at every click, so the plates with
    nothing selected in them were most of the wait. Whether an image set
    holds anything is a count in the database.
    """
    class CountingRepository(RockMakerImageRepository):
        scans: list[tuple[str, int]] = []

        def load_plate_batch(self, plate_code, batch_id, profile="profileID_1"):
            self.scans.append((plate_code, batch_id))
            return super().load_plate_batch(plate_code, batch_id, profile)

    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    repository = CountingRepository(FIXTURE_ROOT)
    workspace = ProjectController(repository, store.workspace)
    workspace.create_project("FBDD")
    chosen = workspace.add_pinned_image_set(
        "1070", 5947, "profileID_1", SWISSCI_MIDI_3_LENS
    )
    workspace.add_pinned_image_set("1100", 6088, "profileID_1", SWISSCI_MIDI_3_LENS)
    workspace.activate_image_set(chosen.id)
    review = workspace.review_controller
    review.add_target(20, 20, 100, 100)
    review.checkpoint_current()

    # A fresh controller, so nothing is cached and every read shows.
    reopened = ProjectController(repository, store.workspace)
    reopened.open_project(workspace.active_project.id)
    repository.scans.clear()
    summaries = reopened.project_target_summaries()

    assert [summary.image.plate_code for summary in summaries] == ["1070"]
    assert ("1100", 6088) not in repository.scans, "it has nothing selected in it"
    store.close()


@pytest.mark.requires_rmserver_fixture
@pytest.mark.skipif(not FIXTURE_ROOT.is_dir(), reason="local RMServer fixture is not available")
def test_counting_a_project_reads_each_plate_once_however_often_it_is_asked(
    tmp_path: Path,
) -> None:
    """One click asked for the same plates' reviews over and over.

    Counting the project's wells asks every plate for its review, and so
    does counting its positions, and the window asks both of those more
    than once for one click. On the operating account's project - eighteen
    plates of 288 images - one click read a hundred and eight plates' worth
    of review out of the database, and every reading of them was the same
    as the one before it.

    The plate that is open is not in here: its review is the session the
    window is working in. What is written is written through that session,
    so a write is what lets the rest go - which the second half of this
    checks, because a count that never changes again is worse than a slow
    one.
    """
    store = SQLiteReviewStore(tmp_path / "reviews.sqlite3")
    repository = RockMakerImageRepository(FIXTURE_ROOT)
    workspace = ProjectController(repository, store.workspace)
    workspace.create_project("FBDD")
    first = workspace.add_pinned_image_set(
        "1070", 5947, "profileID_1", SWISSCI_MIDI_3_LENS
    )
    second = workspace.add_pinned_image_set(
        "1100", 6088, "profileID_1", SWISSCI_MIDI_3_LENS
    )
    for image_set in (first, second):
        workspace.activate_image_set(image_set.id)
        workspace.review_controller.add_target(20, 20, 100, 100)
        workspace.review_controller.checkpoint_current()
    workspace.activate_image_set(first.id)

    reads: list[str] = []
    real = workspace._load_review_material

    def counting(image_set, plate):
        reads.append(image_set.id)
        return real(image_set, plate)

    workspace._load_review_material = counting

    # What one click on a plate asks for, in the order the window asks it.
    for _ in range(2):
        workspace.project_target_summaries()
        workspace.project_well_summaries()
        workspace.image_set_review_statistics()

    assert reads == [second.id], reads
    assert first.id not in reads, "the open plate's review is the live session"

    # Written down, so the counts must come from the database again.
    workspace.review_controller.add_target(40, 40, 100, 100)
    workspace._checkpoint_active_review()
    reads.clear()
    workspace.image_set_review_statistics()

    assert reads == [second.id], "a write lets the counted plates go"
    store.close()
