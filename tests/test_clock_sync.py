# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Tests for ``runtime/clock_sync``: several stations on one simulated LAN, on a fake clock.

Each station has a wall clock of its own; what one station offers reaches the
others through a real beacon packet.
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.privilege.capabilities import CapabilityState
from openfollow.runtime import clock_sync
from openfollow.runtime.clock_sync import MAX_SOURCE_AGE_S, ClockSource, ClockSync, best_source
from openfollow.web import discovery
from openfollow.web.discovery import BeaconPacket, PeerInfo

pytestmark = pytest.mark.unit

_TRUE = 1_800_000_000.0  # the right time when the simulation starts
_LAPTOP = "192.0.2.200"


class Lan:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        self.stations: list[Station] = []
        monkeypatch.setattr(discovery, "steady_now", lambda: self.now)

    def true_time(self) -> float:
        return _TRUE + self.now - 1000.0

    def station(self, name: str, **kwargs: Any) -> Station:
        station = Station(self, name, f"192.0.2.{len(self.stations) + 10}", **kwargs)
        self.stations.append(station)
        return station

    def run(self, seconds: float = 10.0) -> None:
        """Every station evaluates every two seconds; the beacons arrive at once."""
        end = self.now + seconds
        while self.now < end:
            self.now += 2.0
            for station in self.stations:
                station.sync.evaluate()


class Station:
    def __init__(
        self,
        lan: Lan,
        name: str,
        ip: str,
        *,
        off_by: float = 0.0,
        granted: bool = True,
        os_synced: bool = False,
        platform: str = "linux",
        boot: str = "boot-1",
    ) -> None:
        self.lan, self.name, self.ip = lan, name, ip
        self.off_by, self.granted, self.os_synced, self.boot = off_by, granted, os_synced, boot
        self.reachable = True
        self.listening = True
        self.set_works = True
        self.set_takes = 0.0
        self.sets: list[float] = []
        self.platform = platform
        self.sync = self.new_process()

    def new_process(self) -> ClockSync:
        broker = SimpleNamespace(
            state=lambda _cap: CapabilityState.PASSWORDLESS if self.granted else CapabilityState.NEEDS_PASSWORD
        )
        self.sync = ClockSync(
            broker,  # type: ignore[arg-type]
            self.peers,
            lambda: self.listening,
            set_clock=self._set,
            os_synchronised=lambda: self.os_synced,
            boot_id=lambda: self.boot,
            local_ips=lambda: {self.ip},
            steady=lambda: self.lan.now,
            wall=self.wall,
            platform=self.platform,
            station=self.name,
        )
        return self.sync

    def wall(self) -> float:
        return self.lan.true_time() + self.off_by

    def _set(self, _broker: Any, epoch: float) -> bool:
        self.sets.append(epoch)
        self.lan.now += self.set_takes
        if self.set_works:
            self.off_by = epoch - self.lan.true_time()
        return self.set_works

    def peers(self) -> list[PeerInfo]:
        heard = []
        for other in self.lan.stations:
            if other is self or not other.reachable:
                continue
            packet = BeaconPacket.from_bytes(BeaconPacket(name=other.name, **other.sync.beacon_fields()).to_bytes())
            assert packet is not None
            clock = discovery._offered_clock(packet, other.ip)
            heard.append(PeerInfo(other.name, other.ip, 80, "1", self.lan.now, clock=clock))
        return heard

    def browser(self, off_by: float = 0.0, address: str = _LAPTOP) -> bool:
        return self.sync.report_browser(self.lan.true_time() + off_by, address)

    @property
    def follows(self) -> str | None:
        status = self.sync.status()
        return status["peer"]["name"] if status["peer"] else status["source"]


@pytest.fixture()
def lan(monkeypatch: pytest.MonkeyPatch) -> Lan:
    return Lan(monkeypatch)


# -- the acceptance criteria ----------------------------------------------------


def test_one_browser_brings_every_offline_station_into_step(lan: Lan) -> None:
    stations = [lan.station("a", off_by=-9e6), lan.station("b", off_by=500.0), lan.station("c", off_by=1.0)]
    lan.run()
    stations[0].browser()
    lan.run()
    assert [abs(s.off_by) <= 0.12 for s in stations] == [True, True, True]
    assert [s.follows for s in stations] == ["browser", "a", "a"]


def test_a_follower_stays_within_the_threshold_of_the_browser_not_of_the_source(lan: Lan) -> None:
    source, follower = lan.station("a", off_by=0.1), lan.station("b", off_by=0.22)
    lan.run()
    source.browser()
    lan.run()
    assert source.sets == []
    assert abs(follower.off_by) <= 0.12


def test_two_stations_on_opposite_sides_stay_within_a_quarter_of_a_second(lan: Lan) -> None:
    lan.station("source")
    ahead, behind = lan.station("a", off_by=0.2), lan.station("b", off_by=-0.2)
    lan.stations[0].sync.ntp_answer(lan.true_time())
    lan.run()
    assert (ahead.follows, behind.follows) == ("source", "source")
    ahead.off_by, behind.off_by = 0.119, -0.119
    lan.run()
    assert abs(ahead.off_by - behind.off_by) <= 0.25
    assert (len(ahead.sets), len(behind.sets)) == (1, 1)


def test_a_second_browser_changes_nothing_while_a_reference_exists(lan: Lan) -> None:
    a, b = lan.station("a", off_by=-100.0), lan.station("b")
    lan.run()
    a.browser()
    lan.run()
    before = (a.sets[:], b.sets[:])
    a.browser(off_by=3600.0)
    b.browser(off_by=3600.0)
    lan.run(30.0)
    assert (a.sets, b.sets) == before
    assert (a.follows, b.follows) == ("browser", "a")


def test_a_reboot_drops_the_source_and_a_peer_or_the_next_browser_gives_the_time(lan: Lan, tmp_path: Path) -> None:
    a, b = lan.station("a"), lan.station("b")
    a.sync._state_path = tmp_path / "source.json"
    lan.run()
    a.browser()
    lan.run()

    a.boot, a.off_by = "boot-2", -5000.0
    a.new_process()
    a.sync._state_path = tmp_path / "source.json"
    a.sync._own = a.sync._load()
    lan.run()
    assert (a.follows, b.follows) == (None, None)
    b.browser()
    lan.run()
    assert (a.follows, b.follows) == ("b", "browser")
    assert abs(a.off_by) <= 0.12


def test_without_the_grant_nothing_is_set_and_the_status_says_why(lan: Lan) -> None:
    a = lan.station("a", off_by=-100.0, granted=False)
    lan.run()
    a.browser()
    lan.run()
    status = a.sync.status()
    assert a.sets == []
    assert (status["source"], status["unset_source"]) == (None, "browser")
    assert status["not_set_because"] == "No permission to set the clock."
    assert status["difference_s"] == pytest.approx(100.0)
    assert a.sync.beacon_fields()["time_source"] == ""

    a.granted = True
    lan.run()
    assert (a.follows, a.sync.status()["not_set_because"]) == ("browser", "")
    assert abs(a.off_by) <= 0.12


# -- picking the reference ------------------------------------------------------


def test_the_threshold_is_0_12_seconds(lan: Lan) -> None:
    near, far = lan.station("near", off_by=0.11), lan.station("far", off_by=0.13)
    near.sync.evaluate()
    near.sync.ntp_answer(lan.true_time())
    far.sync.evaluate()
    assert near.sets == []
    assert len(far.sets) == 1
    assert far.off_by == pytest.approx(0.0, abs=1e-3)


def test_ntp_replaces_a_running_browser_source(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b", off_by=50.0)
    lan.run()
    a.browser(off_by=50.0)
    lan.run()
    b.sync.ntp_answer(lan.true_time())
    lan.run()
    assert (a.follows, b.follows) == ("b", "ntp")
    assert max(abs(a.off_by), abs(b.off_by)) <= 2.0


def test_of_two_equal_sources_the_newer_follows_the_older_and_takes_over_when_it_leaves(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b")
    a.sync.ntp_answer(lan.true_time())
    lan.run(60.0)
    b.reachable = a.reachable = False
    b.sync.ntp_answer(lan.true_time())
    b.reachable = a.reachable = True
    lan.run()
    assert (a.follows, b.follows) == ("ntp", "a")
    assert b.sync.beacon_fields()["time_source"] == ""
    a.reachable = False
    lan.run()
    assert b.follows == "ntp"


def test_stations_that_sync_together_agree_on_one(lan: Lan) -> None:
    stations = [lan.station(name) for name in ("c", "a", "b")]
    for station in stations:
        station.reachable = False
    for station in stations:
        lan.now += 0.5
        station.sync.ntp_answer(lan.true_time())
    for station in stations:
        station.reachable = True
    for _ in range(5):
        lan.run(2.0)
        assert [s.follows for s in stations] == ["a", "ntp", "a"]


def test_best_source_of_nothing_is_none() -> None:
    assert best_source([]) is None


def test_a_source_ends_after_a_day(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b")
    a.sync.ntp_answer(lan.true_time())
    lan.run()
    lan.now += MAX_SOURCE_AGE_S
    assert a.sync.beacon_fields()["time_source"] == ""  # even before the next evaluation
    lan.run()
    assert (a.follows, b.follows) == (None, None)


def test_a_public_address_is_never_believed(lan: Lan) -> None:
    a, b = lan.station("a", off_by=300.0), lan.station("b")
    b.ip = "8.8.8.8"
    b.sync.ntp_answer(lan.true_time())
    lan.run()
    assert (a.follows, a.sets) == (None, [])


def test_a_disagreeing_station_of_equal_rank_is_listed(lan: Lan) -> None:
    a = lan.station("a")
    lan.station("b", os_synced=True, off_by=-30.0)
    a.sync.ntp_answer(lan.true_time())
    lan.run()
    (other,) = a.sync.status()["disagreeing"]
    assert (other["name"], other["source"]) == ("b", "ntp")
    assert other["difference_s"] == pytest.approx(-30.0)


def test_a_station_that_yielded_lists_its_own_disagreeing_source(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b")
    a.sync.ntp_answer(lan.true_time())
    lan.run(60.0)
    b.sync.ntp_answer(lan.true_time() + 30.0)
    lan.run()
    assert b.follows == "a"
    (own,) = b.sync.status()["disagreeing"]
    assert (own["ip"], own["source"], own["difference_s"]) == ("", "ntp", pytest.approx(30.0))


# -- the browser's report -------------------------------------------------------


@pytest.mark.parametrize("address", ["127.0.0.1", "192.0.2.10", "192.0.2.11", "", "not an address"])
def test_a_browser_on_a_station_does_not_count(lan: Lan, address: str) -> None:
    a = lan.station("a", off_by=-100.0)
    lan.station("b")
    lan.run()
    assert a.browser(address=address) is False
    lan.run()
    assert (a.follows, a.sets) == (None, [])


def test_a_browser_opened_at_startup_waits_for_the_other_stations(lan: Lan) -> None:
    a = lan.station("a", off_by=-100.0)
    a.browser()
    lan.run(4.0)
    assert a.follows is None
    lan.run(4.0)
    assert a.follows == "browser"


def test_the_wait_starts_when_the_station_can_hear_the_others(lan: Lan) -> None:
    a = lan.station("a", off_by=-100.0)
    a.listening = False
    lan.run(30.0)
    a.listening = True
    a.browser()
    lan.run(4.0)
    assert a.follows is None
    lan.run(4.0)
    assert a.follows == "browser"


def test_an_old_report_is_not_used(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b")
    b.sync.ntp_answer(lan.true_time())
    lan.run()
    a.browser(off_by=60.0)
    lan.run(20.0)
    b.reachable = False
    lan.run()
    assert (a.follows, a.sets) == (None, [])


# -- the system's own NTP -------------------------------------------------------


def test_a_system_synced_clock_is_an_ntp_source_that_never_ages(lan: Lan) -> None:
    a, b = lan.station("a", os_synced=True), lan.station("b", off_by=80.0)
    lan.run(120.0)
    assert (a.follows, b.follows) == ("ntp", "a")
    assert a.sync.status()["age_s"] == 0.0


def test_a_clock_the_system_keeps_by_ntp_is_never_set_by_another_station(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b", os_synced=True)
    a.sync.ntp_answer(lan.true_time() + 5.0)
    lan.run(60.0)
    assert (b.follows, b.sets) == ("ntp", [])


def test_a_fresh_system_sync_is_not_undone(lan: Lan) -> None:
    a = lan.station("a")
    lan.run()
    a.browser(off_by=5.0)
    lan.run(40.0)
    assert (len(a.sets), a.off_by) == (1, pytest.approx(5.0, abs=1e-3))
    # An uplink appears: the system corrects the clock right after the last look at its state.
    a.os_synced, a.off_by = True, 0.0
    lan.run(4.0)
    assert (len(a.sets), a.off_by, a.follows) == (1, 0.0, "ntp")


def test_a_mac_never_sets_its_clock_but_gives_the_time(lan: Lan) -> None:
    mac, pi = lan.station("mac", platform="darwin", os_synced=True), lan.station("pi", off_by=80.0)
    lan.run()
    assert (mac.follows, pi.follows) == ("ntp", "mac")
    pi.sync.ntp_answer(lan.true_time() + 30.0)
    lan.run(60.0)
    # The Pi's sync is the older one now: the Mac's counts as fresh at each look.
    assert (mac.follows, pi.follows) == ("pi", "ntp")
    assert mac.sets == []
    assert mac.sync.status()["not_set_because"] == "macOS sets its own clock."


@pytest.mark.parametrize(
    ("platform", "answer", "expected"),
    [
        ("darwin", None, True),
        ("win32", None, False),
        ("linux", "yes\n", True),
        ("linux", "no\n", False),
        ("linux", OSError("no timedatectl"), False),
        ("linux", subprocess.TimeoutExpired("timedatectl", 5), False),
    ],
)
def test_os_reports_synchronised(
    monkeypatch: pytest.MonkeyPatch, platform: str, answer: str | Exception | None, expected: bool
) -> None:
    def _run(*_a: Any, **_k: Any) -> Any:
        if isinstance(answer, Exception):
            raise answer
        assert answer is not None
        return SimpleNamespace(stdout=answer)

    monkeypatch.setattr(clock_sync.sys, "platform", platform)
    monkeypatch.setattr(clock_sync.subprocess, "run", _run)
    assert clock_sync.os_reports_synchronised() is expected


# -- setting the clock ----------------------------------------------------------


def test_a_refused_set_is_retried_after_a_minute(lan: Lan) -> None:
    a, b = lan.station("a", off_by=60.0), lan.station("b", os_synced=True)
    a.set_works = False
    lan.run(30.0)
    assert len(a.sets) == 1
    assert (a.follows, a.sync.status()["not_set_because"]) == ("b", "The system refused to set the clock.")
    a.set_works = True
    lan.run(60.0)
    assert (len(a.sets), a.sync.status()["not_set_because"]) == (2, "")
    correction = a.sync.status()["last_correction"]
    assert correction["seconds"] == pytest.approx(-60.0)
    assert (correction["source"], correction["peer"]) == ("ntp", {"name": "b", "ip": b.ip})


def test_a_failed_set_by_the_stations_own_source_is_retried_too(lan: Lan) -> None:
    a = lan.station("a", off_by=60.0)
    a.set_works = False
    assert "NOT set" in a.sync.ntp_answer(lan.true_time())
    assert (a.follows, a.sync.beacon_fields()["time_source"]) == (None, "")
    a.set_works = True
    lan.run(70.0)
    assert (len(a.sets), a.follows) == (2, "ntp")
    assert abs(a.off_by) <= 0.12


def test_a_slow_set_is_made_up_for(lan: Lan) -> None:
    a = lan.station("a", off_by=60.0)
    a.set_takes = 0.5
    a.sync.ntp_answer(lan.true_time())
    assert (len(a.sets), a.follows) == (2, "ntp")
    assert a.off_by == pytest.approx(0.0, abs=1e-3)
    assert a.sync.status()["last_correction"]["seconds"] == pytest.approx(-60.0)

    a.off_by = 60.0
    lan.run(4.0)
    assert len(a.sets) == 3  # it knows by now
    assert a.off_by == pytest.approx(0.0, abs=1e-3)


def test_a_set_too_slow_to_make_up_for_waits_a_minute(lan: Lan) -> None:
    a = lan.station("a", off_by=60.0)
    a.set_takes = 3.0
    assert "The clock could not be set exactly enough." in a.sync.ntp_answer(lan.true_time())
    lan.run(30.0)
    assert len(a.sets) == 2
    assert a.follows is None


def test_a_mac_reports_its_clock_only_from_two_seconds_on(lan: Lan) -> None:
    mac, pi = lan.station("mac", platform="darwin", os_synced=True), lan.station("pi")
    pi.sync.ntp_answer(lan.true_time() + 1.5)
    lan.run(60.0)
    assert (mac.follows, mac.sync.status()["not_set_because"]) == ("pi", "")
    assert mac.sync.status()["disagreeing"] == []


def test_a_clock_moved_by_hand_is_put_back_while_the_source_holds(lan: Lan) -> None:
    a = lan.station("a")
    a.sync.ntp_answer(lan.true_time())
    a.off_by = 3600.0
    lan.run()
    assert abs(a.off_by) <= 0.12


@pytest.mark.parametrize(
    ("station", "answer_off_by", "expected"),
    [
        ({}, 0.1, "clock within 0.10s of NTP; not set"),
        ({"off_by": -10.0}, 0.0, "clock set (drift was 10.0s)"),
        ({"off_by": -10.0, "granted": False}, 0.0, "NOT set (drift 10.0s): No permission to set the clock."),
        ({"os_synced": True}, 10.0, "the system's own NTP sync stands"),
    ],
)
def test_ntp_answer_says_what_came_of_it(
    lan: Lan, station: dict[str, Any], answer_off_by: float, expected: str
) -> None:
    a = lan.station("a", **station)
    assert expected in a.sync.ntp_answer(lan.true_time() + answer_off_by)


def test_ntp_answer_names_the_older_sync_it_follows(lan: Lan) -> None:
    a, b = lan.station("a"), lan.station("b")
    a.sync.ntp_answer(lan.true_time())
    lan.run(60.0)
    assert "following the older NTP sync of a" in b.sync.ntp_answer(lan.true_time())


# -- the source outlives the process, not the boot ------------------------------


def _restarted(station: Station, path: Path) -> ClockSource | None:
    station.new_process()
    station.sync._state_path = path
    return station.sync._load()


def test_a_restart_of_the_application_keeps_the_source(lan: Lan, tmp_path: Path) -> None:
    path = tmp_path / "source.json"
    a = lan.station("a")
    a.sync._state_path = path
    a.sync.ntp_answer(lan.true_time())
    lan.now += 100.0
    kept = _restarted(a, path)
    assert kept is not None
    assert (kept.kind, kept.synced_at) == ("ntp", 1000.0)
    assert kept.offset + lan.now == pytest.approx(lan.true_time())
    a.boot = ""
    assert _restarted(a, path) is None


def test_a_system_with_no_boot_id_keeps_nothing(lan: Lan, tmp_path: Path) -> None:
    a = lan.station("a", boot="")
    a.sync._state_path = tmp_path / "source.json"
    a.sync.ntp_answer(lan.true_time())
    assert json.loads((tmp_path / "source.json").read_text()) == {}


def test_an_unwritable_folder_costs_only_the_restart(lan: Lan, tmp_path: Path) -> None:
    a = lan.station("a")
    a.sync._state_path = tmp_path / "missing" / "source.json"
    a.sync.ntp_answer(lan.true_time())
    assert a.follows == "ntp"


_KEPT = {"boot_id": "boot-1", "kind": "ntp", "offset": _TRUE - 1000.0, "synced_at": 900.0}


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        json.dumps(_KEPT | {"boot_id": "boot-0"}),
        json.dumps(_KEPT | {"kind": "gps"}),
        json.dumps(_KEPT | {"kind": []}),
        json.dumps(_KEPT | {"offset": None}),
        json.dumps(_KEPT | {"offset": True}),
        json.dumps(_KEPT | {"offset": 10**400}),
        json.dumps(_KEPT | {"offset": 0.0}),
        json.dumps(_KEPT | {"synced_at": "abc"}),
        json.dumps(_KEPT | {"synced_at": float("nan")}),
        json.dumps(_KEPT | {"synced_at": 2000.0}),
    ],
)
def test_a_kept_source_that_is_not_usable_is_dropped(lan: Lan, tmp_path: Path, content: str) -> None:
    path = tmp_path / "source.json"
    a = lan.station("a")
    path.write_text(json.dumps(_KEPT))
    assert _restarted(a, path) is not None
    path.write_text(content)
    assert _restarted(a, path) is None


def test_read_boot_id(tmp_path: Path) -> None:
    (tmp_path / "id").write_text("abc\n")
    assert clock_sync.read_boot_id(tmp_path / "id") == "abc"
    assert clock_sync.read_boot_id(tmp_path / "missing") == ""


def test_steady_now_only_moves_forward() -> None:
    first = clock_sync.steady_now()
    assert clock_sync.steady_now() >= first


# -- the worker thread ----------------------------------------------------------


def test_the_worker_evaluates_survives_an_error_and_stops(monkeypatch: pytest.MonkeyPatch, lan: Lan) -> None:
    monkeypatch.setattr(clock_sync, "_TICK_S", 0.001)
    sync = lan.station("a").sync
    calls: list[int] = []
    again = threading.Event()

    def _evaluate() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        again.set()

    monkeypatch.setattr(sync, "evaluate", _evaluate)
    sync.start()
    thread = sync._thread
    sync.start()  # already running
    assert sync._thread is thread
    assert again.wait(5.0)
    sync.stop()
    assert thread is not None and not thread.is_alive()
    sync.stop()
