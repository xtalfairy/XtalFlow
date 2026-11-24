import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import (
    QApplication,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
)

from xtalflow.ui.tables import filled_once


# One application for the module: a QApplication left to be collected as
# soon as it is made aborts the process.
_app = QApplication.instance() or QApplication([])


def _table(columns: int = 3) -> QTableWidget:
    table = QTableWidget(0, columns)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeToContents)
    return table


def test_no_column_is_refitted_while_the_table_is_being_filled() -> None:
    """A section on ResizeToContents measures every row at every cell.

    Every row the table already has, which is what makes a refresh
    quadratic: clearContents keeps the row count, so only the first fill of
    an empty table is quick. Refilling a six-column table of 640 rows took
    42 s against 0.05 s, and the Selected wells dock is filled whole again
    at every click that places a position.
    """
    table = _table()
    header = table.horizontalHeader()
    modes_while_filling = []

    with filled_once(table):
        table.setRowCount(2)
        for row in range(2):
            for column in range(3):
                table.setItem(row, column, QTableWidgetItem(f"{row}-{column}"))
                modes_while_filling.append(header.sectionResizeMode(column))

    assert modes_while_filling, "the table was not filled"
    assert set(modes_while_filling) == {QHeaderView.Interactive}


def test_every_column_is_put_back_the_way_the_design_asked() -> None:
    """Two of these tables stretch their first column and fit the rest."""
    table = _table()
    header = table.horizontalHeader()
    header.setSectionResizeMode(0, QHeaderView.Stretch)

    with filled_once(table):
        table.setRowCount(1)
        for column in range(3):
            table.setItem(0, column, QTableWidgetItem("x"))

    assert [header.sectionResizeMode(column) for column in range(3)] == [
        QHeaderView.Stretch,
        QHeaderView.ResizeToContents,
        QHeaderView.ResizeToContents,
    ]


def test_the_columns_end_up_fitted_to_what_was_put_in_them() -> None:
    """Fitting once is the point; not fitting at all is a different defect."""
    table = _table(2)
    table.setRowCount(1)
    table.setItem(0, 0, QTableWidgetItem("x"))
    narrow = table.columnWidth(0)

    with filled_once(table):
        table.setItem(0, 0, QTableWidgetItem("a much longer value than before"))

    assert table.columnWidth(0) > narrow


def test_a_fill_that_drops_a_column_does_not_fail_putting_it_back() -> None:
    table = _table()

    with filled_once(table):
        table.setColumnCount(2)

    assert table.columnCount() == 2
    assert table.horizontalHeader().sectionResizeMode(1) is not None


def test_the_columns_are_put_back_even_when_the_fill_fails() -> None:
    table = _table()
    header = table.horizontalHeader()

    try:
        with filled_once(table):
            raise ValueError("a row that could not be read")
    except ValueError:
        pass

    assert header.sectionResizeMode(0) == QHeaderView.ResizeToContents
    assert table.updatesEnabled()
