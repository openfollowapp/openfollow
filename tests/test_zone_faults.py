# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What keeps a zone from doing what it is ticked for, and when it does nothing at all."""

from __future__ import annotations

import pytest

from openfollow.configuration import TriggerZoneConfig
from openfollow.zones.faults import NOT_USED, OSC_OFF, zone_faults, zone_in_use, zone_usage

pytestmark = pytest.mark.unit

_DESTS = {"d"}


def _zone(**kw: object) -> TriggerZoneConfig:
    fields: dict[str, object] = {"destination_id": "d", "osc_address_first_entry": "/go"}
    fields.update(kw)
    return TriggerZoneConfig(**fields)  # type: ignore[arg-type]


def _texts(zone: TriggerZoneConfig, *, heights_on: bool = True) -> list[str]:
    return [f.text for f in zone_faults(zone, _DESTS, heights_on=heights_on)]


def test_a_zone_set_up_for_osc_has_no_fault() -> None:
    assert _texts(_zone()) == []


@pytest.mark.parametrize(
    ("kw", "faults"),
    [
        ({"destination_id": ""}, ["No destination"]),
        ({"destination_id": "gone"}, ["Destination missing"]),
        ({"osc_address_first_entry": "  "}, ["No OSC addresses set"]),
        ({"destination_id": "", "osc_address_first_entry": ""}, ["No destination", "No OSC addresses set"]),
        ({"osc_address_first_entry": '""'}, ["No OSC addresses set"]),
        ({"osc_address_partial_exit": '/cue "open'}, ["Unclosed quote in Partial Exit"]),
        ({"osc_address_first_entry": '/cue "open'}, ["Unclosed quote in First Entry"]),
    ],
    ids=[
        "no-destination",
        "deleted-destination",
        "no-address",
        "both-in-fix-order",
        "empty-quotes",
        "unclosed-quote",
        "only-address-unclosed",
    ],
)
def test_osc_faults(kw: dict[str, object], faults: list[str]) -> None:
    assert _texts(_zone(**kw)) == faults


def test_any_one_address_is_enough() -> None:
    assert _texts(_zone(osc_address_first_entry="", osc_address_final_exit="/out")) == []


def test_a_fault_names_its_field_and_the_line_under_it() -> None:
    (fault,) = zone_faults(_zone(osc_address_final_exit='/x "y'), _DESTS, heights_on=True)
    assert (fault.field, fault.message) == ("osc_address_final_exit", "Close the quote.")


def test_osc_set_up_badly_is_no_fault_while_send_osc_is_off() -> None:
    assert _texts(_zone(send_osc=False, destination_id="", osc_address_first_entry="")) == []


@pytest.mark.parametrize(
    ("z_offset", "heights_on", "faults"),
    [(0.0, True, ["No Z offset set"]), (0.5, True, []), (0.0, False, [])],
    ids=["no-offset", "offset", "heights-hidden"],
)
def test_the_z_offset_fault(z_offset: float, heights_on: bool, faults: list[str]) -> None:
    zone = _zone(send_osc=False, raise_markers=True, z_offset=z_offset)
    assert _texts(zone, heights_on=heights_on) == faults


@pytest.mark.parametrize(
    ("kw", "heights_on", "osc_on", "usage"),
    [
        ({}, True, True, ""),
        ({}, True, False, OSC_OFF),
        ({"send_osc": False}, True, True, NOT_USED),
        ({"send_osc": False, "raise_markers": True}, True, False, ""),
        ({"send_osc": False, "raise_markers": True}, False, True, NOT_USED),
    ],
    ids=["osc", "osc-while-trigger-zones-off", "nothing", "z-only", "z-only-heights-hidden"],
)
def test_usage(kw: dict[str, object], heights_on: bool, osc_on: bool, usage: str) -> None:
    zone = _zone(**kw)
    assert zone_usage(zone, osc_on=osc_on, heights_on=heights_on) == usage
    assert zone_in_use(zone, heights_on=heights_on) is (usage != NOT_USED)
