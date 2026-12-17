"""The window: plate images, the targets picked on them, and their calibration.

The experiments those targets feed are the other half of the same window, and
live in ui/experiment_coordinator.py; ``self.experiments`` is the seam between
them.
"""

from __future__ import annotations

import argparse
import re
import os
import sys
import socket
import threading
import time
import traceback
from collections.abc import Callable
from typing import TypeVar
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone

from PyQt5.QtCore import (
    QEventLoop,
    QUrl,
    QStandardPaths,
    QStringListModel,
    QTimer,
    Qt,
    qInstallMessageHandler,
)
from PyQt5.QtGui import QColor, QDesktopServices, QKeySequence, QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QCompleter,
    QCheckBox,
    QDockWidget,
    QDialog,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QProgressDialog,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QShortcut,
    QSpinBox,
    QStyle,
    QStackedWidget,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from xtalflow.application import (
    CalibrationDetectionError,
    CalibrationImageUnreadable,
    ProjectController,
    ReviewController,
    ReviewPersistenceError,
    TargetValidationIssue,
    WellCalibrationService,
    detect_boundaries,
)
from xtalflow.application.calibration_service import DetectedBoundary
from xtalflow import APP_TITLE, APP_WINDOW_TITLE
from xtalflow.domain import (
    PLATE_FORMATS,
    CalibrationMethod,
    CrystalImage,
    ImageCalibration,
    ImageFilter,
    PlateFormat,
    PlateImages,
    plate_format_by_id,
)
from xtalflow.domain.instruments import (
    ECHO_650,
    SHIFTER_0,
    SHIFTER_1,
    SHIFTER_2,
)
from xtalflow.application.experiment_workflow import (
    WorkflowStep,
)
from xtalflow.infrastructure import (
    ImageSourceUnavailable,
    OpenCVWellDetector,
    RockMakerImageRepository,
    SQLiteReviewStore,
)
from xtalflow.infrastructure.instrument_config import (
    load_instrument_destinations,
    load_mount_commands,
    load_updates_match_plate,
)
from xtalflow.infrastructure.mirrored_database import (
    CannotTellWhichCopyIsReal,
    HomeCopyUnreadable,
    MirroredDatabase,
)
from xtalflow.infrastructure.single_instance import SingleInstanceLock
from xtalflow.infrastructure import operations_log
from xtalflow.infrastructure.mounts import (
    IMAGE_SHARE,
    LOOK_DEADLINE_SECONDS,
    MountAttempt,
    ShareReader,
    ShareState,
    mount_share,
    mount_share_as_root,
)
from xtalflow.infrastructure.examples import load_examples
from xtalflow.infrastructure.user_preferences import JsonUserPreferencesStore
from xtalflow.presentation import ProjectImageSetListModel
from xtalflow.settings import (
    ApplicationSettings,
    DEFAULT_SETTINGS,
    SITE_CONFIG_PATH,
    with_network_path_policy,
)
from xtalflow.text import bulk_confirm_question, counted, percent
from xtalflow.application.crystal_scoring import CrystalScoringService
from xtalflow.domain.crystal_score import (
    CRYSTAL_FIRST,
    WELL_ORDER,
    crystal_first_order,
    self_check,
)
from xtalflow.infrastructure.crystal_score_store import (
    CrystalScoreStoreUnavailable,
    SQLiteCrystalScoreStore,
    crystal_score_database,
)
from xtalflow.infrastructure.crystal_scorer import (
    CrystalModelUnavailable,
    OnnxCrystalScorer,
)
from xtalflow.ui.plate_map import PlateMapPanel, plate_map_cell, plate_map_cells
from xtalflow.ui.review_widgets import (
    ImageCanvas,
    ImagePathStatusLabel,
    ElidingSummaryLabel,
    StatusMessageLabel,
    ImageSetListView,
)
from xtalflow.ui.examples_panel import ExamplesPanel
from xtalflow.ui.help_button import HelpButton
from xtalflow.ui.experiment_page import ExperimentPage
from xtalflow.ui.workspace_sidebar import WorkspaceSidebar
from xtalflow.ui.mxlive_history_page import MxLiveHistoryPage
from xtalflow.ui.home_page import (
    HomePage,
    WorkspaceEntry,
)
from xtalflow.ui import theme
from xtalflow.ui.tables import filled_once
from xtalflow.ui.experiment_coordinator import ExperimentCoordinator
from xtalflow.ui.errors import IMAGE_SOURCE_ERRORS, STORE_ERRORS
from xtalflow.ui.calibration_inspector import CalibrationInspector, calibration_status
from xtalflow.ui.load_plates_dialog import (
    LoadPlatesDialog,
    LoadPlatesForm,
    PlateRequest,
    PlateSource,
    resolve_plate_sources,
)
from xtalflow.ui.plate_list import PlateCardDelegate
from xtalflow.ui.shortcuts_dialog import ShortcutsDialog


T = TypeVar("T")

# How often the panel looks at the shares again. A share drops without telling
# anyone, so often enough to notice before the next save, and rarely enough
# that a slow mount is not being asked constantly.
SHARE_CHECK_MILLISECONDS = 60_000
# How long the window waits for its first reading of the shares, before it
# opens the plate it had open last. Shorter than the usual deadline because
# the whole of startup waits on it, and long enough for a share that is
# merely slow to answer. A share still out when it ends reads as away, and
# the plate is then opened from what is already known instead of waiting on
# the share for ten seconds a read.
STARTUP_SHARE_LOOK_SECONDS = 2.0
# A read of an image that failed and took at least this long failed because
# of the share, not because of the file. A file that is not an image fails as
# soon as the decoder has read its header; a file on a share that has gone
# fails when the mount gives up, which on a soft cifs mount is ten seconds.
IMAGE_READ_IS_THE_SHARE_SECONDS = 1.0
# How long after the walk has detected a well for itself the worker stays
# out of the way. The two go through the same images in the same order and
# at the same speed, so a worker running alongside a walk that is detecting
# spends a core on the answer the walk is already working out: measured on
# the instrument, the worst step of such a walk was 217 ms against 140 ms
# with no worker at all. Short enough that a pause to look at a crystal
# starts it again, long enough that holding the arrow key down keeps it off.
WALK_IS_RACING_SECONDS = 0.5
# ... but only while the walk is going at full speed, which is what makes a
# worker a waste: at full speed the steps come as fast as the detection
# itself, about a seventh of a second apart, and the worker ends up one
# image in front of a walk moving just as quickly.
#
# A person stepping through a plate is slower than that, and standing down
# for half a second after each of their steps left the worker a fifth of a
# second to work in. Measured on the instrument at a step every 0.7 s, it
# took ten detected steps to get ahead of the walk where it had taken
# three: five to seven seconds of waiting on every fresh plate, which is
# the opposite of what detecting ahead is for.
WALK_AT_FULL_SPEED_SECONDS = 0.3


# One wording in one place: it is on a checkbox, in its tooltip, in its
# accessible name and in a status message, and the beamline reported the old
# one as not understandable even after reading the tooltip.
# "Sort by score", not "Sort by crystal score": the longer one was measured
# at the beamline as 174px against 166px of room, and cut by 8. Chosen by
# the person who uses it, from candidates that fit. The widget stops growing
# at 186px because that row is over its width budget, so this has about six
# pixels of slack and is one word away from being cut again.
CRYSTAL_ORDER_LABEL = "Sort by score"
CRYSTAL_ORDER_TOOLTIP = (
    "Shows the images the crystal model rates most likely to hold crystals "
    "first.\n"
    "Off: well order (A01a, A01b, ...). Only the order changes; every image "
    "is still shown.\n"
    "Measured on 4 plates it never trained on: half the order held 95-100% "
    "of the crystals, the first fifth only 58%. So it is worth looking at, "
    "and it is not a reason to stop early. The check below is the same "
    "measurement made on this plate, from your own marks."
)


class ViewerWindow(QMainWindow):
    """Review plate images and keep the experiments made from them in step."""

    def __init__(
        self,
        repository: RockMakerImageRepository,
        review_store: SQLiteReviewStore | None = None,
        auto_advance_target_count: int = 1,
        settings: ApplicationSettings | None = None,
        preferences_store: JsonUserPreferencesStore | None = None,
    ) -> None:
        super().__init__()
        self.repository = repository
        self.review_store = review_store
        self.settings = settings or DEFAULT_SETTINGS
        self.preferences_store = preferences_store or JsonUserPreferencesStore()
        self.user_preferences = self.preferences_store.load()
        self._global_auto_advance_target_count = (
            self.user_preferences.auto_advance_target_count
            if self.user_preferences.auto_advance_target_count is not None
            else auto_advance_target_count
        )
        self._trusted_auto_well_image_sets: set[str] = set()
        self._auto_well_opted_out_image_sets: set[str] = set()
        self.project_controller = ProjectController(
            repository,
            review_store.workspace if review_store is not None else None,
            self._global_auto_advance_target_count,
        )
        self.controller: ReviewController | None = None
        self.calibration_service: WellCalibrationService | None = None
        self.current_calibration: ImageCalibration | None = None
        self._manual_calibration_points: list[tuple[float, float]] | None = None
        self.error_log_path: Path | None = None
        # Released when this window closes; held for the session otherwise.
        self.single_instance: SingleInstanceLock | None = None
        # The share's copy of the database, kept up to date while this runs.
        self.database_mirror: MirroredDatabase | None = None
        # Hourly, so that what clears /var/tmp of month-old files never sees
        # the database this window has open, or the lock it holds, as old.
        self._keep_local_files_young = QTimer(self)
        self._keep_local_files_young.setInterval(60 * 60 * 1000)
        self._keep_local_files_young.timeout.connect(self._touch_local_files)
        # The copying runs on its own thread and cannot touch a widget, so
        # what it has to say is collected and the window comes and gets it.
        self._mirror_has_something_to_say = QTimer(self)
        self._mirror_has_something_to_say.setInterval(5000)
        self._mirror_has_something_to_say.timeout.connect(self._say_what_the_mirror_said)
        self._mirror_has_something_to_say.timeout.connect(
            self._show_how_the_share_copy_stands
        )
        self._handling_unexpected_error = False
        self._target_summary_available = True
        self._plate_map_available = True
        self._plate_map_visible_in_review = False
        # The other half of this window: the experiments and their steps.
        self.experiments = ExperimentCoordinator(self)
        self.setStyleSheet(theme.APPLICATION_STYLE_SHEET)
        self.setWindowTitle(APP_WINDOW_TITLE)
        self.setMinimumSize(1100, 700)
        self._open_at_a_width_the_row_fits()

        # Home lists what XtalFlow prepares; each experiment then walks its steps.
        self.home_page = HomePage()
        self.experiment_page = ExperimentPage()
        # A third place to stand: what MxLive holds for this account, read-only.
        self.mxlive_history_page = MxLiveHistoryPage()
        self._home_workspace_id: str | None = None
        self.select_wells_page = self._build_image_review_tab()
        self._selection_sync_timer = QTimer(self)
        self._selection_sync_timer.setSingleShot(True)
        self._selection_sync_timer.setInterval(400)
        self._selection_sync_timer.timeout.connect(self.experiments._sync_current_selection)
        # A share can go away between one save and the next, so the panel asks
        # again on its own rather than only when something has already failed.
        self._share_states: tuple[ShareState, ...] = ()
        # What the crystal classifier said about the open image set, if there
        # is a model at all. Empty is the ordinary state at a site with none.
        self._crystal_scores: dict = {}
        # The map is redrawn in parts, so it has to have been drawn whole
        # first - and for this plate, not the one before it.
        self._plate_map_drawn = False
        self._plate_map_marked_well: int | None = None
        self._crystal_scoring = None
        self._crystal_model_failed = False
        self._crystal_scoring_busy = False
        self._crystal_stop_scoring = False
        self._crystal_scoring_timer: QTimer | None = None
        self._crystal_scored_set: str | None = None
        self._crystal_failed_set: str | None = None
        self._crystal_scoring_text = ""
        # One detector and one service per lens for the open plate, rather
        # than a new one at every image: the service remembers what it has
        # detected and what it has refused, and a new one at each step
        # remembered neither.
        self.well_detector = OpenCVWellDetector()
        self._calibration_services: dict[float, WellCalibrationService] = {}
        self._calibration_prefetch_busy = False
        self._calibration_prefetch_stop = False
        self._calibration_prefetch_worker: threading.Thread | None = None
        self._calibration_prefetch_found: list[DetectedBoundary] = []
        self._calibration_prefetch_set = ""
        self._calibration_prefetch_format: PlateFormat | None = None
        # The image keys something has already decided, for the worker to
        # read from its own thread: a plain set, because it may not touch the
        # store or a window from there. Both a boundary and a refusal count,
        # and both can come from the walk as easily as from the worker.
        self._calibration_decided: set[str] = set()
        # When the walk last had to detect a well on this thread. While that
        # Set when the window is closing, which closes its database too.
        self._closing = False
        # is recent the worker stands down: see WALK_IS_RACING_SECONDS.
        self._walk_detected_at = 0.0
        # When the walk last arrived at an image, and how long it took to
        # get there, which is what says whether it is going at full speed.
        self._walk_stepped_at = 0.0
        self._walk_step_gap = float("inf")
        self._calibration_prefetch_restart = QTimer(self)
        self._calibration_prefetch_restart.setSingleShot(True)
        self._calibration_prefetch_restart.setInterval(
            int(WALK_IS_RACING_SECONDS * 1000) + 100
        )
        self._calibration_prefetch_restart.timeout.connect(
            self._prefetch_calibrations_when_free
        )
        # One poll for the life of the window rather than one per plate, for
        # the reason the share poll gives: a timer made on every plate opened
        # is never collected while the window lives, and its handler holds
        # that plate's images and everything the run found.
        self._calibration_prefetch_poll = QTimer(self)
        self._calibration_prefetch_poll.setInterval(200)
        self._calibration_prefetch_poll.timeout.connect(
            self._take_prefetched_calibrations
        )
        # Reading the project's other plates off the share, for the counts
        # beside them in the plate list: see _list_plates_when_free.
        self._plate_listing_busy = False
        self._plate_listing_stop = False
        self._plate_listing_worker: threading.Thread | None = None
        self._plate_listing_found: list = []
        self._plate_listing_poll = QTimer(self)
        self._plate_listing_poll.setInterval(200)
        self._plate_listing_poll.timeout.connect(self._take_plate_listings)
        self._share_check_busy = False
        # Set when a read of the image share failed on the share's own
        # account. See _note_the_share_failed.
        self._share_dropped = False
        # Root's password for mounting, if this site's commands need it and
        # somebody has given it. Memory only, for this window's life.
        self._root_password: str | None = None
        self._share_reader = ShareReader()
        # Everything that reads the share goes through the repository, and
        # from here on it refuses while the share is away instead of waiting
        # ten seconds a call to be told so. See image_share_is_answering.
        if self.repository.share_is_answering is None:
            self.repository.share_is_answering = self.image_share_is_answering
            self.repository.share_failed = self._note_the_share_failed
        self._share_worker: threading.Thread | None = None
        self._share_found: dict = {}
        # One poll timer for the life of the window, not one per reading: a
        # reading a minute all day is a timer and a closure a minute, and a
        # timer that deletes itself from inside its own slot leaves the
        # handler holding a wrapper whose object has gone.
        self._share_poll = QTimer(self)
        self._share_poll.setInterval(200)
        self._share_poll.timeout.connect(self._poll_share_reading)
        self._share_check_timer = QTimer(self)
        self._share_check_timer.setInterval(SHARE_CHECK_MILLISECONDS)
        self._share_check_timer.timeout.connect(self._check_shares)

        self.pages = QStackedWidget()
        self.pages.addWidget(self.home_page)
        self.pages.addWidget(self.experiment_page)
        self.pages.addWidget(self.mxlive_history_page)
        # The workspace panel runs the full height beside every page.
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        self.workspace_sidebar = WorkspaceSidebar()
        layout.setSpacing(0)
        layout.addWidget(self.workspace_sidebar)
        layout.addWidget(self.pages, 1)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        # Before the plate: opening the last project reads the share, and a
        # share that is away takes ten seconds to say so. Asked first, and
        # off this thread with a deadline, startup is bounded by the deadline
        # whatever the share is doing.
        self._look_at_shares_once()
        self._build_target_summary_dock()
        self._build_status_bar()
        self._connect_signals()
        self._update_navigation()
        self._initialize_projects()
        self.set_workspace_panel_visible(self.user_preferences.workspace_panel_visible)
        self.set_position_numbers_visible(
            self.user_preferences.position_numbers_visible
        )
        self.experiments.show_home()
        self.experiments._show_planning_migration_status()
        self._check_shares()
        self._share_check_timer.start()

    # -- Layout -----------------------------------------------------------------

    def _build_image_review_tab(self) -> QWidget:
        # Plates: loaded a few times per session, so they sit to the side.
        plates_title = QLabel("Plates")
        plates_title.setObjectName("PrimaryHeading")
        self.add_plates_button = QToolButton()
        self.add_plates_button.setText("+")
        self.add_plates_button.setToolTip("Load Plates…")
        self.add_plates_button.setAccessibleName("Load plates")
        self.plate_filter_input = QLineEdit()
        self.plate_filter_input.setPlaceholderText("Find plate…")
        self.plate_filter_input.setClearButtonEnabled(True)
        # A plate belongs to the workspace, so every experiment in it lists
        # every plate - and a workspace here holds thirty or more. This
        # narrows the list to the ones the open experiment has worked on.
        self.plate_scope_input = QComboBox()
        self.plate_scope_input.addItem("All plates", False)
        self.plate_scope_input.addItem("Wells selected here", True)
        self.plate_scope_input.setToolTip(
            "An experiment keeps no plates of its own: a plate belongs to the "
            "workspace, and every experiment in it sees all of them.\n\n"
            "\"Wells selected here\" lists only the plates this experiment has "
            "selected a well on, plus the plate open now. A new experiment has "
            "selected none, so it sees the plate it opened on and nothing else."
        )
        self.plate_scope_input.setCurrentIndex(
            1 if self.user_preferences.plate_list_shows_experiment_only else 0
        )
        self.image_set_list = ImageSetListView()
        self.image_set_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.image_set_model = ProjectImageSetListModel(self._target_count_for_image_set)
        self.image_set_list.setModel(self.image_set_model)
        self.image_set_list.setItemDelegate(PlateCardDelegate(self.image_set_list))
        self.image_set_list.setToolTip(
            "Click to open · ↑/↓ switch plates · right-click to reorder, "
            "change format, or remove"
        )
        plates_header = QHBoxLayout()
        plates_header.addWidget(plates_title)
        plates_header.addStretch()
        plates_header.addWidget(self.add_plates_button)
        plates_layout = QVBoxLayout()
        plates_layout.setContentsMargins(0, 0, 0, 0)
        plates_layout.addLayout(plates_header)
        plates_layout.addWidget(self.plate_filter_input)
        plates_layout.addWidget(self.plate_scope_input)
        plates_layout.addWidget(self.image_set_list, 1)
        plates_panel = QWidget()
        plates_panel.setMinimumWidth(200)
        plates_panel.setLayout(plates_layout)

        # Navigation above the image: repeated hundreds of times per session.
        self.navigation_label = QLabel("No image set loaded")
        self.navigation_label.setObjectName("PrimaryHeading")
        self.position_label = QLabel()
        self.position_label.setObjectName("Muted")
        self.crystal_first_input = QCheckBox(CRYSTAL_ORDER_LABEL)
        # Reserve the width of the attention form now. The box grows by the
        # mark when a plate's order turns out wrong, and that is the moment
        # its own sentence matters most - not the moment to start competing
        # for room with everything beside it.
        # Asked of the widget rather than added up from font metrics and
        # style hints: the first attempt did that arithmetic and came out
        # 9px short, because a check box's width is not the sum of the parts
        # anyone thinks to name.
        self.crystal_first_input.setText(
            f"{theme.SYMBOL_ATTENTION} {CRYSTAL_ORDER_LABEL}"
        )
        self.crystal_first_input.setMinimumWidth(
            self.crystal_first_input.sizeHint().width()
        )
        self.crystal_first_input.setText(CRYSTAL_ORDER_LABEL)
        self.crystal_first_input.setToolTip(CRYSTAL_ORDER_TOOLTIP)
        self.crystal_first_input.setAccessibleName(CRYSTAL_ORDER_LABEL)
        # No model configured means the whole feature is absent, not greyed out.
        self.crystal_first_input.setVisible(self.settings.crystal_model_path is not None)
        self.image_filter_input = QComboBox()
        self.image_filter_input.addItem("All images", ImageFilter.ALL)
        self.image_filter_input.addItem("With targets", ImageFilter.WITH_TARGETS)
        self.image_filter_input.addItem("Reviewed, no targets", ImageFilter.WITHOUT_TARGETS)
        self.image_filter_input.addItem("Unreviewed", ImageFilter.UNREVIEWED)
        self.image_filter_input.setAccessibleName("Image filter")
        self.well_input = QLineEdit()
        self.well_input.setMaximumWidth(90)
        # And a floor. Squeezed to 39px it showed "1a" for "A01a" - a well
        # address with its row and column eaten, which reads as a different
        # well rather than as a truncation.
        self.well_input.setMinimumWidth(72)
        self.well_input.setPlaceholderText("A01a")
        self.well_input.setAccessibleName("Well address")
        self.well_input.setToolTip(
            "Enter a subwell address and press Enter · Esc restores the current well"
        )
        self.well_completion_model = QStringListModel(self)
        self.well_completer = QCompleter(self.well_completion_model, self)
        self.well_completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.well_completer.setCompletionMode(QCompleter.PopupCompletion)
        self.well_input.setCompleter(self.well_completer)
        self._well_escape_shortcut = QShortcut(QKeySequence("Escape"), self.well_input)
        self._well_escape_shortcut.setContext(Qt.WidgetShortcut)
        self._well_escape_shortcut.activated.connect(self._restore_current_well_address)
        self._well_destinations: dict[str, tuple[str, int]] = {}
        self._current_well_address = ""
        # Set when auto-advance held for an unconfirmed boundary; confirming
        # the boundary then moves on in its place.
        self._advance_once_confirmed = False
        self._refreshing_target_summary = False
        self.previous_button = QPushButton("◀")
        self.previous_button.setFixedWidth(36)
        self.previous_button.setToolTip("Previous image (←)")
        self.previous_button.setAccessibleName("Previous image")
        self.next_button = QPushButton("▶")
        self.next_button.setFixedWidth(36)
        self.next_button.setToolTip("Next image (→)")
        self.next_button.setAccessibleName("Next image")
        self.review_summary_label = ElidingSummaryLabel()
        self.review_summary_label.setObjectName("Muted")
        # It still gives way before a control does - it takes what the row
        # has left and no more. What changed is that it now says so, with
        # an ellipsis, instead of being handed zero width and drawing
        # nothing at all, which is what the bare Ignored policy did for the
        # life of the program.
        self.review_summary_label.setSizePolicy(
            QSizePolicy.Ignored, self.review_summary_label.sizePolicy().verticalPolicy()
        )
        self.examples_button = QToolButton()
        self.examples_button.setText("Examples")
        self.examples_button.setToolTip("Lab-approved examples of where to place positions")
        self.shortcuts_button = HelpButton(
            "Click a crystal to place a soaking position, right-click to remove it.\n"
            "← → wells · ↑ ↓ plates · Space+drag pan · 0 fit · ? all shortcuts"
        )

        # How far this well has come, and the count that moves to the next one:
        # the setting is the denominator, so it is read while the work happens
        # rather than being felt only when the view jumps.
        self.well_progress_label = QLabel("This well · 0 of")
        # Reserved for two digits, so the arrows beside it do not shift when
        # a well goes from 9 positions to 10.
        self.well_progress_label.setText("This well · 00 of")
        self.well_progress_label.setMinimumWidth(
            self.well_progress_label.sizeHint().width()
        )
        self.well_progress_label.setText("This well · 0 of")
        self.well_progress_label.setObjectName("Muted")
        self.auto_advance_input = QSpinBox()
        self.auto_advance_input.setRange(1, 100)
        self.auto_advance_input.setValue(self._global_auto_advance_target_count)
        self.auto_advance_input.setFixedWidth(58)
        self.auto_advance_input.setAccessibleName("Positions before the next well")
        self.auto_advance_input.setToolTip(
            "Move to the next well after this many positions. You can always move "
            "on with fewer; this is not a required count."
        )

        # Two rows, because one cannot hold this. Measured at 1920x1080 on
        # the step: the row wants 1251px and gets 1402 with both docks shut,
        # 991 with Selected wells open and 965 with both - so the moment a
        # dock opens it is 260px short and everything in it is squeezed.
        # The beamline had already been living with the consequence: the
        # image filter had exactly zero pixels of slack, and the summary
        # label below was never drawn at all.
        #
        # Row one is what you are looking at, and the panels that show more
        # of it. Everything here changes length with the data - the plate's
        # name, the position, the summary - so it is kept away from the
        # controls that get cut, and the summary takes whatever is left.
        navigation = QHBoxLayout()
        navigation.setSpacing(theme.SPACING_M)
        navigation.addWidget(self.navigation_label)
        navigation.addWidget(self.position_label)
        navigation.addWidget(self.review_summary_label, 1)
        navigation.addSpacing(theme.SPACING_L)
        self.target_summary_button = QPushButton("Selected wells")
        self.target_summary_button.setCheckable(True)
        self.target_summary_button.setToolTip(
            "Show or hide this experiment's selected wells and their warnings (Ctrl+Shift+T)"
        )
        navigation.addWidget(self.target_summary_button)
        self.plate_map_button = QPushButton("Plate map")
        self.plate_map_button.setCheckable(True)
        self.plate_map_button.setToolTip(
            "Show or hide the plate at a glance (Ctrl+Shift+M)"
        )
        # Without a crystal model there is nothing for it to show, so it is
        # not there at all rather than present and empty.
        self.plate_map_button.setVisible(self.settings.crystal_model_path is not None)
        navigation.addWidget(self.plate_map_button)

        # Row two is the walk: how you move and what you are moving through.
        # Nothing in it changes width with the data, so what it needs is a
        # constant and a test can hold it there. Left-aligned, so the arrows
        # stop moving across the window when a dock opens.
        walk = QHBoxLayout()
        walk.setSpacing(theme.SPACING_M)
        walk.addWidget(self.previous_button)
        walk.addWidget(self.next_button)
        walk.addWidget(self.well_progress_label)
        walk.addWidget(self.auto_advance_input)
        walk.addSpacing(theme.SPACING_M)
        well_label = QLabel("Well")
        well_label.setObjectName("Muted")
        walk.addWidget(well_label)
        walk.addWidget(self.well_input)
        walk.addWidget(self.image_filter_input)
        # Filter and sort decide what the arrows mean, so they travel with
        # them rather than with the heading.
        walk.addWidget(self.crystal_first_input)
        walk.addStretch(1)

        navigation_rows = QVBoxLayout()
        navigation_rows.setContentsMargins(0, 0, 0, 0)
        navigation_rows.setSpacing(theme.SPACING_S)
        navigation_rows.addLayout(navigation)
        navigation_rows.addLayout(walk)

        self.image_canvas = ImageCanvas()
        self.image_canvas.setAccessibleName("Crystal image")
        self.review_hint = QLabel(
            "Click to place a soaking position · right-click to remove\n"
            "← → images   ↑ ↓ plates   ? all shortcuts",
            self.image_canvas,
        )
        self.review_hint.setStyleSheet(
            "background: rgba(20, 20, 20, 215); color: white; border-radius: 6px; "
            "padding: 8px 12px;"
        )
        self.review_hint.move(theme.SPACING_L, theme.SPACING_L)
        self.review_hint.hide()
        self._review_hint_timer = QTimer(self)
        self._review_hint_timer.setSingleShot(True)
        self._review_hint_timer.setInterval(12000)
        self._review_hint_timer.timeout.connect(self.review_hint.hide)
        self.empty_state = QWidget()
        empty_title = QLabel("Load plates")
        empty_title.setObjectName("PrimaryHeading")
        self.load_plates_form = LoadPlatesForm(self.repository, PLATE_FORMATS)
        empty_layout = QVBoxLayout()
        empty_layout.addStretch()
        empty_layout.addWidget(empty_title, 0, Qt.AlignHCenter)
        empty_layout.addWidget(self.load_plates_form, 0, Qt.AlignHCenter)
        empty_layout.addWidget(self.load_plates_form.load_button, 0, Qt.AlignHCenter)
        empty_layout.addStretch()
        self.empty_state.setLayout(empty_layout)
        self.image_stack = QStackedWidget()
        self.image_stack.addWidget(self.empty_state)
        self.image_stack.addWidget(self.image_canvas)

        # Below the image: display and well-boundary adjustments.
        self.zoom_out_button = QToolButton()
        self.zoom_out_button.setText("−")
        self.zoom_out_button.setToolTip("Zoom out (−)")
        self.zoom_out_button.setAccessibleName("Zoom out")
        self.zoom_label = QLabel("100%")
        self.zoom_label.setMinimumWidth(44)
        self.zoom_label.setAlignment(Qt.AlignCenter)
        self.zoom_in_button = QToolButton()
        self.zoom_in_button.setText("+")
        self.zoom_in_button.setToolTip("Zoom in (+)")
        self.zoom_in_button.setAccessibleName("Zoom in")
        self.fit_button = QPushButton("Fit")
        self.fit_button.setToolTip("Fit image to window (0)")
        self.fit_button.setAccessibleName("Fit image")
        # This clips at "auto, outl" with the panels open, which the
        # beamline found by looking at a photograph of the window. The
        # eliding label fixes the clipping and costs the plate list 40px,
        # because its larger hint changes how the splitter divides the row
        # - so the sentence gets its ending back and the plate names lose
        # theirs. That trade has not been put to anyone who looks at this
        # screen for a living, and it is theirs to make, so this stays the
        # plain label it has always been until they have made it.
        self.calibration_label = QLabel("Well boundary: not loaded")
        self.calibration_label.setAccessibleName("Well calibration status")
        self.calibration_accept_inline_button = QPushButton("Accept")
        self.calibration_accept_inline_button.setToolTip("Accept the detected well boundary")
        self.calibration_accept_inline_button.hide()
        self.calibration_adjust_button = QPushButton("Adjust…")
        self.calibration_adjust_button.setToolTip("Well calibration details and actions")
        self.calibration_inspector = CalibrationInspector(self)
        self.auto_calibration_button = self.calibration_inspector.detect_button
        self.manual_calibration_button = self.calibration_inspector.manual_button
        self.accept_calibration_button = self.calibration_inspector.accept_button
        self.auto_confirm_plate_checkbox = self.calibration_inspector.auto_accept_checkbox
        self.auto_confirm_confidence_input = self.calibration_inspector.minimum_score_input
        self.auto_confirm_confidence_input.setValue(
            self.user_preferences.auto_confirm_confidence_percent
        )
        self.auto_confirm_confidence_input.setToolTip(
            f"Saved per user in {self.preferences_store.path}"
        )
        display_row = QHBoxLayout()
        display_row.setSpacing(theme.SPACING_S)
        display_row.addWidget(self.zoom_out_button)
        display_row.addWidget(self.zoom_label)
        display_row.addWidget(self.zoom_in_button)
        display_row.addWidget(self.fit_button)
        display_row.addStretch()
        display_row.addWidget(self.calibration_label)
        display_row.addWidget(self.calibration_accept_inline_button)
        display_row.addWidget(self.calibration_adjust_button)
        display_row.addSpacing(theme.SPACING_L)
        display_row.addWidget(self.examples_button)
        display_row.addWidget(self.shortcuts_button)

        viewer_layout = QVBoxLayout()
        viewer_layout.setContentsMargins(0, 0, 0, 0)
        viewer_layout.setSpacing(theme.SPACING_M)
        viewer_layout.addLayout(navigation_rows)
        viewer_layout.addWidget(self.image_stack, 1)
        viewer_layout.addLayout(display_row)
        viewer_panel = QWidget()
        viewer_panel.setLayout(viewer_layout)

        self.review_splitter = QSplitter(Qt.Horizontal)
        self.review_splitter.addWidget(plates_panel)
        self.review_splitter.addWidget(viewer_panel)
        self.review_splitter.setCollapsible(0, True)
        self.review_splitter.setCollapsible(1, False)
        self.review_splitter.setStretchFactor(1, 1)
        self.review_splitter.setSizes([240, 1100])

        review_layout = QVBoxLayout()
        review_layout.setContentsMargins(0, 0, 0, 0)
        review_layout.addWidget(self.review_splitter, 1)
        review_tab = QWidget()
        review_tab.setLayout(review_layout)
        return review_tab

    def _build_target_summary_dock(self) -> None:
        self.target_summary_table = QTableWidget(0, 6)
        self.target_summary_table.setHorizontalHeaderLabels(
            ("Plate", "Well", "Boundary", "Positions", "Outside", "Status")
        )
        self.target_summary_table.setAccessibleName("Selected wells")
        self.target_summary_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.target_summary_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.target_summary_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.target_summary_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.target_summary_table.verticalHeader().setVisible(False)
        self.target_summary_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents
        )
        self.target_summary_table.horizontalHeader().setStretchLastSection(True)
        self.target_summary_status_label = QLabel("No wells selected")
        self.target_summary_status_label.setObjectName("Muted")
        self.target_summary_filter = QComboBox()
        self.target_summary_filter.addItem("All wells", "all")
        self.target_summary_filter.addItem("Needs attention", "warnings")
        self.target_summary_filter.setAccessibleName("Summary filter")
        target_summary_controls = QHBoxLayout()
        target_summary_controls.addWidget(self.target_summary_status_label, 1)
        target_summary_controls.addWidget(self.target_summary_filter)
        self.remove_targets_button = QPushButton("Delete well positions")
        self.remove_targets_button.setToolTip(
            "Delete every soaking position in the selected wells (Delete)"
        )
        self.remove_targets_button.setEnabled(False)
        self.accept_valid_auto_wells_button = QPushButton("Confirm detected boundaries")
        self.accept_valid_auto_wells_button.setToolTip(
            "Confirm every detected well boundary that scored at or above the "
            "minimum score, and is waiting on nothing else"
        )
        # Nothing has been counted yet. Enabled, it was a button offering to
        # confirm an unsaid number of wells, which did nothing when pressed.
        self.accept_valid_auto_wells_button.setEnabled(False)
        target_summary_layout = QVBoxLayout()
        target_summary_layout.setContentsMargins(0, 0, 0, 0)
        target_summary_layout.addLayout(target_summary_controls)
        target_summary_layout.addWidget(self.target_summary_table, 1)
        target_summary_actions = QHBoxLayout()
        target_summary_actions.addWidget(self.accept_valid_auto_wells_button)
        target_summary_actions.addWidget(self.remove_targets_button)
        target_summary_layout.addLayout(target_summary_actions)
        target_summary_panel = QWidget()
        target_summary_panel.setLayout(target_summary_layout)
        # Shown only while selecting wells; Review shows the plan's own table.
        self.target_summary_dock = QDockWidget("Selected wells", self)
        self._target_summary_visible_in_review = False
        self.target_summary_dock.setObjectName("target_summary_dock")
        self.target_summary_dock.setAllowedAreas(Qt.RightDockWidgetArea | Qt.LeftDockWidgetArea)
        self.target_summary_dock.setWidget(target_summary_panel)
        self.addDockWidget(Qt.RightDockWidgetArea, self.target_summary_dock)
        self.target_summary_dock.hide()
        self._build_plate_map_dock()
        # Owned by the window, not by a menu bar. The bar was the one piece
        # of chrome this program never themed, and on CentOS it is a grey
        # strip across the top of a window whose every other edge is ours;
        # on a Mac it is in the system bar, which is why nobody building
        # this had seen it. Both menus now open from one Settings row at the
        # foot of the sidebar, and keep their contents exactly as they were.
        self.view_menu = QMenu("View", self)
        self.target_summary_action = self.target_summary_dock.toggleViewAction()
        self.target_summary_action.setText("Selected Wells")
        self.target_summary_action.setShortcut(QKeySequence("Ctrl+Shift+T"))
        self.view_menu.addAction(self.target_summary_action)
        if self.settings.crystal_model_path is not None:
            self.plate_map_action = self.plate_map_dock.toggleViewAction()
            self.plate_map_action.setText("Plate Map")
            self.plate_map_action.setShortcut(QKeySequence("Ctrl+Shift+M"))
            self.view_menu.addAction(self.plate_map_action)
            self.plate_map_button.toggled.connect(self.plate_map_dock.setVisible)
            self.plate_map_dock.visibilityChanged.connect(
                self.plate_map_button.setChecked
            )
            self.plate_map_dock.visibilityChanged.connect(
                lambda visible: self._refresh_plate_map() if visible else None
            )
        # Small screens can give the plate list's width to the image.
        self.plates_panel_action = self.view_menu.addAction("Plate List")
        self.plates_panel_action.setCheckable(True)
        self.plates_panel_action.setChecked(True)
        self.plates_panel_action.setShortcut(QKeySequence("Ctrl+Shift+P"))
        self.plates_panel_action.toggled.connect(self.review_splitter.widget(0).setVisible)
        # People who want the full width hide the workspace panel; the choice is remembered.
        self.workspace_panel_action = self.view_menu.addAction("Workspace Panel")
        self.workspace_panel_action.setCheckable(True)
        self.workspace_panel_action.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.workspace_panel_action.toggled.connect(self.set_workspace_panel_visible)
        # Off to begin with, because the number is only wanted while checking
        # a worksheet against a plate; the rest of the time it is ink over the
        # crystal being looked at. Asked for this way by the operator after
        # seeing it always on.
        self.position_numbers_action = self.view_menu.addAction("Position Numbers")
        self.position_numbers_action.setCheckable(True)
        self.position_numbers_action.setChecked(
            self.user_preferences.position_numbers_visible
        )
        self.position_numbers_action.setShortcut(QKeySequence("Ctrl+Shift+N"))
        self.position_numbers_action.toggled.connect(self.set_position_numbers_visible)
        self.help_menu = QMenu("Help", self)
        self.shortcuts_action = self.help_menu.addAction("Keyboard Shortcuts")
        self.shortcuts_action.setShortcut(QKeySequence("?"))
        self.shortcuts_action.triggered.connect(self.show_shortcuts)
        self.diagnostics_action = self.help_menu.addAction("Copy Diagnostics")
        self.diagnostics_action.triggered.connect(self.copy_diagnostics)
        self.log_folder_action = self.help_menu.addAction("Open Log Folder")
        self.log_folder_action.triggered.connect(self.open_log_folder)
        # A QAction's shortcut only fires while the widget holding it is
        # visible, and a menu bar was that widget. Measured: an action merely
        # parented to the window does nothing, and so does one in a menu with
        # no visible host - including a menu on a button inside a hidden
        # sidebar. Ctrl+Shift+S is how a hidden sidebar is brought back, so
        # losing it would shut the door this pattern exists to keep open.
        # Adding them here makes every shortcut the window's own, reachable
        # wherever the menus happen to live.
        for menu in (self.view_menu, self.help_menu):
            for action in menu.actions():
                self.addAction(action)
        # One menu behind one button. View first, because that is what gets
        # opened while working; Help below a rule, because Copy Diagnostics
        # is hunted for under pressure and wants a settled place rather than
        # a short list. Both menus are kept as they are so that everything
        # acting on their actions - the step gating, the absent plate map -
        # goes on working untouched.
        self.settings_menu = QMenu(self)
        self.settings_menu.addActions(self.view_menu.actions())
        self.settings_menu.addSeparator()
        self.settings_menu.addActions(self.help_menu.actions())
        # Attached, with the arrow hidden in the stylesheet. It was popped by
        # hand for a while, on the belief that popup() flips above a button
        # with no room below it. It does not: it slides up only as far as the
        # screen edge forces, which at the foot of a window puts the menu
        # over the row that opened it - and a second click at the same point
        # then lands on an item. Measured as "flipping" only because the
        # offscreen screen is 800x600 and the button was off it.
        self.workspace_sidebar.settings_button.setMenu(self.settings_menu)

    def copy_diagnostics(self) -> None:
        """Put on the clipboard what a report needs, and nothing private.

        A report that says "it did not work this morning" cannot be acted
        on. This is the build, the profile, the settings that change what
        the program does, the shares as last read, and the end of the log -
        which is what somebody would otherwise be asked to find and paste
        by hand, badly, under time pressure.
        """
        lines = [
            f"{APP_WINDOW_TITLE} ({operations_log.commit_hash()})",
            f"profile {os.environ.get('XTALFLOW_SETTINGS') or 'development'}",
            f"log {operations_log.log_directory() or 'none'}",
            self._window_size_line(),
            "",
            "shares as last read:",
        ]
        for state in self._share_states:
            lines.append(
                f"  {state.key} mounted={state.mounted} exists={state.exists} "
                f"{state.path} {state.detail}"
            )
        lines.append("")
        lines.append("last of the log:")
        files = operations_log.log_files()
        if not files:
            lines.append("  (no log was opened)")
        else:
            try:
                tail = files[0].read_text(encoding="utf-8").splitlines()[-80:]
                lines.extend(f"  {line}" for line in tail)
            except OSError as error:
                lines.append(f"  (the log could not be read: {error})")
        QApplication.clipboard().setText("\n".join(lines))
        self.status_message_label.show_message("Diagnostics copied", 4000)

    def _open_at_a_width_the_row_fits(self) -> None:
        """Open wide enough for the Select wells row to be readable.

        It used to open at a flat 1440x900, which on the beamline's 2560-wide
        screen is a window two thirds the size of the display showing cut-off
        text. Measured there at 1440: that row wants 1520px and is given 846,
        so the image filter had 49px for a label needing 78 and showed none
        of its four options. Nothing was remembered either, so a window made
        bigger by hand came back small the next morning.

        1920x1080 is where the row last measured whole. Clamped to what the
        screen actually offers, less a margin, so a smaller display gets a
        window that fits it rather than one pushed off its own edges - and
        the minimum above still wins on a very small screen, where this row
        needs folding rather than widening.
        """
        width, height = 1920, 1080
        screen = QApplication.primaryScreen()
        if screen is not None:
            usable = screen.availableGeometry()
            width = min(width, usable.width() - 80)
            height = min(height, usable.height() - 80)
        self.resize(max(width, 1100), max(height, 700))

    def _window_size_line(self) -> str:
        """How big the window is, and on what.

        Added because a report that text was cut off cost a resolution hunt
        through Xorg logs on another machine, which gave the console's mode
        and not the size of the window the person was looking at - and those
        differ whenever somebody is connected remotely. Every label in this
        program is laid out in pixels, so the width is the first thing worth
        knowing and was the one thing a report could not say.
        """
        screen = QApplication.primaryScreen()
        if screen is None:
            return f"window {self.width()}x{self.height()} · screen unknown"
        available = screen.availableGeometry()
        state = "maximised" if self.isMaximized() else "windowed"
        return (
            f"window {self.width()}x{self.height()} {state} · "
            f"screen {available.width()}x{available.height()} · "
            f"{screen.logicalDotsPerInch():.0f} dpi · "
            f"ratio {screen.devicePixelRatio():g} · "
            f"font {self.font().family()} {self.font().pointSize()}pt"
        )

    def open_log_folder(self) -> None:
        """Show the folder the log is in, or say there is none."""
        directory = operations_log.log_directory()
        if directory is None:
            QMessageBox.information(
                self,
                "No log folder",
                "No operations log was opened, so there is no folder to show. "
                "Copy Diagnostics still works and says why.",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _build_status_bar(self) -> None:
        self.status_message_label = StatusMessageLabel()
        self.save_status_label = QLabel("Not loaded")
        # Empty and hidden until the share has actually fallen behind. A
        # label that is always there is a label nobody reads, and the
        # ordinary state - a copy every ten seconds, each taking
        # milliseconds - is not worth a word.
        self.share_copy_status = QLabel("")
        self.share_copy_status.hide()
        self.image_path_status = ImagePathStatusLabel()
        self.statusBar().addWidget(self.save_status_label)
        self.statusBar().addWidget(self.share_copy_status)
        self.statusBar().addWidget(self.status_message_label)
        self.statusBar().addPermanentWidget(self.image_path_status, 1)
        self.statusBar().show()

    def _connect_signals(self) -> None:
        self.add_plates_button.clicked.connect(self.open_load_plates_dialog)
        self.load_plates_form.submitted.connect(self._load_plates_from_form)
        self.examples_button.clicked.connect(self.show_examples)
        self.workspace_sidebar.start_requested.connect(self.experiments.start_experiment_choice)
        self.workspace_sidebar.share_check_requested.connect(self._share_pressed)
        self.home_page.resume_requested.connect(self.experiments.resume_experiment)
        self.home_page.delete_requested.connect(self.experiments.delete_experiment)
        self.experiment_page.home_requested.connect(self.experiments.show_home)
        self.experiment_page.delete_requested.connect(self.experiments.delete_current_experiment)
        self.experiment_page.back_requested.connect(self.experiments._go_back)
        self.experiment_page.primary_requested.connect(self.experiments._primary_action)
        self.experiment_page.stepper.step_selected.connect(self.experiments.go_to_step)
        self.plate_filter_input.textChanged.connect(self._filter_plate_list)
        self.plate_scope_input.currentIndexChanged.connect(self._change_plate_scope)
        self.target_summary_button.toggled.connect(self.target_summary_dock.setVisible)
        self.target_summary_dock.visibilityChanged.connect(
            self._target_summary_visibility_changed
        )
        self.target_summary_table.currentCellChanged.connect(
            self._target_summary_current_cell_changed
        )
        self.target_summary_table.customContextMenuRequested.connect(
            self._show_target_summary_context_menu
        )
        self.remove_targets_button.clicked.connect(self._remove_selected_targets)
        self.accept_valid_auto_wells_button.clicked.connect(self._accept_valid_auto_wells)
        self.target_summary_filter.currentIndexChanged.connect(self._refresh_target_summary)
        self.target_summary_table.itemSelectionChanged.connect(
            self._update_delete_selected_button
        )
        for key in ("Delete", "Backspace"):
            shortcut = QShortcut(QKeySequence(key), self.target_summary_table)
            shortcut.setContext(Qt.WidgetShortcut)
            shortcut.activated.connect(self._remove_selected_targets)
        sidebar = self.workspace_sidebar
        sidebar.workspace_selected.connect(self._select_home_workspace)
        sidebar.create_workspace_requested.connect(self.create_workspace)
        sidebar.rename_workspace_requested.connect(self.rename_workspace)
        sidebar.hide_workspace_requested.connect(self.hide_workspace)
        sidebar.restore_workspace_requested.connect(self.restore_workspace)
        sidebar.collapse_requested.connect(lambda: self.set_workspace_panel_visible(False))
        sidebar.history_requested.connect(self.experiments.show_mxlive_history)
        self.mxlive_history_page.refresh_requested.connect(
            self.experiments.refresh_mxlive_history
        )
        self.mxlive_history_page.earlier_years_requested.connect(
            self.experiments.load_earlier_mxlive_history
        )
        self.mxlive_history_page.show_panel_requested.connect(
            lambda: self.set_workspace_panel_visible(True)
        )
        self.home_page.rename_workspace_requested.connect(self._edit_workspace_name)
        self.home_page.hide_workspace_requested.connect(self.hide_workspace)
        self.home_page.show_panel_requested.connect(
            lambda: self.set_workspace_panel_visible(True)
        )
        self.experiment_page.show_panel_requested.connect(
            lambda: self.set_workspace_panel_visible(True)
        )
        self.image_set_list.clicked.connect(self._image_set_selected)
        self.image_set_list.customContextMenuRequested.connect(
            self._show_image_set_context_menu
        )
        self.previous_button.clicked.connect(self.show_previous)
        self.next_button.clicked.connect(self.show_next)
        self.fit_button.clicked.connect(self.image_canvas.fit_image)
        self.zoom_in_button.clicked.connect(self.image_canvas.zoom_in)
        self.zoom_out_button.clicked.connect(self.image_canvas.zoom_out)
        self.image_canvas.zoom_changed.connect(self._update_zoom_label)
        self.image_canvas.image_clicked.connect(self._handle_image_click)
        self.image_canvas.previous_requested.connect(self.show_previous)
        self.image_canvas.next_requested.connect(self.show_next)
        for source in (self.image_canvas, self.image_set_list):
            source.previous_plate_requested.connect(
                lambda: self._switch_active_image_set(-1)
            )
            source.next_plate_requested.connect(lambda: self._switch_active_image_set(1))
        self.auto_advance_input.valueChanged.connect(self._change_auto_advance_target_count)
        self.calibration_adjust_button.clicked.connect(self._open_calibration_inspector)
        self.calibration_accept_inline_button.clicked.connect(
            self._accept_current_calibration
        )
        self.auto_calibration_button.clicked.connect(self._auto_detect_calibration)
        self.accept_calibration_button.clicked.connect(self._accept_current_calibration)
        self.manual_calibration_button.clicked.connect(self._start_manual_calibration)
        self.auto_confirm_plate_checkbox.toggled.connect(
            self._toggle_auto_confirm_for_active_plate
        )
        self.auto_confirm_confidence_input.valueChanged.connect(
            self._change_auto_confirm_confidence
        )
        self.image_filter_input.currentIndexChanged.connect(self._change_image_filter)
        self.crystal_first_input.toggled.connect(self._crystal_first_toggled)
        self.well_input.returnPressed.connect(self._go_to_entered_well)
        self.well_input.editingFinished.connect(self._go_to_entered_well)
        focus_well = QShortcut(QKeySequence("Ctrl+L"), self)
        focus_well.activated.connect(self._focus_well_input)
        self.image_canvas.cancel_requested.connect(
            self._cancel_manual_calibration_from_keyboard
        )

    def show_examples(self) -> None:
        directory = self.settings.examples_directory
        panel = ExamplesPanel(load_examples(directory), directory, self)
        panel.setAttribute(Qt.WA_DeleteOnClose)
        panel.show()
        self.examples_panel = panel

    def show_shortcuts(self) -> None:
        ShortcutsDialog(self).exec_()

    def _cancel_manual_calibration_from_keyboard(self) -> None:
        if self._manual_calibration_points is not None:
            self._cancel_manual_calibration()
            self.status_message_label.show_message("Well calibration cancelled", 3000)

    def _show_review_hint_once(self) -> None:
        if self.user_preferences.review_hint_shown:
            return
        self.review_hint.adjustSize()
        self.review_hint.show()
        self.review_hint.raise_()
        self._review_hint_timer.start()
        preferences = replace(self.user_preferences, review_hint_shown=True)
        try:
            self.preferences_store.save(preferences)
        except OSError:
            return
        self.user_preferences = preferences

    def _focus_well_input(self) -> None:
        if self.experiments.current_editor is None or self.pages.currentWidget() is not self.experiment_page:
            return
        if self.experiments._current_step is not WorkflowStep.SELECT_WELLS:
            self.experiments.go_to_step(WorkflowStep.SELECT_WELLS)
        self.well_input.setFocus(Qt.ShortcutFocusReason)
        self.well_input.selectAll()



    # -- Experiments ------------------------------------------------------------

































































    def _initialize_projects(self) -> None:
        unavailable: Exception | None = None
        visible = self.project_controller.visible_projects
        if visible:
            project_ids = {project.id for project in visible}
            project_id = self.project_controller.last_open_project_id
            if project_id not in project_ids:
                project_id = visible[0].id
            try:
                self.project_controller.open_project(project_id)
            except IMAGE_SOURCE_ERRORS as error:
                # Start without images so the user can retry or switch workspace.
                unavailable = error
        else:
            self.project_controller.create_project("Untitled Workspace")
        try:
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            # The plate was listed from the cache and its image was not
            # there. Same ending as a listing that could not be read.
            unavailable = unavailable or error
        if unavailable is not None:
            self._show_images_unavailable(unavailable)

    def _show_active_review_without_images(self, error: Exception) -> None:
        """Take up the review and say its images cannot be read.

        Taking it up may fail the same way, and the second failure is the
        first one over again rather than news.
        """
        try:
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS:
            pass
        self._show_images_unavailable(error)

    def _show_images_unavailable(self, error: Exception) -> None:
        self.navigation_label.setText("Images unavailable")
        self.review_summary_label.setText(
            f"Images unavailable: {error} · select the plate again to retry"
        )
        self.status_message_label.show_message(f"Images unavailable: {error}")

    def _target_summary_visibility_changed(self, visible: bool) -> None:
        # The dock takes space from the image instead of resizing the window.
        self.target_summary_button.blockSignals(True)
        self.target_summary_button.setChecked(visible)
        self.target_summary_button.blockSignals(False)
        if visible:
            self._refresh_target_summary()

    # -- Workspaces ---------------------------------------------------------------

    def _select_home_workspace(self, workspace_id: str | None) -> None:
        """Show one folder's experiments; new experiments are created in it.

        From wherever the window is. Only a move away from the experiment
        page used to be handled, so clicking a workspace while MxLive
        history was open selected the folder and then left the person on
        the history page - with the list they had just asked for hidden
        behind it. show_home only leaves an experiment when there is one to
        leave, so asking it from any other page is safe.
        """
        if self.pages.currentWidget() is not self.home_page:
            self.experiments.show_home()
        self._home_workspace_id = workspace_id
        self._refresh_home_workspaces()

    def set_workspace_panel_visible(self, visible: bool) -> None:
        self.workspace_sidebar.setVisible(visible)
        self.home_page.panel_button.setVisible(not visible)
        self.experiment_page.panel_button.setVisible(not visible)
        self.mxlive_history_page.panel_button.setVisible(not visible)
        self.workspace_panel_action.blockSignals(True)
        self.workspace_panel_action.setChecked(visible)
        self.workspace_panel_action.blockSignals(False)
        if self.user_preferences.workspace_panel_visible == visible:
            return
        preferences = replace(self.user_preferences, workspace_panel_visible=visible)
        try:
            self.preferences_store.save(preferences)
        except OSError:
            return
        self.user_preferences = preferences

    def set_position_numbers_visible(self, visible: bool) -> None:
        """Show or hide the numbers on the markers, and remember the choice.

        Kept the way the workspace panel is kept, in this account's own
        preferences file, because it is the same kind of choice: one person
        deciding how their window looks, not anything about a plan. A
        failure to write it is not worth a dialog - the window does what was
        asked for now, and asks again next time.
        """
        self.image_canvas.set_position_numbers_visible(visible)
        if self.user_preferences.position_numbers_visible == visible:
            return
        preferences = replace(self.user_preferences, position_numbers_visible=visible)
        try:
            self.preferences_store.save(preferences)
        except OSError:
            return
        self.user_preferences = preferences

    def _edit_workspace_name(self, workspace_id: str) -> None:
        self.set_workspace_panel_visible(True)
        self.workspace_sidebar.edit_workspace_name(workspace_id)

    def _target_workspace(self):
        """Where a new experiment goes: the folder being viewed, else the last one used."""
        visible = self.project_controller.visible_projects
        for project in visible:
            if project.id == self._home_workspace_id:
                return project
        active = self.project_controller.active_project
        if active is not None and not active.is_hidden:
            return active
        return visible[0] if visible else None

    def _refresh_home_workspaces(self, recent=None) -> None:
        if recent is None:
            recent = self.experiments._recent_experiments()
        counts: dict[str | None, int] = {None: len(recent)}
        for experiment in recent:
            counts[experiment.workspace_id] = counts.get(experiment.workspace_id, 0) + 1
        entries = tuple(
            WorkspaceEntry(project.id, project.name, project.is_hidden)
            for project in self.project_controller.projects
        )
        self.workspace_sidebar.show_workspaces(entries, self._home_workspace_id, counts)
        self.home_page.show_workspaces(entries, self._home_workspace_id)
        if self.experiments.current_editor is not None and self.pages.currentWidget() is self.experiment_page:
            self.experiments._refresh_experiment_status(self.experiments.current_editor)

    def _open_workspace(self, workspace_id: str) -> bool:
        active = self.project_controller.active_project
        if active is not None and active.id == workspace_id:
            return True
        if self._open_project_and_show(workspace_id):
            return True
        # The workspace is open without its images; experiments can still start.
        return self.project_controller.active_project is not None

    def create_workspace(self, name: str | None = None) -> None:
        names = {project.name for project in self.project_controller.projects}
        if name is None:
            name, number = "New workspace", 2
            while name in names:
                name = f"New workspace {number}"
                number += 1
        try:
            if self.controller is not None:
                self.controller.checkpoint_current()
            project = self.project_controller.create_project(name)
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot create workspace", str(error))
            return
        self._show_active_review()
        self._home_workspace_id = project.id
        self.experiments.show_home()
        self._edit_workspace_name(project.id)

    def rename_workspace(self, workspace_id: str, name: str) -> None:
        try:
            self.project_controller.rename_project(workspace_id, name)
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot rename workspace", str(error))
        self._refresh_home_workspaces()

    def hide_workspace(self, workspace_id: str) -> None:
        project = next(
            (item for item in self.project_controller.projects if item.id == workspace_id), None
        )
        if project is None:
            return
        if len(self.project_controller.visible_projects) <= 1:
            QMessageBox.information(
                self, "Cannot hide workspace",
                "Keep at least one workspace in the list for new experiments.",
            )
            return
        count = sum(
            experiment.workspace_id == workspace_id for experiment in self.experiments._recent_experiments()
        )
        if QMessageBox.question(
            self,
            "Hide workspace",
            f"Hide '{project.name}' from the list?\n\n"
            f"Its {counted(count, 'experiment')} and plates are hidden with it. Nothing is "
            "deleted; show it again from Hidden at the bottom of the workspace list.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            self.project_controller.hide_project(workspace_id)
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot hide workspace", str(error))
            return
        if self._home_workspace_id == workspace_id:
            self._home_workspace_id = None
        active = self.project_controller.active_project
        if active is not None and active.id == workspace_id:
            self._open_workspace(self.project_controller.visible_projects[0].id)
        self.experiments.show_home()

    def restore_workspace(self, workspace_id: str) -> None:
        try:
            self.project_controller.restore_project(workspace_id)
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot show workspace", str(error))
            return
        self._home_workspace_id = workspace_id
        self.experiments.show_home()

    def _image_set_selected(self, index) -> None:
        image_set_id = index.data(ProjectImageSetListModel.ImageSetIdRole)
        if not image_set_id:
            return
        try:
            self.project_controller.activate_image_set(image_set_id)
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            self._sync_project_widgets()
            QMessageBox.warning(self, "Cannot open image set", str(error))

    def _selected_image_set_id(self) -> str | None:
        index = self.image_set_list.currentIndex()
        return index.data(ProjectImageSetListModel.ImageSetIdRole) if index.isValid() else None

    def _switch_active_image_set(self, offset: int) -> None:
        project = self.project_controller.active_project
        if project is None or project.active_image_set_id is None:
            return
        image_sets = project.active_image_sets
        current = next(
            index
            for index, image_set in enumerate(image_sets)
            if image_set.id == project.active_image_set_id
        )
        destination = current + offset
        if not 0 <= destination < len(image_sets):
            return
        try:
            self.project_controller.activate_image_set(image_sets[destination].id)
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot open image set", str(error))

    def _move_selected_image_set(self, offset: int) -> None:
        image_set_id = self._selected_image_set_id()
        if image_set_id is None:
            return
        try:
            self.project_controller.move_image_set(image_set_id, offset)
            self._sync_project_widgets()
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot reorder image set", str(error))

    def _archive_selected_image_set(self) -> None:
        image_set_id = self._selected_image_set_id()
        if image_set_id is None:
            return
        target_count = self._target_count_for_image_set(image_set_id)
        message = "Remove this image set from the project? It can be restored from the database."
        if target_count:
            message = (
                f"This image set has {target_count} targets. Remove it from the project view? "
                "Targets will be preserved."
            )
        if (
            QMessageBox.question(
                self,
                "Remove image set",
                message,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        try:
            self.project_controller.archive_image_set(image_set_id)
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot remove image set", str(error))

    def _restore_archived_image_set(self) -> None:
        project = self.project_controller.active_project
        if project is None:
            return
        archived = [item for item in project.image_sets if item.is_archived]
        if not archived:
            QMessageBox.information(self, "Restore image set", "No archived image sets")
            return
        labels = [
            f"Plate {item.plate_code} · Batch {item.batch_id} · {item.profile}"
            for item in archived
        ]
        label, accepted = QInputDialog.getItem(
            self, "Restore image set", "Archived image set:", labels, 0, False
        )
        if not accepted:
            return
        image_set = archived[labels.index(label)]
        try:
            self.project_controller.restore_image_set(image_set.id)
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot restore image set", str(error))

    def _show_active_review(self) -> None:
        """Take up the review the controller now holds, and redraw around it."""
        self._adopt_active_review()
        self._sync_project_widgets()
        self._start_crystal_scoring_when_free()
        self._prefetch_calibrations_when_free()

    def _open_project_and_show(self, project_id: str) -> bool:
        """Open a workspace and show it; False when its images cannot be read."""
        try:
            self.project_controller.open_project(project_id)
        except IMAGE_SOURCE_ERRORS as error:
            self._show_active_review_without_images(error)
            return False
        try:
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            self._show_active_review_without_images(error)
            return False
        return True

    def _adopt_active_review(self) -> None:
        self.controller = self.project_controller.review_controller
        # A different image set has different scores; stop any still running
        # for the last one rather than letting it finish into this plate.
        self._crystal_stop_scoring = True
        self._crystal_scores = {}
        self._crystal_scoring_text = ""
        self._plate_map_drawn = False
        self._plate_map_marked_well = None
        # A plate nothing has been walked on yet: the worker starts at once.
        self._walk_detected_at = 0.0
        self._walk_stepped_at = 0.0
        self._walk_step_gap = float("inf")
        self._crystal_failed_set = None
        # The services write through the store of one image set, so they go
        # with it, and so does any detection still running for it.
        self._calibration_prefetch_stop = True
        self._calibration_services = {}
        self._calibration_decided = set()
        if self.controller is None:
            self.calibration_service = None
            self.current_calibration = None
            self._manual_calibration_points = None
            self.image_canvas.clear_image()
            self.well_input.clear()
            self._well_destinations.clear()
            self.well_completion_model.setStringList([])
            self.navigation_label.setText("No image set loaded")
            self.position_label.setText("")
            self.review_summary_label.setText("Add a plate to the active workspace")
            self.calibration_label.setText("")
            self.calibration_accept_inline_button.hide()
            self.calibration_adjust_button.setEnabled(False)
            self.image_stack.setCurrentWidget(self.empty_state)
            self.save_status_label.setText("Not loaded")
            self.save_status_label.setStyleSheet(theme.status_style("muted"))
            self.image_path_status.set_image_path(None)
            self.status_message_label.clear()
            self.accept_calibration_button.setEnabled(False)
            self.auto_confirm_plate_checkbox.setEnabled(False)
            self.auto_confirm_plate_checkbox.setChecked(False)
            self._update_navigation()
            return
        self.calibration_service = None
        self.image_stack.setCurrentWidget(self.image_canvas)
        self.calibration_adjust_button.setEnabled(True)
        active_image_set = self.project_controller.active_image_set
        if (
            active_image_set is not None
            and active_image_set.id not in self._auto_well_opted_out_image_sets
        ):
            self._trusted_auto_well_image_sets.add(active_image_set.id)
        self.auto_confirm_plate_checkbox.blockSignals(True)
        self.auto_confirm_plate_checkbox.setEnabled(active_image_set is not None)
        self.auto_confirm_plate_checkbox.setChecked(
            active_image_set is not None
            and active_image_set.id in self._trusted_auto_well_image_sets
        )
        self.auto_confirm_plate_checkbox.blockSignals(False)
        self.auto_advance_input.blockSignals(True)
        self.controller.preferences.auto_advance_target_count = (
            self._global_auto_advance_target_count
        )
        self.auto_advance_input.setValue(self._global_auto_advance_target_count)
        self.auto_advance_input.blockSignals(False)
        self.image_filter_input.blockSignals(True)
        filter_index = self.image_filter_input.findData(self.controller.image_filter)
        self.image_filter_input.setCurrentIndex(filter_index)
        self.image_filter_input.blockSignals(False)
        self.well_input.clear()
        plate_format = self._active_plate_format()
        addresses: list[str] = []
        self._well_destinations.clear()
        for index, image in enumerate(self.controller.plate.images):
            if plate_format is None:
                label = f"{image.well_number}/d{image.drop_number}"
            else:
                label = str(
                    plate_format.address_for(image.well_number, image.drop_number)
                )
            addresses.append(label)
            self._well_destinations[label.casefold()] = (label, index)
        self.well_completion_model.setStringList(addresses)
        self._show_current_image()
        self._set_save_status("saved")
        self.image_canvas.setFocus(Qt.OtherFocusReason)
        self._show_review_hint_once()

    def _sync_project_widgets(self) -> None:
        active = self.project_controller.active_project
        self.image_set_model.set_project(active)
        if active is not None and active.active_image_set_id is not None:
            for row, image_set in enumerate(self.image_set_model.image_sets):
                if image_set.id == active.active_image_set_id:
                    self.image_set_list.setCurrentIndex(self.image_set_model.index(row, 0))
                    break
        self._filter_plate_list(self.plate_filter_input.text())
        self._update_review_summary()
        self._refresh_target_summary()

    def _target_count_for_image_set(self, image_set_id: str) -> int:
        if (
            self.project_controller.active_project is not None
            and self.project_controller.active_project.active_image_set_id == image_set_id
            and self.controller is not None
        ):
            return self.controller.session.target_count
        if self.review_store is not None:
            return self.review_store.workspace.target_count_for_image_set(image_set_id)
        return 0

    def open_load_plates_dialog(self) -> None:
        dialog = LoadPlatesDialog(
            self.repository, PLATE_FORMATS, self._active_plate_format(), self
        )
        if dialog.exec_() != QDialog.Accepted:
            return
        try:
            requests = dialog.form.requested_plates()
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot load plates", str(error))
            return
        plates = self._read_plates(requests)
        if plates is None:
            return
        self.load_plates(dialog.plate_format, plates)

    def _load_plates_from_form(self) -> None:
        form = self.load_plates_form
        try:
            requests = form.requested_plates()
        except IMAGE_SOURCE_ERRORS as error:
            form.error_label.setText(str(error))
            form.error_label.show()
            return
        plates = self._read_plates(requests, form.error_label)
        if plates is None:
            return
        self.load_plates(form.plate_format, plates)
        form.plate_codes_input.clear()

    def _read_plates(
        self, requests: tuple[PlateRequest, ...], error_label: QLabel | None = None
    ) -> tuple[tuple[PlateSource, PlateImages], ...] | None:
        """Read the chosen plates from the share, once, off the window's thread.

        None means the user cancelled, or the plate is not on the share; the
        plates come back with their images so adding them reads nothing again.
        """
        def read() -> tuple[tuple[PlateSource, PlateImages], ...]:
            sources = resolve_plate_sources(self.repository, requests)
            return tuple(
                (
                    source,
                    self.repository.load_plate_batch(
                        source.plate_code, source.batch_id, source.profile
                    ),
                )
                for source in sources
            )

        message = f"Reading {counted(len(requests), 'plate')} from the RockMaker share…"
        try:
            return self._read_images(message, read)
        except IMAGE_SOURCE_ERRORS as error:
            # Not the share: this plate is not on it, or has no images yet.
            plate_code = getattr(error, "plate_code", "")
            if error_label is not None:
                error_label.setText(
                    f"No plate {plate_code} on the RockMaker share · check the number"
                    if plate_code else str(error)
                )
                error_label.show()
            else:
                QMessageBox.warning(
                    self, "Cannot load plates",
                    f"No plate {plate_code} on the RockMaker share.\n\nCheck the "
                    "number. A plate appears once RockMaker has imaged it."
                    if plate_code else str(error),
                )
            return None

    def load_plates(
        self, plate_format: PlateFormat, plates: tuple[tuple[PlateSource, PlateImages], ...]
    ) -> None:
        try:
            for source, images in plates:
                self.project_controller.add_pinned_image_set(
                    source.plate_code, source.batch_id, source.profile, plate_format,
                    images,
                )
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot load plates", str(error))
        self._show_active_review()

    def load_plate(
        self, plate_code: str, plate_format: PlateFormat, profile: str = "profileID_1"
    ) -> None:
        self.project_controller.add_latest_image_set(plate_code, plate_format, profile)
        self._show_active_review()

    def _filter_plate_list(self, text: str) -> None:
        query = text.strip().casefold()
        worked_on = self._plates_with_wells_in_this_experiment()
        for row, image_set in enumerate(self.image_set_model.image_sets):
            hidden = bool(query) and query not in image_set.plate_code.casefold()
            if worked_on is not None and image_set.id not in worked_on:
                hidden = True
            self.image_set_list.setRowHidden(row, hidden)

    def _plates_with_wells_in_this_experiment(self) -> set[str] | None:
        """The ids the list is narrowed to, or None to show the workspace."""
        if not self.plate_scope_input.currentData():
            return None
        try:
            worked_on = self.project_controller.image_sets_in_experiment()
        except ReviewPersistenceError:
            # Narrowing is a convenience; failing to read it must not take
            # the plate list away. Show the workspace and say nothing.
            return None
        # The plate on screen stays listed whatever it has on it, or opening
        # a plate in this view would hide the plate just opened.
        active = self.project_controller.active_project
        if active is not None and active.active_image_set_id is not None:
            worked_on = worked_on | {active.active_image_set_id}
        return worked_on

    def _change_plate_scope(self) -> None:
        experiment_only = bool(self.plate_scope_input.currentData())
        preferences = replace(
            self.user_preferences,
            plate_list_shows_experiment_only=experiment_only,
        )
        try:
            self.preferences_store.save(preferences)
        except OSError as error:
            self.status_message_label.show_message(
                f"Could not save user preferences: {error}", 5000
            )
        else:
            self.user_preferences = preferences
        self._filter_plate_list(self.plate_filter_input.text())

    def _active_plate_format(self) -> PlateFormat | None:
        image_set = self.project_controller.active_image_set
        if image_set is None:
            return None
        return plate_format_by_id(
            image_set.plate_format_id, image_set.plate_format_version
        )

    def _build_plate_map_dock(self) -> None:
        """The plate at a glance, beside the selected wells.

        A dock rather than a popup: a Qt.Popup closes on the first click
        outside it, and this is read, looked away from, and read again.
        """
        self.plate_map_panel = PlateMapPanel()
        self.plate_map_panel.well_clicked.connect(self._go_to_image_index)
        self.plate_map_dock = QDockWidget("Plate map", self)
        self.plate_map_dock.setObjectName("plate_map_dock")
        self.plate_map_dock.setAllowedAreas(
            Qt.RightDockWidgetArea | Qt.LeftDockWidgetArea
        )
        # Straight into the dock, and not into a scroll area. A scroll area
        # can always scroll, so its minimum is tiny: putting the panel in
        # one took the dock's smallest width from 456 px to 69 and its
        # height with it, and the dock beside it took the room - the map was
        # left 130 px, which is the column header and the top half of row A.
        # Scrolling what is too small to read is not better than saying it
        # does not fit; what keeps the map whole is the panel's own minimum,
        # which is eight rows at the smallest readable cell.
        self.plate_map_dock.setWidget(self.plate_map_panel)
        self.addDockWidget(Qt.RightDockWidgetArea, self.plate_map_dock)
        self.plate_map_dock.hide()

    def _go_to_image_index(self, image_index: int) -> None:
        """Go to the drop the map cell showed, not to the well's first drop."""
        if self.controller is None:
            return
        if self.controller.move_to(image_index):
            self._show_current_image()
        self._refresh_plate_map()

    def _plate_map_ranks(self) -> dict[str, int]:
        if not self._crystal_scores:
            return {}
        return {
            self.controller.plate.images[index].image_key: place + 1
            for place, index in enumerate(self.controller.walk_order)
        }

    def _redraw_plate_map_wells(self, *well_numbers: int) -> None:
        """Redraw these wells and move the marker; leave the rest as drawn.

        For the two changes that happen over and over: a walk step, which
        can mark the well left behind reviewed and moves the marker to the
        well arrived at, and a click, which changes the count of positions
        in one well. Building every cell writes a tooltip line for every
        image of the plate - 20-35 ms on the instrument, at every step and
        every click, for a map in which two cells had changed.
        """
        if not hasattr(self, "plate_map_panel"):
            return
        if self.controller is None or not self.plate_map_dock.isVisible():
            return
        if not self._plate_map_drawn:
            # Nothing to redraw parts of yet; the dock becoming visible draws
            # the whole map.
            self._refresh_plate_map()
            return
        scores, ranks = self._crystal_scores, self._plate_map_ranks()
        self.plate_map_panel.update_wells(
            tuple(
                plate_map_cell(self.controller, well_number, scores, ranks)
                for well_number in dict.fromkeys(
                    number for number in well_numbers if number is not None
                )
            ),
            self.controller.current_image.well_number,
        )

    def _refresh_plate_map(self) -> None:
        """Redraw the map whole, for a change that can have touched any well."""
        if not hasattr(self, "plate_map_panel"):
            return
        if self.controller is None or not self.plate_map_dock.isVisible():
            return
        plate = self.controller.plate
        self.controller.plate_format = self._active_plate_format()
        ranks = {
            self.controller.plate.images[index].image_key: place + 1
            for place, index in enumerate(self.controller.walk_order)
        } if self._crystal_scores else {}
        cells = plate_map_cells(self.controller, self._crystal_scores, ranks)
        self._plate_map_drawn = True
        self.plate_map_panel.show_plate(
            f"Plate {plate.plate_code} · {len(cells)} wells · {len(plate.images)} images",
            self._active_plate_format(),
            cells,
            self.controller.current_image.well_number,
        )

    def _show_image_set_context_menu(self, position) -> None:
        index = self.image_set_list.indexAt(position)
        if not index.isValid():
            return
        self.image_set_list.setCurrentIndex(index)
        image_set_id = index.data(ProjectImageSetListModel.ImageSetIdRole)
        if image_set_id is None:
            return
        menu = self._build_image_set_context_menu(image_set_id)
        menu.exec_(self.image_set_list.viewport().mapToGlobal(position))

    def _build_image_set_context_menu(self, image_set_id: str) -> QMenu:
        project = self.project_controller.active_project
        if project is None:
            raise ValueError("no project is open")
        image_set = next(item for item in project.image_sets if item.id == image_set_id)
        menu = QMenu(self.image_set_list)
        menu.addAction("Move Up").triggered.connect(
            lambda: self._move_selected_image_set(-1)
        )
        menu.addAction("Move Down").triggered.connect(
            lambda: self._move_selected_image_set(1)
        )
        format_menu = menu.addMenu("Set format")
        for plate_format in PLATE_FORMATS:
            action = format_menu.addAction(plate_format.display_name)
            action.setCheckable(True)
            action.setChecked(image_set.plate_format_id == plate_format.id)
            action.setEnabled(image_set.plate_format_id != plate_format.id)
            action.triggered.connect(
                lambda checked=False, selected=plate_format: self._change_image_set_format(
                    image_set_id, selected
                )
            )
        menu.addSeparator()
        menu.addAction("Remove from Workspace…").triggered.connect(
            self._archive_selected_image_set
        )
        restore = menu.addAction("Restore Removed Plate…")
        restore.setEnabled(any(item.is_archived for item in project.image_sets))
        restore.triggered.connect(self._restore_archived_image_set)
        return menu

    def _change_image_set_format(
        self, image_set_id: str, plate_format: PlateFormat
    ) -> None:
        try:
            project = self.project_controller.active_project
            image_set = next(
                item for item in project.image_sets if item.id == image_set_id
            )
            if (
                image_set.plate_format_id is not None
                and image_set.plate_format_id != plate_format.id
                and QMessageBox.question(
                    self,
                    "Change plate format",
                    "Changing the format changes well addresses and pixel-to-mm conversion. "
                    "Existing target pixels are preserved. Continue?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
            self.project_controller.set_image_set_plate_format(image_set_id, plate_format)
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot set plate format", str(error))

    def _refresh_target_summary(self) -> None:
        if not self.target_summary_dock.isVisible():
            return
        current_item = self.target_summary_table.item(
            self.target_summary_table.currentRow(), 0
        )
        # Remembered by well, not by position: the positions of a well come
        # and go while its row stays.
        current_well = (
            (current_item.data(Qt.UserRole), current_item.data(Qt.UserRole + 1))
            if current_item is not None else None
        )
        try:
            all_wells = self.project_controller.project_well_summaries(
                listed_only=True
            )
            # Said, not hidden: a list of selected wells that is missing a
            # plate looks exactly like a plate with nothing selected in it,
            # and the one thing nobody may wonder about is whether what is
            # on screen is all of it.
            unread = len(self.project_controller.image_sets_awaiting_targets())
            self.target_summary_dock.setWindowTitle(
                f"Selected wells  ·  reading {unread} more "
                f"plate{'' if unread == 1 else 's'}…"
                if unread
                else "Selected wells"
            )
        except IMAGE_SOURCE_ERRORS as error:
            self.status_message_label.show_message(
                f"Target summary unavailable: {error}"
            )
            return
        warning_count = sum(not well.is_ready for well in all_wells)
        position_count = sum(len(well.targets) for well in all_wells)
        self.target_summary_status_label.setText(
            f"{counted(len(all_wells), 'well')} · "
            f"{counted(position_count, 'position')} · "
            + (f"{warning_count} need attention" if warning_count else "all ready")
            if all_wells else "No wells selected"
        )
        self.target_summary_status_label.setStyleSheet(
            theme.status_style("attention" if warning_count else "muted")
        )
        self.target_summary_filter.setItemText(0, f"All wells ({len(all_wells)})")
        self.target_summary_filter.setItemText(1, f"Needs attention ({warning_count})")
        try:
            acceptable_count = (
                self.project_controller
                .valid_unconfirmed_automatic_calibration_count(
                    self._auto_confirm_minimum_confidence()
                )
            )
        except IMAGE_SOURCE_ERRORS:
            acceptable_count = 0
        self.accept_valid_auto_wells_button.setText(
            f"Confirm detected boundaries ({acceptable_count})"
        )
        self.accept_valid_auto_wells_button.setEnabled(acceptable_count > 0)
        wells = (
            tuple(well for well in all_wells if not well.is_ready)
            if self.target_summary_filter.currentData() == "warnings"
            else all_wells
        )
        project = self.project_controller.active_project
        image_sets = {item.id: item for item in project.image_sets} if project else {}
        self._refreshing_target_summary = True
        restored_row = None
        try:
            self.target_summary_table.setSortingEnabled(False)
            self.target_summary_table.clearContents()
            self.target_summary_table.setRowCount(len(wells))
            # Fitting the columns at every cell is what made a click on a
            # plate with hundreds of selected wells take seconds.
            with filled_once(self.target_summary_table):
                for row, well in enumerate(wells):
                    image_set = image_sets[well.image_set_id]
                    plate_format = plate_format_by_id(
                        image_set.plate_format_id, image_set.plate_format_version
                    )
                    address = (
                        str(
                            plate_format.address_for(
                                well.image.well_number, well.image.drop_number
                            )
                        )
                        if plate_format is not None
                        else f"{well.image.well_number}/d{well.image.drop_number}"
                    )
                    if well.calibration is None:
                        boundary = "None"
                    else:
                        method = (
                            "Manual"
                            if well.calibration.method
                            is CalibrationMethod.MANUAL_THREE_POINT
                            else f"Auto {percent(well.calibration.confidence)}"
                        )
                        confirmation = (
                            "Confirmed" if well.calibration.confirmed else "Unconfirmed"
                        )
                        boundary = f"{method} · {confirmation}"
                    issue_labels = {
                        TargetValidationIssue.CALIBRATION_MISSING: "No boundary",
                        TargetValidationIssue.OUTSIDE_WELL:
                            f"Outside well ({well.outside_count})",
                        TargetValidationIssue.CALIBRATION_UNCONFIRMED: "Unconfirmed",
                    }
                    worst = well.worst_issue
                    validation_status = (
                        f"{theme.SYMBOL_OK} Ready" if worst is None
                        else f"{theme.SYMBOL_ATTENTION} {issue_labels[worst]}"
                    )
                    values = (
                        well.image.plate_code,
                        address,
                        boundary,
                        str(len(well.targets)),
                        f"{well.outside_count} of {len(well.targets)}"
                        if well.outside_count else "",
                        validation_status,
                    )
                    tooltip = (
                        f"Well boundary: {boundary}\n"
                        f"{counted(len(well.targets), 'soaking position')}\n"
                        f"{well.image.path}"
                    )
                    for column, value in enumerate(values):
                        item = QTableWidgetItem(value)
                        item.setToolTip(tooltip)
                        if column in (3, 4):
                            item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        if column == 5:
                            item.setForeground(
                                QColor(theme.OK if well.is_ready else theme.ATTENTION)
                            )
                        if column == 0:
                            item.setData(Qt.UserRole, well.image_set_id)
                            item.setData(Qt.UserRole + 1, well.image.image_key)
                            item.setData(
                                Qt.UserRole + 2,
                                tuple(target.id for target in well.targets),
                            )
                        self.target_summary_table.setItem(row, column, item)
                    if (well.image_set_id, well.image.image_key) == current_well:
                        restored_row = row
            if restored_row is not None:
                self.target_summary_table.setCurrentCell(restored_row, 0)
        finally:
            self._refreshing_target_summary = False
        self._update_delete_selected_button()

    def _update_delete_selected_button(self) -> None:
        count = len(self.target_summary_table.selectionModel().selectedRows())
        self.remove_targets_button.setText(
            f"Delete well positions ({count})" if count else "Delete well positions"
        )
        self.remove_targets_button.setEnabled(count > 0)

    def _auto_confirm_minimum_confidence(self) -> float:
        """The lowest score the user will have confirmed without looking.

        One number for the whole panel. The checkbox beside this button has
        always kept to it; the button gathered from a score of zero, so it
        confirmed detections the user had said were too poor to take on
        trust, and counted them on its face while it was at it.
        """
        return self.auto_confirm_confidence_input.value() / 100

    def _accept_valid_auto_wells(self) -> None:
        try:
            candidates = (
                self.project_controller
                .valid_unconfirmed_automatic_calibrations(
                    self._auto_confirm_minimum_confidence()
                )
            )
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot confirm wells", str(error))
            return
        if not candidates:
            return
        if QMessageBox.question(
            self,
            "Confirm automatic well calibration",
            bulk_confirm_question(len(candidates)),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            # These wells, because this is the number that was agreed to.
            # Detection goes on finishing wells on a worker thread while the
            # question is on screen.
            confirmed = self.project_controller.confirm_automatic_calibrations(
                candidates
            )
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            QMessageBox.warning(self, "Cannot confirm wells", str(error))
            return
        self.status_message_label.show_message(
            f"Confirmed {confirmed} automatic well calibration(s)", 4000
        )

    def _target_summary_current_cell_changed(
        self, row: int, column: int, previous_row: int, previous_column: int
    ) -> None:
        if self._refreshing_target_summary or row < 0:
            return
        self._target_summary_activated(row, column)

    def _show_target_summary_context_menu(self, position) -> None:
        index = self.target_summary_table.indexAt(position)
        if not index.isValid():
            return
        selected_rows = {
            selected.row()
            for selected in self.target_summary_table.selectionModel().selectedRows()
        }
        if index.row() not in selected_rows:
            self.target_summary_table.selectRow(index.row())
        menu = QMenu(self.target_summary_table)
        # Reached on purpose: clicking a row goes to the well, and the
        # boundary is only adjusted by somebody who came to adjust it.
        adjust_action = menu.addAction("Adjust boundary…")
        adjust_action.setEnabled(len(selected_rows or {index.row()}) == 1)
        adjust_action.triggered.connect(
            lambda: self._adjust_boundary_of_summary_row(index.row())
        )
        remove_action = menu.addAction("Delete well positions")
        remove_action.triggered.connect(self._remove_selected_targets)
        menu.exec_(self.target_summary_table.viewport().mapToGlobal(position))

    def _adjust_boundary_of_summary_row(self, row: int) -> None:
        """Go to that well, then open the boundary for it."""
        self._target_summary_activated(row, 0)
        self._open_calibration_inspector()

    def _remove_selected_targets(self) -> None:
        rows = sorted(
            index.row()
            for index in self.target_summary_table.selectionModel().selectedRows()
        )
        if not rows:
            return
        items = [self.target_summary_table.item(row, 0) for row in rows]
        # A row is a well, so deleting it deletes every position in that well.
        target_ids = tuple(
            target_id for item in items if item
            for target_id in item.data(Qt.UserRole + 2)
        )
        descriptions = [
            f"{counted(len(self.target_summary_table.item(row, 0).data(Qt.UserRole + 2)), 'position')}"
            f" in {self.target_summary_table.item(row, 0).text()} "
            f"{self.target_summary_table.item(row, 1).text()}"
            for row in rows[:5]
        ]
        detail = "\n".join(descriptions)
        if len(rows) > 5:
            detail += f"\n…and {len(rows) - 5} more"
        if (
            QMessageBox.question(
                self,
                "Remove well positions",
                f"Permanently remove {counted(len(target_ids), 'soaking position')} "
                f"from {counted(len(rows), 'well')}?\n\n{detail}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        try:
            removed = self.project_controller.remove_project_targets(target_ids)
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot remove targets", str(error))
            return
        if self.controller is not None:
            self.image_canvas.set_targets(self.controller.current_targets)
            self._set_save_status(
                "unsaved" if self.controller.has_unsaved_changes else "saved"
            )
        self._refresh_target_summary()
        self._update_review_summary()
        # Whole, because the rows removed can be wells anywhere on the plate -
        # and the map showed their positions still placed until now.
        self._refresh_plate_map()
        self.image_set_model.refresh_counts()
        self.status_message_label.show_message(
            f"Removed {removed} target(s)", 3000
        )

    def _first_outside_target(self, image_set_id: str, image_key: str) -> str | None:
        """The position that sits outside its well, so the eye lands on it."""
        try:
            summaries = self.project_controller.project_target_summaries(
                listed_only=True
            )
        except IMAGE_SOURCE_ERRORS:
            return None
        return next(
            (
                summary.target.id for summary in summaries
                if (summary.image_set_id, summary.image.image_key)
                == (image_set_id, image_key)
                and TargetValidationIssue.OUTSIDE_WELL in summary.validation_issues
            ),
            None,
        )

    def _target_summary_activated(self, row: int, column: int) -> None:
        identity_item = self.target_summary_table.item(row, 0)
        if identity_item is None:
            return
        image_set_id = identity_item.data(Qt.UserRole)
        image_key = identity_item.data(Qt.UserRole + 1)
        # Highlight the first position of the well, which is the first one
        # outside it when any are.
        target_ids = identity_item.data(Qt.UserRole + 2) or ()
        target_id = self._first_outside_target(
            image_set_id, image_key
        ) or (target_ids[0] if target_ids else None)
        try:
            self.project_controller.activate_image_set(image_set_id)
            self._adopt_active_review()
            destination = next(
                index
                for index, image in enumerate(self.controller.plate.images)
                if image.image_key == image_key
            )
            if destination != self.controller.image_index:
                self.controller.move_to(destination)
                self._show_current_image()
                self._set_save_status("saved")
            self._sync_project_widgets()
            self.image_canvas.set_highlighted_target(target_id)
            self.target_summary_table.setFocus(Qt.OtherFocusReason)
        except (StopIteration, *IMAGE_SOURCE_ERRORS) as error:
            QMessageBox.warning(self, "Cannot open target", str(error))

    def show_summary_row_for(self, image_key: str) -> bool:
        """Open the well with this key in the dock, wherever its row is.

        By row rather than by selection, and without caring whether the row
        is already the current one: a well that is already selected emits no
        change, which is how pressing "Check 2 wells" came to do nothing at
        all once the first row was a well that did not need checking.
        """
        table = self.target_summary_table
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is not None and item.data(Qt.UserRole + 1) == image_key:
                table.setCurrentCell(row, 0)
                self._target_summary_activated(row, 0)
                return True
        return False

    def show_previous(self) -> bool:
        if self.controller is None:
            return False
        if self.controller.can_move_previous:
            return self._move(self.controller.move_previous)
        return self._move_across_image_sets(-1)

    def show_next(self) -> bool:
        if self.controller is None:
            return False
        if self.controller.can_move_next:
            return self._move(self.controller.move_next)
        return self._move_across_image_sets(1)

    def _move(self, move_command: Callable[[], bool]) -> bool:
        if self.controller is None:
            return False
        try:
            moved = move_command()
        except ReviewPersistenceError as error:
            self._show_persistence_error(error)
            return False
        if not moved:
            return False
        self.status_message_label.show_message("Review checkpoint saved", 2000)
        try:
            self._show_current_image()
        except IMAGE_SOURCE_ERRORS as error:
            # The move happened and was saved; it is the picture that is
            # missing. Said on the status line and not in a box: a walk
            # meets this at every step, and eight boxes say nothing the
            # first one did not. Unsaid, it went to the excepthook, which
            # writes to a log nobody is looking at.
            self._say_images_are_unavailable(error)
        self._set_save_status("saved")
        self.image_set_model.refresh_counts()
        return True

    def _move_across_image_sets(self, direction: int) -> bool:
        if self.controller is None:
            return False
        try:
            moved = self.project_controller.move_across_image_sets(
                direction, self.controller.image_filter
            )
        except IMAGE_SOURCE_ERRORS as error:
            self._show_persistence_error(error)
            return False
        if not moved:
            return False
        try:
            self._show_active_review()
        except IMAGE_SOURCE_ERRORS as error:
            self._say_images_are_unavailable(error)
            return True
        self.status_message_label.show_message("Moved to another plate", 2000)
        return True

    def _show_current_image(self) -> None:
        if self.controller is None:
            return
        self._redraw_plate_map_wells(
            self._plate_map_marked_well, self.controller.current_image.well_number
        )
        self._plate_map_marked_well = self.controller.current_image.well_number
        image = self.controller.current_image
        self.image_path_status.set_image_path(image.path)
        # Qt opens the file itself, so this is the one read of the share that
        # does not go through the repository and is not refused by it. Asked
        # here instead, or a share that has gone costs ten seconds a click
        # and ten seconds a step of the walk, over and over.
        if self._is_on_the_image_share(image.path) and (
            not self.image_share_is_answering()
        ):
            raise self._nothing_to_show(
                ImageSourceUnavailable(
                    self._image_root() or image.path, "the share is not answering"
                )
            )
        started = time.monotonic()
        pixmap = QPixmap(str(image.path))
        if pixmap.isNull():
            raise self._nothing_to_show(
                self._why_the_image_would_not_read(
                    image.path, time.monotonic() - started
                )
            )
        targets = self.controller.current_targets
        self.image_canvas.set_image(pixmap, targets)
        self._manual_calibration_points = None
        self.image_canvas.set_calibration_points(())
        plate_format = self._active_plate_format()
        # A boundary belongs to one well, and the view has just moved: whoever
        # is about to confirm one reads the well's name off the status line.
        self._advance_once_confirmed = False
        if plate_format is None:
            self.calibration_service = None
            self.current_calibration = None
            self.image_canvas.set_calibration(None)
            self._show_calibration_status(None, "unsupported plate format")
            image_label = image.navigation_label
        else:
            address = str(
                plate_format.address_for(image.well_number, image.drop_number)
            )
            self._current_well_address = address
            self.well_input.setText(address)
            lens = plate_format.lens_for(image.drop_number)
            self.calibration_service = self._calibration_service_for(
                lens.physical_diameter_mm
            )
            self._load_current_calibration()
            image_label = f"Plate {image.plate_code} · {address}"
        self.navigation_label.setText(image_label)
        self.navigation_label.setToolTip(
            f"RockMaker well {image.well_number}, drop {image.drop_number}"
        )
        self.position_label.setText(f"{self._position_text(image)} · Batch {image.batch_id}")
        self._update_review_summary()
        self._update_navigation()

    def _may_add_another_position(self) -> bool:
        """Ask before putting more positions on a well than were asked for.

        The count in the spinbox is how many positions this review expects per
        well; passing it is allowed and sometimes meant, because a dose is
        split between every position a well has. But it was passed by accident
        more easily than on purpose - the view does not move on once a well is
        over the count, and two marks a few pixels apart look like one - and
        the result is a smaller drop at each spot than the operator thinks,
        with nothing on the worksheet to say so.

        So it asks, with "no" as the answer it is already holding.

        Two lines, because this fires on an ordinary click and a long notice
        is read once and skipped after. It said in three paragraphs that a
        dose too small to go round leaves a position off the worksheet and
        that the division could not be shown here; the beamline operator
        called it too long. Both facts stay where the dose actually exists -
        the plan's summary counts the positions left with nothing - and what
        is left here is the one consequence of this click. It still promises
        no amounts, because the dose belongs to a plan that does not exist
        while a plate is being reviewed.
        """
        if self.controller is None:
            return False
        wanted = self.controller.preferences.auto_advance_target_count
        held = len(self.controller.current_targets)
        if held < wanted:
            return True
        well = self._current_well_address or "This well"
        return (
            QMessageBox.question(
                self,
                "Add another position?",
                f"{well} already has {counted(held, 'soaking position')}, "
                f"and this review is set to {wanted} per well.\n\n"
                f"Its dose will be divided between all {held + 1}, so each "
                f"drop is smaller.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        )

    def _handle_image_click(self, x_px: float, y_px: float, button: int) -> None:
        self.review_hint.hide()
        if self.controller is None:
            return
        if self._manual_calibration_points is not None:
            if button == Qt.RightButton:
                self._cancel_manual_calibration()
                return
            if button != Qt.LeftButton:
                return
            self._manual_calibration_points.append((x_px, y_px))
            self.image_canvas.set_calibration_points(
                tuple(self._manual_calibration_points)
            )
            if len(self._manual_calibration_points) == 3:
                self._finish_manual_calibration()
            return
        if button == Qt.LeftButton:
            if not self._may_add_another_position():
                return
            pixmap = self.image_canvas.pixmap()
            self._remember_mark_ordering(self.controller.current_image.image_key)
            should_auto_advance = self.controller.add_target(
                x_px, y_px, pixmap.width(), pixmap.height()
            )
        elif button == Qt.RightButton:
            should_auto_advance = False
            transform = self.image_canvas.transform()
            if transform is not None:
                self.controller.remove_nearest_target(x_px, y_px, 18 / transform.scale)
        else:
            return
        self.image_canvas.set_targets(self.controller.current_targets)
        self._redraw_plate_map_wells(self.controller.current_image.well_number)
        self._update_review_summary()
        if self.controller.has_unsaved_changes:
            self._set_save_status("unsaved")
        self.image_set_model.refresh_counts()
        if self.current_calibration is not None:
            self._show_calibration_status(self.current_calibration)
        self._refresh_target_summary()
        if should_auto_advance:
            # Say why the view moved. An image that jumps without a reason
            # reads as a fault, which is how the count came to be forgotten.
            left = self._current_well_address or "this well"
            placed = self.auto_advance_input.value()
            if (
                self.current_calibration is not None
                and not self.current_calibration.confirmed
            ):
                # Moving on would point the boundary controls at the next well
                # while this one goes on needing attention, and the confirm
                # button - locked by the next well, which is already
                # confirmed - would have nothing to say about it.
                self._advance_once_confirmed = True
                # Short enough to be read where it is shown, not only in the
                # tooltip: the well progress label already holds the count.
                self.status_message_label.show_message(
                    f"{left} · confirm the boundary to move on", 6000
                )
                return
            if self.show_next():
                self.status_message_label.show_message(
                    f"{left} · {counted(placed, 'position')} placed → "
                    f"{self._current_well_address or 'next well'}",
                    4000,
                )
            else:
                try:
                    self.controller.checkpoint_current(mark_reviewed=True)
                    self.status_message_label.show_message(
                        "Review complete; final image saved", 5000
                    )
                    self._set_save_status("saved")
                except ReviewPersistenceError as error:
                    self._show_persistence_error(error)

    def _calibration_service_for(self, diameter_mm: float) -> WellCalibrationService:
        """The open plate's service for one lens, made once and kept.

        It holds what has been detected and what detection refused, and both
        are about the image rather than the moment, so they are worth keeping
        for as long as the plate is open. They are dropped with the plate:
        the store they write through belongs to one image set.
        """
        service = self._calibration_services.get(diameter_mm)
        if service is None:
            service = WellCalibrationService(
                self.well_detector,
                diameter_mm,
                self.controller.store if self.controller is not None else None,
            )
            self._calibration_services[diameter_mm] = service
        return service

    def _load_current_calibration(self, force_detection: bool = False) -> None:
        if self.controller is None or self.calibration_service is None:
            return
        held = self.calibration_service.held(self.controller.current_image)
        now = time.monotonic()
        if not force_detection:
            # Every image the walk arrives at, whether it had to detect one
            # or not. The pace of a walk is how fast it steps; counting only
            # the steps that detected made a walk at full speed over a plate
            # the worker had got ahead of look like somebody browsing, and
            # let the worker back in one image in front of it.
            self._walk_step_gap = now - self._walk_stepped_at
            self._walk_stepped_at = now
        if held is None and not force_detection:
            # About to detect on this thread, or take what the worker has:
            # either way the worker must not be racing the walk from here.
            self._walk_detected_at = now
            self._calibration_prefetch_restart.start()
        if self._calibration_prefetch_busy and not force_detection:
            # The worker may have this image's boundary in the list the poll
            # has not come round to yet, and taking it now costs a database
            # read against the tenth of a second of detecting it again. Held
            # back by the poll, a walk at full speed outran it and detected
            # the same images the worker was detecting, so the two spent a
            # core each on the same answer: measured on the instrument, the
            # worst step of such a walk was 217 ms against 140 ms with no
            # worker at all.
            self._take_prefetched_calibrations()
        image = self.controller.current_image
        try:
            calibration = self.calibration_service.calibration_for(
                image, force_detection
            )
        except (CalibrationDetectionError, ReviewPersistenceError) as error:
            # A refusal is a decision as much as a boundary is; what the
            # share would not answer is not, and is left to be asked again.
            if not isinstance(error, CalibrationImageUnreadable):
                self._calibration_decided.add(image.image_key)
            self.current_calibration = None
            self.image_canvas.set_calibration(None)
            self._show_calibration_status(None, str(error))
            return
        self._calibration_decided.add(image.image_key)
        active_image_set = self.project_controller.active_image_set
        should_auto_confirm = (
            active_image_set is not None
            and active_image_set.id in self._trusted_auto_well_image_sets
            and calibration.method is CalibrationMethod.AUTO_CIRCLE
            and not calibration.confirmed
            and calibration.confidence
            >= self.auto_confirm_confidence_input.value() / 100
        )
        if should_auto_confirm:
            try:
                calibration = self.calibration_service.confirm(calibration)
            except ReviewPersistenceError as error:
                self._show_persistence_error(error)
        self.current_calibration = calibration
        self.image_canvas.set_calibration(calibration)
        self._show_calibration_status(calibration)
        if calibration != held and self._current_well_is_shown_elsewhere():
            # The walk comes through here at every image, and what follows
            # reads every selected well of the experiment out of the database
            # and fills the dock with it again. Measured on the instrument at
            # 646 rows in the dock, a walk step was 215-271 ms and a click
            # 389-450 ms, against 26-37 ms with the dock closed.
            self._calibration_changed()

    def _current_well_is_shown_elsewhere(self) -> bool:
        """Whether this image's boundary appears anywhere but the panels here.

        The dock holds one row per well that has soaking positions, and the
        experiment's steps count the wells that need attention the same way.
        An image with no position on it is in neither, so a boundary decided
        or confirmed on it moves nothing there - and the walk decides one at
        every image it steps onto, the great majority of them empty.
        """
        return bool(self.controller is not None and self.controller.current_targets)

    def _show_current_boundary(self, moved: bool) -> None:
        """Redraw the boundary panels for a calibration already in hand.

        Apart from _load_current_calibration, which is the walk's way in and
        has to decide a boundary for the image it arrives at. Confirming one,
        drawing one by hand or putting one back has the answer already, and
        going back through the walk's path to get the panels redrawn is what
        made that path refill the dock whether anything had moved or not.

        ``moved`` says whether which wells are ready can have changed, which
        is what sends the dock and the experiment's steps to the database.
        """
        self.image_canvas.set_calibration(self.current_calibration)
        self._show_calibration_status(self.current_calibration)
        if moved and self._current_well_is_shown_elsewhere():
            self._calibration_changed()

    def _calibration_changed(self) -> None:
        """A boundary moved or was confirmed, so which wells are ready moved too.

        The dock reads the wells again from the database, but the experiment's
        steps keep a count of their own.  A count left behind by a confirmed
        boundary goes on asking for the confirmation it already has, and the
        dock it sends the user to has nothing left in it to confirm.
        """
        self._refresh_target_summary()
        if (
            self.experiments.current_editor is not None
            and self.experiments._current_step is WorkflowStep.SELECT_WELLS
        ):
            self._selection_sync_timer.start()

    def _show_calibration_status(
        self, calibration: ImageCalibration | None, unavailable_reason: str = ""
    ) -> None:
        outside = self._positions_outside(calibration)
        text, kind = calibration_status(calibration, unavailable_reason, outside)
        if calibration is not None and self._current_well_address:
            text = f"{self._current_well_address} · {text}"
        self.calibration_label.setText(text)
        self.calibration_label.setToolTip(
            unavailable_reason
            or (
                f"{text}\n\nA position outside the outline is a warning, not a "
                "problem to fix: the detected outline is often smaller than the "
                "well. Move it, redraw the boundary, or go on as it is."
                if outside else text
            )
        )
        self.calibration_label.setStyleSheet(theme.status_style(kind))
        self.calibration_accept_inline_button.setVisible(
            calibration is not None and not calibration.confirmed
        )
        plate_format = self._active_plate_format()
        lens_diameter = None
        if plate_format is not None and self.controller is not None:
            lens_diameter = plate_format.lens_for(
                self.controller.current_image.drop_number
            ).physical_diameter_mm
        self.calibration_inspector.show_calibration(calibration, lens_diameter)

    def _position_text(self, image) -> str:
        """Where this image sits, in the words of the walk it is being made in.

        Under crystal first the walk jumps across the plate, so "47 / 288"
        alone would leave somebody with no idea why they are looking at this
        one. The rank answers it in the slot they already read, without
        putting the model's opinion over the image itself.
        """
        total = len(self.controller.plate.images)
        if not self.crystal_first_input.isChecked() or not self._crystal_scores:
            return f"{self.controller.image_index + 1} / {total}"
        if image.image_key not in self._crystal_scores:
            # Unscored sorts to the front, and saying so is the whole point:
            # the model could not look, so a person has to.
            return f"not scored · shown first of {total}"
        return f"crystal rank {self.controller.walk_position + 1} of {total}"

    def _remember_mark_ordering(self, image_key: str) -> None:
        """Note which walk led here, so the self-check is not circular."""
        service = self._crystal_scoring
        image_set = self.project_controller.active_image_set
        if service is None or image_set is None:
            return
        service.store.remember_mark_ordering(
            image_set.id,
            image_key,
            CRYSTAL_FIRST if self.crystal_first_input.isChecked() else WELL_ORDER,
        )

    def _crystal_self_check(self):
        """Rank the user's own well-order marks against the plate."""
        service = self._crystal_scoring
        image_set = self.project_controller.active_image_set
        if service is None or image_set is None or self.controller is None:
            return None
        if not self._crystal_scores:
            return None
        skip = service.store.marked_in_crystal_order(image_set.id)
        marked = [
            image.image_key
            for image in self.controller.plate.images
            if self.controller.session.target_count_for(image)
            and image.image_key not in skip
        ]
        keys = [image.image_key for image in self.controller.plate.images]
        return self_check(keys, self._crystal_scores, marked)

    def _show_crystal_self_check(self, announce: bool = False) -> None:
        """Say how the order did, and leave a failing plate unticked.

        Never turned off under the user: on a failure the box is cleared and
        carries a mark, but stays usable - it is a permutation, so it hides
        nothing even when it is wrong.
        """
        check = self._crystal_self_check()
        if check is None:
            self.crystal_first_input.setText(CRYSTAL_ORDER_LABEL)
            return
        sentence = check.sentence()
        failed = check.state == "fail"
        self.crystal_first_input.setText(
            f"{theme.SYMBOL_ATTENTION} {CRYSTAL_ORDER_LABEL}"
            if failed else CRYSTAL_ORDER_LABEL
        )
        self.crystal_first_input.setToolTip(f"{sentence}\n\n{CRYSTAL_ORDER_TOOLTIP}")
        if failed and self._crystal_failed_set != self._crystal_scored_set:
            # Cleared when a plate first turns out to fail, and not again:
            # someone who ticks it back on after reading why has decided.
            self._crystal_failed_set = self._crystal_scored_set
            self.crystal_first_input.setChecked(False)
        if hasattr(self, "plate_map_panel") and check.state != "unverified":
            self.plate_map_panel.show_status(sentence)
        if announce and check.state != "unverified":
            self.status_message_label.show_message(sentence, 8000)

    def _crystal_first_toggled(self, checked: bool) -> None:
        """Change where next and previous go. The view does not move."""
        self._apply_crystal_order()
        self._show_crystal_self_check(announce=checked)
        if checked and not self._crystal_scores:
            self.status_message_label.show_message(
                f"{CRYSTAL_ORDER_LABEL} · from when scoring finishes", 4000
            )

    def _crystal_service(self):
        """The scoring service, made once. None when this site has no model."""
        if self.settings.crystal_model_path is None or self.review_store is None:
            return None
        if self._crystal_scoring is None and not self._crystal_model_failed:
            try:
                self._crystal_scoring = CrystalScoringService(
                    OnnxCrystalScorer(self.settings.crystal_model_path),
                    SQLiteCrystalScoreStore(
                        crystal_score_database(
                            self.review_store.home_path,
                            self.settings.crystal_score_database_filename,
                        )
                    ),
                )
            except (CrystalModelUnavailable, CrystalScoreStoreUnavailable) as error:
                # Said once, then the feature behaves as if it were off.
                self._crystal_model_failed = True
                self.status_message_label.show_message(
                    f"Crystal model not loaded · {error}", 10000
                )
        return self._crystal_scoring

    def _score_open_plate(self) -> None:
        """Score the open image set on a worker thread, if it is not scored.

        The user walks in well order meanwhile. Nothing here asks a question:
        a share that drops part way through leaves images unscored, which
        sends them to the front of the walk rather than stopping it.
        """
        if self.review_store is None:
            return  # Nowhere of our own to keep the scores.
        service = self._crystal_service()
        if service is None or self.controller is None or self._crystal_scoring_busy:
            return
        image_set = self.project_controller.active_image_set
        if image_set is None:
            return
        image_set_id = image_set.id
        images = tuple(self.controller.plate.images)
        found: dict = {}
        progress: list = []

        def work() -> None:
            try:
                found["scores"] = service.score_missing(
                    image_set_id, images,
                    progress=progress.append,
                    should_stop=lambda: self._crystal_stop_scoring,
                )
            except Exception as error:  # a share that went away, a bad row
                found["error"] = error

        self._crystal_scoring_busy = True
        self._crystal_stop_scoring = False
        self._crystal_scored_set = image_set_id
        worker = threading.Thread(target=work, name="xtalflow-crystal", daemon=True)
        poll = QTimer(self)
        poll.setInterval(200)
        poll.timeout.connect(
            lambda: self._crystal_progress(progress[-1] if progress else None)
            if worker.is_alive()
            else self._crystal_scored(poll, found, len(images))
        )
        self._crystal_scoring_timer = poll
        try:
            worker.start()
        except RuntimeError as error:
            # Same as above: the flag is what says scoring is underway, so
            # leaving it raised means no plate is ever scored again.
            poll.deleteLater()
            found["error"] = error
            self._crystal_scored(poll, found, len(images))
            return
        poll.start()

    def _crystal_progress(self, step) -> None:
        if step is None:
            return
        self._crystal_scoring_text = f"scoring {step.done} of {step.total}"
        self._update_review_summary()
        if hasattr(self, "plate_map_panel"):
            self.plate_map_panel.show_status(f"Scoring {step.done} of {step.total}…")

    def _crystal_scored(self, poll: QTimer, found: dict, total: int) -> None:
        poll.stop()
        self._crystal_scoring_busy = False
        self._crystal_scoring_text = ""
        scores = found.get("scores")
        if scores is None:
            self._update_review_summary()
            if hasattr(self, "plate_map_panel"):
                self.plate_map_panel.show_status(
                    f"Scoring stopped · {found.get('error', 'the images could not be read')}"
                )
            return
        self._crystal_scores = scores
        counted: dict[str, int] = {}
        for score in scores.values():
            counted[score.display_label] = counted.get(score.display_label, 0) + 1
        summary = ", ".join(f"{count} {name}" for name, count in sorted(counted.items()))
        unscored = total - len(scores)
        if unscored:
            summary += f", {unscored} not scored"
        self.status_message_label.show_message(f"Scored {total} images · {summary}", 6000)
        if hasattr(self, "plate_map_panel"):
            self.plate_map_panel.show_status(summary)
        self._apply_crystal_order()
        self._show_crystal_self_check(announce=True)
        self._update_review_summary()
        self._refresh_plate_map()

    def _start_crystal_scoring_when_free(self) -> None:
        """Begin scoring once the last plate's worker has let go.

        Asked again on a short timer rather than waited for: the window has to
        stay answerable while a batch of sixteen finishes.
        """
        if self._crystal_scoring_busy:
            QTimer.singleShot(250, self._start_crystal_scoring_when_free)
            return
        self._crystal_stop_scoring = False
        service = self._crystal_service()
        image_set = self.project_controller.active_image_set
        if service is not None and image_set is not None:
            image_set_id = image_set.id
            # Anything already scored shows at once; only the rest is work.
            try:
                self._crystal_scores = service.stored(image_set_id)
            except CrystalScoreStoreUnavailable:
                self._crystal_scores = {}
            self._apply_crystal_order()
        self._score_open_plate()

    def _list_plates_when_free(self) -> None:
        """Read the project's unlisted plates off the share, off this thread.

        The plate list says how much of each plate has been seen, and how
        much there is to see is a property of the share: listing one plate
        is 97 folder reads, and a project holds eighteen. Done here, that
        was 1728 stat and 1728 scandir calls on the thread that draws -
        about a second with the share answering, and ten seconds a call with
        it down, which is the state an instrument is in whenever nobody is
        using it that day.

        Nothing waits for this. The list shows what is known and fills in
        as the readings land; a plate that cannot be read stays as it was,
        and the next refresh asks again.
        """
        if self._plate_listing_busy or self._closing:
            return
        awaiting = self.project_controller.image_sets_awaiting_listing()
        if not awaiting:
            return
        controller = self.project_controller
        found: list = []

        def work() -> None:
            for image_set in awaiting:
                if self._plate_listing_stop:
                    return
                try:
                    found.append(controller.read_plate_listing(image_set))
                except IMAGE_SOURCE_ERRORS:
                    # The share, not this plate. Asked again at the next
                    # refresh rather than nineteen more times now.
                    return

        self._plate_listing_busy = True
        self._plate_listing_stop = False
        self._plate_listing_found = found
        worker = threading.Thread(target=work, name="xtalflow-plates", daemon=True)
        self._plate_listing_worker = worker
        try:
            worker.start()
        except RuntimeError as error:
            self._plate_listing_busy = False
            self._plate_listing_worker = None
            operations_log.problem("plate-listing-refused", reason=str(error))
            return
        self._plate_listing_poll.start()

    def read_the_projects_plates_now(self) -> None:
        """Read every unread plate in the project, off this thread, now.

        For the places that cannot work from what is known so far. Opening
        an experiment takes its reviewed positions as its selected wells and
        builds the plan's crystals from them, so a count that left a plate
        out would be a plan that left a plate out - and a worksheet that
        left one out. A panel can show what it has and fill in; a worksheet
        cannot.

        What they can do is not read the share on this thread. The counting
        needs the database and the database belongs to this thread, so the
        counting stays here - the listings do not. Measured on the operating
        account's project of eleven plates, resumed with the share up: 1056
        stat and 1056 scandir calls on the thread that draws, 4.8 s of it.
        Read here, this thread does the database and nothing else, and the
        window keeps drawing and says what it is waiting for.

        A share that cannot be read leaves what was read already and stops.
        Whoever asked meets the same refusal a moment later and has its own
        way of saying so; it is not this method's to announce.
        """
        if self._closing:
            return
        awaiting = self.project_controller.image_sets_awaiting_listing()
        if not awaiting:
            return
        # The background reader is about to read these same plates. Told to
        # stop, it drops out at its next one and what it has already found
        # is kept by its poll; the rest are in the cache by then.
        self._plate_listing_stop = True
        controller = self.project_controller
        found: list = []

        def work() -> None:
            for image_set in awaiting:
                try:
                    found.append(controller.read_plate_listing(image_set))
                except IMAGE_SOURCE_ERRORS:
                    return

        self._run_in_background(
            f"Reading {counted(len(awaiting), 'plate')} from the RockMaker share…",
            work,
        )
        # On this thread, like every write to what the controller keeps.
        for plate in found:
            controller.keep_plate_listing(plate)

    def _take_plate_listings(self) -> None:
        """Keep what the reader found, on this thread, and say the counts."""
        worker = self._plate_listing_worker
        still_reading = worker is not None and worker.is_alive()
        if self._closing:
            self._end_plate_listing()
            return
        kept = False
        while self._plate_listing_found:
            self.project_controller.keep_plate_listing(
                self._plate_listing_found.pop(0)
            )
            kept = True
        if still_reading and not self._plate_listing_stop:
            if kept:
                self._update_review_summary()
            return
        self._end_plate_listing()
        if kept:
            self._update_review_summary()

    def _end_plate_listing(self) -> None:
        self._plate_listing_poll.stop()
        self._plate_listing_stop = True
        self._plate_listing_busy = False
        self._plate_listing_worker = None
        self._plate_listing_found = []

    def _prefetch_calibrations_when_free(self) -> None:
        """Begin detecting ahead once the last plate's worker has let go."""
        if self._calibration_prefetch_busy:
            QTimer.singleShot(250, self._prefetch_calibrations_when_free)
            return
        self._prefetch_calibrations()

    def _prefetch_calibrations(self) -> None:
        """Detect the wells the walk is coming to, off the thread that draws.

        Detection cost about a tenth of a second an image on the workstation
        and more over the share, and it was paid on the way to showing one:
        every step through a plate stopped for it, and a well whose circle
        could not be found paid it again at every visit. What it finds is
        about the image rather than the moment, so it is worked out ahead in
        the order the walk will take and kept where the display already looks
        for it. By the time the view moves, there is nothing to wait for.

        Nothing here asks a question and nothing is announced. A share that
        goes away part way through leaves wells undetected, which is the
        state this plate was in before any of this existed: they are detected
        on arrival, as they always were.
        """
        if self.controller is None or self._calibration_prefetch_busy:
            return
        plate_format = self._active_plate_format()
        image_set = self.project_controller.active_image_set
        if plate_format is None or image_set is None:
            return
        try:
            images = self._images_wanting_a_boundary(plate_format)
        except ReviewPersistenceError as error:
            operations_log.problem("well-prefetch-refused", reason=str(error))
            return
        if not images:
            return
        detector = self.well_detector
        found: list[DetectedBoundary] = []

        def work() -> None:
            detect_boundaries(
                detector,
                images,
                found.append,
                lambda: self._calibration_prefetch_stop or self._walk_is_racing(),
                lambda image: image.image_key in self._calibration_decided,
            )

        self._calibration_prefetch_busy = True
        self._calibration_prefetch_stop = False
        self._calibration_prefetch_found = found
        self._calibration_prefetch_set = image_set.id
        self._calibration_prefetch_format = plate_format
        worker = threading.Thread(target=work, name="xtalflow-wells", daemon=True)
        self._calibration_prefetch_worker = worker
        operations_log.event(
            "well-prefetch-started", image_set=image_set.id, images=len(images)
        )
        try:
            worker.start()
        except RuntimeError as error:
            # Same as scoring: the flag is what says a run is underway, so
            # leaving it raised would mean no plate is ever detected ahead
            # again. The walk still detects on arrival.
            self._calibration_prefetch_busy = False
            self._calibration_prefetch_found = []
            self._calibration_prefetch_worker = None
            operations_log.problem("well-prefetch-refused", reason=str(error))
            return
        self._calibration_prefetch_poll.start()

    def _walk_is_racing(self) -> bool:
        """True while the walk is detecting wells for itself, at full speed.

        Then there is no spare core to detect ahead on, and a worker that
        went on would be one image in front of the walk - which is the worst
        place to be, because both take the same tenth of a second, so the
        walk reaches each image exactly as the worker starts it and detects
        it again. Standing down leaves the walk exactly as fast as it was
        before any of this existed.

        At full speed, and not merely moving: a person stepping through a
        plate leaves most of each step idle, and a worker held off through
        those idle parts never gets ahead at all. The gap between the last
        two detections says which it is - a walk at full speed cannot step
        faster than it detects.
        """
        if self._walk_step_gap >= WALK_AT_FULL_SPEED_SECONDS:
            return False
        return time.monotonic() - self._walk_detected_at < WALK_IS_RACING_SECONDS

    def _images_wanting_a_boundary(
        self, plate_format: PlateFormat
    ) -> tuple[CrystalImage, ...]:
        """The plate's images with no boundary and no refusal, in walk order.

        In walk order because the first wells detected should be the first
        ones reached, whatever order the walk is in.
        """
        if self.controller is None:
            return ()
        wanted: list[CrystalImage] = []
        for index in self.controller.walk_order:
            image = self.controller.plate.images[index]
            lens = plate_format.lens_for(image.drop_number)
            service = self._calibration_service_for(lens.physical_diameter_mm)
            if service.held(image) is None and service.refusal_for(image) is None:
                wanted.append(image)
        return tuple(wanted)

    def _take_prefetched_calibrations(self) -> None:
        """Keep what the worker has found so far, on this thread."""
        worker = self._calibration_prefetch_worker
        results = self._calibration_prefetch_found
        plate_format = self._calibration_prefetch_format
        # Asked before anything is taken: a worker that let go between two
        # polls has already appended everything it is going to.
        still_working = worker is not None and worker.is_alive()
        if self._closing:
            # The window is going and its database with it. What the worker
            # found belongs to a review nobody is holding open any more, and
            # a read of a closed database raises - out of a slot, which ends
            # the process. Let the answers go; the plate keeps what it had.
            self._end_calibration_prefetch(announce=False)
            return
        active = self.project_controller.active_image_set
        if (
            plate_format is None
            or active is None
            or active.id != self._calibration_prefetch_set
        ):
            # The plate changed under the run, and what it found belongs to
            # the store of the plate that left.
            self._end_calibration_prefetch(announce=False)
            return
        while results:
            found = results.pop(0)
            lens = plate_format.lens_for(found.image.drop_number)
            service = self._calibration_service_for(lens.physical_diameter_mm)
            try:
                if service.decision_for(found.image) is not None:
                    # Decided on this thread while the worker was working on
                    # it. The worker is here to answer for images nobody has
                    # an answer for; writing its detection in now would take
                    # back a boundary somebody confirmed or drew by hand, and
                    # it would do it quietly, a moment after they did it.
                    self._calibration_decided.add(found.image.image_key)
                    continue
                if found.boundary is not None:
                    service.record(found.image, found.boundary)
                elif found.about_the_image:
                    service.refuse(found.image.image_key, found.refusal)
                else:
                    continue  # The share said nothing about this image.
            except ReviewPersistenceError as error:
                # Keeping them is the whole point, so stop rather than detect
                # a plate's worth with nowhere to put it. Reading is in here
                # too: this runs on a timer, and after the window has closed
                # its database is closed as well. An error let out of a slot
                # ends the process.
                self._calibration_prefetch_stop = True
                operations_log.problem("well-prefetch-not-kept", reason=str(error))
                break
            self._calibration_decided.add(found.image.image_key)
        if still_working and not self._calibration_prefetch_stop:
            return
        self._end_calibration_prefetch()

    def _end_calibration_prefetch(self, announce: bool = True) -> None:
        """Stop polling and let go of the run's images and answers."""
        self._calibration_prefetch_poll.stop()
        self._calibration_prefetch_stop = True
        self._calibration_prefetch_busy = False
        self._calibration_prefetch_worker = None
        self._calibration_prefetch_found = []
        self._calibration_prefetch_format = None
        if announce:
            operations_log.event(
                "well-prefetch-finished", image_set=self._calibration_prefetch_set
            )
        self._calibration_prefetch_set = ""

    def _apply_crystal_order(self) -> None:
        """Put the walk in the order the checkbox asks for, without moving."""
        if self.controller is None:
            return
        if self.crystal_first_input.isChecked() and self._crystal_scores:
            keys = [image.image_key for image in self.controller.plate.images]
            self.controller.set_walk_order(
                crystal_first_order(keys, self._crystal_scores)
            )
        else:
            self.controller.set_walk_order(None)
        self._update_review_summary()
        self._refresh_plate_map()
        # The walk is in a different order, so what is worth detecting first
        # has changed. Nothing is detected twice: what is already found is
        # in the store this reads.
        self._prefetch_calibrations_when_free()

    def _share_pressed(self, key: str) -> None:
        """Say what the last reading found, then mount it or look again.

        A lamp that is green is a reading and nothing to act on, so it is
        read again and that is all. A lamp that is red is the one thing
        anybody wants to do about it - mount the share - and this site has
        written down the command for it, or it has not.

        Only when asked, never on a timer: mounting a host that is switched
        off waits for the CIFS connect timeout, and the ECHO PC is switched
        off most days on purpose.
        """
        detail = self.workspace_sidebar.share_state_detail(key)
        state = next(
            (item for item in self._share_states if item.key == key), None
        )
        command = self.settings.mount_command(key)
        if command is None or state is None or state.mounted:
            if detail:
                self.status_message_label.show_message(detail, 8000)
            self._check_shares()
            return
        self._mount_share(state, command)

    def _root_password_for_mounting(self, state: ShareState) -> str | None:
        """Root's password, asked for once and kept for the session only.

        Mounting cifs needs CAP_SYS_ADMIN, so a site that cannot give the
        account the one command any other way gives it root's password
        instead. Asked for, never stored: it lives in this window's memory
        and goes when the window does. Nothing writes it down, because
        nothing that writes it down can be taken back.

        Once per session rather than once per share, because a reboot
        leaves every share unmounted and the shares are then mounted one
        after another - five dialogs for one decision.

        None means the dialog was cancelled, which is not an error.
        """
        if self._root_password is not None:
            return self._root_password
        given, pressed = QInputDialog.getText(
            self, f"Mount {state.label}",
            f"Mounting {state.label} needs root on this computer.\n"
            f"{state.path}\n\n"
            "Root's password is used to run this site's mount command and is "
            "kept only until XtalFlow is closed.",
            QLineEdit.Password,
        )
        if not pressed or not given:
            return None
        self._root_password = given
        return given

    def _mount_share(self, state: ShareState, command) -> None:
        """Run the site's mount command for one share, then read it again.

        What the command did and what is now mounted are two questions. The
        reading afterwards answers the second, and it is the one the lamp
        shows: a command can exit 0 having mounted something else, and a
        share can be mounted and still not answer.
        """
        password = ""
        if command.as_root:
            password = self._root_password_for_mounting(state)
            if password is None:
                self.status_message_label.show_message(
                    f"{state.label} was not mounted", 5000
                )
                return
        self.status_message_label.show_message(f"Mounting {state.label}…", 0)
        try:
            attempt = self._run_in_background(
                f"Mounting {state.label}…",
                (lambda: mount_share_as_root(command, state.path, password))
                if command.as_root
                else (lambda: mount_share(command, state.path)),
            )
        except OSError as error:
            attempt = MountAttempt(state.key, False, str(error), 0.0)
        if command.as_root and not attempt.ran and (
            "password was not accepted" in attempt.detail
        ):
            # Kept for the session only while it works. A wrong one kept
            # would refuse every share for the rest of the day and look
            # like the shares refusing.
            self._root_password = None
        # The share, the mountpoint, how it ended and how long it took. Never
        # the command or anything it said: this site's command carries the
        # share's password on its own command line, and a log is read by
        # more people and kept for longer than a screen.
        operations_log.event(
            "share-mount",
            key=state.key,
            path=state.path,
            ran=attempt.ran,
            status=attempt.exit_status,
            seconds=round(attempt.seconds, 2),
        )
        self._look_at_shares_once(LOOK_DEADLINE_SECONDS)
        self._check_shares()
        if attempt.ran and self.share_is_mounted(state.key):
            self.status_message_label.show_message(f"{state.label} is mounted", 8000)
            return
        if attempt.ran:
            self.status_message_label.show_message(
                f"{state.label}: the mount command succeeded, but the folder is "
                "still not a mounted share",
                12000,
            )
            return
        QMessageBox.warning(
            self, f"{state.label} was not mounted",
            f"{state.label} was not mounted.\n\n{state.path}\n"
            f"{attempt.detail[:1].upper() + attempt.detail[1:]}\n\n"
            "Mounting needs root on this computer. If this is a permission "
            "refusal, the administrator has to allow the one command, or the "
            "command has to be the kind that asks for root's password - "
            "XtalFlow cannot mount the share itself.",
        )

    def _check_shares(self) -> None:
        """Read every share off this thread and mark the panel's buttons.

        Never on this thread: asking a dropped SMB mount whether it is a
        folder can take the best part of a minute, and the window would be
        frozen for all of it.

        The reading always finishes, because it will not wait for a share
        that has stopped answering - so this flag cannot be left set by a
        look that never returns, which would have stopped every later
        reading and frozen the lamps at values nothing on screen dated.
        """
        if self._share_check_busy:
            return
        settings = self.settings
        reader = self._share_reader
        found: dict[str, object] = {}

        image_root = self._image_root()

        def work() -> None:
            try:
                found["states"] = reader.read(settings, image_root=image_root)
            except OSError as error:  # a mount table that cannot be read
                found["error"] = error

        self._share_check_busy = True
        self.workspace_sidebar.show_share_states(
            self._share_states, checking=bool(self._share_states)
        )
        self._share_found = found
        self._share_worker = threading.Thread(
            target=work, name="xtalflow-shares", daemon=True
        )
        try:
            self._share_worker.start()
        except RuntimeError as error:
            # Out of threads, or the interpreter is shutting down. Left as it
            # was, the flag would stop every later reading and the lamps would
            # stand at values nothing on screen dated.
            self._share_worker = None
            self._shares_read({"error": error})
            return
        self._share_poll.start()

    def _poll_share_reading(self) -> None:
        worker = self._share_worker
        if worker is not None and worker.is_alive():
            return
        self._share_poll.stop()
        self._shares_read(self._share_found)

    def _shares_read(self, found: dict) -> None:
        self._share_check_busy = False
        states = found.get("states")
        if states is None:
            self.workspace_sidebar.show_share_states(self._share_states)
            return
        changed = states != self._share_states
        if changed:
            # Every change, not the current reading: a share that dropped at
            # 09:12 and came back at 09:40 is the whole explanation of a
            # worksheet that went to the held folder, and asking afterwards
            # only ever gets the answer as it is now.
            was = {state.key: state for state in self._share_states}
            for state in states:
                before = was.get(state.key)
                if before is None or (before.mounted, before.exists) != (
                    state.mounted, state.exists
                ):
                    operations_log.event(
                        "share",
                        key=state.key,
                        mounted=state.mounted,
                        exists=state.exists,
                        path=state.path,
                        detail=state.detail,
                    )
        if any(state.key == IMAGE_SHARE and state.exists for state in states):
            # The share answered a reading, so whatever a read of it made of
            # it before is out of date.
            self._share_dropped = False
        self._share_states = states
        self.workspace_sidebar.show_share_states(states)
        if changed:
            # Whatever is on screen was drawn from the reading before this
            # one. The Worksheets step in particular says which instrument is
            # away and where its worksheet will wait, and that line has to
            # arrive by itself: the step cannot ask the shares without
            # freezing the window for as long as the dead one takes to answer.
            self.experiments.shares_were_read()

    def _look_at_shares_once(self, deadline_seconds: float | None = None) -> None:
        """Read the image share now, waiting at most the startup deadline.

        Through the window's own reader, so a share whose look is still out
        when this ends is not asked again by the readings that follow: the
        look that is already out answers for it when it returns.

        Only the image share's answer is waited for, and only its answer is
        kept. The ECHO PC is switched off most days on purpose, and a
        reading taken because a plate is about to be read must not carry its
        deadline - nor say on the way past that an instrument is away, which
        is the panel's reading to make and is made a moment later.

        ``deadline_seconds`` is the reader's own where a person is waiting
        on the answer and would rather wait than be refused.
        """
        if deadline_seconds is None:
            deadline_seconds = STARTUP_SHARE_LOOK_SECONDS
        try:
            states = self._share_reader.read(
                self.settings, deadline_seconds, wait_for=(IMAGE_SHARE,),
                image_root=self._image_root(),
            )
        except OSError:
            # A mount table that cannot be read. Nothing is known, which
            # reads as answering, which is what was true before this call.
            return
        image_share = tuple(
            state for state in states if state.key == IMAGE_SHARE
        )
        if image_share and image_share[0].exists:
            self._share_dropped = False
        if image_share:
            self._share_states = image_share + tuple(
                state for state in self._share_states if state.key != IMAGE_SHARE
            )

    def _image_root(self) -> Path | None:
        """The folder the images are being read from, if it can be asked.

        The repository's, not the settings': the window is given a
        repository, and that is what reads the share. A reading taken at the
        configured folder instead would refuse the images at a folder
        nothing was reading - which is exactly what it did to a window built
        on one folder while the settings named another.

        None for a repository that keeps no root, where the configured
        folder is the best there is.
        """
        root = getattr(self.repository, "root", None)
        return Path(root) if root is not None else None

    def _say_images_are_unavailable(self, error: Exception) -> None:
        """Put the reason on the status line and the path in the tooltip.

        str() on this error leads with the share - "plate images on
        /smbmount/rmserver/RockMakerStorage/WellImages cannot be read:" -
        and the reason is the tail. The line is 280 pixels wide: measured
        there at 12 pt, the whole sentence wants 912 and was drawn as "plate
        images on /smbmount/rm…", which says nothing at all. The reason
        alone wants 217 and fits.

        The path is worth reading when a mountpoint is wrong, so it keeps
        the tooltip.
        """
        reason = getattr(error, "reason", "") or str(error)
        self.status_message_label.show_message(
            reason[:1].upper() + reason[1:], detail=str(error)
        )

    def _nothing_to_show(self, error: Exception) -> Exception:
        """Empty the canvas, because the well it was drawn for has moved on.

        By the time the image is read the move has happened: the plate map
        and the path beside it are on the new well while the canvas still
        holds the last well's picture and its positions. Left there it is
        not a stale picture - it is the wrong well under the right name, and
        a position placed on it, or a boundary confirmed on it, would be
        recorded against the well the controller moved to.
        """
        self.image_canvas.clear_image()
        self._manual_calibration_points = None
        # No well is on screen, so the window does not know which well is.
        # Left as it was, the Well field and every message built from it
        # named the last well successfully shown - on the plate open before
        # the share went, while the controller had moved on three wells and
        # a plate. Nothing records it, so nothing was written down wrong;
        # pressing Escape in the field put that address back, and it is not
        # a well of the plate now open.
        self._current_well_address = ""
        self.well_input.setText("")
        return error

    def _is_on_the_image_share(self, path: Path) -> bool:
        """Whether this file is one the image share answers for."""
        root = self._image_root()
        return root is not None and (path == root or root in path.parents)

    def _why_the_image_would_not_read(self, path: Path, seconds: float) -> Exception:
        """A file that is not an image, or the share - told apart by the clock.

        Nothing else is asked, and that is the point: asking the share why
        would be another ten seconds. How long the read took says which it
        was. A file that is not an image fails as soon as the decoder has
        read its header; a file on a share that has gone fails when the
        mount gives up.

        It mattered because this read does not go through the repository.
        Everything else learnt that a share had gone from the repository
        refusing, while the one thing the user actually does - open the next
        well - paid the ten seconds again at every click and ended in
        "invalid image", naming the file as though the file were at fault.

        A damaged file on a share that is merely slow reads as the share. A
        reading is asked for straight away and takes it back, so the cost of
        being wrong that way is one plate click, not a session.
        """
        if seconds < IMAGE_READ_IS_THE_SHARE_SECONDS:
            return ValueError(f"invalid image: {path}")
        self._note_the_share_failed()
        self._check_shares()
        return ImageSourceUnavailable(
            self._image_root() or path,
            f"the share did not answer for {path.name}",
        )

    def _note_the_share_failed(self) -> None:
        """A read of the image share failed. Record it; touch nothing.

        Called from inside the repository, on whatever thread was reading,
        so it may only set this flag - no widget, no timer, no database.

        What it buys: a share that drops in the middle of a session is not
        in any reading yet, and the readings come round once a minute, so
        every plate opened in that minute paid the share's own ten-second
        timeout to be told what the click before it had already found out.
        Now the first one pays it and the rest are refused at once. Cleared
        by the next reading that finds the share there, so a share that
        comes back is not shut out by what it did while it was away.
        """
        self._share_dropped = True

    def image_share_is_answering(self) -> bool:
        """Whether the image share is answering at all, as far as is known.

        Not whether it is mounted: a site that keeps its images in a folder
        of its own is answering, and so is a test. What this rules out is
        the share that has stopped answering, where one ``is_dir`` costs ten
        seconds and the thread that draws would pay it.

        A read that failed counts, and counts first: it is newer than any
        reading, and it is the share's own answer rather than a reading of
        the folder it is mounted on.

        Unknown reads as answering, so a read that would have worked is
        never refused on a guess.
        """
        if self._share_dropped:
            return False
        for state in self._share_states:
            if state.key == IMAGE_SHARE:
                return state.exists
        return True

    def share_is_mounted(self, key: str) -> bool:
        """Whether the last reading found this share mounted.

        From the reading the panel's lamps already make on a worker thread,
        so that asking costs nothing and cannot block: a dropped SMB mount
        answers ``is_dir`` only after the best part of a minute. Unknown
        before the first reading has come back, which reads as not mounted -
        whatever waits on it waits for the next pass instead of the window.
        """
        return any(
            state.key == key and state.mounted for state in self._share_states
        )

    def shares_found_away(self) -> dict[str, str]:
        """Instrument shares the last reading found unmounted, and why.

        From the reading the panel's lamps already make on a worker thread.
        Asking the shares themselves is what froze the window: ``is_dir`` on a
        dropped SMB mount answers only after the best part of a minute, and
        the Worksheets step asks on every refresh.

        Empty before the first reading has come back. Nothing is called away
        on a guess - a share named here is drawn as unreachable and its
        worksheet routed to the folder that waits, which would be wrong for a
        share that is in fact up. The save itself looks at the real folders on
        a worker thread, so being out of date here costs a correction on
        screen, never a file in the wrong place.
        """
        require_mounts = self.settings.require_network_instrument_mounts
        return {
            state.key: state.detail
            for state in self._share_states
            if state.key != IMAGE_SHARE
            and not state.mounted
            # A folder that is simply a local folder is perfectly usable at a
            # site that has not asked for mounted shares - a test setup, or a
            # machine that keeps its instrument folders on its own disk.
            and (require_mounts or not state.exists)
        }

    def _positions_outside(self, calibration) -> int:
        """How many of this image's positions fall beyond the well boundary."""
        if calibration is None or self.controller is None:
            return 0
        return sum(
            1 for target in self.controller.current_targets
            if not calibration.contains(target.x_px, target.y_px)
        )

    def _open_calibration_inspector(self) -> None:
        self.calibration_inspector.open_below(self.calibration_adjust_button)

    def _toggle_auto_confirm_for_active_plate(self, enabled: bool) -> None:
        image_set = self.project_controller.active_image_set
        if image_set is None:
            return
        if enabled:
            self._auto_well_opted_out_image_sets.discard(image_set.id)
            self._trusted_auto_well_image_sets.add(image_set.id)
            try:
                self.project_controller.confirm_valid_automatic_calibrations(
                    self.auto_confirm_confidence_input.value() / 100,
                    image_set.id,
                )
            except ReviewPersistenceError as error:
                self._trusted_auto_well_image_sets.discard(image_set.id)
                self.auto_confirm_plate_checkbox.blockSignals(True)
                self.auto_confirm_plate_checkbox.setChecked(False)
                self.auto_confirm_plate_checkbox.blockSignals(False)
                self._show_persistence_error(error)
                return
            self._load_current_calibration()
            self.status_message_label.show_message(
                "Automatic well confirmation enabled for this plate", 4000
            )
        else:
            self._trusted_auto_well_image_sets.discard(image_set.id)
            self._auto_well_opted_out_image_sets.add(image_set.id)
            self.status_message_label.show_message(
                "Automatic well confirmation disabled for this plate", 3000
            )
        self._calibration_changed()

    def _change_auto_confirm_confidence(self, percent: int) -> None:
        preferences = replace(
            self.user_preferences, auto_confirm_confidence_percent=percent
        )
        try:
            self.preferences_store.save(preferences)
        except OSError as error:
            self.status_message_label.show_message(
                f"Could not save user preferences: {error}", 5000
            )
            return
        self.user_preferences = preferences
        self.status_message_label.show_message(
            f"Auto-confirm confidence saved at {percent}%", 3000
        )
        if self.auto_confirm_plate_checkbox.isChecked():
            self._toggle_auto_confirm_for_active_plate(True)
        else:
            # The button next to it counts from this number, so the count on
            # its face has just gone stale.
            self._refresh_target_summary()

    def _auto_detect_calibration(self) -> None:
        current = self.current_calibration
        if current is not None and current.confirmed:
            method = (
                "manual three-point"
                if current.method is CalibrationMethod.MANUAL_THREE_POINT
                else "confirmed automatic"
            )
            if QMessageBox.question(
                self,
                "Replace well calibration",
                f"Replace the {method} well boundary with a new automatic detection?"
                "\n\nSoaking positions on this image will be converted with the "
                "new boundary.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            ) != QMessageBox.Yes:
                return
        self._cancel_manual_calibration()
        self._load_current_calibration(force_detection=True)

    def _accept_current_calibration(self) -> None:
        if self.calibration_service is None or self.current_calibration is None:
            return
        try:
            self.current_calibration = self.calibration_service.confirm(
                self.current_calibration
            )
        except ReviewPersistenceError as error:
            self._show_persistence_error(error)
            return
        self._show_current_boundary(moved=True)
        if self._advance_once_confirmed:
            self._advance_once_confirmed = False
            left = self._current_well_address or "this well"
            if self.show_next():
                self.status_message_label.show_message(
                    f"{left} · boundary confirmed → "
                    f"{self._current_well_address or 'next well'}",
                    4000,
                )
                return
        self.status_message_label.show_message("Well calibration confirmed", 3000)

    def _start_manual_calibration(self) -> None:
        if self.controller is None:
            return
        self._manual_calibration_points = []
        self.calibration_inspector.hide()
        self.image_canvas.set_calibration_points(())
        self.calibration_label.setText(
            "Click three points on the outer well edge · right-click or Esc cancels"
        )
        self.calibration_label.setStyleSheet(theme.status_style("attention"))
        self.calibration_accept_inline_button.hide()
        self.image_canvas.setFocus(Qt.OtherFocusReason)

    def _finish_manual_calibration(self) -> None:
        if (
            self.controller is None
            or self.calibration_service is None
            or self._manual_calibration_points is None
        ):
            return
        points = tuple(self._manual_calibration_points)
        try:
            calibration = self.calibration_service.save_manual_three_point(
                self.controller.current_image, points
            )
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot calibrate well", str(error))
            self._cancel_manual_calibration()
            return
        self._manual_calibration_points = None
        self.image_canvas.set_calibration_points(())
        self.current_calibration = calibration
        self._show_current_boundary(moved=True)

    def _cancel_manual_calibration(self) -> None:
        self._manual_calibration_points = None
        self.image_canvas.set_calibration_points(())
        if self.current_calibration is not None:
            self._show_current_boundary(moved=False)

    def _change_auto_advance_target_count(self, count: int) -> None:
        preferences = replace(
            self.user_preferences, auto_advance_target_count=count
        )
        try:
            self.preferences_store.save(preferences)
        except OSError as error:
            self.auto_advance_input.blockSignals(True)
            self.auto_advance_input.setValue(
                self._global_auto_advance_target_count
            )
            self.auto_advance_input.blockSignals(False)
            self.status_message_label.show_message(
                f"Could not save user preferences: {error}", 5000
            )
            return
        self.user_preferences = preferences
        self._global_auto_advance_target_count = count
        if self.controller is None:
            return
        try:
            self.controller.change_auto_advance_target_count(count)
        except ReviewPersistenceError as error:
            # The user-level setting remains authoritative even if the legacy
            # plate checkpoint cannot be updated.
            self.controller.preferences.auto_advance_target_count = count
            self._show_persistence_error(error)
            return
        self.status_message_label.show_message(
            f"Next well after {counted(count, 'position')} · saved", 3000
        )
        self._update_review_summary()

    def _change_image_filter(self) -> None:
        if self.controller is None:
            return
        image_filter = self.image_filter_input.currentData()
        try:
            moved = self.controller.change_image_filter(image_filter)
        except ReviewPersistenceError as error:
            self._show_persistence_error(error)
            return
        if not moved and not self.controller.current_matches_filter:
            moved = self._move_across_image_sets(1)
            if not moved:
                moved = self._move_across_image_sets(-1)
            if moved:
                return
        if moved:
            self._show_current_image()
            self._set_save_status("saved")
        else:
            self._update_review_summary()
            self._update_navigation()

    def _go_to_entered_well(self) -> None:
        if self.controller is None:
            return
        normalized = self._normalize_well_address(self.well_input.text())
        destination = self._well_destinations.get(normalized.casefold())
        if destination is None:
            self._reject_well_entry()
            return
        address, image_index = destination
        self.well_input.setText(address)
        self.well_input.setStyleSheet("")
        if image_index == self.controller.image_index:
            self._current_well_address = address
            return
        try:
            moved = self.controller.move_to(image_index)
        except STORE_ERRORS as error:
            QMessageBox.warning(self, "Cannot go to well", str(error))
            return
        if moved:
            self._show_current_image()
            self._set_save_status("saved")

    @staticmethod
    def _normalize_well_address(value: str) -> str:
        match = re.fullmatch(r"\s*([A-Ha-h])0?([1-9]|1[0-2])([A-Za-z])\s*", value)
        if match is None:
            return value.strip()
        row, column, suffix = match.groups()
        return f"{row.upper()}{int(column):02d}{suffix.lower()}"

    def _reject_well_entry(self) -> None:
        self.well_input.setText(self._current_well_address)
        self.well_input.setStyleSheet(f"border: 1px solid {theme.ERROR};")
        self.status_message_label.show_message("Invalid or unavailable subwell", 2000)
        QTimer.singleShot(800, lambda: self.well_input.setStyleSheet(""))

    def _restore_current_well_address(self) -> None:
        self.well_input.setText(self._current_well_address)
        self.well_input.setStyleSheet("")

    def _update_review_summary(self) -> None:
        if self.controller is not None:
            positions = len(self.controller.current_targets)
            review_state = (
                "reviewed"
                if self.controller.session.is_reviewed(self.controller.current_image)
                else "not reviewed yet"
            )
            filtered = len(self.controller.filtered_indices)
            total = len(self.controller.plate.images)
            matches = "" if filtered == total else f" · {filtered} images match filter"
            scoring = f" · {self._crystal_scoring_text}" if self._crystal_scoring_text else ""
            others = self.experiments._other_experiments_using_current_image()
            used = f" · △ also used in {', '.join(others)}" if others else ""
            self.well_progress_label.setText(f"This well · {positions} of")
            self.review_summary_label.setText(
                f"{review_state}{matches}{scoring}{used}".lstrip(" ·")
            )
            self.review_summary_label.setStyleSheet(
                theme.status_style("attention") if others else ""
            )
        if self.project_controller.active_project is None:
            return
        try:
            per_image_set = self.project_controller.image_set_review_statistics(
                listed_only=True
            )
        except IMAGE_SOURCE_ERRORS:
            self._update_navigation()
            return
        self.image_set_model.set_statistics(per_image_set)
        self._list_plates_when_free()
        self._update_navigation()
        if (
            self.experiments.current_editor is not None
            and self.experiments._current_step is WorkflowStep.SELECT_WELLS
        ):
            self._selection_sync_timer.start()

    def _update_navigation(self) -> None:
        self.previous_button.setEnabled(
            self.controller is not None
            and (
                self.controller.can_move_previous
                or self.project_controller.has_adjacent_image_set(-1)
            )
        )
        self.next_button.setEnabled(
            self.controller is not None
            and (
                self.controller.can_move_next
                or self.project_controller.has_adjacent_image_set(1)
            )
        )

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if self.experiments.current_editor is not None:
            self.experiments._refresh_experiment_status(self.experiments.current_editor)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._share_check_timer.stop()
        # Scoring a plate is thirty seconds of worker thread; it has to be
        # told, or it goes on reading images for a window that is gone. The
        # poll keeps running on purpose: it is what notices the worker let go
        # and keeps the part of the plate that was scored. The timer is this
        # window's child, so it dies with it either way.
        self._crystal_stop_scoring = True
        # The same for detecting wells ahead of the walk: told to stop, it
        # stops before the next image rather than at the end of the plate.
        # Its poll goes on running, as scoring's does, because it is what
        # notices the worker let go. What it must not do now is touch the
        # database: see _take_prefetched_calibrations.
        self._calibration_prefetch_stop = True
        self._calibration_prefetch_restart.stop()
        self._plate_listing_stop = True
        for editor in tuple(self.experiments._editors.values()):
            self.experiments._leave_experiment(editor)
        while self.controller is not None:
            try:
                self.controller.checkpoint_current()
                self._set_save_status("saved")
                break
            except ReviewPersistenceError as error:
                self._set_save_status("failed")
                answer = QMessageBox.warning(
                    self,
                    "Review was not saved",
                    f"{error}\n\nRetry, close without saving, or cancel closing?",
                    QMessageBox.Retry | QMessageBox.Discard | QMessageBox.Cancel,
                    QMessageBox.Retry,
                )
                if answer == QMessageBox.Retry:
                    continue
                if answer == QMessageBox.Cancel:
                    event.ignore()
                    return
                break
        # Only here, and not at the top: the save above can end in Cancel,
        # which leaves the window open and its database fine. Set early and
        # never cleared, one cancelled close turned detecting ahead off for
        # the rest of the session, silently - every plate opened after it
        # started a worker, had its answers thrown away 200 ms later, and
        # paid the full tenth of a second again at every step of the walk.
        self._closing = True
        self._keep_local_files_young.stop()
        self._mirror_has_something_to_say.stop()
        self._root_password = None
        if self.review_store is not None:
            self.review_store.close()
        # After the store is closed, so that what goes to the share is the
        # database as it finally stands and not as it was mid-sentence.
        copying_stopped = True
        if self.database_mirror is not None:
            copying_stopped = self.database_mirror.close()
        # After the store and not before: while the database is open this
        # window is the one holding it, and the next one must keep being
        # told so. And not at all while a copy is still in flight - the lock
        # is what says this window owns the database, and a thread still
        # writing to the share owns it too. The process ending lets the
        # lock go a moment later, and takes that thread with it.
        if self.single_instance is not None and copying_stopped:
            self.single_instance.release()
        super().closeEvent(event)

    def _read_images(self, message: str, task: Callable[[], T]) -> T | None:
        """Run a read of the image share, offering to look again while it fails.

        None means the user gave up. XtalFlow cannot mount the share itself, so
        trying again only checks whether it has come back.
        """
        attempts = 0
        while True:
            try:
                return self._run_in_background(message, task)
            except ImageSourceUnavailable as error:
                attempts += 1
                if self._ask_to_try_again(error, attempts) != QMessageBox.Retry:
                    return None
                # The refusal may have come from the last reading of the
                # shares rather than from the share itself. Without a fresh
                # one, Retry is answered by the same reading that just said
                # no, and the share could be back for minutes before the
                # window would try it.
                self._run_in_background(
                    "Checking the image share…",
                    # The reader's own deadline, not startup's: the user is
                    # waiting on this answer and would rather wait a moment
                    # longer than be refused by a share that is merely slow.
                    lambda: self._look_at_shares_once(LOOK_DEADLINE_SECONDS),
                )

    def _ask_to_try_again(self, error: ImageSourceUnavailable, attempts: int) -> int:
        reason = error.reason.rstrip(".")
        text = (
            "Plate images cannot be read from the RockMaker share.\n\n"
            f"{error.root}\n{reason[:1].upper() + reason[1:]}.\n\n"
            "XtalFlow cannot connect the share itself. Try again once it is "
            "back, or cancel."
        )
        if attempts > 1:
            # The administrator needs to know which computer lost its mount.
            text += (
                "\n\nStill unavailable. Ask the administrator to check the "
                f"RockMaker share on this computer:\n{socket.gethostname()} · "
                f"{error.root} · {reason}"
            )
        return QMessageBox.warning(
            self, "Plate images unavailable", text,
            QMessageBox.Retry | QMessageBox.Cancel,
            QMessageBox.Retry,
        )

    def _show_persistence_error(self, error: ReviewPersistenceError) -> None:
        self._set_save_status("failed")
        self.status_message_label.show_message(f"Not saved: {error}")
        QMessageBox.warning(self, "Review was not saved", str(error))

    def _run_in_background(self, message: str, task: Callable[[], T]) -> T:
        """Run slow network or share I/O without freezing the window.

        The task runs on a worker thread and must not touch Qt widgets or the
        SQLite review store. User input is excluded until it finishes, so the
        plan cannot change underneath it, while the window keeps repainting.
        """
        outcome: dict[str, object] = {}

        def work() -> None:
            try:
                outcome["result"] = task()
            except BaseException as error:  # noqa: BLE001 - re-raised on the UI thread
                outcome["error"] = error

        worker = threading.Thread(target=work, name="xtalflow-io", daemon=True)
        # The name goes in the text, not only the title. A window-modal dialog
        # is drawn as a sheet on macOS, and a sheet has no title bar: the title
        # set below is never shown there, which left a small nameless box with
        # a striped bar as the only thing on screen while a share was slow.
        progress = QProgressDialog(f"{APP_TITLE}\n\n{message}", None, 0, 0, self)
        progress.setWindowTitle(APP_WINDOW_TITLE)
        progress.setWindowModality(Qt.WindowModal)
        # QProgressDialog's own delayed show ignores later setMinimumDuration
        # calls, so reveal it explicitly only when the work is not instant.
        progress.setMinimumDuration(2**31 - 1)
        reveal = QTimer()
        reveal.setSingleShot(True)
        reveal.timeout.connect(progress.show)
        loop = QEventLoop()
        poll = QTimer()
        poll.setInterval(20)
        poll.timeout.connect(lambda: None if worker.is_alive() else loop.quit())
        worker.start()
        reveal.start(400)
        poll.start()
        loop.exec_(QEventLoop.ExcludeUserInputEvents)
        poll.stop()
        reveal.stop()
        progress.close()
        progress.deleteLater()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["result"]

    def _say_what_the_mirror_said(self) -> None:
        """Show what the copying has queued up, on this thread.

        All of it used to be a log line and nothing else, in a program
        launched from a desktop icon. One of these means every change made
        from now on will be lost, which is not a thing to leave in a file
        nobody opens.
        """
        if self.database_mirror is None:
            return
        for urgency, sentence in self.database_mirror.things_to_tell():
            self.status_message_label.show_message(sentence)
            if urgency == "stop":
                QMessageBox.warning(self, "The database has gone", sentence)

    def _show_how_the_share_copy_stands(self) -> None:
        """Say on the screen when the share has fallen behind, and nothing else.

        This is the one thing a stalled share does not announce itself. It
        does not fail: the copy neither raises nor returns, so there is no
        error to report and no message to show, and the window goes on
        saying "Saved locally" - which is true, and is the whole of what it
        knows how to say. A researcher works a morning on a machine whose
        share stopped answering at nine, opens the plate on another machine
        in the afternoon, and finds nine o'clock.

        Nothing is wrong with the work. It is on this machine and all of it
        is there. What is wrong is that only this window knows, so this
        says it.
        """
        if self.database_mirror is None:
            return
        standing = self.database_mirror.share_copy()
        # Twice the interval between copies: one tick may be in flight at
        # any moment and that is not news, two in a row have not finished.
        patience = self.database_mirror.every_seconds * 2
        if standing.behind_for(time.time(), patience) is None:
            self.share_copy_status.hide()
            return
        reached = standing.reached_the_share
        where = (
            f"the share has {_clock_time(reached)}"
            if reached is not None
            else "nothing has reached the share"
        )
        trouble = "failing" if standing.failing else "stalled"
        self.share_copy_status.setText(
            f"{theme.SYMBOL_ATTENTION} Share copy {trouble} - {where}"
        )
        self.share_copy_status.setStyleSheet(theme.status_style("attention"))
        self.share_copy_status.setToolTip(
            f"Your work is saved on this machine and none of it is lost.\n"
            f"The copy in {self.database_mirror.home_path.parent} is not "
            f"being kept up to date, so a window opened on another machine "
            f"would see the older one.\n"
            f"Carry on working here. The copying catches up on its own when "
            f"the share answers again."
        )
        self.share_copy_status.show()

    def _touch_local_files(self) -> None:
        """Both files this window keeps on local disk, so neither is swept."""
        if self.single_instance is not None:
            self.single_instance.keep_young()
        if self.database_mirror is not None:
            self.database_mirror.keep_young()

    def handle_unexpected_error(self, error_type, error, error_traceback) -> None:
        """Report an exception raised in a Qt slot instead of letting PyQt abort."""
        if issubclass(error_type, KeyboardInterrupt):
            sys.__excepthook__(error_type, error, error_traceback)
            return
        details = "".join(
            traceback.format_exception(error_type, error, error_traceback)
        )
        # Not operations_log.exception: logging takes the traceback from
        # sys.exc_info(), which an excepthook is called outside of, so that
        # recorded the words "NoneType: None" and nothing else. The traceback
        # goes to stderr and to the error log below; what belongs in the
        # operations log is the one line that can be grepped for, without a
        # cause chain that could carry a signed URL into it.
        operations_log.problem(
            "unhandled-exception",
            thread="qt-slot",
            outcome=error_type.__name__,
            reason=str(error),
        )
        print(details, file=sys.stderr)
        if self.error_log_path is not None:
            try:
                self.error_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.error_log_path.open("a", encoding="utf-8") as stream:
                    # The build beside the time: a traceback in this file is
                    # read days later, and the install is a checkout that has
                    # moved on since. Without it nobody can tell which code
                    # the line numbers in the traceback belong to.
                    stream.write(
                        f"{datetime.now(timezone.utc).isoformat()}"
                        f" {APP_WINDOW_TITLE}\n{details}\n"
                    )
            except OSError:
                pass
        if self._handling_unexpected_error:
            return
        self._handling_unexpected_error = True
        try:
            saved = "There were no review targets to save."
            if self.controller is not None:
                try:
                    self.controller.checkpoint_current()
                    self._set_save_status("saved")
                    saved = "Targets on the current image were saved."
                except Exception:  # noqa: BLE001 - already reporting a failure
                    self._set_save_status("failed")
                    saved = "Targets on the current image could NOT be saved."
            location = (
                f"Details were written to {self.error_log_path}."
                if self.error_log_path is not None
                else "Details were written to the terminal."
            )
            QMessageBox.critical(
                self,
                "Unexpected error",
                f"{error_type.__name__}: {error}\n\n{saved}\n{location}",
            )
        finally:
            self._handling_unexpected_error = False

    def _set_save_status(self, state: str) -> None:
        styles = {
            "saved": (f"{theme.SYMBOL_OK} Saved locally", "ok"),
            "unsaved": (f"{theme.SYMBOL_UNSAVED} Unsaved changes", "attention"),
            "failed": (f"{theme.SYMBOL_ERROR} Save failed", "error"),
        }
        text, kind = styles[state]
        self.save_status_label.setText(text)
        self.save_status_label.setStyleSheet(theme.status_style(kind))

    def _update_zoom_label(self, zoom: float) -> None:
        self.zoom_label.setText(f"{zoom * 100:.0f}%")

def _clock_time(moment: float) -> str:
    """The time on the wall, with the date when it is not today's.

    A window left open overnight against a share that stopped answering at
    teatime would otherwise show a time that reads as this morning.
    """
    when = datetime.fromtimestamp(moment)
    same_day = when.date() == datetime.now().date()
    return when.strftime("%H:%M" if same_day else "%m-%d %H:%M")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Review crystal images from RMServer")
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_SETTINGS.rmserver_root,
        help=f"RMServer image root (default: {DEFAULT_SETTINGS.rmserver_root})",
    )
    parser.add_argument(
        "--library-dir",
        type=Path,
        default=DEFAULT_SETTINGS.fragment_library_directory,
        help="Fragment library CSV directory",
    )
    parser.add_argument(
        "--worksheet-dir",
        type=Path,
        default=DEFAULT_SETTINGS.worksheet_staging_directory,
        help="Local worksheet staging directory",
    )
    parser.add_argument(
        "--crystal-model",
        type=Path,
        default=DEFAULT_SETTINGS.crystal_model_path,
        help="Crystal classifier (.onnx) used to order the review by crystal "
             "score; without one the feature is absent",
    )
    parser.add_argument(
        "--source-plate-dir",
        type=Path,
        default=DEFAULT_SETTINGS.source_plate_record_directory,
        help="Shared source plate record directory (default: "
             f"{DEFAULT_SETTINGS.source_plate_record_directory})",
    )
    parser.add_argument(
        "--echo-dir",
        type=Path,
        help="ECHO 650 worksheet output directory (overrides the configured echo650)",
    )
    parser.add_argument(
        "--shifter0-dir",
        type=Path,
        help="SHIFTER 0 worksheet output directory (overrides the configured shifter0)",
    )
    parser.add_argument(
        "--shifter1-dir",
        type=Path,
        help="SHIFTER 1 worksheet output directory (overrides the configured shifter1)",
    )
    parser.add_argument(
        "--shifter2-dir",
        type=Path,
        help="SHIFTER 2 worksheet output directory (overrides the configured shifter2)",
    )
    parser.add_argument(
        "--allow-local-instrument-dirs",
        action="store_true",
        help="Allow ECHO/SHIFTER directories that are not mounted network shares "
        "(testing only; instruments will not see these files)",
    )
    parser.add_argument(
        "--allow-local-image-root",
        action="store_true",
        help="Allow an image root that is not a mounted network share "
        "(testing only; a local folder stands in for the RockMaker share)",
    )
    parser.add_argument(
        "--examples-dir",
        type=Path,
        help="Folder of lab-approved example images, each with a same-named .txt caption",
    )
    parser.add_argument("--plate", help="Plate code to load at startup")
    parser.add_argument(
        "--plate-format",
        choices=[plate_format.id for plate_format in PLATE_FORMATS],
        help="Plate format ID (required with --plate)",
    )
    parser.add_argument(
        "--review-db",
        type=Path,
        help="SQLite review database (default: application data directory)",
    )
    parser.add_argument("--mxlive-url", default=DEFAULT_SETTINGS.mxlive_base_url)
    parser.add_argument("--mxlive-key", type=Path, default=DEFAULT_SETTINGS.mxlive_key_path)
    parser.add_argument("--mxlive-ca", type=Path, default=DEFAULT_SETTINGS.mxlive_ca_bundle)
    parser.add_argument(
        "--mxlive-config", type=Path, default=SITE_CONFIG_PATH,
        help="site TOML file with MxLive account mappings and [[instruments]] "
        f"(default: {SITE_CONFIG_PATH})",
    )
    return parser


def settings_from_arguments(args: argparse.Namespace) -> ApplicationSettings:
    """Combine built-in defaults, the site TOML file, and command-line overrides."""
    settings = replace(
        DEFAULT_SETTINGS,
        rmserver_root=args.root,
        fragment_library_directory=args.library_dir,
        worksheet_staging_directory=args.worksheet_dir,
        source_plate_record_directory=args.source_plate_dir,
        crystal_model_path=args.crystal_model,
        mxlive_base_url=args.mxlive_url,
        mxlive_key_path=args.mxlive_key,
        mxlive_ca_bundle=args.mxlive_ca,
        mxlive_config_path=args.mxlive_config,
        examples_directory=args.examples_dir,
    )
    configured = load_instrument_destinations(args.mxlive_config)
    if configured is not None:
        settings = replace(settings, instruments=configured)
    settings = replace(
        settings,
        mount_commands=load_mount_commands(args.mxlive_config),
        mxlive_updates_match_plate=load_updates_match_plate(args.mxlive_config),
    )
    for instrument_id, directory in (
        (ECHO_650, args.echo_dir),
        (SHIFTER_0, args.shifter0_dir),
        (SHIFTER_1, args.shifter1_dir),
        (SHIFTER_2, args.shifter2_dir),
    ):
        if directory is not None:
            settings = settings.with_instrument_directory(instrument_id, directory)
    return with_network_path_policy(
        settings, args.allow_local_instrument_dirs, args.allow_local_image_root
    )


def _log_qt_messages() -> None:
    """Send Qt's own complaints to the operations log.

    Qt writes to stderr, which on a workstation started from a launcher
    goes nowhere. A missing font, a failed pixmap, a widget painted after
    its parent went away: all of it only ever appeared on a terminal
    nobody was watching.
    """
    def handler(mode, context, message) -> None:
        operations_log.event(
            "qt",
            level=int(mode),
            file=getattr(context, "file", None) or "-",
            line=getattr(context, "line", 0),
            message=message,
        )

    try:
        qInstallMessageHandler(handler)
    except Exception:  # pragma: no cover - never worth failing startup for
        pass


def _say_on_screen(app: QApplication, message: str) -> None:
    """Put a refusal where somebody who double-clicked an icon will see it.

    Every other refusal in ``main`` is a line on stderr, which is right for
    the terminal and invisible to the beamline, where XtalFlow is started
    from a desktop icon: the window would simply never appear. Skipped with
    no display, where there is nobody to read it and a modal dialog would
    wait for a button nobody can press.
    """
    if app.platformName() in ("offscreen", "minimal", ""):
        return
    box = QMessageBox(QMessageBox.Warning, APP_WINDOW_TITLE, message)
    box.exec_()


def main(argv: list[str] | None = None) -> int:
    """Run the program, then leave a copy of its log where it will be found.

    The copy is here and not in closeEvent so that it runs for every way out
    of this function - a refused database, a second window, a bad argument -
    and not only for the window being closed, and so that it runs with the
    window already off the screen. It writes to the home, which at BL-5C is
    the share, and nobody should be looking at a window that is waiting on a
    share. It is bounded; see keep_a_copy.
    """
    code = _run(argv)
    operations_log.keep_a_copy()
    return code


def _run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Before anything that can fail: the first thing worth logging is a
    # startup that did not finish.
    operations_log.configure()
    operations_log.install_exception_hooks()
    _log_qt_messages()
    app = QApplication.instance() or QApplication(
        sys.argv if argv is None else [sys.argv[0], *argv]
    )
    app.setApplicationName("XtalFlow")
    app.setOrganizationName("XtalFlow")
    database_path = args.review_db or (
        Path(QStandardPaths.writableLocation(QStandardPaths.AppDataLocation))
        / DEFAULT_SETTINGS.review_database_filename
    )
    try:
        settings = settings_from_arguments(args)
    except ValueError as error:
        operations_log.problem("startup-refused", reason=str(error))
        print(f"xtalflow-viewer: {error}", file=sys.stderr)
        return 2
    operations_log.record_startup(settings)
    try:
        lock = SingleInstanceLock(database_path)
        already = lock.acquire()
    except OSError as error:
        # No local folder to keep a lock in. Opening anyway is the lesser
        # harm: a second window is a risk, and refusing every window is a
        # certainty.
        operations_log.problem("single-instance-unavailable", reason=str(error))
        lock, already = None, None
    if already is not None:
        operations_log.problem(
            "already-open",
            path=database_path,
            host=already.host or "-",
            pid=already.pid or "-",
        )
        print(f"xtalflow-viewer: {already.sentence()}", file=sys.stderr)
        _say_on_screen(app, already.sentence())
        return 3
    try:
        mirror = MirroredDatabase(database_path)
        working_path = mirror.open()
    except CannotTellWhichCopyIsReal as error:
        operations_log.problem(
            "database-copy-cannot-be-told-apart", home=database_path, reason=str(error)
        )
        print(f"xtalflow-viewer: {error}", file=sys.stderr)
        _say_on_screen(app, str(error))
        if lock is not None:
            lock.release()
        return 5
    except HomeCopyUnreadable as error:
        # The copy on the share cannot be read and there is nothing here.
        # Opening anyway would make an empty database and put it over the
        # only copy left.
        operations_log.problem(
            "database-copy-unreadable", path=database_path, reason=str(error)
        )
        print(f"xtalflow-viewer: {error}", file=sys.stderr)
        _say_on_screen(app, str(error))
        if lock is not None:
            lock.release()
        return 4
    except OSError as error:
        # Nowhere local to put the working file. The share it is, which is
        # what every version before this did.
        operations_log.problem("database-stays-on-the-share", reason=str(error))
        mirror, working_path = None, database_path
    if mirror is not None:
        # Where the database actually is, said once at startup: it is not
        # where it used to be, and somebody reading this log a week from now
        # needs to be able to find it.
        operations_log.event(
            "database-working-copy", working=working_path, home=database_path
        )
    try:
        review_store = SQLiteReviewStore(working_path, home_path=database_path)
    except ReviewPersistenceError as error:
        operations_log.problem(
            "review-store-refused", path=database_path, reason=str(error)
        )
        print(f"xtalflow-viewer: {error}", file=sys.stderr)
        # The same rule as closeEvent, for the same reason: close() always
        # starts the last copy, whether or not the periodic thread had been
        # started, and that copy stalls on the share like any other. The
        # lock says this process owns the database, and it does while a
        # thread is still writing. The process ending lets it go.
        copying_stopped = mirror is None or mirror.close(wait_seconds=1.0)
        if lock is not None and copying_stopped:
            lock.release()
        return 2
    window = ViewerWindow(
        RockMakerImageRepository(
            settings.rmserver_root,
            require_network_mount=settings.require_network_image_root,
        ),
        review_store,
        settings=settings,
    )
    window.error_log_path = database_path.parent / "xtalflow-errors.log"
    window.single_instance = lock
    window.database_mirror = mirror
    if mirror is not None:
        mirror.start()
    if lock is not None or mirror is not None:
        window._keep_local_files_young.start()
    if mirror is not None:
        # Before the first tick, because open() may already have had to set
        # this machine's copy aside, and that is the moment to say so.
        window._say_what_the_mirror_said()
        window._mirror_has_something_to_say.start()
    # PyQt5 aborts the application on an unhandled slot exception unless a
    # custom hook is installed.
    sys.excepthook = window.handle_unexpected_error
    if args.plate:
        if not args.plate_format:
            print("xtalflow-viewer: --plate-format is required with --plate", file=sys.stderr)
            window.close()
            return 2
        plate_format = plate_format_by_id(args.plate_format)
        try:
            window.load_plate(args.plate, plate_format)
        except IMAGE_SOURCE_ERRORS as error:
            print(f"xtalflow-viewer: {error}", file=sys.stderr)
            window.close()
            return 2
    window.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
