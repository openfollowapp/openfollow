# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Which markers more than one station controls, from this station's ids and the peers' beacons."""

from __future__ import annotations

import pytest

from openfollow.marker_catalog.control_conflicts import (
    ControlConflict,
    find_control_conflicts,
    remote_control_values,
    single_remote_controllers,
)
from openfollow.marker_catalog.sync import ControlValues, PeerSelection

pytestmark = pytest.mark.unit


def _peer(name: str, controlled: list[int], *, station_id: str = "") -> PeerSelection:
    return PeerSelection(station_id=station_id or f"id-{name}", station_name=name, controlled_ids=controlled)


def test_a_marker_this_station_and_a_peer_control_is_a_conflict() -> None:
    conflicts = find_control_conflicts([3, 4], [_peer("Stage Left", [3])])
    assert conflicts == (ControlConflict(marker_id=3, stations=("Stage Left",), this_station=True),)


def test_a_marker_two_peers_control_is_a_conflict_this_station_is_not_in() -> None:
    conflicts = find_control_conflicts([1], [_peer("Stage Left", [5]), _peer("FOH", [5])])
    assert conflicts == (ControlConflict(marker_id=5, stations=("FOH", "Stage Left"), this_station=False),)


@pytest.mark.parametrize(
    ("controlled", "peers"),
    [
        pytest.param([3], [], id="no-peers"),
        pytest.param([3], [_peer("Stage Left", [4])], id="different-markers"),
        pytest.param([], [_peer("Stage Left", [4])], id="one-peer-alone"),
        pytest.param([], [_peer("Stage Left", [4, 4])], id="a-peer-listing-a-marker-twice"),
        pytest.param([3, 3], [], id="this-station-listing-a-marker-twice"),
    ],
)
def test_a_marker_one_station_controls_is_no_conflict(controlled: list[int], peers: list[PeerSelection]) -> None:
    assert find_control_conflicts(controlled, peers) == ()


def test_a_peer_without_a_name_is_named_by_its_station_id() -> None:
    conflicts = find_control_conflicts([3], [_peer("", [3], station_id="5f0c-station")])
    assert conflicts[0].stations == ("5f0c-station",)


def test_conflicts_come_by_marker_id_with_their_stations_in_name_order() -> None:
    peers = [_peer("stage right", [9, 2]), _peer("FOH", [9]), _peer("Booth", [2])]
    conflicts = find_control_conflicts([9], peers)
    assert [(c.marker_id, c.stations, c.this_station) for c in conflicts] == [
        (2, ("Booth", "stage right"), False),
        (9, ("FOH", "stage right"), True),
    ]


def test_a_conflict_serialises_for_the_stats_api() -> None:
    conflict = ControlConflict(marker_id=3, stations=("FOH", "Stage Left"), this_station=True)
    assert conflict.to_dict() == {"marker_id": 3, "stations": ["FOH", "Stage Left"], "this_station": True}


_FAST = ControlValues(speed=2.0, min_speed=0.1, max_speed=3.0, profile="fast")


def _driving(name: str, controlled: list[int], values: dict[int, ControlValues]) -> PeerSelection:
    return PeerSelection(station_id=f"id-{name}", station_name=name, controlled_ids=controlled, control_values=values)


def test_a_marker_one_peer_controls_shows_that_peers_values() -> None:
    assert remote_control_values([1], [_driving("FOH", [5], {5: _FAST})]) == {5: _FAST}


@pytest.mark.parametrize(
    ("controlled", "peers"),
    [
        pytest.param([1], [_driving("FOH", [5], {})], id="peer-sent-no-values"),
        pytest.param([1], [], id="no-station-controls-it"),
        pytest.param([1], [_driving("FOH", [5], {5: _FAST}), _driving("Stage Left", [5], {5: _FAST})], id="two-peers"),
        pytest.param([1], [_driving("FOH", [5], {5: _FAST}), _driving("Stage Left", [5], {})], id="two-one-silent"),
        pytest.param([5], [_driving("FOH", [5], {5: _FAST})], id="this-station-controls-it"),
    ],
)
def test_a_marker_without_one_clear_controller_shows_no_values(
    controlled: list[int], peers: list[PeerSelection]
) -> None:
    assert remote_control_values(controlled, peers) == {}


def test_values_a_peer_sent_for_a_marker_it_does_not_list_are_not_shown() -> None:
    assert remote_control_values([], [_driving("FOH", [5], {6: _FAST})]) == {}


def _addressed(name: str, controlled: list[int], address: str) -> PeerSelection:
    return PeerSelection(station_id=f"id-{name}", station_name=name, controlled_ids=controlled, address=address)


def test_a_marker_one_peer_controls_maps_to_that_peers_address() -> None:
    peers = [_addressed("Stage Left", [4, 4, 5], "192.0.2.21"), _addressed("FOH", [6], "192.0.2.22")]
    assert single_remote_controllers([1], peers) == {4: "192.0.2.21", 5: "192.0.2.21", 6: "192.0.2.22"}


@pytest.mark.parametrize(
    ("controlled", "peers"),
    [
        pytest.param([], [_addressed("A", [4], "192.0.2.21"), _addressed("B", [4], "192.0.2.22")], id="two-peers"),
        pytest.param([4], [_addressed("A", [4], "192.0.2.21")], id="this-station-too"),
        pytest.param([], [_addressed("A", [4], "")], id="no-address"),
        pytest.param([], [], id="no-peers"),
    ],
)
def test_a_marker_without_exactly_one_remote_controller_maps_to_none(
    controlled: list[int], peers: list[PeerSelection]
) -> None:
    assert single_remote_controllers(controlled, peers) == {}
