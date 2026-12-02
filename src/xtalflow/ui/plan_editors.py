"""Planning editors: one experiment project's settings, previews, and delivery."""

from __future__ import annotations

import getpass
import html
import math
import json
from collections.abc import Callable
from datetime import datetime
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from PyQt5.QtCore import QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from xtalflow.application import ReviewPersistenceError
from xtalflow.application.experiment_workflow import ExperimentFacts
from xtalflow.application.planning_service import (
    fragment_plan_snapshot,
    raw_crystal_plan_snapshot,
)
from xtalflow.domain import (
    CrystalSelection,
    PlanType,
    SelectedWellUsage,
    crystal_selection_from_selected_crystals,
)
from xtalflow.domain.crystal_selection import order_selected_wells
from xtalflow.application.planning_service import (
    PlanComparison,
    compare_plans,
    compound_ids_in_snapshot,
)
from xtalflow.domain.experiment_naming import protein_name_for_record
from xtalflow.domain.soaking import (
    TRANSFER_INCREMENT_NL,
    split_between_positions,
    volume_that_splits,
)
from xtalflow.domain.fragment_screening import (
    AssignmentOrder,
    FragmentLibrary,
    FragmentScreenPlan,
    SelectedCrystal,
    build_fragment_screen_plan,
    library_locations_that_are_one_well,
    library_values_that_cannot_be_written,
    parse_library_rows,
)
from xtalflow.domain.raw_crystal import build_raw_crystal_plan
from xtalflow.domain.labwork import (
    LABWORK_COLUMNS,
    build_fragment_labworks,
    build_raw_crystal_labworks,
)
from xtalflow.domain.plan_lifecycle import PlanningDraft, PlanRevision
from xtalflow.domain.worksheets import (
    ECHO_HEADER,
    SHIFTER_HEADER,
    build_echo_worksheet,
    build_shifter_worksheet,
)
from xtalflow.infrastructure.mxlive_config import MxLiveAccount
from xtalflow.text import counted
from xtalflow.ui import theme
from xtalflow.ui.tables import filled_once
from xtalflow.ui.forms import form_layout
from xtalflow.ui.help_button import HelpButton


def _preview_table(headers: tuple[str, ...], stretch_last: bool = False) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(stretch_last)
    return table


class PlanEditorBase(QWidget):
    """One experiment's plan: its inputs, previews, and MxLive records.

    The editor holds the plan state; the experiment screen places its widgets
    into the guided steps (Setup, Conditions, Review, Worksheets).
    """

    draft_changed = pyqtSignal()
    webdb_upload_requested = pyqtSignal()

    def __init__(
        self,
        selection: CrystalSelection | tuple[SelectedCrystal, ...] | None,
        transient_project_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.selection: CrystalSelection | None = None
        if isinstance(selection, CrystalSelection):
            self.selection = selection
        elif selection:
            self.selection = crystal_selection_from_selected_crystals(
                transient_project_id, selection
            )
        self.current_plan = None
        self.current_experiment_id: str | None = None
        self.assigned_experiment_id: str | None = None
        self.mxlive_account: MxLiveAccount | None = None
        self.well_usage: dict[str, tuple[SelectedWellUsage, ...]] = {}
        self._experiment_id_provider: Callable[[str], str] | None = None
        self.step_pages: dict = {}

        # What an experiment is beyond its plan: which workspace holds it, where
        # it stands, and what was last finalized. The experiment screen fills
        # these in when it adopts the editor; they are declared here so every
        # editor answers the same questions from the moment it is built.
        self.plan_type: PlanType | None = None
        self.plan_id: str = transient_project_id
        self.project_id: str = ""
        self.plan_name: str = ""
        self.default_name: str = ""
        self.plan_created_at: datetime | None = None
        self.workflow_step: str | None = None
        self.persisted = False
        self.save_failed = False
        # Whether this plan's records have reached MxLive. Set from outside,
        # because only the coordinator can see the upload lock. This is the
        # one point of no return: a record under this experiment ID cannot
        # be taken off, and sending it again under another ID would make a
        # duplicate. Everything before it - the dispense, the worksheets
        # going to the instruments, even picking the first crystals - binds
        # nothing to an ID and can still be decided differently.
        self.uploaded_already = False
        self.last_revision: PlanRevision | None = None
        self.last_revision_snapshot: str | None = None
        self.selection_signature: tuple = ()
        self.selected_well_count = 0
        self.selected_position_count = 0
        self.wells_needing_attention = 0
        self.experiment_status = None
        # Set while the image share cannot be read, so the steps can say why.
        self.images_unavailable: str | None = None
        # Set when confirmed wells still cannot be made into a plan.
        self.wells_unusable: str | None = None
        # What those wells need, in words: "1 boundary to confirm".
        self.wells_attention_reason = ""
        # Selected wells a condition test planned without, because their
        # boundary is not confirmed. They are not in the plan's way: it uses
        # one well per condition and had enough without them.
        self.wells_left_out = 0
        # Positions beyond their boundary: shown, never a bar.
        self.outside_positions_warning = ""
        # What the editor held when opened, to tell an edit from a look.
        self.initial_details: str | None = None
        self.autosave_timer: QTimer | None = None
        self.setup_step: QWidget | None = None
        self.worksheets_step: QWidget | None = None

        self.name_input = QLineEdit()
        self.name_input.setMaximumWidth(480)
        self.protein_input = QLineEdit()
        self.protein_input.setPlaceholderText("e.g. BRD4")
        self.protein_input.setMaximumWidth(480)
        self.lifecycle_label = QLabel("Draft · not saved")
        self.summary_label = QLabel()
        self.summary_label.setTextFormat(Qt.RichText)
        self.summary_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.warning_label = QLabel(self)
        self.warning_label.setWordWrap(True)
        self.warning_label.setStyleSheet(theme.status_style("attention"))
        self.warning_label.hide()
        self.destinations_text = ""
        self.experiment_id_label = QLabel("Experiment ID: determined when finalized")
        self.experiment_id_label.setObjectName("Muted")
        self.experiment_id_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.order_input = QComboBox()
        self.order_input.addItem("Keep selection order", AssignmentOrder.SELECTION)
        self.order_input.addItem("Plate and well order", AssignmentOrder.PLATE_WELL)
        self.order_input.setMaximumWidth(320)
        # Every message widget is given a parent here, before anything can
        # show it. A parentless widget that is made visible becomes a window
        # of its own, and the steps are refreshed while the editor is being
        # built - before its pages exist - so an unreachable source plate put
        # a bare sentence on the desktop in a little frame of its own.
        self.error_label = QLabel(self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(theme.status_style("attention"))
        self.error_label.hide()

        self.preview_tabs = QTabWidget()
        self.shifter_table = _preview_table(SHIFTER_HEADER)
        self.webdb_status_label = QLabel("MxLive account: not configured")
        self.webdb_status_label.setObjectName("Muted")
        self.webdb_upload_state = ""
        # Shown in the tables' place when there is no plan to preview. A
        # reason written in one thin line above three empty tables is read as
        # "nothing comes up": the beamline reported exactly that, twice, for
        # two different reasons. Where the content would have been, it is the
        # answer to the question the empty space asks.
        self.plan_problem_label = QLabel(self)
        self.plan_problem_label.setWordWrap(True)
        self.plan_problem_label.setAlignment(Qt.AlignCenter)
        self.plan_problem_label.setStyleSheet(theme.status_style("attention"))
        self.plan_problem_actions = QHBoxLayout()
        self.plan_problem_actions.addStretch()
        self.plan_problem_actions.addStretch()
        self.plan_problem_panel = QWidget(self)
        self.plan_problem_panel.setObjectName("Card")
        problem_layout = QVBoxLayout()
        problem_layout.setContentsMargins(
            theme.SPACING_L, theme.SPACING_L, theme.SPACING_L, theme.SPACING_L
        )
        problem_layout.setSpacing(theme.SPACING_M)
        problem_layout.addStretch()
        problem_layout.addWidget(self.plan_problem_label)
        problem_layout.addLayout(self.plan_problem_actions)
        problem_layout.addStretch()
        self.plan_problem_panel.setLayout(problem_layout)
        self.plan_problem_panel.hide()

        self.webdb_table = _preview_table(LABWORK_COLUMNS)
        self.webdb_upload_button = QPushButton("Upload to MxLive…")
        self.webdb_upload_button.setEnabled(False)

        self.webdb_upload_button.clicked.connect(self.webdb_upload_requested.emit)
        self.protein_input.textChanged.connect(self._refresh_experiment_id)
        self.protein_input.textChanged.connect(self.draft_changed.emit)
        self.name_input.textEdited.connect(self.draft_changed.emit)

    def conditions_widget(self) -> QWidget | None:
        return None

    def setup_fields(self) -> list[tuple[str, QWidget]]:
        """Plan-specific rows for the Setup step, below the shared ones."""
        return []

    def review_widget(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SPACING_M)
        layout.addWidget(self.summary_label)
        layout.addWidget(self.warning_label)
        layout.addWidget(self.error_label)
        layout.addWidget(self.plan_problem_panel, 1)
        layout.addWidget(self.preview_tabs, 1)
        widget.setLayout(layout)
        return widget

    def set_title(self, name: str) -> None:
        if self.name_input.text() != name:
            self.name_input.setText(name)

    def _refresh_facts(self) -> None:
        rows = "".join(
            f'<tr><td style="color:{theme.TEXT_MUTED}; padding:1px 24px 1px 0">{label}</td>'
            f"<td>{html.escape(value)}</td></tr>"
            for label, value in self._summary_rows()
        )
        self.summary_label.setText(f"<table>{rows}</table>")
        warnings = self._warnings()
        self.warning_label.setText("\n".join(f"{theme.SYMBOL_ATTENTION} {item}" for item in warnings))
        self.warning_label.setVisible(bool(warnings))

    def _summary_rows(self) -> list[tuple[str, str]]:
        """What finalizing fixes, as label and value; problems are listed separately."""
        wells = self.selection.wells if self.selection is not None else ()
        positions = sum(len(well.soaking_positions) for well in wells)
        if self.assigned_experiment_id:
            experiment_id = f"{self.assigned_experiment_id} (fixed)"
        elif self.current_experiment_id:
            experiment_id = f"{self.current_experiment_id} (when finalized)"
        else:
            experiment_id = "Assigned when finalized"
        rows = [
            ("Experiment ID", experiment_id),
            ("Wells", f"{counted(len(wells), 'well')} · {counted(positions, 'soaking position')}"),
        ]
        plan = self.current_plan
        # Only a fragment screen reaches positions through `transfers`. This
        # method is shared, and a condition test's assignments hold `doses`
        # instead and count their own dry positions, so asking every plan
        # the same question raised an AttributeError inside a slot - which
        # PyQt5 turns into an abort, with no traceback to say where.
        if isinstance(plan, FragmentScreenPlan):
            # A position the dose cannot reach keeps its place in the plan and
            # gets no worksheet row at all - not a 0 nL one. Counted here
            # because this is the last screen before finalizing, and nowhere
            # else says a chosen spot will stay dry.
            dry = sum(
                1
                for assignment in plan.assignments
                for transfer in assignment.transfers
                if not transfer.volume_nl
            )
            if dry:
                rows.append((
                    "Positions missed",
                    f"{counted(dry, 'position')} left with nothing and written "
                    f"to no worksheet · the dose cannot reach them in "
                    f"{TRANSFER_INCREMENT_NL} nL steps",
                ))
        if self.destinations_text:
            rows.append(("Worksheets", self.destinations_text))
        return rows

    def _warnings(self) -> list[str]:
        wells = self.selection.wells if self.selection is not None else ()
        reused = sum(1 for well in wells if self.well_usage.get(well.image_key))
        if not reused:
            return []
        return [f"{counted(reused, 'well')} already used in another experiment · see Usage"]

    def set_destinations(self, text: str) -> None:
        self.destinations_text = text
        self._refresh_facts()

    def set_crystals(self, crystals: tuple[SelectedCrystal, ...]) -> None:
        project_id = (
            self.selection.project_id if self.selection is not None else self.plan_id
        )
        self.selection = (
            crystal_selection_from_selected_crystals(project_id, crystals)
            if crystals else None
        )
        self.refresh_plan()

    def set_selection(self, selection: CrystalSelection | None) -> None:
        self.selection = selection
        self.refresh_plan()

    def set_well_usage(self, usage: dict[str, tuple[SelectedWellUsage, ...]]) -> None:
        self.well_usage = usage
        previous = self.blockSignals(True)
        self.refresh_plan()
        self.blockSignals(previous)

    def set_mxlive_account(self, account: MxLiveAccount) -> None:
        self.mxlive_account = account
        self.refresh_plan()

    def set_experiment_id_provider(self, provider: Callable[[str], str]) -> None:
        self._experiment_id_provider = provider
        self._refresh_experiment_id()

    def _refresh_experiment_id(self) -> None:
        if self.assigned_experiment_id:
            self.current_experiment_id = self.assigned_experiment_id
            self.experiment_id_label.setText(
                f"Experiment ID: {self.assigned_experiment_id} · fixed for this experiment"
            )
        elif self._experiment_id_provider is None:
            self.current_experiment_id = None
            self.experiment_id_label.setText("Experiment ID: determined when finalized")
        else:
            try:
                self.current_experiment_id = self._experiment_id_provider(
                    self.protein_input.text()
                )
                self.experiment_id_label.setText(
                    f"Experiment ID when finalized: {self.current_experiment_id}"
                )
            except (ValueError, ReviewPersistenceError) as error:
                self.current_experiment_id = None
                self.experiment_id_label.setText(f"Experiment ID: {error}")
        self._refresh_webdb_preview()
        self._refresh_facts()

    def record_builder(self) -> Callable:
        """The MxLive labwork builder for this kind of experiment."""
        raise NotImplementedError

    def _snapshot_of(self, plan, protein: str) -> str:
        """The finalized form of this plan, as JSON."""
        raise NotImplementedError

    def plan_snapshot(self) -> str | None:
        """What finalizing would fix in place, or None while the plan is invalid."""
        plan = self.current_plan
        if plan is None:
            return None
        return self._snapshot_of(plan, self.protein_input.text())

    def draft(self, now: datetime) -> PlanningDraft:
        """This experiment as a row to save; plan types add their own inputs."""
        return PlanningDraft(
            self.plan_id, self.project_id, self.plan_type.value, self.plan_name,
            None, "", self.protein_input.text(), "0",
            self.order_input.currentData().value, self.plan_created_at, now,
            self.assigned_experiment_id, self.workflow_step,
        )

    def commit_pending_edits(self) -> None:
        """Apply what is typed into a field but not yet entered.

        Fields that apply on editingFinished need the focus to leave them, and
        a click does not always move it. Leaving the step or finalizing is the
        researcher saying they are done, so what they typed is taken then - a
        renamed solvent that never reached the design would otherwise be
        uploaded to MxLive under the name they replaced.
        """

    def finalize_warnings(self) -> tuple[str, ...]:
        """What a researcher should see once more before finalizing."""
        return ()

    def conditions_error(self) -> str | None:
        """What stops the plan from being built, once the step has been reached."""
        if self.current_plan is not None or self.selection is None:
            # Before wells are chosen, missing inputs are a step not yet done.
            return None
        return self.error_label.text() or "The plan is not valid."

    def facts(
        self,
        worksheets_saved: bool,
        worksheets_saved_elsewhere: bool,
        worksheets_held: bool = False,
    ) -> ExperimentFacts:
        """Where this experiment stands, for the workflow to judge its steps by.

        Only the worksheet answers come from outside, because they are kept in
        the review database rather than in the editor. The last two are both
        "no file reached an instrument" and are still not the same thing: one
        folder somebody chose, one this account's own, and a save held in ours
        used to be described by whichever predicate the caller happened to
        reach for.
        """
        revision = self.last_revision
        # One snapshot, one comparison, both answers out of it. A snapshot is
        # the whole plan written out as canonical JSON - six hundred
        # assignments on the operating project - and a comparison takes both
        # sides apart again to set the division of each dose aside. Asked
        # twice here, and this method is asked more than once while an
        # experiment is opened: traced on the instrument, the pair was about
        # 450 ms of a 1.5 s freeze during a resume, and ran again a second
        # later when the draft was written down.
        #
        # Nothing is asked at all without a revision to compare against,
        # which is what the two guards used to say.
        comparison = (
            compare_plans(self.plan_snapshot(), self.last_revision_snapshot)
            if revision is not None
            else None
        )
        # Named, not positional: a field added to ExperimentFacts in the
        # middle would otherwise shift every value after it, quietly.
        return ExperimentFacts(
            plan_type=self.plan_type,
            protein=self.protein_input.text(),
            assigned_experiment_id=self.assigned_experiment_id or "",
            well_count=self.selected_well_count,
            position_count=self.selected_position_count,
            wells_needing_attention=self.wells_needing_attention,
            conditions_error=self.conditions_error(),
            unused_fragment_count=0,
            revision_number=revision.revision if revision is not None else None,
            # Through the one comparison, not a bare ==. These were different
            # rules: a fragment library read from a renamed folder is the
            # same plan, and the == here called it a change, so the step said
            # the plan had moved on while the header above it said finalized.
            # plans_match is that same comparison asking for SAME.
            revision_matches_current=comparison is PlanComparison.SAME,
            revision_divides_differently=(
                comparison is PlanComparison.DIVISION_ONLY
            ),
            worksheets_saved_for_revision=worksheets_saved,
            local_save_failed=self.save_failed,
            worksheets_saved_elsewhere=worksheets_saved_elsewhere,
            worksheets_held=worksheets_held,
            images_unavailable=self.images_unavailable,
            wells_unusable=self.wells_unusable,
            wells_attention_reason=self.wells_attention_reason,
            wells_left_out=self.wells_left_out,
            outside_positions_warning=self.outside_positions_warning,
        )

    def has_plan_specific_content(self) -> bool:
        """Whether this plan type's own inputs hold anything worth keeping."""
        return False

    def remember_opened_state(self) -> None:
        """Keep what the editor held when opened, to tell an edit from a look."""

    def _refresh_webdb_preview(self) -> None:
        _refresh_labwork_preview(
            self.webdb_table,
            self.webdb_status_label,
            self.current_plan,
            self.current_experiment_id,
            self.protein_input.text(),
            self.mxlive_account,
            self.record_builder(),
        )
        if self.webdb_upload_state:
            self.webdb_status_label.setText(
                f"{self.webdb_status_label.text()} · {self.webdb_upload_state}"
            )

    def _require_selection(self) -> CrystalSelection:
        if self.selection is None:
            # Wells were chosen but none of them could be used. Saying "select
            # at least one well" to somebody looking at thirty-four selected
            # wells sends them to do the thing they have already done; the
            # reason they cannot be used is the only thing worth saying.
            if self.selected_well_count and self.wells_needing_attention:
                need = counted(self.wells_needing_attention, "selected well")
                verb = "needs" if self.wells_needing_attention == 1 else "need"
                reason = self.wells_attention_reason or "a confirmed well boundary"
                raise ValueError(
                    f"{need} {verb} attention · {reason}. "
                    "Confirm them in Select wells, or deselect them."
                )
            if self.wells_unusable:
                raise ValueError(self.wells_unusable)
            raise ValueError("Select at least one well to continue.")
        return self.selection

    def _show_plan_problem(self, text: str) -> None:
        """Put the reason where the preview would be, or take it away again.

        The one-line label keeps the text, because the warning shown when an
        invalid plan is finalized is read back from it, but it does not also
        say it: one sentence in two places on one screen is noise.
        """
        self.plan_problem_label.setText(text)
        self.plan_problem_panel.setVisible(bool(text))
        self.preview_tabs.setVisible(not text)
        self.error_label.setVisible(False)

    def _show_plan_error(self, error: ValueError) -> None:
        self.current_plan = None
        self.error_label.setText(str(error))
        self._show_plan_problem(str(error))
        self.webdb_table.setRowCount(0)
        self._refresh_facts()
        self._refresh_webdb_preview()
        self.draft_changed.emit()

    @staticmethod
    def _set_preview_rows(table: QTableWidget, rows: tuple[tuple[str, ...], ...]) -> None:
        table.setRowCount(len(rows))
        with filled_once(table):
            for row_index, values in enumerate(rows):
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    table.setItem(row_index, column, item)


def _require_writable_library(
    library: FragmentLibrary, rows: tuple[int, ...] = ()
) -> None:
    """Refuse a library whose identifiers cannot be used as they are.

    Nothing checked these between the file and MxLive. The compound ID
    becomes the soak_id, which is in MxLive for years and cannot be
    corrected, and the plate and well travel in the ECHO worksheet as well.

    Said here, where the plan is composed, and not in the library or the
    fragment: those are rebuilt when a finalized revision is restored from
    its snapshot, and a rule tightened afterwards would refuse to record
    work already done at the bench. Here it refuses only the plan being
    made, which has cost nobody anything yet, and names the row so the file
    or the row range can be fixed.

    ``rows`` is where these fragments sit in the whole library, which is what
    a row range counts in. Without it the count started again at the first
    row chosen, so the one bad row was called row 5 for "1-6", row 2 for
    "4-6" and row 1 for "5" - and only the range starting at 1 was right.
    """
    numbered = zip(rows, library.fragments) if rows else enumerate(
        library.fragments, start=1
    )
    for number, fragment in numbered:
        refused = library_values_that_cannot_be_written(fragment)
        if refused:
            field, value = refused[0]
            raise ValueError(
                f"Row {number} of {library.name}"
                + (
                    f" (No {fragment.number})"
                    if fragment.number.strip() not in ("", str(number)) else ""
                )
                + f": the {field} "
                f"\u201c{value}\u201d cannot be used as it is. It becomes an "
                f"identifier in MxLive and a value in the ECHO worksheet, so it "
                f"can have letters, numbers, - and _ only. Fix the library file, "
                f"or leave the row out."
            )
    clashes = library_locations_that_are_one_well(library)
    if clashes:
        raise ValueError(
            f"{library.name}: {clashes[0]}. Two compounds cannot come from one "
            f"well. Fix the library file, or leave one row out."
        )


class FragmentScreeningEditor(PlanEditorBase):
    """Assign library fragments to selected wells and preview ECHO/SHIFTER output."""

    library_refresh_requested = pyqtSignal()

    def __init__(
        self,
        library: FragmentLibrary | None,
        selection: CrystalSelection | tuple[SelectedCrystal, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(selection, "transient-fragment-editor", parent)
        self.library: FragmentLibrary | None = None
        self.library_id: str | None = None
        self.library_input = QComboBox()
        self.library_input.setMinimumWidth(260)
        self.refresh_libraries_button = QPushButton("Refresh")
        self.refresh_libraries_button.setToolTip("Reload fragment library CSV files")
        self._unreadable_libraries: tuple[tuple[str, str], ...] = ()
        # Where the draft recorded its library, kept so the note below
        # survives a reload of the folder. It used to be a flag set once by
        # the match, and the first Refresh cleared it for good.
        self._library_recorded_at = ""
        self.library_label = QLabel("No library imported")
        self.library_label.setObjectName("Muted")
        self.rows_input = QLineEdit()
        self.rows_input.setPlaceholderText("1-96")
        self.rows_input.setToolTip(
            "One-based CSV data rows. The header and the CSV No column are not counted."
        )
        self.volume_input = QDoubleSpinBox()
        self.volume_input.setRange(2.5, 10000.0)
        self.volume_input.setSingleStep(2.5)
        self.volume_input.setDecimals(1)
        self.volume_input.setSuffix(" nL / well")
        self.volume_input.setValue(25.0)
        self.table = _preview_table(
            (
                "Order", "Plate", "Well", "Positions", "Usage", "Fragment", "Source",
                "Total", "Per position",
            ),
            stretch_last=True,
        )
        self.all_rows_radio = QRadioButton("All rows")
        self.choose_rows_radio = QRadioButton("Choose rows")
        self.all_rows_radio.setChecked(True)
        self.rows_input.setEnabled(False)
        # Problems appear under the input that causes them.
        self.library_error_label = _field_error_label(self)
        self.rows_error_label = _field_error_label(self)
        self.volume_error_label = _field_error_label(self)
        self.volume_note_label = _field_note_label(self)
        self.assignment_table = _preview_table(
            ("Well", "Positions", "Fragment", "Per position", "Check"), stretch_last=True
        )
        self.assignment_empty_label = QLabel("Select wells to see the assignments.")
        self.assignment_empty_label.setObjectName("Muted")
        # Changing the order after seeing assignments shows what moves first.
        self.reassignment_label = QLabel()
        self.reassignment_label.setWordWrap(True)
        self.apply_reassignment_button = QPushButton("Apply reassignment")
        self.keep_assignment_button = QPushButton("Keep current order")
        self.reassignment_panel = QWidget()
        reassignment_layout = QVBoxLayout()
        reassignment_layout.setContentsMargins(0, 0, 0, 0)
        reassignment_layout.addWidget(self.reassignment_label)
        reassignment_actions = QHBoxLayout()
        reassignment_actions.addWidget(self.apply_reassignment_button)
        reassignment_actions.addWidget(self.keep_assignment_button)
        reassignment_actions.addStretch()
        reassignment_layout.addLayout(reassignment_actions)
        self.reassignment_panel.setLayout(reassignment_layout)
        self.reassignment_panel.hide()
        self._pending_order: AssignmentOrder | None = None
        self.echo_table = _preview_table(ECHO_HEADER)

        self.count_label = QLabel()
        self.preview_tabs.addTab(self.table, "Assignments")
        self.preview_tabs.addTab(self.echo_table, "ECHO worksheet")
        self.preview_tabs.addTab(self.shifter_table, "SHIFTER worksheet")

        self.rows_input.textChanged.connect(self.refresh_plan)
        self.volume_input.valueChanged.connect(self.refresh_plan)
        # Asked when the person has finished typing, not on every spin step.
        self.volume_input.editingFinished.connect(self.show_how_the_volume_divides)
        self.order_input.currentIndexChanged.connect(self._order_changed)
        self.all_rows_radio.toggled.connect(self._row_mode_changed)
        self.apply_reassignment_button.clicked.connect(self._apply_reassignment)
        self.keep_assignment_button.clicked.connect(self._keep_assignment)
        self.library_input.currentIndexChanged.connect(self._library_changed)
        # ``activated`` and not ``currentIndexChanged``: the library somebody
        # would pick to overrule a name match is the one already showing, so
        # the index does not change and only this says they chose it.
        self.library_input.activated.connect(self._library_picked)
        self.refresh_libraries_button.clicked.connect(self.library_refresh_requested.emit)
        if library is not None:
            self.set_library_choices(
                (("direct", f"{library.name} · {len(library.fragments)} rows", library),),
                "direct",
            )
        self.refresh_plan()

    def record_builder(self) -> Callable:
        return build_fragment_labworks

    def facts(
        self,
        worksheets_saved: bool,
        worksheets_saved_elsewhere: bool,
        worksheets_held: bool = False,
    ) -> ExperimentFacts:
        facts = super().facts(
            worksheets_saved, worksheets_saved_elsewhere, worksheets_held
        )
        plan = self.current_plan
        return replace(
            facts,
            unused_fragment_count=len(plan.unused_fragments) if plan is not None else 0,
            unassigned_well_count=len(plan.unassigned_wells) if plan is not None else 0,
        )

    def _snapshot_of(self, plan, protein: str) -> str:
        return fragment_plan_snapshot(
            plan, protein, self.library_input.currentData(Qt.UserRole),
            self.rows_input.text(),
        )

    def draft(self, now: datetime) -> PlanningDraft:
        return PlanningDraft(
            self.plan_id, self.project_id, self.plan_type.value, self.plan_name,
            # The path recorded wins while the library is only a name match,
            # so the match - and what it says under the field - happens again
            # on every open. Saving where the file was found instead made the
            # editor forget it had guessed, and the next open said nothing.
            # Picking a library from the list clears it, and finalizing
            # writes the found path into the revision's own snapshot.
            self._library_recorded_at or self.library_input.currentData(Qt.UserRole),
            self.rows_input.text(),
            self.protein_input.text(), str(self.volume_input.value()),
            self.order_input.currentData().value, self.plan_created_at, now,
            self.assigned_experiment_id, self.workflow_step,
        )

    def has_plan_specific_content(self) -> bool:
        return bool(self.library_id)

    def conditions_widget(self) -> QWidget:
        """Inputs on the left; what they assign to each well on the right."""
        self.library_input.setMaximumWidth(320)
        self.rows_input.setMaximumWidth(140)
        self.volume_input.setMaximumWidth(150)
        library_row = QHBoxLayout()
        library_row.addWidget(self.library_input, 1)
        library_row.addWidget(self.refresh_libraries_button)
        rows_row = QHBoxLayout()
        rows_row.addWidget(self.all_rows_radio)
        rows_row.addWidget(self.choose_rows_radio)
        rows_row.addWidget(self.rows_input)
        rows_row.addWidget(
            HelpButton(
                "Data rows of the library CSV, counted from 1 below the header, "
                "e.g. 1-96, 101, 105-120. Fragments are used in this order."
            )
        )
        rows_row.addStretch()
        volume_row = QHBoxLayout()
        volume_row.addWidget(self.volume_input)
        volume_row.addWidget(
            HelpButton(
                "Total volume dispensed into one well. It is shared equally between "
                "the soaking positions in that well, in 2.5 nL steps."
            )
        )
        volume_row.addStretch()
        form = form_layout()
        # Fields take the column width so a note under an input wraps instead of clipping.
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setVerticalSpacing(theme.SPACING_M)
        form.addRow("Library", _field(library_row, self.library_label, self.library_error_label))
        form.addRow("Fragments", _field(rows_row, self.rows_error_label))
        form.addRow(
            "Volume per well",
            _field(volume_row, self.volume_error_label, self.volume_note_label),
        )
        form.addRow("Order", self.order_input)
        inputs = QWidget()
        inputs.setFixedWidth(460)
        inputs_layout = QVBoxLayout()
        inputs_layout.setContentsMargins(0, 0, 0, 0)
        inputs_layout.addLayout(form)
        inputs_layout.addStretch()
        inputs.setLayout(inputs_layout)

        results_heading = QHBoxLayout()
        assignments_title = QLabel("Assignments")
        assignments_title.setObjectName("PrimaryHeading")
        results_heading.addWidget(assignments_title)
        results_heading.addWidget(self.count_label, 1)
        results = QVBoxLayout()
        results.setContentsMargins(0, 0, 0, 0)
        results.addLayout(results_heading)
        results.addWidget(self.reassignment_panel)
        results.addWidget(self.assignment_empty_label)
        results.addWidget(self.assignment_table, 1)
        self._results_stretch = QWidget()
        self.library_label.setVisible(bool(self.library_label.text()))
        results.addWidget(self._results_stretch, 1)

        widget = QWidget()
        layout = QHBoxLayout()
        layout.setContentsMargins(0, theme.SPACING_S, 0, 0)
        layout.setSpacing(theme.SPACING_XL)
        layout.addWidget(inputs)
        layout.addLayout(results, 1)
        widget.setLayout(layout)
        return widget

    def set_library_choices(
        self,
        choices: tuple[tuple[str, str, FragmentLibrary], ...],
        selected_id: str | None = None,
        unreadable: tuple[tuple[str, str], ...] = (),
    ) -> None:
        """The libraries found, and the files in the folder that were not.

        A file that cannot be read used to be left out of the list with
        nothing said anywhere, so the library somebody came to use was
        simply not there - and an empty row Excel leaves at the end of a
        file is enough to do it.
        """
        self._unreadable_libraries = unreadable
        previous_id = selected_id or self.library_input.currentData(Qt.UserRole)
        self.library_input.blockSignals(True)
        self.library_input.clear()
        self.library_input.addItem("Select imported library…", None)
        for library_id, label, library in choices:
            self.library_input.addItem(label, library_id)
            self.library_input.setItemData(
                self.library_input.count() - 1, library, Qt.UserRole + 1
            )
        self._select_library_id(previous_id)
        self.library_input.blockSignals(False)
        self._library_changed(self.library_input.currentIndex())

    def _select_library_id(self, library_id: str | None) -> None:
        index = self.library_input.findData(library_id, Qt.UserRole)
        if index < 0 and library_id is not None:
            index = self._same_file_name_in_the_folder(library_id)
        if index < 0 and library_id is not None:
            # Keep the draft's library while its folder is offline instead of
            # saving the draft without one.
            self.library_input.addItem(
                f"Unavailable: {Path(library_id).name}", library_id
            )
            index = self.library_input.count() - 1
        self.library_input.setCurrentIndex(max(0, index))

    def _same_file_name_in_the_folder(self, library_id: str) -> int:
        """The same file name in the library folder, when the path has moved.

        A library is remembered by its full path, so the folder being moved
        or renamed left the draft pointing at nothing: the list offered the
        file twice, once as itself and once as "Unavailable", with nothing
        saying they were the same, and choosing the real one reset the rows
        - 2-4 became 1-6, and finalizing again sent a different set of
        fragments to the ECHO with nothing said.

        Taken on the strength of its name, which is not proof it is the
        same file, so where it came from is said under the field until the
        person picks a library themselves, and a revision finalized from it
        is checked against what the file now holds.
        """
        wanted = Path(library_id).name
        for index in range(1, self.library_input.count()):
            found = self.library_input.itemData(index, Qt.UserRole)
            if found and Path(found).name == wanted and found != library_id:
                self._library_recorded_at = library_id
                return index
        return -1

    def _library_picked(self, index: int) -> None:
        """Somebody chose from the list, which only this signal means.

        ``set_library_choices`` calls ``_library_changed`` directly with the
        signal blocked, so a reload of the folder never arrives here. That
        is the whole difference: a library taken on the strength of its file
        name is a guess this editor made, and one picked from the list is a
        decision the person made and is allowed to overrule it.
        """
        if not self._library_recorded_at:
            return  # Nothing was guessed, so there is nothing to overrule.
        self._library_recorded_at = ""
        self._library_changed(index)

    def _library_changed(self, index: int) -> None:
        library = self.library_input.itemData(index, Qt.UserRole + 1)
        library_id = self.library_input.itemData(index, Qt.UserRole)
        # Refreshing reloads every CSV; keep the chosen rows unless the path changed.
        changed = library_id != self.library_id
        self.library = library
        self.library_id = library_id
        self._update_library_label()
        if changed:
            if library is None:
                self.rows_input.clear()
            else:
                self.rows_input.setText(f"1-{len(library.fragments)}")
            self._show_row_mode()
        self.refresh_plan()

    def _no_library_message(self) -> str:
        """Why there is no library, which is not always a choice not made.

        An experiment that recorded one and cannot find it used to be told
        "Choose a fragment library.", as though nobody had ever chosen -
        with a finalized revision sitting right there on the Review step.
        """
        if not self.library_id:
            return "Choose a fragment library."
        name = Path(self.library_id).name
        why = self._why_the_chosen_library_will_not_load()
        if why:
            # Present and unreadable, which is not gone. The reason was
            # already in hand and thrown away, so a file saved as cp949 by
            # a spreadsheet was reported as missing and the advice was to
            # put it back - which does nothing, because it never left.
            return (
                f"{name} is in {Path(self.library_id).parent} and cannot be "
                f"read: {why}."
                + (
                    f" {self.last_revision.experiment_id} "
                    f"r{self.last_revision.revision} and its worksheets were "
                    f"built from it and are unaffected."
                    if self.last_revision is not None else ""
                )
            )
        finalized = (
            f" {self.last_revision.experiment_id} r{self.last_revision.revision} and "
            f"its worksheets were built from it and are unaffected."
            if self.last_revision is not None else ""
        )
        return (
            f"{name} is not in {Path(self.library_id).parent} now.{finalized} Put it "
            f"back to change the plan, or choose another library - which would "
            f"replace the fragments."
        )

    def _why_the_chosen_library_will_not_load(self) -> str:
        """The reason the chosen file is not in the list, if it is the reason.

        The folder is read as a whole and every file that failed is kept with
        why it failed, so a library that is present and unreadable can say so
        instead of being counted as one that is not there.
        """
        if not self.library_id:
            return ""
        wanted = Path(self.library_id).name
        return next(
            (
                reason for name, reason in getattr(self, "_unreadable_libraries", ())
                if name == wanted
            ),
            "",
        )

    def _all_rows_text(self) -> str | None:
        return f"1-{len(self.library.fragments)}" if self.library is not None else None

    def _show_row_mode(self) -> None:
        all_rows = self.rows_input.text() in ("", self._all_rows_text())
        for radio in (self.all_rows_radio, self.choose_rows_radio):
            radio.blockSignals(True)
        self.all_rows_radio.setChecked(all_rows)
        self.choose_rows_radio.setChecked(not all_rows)
        for radio in (self.all_rows_radio, self.choose_rows_radio):
            radio.blockSignals(False)
        self.rows_input.setEnabled(not all_rows)

    def _row_mode_changed(self, all_rows: bool) -> None:
        self.rows_input.setEnabled(not all_rows)
        if all_rows and self._all_rows_text() is not None:
            self.rows_input.setText(self._all_rows_text())
        elif not all_rows:
            self.rows_input.setFocus(Qt.OtherFocusReason)
            self.rows_input.selectAll()

    def _order_changed(self, _index: int) -> None:
        new_order = self.order_input.currentData()
        plan = self.current_plan
        if plan is None or new_order is plan.assignment_order:
            self._keep_assignment()
            self.refresh_plan()
            return
        try:
            candidate = build_fragment_screen_plan(
                plan.library, plan.selection, plan.volume_per_crystal_nl, new_order
            )
        except ValueError:
            self.refresh_plan()
            return
        before = {
            item.selected_well.image_key: item.fragment.compound_id
            for item in plan.assignments
        }
        moves = [
            (item.selected_well, before.get(item.selected_well.image_key), item.fragment.compound_id)
            for item in candidate.assignments
            if before.get(item.selected_well.image_key) != item.fragment.compound_id
        ]
        if not moves:
            self.refresh_plan()
            return
        self._pending_order = new_order
        self.order_input.blockSignals(True)
        self.order_input.setCurrentIndex(self.order_input.findData(plan.assignment_order))
        self.order_input.blockSignals(False)
        shown = [
            f"{well.plate_code} {well.well_address}: {old} → {new}"
            for well, old, new in moves[:8]
        ]
        if len(moves) > 8:
            shown.append(f"…and {len(moves) - 8} more")
        self.reassignment_label.setText(
            f"{theme.SYMBOL_ATTENTION} This order gives {counted(len(moves), 'well')} a "
            "different fragment:\n" + "\n".join(shown)
        )
        self.reassignment_panel.show()

    def _apply_reassignment(self) -> None:
        order = self._pending_order
        self._keep_assignment()
        if order is None:
            return
        self.order_input.blockSignals(True)
        self.order_input.setCurrentIndex(self.order_input.findData(order))
        self.order_input.blockSignals(False)
        self.refresh_plan()

    def _keep_assignment(self) -> None:
        self._pending_order = None
        self.reassignment_panel.hide()

    def _require_what_it_was_finalized_from(self, library: FragmentLibrary) -> None:
        """Refuse a library found by name that does not hold what was used.

        Matching on a file name is a guess, and a file of the same name in
        another folder can be another library - a vendor's second plate, a
        colleague's copy with rows taken out. The row numbers then mean
        different compounds: rows 2-4 held Z0002-4 when r1 was finalized and
        OTHER0002-4 now, and finalizing again would send those to the ECHO
        under the same experiment ID, with nothing having said so.

        The revision's own snapshot holds every fragment it used, so no
        hash and no change to the stored draft is needed to tell.
        """
        if not self._library_recorded_at or self.last_revision is None:
            return
        finalized = compound_ids_in_snapshot(self.last_revision_snapshot)
        if not finalized:
            return
        here = {fragment.compound_id for fragment in library.fragments}
        missing = [name for name in finalized if name not in here]
        if missing:
            raise ValueError(
                f"{Path(self._library_recorded_at).name} was found in "
                f"{Path(self.library_id or '').parent}, and it is not the "
                f"library r{self.last_revision.revision} was finalized from: "
                f"{missing[0]} is not in rows {self.rows_input.text()}. Put the "
                f"recorded file back, or choose a library from the list to use "
                f"this one instead."
            )

    def _update_library_label(self) -> None:
        if self.library is not None:
            self.library_label.setText(self._unreadable_library_note())
        elif self.library_id:
            # The note first: this is the one branch that dropped it, and
            # the only branch a library in use that stopped being readable
            # ever reaches - so the reason was suppressed exactly where it
            # was needed most.
            self.library_label.setText(
                self._unreadable_library_note() or f"Library unavailable: {self.library_id}"
            )
        else:
            # "Choose a fragment library." already appears under the field.
            self.library_label.setText(self._unreadable_library_note())
        self.library_label.setVisible(bool(self.library_label.text()))

    def _unreadable_library_note(self) -> str:
        """Which files in the folder are not in the list, and why.

        Said even when a library is chosen: the one somebody came for may
        be the one that is missing, and a list that is simply short gives
        them no way to know that.
        """
        if self._library_recorded_at and self.library_id != self._library_recorded_at:
            return (
                f"{Path(self._library_recorded_at).name} was recorded in "
                f"{Path(self._library_recorded_at).parent} and is being read from "
                f"{Path(self.library_id or '').parent}. Check it is the same "
                f"library before finalizing again."
            )
        unreadable = getattr(self, "_unreadable_libraries", ())
        if not unreadable:
            return ""
        name, reason = unreadable[0]
        rest = len(unreadable) - 1
        more = f" ({rest} more could not be read)" if rest else ""
        return f"Not listed: {name} — {reason}{more}"

    def refresh_plan(self) -> None:
        volume = Decimal(str(self.volume_input.value()))
        selected_library = None
        try:
            if self.library is None:
                raise ValueError(self._no_library_message())
            selected_library = self.library.select_rows(self.rows_input.text())
            _require_writable_library(
                selected_library,
                parse_library_rows(
                    self.rows_input.text(), len(self.library.fragments)
                ),
            )
            self._require_what_it_was_finalized_from(selected_library)
            selection = self._require_selection()
            self._show_counts(len(selected_library.fragments), len(selection.wells))
            plan = build_fragment_screen_plan(
                selected_library, selection, volume, self.order_input.currentData(),
            )
        except ValueError as error:
            if self.selection is None or selected_library is None:
                self.count_label.setText("")
            self._show_field_error(str(error))
            self._refresh_assignments(None, selected_library, volume)
            self.table.setRowCount(0)
            self.echo_table.setRowCount(0)
            self.shifter_table.setRowCount(0)
            self._show_plan_error(error)
            return
        self.current_plan = plan
        self.error_label.setText("")
        self._show_plan_problem("")
        self._show_field_error("")
        self._refresh_assignments(plan, selected_library, volume)
        self.table.setRowCount(len(plan.assignments))
        with filled_once(self.table):
            for row, assignment in enumerate(plan.assignments):
                selected_well = assignment.selected_well
                usage_label, usage_tooltip = _well_usage_display(
                    self.well_usage.get(selected_well.image_key, ())
                )
                values = (
                    str(row + 1),
                    selected_well.plate_code,
                    selected_well.well_address,
                    str(len(selected_well.soaking_positions)),
                    usage_label,
                    assignment.fragment.compound_id,
                    f"{assignment.fragment.source_plate} / {assignment.fragment.source_well}",
                    f"{assignment.total_volume_nl} nL",
                    _per_position_text(
                        transfer.volume_nl for transfer in assignment.transfers
                    ),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 4:
                        item.setToolTip(usage_tooltip)
                        if usage_tooltip:
                            item.setForeground(QColor(theme.ATTENTION))
                    self.table.setItem(row, column, item)
        self._set_preview_rows(
            self.echo_table, tuple(row.values() for row in build_echo_worksheet(plan))
        )
        self._set_preview_rows(
            self.shifter_table, tuple(row.values() for row in build_shifter_worksheet(plan))
        )
        self._refresh_facts()
        self._refresh_experiment_id()
        self.draft_changed.emit()

    def _summary_rows(self) -> list[tuple[str, str]]:
        rows = super()._summary_rows()
        plan = self.current_plan
        if isinstance(plan, FragmentScreenPlan):
            fragments = (
                f"{counted(len(plan.assignments), 'fragment')} from {plan.library.name}, "
                f"rows {self.rows_input.text()}"
            )
            if plan.unused_fragments:
                fragments += f" · last {len(plan.unused_fragments)} not used"
            if plan.unassigned_wells:
                fragments += (
                    f" · {counted(len(plan.unassigned_wells), 'crystal')} with no "
                    "fragment, left out"
                )
            rows[2:2] = [
                ("Fragments", fragments),
                (
                    "Volume",
                    f"{plan.volume_per_crystal_nl} nL per well, shared equally between "
                    "its positions",
                ),
            ]
        return rows

    def _wells_that_divide_unevenly(self, volume: Decimal) -> tuple:
        """Selected wells whose positions will not receive equal amounts.

        Not a fault and not in anyone's way: the whole volume still
        reaches each drop, and that is what sets the strength.
        """
        if self.selection is None:
            return ()
        units = volume / TRANSFER_INCREMENT_NL
        return tuple(
            well for well in self.selection.wells
            if not well.soaking_positions
            or units % len(well.soaking_positions)
        )

    def show_how_the_volume_divides(self) -> None:
        """Note under the field when a dose will not reach every position evenly.

        It used to raise a dialog here offering to change the volume, back
        when a dose that would not divide equally stopped the plan being made
        at all. Nothing is stopped now - the whole dose reaches each drop
        however it is divided, and that is what sets the strength - so this
        only says what will happen, and never changes the number.
        """
        if self.selection is None:
            return
        volume = Decimal(str(self.volume_input.value()))
        uneven = self._wells_that_divide_unevenly(volume)
        if not uneven:
            self.volume_note_label.hide()
            return
        suggestion, below = volume_that_splits(
            volume, (len(well.soaking_positions) for well in self.selection.wells)
        )
        reach = "at or below" if below else "above"
        self.volume_note_label.setText(
            f"Divides unevenly in {counted(len(uneven), 'well')}: the leftover "
            f"{TRANSFER_INCREMENT_NL} nL steps go to the positions clicked "
            f"first, and the whole dose still reaches each drop. "
            f"{suggestion.normalize():f} nL is the nearest volume {reach} this "
            f"one that divides evenly everywhere."
        )
        self.volume_note_label.show()

    def _show_field_error(self, message: str) -> None:
        lowered = message.casefold()
        if not message or "select at least one well" in lowered or "enough fragments" in lowered:
            # No wells yet is not an input mistake; a fragment shortfall is in the count.
            target = None
        elif "library" in lowered:
            target = self.library_error_label
        elif "nl" in lowered or "volume" in lowered or "split" in lowered:
            target = self.volume_error_label
        else:
            target = self.rows_error_label
        for label in (self.library_error_label, self.rows_error_label, self.volume_error_label):
            label.setText(message if label is target else "")
            label.setVisible(label is target)

    def _refresh_assignments(
        self, plan: FragmentScreenPlan | None, library: FragmentLibrary | None, volume: Decimal
    ) -> None:
        """Every selected well with its fragment, or what keeps it from getting one."""
        table = self.assignment_table
        if self.selection is None:
            table.setRowCount(0)
            table.hide()
            self.assignment_empty_label.show()
            if hasattr(self, "_results_stretch"):
                self._results_stretch.show()
            return
        table.show()
        self.assignment_empty_label.hide()
        if hasattr(self, "_results_stretch"):
            self._results_stretch.hide()
        if plan is not None:
            rows = [
                (
                    assignment.selected_well, assignment.fragment.compound_id,
                    _per_position_text(
                    transfer.volume_nl for transfer in assignment.transfers
                ),
                    "",
                )
                for assignment in plan.assignments
            ]
            # Wells the fragments did not reach stay on the table, so nobody
            # has to count the rows to see what is left out.
            rows += [
                (well, "—", "—", "no fragment · not soaked or harvested")
                for well in plan.unassigned_wells
            ]
        else:
            fragments = library.fragments if library is not None else ()
            units = volume / TRANSFER_INCREMENT_NL
            rows = []
            for index, well in enumerate(
                order_selected_wells(self.selection, self.order_input.currentData())
            ):
                count = len(well.soaking_positions)
                issues = []
                fragment = fragments[index].compound_id if index < len(fragments) else "—"
                if library is not None and index >= len(fragments):
                    issues.append("no fragment left in the chosen rows")
                steps = volume / TRANSFER_INCREMENT_NL
                if count and steps == steps.to_integral_value() and volume > 0:
                    # This runs while there is no plan, which includes while
                    # the volume is one the dispenser cannot move - a number
                    # still being typed. Dividing such a volume raises, and
                    # this is inside a slot, where an exception does not come
                    # back to the caller: PyQt5 aborts the process, or, when
                    # something has left a handler installed, goes wherever
                    # that handler goes. In the suite it opened a modal error
                    # box nobody could close and the run stopped there.
                    shares = split_between_positions(volume, count)
                    per_position = _per_position_text(list(shares))
                    dry = sum(1 for share in shares if not share)
                    if dry:
                        issues.append(
                            f"{counted(dry, 'position')} left with nothing"
                            " · no worksheet row"
                        )
                else:
                    per_position = "—"
                rows.append((well, fragment, per_position, " · ".join(issues)))
        table.setRowCount(len(rows))
        with filled_once(table):
            for row, (well, fragment, per_position, issue) in enumerate(rows):
                usages = self.well_usage.get(well.image_key, ())
                _, usage_tooltip = _well_usage_display(usages)
                check = f"{theme.SYMBOL_ATTENTION} {issue}" if issue else (
                    "Used in another experiment" if usages else ""
                )
                values = (
                    f"{well.plate_code} {well.well_address}",
                    str(len(well.soaking_positions)),
                    fragment,
                    per_position,
                    check,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 4:
                        item.setToolTip(issue or usage_tooltip)
                        if issue:
                            item.setForeground(QColor(theme.ATTENTION))
                        elif usages:
                            item.setForeground(QColor(theme.TEXT_MUTED))
                    table.setItem(row, column, item)

    def _show_counts(self, fragments: int, wells: int) -> None:
        if fragments < wells:
            # Not a mistake: the plan takes the wells the fragments reach. The
            # rest are left out of it, which is worth seeing before saving.
            text = (
                f"{theme.SYMBOL_ATTENTION} {wells} wells · "
                f"{counted(fragments, 'fragment')} · "
                f"{counted(wells - fragments, 'crystal')} with no fragment, "
                "left out of this experiment"
            )
            kind = "attention"
        elif fragments > wells:
            text = (
                f"{wells} wells · {fragments} fragments · the last "
                f"{fragments - wells} are not used"
            )
            kind = "muted"
        else:
            text = f"{wells} wells · {fragments} fragments"
            kind = "muted"
        self.count_label.setText(text)
        self.count_label.setStyleSheet(
            theme.status_style(kind) if kind == "attention" else f"color: {theme.TEXT_MUTED};"
        )

    def restore_draft(self, draft: PlanningDraft) -> None:
        widgets = (self.library_input, self.rows_input, self.protein_input,
                   self.volume_input, self.order_input)
        for widget in widgets:
            widget.blockSignals(True)
        self._select_library_id(draft.library_id)
        self.library = self.library_input.itemData(
            self.library_input.currentIndex(), Qt.UserRole + 1
        )
        self.library_id = self.library_input.currentData(Qt.UserRole)
        self._update_library_label()
        self.rows_input.setText(draft.library_rows)
        self._show_row_mode()
        self.protein_input.setText(draft.protein)
        self.name_input.setText(draft.name)
        self.assigned_experiment_id = draft.experiment_id
        self.volume_input.setValue(float(draft.volume_nl))
        order_index = self.order_input.findData(AssignmentOrder(draft.assignment_order))
        self.order_input.setCurrentIndex(max(0, order_index))
        for widget in widgets:
            widget.blockSignals(False)
        self.refresh_plan()


class RawCrystalEditor(PlanEditorBase):
    """Harvest selected crystals with SHIFTER, without a soaking step."""

    def __init__(
        self,
        selection: CrystalSelection | tuple[SelectedCrystal, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(selection, "transient-raw-editor", parent)
        self.summary_table = _preview_table(
            ("Order", "Plate", "Well", "Position", "Usage", "Selected at"),
            stretch_last=True,
        )
        self.preview_tabs.addTab(self.summary_table, "Harvest list")
        self.preview_tabs.addTab(self.shifter_table, "SHIFTER worksheet")
        self.order_input.currentIndexChanged.connect(self.refresh_plan)
        self.refresh_plan()

    def record_builder(self) -> Callable:
        return build_raw_crystal_labworks

    def _snapshot_of(self, plan, protein: str) -> str:
        return raw_crystal_plan_snapshot(plan, protein)

    def review_widget(self) -> QWidget:
        widget = super().review_widget()
        order = QHBoxLayout()
        order.addWidget(QLabel("Harvest order"))
        order.addWidget(self.order_input)
        order.addStretch()
        widget.layout().insertLayout(1, order)
        return widget

    def restore_draft(self, draft: PlanningDraft) -> None:
        self.protein_input.blockSignals(True)
        self.order_input.blockSignals(True)
        self.protein_input.setText(draft.protein)
        self.name_input.setText(draft.name)
        self.assigned_experiment_id = draft.experiment_id
        index = self.order_input.findData(AssignmentOrder(draft.assignment_order))
        self.order_input.setCurrentIndex(max(0, index))
        self.protein_input.blockSignals(False)
        self.order_input.blockSignals(False)
        self.refresh_plan()

    def refresh_plan(self) -> None:
        try:
            plan = build_raw_crystal_plan(
                self._require_selection(), self.order_input.currentData()
            )
            rows = build_shifter_worksheet(plan)
        except ValueError as error:
            self.summary_table.setRowCount(0)
            self.shifter_table.setRowCount(0)
            self._show_plan_error(error)
            return
        self.current_plan = plan
        self.error_label.setText("")
        self._show_plan_problem("")
        self.summary_table.setRowCount(len(plan.selections))
        with filled_once(self.summary_table):
            for row, selection in enumerate(plan.selections):
                selected_well = selection.selected_well
                position = selection.position
                usage_label, usage_tooltip = _well_usage_display(
                    self.well_usage.get(selected_well.image_key, ())
                )
                values = (
                    str(row + 1), selected_well.plate_code,
                    selected_well.well_address, str(position.position_order),
                    usage_label,
                    position.selected_at.isoformat(timespec="seconds"),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 3:
                        # Keep the persistence identity available to the UI without
                        # exposing an implementation UUID as an operator-facing value.
                        item.setData(Qt.UserRole, position.source_target_id)
                    if column == 4:
                        item.setToolTip(usage_tooltip)
                        if usage_tooltip:
                            item.setForeground(QColor(theme.ATTENTION))
                    self.summary_table.setItem(row, column, item)
        self._set_preview_rows(self.shifter_table, tuple(row.values() for row in rows))
        self._refresh_facts()
        self._refresh_experiment_id()
        self.draft_changed.emit()


def _field_note_label(parent: QWidget | None = None) -> QLabel:
    """Like the error label, but for something true rather than something wrong."""
    label = QLabel(parent)
    label.setWordWrap(True)
    label.setObjectName("Muted")
    label.hide()
    return label


def _field_error_label(parent: QWidget | None = None) -> QLabel:
    """A parent from the start: see the note on message widgets in this file."""
    label = QLabel(parent)
    label.setWordWrap(True)
    label.setStyleSheet(theme.status_style("attention"))
    label.hide()
    return label


def _field(row: QHBoxLayout, *below: QLabel) -> QWidget:
    """An input row with its note and error directly underneath."""
    widget = QWidget()
    layout = QVBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(2)
    layout.addLayout(row)
    for label in below:
        layout.addWidget(label)
    widget.setLayout(layout)
    return widget


def _per_position_text(volumes) -> str:
    """How a well's dose is divided, written for a narrow column.

    "7.5 nL x 4" while every position gets the same, because that is the
    ordinary case and it reads at a glance. When they differ it has to say
    so - "10 nL x 1, 7.5 nL x 2" - rather than the first value times the
    count, which is what it printed before and overstated the dose by the
    whole difference. A position receiving nothing is named as such, since
    it is the one that will not appear on the worksheet at all.
    """
    amounts = list(volumes)
    if not amounts:
        return "—"
    parts = []
    for amount in sorted(set(amounts), reverse=True):
        count = amounts.count(amount)
        parts.append(
            f"nothing × {count}" if not amount else f"{amount} nL × {count}"
        )
    return ", ".join(parts)


def _well_usage_display(
    usages: tuple[SelectedWellUsage, ...],
) -> tuple[str, str]:
    if not usages:
        return "Original", ""
    label = "Reused" if len(usages) == 1 else f"Reused · {len(usages)} projects"
    tooltip = "Previously used by:\n" + "\n".join(
        f"• {usage.project_name} · {usage.plan_type.value} · {usage.status}"
        for usage in usages
    )
    return label, tooltip


def _refresh_labwork_preview(
    table: QTableWidget,
    status_label: QLabel,
    plan,
    experiment_id: str | None,
    protein_name: str,
    account: MxLiveAccount | None,
    record_builder: Callable,
) -> None:
    """Populate a plan's WebDB preview independently of upload readiness."""
    if plan is None:
        table.setRowCount(0)
        if account is None:
            status_label.setText("MxLive account: not configured")
        else:
            _set_webdb_account_status(status_label, account, 0)
        return
    username = account.username if account is not None else getpass.getuser()
    account_id = account.account_id if account is not None else username
    records = record_builder(
        plan,
        experiment_id=experiment_id or "Pending finalization",
        protein_name=protein_name_for_record(protein_name),
        username=username,
        account_id=account_id,
    )
    _populate_webdb_table(table, records)
    if account is None:
        status_label.setText(
            f"MxLive account: not configured · {len(records)} preview records"
        )
    else:
        _set_webdb_account_status(status_label, account, len(records))


def _populate_webdb_table(table: QTableWidget, records: tuple) -> None:
    table.setRowCount(len(records))
    with filled_once(table):
        for row_index, record in enumerate(records):
            payload = record.to_payload()
            values = tuple(str(payload[column]) for column in LABWORK_COLUMNS)
            tooltip = json.dumps(payload, ensure_ascii=False, indent=2)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(tooltip)
                table.setItem(row_index, column, item)


def _set_webdb_account_status(
    label: QLabel, account: MxLiveAccount, record_count: int
) -> None:
    state = "Ready" if account.upload_ready else "Preview only"
    label.setText(
        f"MxLive account: {account.username} · API project_id: "
        f"{account.account_id} · {record_count} records · {state}"
    )
    label.setToolTip("\n".join(account.upload_blockers))
