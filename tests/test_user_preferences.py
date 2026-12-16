from dataclasses import replace
from pathlib import Path

from xtalflow.infrastructure.user_preferences import (
    JsonUserPreferencesStore,
    UserPreferences,
)


def test_auto_confirm_confidence_round_trips_in_user_file(tmp_path: Path) -> None:
    path = tmp_path / ".config" / "xtalflow" / "preferences.json"
    store = JsonUserPreferencesStore(path)

    assert store.load() == UserPreferences()
    store.save(UserPreferences(94, 5))

    assert store.load() == UserPreferences(94, 5)
    assert '"auto_confirm_confidence_percent": 94' in path.read_text("utf-8")
    assert '"auto_advance_target_count": 5' in path.read_text("utf-8")


def test_invalid_preferences_fall_back_to_safe_default(tmp_path: Path) -> None:
    path = tmp_path / "preferences.json"
    path.write_text('{"auto_confirm_confidence_percent": 120}', encoding="utf-8")

    assert JsonUserPreferencesStore(path).load() == UserPreferences()


def test_the_default_confidence_accepts_the_wells_a_person_would() -> None:
    """Measured, not chosen: see the note beside the default.

    At 90 the fixture left 214 images of 1728 to confirm by hand, and all
    of the low-scoring ones that were looked at had the outline in the right
    place. A number that sends somebody clicking through two dozen correct
    boundaries on every plate is not protecting them from anything.
    """
    assert UserPreferences().auto_confirm_confidence_percent == 80


def test_a_number_already_chosen_is_not_moved_to_the_new_default(tmp_path: Path) -> None:
    """Lowering the default does not reach into files that already have a number.

    90 was the default before it was measured, so most stored 90s were never
    chosen - but some were, and nothing here can tell the two apart. The
    researchers who want 80 move the field once; nobody is moved by us.
    """
    path = tmp_path / "preferences.json"
    store = JsonUserPreferencesStore(path)
    store.save(UserPreferences(90))

    assert store.load().auto_confirm_confidence_percent == 90
    # Saved again, for any other reason: still 90.
    store.save(replace(store.load(), review_hint_shown=True))
    assert store.load().auto_confirm_confidence_percent == 90


def test_a_read_that_never_comes_back_gives_the_defaults(tmp_path: Path) -> None:
    """The window is built before it is shown, and this is read in the
    constructor. At BL-5C ~/.config is on the home share, and a stalled
    share does not raise - it says nothing, for as long as it is left.
    Measured on anode7: the program hung here with no window to show it.
    """
    import threading
    import time

    stuck = threading.Event()
    let_through = threading.Event()

    class NeverAnswers(type(tmp_path)):  # type: ignore[misc]
        def is_file(self):  # type: ignore[no-untyped-def]
            stuck.set()
            let_through.wait(5)
            return True

    store = JsonUserPreferencesStore(
        NeverAnswers(tmp_path / "preferences.json"), patience=0.3
    )
    try:
        started = time.monotonic()
        preferences = store.load()
        waited = time.monotonic() - started

        assert preferences == UserPreferences()
        assert stuck.is_set(), "the read was never attempted"
        assert waited < 3.0, f"the window waited {waited:.1f} s before it existed"
    finally:
        let_through.set()


def test_a_write_that_never_comes_back_lets_the_window_carry_on(
    tmp_path: Path,
) -> None:
    """Toggling a panel must not stop the window for as long as a share
    takes to answer. The write is left to finish on its own, and that it
    did not is said once."""
    import threading
    import time

    let_through = threading.Event()
    store = JsonUserPreferencesStore(tmp_path / "preferences.json", patience=0.3)

    def never_finishes(preferences):  # type: ignore[no-untyped-def]
        let_through.wait(5)

    store._write = never_finishes  # type: ignore[method-assign]
    try:
        started = time.monotonic()
        store.save(UserPreferences(94))
        waited = time.monotonic() - started

        assert waited < 3.0, f"the window waited {waited:.1f} s on the share"
        assert store.saving_is_slow
    finally:
        let_through.set()


def test_one_writer_however_many_toggles(tmp_path: Path) -> None:
    """A stalled share would otherwise collect a thread for every toggle,
    and two of them could land in either order and put back what was just
    turned off."""
    import threading
    import time

    let_through = threading.Event()
    store = JsonUserPreferencesStore(tmp_path / "preferences.json", patience=0.1)
    before = threading.active_count()

    def never_finishes(preferences):  # type: ignore[no-untyped-def]
        let_through.wait(5)

    store._write = never_finishes  # type: ignore[method-assign]
    try:
        started = time.monotonic()
        for percent in range(90, 94):
            store.save(UserPreferences(percent))
        waited = time.monotonic() - started

        assert threading.active_count() - before <= 1
        assert waited < 3.0, f"four toggles cost {waited:.1f} s on a stalled share"
    finally:
        let_through.set()
