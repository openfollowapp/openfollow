# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What keeps a zone from doing what it is ticked for, in the order an operator fixes it."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from openfollow.configuration import TriggerZoneConfig
from openfollow.osc.parser import tokenize_osc_message

__all__ = ["NOT_USED", "OSC_OFF", "ZoneFault", "zone_faults", "zone_in_use", "zone_usage"]

NOT_USED = "Not used"
OSC_OFF = "OSC off"

# The four addresses in the order the form shows them, with the name a fault calls them by.
_ADDRESSES = (
    ("osc_address_first_entry", "First Entry"),
    ("osc_address_additional_entry", "Additional Entry"),
    ("osc_address_partial_exit", "Partial Exit"),
    ("osc_address_final_exit", "Final Exit"),
)


@dataclass(frozen=True)
class ZoneFault:
    # What the plan's label and the chip say.
    text: str
    # The form field it belongs to, and the line shown under it.
    field: str
    message: str


def zone_in_use(zone: TriggerZoneConfig, *, heights_on: bool) -> bool:
    """Whether the zone is ticked for anything that can act: OSC, or its Z offset while Zone heights is on."""
    return zone.send_osc or (zone.raise_markers and heights_on)


def zone_usage(zone: TriggerZoneConfig, *, osc_on: bool, heights_on: bool) -> str:
    """``NOT_USED``, ``OSC_OFF`` while Trigger Zones is off for a zone that sends OSC, or ``""``."""
    if not zone_in_use(zone, heights_on=heights_on):
        return NOT_USED
    if zone.send_osc and not osc_on:
        return OSC_OFF
    return ""


def zone_faults(zone: TriggerZoneConfig, destination_ids: Collection[str], *, heights_on: bool) -> list[ZoneFault]:
    faults: list[ZoneFault] = []
    if zone.send_osc:
        if not zone.destination_id:
            faults.append(ZoneFault("No destination", "destination_id", "Choose a destination, or turn Send OSC off."))
        elif zone.destination_id not in destination_ids:
            faults.append(
                ZoneFault(
                    "Destination missing",
                    "destination_id",
                    "This destination was deleted. Choose another, or turn Send OSC off.",
                )
            )
        if not any(_address(getattr(zone, name)) for name, _ in _ADDRESSES):
            faults.append(
                ZoneFault(
                    "No OSC addresses set",
                    "osc_address_first_entry",
                    "Set at least one address, or turn Send OSC off.",
                )
            )
        for name, label in _ADDRESSES:
            value = getattr(zone, name)
            if not value.strip():
                continue
            try:
                tokenize_osc_message(value)
            except ValueError:
                faults.append(ZoneFault(f"Unclosed quote in {label}", name, "Close the quote."))
    if zone.raise_markers and heights_on and zone.z_offset == 0:
        faults.append(
            ZoneFault("No Z offset set", "z_offset", "Set a Z offset, or untick Add the Z offset inside this zone.")
        )
    return faults


def _address(value: str) -> str:
    """The OSC address *value* sends to, "" for none; an unclosed quote counts as one, reported apart."""
    try:
        return tokenize_osc_message(value)[0]
    except ValueError:
        return "?"
