# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The bundles a station takes by itself: what for, how often, and at a stop."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import openfollow.runtime.auto_diagnostics as ad
from openfollow.runtime.auto_diagnostics import AutoDiagnostics, FaultWatch, StopBundle

pytestmark = pytest.mark.unit


def _video(**kw: Any) -> dict[str, Any]:
    base = {"source_type": "rtsp", "connected": False, "failure": "none", "pipeline_state": "playing"}
    return {"video": {**base, **kw}}


_PLAYING = _video(connected=True)
_DROPPED = _video(failure="network", failure_text="Connection lost", pipeline_state="reconnecting")
_GAVE_UP = _video(failure="network", failure_text="Connection lost", pipeline_state="disconnected")


def _kinds(watch: FaultWatch, stats: dict[str, Any], planes: tuple[dict[str, Any], ...] = ()) -> list[str]:
    return [kind for kind, _reason in watch.check(stats, planes)]


class TestFaultWatch:
    def test_a_feed_that_drops_is_one_fault_and_giving_up_another(self) -> None:
        watch = FaultWatch()
        assert _kinds(watch, _PLAYING) == []
        assert watch.check(_DROPPED, ()) == [(ad.VIDEO_LOST, "the video feed dropped: Connection lost")]
        assert _kinds(watch, _DROPPED) == []
        assert _kinds(watch, _GAVE_UP) == [ad.NO_SIGNAL]
        assert _kinds(watch, _GAVE_UP) == []

    def test_after_the_feed_is_back_the_next_drop_counts(self) -> None:
        watch = FaultWatch()
        for _ in range(2):
            assert _kinds(watch, _PLAYING) == []
            assert _kinds(watch, _GAVE_UP) == [ad.VIDEO_LOST, ad.NO_SIGNAL]

    def test_a_source_never_seen_only_gives_up(self) -> None:
        watch = FaultWatch()
        assert _kinds(watch, _DROPPED) == []
        assert _kinds(watch, _GAVE_UP) == [ad.NO_SIGNAL]

    @pytest.mark.parametrize(
        "then",
        [
            _video(),
            _video(source_type="srt", failure="network", pipeline_state="reconnecting"),
            {"video": None},
            _video(failure="not_configured", pipeline_state="disconnected"),
        ],
        ids=["switched-off", "another-source", "no-receiver", "source-cleared"],
    )
    def test_what_the_operator_changed_is_no_fault(self, then: dict[str, Any]) -> None:
        watch = FaultWatch()
        _kinds(watch, _PLAYING)
        assert _kinds(watch, then) == []

    def test_a_station_without_a_source_has_no_fault(self) -> None:
        assert _kinds(FaultWatch(), _video(failure="not_configured", pipeline_state="disconnected")) == []

    @pytest.mark.parametrize(
        ("video", "why"),
        [({"error_message": "no route"}, "no route"), ({}, "network")],
        ids=["message", "class"],
    )
    def test_the_reason_falls_back_to_what_is_known(self, video: dict[str, Any], why: str) -> None:
        watch = FaultWatch()
        _kinds(watch, _PLAYING)
        assert watch.check(_video(failure="network", **video), ()) == [
            (ad.VIDEO_LOST, f"the video feed dropped: {why}")
        ]

    def test_a_frame_clock_that_stands_is_one_fault_until_it_runs_again(self) -> None:
        def clock(age: float | None) -> dict[str, Any]:
            return {"playback": {"seconds_since_last_frame": age, "stale_after_s": 2.0}}

        watch = FaultWatch()
        assert _kinds(watch, clock(None)) == []
        assert _kinds(watch, clock(1.9)) == []
        assert watch.check(clock(2.04), ()) == [(ad.FRAME_STALL, "the frame clock had stood still for 2.0 s")]
        assert _kinds(watch, clock(3.0)) == []
        assert _kinds(watch, clock(0.0)) == []
        assert _kinds(watch, clock(2.0)) == [ad.FRAME_STALL]

    def test_a_start_that_holds_the_frame_clock_is_no_fault_until_it_lasts(self) -> None:
        def clock(age: float) -> dict[str, Any]:
            return {"playback": {"seconds_since_last_frame": age, "stale_after_s": 1.0}}

        started = FaultWatch()
        assert _kinds(started, clock(2.1)) == []
        assert _kinds(started, clock(0.0)) == []
        assert _kinds(started, clock(2.1)) == [ad.FRAME_STALL]
        hung = FaultWatch()
        assert _kinds(hung, clock(14.9)) == []
        assert _kinds(hung, clock(15.0)) == [ad.FRAME_STALL]

    def test_every_output_that_begins_to_fail_counts(self) -> None:
        def senders(**states: str) -> dict[str, Any]:
            return {"network": {"senders": [{"label": k, "state": v} for k, v in states.items()]}}

        watch = FaultWatch()
        assert _kinds(watch, senders(PSN="ok", OTP="ok")) == []
        assert watch.check(senders(PSN="failing", OTP="ok"), ()) == [(ad.OUTPUT_FAILING, "sends failed: PSN")]
        assert watch.check(senders(PSN="failing", OTP="failing"), ()) == [(ad.OUTPUT_FAILING, "sends failed: OTP")]
        assert _kinds(watch, senders(PSN="ok", OTP="failing")) == []
        assert _kinds(watch, senders(PSN="failing", OTP="failing")) == [ad.OUTPUT_FAILING]

    def test_an_interface_counts_once_the_outage_lasts(self) -> None:
        def plane(state: str) -> tuple[dict[str, Any], ...]:
            return ({"label": "PSN", "state": state, "detail": "eth0 has no address"},)

        watch = FaultWatch()
        assert _kinds(watch, {}, plane("ok")) == []
        assert _kinds(watch, {}, plane("down")) == []
        assert watch.check({}, plane("stopped")) == [(ad.INTERFACE_LOST, "PSN: eth0 has no address")]
        assert _kinds(watch, {}, plane("failing")) == []


class _Handler:
    def __init__(self) -> None:
        self.errors: list[tuple[str, str]] = []

    def take_errors(self) -> list[tuple[str, str]]:
        errors, self.errors = self.errors, []
        return errors


class _Archive:
    def __init__(self) -> None:
        self.handler = _Handler()
        self.unclean: str | None = None
        self.ages: dict[str, float] = {}
        self.saved: list[tuple[str, str]] = []
        self.refuses = False

    def bundle_age_s(self, kind: str) -> float | None:
        return self.ages.get(kind)

    def save_bundle(self, text: str, kind: str) -> Path | None:
        if self.refuses:
            return None
        self.saved.append((kind, text))
        return Path("saved")


class _Rig:
    def __init__(self) -> None:
        self.archive = _Archive()
        self.now = 1000.0
        self.stats: dict[str, Any] = {}
        self.lock = threading.Lock()
        self.build: Callable[[str, Callable[[], None] | None], str] = lambda reason, _live: reason
        self.auto = AutoDiagnostics(
            self.archive,  # type: ignore[arg-type]
            lambda reason, live: self.build(reason, live),
            lambda: self.stats,
            lambda: (),
            self.lock,
            clock=lambda: self.now,
        )

    def settle(self) -> list[str]:
        """Let what is pending settle; the kinds saved by it."""
        before = len(self.archive.saved)
        self.auto.poll()
        self.now += ad.SETTLE_S
        self.auto.poll()
        return [kind for kind, _ in self.archive.saved[before:]]


@pytest.fixture
def rig() -> _Rig:
    return _Rig()


class TestAutoDiagnostics:
    def test_what_belongs_together_is_one_bundle_named_by_what_came_first(self, rig: _Rig) -> None:
        rig.stats = _PLAYING
        rig.auto.poll()
        rig.stats = _DROPPED
        rig.auto.poll()
        assert rig.archive.saved == []
        rig.now += 1
        rig.archive.handler.errors.append(("openfollow.video", "boom"))
        assert rig.settle() == [ad.VIDEO_LOST]
        assert rig.archive.saved[0][1] == (
            "the video feed dropped: Connection lost; an error was logged by openfollow.video"
        )

    def test_the_same_kind_waits_ten_minutes(self, rig: _Rig) -> None:
        assert rig.auto.trigger(ad.VIDEO_LOST, "a")
        assert rig.settle() == [ad.VIDEO_LOST]
        rig.now += ad.THROTTLE_S - 1
        assert not rig.auto.trigger(ad.VIDEO_LOST, "b")
        assert rig.auto.trigger(ad.NO_SIGNAL, "another kind")
        assert rig.settle() == [ad.NO_SIGNAL]
        assert rig.auto.trigger(ad.VIDEO_LOST, "c")

    @pytest.mark.parametrize(
        ("age", "taken"),
        [(None, True), (0.0, False), (ad.THROTTLE_S - 1, False), (ad.THROTTLE_S, True), (-5.0, True)],
        ids=["never", "now", "just-under", "over", "clock-set-back"],
    )
    def test_a_bundle_of_the_run_before_counts_too(self, rig: _Rig, age: float | None, taken: bool) -> None:
        if age is not None:
            rig.archive.ages["crash"] = age
        assert rig.auto.trigger("crash", "x") is taken

    def test_an_error_that_repeats_is_taken_once_per_run(self, rig: _Rig) -> None:
        rig.archive.handler.errors.append(("a", "one"))
        assert rig.settle() == [ad.ERROR]
        rig.now += ad.THROTTLE_S
        rig.archive.handler.errors.append(("a", "one"))
        assert rig.settle() == []
        rig.archive.handler.errors.append(("a", "two"))
        assert rig.settle() == [ad.ERROR]

    def test_an_error_inside_the_throttle_still_counts_later(self, rig: _Rig) -> None:
        rig.archive.handler.errors.append(("a", "one"))
        assert rig.settle() == [ad.ERROR]
        rig.archive.handler.errors.append(("a", "two"))
        assert rig.settle() == []
        rig.now += ad.THROTTLE_S
        rig.archive.handler.errors.append(("a", "two"))
        assert rig.settle() == [ad.ERROR]

    def test_the_memory_for_errors_is_bounded(self, rig: _Rig, monkeypatch) -> None:
        monkeypatch.setattr(ad, "_MAX_KNOWN_ERRORS", 1)
        rig.archive.handler.errors.append(("a", "one"))
        assert rig.settle() == [ad.ERROR]
        rig.now += ad.THROTTLE_S
        rig.archive.handler.errors.append(("a", "two"))
        assert rig.settle() == []

    def test_a_bundle_that_fails_is_only_missing(self, rig: _Rig, caplog) -> None:
        rig.build = lambda _reason, _live: str(1 / 0)
        rig.auto.trigger(ad.VIDEO_LOST, "x")
        with caplog.at_level(logging.INFO, logger=ad.__name__):
            assert rig.settle() == []
        assert "could not collect a diagnostics bundle (video-lost)" in caplog.text
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)  # or it would ask for the next one

    def test_a_bundle_the_disk_refused_is_not_reported_as_saved(self, rig: _Rig, caplog) -> None:
        rig.archive.refuses = True
        rig.auto.trigger(ad.VIDEO_LOST, "x")
        with caplog.at_level(logging.INFO, logger=ad.__name__):
            rig.settle()
        assert caplog.records == []

    def test_a_bundle_waiting_for_an_export_is_dropped_by_a_stop(self, rig: _Rig) -> None:
        rig.auto.trigger(ad.VIDEO_LOST, "x")
        rig.now += ad.SETTLE_S
        stop = threading.Event()
        stop.set()
        rig.auto.poll(stop)
        assert rig.archive.saved == []
        bundle = rig.auto.begin_stop(ad.STOP, "OpenFollow was stopped")
        assert bundle is not None
        bundle.finish()
        assert rig.archive.saved == [(ad.STOP, "OpenFollow was stopped; x")]


@pytest.mark.parametrize(
    ("crash_restarts", "unclean", "kind", "reason"),
    [
        (0, None, None, None),
        (1, None, "crash", "crashed and started again"),
        (0, "crash", "crash", "ended without a stop"),
        (0, "power-loss", "power-loss", "lost power"),
        (0, "unclean", "unclean", "did not end in order"),
    ],
)
def test_the_first_bundle_is_about_how_the_last_run_ended(
    rig: _Rig, monkeypatch, crash_restarts, unclean, kind, reason
) -> None:
    monkeypatch.setattr(ad, "_POLL_S", 60.0)
    rig.archive.unclean = unclean
    rig.auto.start(crash_restarts=crash_restarts)
    try:
        assert rig.settle() == ([] if kind is None else [kind])
        if reason is not None:
            assert reason in rig.archive.saved[0][1]
    finally:
        rig.auto.stop()


def test_the_watch_goes_on_after_a_look_that_failed(rig: _Rig, monkeypatch, caplog) -> None:
    monkeypatch.setattr(ad, "_POLL_S", 0.001)
    looks: list[int] = []
    again = threading.Event()

    def poll(_stop: threading.Event | None = None) -> None:
        looks.append(1)
        if len(looks) > 1:
            again.set()
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.auto, "poll", poll)
    rig.auto.start()
    try:
        assert again.wait(5)
    finally:
        rig.auto.stop()


class TestStopBundle:
    def test_the_stop_goes_on_once_the_services_were_read(self, rig: _Rig) -> None:
        go_on = threading.Event()

        def build(reason: str, live_read: Callable[[], None] | None) -> str:
            assert live_read is not None
            live_read()
            assert go_on.wait(5)
            return reason

        rig.build = build
        bundle = rig.auto.begin_stop(ad.RESTART, "OpenFollow was restarted")
        assert bundle is not None
        bundle.wait_live_read()
        assert rig.archive.saved == []  # still collecting while the services go down
        go_on.set()
        bundle.finish()
        assert rig.archive.saved == [(ad.RESTART, "OpenFollow was restarted")]

    def test_it_does_not_wait_for_an_export(self, rig: _Rig) -> None:
        with rig.lock:
            bundle = rig.auto.begin_stop(ad.STOP, "x")
            assert bundle is not None
            bundle.finish()
        assert [kind for kind, _ in rig.archive.saved] == [ad.STOP]

    def test_a_second_stop_soon_after_takes_none(self, rig: _Rig) -> None:
        rig.archive.ages[ad.RESTART] = 60.0
        assert rig.auto.begin_stop(ad.RESTART, "x") is None

    def test_but_does_for_a_fault_that_has_no_bundle_yet(self, rig: _Rig) -> None:
        rig.archive.ages[ad.RESTART] = 60.0
        rig.auto.trigger(ad.VIDEO_LOST, "the feed dropped")
        bundle = rig.auto.begin_stop(ad.RESTART, "x")
        assert bundle is not None
        bundle.finish()
        assert rig.archive.saved == [(ad.RESTART, "x; the feed dropped")]

    def test_and_for_a_fault_whose_bundle_it_would_cut_off(self, rig: _Rig) -> None:
        rig.archive.ages[ad.RESTART] = 60.0
        collecting, go_on = threading.Event(), threading.Event()

        def build(reason: str, live_read: Callable[[], None] | None) -> str:
            if live_read is None:
                collecting.set()
                assert go_on.wait(5)
            return reason

        rig.build = build
        rig.auto.trigger(ad.VIDEO_LOST, "the feed dropped")
        rig.now += ad.SETTLE_S
        watch = threading.Thread(target=rig.auto.poll)
        watch.start()
        assert collecting.wait(5)
        bundle = rig.auto.begin_stop(ad.RESTART, "x")
        assert bundle is not None
        bundle.finish()
        assert rig.archive.saved == [(ad.RESTART, "x; the feed dropped")]
        go_on.set()
        watch.join(5)
        assert rig.auto.begin_stop(ad.RESTART, "again") is None

    def test_a_bundle_that_fails_does_not_hold_the_stop(self, rig: _Rig) -> None:
        rig.build = lambda _reason, _live: str(1 / 0)
        bundle = rig.auto.begin_stop(ad.STOP, "x")
        assert bundle is not None
        bundle.wait_live_read()
        bundle.finish()
        assert rig.archive.saved == []

    def test_a_bundle_that_hangs_is_left_behind_in_time(self, caplog) -> None:
        """Both waits count from the stop request, so together they stay inside the unit's stop timeout."""
        hang = threading.Event()
        now = [100.0]
        bundle = StopBundle(lambda _live: hang.wait(5) and None, clock=lambda: now[0])
        now[0] += ad.STOP_WAIT_S
        with caplog.at_level(logging.WARNING, logger=ad.__name__):
            bundle.wait_live_read()
            bundle.finish()
        assert "not collected in time" in caplog.text
        hang.set()


def test_the_unit_waits_longer_than_the_stop_bundle() -> None:
    root = Path(__file__).resolve().parent.parent
    for unit in ("packaging/debian/openfollow.service", "scripts/ansible/templates/openfollow.service.j2"):
        (line,) = [x for x in (root / unit).read_text().splitlines() if x.startswith("TimeoutStopSec=")]
        assert int(line.split("=")[1]) >= ad.STOP_WAIT_S + 10


def test_the_shutdown_page_waits_for_the_stop_bundle() -> None:
    """The web UI goes before the bundle is saved, and the page then says the power may be removed."""
    root = Path(__file__).resolve().parent.parent
    page = (root / "openfollow/web/templates/base.tpl").read_text()
    settle_ms = int(page.split("SHUTDOWN_SETTLE_MS = ")[1].split(";")[0])
    assert settle_ms / 1000 > ad.STOP_WAIT_S
