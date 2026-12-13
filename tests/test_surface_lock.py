# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Surface Lock's state and its unlock gestures."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openfollow.surface_lock import (
    SOURCE_API,
    SOURCE_GAMEPAD,
    SOURCE_KEYBOARD,
    SOURCE_MOUSE,
    SOURCE_MOUSE3D,
    SOURCE_WEB,
    UNLOCK_HOLD_S,
    SurfaceLock,
    UnlockWatch,
    is_surface_locked,
)

pytestmark = pytest.mark.unit


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _step(watch: UnlockWatch, *, pads=None, keyboard=None, mouse=None, pucks=None) -> str | None:  # noqa: ANN001
    return watch.step(pads=pads or {}, keyboard=keyboard, mouse=mouse, pucks=pucks or {})


# -- SurfaceLock ---------------------------------------------------------------


@pytest.mark.parametrize("locked", [False, True])
def test_a_lock_starts_in_the_state_it_is_given(locked: bool) -> None:
    lock = SurfaceLock(locked)
    assert (lock.locked, lock.wanted) == (locked, locked)


def test_a_request_is_wanted_at_once_but_applied_only_by_the_loop() -> None:
    lock = SurfaceLock()
    lock.request(True, SOURCE_WEB)
    assert (lock.locked, lock.wanted) == (False, True)
    assert lock.take_request() == (True, SOURCE_WEB)
    assert lock.take_request() is None
    assert lock.wanted is False


def test_the_latest_request_wins() -> None:
    lock = SurfaceLock()
    lock.request(True, SOURCE_WEB)
    lock.request(False, SOURCE_API)
    assert lock.take_request() == (False, SOURCE_API)


def test_requests_from_many_threads_leave_one() -> None:
    lock = SurfaceLock()
    threads = [threading.Thread(target=lock.request, args=(i % 2 == 0, SOURCE_API)) for i in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert lock.take_request() is not None
    assert lock.take_request() is None


def test_apply_reports_a_change_only() -> None:
    lock = SurfaceLock()
    assert lock.apply(False) is False
    assert lock.apply(True) is True
    assert lock.apply(True) is False
    assert lock.locked is True


def test_a_change_starts_the_unlock_watch_afresh() -> None:
    clock = _Clock()
    lock = SurfaceLock(True, clock=clock)
    _step(lock.watch, mouse=0)
    _step(lock.watch, mouse=2)
    assert lock.watch.progress == 0.0
    lock.apply(False)
    assert lock.watch.progress is None
    lock.apply(True)
    # Disarmed again: holding both since before the lock does not count.
    clock.now += UNLOCK_HOLD_S
    assert _step(lock.watch, mouse=2) is None
    assert lock.watch.progress is None


@pytest.mark.parametrize(
    ("app", "locked"),
    [
        (SimpleNamespace(), False),
        (SimpleNamespace(_surface_lock=None), False),
        (SimpleNamespace(_surface_lock=SurfaceLock()), False),
        (SimpleNamespace(_surface_lock=SurfaceLock(True)), True),
    ],
)
def test_is_surface_locked_reads_the_applied_state(app: SimpleNamespace, locked: bool) -> None:
    assert is_surface_locked(app) is locked


def test_is_surface_locked_ignores_a_pending_request() -> None:
    app = SimpleNamespace(_surface_lock=SurfaceLock())
    app._surface_lock.request(True, SOURCE_WEB)
    assert is_surface_locked(app) is False


# -- Pads and the keyboard: both at once --------------------------------------


def test_a_pad_unlocks_once_both_buttons_are_pressed_after_a_release() -> None:
    watch = UnlockWatch(_Clock())
    assert _step(watch, pads={7: 0}) is None
    assert _step(watch, pads={7: 1}) is None
    assert _step(watch, pads={7: 2}) == SOURCE_GAMEPAD


def test_the_button_that_locked_cannot_unlock() -> None:
    """A from confirming Lock Surface is still held; B added to it does nothing."""
    watch = UnlockWatch(_Clock())
    assert _step(watch, pads={7: 1}) is None
    assert _step(watch, pads={7: 2}) is None
    assert _step(watch, pads={7: 1}) is None
    assert _step(watch, pads={7: 2}) is None
    assert _step(watch, pads={7: 0}) is None
    assert _step(watch, pads={7: 2}) == SOURCE_GAMEPAD


def test_two_buttons_on_two_pads_do_not_unlock() -> None:
    watch = UnlockWatch(_Clock())
    _step(watch, pads={1: 0, 2: 0})
    assert _step(watch, pads={1: 1, 2: 1}) is None


def test_a_pad_that_leaves_must_be_released_again_when_it_returns() -> None:
    watch = UnlockWatch(_Clock())
    _step(watch, pads={3: 0})
    _step(watch, pads={})
    assert _step(watch, pads={3: 2}) is None


def test_the_keyboard_unlocks_on_both_keys_after_a_release() -> None:
    watch = UnlockWatch(_Clock())
    assert _step(watch, keyboard=2) is None
    assert _step(watch, keyboard=0) is None
    assert _step(watch, keyboard=2) == SOURCE_KEYBOARD


def test_a_switched_off_keyboard_never_unlocks() -> None:
    watch = UnlockWatch(_Clock())
    _step(watch, keyboard=0)
    assert _step(watch, keyboard=None) is None
    # Switched on again, it has to be released first.
    assert _step(watch, keyboard=2) is None


# -- The mouse and 3D mice: held for UNLOCK_HOLD_S ----------------------------


def test_the_mouse_unlocks_after_the_hold_and_shows_its_progress() -> None:
    clock = _Clock()
    watch = UnlockWatch(clock)
    _step(watch, mouse=0)
    assert _step(watch, mouse=2) is None
    assert watch.progress == 0.0
    clock.now += UNLOCK_HOLD_S / 2
    assert _step(watch, mouse=2) is None
    assert watch.progress == pytest.approx(0.5)
    clock.now += UNLOCK_HOLD_S / 2 - 0.01
    assert _step(watch, mouse=2) is None
    clock.now += 0.01
    assert _step(watch, mouse=2) == SOURCE_MOUSE
    assert watch.progress == 1.0


def test_letting_go_of_one_button_starts_the_hold_again() -> None:
    clock = _Clock()
    watch = UnlockWatch(clock)
    _step(watch, mouse=0)
    _step(watch, mouse=2)
    clock.now += UNLOCK_HOLD_S - 0.1
    assert _step(watch, mouse=1) is None
    assert watch.progress is None
    _step(watch, mouse=2)
    clock.now += UNLOCK_HOLD_S - 0.1
    assert _step(watch, mouse=2) is None
    clock.now += 0.1
    assert _step(watch, mouse=2) == SOURCE_MOUSE


def test_a_puck_unlocks_after_the_hold() -> None:
    clock = _Clock()
    watch = UnlockWatch(clock)
    _step(watch, pucks={4: 0})
    _step(watch, pucks={4: 2})
    clock.now += UNLOCK_HOLD_S
    assert _step(watch, pucks={4: 2}) == SOURCE_MOUSE3D


def test_the_progress_is_the_furthest_hold() -> None:
    clock = _Clock()
    watch = UnlockWatch(clock)
    _step(watch, mouse=0, pucks={4: 0})
    _step(watch, mouse=2)
    clock.now += UNLOCK_HOLD_S / 2
    _step(watch, mouse=2, pucks={4: 2})
    assert watch.progress == pytest.approx(0.5)


def test_a_puck_that_leaves_mid_hold_loses_it() -> None:
    clock = _Clock()
    watch = UnlockWatch(clock)
    _step(watch, pucks={4: 0})
    _step(watch, pucks={4: 2})
    clock.now += UNLOCK_HOLD_S
    assert _step(watch, pucks={}) is None
    assert watch.progress is None
    assert _step(watch, pucks={4: 2}) is None


def test_a_mouse_held_since_the_lock_never_unlocks() -> None:
    clock = _Clock()
    watch = UnlockWatch(clock)
    _step(watch, mouse=2)
    clock.now += 2 * UNLOCK_HOLD_S
    assert _step(watch, mouse=2) is None
    assert watch.progress is None


def test_reset_disarms_every_device() -> None:
    watch = UnlockWatch(_Clock())
    _step(watch, pads={1: 0}, keyboard=0)
    watch.reset()
    assert _step(watch, pads={1: 2}, keyboard=2) is None
