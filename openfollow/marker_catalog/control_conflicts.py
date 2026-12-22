# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Markers more than one station controls.

Every station sends each marker it controls on every output, so a marker two
stations control jumps between two positions at every receiver. The decision
is made here, once per runtime-stats publish, from this station's controlled
ids and the ones each peer advertises in its catalog-sync beacon; the Operator
Screen, the web marker table and the diagnostics bundle all read that result.
The same beacons say how the one peer controlling a marker drives it, which
the card of a marker this station only views shows.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from openfollow.marker_catalog.sync import ControlValues, PeerSelection


@dataclass(frozen=True)
class ControlConflict:
    """One marker controlled by more than one station.

    ``stations`` names the peers that control it, sorted; ``this_station`` is
    whether this station is one of the controllers too.
    """

    marker_id: int
    stations: tuple[str, ...]
    this_station: bool

    def to_dict(self) -> dict[str, object]:
        return {"marker_id": self.marker_id, "stations": list(self.stations), "this_station": self.this_station}


def find_control_conflicts(
    controlled_ids: Iterable[int], peers: Iterable[PeerSelection]
) -> tuple[ControlConflict, ...]:
    """Every marker at least two stations control, by marker id."""
    controllers: dict[int, list[str]] = {}
    for peer in peers:
        name = peer.station_name or peer.station_id
        for marker_id in set(peer.controlled_ids):
            controllers.setdefault(marker_id, []).append(name)
    own = set(controlled_ids)
    conflicts: list[ControlConflict] = []
    for marker_id, names in sorted(controllers.items()):
        mine = marker_id in own
        if len(names) + mine > 1:
            conflicts.append(ControlConflict(marker_id, tuple(sorted(names, key=str.casefold)), mine))
    return tuple(conflicts)


def remote_control_values(controlled_ids: Iterable[int], peers: Iterable[PeerSelection]) -> dict[int, ControlValues]:
    """The control values of each marker exactly one peer controls and this station does not.

    A marker two stations control has no single speed or profile to show, so it
    gets none, and neither does one whose controller sent none or malformed ones.
    """
    own = set(controlled_ids)
    controllers: dict[int, list[PeerSelection]] = {}
    for peer in peers:
        for marker_id in set(peer.controlled_ids):
            controllers.setdefault(marker_id, []).append(peer)
    out: dict[int, ControlValues] = {}
    for marker_id, owners in controllers.items():
        if marker_id in own or len(owners) != 1:
            continue
        values = owners[0].control_values.get(marker_id)
        if values is not None:
            out[marker_id] = values
    return out


def single_remote_controllers(controlled_ids: Iterable[int], peers: Iterable[PeerSelection]) -> dict[int, str]:
    """Each marker exactly one peer and not this station controls, mapped to that peer's address."""
    controllers: dict[int, list[str]] = {}
    for peer in peers:
        for marker_id in set(peer.controlled_ids):
            controllers.setdefault(marker_id, []).append(peer.address)
    own = set(controlled_ids)
    return {
        marker_id: addresses[0]
        for marker_id, addresses in controllers.items()
        if len(addresses) == 1 and addresses[0] and marker_id not in own
    }
