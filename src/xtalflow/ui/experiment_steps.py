"""Step bodies of an experiment that are not the image review itself."""

from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from xtalflow.text import counted
from xtalflow.ui import theme
from xtalflow.ui.tables import filled_once
from xtalflow.ui.forms import form_layout


# Wide enough for the longest field and message, so the centred form never resizes.
SETUP_WIDTH = 620

# One crystal per row. "State" last because it is what the eye goes to, and a
# person reading down the column should not have to cross the detail first.
HARVEST_COLUMNS = (
    # First, because it is what groups the rows: a plate whose late harvest
    # went separately has its crystals under two IDs, and which shipment a
    # crystal is in decides where its harvest is recorded. Hidden while
    # there is only one of them - see show_harvest.
    "Experiment ID",
    "Plate", "Well", "Condition", "Harvest time", "Puck", "Position",
    "From", "State",
)


def _section_title(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("PrimaryHeading")
    return label


class SetupStep(QWidget):
    """What the experiment is: its protein, name, type, and workspace."""

    def __init__(self, editor, plan_type_label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.editor = editor
        self.type_label = QLabel(plan_type_label)
        self.workspace_label = QLabel()
        # The ID the protein name produces, or why it cannot produce one, under the field.
        self.experiment_id_label = QLabel()
        self.experiment_id_label.setObjectName("Muted")
        self.experiment_id_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.protein_error_label = QLabel()
        self.protein_error_label.setStyleSheet(theme.status_style("attention"))
        # Its line is always there, so a problem never pushes the fields below it down.
        self.protein_error_label.setFixedHeight(
            self.protein_error_label.sizeHint().height()
        )
        editor.protein_input.setMaximumWidth(280)
        editor.name_input.setMaximumWidth(420)
        protein_row = QHBoxLayout()
        protein_row.addWidget(editor.protein_input)
        protein_row.addStretch()
        # One line under the field holds either message, so nothing else moves.
        note_row = QHBoxLayout()
        note_row.setSpacing(theme.SPACING_M)
        note_row.addWidget(self.experiment_id_label)
        note_row.addWidget(self.protein_error_label)
        note_row.addStretch()
        protein_field = QVBoxLayout()
        protein_field.setSpacing(2)
        protein_field.addLayout(protein_row)
        protein_field.addLayout(note_row)
        form = form_layout()
        form.setLabelAlignment(Qt.AlignLeft)
        form.setVerticalSpacing(theme.SPACING_L)
        form.setHorizontalSpacing(theme.SPACING_XL)
        form.addRow("Protein", protein_field)
        form.addRow("Name", editor.name_input)
        for label, field in editor.setup_fields():
            form.addRow(label, field)
        form.addRow("Type", self.type_label)
        form.addRow("Workspace", self.workspace_label)
        # A box of its own width, centred: messages inside it move nothing.
        box = QWidget()
        box.setFixedWidth(SETUP_WIDTH)
        box.setLayout(form)
        layout = QVBoxLayout()
        layout.setContentsMargins(0, theme.SPACING_L, 0, 0)
        layout.addWidget(box, 0, Qt.AlignHCenter)
        layout.addStretch()
        self.setLayout(layout)
        editor.protein_input.textChanged.connect(self.refresh)
        self.refresh()

    def focus_first_field(self) -> None:
        """Put the cursor where the first thing to write goes, if it is still blank."""
        for field in (self.editor.protein_input, self.editor.name_input):
            if not field.text().strip():
                field.setFocus(Qt.OtherFocusReason)
                return

    def refresh(self) -> None:
        editor = self.editor
        protein = editor.protein_input.text().strip()
        if editor.assigned_experiment_id:
            self.experiment_id_label.setText(f"ID {editor.assigned_experiment_id} · fixed")
            error = ""
        elif editor.current_experiment_id:
            self.experiment_id_label.setText(f"ID when finalized: {editor.current_experiment_id}")
            error = ""
        else:
            self.experiment_id_label.setText("")
            # An empty name is not a mistake yet; the footer asks for it.
            message = editor.experiment_id_label.text()
            prefix = "Experiment ID: "
            error = message[len(prefix):] if protein and message.startswith(prefix) else ""
        self.protein_error_label.setText(error[:1].upper() + error[1:])


INSTRUMENT_COLUMNS = ("Instrument", "File", "Rows", "Destination")


class WorksheetsStep(QWidget):
    """Instrument files for the finalized revision, then optional MxLive records."""

    def __init__(self, editor, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.instrument_table = QTableWidget(0, len(INSTRUMENT_COLUMNS))
        self.instrument_table.setHorizontalHeaderLabels(INSTRUMENT_COLUMNS)
        self.instrument_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.instrument_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.instrument_table.verticalHeader().setVisible(False)
        self.instrument_table.setShowGrid(False)
        header = self.instrument_table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        self.atomic_hint = QLabel(
            "Saved together: if any folder cannot be written, nothing is saved."
        )
        self.atomic_hint.setObjectName("Muted")
        self.result_label = QLabel()
        self.result_label.setWordWrap(True)
        self.result_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result_label.hide()
        # Condition tests: when to dispense and harvest, as a checklist to follow.
        self.schedule_label = QLabel()
        self.schedule_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.schedule_label.hide()
        self.retry_button = QPushButton("Try again")
        self.choose_location_button = QPushButton("Save to another folder…")
        self.copy_paths_button = QPushButton("Copy paths")
        self._copy_text = ""
        result_row = QHBoxLayout()
        result_row.setSpacing(theme.SPACING_M)
        result_row.addWidget(self.result_label, 1)
        for button in (self.retry_button, self.choose_location_button, self.copy_paths_button):
            button.hide()
            result_row.addWidget(button)
        self.copy_paths_button.clicked.connect(
            lambda: QApplication.clipboard().setText(self._copy_text)
        )

        # MxLive is a separate delivery with its own state; it never implies the files ran.
        self.mxlive_status_label = editor.webdb_status_label
        self.mxlive_table = editor.webdb_table
        self.mxlive_table.hide()
        self.upload_button = editor.webdb_upload_button
        self.mxlive_toggle = QPushButton("Show records")
        self.mxlive_toggle.setCheckable(True)
        self.mxlive_toggle.toggled.connect(self._toggle_mxlive)
        mxlive_header = QHBoxLayout()
        mxlive_header.setSpacing(theme.SPACING_M)
        mxlive_header.addWidget(_section_title("MxLive records"))
        mxlive_header.addWidget(self.mxlive_status_label, 1)
        mxlive_header.addWidget(self.mxlive_toggle)
        mxlive_header.addWidget(self.upload_button)

        # What the SHIFTER gave back, read from the files the save recorded.
        # Reading only: nothing in this section sends anything.
        self.harvest_status_label = QLabel("Not checked")
        self.harvest_status_label.setObjectName("Muted")
        self.harvest_status_label.setWordWrap(True)
        self.harvest_table = QTableWidget(0, len(HARVEST_COLUMNS))
        self.harvest_table.setHorizontalHeaderLabels(HARVEST_COLUMNS)
        self.harvest_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.harvest_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.harvest_table.verticalHeader().setVisible(False)
        harvest_head = self.harvest_table.horizontalHeader()
        harvest_head.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        harvest_head.setSectionResizeMode(QHeaderView.ResizeToContents)
        harvest_head.setStretchLastSection(True)
        self.harvest_table.hide()
        self.harvest_check_button = QPushButton("Check harvest…")
        self.harvest_check_button.setEnabled(False)
        # Only ever enabled by a check that found something to record, so
        # that nobody writes to MxLive without having first seen what would
        # be written. A harvest write cannot be taken back.
        self.harvest_record_button = QPushButton("Record harvest in MxLive…")
        self.harvest_record_button.setEnabled(False)
        self.harvest_toggle = QPushButton("Show crystals")
        self.harvest_toggle.setCheckable(True)
        self.harvest_toggle.setEnabled(False)
        self.harvest_toggle.toggled.connect(self._toggle_harvest)
        self.harvest_note_label = QLabel()
        self.harvest_note_label.setWordWrap(True)
        self.harvest_note_label.setStyleSheet(theme.status_style("attention"))
        self.harvest_note_label.hide()
        harvest_header = QHBoxLayout()
        harvest_header.setSpacing(theme.SPACING_M)
        harvest_header.addWidget(_section_title("Harvest"))
        harvest_header.addWidget(self.harvest_status_label, 1)
        harvest_header.addWidget(self.harvest_toggle)
        harvest_header.addWidget(self.harvest_check_button)
        harvest_header.addWidget(self.harvest_record_button)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, theme.SPACING_M, 0, 0)
        layout.setSpacing(theme.SPACING_M)
        layout.addWidget(_section_title("Instrument worksheets"))
        layout.addWidget(self.instrument_table)
        layout.addWidget(self.atomic_hint)
        layout.addLayout(result_row)
        layout.addWidget(self.schedule_label)
        layout.addSpacing(theme.SPACING_XL)
        layout.addLayout(mxlive_header)
        layout.addWidget(self.mxlive_table, 1)
        layout.addSpacing(theme.SPACING_XL)
        layout.addLayout(harvest_header)
        layout.addWidget(self.harvest_note_label)
        layout.addWidget(self.harvest_table, 1)
        self._stretch = QWidget()
        layout.addWidget(self._stretch, 1)
        self.setLayout(layout)

    def show_instruments(self, rows: tuple[tuple[str, str, str, str], ...]) -> None:
        self.instrument_table.setRowCount(len(rows))
        with filled_once(self.instrument_table):
            for row, values in enumerate(rows):
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    self.instrument_table.setItem(row, column, item)
        self.instrument_table.setFixedHeight(
            self.instrument_table.horizontalHeader().sizeHint().height()
            + sum(self.instrument_table.rowHeight(row) for row in range(len(rows)))
            + 2 * self.instrument_table.frameWidth()
        )

    def show_result(
        self, text: str, kind: str, *, can_retry: bool = False, copy_text: str = ""
    ) -> None:
        self.result_label.setText(text)
        self.result_label.setStyleSheet(
            theme.status_style(kind) if kind in ("attention", "error")
            else f"color: {theme.OK if kind == 'ok' else theme.TEXT_MUTED};"
        )
        self.result_label.setVisible(bool(text))
        self.retry_button.setVisible(can_retry)
        self.choose_location_button.setVisible(can_retry)
        self._copy_text = copy_text
        self.copy_paths_button.setVisible(bool(copy_text))

    def show_schedule(self, lines: tuple[str, ...], preparation: tuple[str, ...] = ()) -> None:
        """Source wells to fill first, then the planned times."""
        blocks = []
        if preparation:
            blocks.append("Prepare before dispensing\n" + "\n".join(preparation))
        if lines:
            blocks.append(
                "Planned schedule · relative to the start of dispensing (T+0)\n" + "\n".join(lines)
            )
        self.schedule_label.setText("\n\n".join(blocks))
        self.schedule_label.setVisible(bool(blocks))

    def _toggle_mxlive(self, visible: bool) -> None:
        self.mxlive_table.setVisible(visible)
        self._stretch.setVisible(not visible and not self.harvest_table.isVisible())
        self.mxlive_toggle.setText("Hide records" if visible else "Show records")

    def _toggle_harvest(self, visible: bool) -> None:
        self.harvest_table.setVisible(visible)
        self._stretch.setVisible(not visible and not self.mxlive_table.isVisible())
        self.harvest_toggle.setText("Hide crystals" if visible else "Show crystals")

    def show_harvest(
        self,
        status: str,
        rows: tuple[tuple[str, ...], ...] = (),
        notes: str = "",
        recordable: int = 0,
    ) -> None:
        """What was read, one line and one row per crystal.

        Called with rows only after a check: before that the line says so,
        because an empty table under a heading reads as "there is nothing",
        and here it means "nobody has looked yet".

        ``recordable`` is how many crystals a send would write, and it is
        what offers the send at all - so the offer cannot outlive the read it
        came from. The button says the number rather than leaving it to be
        found in the line above, because that number is the whole of what
        pressing it does to MxLive.
        """
        self.harvest_status_label.setText(status)
        self.harvest_table.setRowCount(len(rows))
        with filled_once(self.harvest_table):
            for row, values in enumerate(rows):
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    self.harvest_table.setItem(row, column, item)
        self.harvest_toggle.setEnabled(bool(rows))
        if not rows and self.harvest_toggle.isChecked():
            self.harvest_toggle.setChecked(False)
        self.harvest_note_label.setText(notes)
        self.harvest_note_label.setVisible(bool(notes))
        # The experiment ID only earns its column when there are two of
        # them. On a plate that went out whole, every row would hold the
        # same name - already said in the line above - and a column of
        # repetition pushes the puck and the position out of sight.
        self.harvest_table.setColumnHidden(
            0, len({values[0] for values in rows}) < 2
        )
        self.harvest_record_button.setEnabled(bool(recordable))
        self.harvest_record_button.setText(
            f"Record {counted(recordable, 'harvest')} in MxLive…"
            if recordable
            else "Record harvest in MxLive…"
        )
