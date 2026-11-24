"""Filling a table without paying for its columns at every single cell."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from PyQt5.QtWidgets import QHeaderView, QTableWidget


@contextmanager
def filled_once(table: QTableWidget) -> Iterator[None]:
    """Fill a table, and fit its columns to what is in it once at the end.

    A header section left on ResizeToContents is asked for its width again
    at every cell put into its column, and it answers by measuring every row
    the table already has. Filling is then quadratic - but only once there
    are rows to measure, and that is the state a refresh is always in:
    ``clearContents`` empties the cells and keeps the row count. So the
    first fill of an empty table is quick and every one after it is not,
    which is exactly how this hid. The Selected wells dock is filled whole
    again at every click that places a position.

    A six-column table refilled with the rows it already holds, measured on
    this Mac at Qt 5.15.14 and PyQt 5.15.11:

        320 rows   0.063 s first, then 10.3-10.8 s   ->  0.025 s
        640 rows   0.116 s first, then 42.0-42.8 s   ->  0.051 s

    and the dock itself at 320 rows, 7.7 s a refresh against 0.05 s. It is
    not the instrument's Qt: the instrument has the same versions, where the
    dock took 26.5 s at 640 rows and 54.0 s at 918 against 0.13 s and
    0.19 s. It was first seen there only because that is where a real
    experiment has hundreds of wells in the dock.

    Every section is Interactive for as long as the block runs and is put
    back as it was on the way out, so the columns end up exactly as wide as
    the design asks: the width is worked out once rather than once per cell.
    The table is rebuilt whole on every refresh, so there is nothing to lose
    between two of them.
    """
    header = table.horizontalHeader()
    columns = table.columnCount()
    modes = [header.sectionResizeMode(column) for column in range(columns)]
    table.setUpdatesEnabled(False)
    for column in range(columns):
        header.setSectionResizeMode(column, QHeaderView.Interactive)
    try:
        yield
    finally:
        # Only as far as the columns that are still there: a fill is allowed
        # to change how many there are, and a mode for a column that has
        # gone cannot be put back.
        for column, mode in enumerate(modes[: table.columnCount()]):
            header.setSectionResizeMode(column, mode)
        table.setUpdatesEnabled(True)
