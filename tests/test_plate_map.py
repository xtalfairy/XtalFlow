from dataclasses import replace

import pytest
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QMouseEvent, qGray
from PyQt5.QtWidgets import QApplication

from xtalflow.domain.plate_format import SWISSCI_MIDI_3_LENS, SWISSCI_MRC_2_WELL
from xtalflow.ui.plate_map import (
    CELL, CELL_MIN, DOT, GAP, LEGEND, MARGIN_LEFT, MARGIN_TOP, DropMark,
    PlateMap, PlateMapPanel, WellCell,
)

# The corner the chosen dot is drawn in, left out when comparing two cells.
DOT_FREE = DOT + 4


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _cell(well: int, **changes) -> WellCell:
    base = WellCell(well, f"{chr(ord('A') + (well - 1) // 12)}{(well - 1) % 12 + 1:02d}")
    return replace(base, **changes) if changes else base


def test_the_grid_comes_from_the_plate_format_not_a_constant(app) -> None:
    """MRC plates are not 8x12 with three drops, and hardcoding said they were."""
    plate_map = PlateMap()

    plate_map.show_plate(SWISSCI_MIDI_3_LENS, ())
    assert (plate_map.rows, plate_map.columns) == (8, 12)
    midi = plate_map.sizeHint()

    plate_map.show_plate(SWISSCI_MRC_2_WELL, ())
    assert (plate_map.rows, plate_map.columns) == (
        SWISSCI_MRC_2_WELL.rows,
        SWISSCI_MRC_2_WELL.columns,
    )
    assert plate_map.sizeHint().width() > 0
    assert midi.width() == MARGIN_LEFT + 12 * (CELL + GAP)


def test_clicking_a_well_asks_to_go_to_that_well_s_image(app) -> None:
    plate_map = PlateMap()
    plate_map.show_plate(
        SWISSCI_MIDI_3_LENS,
        (_cell(1, image_index=7), _cell(14, image_index=41)),
    )
    went: list[int] = []
    plate_map.well_clicked.connect(went.append)

    def click(row: int, column: int) -> None:
        point = QPoint(
            MARGIN_LEFT + column * (CELL + GAP) + CELL // 2,
            MARGIN_TOP + row * (CELL + GAP) + CELL // 2,
        )
        plate_map.mousePressEvent(
            QMouseEvent(QEvent.MouseButtonPress, point, Qt.LeftButton,
                        Qt.LeftButton, Qt.NoModifier)
        )

    click(0, 0)   # well 1
    click(1, 1)   # well 14
    click(3, 3)   # a well with no cell at all
    assert went == [7, 41]


def test_a_tooltip_says_the_class_and_the_rank_and_never_a_percentage(app) -> None:
    """The model's accuracy has never been measured; a percentage would be a claim."""
    scored = _cell(3, label="crystal", rank=2, detail="a  clear · reviewed\nb  crystal")
    unscored = _cell(4)

    assert PlateMap.tooltip_for(scored) == (
        "A03 · crystal rank 2\na  clear · reviewed\nb  crystal"
    )
    assert "%" not in PlateMap.tooltip_for(scored)
    assert PlateMap.tooltip_for(unscored) == "A04 · not scored"


def _rendered(plate_map: PlateMap):
    from PyQt5.QtGui import QPixmap

    plate_map.resize(plate_map.sizeHint())
    pixmap = QPixmap(plate_map.size())
    plate_map.render(pixmap)
    return pixmap.toImage()


def _cell_corner_has(image, plate_map: PlateMap, well: int, colour: str) -> bool:
    """Whether the chosen dot is in that well's bottom-right corner."""
    from xtalflow.ui.plate_map import DOT
    from PyQt5.QtGui import QColor

    row, column = (well - 1) // plate_map.columns, (well - 1) % plate_map.columns
    x, y = plate_map._cell_rect(row, column)
    wanted = QColor(colour).rgb()
    return any(
        image.pixel(x + CELL - 3 - offset, y + CELL - 3 - other) == wanted
        for offset in range(1, DOT)
        for other in range(1, DOT)
    )


def _drops(*labels_and_counts) -> tuple[DropMark, ...]:
    """Drop marks placed where the 3 lens format puts its subwells.

    a top left, c bottom left, d bottom right, which is where they are in
    the well - the window builds them this way from the plate format, so a
    fixture that leaves them at (0, 0) draws three marks on one spot.
    """
    return tuple(
        DropMark(
            label, count, lens.subwell_row, lens.subwell_column,
        )
        for (label, count), lens in zip(
            labels_and_counts, SWISSCI_MIDI_3_LENS.lenses
        )
    )


def test_a_picked_drop_keeps_its_shape_and_is_not_marked_by_colour_alone(app) -> None:
    """The count used to be drawn in place of the class, which hid it.

    Marking a well is the ordinary thing to do, and doing it removed the one
    thing the map is for: whether the model ever saw a crystal there. The
    shape stays and the mark changes colour instead - and because colour
    alone does not survive a beamline monitor or a reader who cannot
    separate blue from grey, a picked mark is underlined as well. Three
    marks to a cell leave no width for a ring, so the ink goes below.
    """
    from PyQt5.QtGui import QImage

    plate_map = PlateMap()
    crystal = _drops(("crystal", 0), ("no crystal", 0), ("empty", 0))
    picked = _drops(("crystal", 2), ("no crystal", 0), ("empty", 0))
    plate_map.show_plate(
        SWISSCI_MIDI_3_LENS,
        (
            _cell(1, label="crystal", drops=crystal, image_index=0),
            _cell(2, label="crystal", positions=2, drops=picked, image_index=3),
        ),
    )
    image = _rendered(plate_map).convertToFormat(QImage.Format_Grayscale8)

    def band(cell_offset: int) -> list[int]:
        """The strip under the first drop's mark, where the underline goes.

        The first drop of a 3 lens well is the top left quarter of the cell,
        so the strip is under that quarter rather than under a cell-wide row
        of marks: the subwells are drawn where they sit in the well.
        """
        left_edge = MARGIN_LEFT + cell_offset * (CELL + GAP)
        return [
            image.pixel(left_edge + across, MARGIN_TOP + down)
            for across in range(1, CELL // 2)
            for down in range(16, 19)
        ]

    # Under the mark, the picked drop has ink the unpicked one does not.
    # Not "the whole cell is darker": the blue of a picked mark turns to a
    # mid grey lighter than the near-black of an unpicked one, so counting
    # ink across the cell says the opposite of what the eye sees. The
    # underline is the part that is there in one and absent in the other.
    assert sum(band(1)) < sum(band(0)), (
        "the underline is missing, so picked differs only in hue"
    )

    # And the shape is still a crystal in both: picking one did not replace
    # what the model said with a count.
    assert plate_map._cells[2].drops[0].label == "crystal"
    assert "2 positions" in PlateMap.tooltip_for(plate_map._cells[2])
    assert "position" not in PlateMap.tooltip_for(plate_map._cells[1])


def test_every_subwell_of_a_well_gets_a_mark_of_its_own(app) -> None:
    """One mark stood for the best drop, so one crystal and three looked alike.

    Which drop it was lived only in the tooltip, and the tooltip is read
    while the map is looked at.
    """
    from PyQt5.QtGui import QImage

    plate_map = PlateMap()
    one = _drops(("crystal", 0), ("no crystal", 0), ("no crystal", 0))
    plate_map.show_plate(
        SWISSCI_MIDI_3_LENS,
        (
            _cell(1, label="crystal", drops=one, image_index=0),
            _cell(
                2,
                label="crystal",
                drops=_drops(("crystal", 0), ("crystal", 0), ("crystal", 0)),
                image_index=3,
            ),
        ),
    )
    image = _rendered(plate_map).convertToFormat(QImage.Format_Grayscale8)

    cells = [
        [
            image.pixel(MARGIN_LEFT + offset * (CELL + GAP) + across, MARGIN_TOP + down)
            for across in range(CELL)
            for down in range(CELL)
        ]
        for offset in (0, 1)
    ]
    assert cells[0] != cells[1], (
        "a crystal in one drop and a crystal in all three are drawn the same"
    )


def test_a_cell_can_be_read_without_colour(app) -> None:
    """Filled diamond, open ring and dot differ in ink, not only in hue."""
    from xtalflow.ui.plate_map import (
        NO_CRYSTAL_GLYPH,
        CRYSTAL_GLYPH,
        EMPTY_GLYPH,
        GLYPHS,
        UNSCORED_GLYPH,
    )

    glyphs = {CRYSTAL_GLYPH, NO_CRYSTAL_GLYPH, EMPTY_GLYPH, UNSCORED_GLYPH}
    assert len(glyphs) == 4, "every state needs a shape of its own"
    # And each one is named in the legend, so the shape is never alone either.
    from xtalflow.ui.plate_map import LEGEND

    for word in ("crystal", "no crystal", "empty", "not scored", "reviewed"):
        assert word in LEGEND
    assert set(GLYPHS) == {"crystal", "no crystal", "empty"}


def _controller_with(wells: int = 3, drops: int = 3):
    from pathlib import Path

    from xtalflow.application import ReviewController
    from xtalflow.domain import (
        CrystalImage,
        PlateImages,
        ReviewPreferences,
        ReviewProgress,
        ReviewSession,
    )

    images = tuple(
        CrystalImage("2070", 14122, well, drop, "profileID_1", Path(f"{well}-{drop}.jpg"))
        for well in range(1, wells + 1)
        for drop in range(1, drops + 1)
    )
    plate = PlateImages("2070", 14122, "profileID_1", images)
    progress = ReviewProgress.create(
        plate.plate_code, plate.batch_id, plate.profile, images[0].image_key
    )
    controller = ReviewController(
        plate, progress, ReviewPreferences(1), ReviewSession()
    )
    controller.plate_format = SWISSCI_MIDI_3_LENS
    return controller


def _scored(image_key: str, crystal: float):
    from xtalflow.domain.crystal_score import CrystalScore

    rest = (1.0 - crystal) / 2
    return CrystalScore(image_key, ("crystal", "drop", "empty"), (crystal, rest, rest), "m")


def test_a_well_shows_its_best_drop_and_the_click_goes_to_that_drop(app) -> None:
    """A cell that showed the best drop but jumped to drop a would be a lie."""
    from xtalflow.ui.plate_map import plate_map_cells

    controller = _controller_with(wells=2)
    images = controller.plate.images
    scores = {
        images[0].image_key: _scored(images[0].image_key, 0.1),
        images[1].image_key: _scored(images[1].image_key, 0.9),  # well 1, drop 2
        images[2].image_key: _scored(images[2].image_key, 0.4),
    }
    ranks = {images[1].image_key: 1, images[2].image_key: 2, images[0].image_key: 3}

    cells = {cell.well_number: cell for cell in plate_map_cells(controller, scores, ranks)}

    assert cells[1].label == "crystal"
    assert cells[1].rank == 1
    assert cells[1].image_index == 1, "the click must land on the drop the cell shows"
    assert cells[1].address == "A01"
    # Every drop is itemised, by the lens letter the rest of the app uses -
    # which for a MIDI 3-lens plate is a, c, d, not a, b, c.
    assert [line[0] for line in cells[1].detail.splitlines()] == ["a", "c", "d"]
    assert cells[1].detail.splitlines()[1] == "c  crystal"


def test_a_well_nobody_has_scored_yet_still_has_a_cell_to_click(app) -> None:
    from xtalflow.ui.plate_map import plate_map_cells

    controller = _controller_with(wells=2)

    cells = {cell.well_number: cell for cell in plate_map_cells(controller, {}, {})}

    assert len(cells) == 2
    assert cells[2].label == ""
    assert cells[2].rank is None
    assert cells[2].image_index is not None
    assert "not scored" in cells[2].detail


def test_positions_are_counted_across_the_well_s_drops(app) -> None:
    from xtalflow.ui.plate_map import plate_map_cells

    controller = _controller_with(wells=2)
    images = controller.plate.images
    controller.session.add_target(images[0], 10, 10, 100, 100)
    controller.session.add_target(images[0], 20, 20, 100, 100)
    controller.session.add_target(images[2], 30, 30, 100, 100)

    cells = {cell.well_number: cell for cell in plate_map_cells(controller, {}, {})}

    assert cells[1].positions == 3, "a well's count is all of its drops"
    assert cells[2].positions == 0


def test_a_well_counts_as_reviewed_only_when_every_drop_is(app) -> None:
    from xtalflow.ui.plate_map import plate_map_cells

    controller = _controller_with(wells=1)
    images = controller.plate.images
    controller.session.mark_reviewed(images[0])
    controller.session.mark_reviewed(images[1])

    (cell,) = plate_map_cells(controller, {}, {})
    assert not cell.reviewed

    controller.session.mark_reviewed(images[2])
    (cell,) = plate_map_cells(controller, {}, {})
    assert cell.reviewed


def test_each_subwell_is_drawn_where_the_maker_says_it_sits(app) -> None:
    """The places come off the makers' drawings, read on 2026-11-30.

    3 lens: Swissci's own well diagram, in Molecular Dimensions' "Swissci
    96 Well 3 Drop Plates" brochure, draws a well as four quarters with
    columns 1, 2 across and rows A, B down - lens top left, reservoir top
    right, lens bottom left, lens bottom right.

    2 well: the MRC-LMB plate drawing, from the laboratory that designed
    the plate with Swissci, draws the reservoir on the left of each well
    with the two drops one above the other on the right.

    Pinned here because the marks are drawn from these numbers, and a map
    that puts a subwell in the wrong corner is worse than one that puts
    them in a row: it is wrong rather than merely unhelpful.
    """
    places = {
        lens.suffix: (lens.subwell_row, lens.subwell_column)
        for lens in SWISSCI_MIDI_3_LENS.lenses
    }
    assert places == {"a": (0, 0), "c": (1, 0), "d": (1, 1)}
    assert (SWISSCI_MIDI_3_LENS.subwell_rows, SWISSCI_MIDI_3_LENS.subwell_columns) == (
        2, 2,
    )
    # The quarter with no lens in it is the reservoir, top right.
    assert (0, 1) not in places.values()

    two_well = {
        lens.suffix: (lens.subwell_row, lens.subwell_column)
        for lens in SWISSCI_MRC_2_WELL.lenses
    }
    assert two_well == {"a": (0, 1), "b": (1, 1)}
    # One above the other, with the reservoir beside them.
    assert len({column for _, column in two_well.values()}) == 1


def test_a_well_is_drawn_as_four_quarters_with_the_reservoir_left_empty(app) -> None:
    """Looked at, not reasoned about: where the ink actually lands.

    The placement this checks is the whole point of the cell - a mark under
    the eye in the quarter its subwell occupies in the well. Pinning the
    numbers the format carries does not check it: with every mark collapsed
    onto the cell's centre, or back in a row across it, the format's numbers
    are unchanged and the map is wrong in every cell.

    So count the ink. A Midi-3 well is lens, reservoir, lens, lens, and the
    reservoir is not photographed and not drawn: three quarters carry a mark
    and the top right carries nothing.
    """
    from PyQt5.QtGui import QImage

    plate_map = PlateMap()
    plate_map.show_plate(
        SWISSCI_MIDI_3_LENS,
        (_cell(1, label="crystal", drops=_drops(
            ("crystal", 0), ("crystal", 0), ("crystal", 0)
        )),),
    )
    image = _rendered(plate_map).convertToFormat(QImage.Format_Grayscale8)
    origin_x, origin_y = plate_map._cell_rect(0, 0)
    half = CELL // 2

    def ink(row: int, column: int) -> int:
        """Pixels darker than the cell's background in one quarter of it."""
        return sum(
            1
            for y in range(origin_y + row * half, origin_y + (row + 1) * half)
            for x in range(origin_x + column * half, origin_x + (column + 1) * half)
            if qGray(image.pixel(x, y)) < 200
        )

    drawn = {(row, column): ink(row, column) for row in (0, 1) for column in (0, 1)}

    assert drawn[(0, 1)] == 0, f"the top right quarter is the reservoir: {drawn}"
    for place in ((0, 0), (1, 0), (1, 1)):
        assert drawn[place] > 10, f"a lens is drawn at {place}: {drawn}"


def test_a_well_missing_a_drop_keeps_its_other_subwells_where_they_belong(app) -> None:
    """A batch still being photographed has wells with images missing.

    Asked of this cell's own marks, the grid shrinks to fit them: a well
    without its d image drew a and c down the middle of the cell, in the
    column where d sits in every neighbouring cell - the same subwell in two
    places on one map. The grid is the plate's, not the cell's.
    """
    from PyQt5.QtGui import QImage

    plate_map = PlateMap()
    whole = _drops(("crystal", 0), ("crystal", 0), ("crystal", 0))
    plate_map.show_plate(
        SWISSCI_MIDI_3_LENS,
        (
            _cell(1, label="crystal", drops=whole),
            _cell(2, label="crystal", drops=whole[:2]),
        ),
    )
    image = _rendered(plate_map).convertToFormat(QImage.Format_Grayscale8)

    def column_of_ink(well: int, row: int) -> set[int]:
        origin_x, origin_y = plate_map._cell_rect(0, well - 1)
        half = CELL // 2
        return {
            (x - origin_x) // half
            for y in range(origin_y + row * half, origin_y + (row + 1) * half)
            for x in range(origin_x, origin_x + CELL)
            if qGray(image.pixel(x, y)) < 200
        }

    assert column_of_ink(1, 0) == {0}, "a is in the left half of a whole well"
    assert column_of_ink(2, 0) == {0}, "and in the left half of a well missing d"
    assert column_of_ink(1, 1) == {0, 1}, "c and d fill the bottom of a whole well"
    assert column_of_ink(2, 1) == {0}, "c alone stays where c belongs"


def test_the_whole_plate_is_drawn_in_whatever_room_the_dock_gives_it(app) -> None:
    """On the instrument, rows G and H were simply not there.

    Both docks open on a 1920x1080 screen leaves the map's panel 400 px
    tall; at 34 px cells with the legend under it the map wanted 462. The
    widget was Fixed, so it was drawn at the size it asked for and the rest
    was cut off - no scrollbar, no mark, nothing to say that a quarter of
    the plate was missing. Smaller cells are a thing you can see.
    """
    plate_map = PlateMap()
    plate_map.show_plate(SWISSCI_MIDI_3_LENS, (_cell(1, label="crystal"),))
    wanted = plate_map.sizeHint()

    # The room the instrument's panel actually had for the map.
    plate_map.resize(wanted.width(), 252)
    bottom_row = plate_map._cell_rect(plate_map.rows - 1, 0)[1]

    assert plate_map._cell < CELL, "it shrank to fit"
    assert plate_map._cell >= CELL_MIN, "and not past being readable"
    assert bottom_row + plate_map._cell <= 252, "the last row is inside the widget"

    # Given what it asks for, it draws at the size it asked for.
    plate_map.resize(wanted)

    assert plate_map._cell == CELL
    assert plate_map.minimumSizeHint().height() < wanted.height()


def test_the_legend_is_one_paragraph(app) -> None:
    """Every line of it is a line the plate does not get.

    The panel is 400 px tall on the instrument with both docks open. A
    four-line legend took ninety of them, which is two rows of wells.
    """
    plate_map = PlateMapPanel()
    plate_map.legend_label.resize(526, 100)

    assert "\n" not in LEGEND, "one paragraph, wrapped by the label"
    assert "where that subwell sits in the well" in LEGEND, (
        "the placement still has to be said; it is said in the first line"
    )


def test_the_panel_asks_for_room_for_the_whole_plate_at_its_smallest(app) -> None:
    """What stops the dock beside it taking the room is this number.

    A dock is given its widget's minimum before anything else gets a share,
    so the panel has to ask for eight rows at the smallest readable cell.
    Putting the panel in a scroll area took that number away - a scroll area
    can always scroll, so its minimum is tiny - and the map was left 130 px
    on the instrument: the column header and the top half of row A.
    """
    panel = PlateMapPanel()
    panel.show_plate("Plate map", SWISSCI_MIDI_3_LENS, (_cell(1, label="crystal"),))
    rows = SWISSCI_MIDI_3_LENS.rows
    whole_plate = MARGIN_TOP + rows * (CELL_MIN + GAP)

    assert panel.map.minimumSizeHint().height() == whole_plate
    assert panel.minimumSizeHint().height() > whole_plate, "the legend as well"

    # And that minimum has to be enough, which is the part that was wrong:
    # given exactly it, by a dock area with another dock to feed, the whole
    # plate still has to be there. The legend wraps to three lines at this
    # width and the panel was asking for one.
    panel.resize(526, panel.minimumSizeHint().height())
    panel.show()
    panel.layout().activate()
    drawn = (panel.map.height() - MARGIN_TOP) // (panel.map._cell + GAP)

    assert drawn >= rows, (
        f"only {drawn} of {rows} rows fit at the panel's own minimum height"
    )
