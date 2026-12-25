# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Saves of the frame loop on a thread of their own: it never waits for the card, and no change is lost."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow import configuration, restore_hold
from openfollow.configuration import AppConfig, load_config, save_config
from openfollow.runtime import app_modes, config_writer, paths_runtime
from openfollow.runtime import app_orchestration as orch
from openfollow.runtime.config_writer import ConfigWriter

_WAIT_S = 5.0


class _SlowCard:
    """Holds every write until :meth:`free`."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self._freed = threading.Event()
        self.written: list[dict[Any, Any]] = []
        self.threads: list[threading.Thread] = []

    def write(self, changes: dict[Any, Any]) -> None:
        self.reached.set()
        assert self._freed.wait(_WAIT_S)
        self.threads.append(threading.current_thread())
        self.written.append(dict(changes))

    def free(self) -> None:
        self._freed.set()


@pytest.fixture
def writer() -> Iterator[ConfigWriter]:
    running = ConfigWriter()
    running.start()
    yield running
    running.stop(_WAIT_S)


@pytest.fixture
def card() -> Iterator[_SlowCard]:
    slow = _SlowCard()
    yield slow
    slow.free()


def _raise(error: Exception) -> Callable[[dict[Any, Any]], None]:
    def write(_changes: dict[Any, Any]) -> None:
        raise error

    return write


def test_a_save_is_written_on_the_writers_thread_while_the_caller_goes_on(writer: ConfigWriter, card: _SlowCard):
    writer.put("a", {1: True}, card.write, what="a")
    assert card.reached.wait(_WAIT_S)
    assert card.written == []  # put() is back, the card is not
    assert writer.busy is True
    card.free()
    writer.stop(_WAIT_S)
    assert card.written == [{1: True}]
    assert card.threads[0] is not threading.current_thread()
    assert writer.busy is False


def test_changes_that_wait_become_one_save_with_the_newest_value(writer: ConfigWriter, card: _SlowCard):
    writer.put("a", {1: True}, card.write, what="a")
    assert card.reached.wait(_WAIT_S)
    writer.put("a", {1: False, 2: True}, card.write, what="a")
    writer.put("b", {"x": 1}, card.write, what="b")
    writer.put("a", {2: False}, card.write, what="a")
    card.free()
    writer.stop(_WAIT_S)
    assert card.written == [{1: True}, {1: False, 2: False}, {"x": 1}]


def test_without_a_running_writer_the_save_is_done_at_once(card: _SlowCard):
    card.free()
    writer = ConfigWriter()
    writer.put("a", {1: True}, card.write, what="a")
    assert card.threads == [threading.current_thread()]
    writer.start()
    writer.stop(_WAIT_S)
    writer.put("a", {2: True}, card.write, what="a")
    assert card.written == [{1: True}, {2: True}]
    assert card.threads == [threading.current_thread()] * 2


def test_a_stopped_writer_starts_again(card: _SlowCard):
    card.free()
    writer = ConfigWriter()
    for _ in range(2):
        writer.start()
        writer.start()  # a second start changes nothing
        writer.put("a", {1: True}, card.write, what="a")
        writer.stop(_WAIT_S)
    assert len(card.written) == 2
    assert threading.current_thread() not in card.threads


def test_a_stop_gives_up_on_a_card_that_does_not_finish(
    writer: ConfigWriter, card: _SlowCard, caplog: pytest.LogCaptureFixture
):
    writer.put("a", {1: True}, card.write, what="a")
    assert card.reached.wait(_WAIT_S)
    writer.stop(0.0)
    assert [r.levelname for r in caplog.records] == ["WARNING"]


def test_a_failure_is_logged_and_told_on_the_main_loop_and_the_next_save_goes_on(
    writer: ConfigWriter, card: _SlowCard, caplog: pytest.LogCaptureFixture
):
    told: list[threading.Thread] = []
    writer.put("a", {}, _raise(OSError("disk full")), what="the test field", on_failure=lambda: told.append(_me()))
    writer.put("b", {"x": 1}, card.write, what="b")
    assert card.reached.wait(_WAIT_S)
    card.free()
    writer.stop(_WAIT_S)
    assert card.written == [{"x": 1}]
    assert "Failed to save the test field." in caplog.messages
    assert told == []
    assert writer.busy is True  # nothing is reloaded before the failure is dealt with
    writer.report()
    writer.report()
    assert told == [_me()]
    assert writer.busy is False


def _me() -> threading.Thread:
    return threading.current_thread()


def test_a_save_during_a_restore_s_restart_is_no_error(caplog: pytest.LogCaptureFixture):
    told: list[bool] = []
    with caplog.at_level(logging.INFO):
        ConfigWriter().put(
            "a", {}, _raise(restore_hold.HeldForRestartError()), what="it", on_failure=lambda: told.append(True)
        )
    assert "OpenFollow is restarting after a restore" in caplog.text
    assert {r.levelname for r in caplog.records} == {"INFO"}
    assert told == [True]


@pytest.mark.parametrize(("took", "warned"), [(1.9, False), (2.0, True), (31.0, True)])
def test_a_slow_card_is_named_in_the_log(
    took: float, warned: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    now = iter([100.0, 100.0 + took])
    monkeypatch.setattr(config_writer, "time", SimpleNamespace(monotonic=lambda: next(now)))
    ConfigWriter().put("a", {}, lambda _changes: None, what="it")
    assert [r.levelname for r in caplog.records] == (["WARNING"] if warned else [])


def _station(tmp_path: Path, writer: ConfigWriter) -> SimpleNamespace:
    path = tmp_path / "config.toml"
    save_config(AppConfig(), str(path))
    return SimpleNamespace(_config=load_config(str(path)), _config_path=str(path), _config_writer=writer)


@pytest.fixture
def slow_save(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """``save_config`` on a card that takes until ``free`` is set."""
    real = configuration.save_config
    slow = SimpleNamespace(reached=threading.Event(), free=threading.Event())

    def save(*args: Any, **kwargs: Any) -> None:
        slow.reached.set()
        assert slow.free.wait(_WAIT_S)
        real(*args, **kwargs)

    monkeypatch.setattr(configuration, "save_config", save)
    yield slow
    slow.free.set()


def test_fields_are_saved_as_they_were_and_what_changes_meanwhile_is_saved_next(
    tmp_path: Path, writer: ConfigWriter, slow_save: SimpleNamespace
):
    slow_save.free.set()
    app = _station(tmp_path, writer)
    slow_save.free.clear()
    app._config.surface_locked = True
    writer.put_fields(app, "surface_locked")
    assert slow_save.reached.wait(_WAIT_S)
    app._config.trigger_zones.show_overlay = not app._config.trigger_zones.show_overlay
    writer.put_fields(app, "trigger_zones.show_overlay")
    slow_save.free.set()
    writer.stop(_WAIT_S)
    saved = load_config(app._config_path, strict=True)
    assert saved.surface_locked is True
    assert saved.trigger_zones.show_overlay is app._config.trigger_zones.show_overlay


def test_the_frame_loop_goes_on_while_the_card_is_busy(
    tmp_path: Path, writer: ConfigWriter, slow_save: SimpleNamespace
):
    """The Paths key and the zone key come back at once, with the change already running."""
    slow_save.free.set()
    app = _station(tmp_path, writer)
    slow_save.free.clear()
    app._paths = SimpleNamespace(enabled=True, reload=lambda *a, **k: None)
    before = (app._config.trigger_zones.show_overlay, app._config.paths.show_paths)
    app_modes._toggle_zone_overlay(app)
    paths_runtime.toggle_paths(app)
    running = (app._config.trigger_zones.show_overlay, app._config.paths.show_paths)
    assert running == (not before[0], not before[1])
    assert slow_save.reached.wait(_WAIT_S)
    slow_save.free.set()
    writer.stop(_WAIT_S)
    saved = load_config(app._config_path, strict=True)
    assert (saved.trigger_zones.show_overlay, saved.paths.show_paths) == running


def test_no_reload_takes_back_a_change_that_is_not_saved_yet(
    tmp_path: Path, writer: ConfigWriter, slow_save: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    slow_save.free.set()
    app = _station(tmp_path, writer)
    slow_save.free.clear()
    app._last_config_check = -10.0
    app._config_mtime = 0.0  # the file counts as edited
    app._get_config_mtime = lambda: Path(app._config_path).stat().st_mtime
    reloaded: list[AppConfig] = []

    def apply(_app: Any, new: AppConfig) -> bool:
        reloaded.append(new)
        return True

    monkeypatch.setattr(orch, "apply_runtime_config_changes", apply)
    app._config.surface_locked = True
    writer.put_fields(app, "surface_locked")
    orch.check_config_reload(app)
    assert reloaded == []
    slow_save.free.set()
    writer.stop(_WAIT_S)
    orch.check_config_reload(app)
    assert [cfg.surface_locked for cfg in reloaded] == [True]


@pytest.mark.parametrize("fails", [False, True])
def test_the_end_of_a_save_is_told_on_the_main_loop_whether_it_worked_or_not(
    writer: ConfigWriter, card: _SlowCard, fails: bool
):
    told: list[threading.Thread] = []
    card.free()
    write = _raise(OSError("disk full")) if fails else card.write
    writer.put("a", {1: True}, write, what="a", on_end=lambda: told.append(_me()))
    writer.stop(_WAIT_S)
    assert told == []
    assert writer.busy is True
    writer.report()
    assert told == [_me()]
    assert writer.busy is False


def _done_detection() -> SimpleNamespace:
    return SimpleNamespace(
        poll=lambda: None,
        is_done=True,
        results={"A": 1},
        build_detection_map=lambda: {"map_a": "B"},
        build_raw_index_map=lambda: {"A": 1},
        should_swap_triggers=lambda: False,
        controller_name="Pad",
        controller_guid="guid",
    )


@pytest.mark.parametrize("started_again", [False, True])
def test_the_web_page_waits_for_the_detected_buttons_until_they_are_in_the_file(
    tmp_path: Path, writer: ConfigWriter, slow_save: SimpleNamespace, started_again: bool
):
    """The page renders the mapping from the file, so a Save on it would otherwise bring the old one back."""
    slow_save.free.set()
    app = _station(tmp_path, writer)
    slow_save.free.clear()
    active: list[bool] = []
    app._web_server = SimpleNamespace(set_button_detection_active=active.append)
    app._input_manager = SimpleNamespace(
        keyboard_handler=SimpleNamespace(keys=set()), gamepad_handler=SimpleNamespace(apply_config=lambda: None)
    )
    app._button_detection = _done_detection()
    app_modes.process_button_detection(app)
    assert app._button_detection is None
    assert slow_save.reached.wait(_WAIT_S)
    writer.report()
    assert active == []
    if started_again:
        app._button_detection = object()
    slow_save.free.set()
    writer.stop(_WAIT_S)
    writer.report()
    assert active == [started_again]
    assert load_config(app._config_path, strict=True).controller.map_a == "B"


def test_a_detection_without_a_web_server_is_saved_too(tmp_path: Path):
    app = _station(tmp_path, ConfigWriter())
    app._web_server = None
    app._input_manager = SimpleNamespace(
        keyboard_handler=SimpleNamespace(keys=set()), gamepad_handler=SimpleNamespace(apply_config=lambda: None)
    )
    app._button_detection = _done_detection()
    app_modes.process_button_detection(app)
    assert load_config(app._config_path, strict=True).controller.map_a == "B"
