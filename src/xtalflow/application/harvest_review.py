"""Gather what is needed to say where an experiment's harvest stands.

Read-only. It opens the files the audit says were written, asks MxLive once
what it already holds, and hands back one row per crystal. Nothing here sends
anything, and no step of it writes to disk.

The order is deliberate: the local audit first, because it decides which
revision and which paths are even in question; then the files, because a file
that cannot be read may be the one holding a contradiction; then MxLive, which
has the last word on what is already recorded.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from ..text import counted
from .labwork_upload import SUCCEEDED as UPLOAD_SUCCEEDED
from .labwork_upload import payloads_by_well
from .worksheet_export import SUCCEEDED as EXPORT_SUCCEEDED
from ..domain.harvest_record import (
    HarvestOutcome,
    HarvestRow,
    plan_harvest_records,
    stray_records,
)
from ..domain.mxlive import MxLiveLabwork
from ..domain.plan_lifecycle import WebDBUploadEvent, WorksheetExportEvent
from ..domain.shifter_results import (
    HarvestReport,
    collect_harvest,
    expected_wells,
    file_holds_these_wells,
    file_is_one_of,
    read_shifter_results,
    wells_in_file,
    worksheets_a_revision_sent,
)

__all__ = [
    "HarvestReview",
    "HarvestReviewError",
    "HarvestSources",
    "FirstWriteCheck",
    "first_write_check",
    "prepare_harvest_review",
    "read_harvest",
    "siblings_lost",
]


class HarvestReviewError(Exception):
    """Why the harvest of this experiment cannot be looked at yet."""


@dataclass(frozen=True)
class HarvestReview:
    """Where one experiment's harvest stands, as far as reading can tell."""

    experiment_id: str
    revision_id: str
    account_username: str
    rows: tuple[HarvestRow, ...] = ()
    report: HarvestReport = field(default_factory=HarvestReport)
    # Files the audit named, and what became of each: read, unreadable, or
    # not one of this revision's worksheets.
    sources: tuple[tuple[str, str], ...] = ()
    # Everything there is to tell somebody, in one list: what reading the
    # files ran into, and the report's own notes, which are copied in here
    # rather than shown from there. So a screen reads this and nothing else -
    # reading both would say each of the report's notes twice.
    warnings: tuple[str, ...] = ()
    # Records MxLive holds under this experiment ID that the revision never
    # sent. Named rather than counted, because the first question is which.
    strays: tuple[str, ...] = ()
    # Whether this site's server applies an update to the one record it looked
    # up. See ApplicationSettings.mxlive_updates_match_plate.
    updates_match_plate: bool = False

    @property
    def sendable(self) -> tuple[HarvestRow, ...]:
        return tuple(row for row in self.rows if row.outcome.is_sendable)

    @property
    def can_record(self) -> bool:
        """Whether anything may be sent at all.

        A conflict, a stray row or one well address on two plates stops the
        whole experiment, not just its own row: partial sending would leave
        somebody to work out which half went, and MxLive cannot take a record
        back.

        A stray record on MxLive stops it for a further reason: MxLive's
        update filter leaves out ``plate_code`` while the dict it applies
        carries it, so a record we did not send that shares a well address
        with one we did is not merely written by the call that writes ours -
        it is replaced by it, column for column, until the two are the same
        row. No per-well check can see that, because it is not one of our
        wells, and MxLive has no delete to undo it with.
        """
        return (
            bool(self.sendable)
            and self.report.can_be_recorded_given(self.updates_match_plate)
            and not self.strays
        )

    def count(self, outcome: HarvestOutcome) -> int:
        return sum(1 for row in self.rows if row.outcome is outcome)

    def summary(self) -> str:
        parts = [f"{counted(len(self.sendable), 'harvest')} to record"]
        for outcome, word in (
            (HarvestOutcome.ALREADY_RECORDED, "already recorded"),
            (HarvestOutcome.PICK_FAILED, "picks failed"),
            (HarvestOutcome.NOT_PICKED, "not picked yet"),
        ):
            found = self.count(outcome)
            if found:
                parts.append(f"{found} {word}")
        attention = sum(1 for row in self.rows if row.outcome.needs_attention)
        if attention:
            parts.append(f"{attention} needing a look")
        return " · ".join(parts)


class HarvestReviewPort(Protocol):
    """What reading a harvest needs from the world outside the domain."""

    def list_webdb_uploads_for_experiment(
        self, experiment_id: str
    ) -> Sequence[WebDBUploadEvent]: ...

    def list_worksheet_exports(
        self, revision_id: str
    ) -> Sequence[WorksheetExportEvent]: ...


# Said of a file that belongs to the other half of a plate uploaded under
# two experiment IDs. Not a problem, so the screen leaves it out.
ANOTHER_PART = "a worksheet of this plate's other half"


@dataclass(frozen=True)
class HarvestSources:
    """What the local database says to read, and what to compare it against.

    Separate from reading it because the review database belongs to the thread
    that opened it - SQLite connections are not shared - while the files and
    MxLive have to be read off the interface thread, since an unreachable
    share or server would otherwise freeze the window.
    """

    experiment_id: str
    revision_id: str
    account_username: str
    expected: tuple[tuple[str, str], ...]
    # Each file's wells, for telling one of this revision's worksheets from
    # another experiment's file at the same path.
    candidates: tuple[tuple[tuple[str, str], ...], ...]
    paths: tuple[str, ...]
    payloads: Mapping[tuple[str, str], Mapping[str, Any]]
    # The wells of every worksheet of the whole plate, when this experiment
    # is one part of one uploaded under two IDs. A file of the other part is
    # a correct file in the right place, so it is named as that and not as
    # something to look into.
    plate_candidates: tuple[tuple[tuple[str, str], ...], ...] = ()


def prepare_harvest_review(
    experiment_id: str,
    store: HarvestReviewPort,
    plan_for_revision: Callable[[str], Any],
    *,
    username: str,
    worksheets_also_from: Sequence[str] = (),
    plate_plan: Any = None,
) -> HarvestSources:
    """Everything the local database knows: which revision, and which files.

    ``plan_for_revision`` rebuilds the plan from the finalized revision's
    snapshot, so the wells compared against are the ones that were sent, not
    whatever the plan says now.

    ``worksheets_also_from`` names further revisions whose exports hold this
    one's worksheets. An upload split across two experiment IDs sits on a
    part of a revision, while the worksheets were saved from the whole one,
    so without this the files would never be found and every crystal would
    read as not picked yet. Which file belongs to which part is answered by
    its contents either way.
    """
    upload = _succeeded_upload(experiment_id, store)
    if upload.username != username:
        raise HarvestReviewError(
            f"{experiment_id} was uploaded from the account {upload.username!r}; "
            f"only that account's records can be added to."
        )
    plan = plan_for_revision(upload.revision_id)
    return HarvestSources(
        experiment_id, upload.revision_id, upload.username,
        expected_wells(_whole_worksheet(plan)),
        worksheets_a_revision_sent(plan),
        _shifter_paths((upload.revision_id, *worksheets_also_from), store),
        _payloads_by_well(upload),
        worksheets_a_revision_sent(plate_plan) if plate_plan is not None else (),
    )


def read_harvest(
    sources: HarvestSources,
    read_file: Callable[[str], str],
    labworks: Callable[[str], Sequence[MxLiveLabwork]],
    list_folder: Callable[[str], Sequence[tuple[str, float]]] = lambda _folder: (),
    *,
    updates_match_plate: bool = False,
) -> HarvestReview:
    """The files and MxLive, read off the interface thread.

    ``read_file`` raises for a file it cannot read, and that is reported
    rather than skipped: an unreadable file may be the one that disagrees.

    ``list_folder`` gives each file of a folder as its name and the time it
    was last written, and ( ) for a folder it cannot list. It is what finds a
    harvest a station left in a file of its own naming instead of in the
    worksheet we exported to. The default lists nothing, which is the reading
    of the exported paths alone - every caller that wants a station's own
    naming found has to pass one.
    """
    files: list[tuple[str, str]] = []
    read_states: list[tuple[str, str]] = []
    warnings: list[str] = []
    for path in sources.paths:
        try:
            text = read_file(path)
        except OSError as error:
            read_states.append((path, "cannot be read"))
            warnings.append(f"{path} cannot be read ({error.strerror or error}).")
            continue
        try:
            ours_by_wells = file_is_one_of(sources.candidates, text)
        except (csv.Error, ValueError) as error:
            # Named by the audit, so it is said rather than passed over: this
            # is a path we exported to, and whatever is there now is not a
            # file this program can read at all.
            read_states.append((path, "not in a layout XtalFlow can read"))
            warnings.append(f"{path} cannot be read as a worksheet ({error}).")
            continue
        if not ours_by_wells:
            if sources.plate_candidates and file_is_one_of(
                sources.plate_candidates, text
            ):
                # The other half of a plate split across two experiment IDs.
                # Nothing is wrong with it and nobody has to look at it, so
                # it must not be reported as a problem: a correct split
                # would otherwise raise an attention note every time.
                read_states.append((path, ANOTHER_PART))
                continue
            # Not refused outright: a worksheet saved twice, or one the
            # instrument has not touched yet, both land here.
            read_states.append((path, _why_not_ours(text)))
            continue
        read_states.append((path, "read"))
        files.append((path, text))
        ours = read_shifter_results(text)
        newer, older = _answers_elsewhere(
            path, wells_in_file(text), read_file, list_folder
        )
        if ours.harvested or ours.attempted:
            # The station answered in our own file, so another file of the
            # same wells is a second answer and not the only one. Named and
            # not read: which of the two is the later run is not something
            # this can say, and ours is the one the station was asked in.
            mine = (set(ours.harvested), set(ours.attempted))
            for other, other_text in newer + older:
                theirs = read_shifter_results(other_text)
                if (set(theirs.harvested), set(theirs.attempted)) == mine:
                    # Two files, one answer. Nothing has to be chosen between
                    # them and nobody has to look: every crystal, puck and
                    # location is the same in both. Said as what it is, so
                    # that a file that was looked at is accounted for - this
                    # beamline has such a pair in two of its three folders,
                    # a worksheet downloaded out of MxLive and the copy of
                    # it put under the name we export to, and a warning for
                    # them would be two lines on every check for ever.
                    read_states.append(
                        (
                            other,
                            "the same harvest as "
                            f"{path.rpartition('/')[2]}",
                        )
                    )
                    continue
                warnings.append(
                    f"{path} holds a harvest, and {other} holds another for "
                    f"the same wells. Only {path} is read. Which of the two "
                    f"is the later run cannot be told from here."
                )
            continue
        if len(newer) == 1:
            other, other_text = newer[0]
            # Our worksheet is empty and exactly one file written after it
            # holds a harvest for its wells. Read, because the alternative is
            # a whole station's harvest reported as unpicked with nothing
            # said - which is what happened to 245 of 307 crystals of
            # FragSC-202612-EPHA3-01 on 2026-12-08, two stations having been
            # worked from a worksheet downloaded out of MxLive rather than
            # the one we exported, and having answered in that.
            #
            # Nothing is overridden by this: our own file holds no answer at
            # all, so there is no second reading of any well to disagree
            # with. The two conditions that make it safe are checked and not
            # assumed - our file empty, and exactly one candidate.
            # Named by the worksheet's own name and not its path: the two
            # sit in one folder, so the path would be the same line twice.
            read_states.append(
                (other, f"read: the harvest answering {path.rpartition('/')[2]}")
            )
            files.append((other, other_text))
            warnings.append(
                f"{path} is a worksheet of this revision with no harvest in "
                f"it, and {other}, written after it, holds one for the same "
                f"wells. That harvest is what is read for these crystals."
            )
            continue
        if len(newer) > 1:
            # Two files written after ours, both holding a harvest of its
            # wells. One of them is the later run and nothing here can say
            # which, so neither is read: a crystal can be put in a puck it
            # was taken out of again, and MxLive cannot be asked to take a
            # record back.
            named = ", ".join(other for other, _text in newer)
            warnings.append(
                f"{path} has no harvest in it and more than one file written "
                f"after it holds one for the same wells ({named}). None of "
                f"them is read: which is the later run cannot be told from "
                f"here, so every well of this worksheet reads as not picked "
                f"yet until somebody says which file to believe."
            )
            continue
        for other, _text in older:
            # Older than our worksheet, so it answers an earlier ask and is
            # not read - but it is said, because a harvest sitting beside an
            # empty worksheet is the shape that costs a station's harvest in
            # silence.
            warnings.append(
                f"{path} is a worksheet of this revision with no harvest in "
                f"it, and {other} holds one for the same wells. It is not "
                f"read: it was written before {path} was, so it answers an "
                f"earlier ask than the one this worksheet is."
            )

    report = collect_harvest(sources.expected, tuple(files))
    records = tuple(labworks(sources.experiment_id))
    rows = plan_harvest_records(
        sources.expected, report, records, sources.payloads
    )
    if report.wells_on_several_plates and not updates_match_plate:
        # Said because the button going grey says nothing. This is the one
        # blocking reason the screen never showed: a conflict names its two
        # files and a stray names its records, while this reached somebody as
        # a disabled button beside a line reading "250 harvests to record".
        # On 2026-11-23 it stopped every one of them, and the only way to find
        # out why was to read this module.
        #
        # Only where it blocks. Where the server writes the record it looked
        # up, a well on several plates is what a multi-plate experiment is -
        # 79 of this one's 115 wells, A05d on all four of its plates - and
        # every one of those rows is a different address with a different
        # crystal in it. A line in the attention area that reports no problem
        # and asks for no decision teaches the person reading it that the
        # attention area can be ignored, which is the one thing it must never
        # teach. The check still runs: it is driven by the report, not by
        # this sentence.
        shown = ", ".join(report.wells_on_several_plates[:3])
        if len(report.wells_on_several_plates) > 3:
            shown += f", and {len(report.wells_on_several_plates) - 3} more"
        many = len(report.wells_on_several_plates) != 1
        warnings.append(
            f"{counted(len(report.wells_on_several_plates), 'well')} of this "
            f"experiment {'are' if many else 'is'} on more than one of its "
            f"plates ({shown}). Each "
            f"of those rows is a different address holding a different "
            f"crystal, and this site's MxLive cannot write one without the "
            f"others: it finds a record by plate and well, then applies the "
            f"update without the plate and with every column, so writing one "
            f"overwrites the rest with a copy of it - the plate it is on and "
            f"the fragment in it included. Nothing will be recorded."
        )
    strays = stray_records(sources.expected, records)
    if strays:
        warnings.append(
            f"MxLive holds {counted(len(strays), 'record')} under "
            f"{sources.experiment_id} that this revision never sent "
            f"({', '.join(strays)}). Nothing will be recorded until it is "
            f"clear what they are: writing one of our wells writes any "
            f"record sharing its address."
        )
    return HarvestReview(
        sources.experiment_id, sources.revision_id, sources.account_username,
        rows, report, tuple(read_states), tuple(warnings) + report.notes,
        strays, updates_match_plate,
    )


@dataclass(frozen=True)
class FirstWriteCheck:
    """One record to send by itself, and what must still hold afterwards.

    A site that has said its MxLive updates the one record it looked up has
    said something about a server it does not control the deployment of. The
    sentence can go stale without anybody touching XtalFlow - the fix is one
    line of the server's own source, and an image rebuilt from an unpatched
    tree puts the old behaviour back with nothing said anywhere.

    So the claim is checked rather than believed, once, with a record that was
    going to be written anyway: send one whose well address is on another
    plate too, read the experiment back, and see whether the other plate still
    has its row. If it does not, the server is the old one and the rest is not
    sent - which costs one address instead of every address in the plate.
    """

    record: Mapping[str, Any]
    plate_well: str
    # The other plates holding this address, as MxLive had them a moment ago.
    sibling_plates: tuple[str, ...]


def first_write_check(
    writes: Sequence[Mapping[str, Any]], records: Sequence[MxLiveLabwork]
) -> FirstWriteCheck | None:
    """The write to send alone, or None when no write can reach a sibling.

    Taken from MxLive's own records rather than from the plan, because what a
    write reaches is decided by the rows that are there, not by the ones we
    meant to send.
    """
    plates: dict[str, set[str]] = {}
    for record in records:
        if record.plate_well and record.plate_code:
            plates.setdefault(record.plate_well, set()).add(record.plate_code)
    for write in writes:
        well = str(write.get("plate_well") or "")
        plate = str(write.get("plate_code") or "")
        siblings = plates.get(well, set()) - {plate}
        if well and plate and siblings:
            return FirstWriteCheck(write, well, tuple(sorted(siblings)))
    return None


def siblings_lost(
    check: FirstWriteCheck, records: Sequence[MxLiveLabwork]
) -> tuple[str, ...]:
    """Which of the sibling plates no longer hold that address.

    A plate whose row was overwritten with ours is not reported as changed -
    it is reported as gone, because the row now says it is our plate. That is
    exactly what makes the damage invisible from any one well.
    """
    present = {
        record.plate_code
        for record in records
        if record.plate_well == check.plate_well and record.plate_code
    }
    return tuple(plate for plate in check.sibling_plates if plate not in present)


RESULTS_FOLDER = "results"
"""A subfolder one station once wrote its answer into instead of over our file."""


# What a folder beside a worksheet is read for, at most. The folders this
# beamline exports into hold a working lifetime of worksheets - 101 files in
# one of them, 89 in another - and reading every one of them over cifs to see
# whether it answers today's plate is a cost paid on every harvest check, for
# files that are years old. Newest first, so the cap cuts the oldest: a file
# that answers our worksheet was written after it, and is at the top.
MOST_FILES_LOOKED_AT = 20


def _wells_if_it_parses(
    wells: tuple[tuple[str, str], ...], text: str
) -> bool | None:
    """Whether this holds our wells, or None when it is not a readable file.

    None for a file the CSV reader refuses outright, which an exported folder
    has in it: every one of this beamline's three worksheet folders holds a
    vim swap file (``.FragSC-202406-PLK1-01.csv.swp`` and two like it), left
    where somebody opened a worksheet in an editor. Binary, so a stray newline
    inside a field stops the reader - and this is a file nobody asked us to
    read, found by looking around rather than named by the audit, so it is
    passed over rather than reported. Reported, it would be three warnings on
    every harvest check for ever; raised, it is what it was on 2026-12-09:
    the whole harvest check of a finished plate, failing with a sentence about
    newlines.
    """
    try:
        return file_holds_these_wells(wells, text)
    except (csv.Error, ValueError):
        return None


def _answers_elsewhere(
    path: str,
    wells: tuple[tuple[str, str], ...],
    read_file: Callable[[str], str],
    list_folder: Callable[[str], Sequence[tuple[str, float]]],
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    """Files holding a harvest for the same wells as the worksheet at ``path``.

    Returned in two groups: those written after our worksheet, which answer
    the ask it is, and those written before, which answer an earlier one.
    Only the first group may be read.

    Looked for in the folder we exported to and in its ``results`` subfolder.
    Both shapes this beamline has produced land here, and neither is matched
    by name:

    * On 2026-11-23 a station wrote its answer into ``results/`` under the
      same name, leaving our worksheet untouched.
    * On 2026-12-08 two of three stations were worked from a worksheet
      downloaded out of MxLive instead of the one we put on the share - its
      own page names that download ``<account>-<experiment>-shifter.csv``,
      read from ``lims/views.py`` on 2026-12-09 - and the harvest went back
      into it, beside our untouched file. 245 of 307 crystals read as not
      picked yet, and nothing was said, because what was looked for then was
      one fixed path, ``results/`` plus our own name. So the file holding the
      answer need not have been written by the station at all, and its name
      is nothing we chose or can rely on. A file is taken for an
      answer by what is in it - exactly the wells of the worksheet at
      ``path``, and a harvest in them - and never by what it is called. The
      wells of this one worksheet and not of any of the revision's: a
      condition test goes out as one file per harvest time, and the file for
      another of those times sits in the same folder, holding a harvest, and
      answers a different ask.

    "Written after ours" is decided from the two files' own modification
    times, which come from the one server that holds them both, so it needs
    no clock of ours and no timezone. When our own file is not in the
    listing there is nothing to compare against, and nothing is read on a
    guess.
    """
    folder, _, _name = path.rpartition("/")
    if not folder:
        return (), ()
    ours_modified: float | None = None
    found: list[tuple[float, str]] = []
    for place in (folder, f"{folder}/{RESULTS_FOLDER}"):
        for entry, modified in list_folder(place):
            full = f"{place}/{entry}"
            if full == path:
                ours_modified = modified
                continue
            found.append((modified, full))
    if ours_modified is None:
        return (), ()
    newer: list[tuple[str, str]] = []
    older: list[tuple[str, str]] = []
    # Newest first, so the two that settle whether this is ambiguous are the
    # two most recent and the rest of a long folder is never opened.
    looked_at = 0
    for modified, full in sorted(found, reverse=True):
        if len(newer) > 1 or looked_at >= MOST_FILES_LOOKED_AT:
            break
        try:
            text = read_file(full)
        except OSError:
            continue
        looked_at += 1
        if not _wells_if_it_parses(wells, text):
            continue
        try:
            results = read_shifter_results(text)
        except (csv.Error, ValueError):
            continue
        if not (results.harvested or results.attempted):
            continue
        (newer if modified > ours_modified else older).append((full, text))
    return tuple(newer), tuple(older)


def _why_not_ours(text: str) -> str:
    """Why a file at a path we exported to is not this revision's worksheet.

    The two are told apart because they want different things done. A file
    holding other wells is another revision's worksheet, or another
    experiment's, and what to do is find out which. A file nothing can be read
    out of at all is a layout this reader does not know, and what to do is
    teach it one.

    Said because one sentence for both cost a whole station's harvest. The
    third SHIFTER answers in its own thirteen columns instead of filling ours
    in, and all anybody was told was that its file was not a worksheet of this
    revision - which was the one thing it was not.
    """
    if wells_in_file(text):
        return "not a worksheet of this revision"
    return "not in a layout XtalFlow can read"


def _succeeded_upload(
    experiment_id: str, store: HarvestReviewPort
) -> WebDBUploadEvent:
    events = [
        event for event in store.list_webdb_uploads_for_experiment(experiment_id)
        if event.status == UPLOAD_SUCCEEDED
    ]
    if not events:
        raise HarvestReviewError(
            f"{experiment_id} has no successful upload in this review database, "
            f"so there is nothing here to add a harvest to."
        )
    # The newest, because a later upload is the one MxLive now holds.
    return max(events, key=lambda event: event.attempted_at)


def _shifter_paths(
    revision_ids: Sequence[str], store: HarvestReviewPort
) -> tuple[str, ...]:
    """Every SHIFTER file these revisions were saved to, newest save first.

    Every station is listed, and every save of them, because the operator
    loads whichever one is in front of them and a second save is a legitimate
    copy of the same worksheet. Which file was used is answered by its
    contents, not by its name or its age.
    """
    paths: list[str] = []
    events = [
        event for revision_id in revision_ids
        for event in store.list_worksheet_exports(revision_id)
    ]
    for event in sorted(
        events, key=lambda event: event.exported_at, reverse=True,
    ):
        if event.status != EXPORT_SUCCEEDED:
            continue
        for output in event.outputs:
            if "shifter" in output.instrument.lower() and output.path not in paths:
                paths.append(output.path)
    return tuple(paths)


def _payloads_by_well(
    upload: WebDBUploadEvent,
) -> Mapping[tuple[str, str], Mapping[str, Any]]:
    """The records as they were first sent, keyed by plate and well.

    This is the only proof of who owns a record and what its other columns
    held. MxLive's write endpoint nulls every column it is not sent and
    validates nothing, so a harvest write that invented them would be
    accepted.

    The same reading as the one the upload's own verification uses, and
    deliberately the same function: if these two ever disagreed about which
    wells an attempt sent, an attempt could be called complete on one
    reading while the harvest was judged on another.
    """
    return payloads_by_well(upload.payload_json)


def _whole_worksheet(plan: Any):
    from ..domain.worksheets import build_shifter_worksheet

    return build_shifter_worksheet(plan)
