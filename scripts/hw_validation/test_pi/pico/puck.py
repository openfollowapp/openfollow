# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The simulated 3D Mouse's identity, reports and commands. No hardware access, runs under CPython too."""

# SpaceNavigator: the station's udev rule and device profile match on these.
VID = 0x046D
PID = 0xC626
MANUFACTURER = "3Dconnexion"
PRODUCT = "SpaceNavigator"

RAW_MAX = 350  # raw value at full deflection
AXES = ("x", "y", "z", "pitch", "roll", "yaw")  # order of the raw values in the reports

# Report 1: translation, 2: rotation, 3: two buttons, 4 (output): LED.
REPORT_DESCRIPTOR = bytes(
    (
        0x05, 0x01, 0x09, 0x08, 0xA1, 0x01,  # Generic Desktop, Multi-axis Controller, Application
        0xA1, 0x00, 0x85, 0x01,  # Physical, report 1
        0x16, 0xA2, 0xFE, 0x26, 0x5E, 0x01,  # logical -350..350
        0x36, 0x88, 0xFA, 0x46, 0x78, 0x05, 0x55, 0x0C, 0x65, 0x11,  # physical -1400..1400
        0x09, 0x30, 0x09, 0x31, 0x09, 0x32, 0x75, 0x10, 0x95, 0x03, 0x81, 0x02, 0xC0,  # X, Y, Z
        0xA1, 0x00, 0x85, 0x02,  # Physical, report 2
        0x09, 0x33, 0x09, 0x34, 0x09, 0x35, 0x75, 0x10, 0x95, 0x03, 0x81, 0x02, 0xC0,  # Rx, Ry, Rz
        0xA1, 0x02, 0x85, 0x03, 0x05, 0x09, 0x19, 0x01, 0x29, 0x02,  # Logical, report 3, buttons 1-2
        0x15, 0x00, 0x25, 0x01, 0x35, 0x00, 0x45, 0x01, 0x55, 0x00, 0x65, 0x00,
        0x75, 0x01, 0x95, 0x02, 0x81, 0x02, 0x95, 0x0E, 0x81, 0x03, 0xC0,
        0xA1, 0x02, 0x85, 0x04, 0x05, 0x08, 0x09, 0x4B,  # Logical, report 4, generic indicator
        0x75, 0x01, 0x95, 0x01, 0x91, 0x02, 0x95, 0x07, 0x91, 0x03, 0xC0,
        0xC0,
    )
)  # fmt: skip


def axis_reports(axes):
    """Reports 1 and 2 for six raw values in ``AXES`` order."""
    out = []
    for report_id, values in ((1, axes[:3]), (2, axes[3:])):
        report = bytearray((report_id,))
        for value in values:
            report += (value & 0xFFFF).to_bytes(2, "little")
        out.append(report)
    return out


def button_report(buttons):
    """Report 3 for a bit mask, bit 0 the left button."""
    return bytearray((3, buttons & 3, 0))


def parse(line):
    """``(verb, args)`` for a command line; raises ``ValueError`` with what is wrong.

    plug / unplug / release / status / demo
    axes <x> <y> <z> <pitch> <roll> <yaw>    raw values, -350..350
    axis <name> <value>
    button <1|2> <0|1>
    """
    words = line.split()
    if not words:
        raise ValueError("empty")
    verb, args = words[0], words[1:]
    if verb in ("plug", "unplug", "release", "status", "demo"):
        if args:
            raise ValueError(verb + " takes no value")
        return verb, ()
    if verb == "axes":
        if len(args) != 6:
            raise ValueError("axes takes six values")
        return verb, tuple(_raw(a) for a in args)
    if verb == "axis":
        if len(args) != 2 or args[0] not in AXES:
            raise ValueError("axis takes a name and a value")
        return verb, (AXES.index(args[0]), _raw(args[1]))
    if verb == "button":
        if len(args) != 2 or args[0] not in ("1", "2") or args[1] not in ("0", "1"):
            raise ValueError("button takes 1 or 2 and 0 or 1")
        return verb, (int(args[0]) - 1, int(args[1]))
    raise ValueError("unknown command")


def _raw(text):
    value = int(text)
    if not -RAW_MAX <= value <= RAW_MAX:
        raise ValueError("value out of range")
    return value


def demo_steps():
    """``(ms, axes, buttons)``: each axis to half deflection both ways, then each button."""
    rest = (0,) * 6
    for i in range(6):
        for value in (RAW_MAX // 2, -RAW_MAX // 2):
            yield 700, tuple(value if j == i else 0 for j in range(6)), 0
            yield 300, rest, 0
    for mask in (1, 2):
        yield 500, rest, mask
        yield 500, rest, 0
