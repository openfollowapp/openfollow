# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""OSC as another system sends it, for the checks of the station's OSC input.

Packed by liblo 0.36 (https://github.com/radarsat1/liblo, LGPL 2.1; none of its code is here), which shares nothing
with the ``python-osc`` that OpenFollow reads them with. They are sent as they are, except where a check says so.
"""

from __future__ import annotations

from typing import NamedTuple


class Move(NamedTuple):
    title: str
    packet: bytes
    places: dict[int, tuple[float | None, float | None, float | None]]  # per marker; ``None``: that axis stays


class Park(NamedTuple):
    title: str
    packet: bytes
    parked: set[int]  # then, of markers 1 and 2


class Profile(NamedTuple):
    title: str
    packet: bytes
    profiles: dict[int, str]  # per marker then; off is none


MOVES = (
    Move(
        "three numbers",
        bytes.fromhex("2f6d61726b65722f320000002c66666600000000405000003fc000003f000000"),
        {2: (3.25, 1.5, 0.5)},
    ),
    Move(
        "three whole numbers",
        bytes.fromhex("2f6d61726b65722f320000002c69696900000000fffffffc0000000500000002"),
        {2: (-4, 5, 2)},
    ),
    Move(
        "three long whole numbers",
        bytes.fromhex("2f6d61726b65722f320000002c68686800000000000000000000000400000000000000020000000000000001"),
        {2: (4, 2, 1)},
    ),
    Move(
        "three double numbers",
        bytes.fromhex("2f6d61726b65722f320000002c64646400000000bff3be76c8b439583fe224dd2f1a9fbe3ffe4189374bc6a8"),
        {2: (-1.234, 0.567, 1.891)},
    ),
    Move(
        "numbers of three kinds",
        bytes.fromhex("2f6d61726b65722f320000002c666964000000003fe00000000000033fd0000000000000"),
        {2: (1.75, 3, 0.25)},
    ),
    Move("X alone", bytes.fromhex("2f6d61726b65722f322f78002c66000040300000"), {2: (2.75, None, None)}),
    Move("Y alone", bytes.fromhex("2f6d61726b65722f322f79002c66000040840000"), {2: (None, 4.125, None)}),
    Move("Z alone", bytes.fromhex("2f6d61726b65722f322f7a002c6600003f600000"), {2: (None, None, 0.875)}),
    Move("X alone as a whole number", bytes.fromhex("2f6d61726b65722f322f78002c690000fffffffd"), {2: (-3, None, None)}),
    Move(
        "both markers in a bundle",
        bytes.fromhex("""
        2362756e646c65000000000000000001000000202f6d61726b65722f310000002c66666600000000c02000003fa000003f400000
        000000202f6d61726b65722f320000002c6666660000000040100000407000003fc00000
    """),
        {1: (-2.5, 1.25, 0.75), 2: (2.25, 3.75, 1.5)},
    ),
    Move(
        "a bundle of an earlier time",
        bytes.fromhex("""
        2362756e646c6500e000000000000000000000202f6d61726b65722f310000002c666666000000003f00000040b0000040100000
        000000202f6d61726b65722f320000002c66666600000000c0b000003e8000003e000000
    """),
        {1: (0.5, 5.5, 2.25), 2: (-5.5, 0.25, 0.125)},
    ),
    Move(
        "a bundle of a later time",
        bytes.fromhex("""
        2362756e646c6500fffffff000000000000000202f6d61726b65722f310000002c6666660000000040900000403000003f900000
        000000202f6d61726b65722f320000002c66666600000000bf4000004090000040500000
    """),
        {1: (4.5, 2.75, 1.125), 2: (-0.75, 4.5, 3.25)},
    ),
    Move(
        "the three axes in a bundle",
        bytes.fromhex("""
        2362756e646c65000000000000000001000000142f6d61726b65722f322f78002c6600003fa00000000000142f6d61726b65722f
        322f79002c66000040200000000000142f6d61726b65722f322f7a002c6600003f200000
    """),
        {2: (1.25, 2.5, 0.625)},
    ),
    Move(
        "a bundle in a bundle",
        bytes.fromhex("""
        2362756e646c65000000000000000001000000582362756e646c65000000000000000001000000202f6d61726b65722f31000000
        2c66666600000000c06000003f0000003fe00000000000202f6d61726b65722f320000002c6666660000000040a800003f900000
        40300000
    """),
        {1: (-3.5, 0.5, 1.75), 2: (5.25, 1.125, 2.75)},
    ),
)

# What must move nothing: the wrong types, numbers and addresses.
REFUSED = (
    ("true instead of numbers", bytes.fromhex("2f6d61726b65722f320000002c54545400000000")),
    ("false as the last number", bytes.fromhex("2f6d61726b65722f320000002c666646000000003f80000040000000")),
    ("true as X", bytes.fromhex("2f6d61726b65722f322f78002c540000")),
    ("false as Z", bytes.fromhex("2f6d61726b65722f322f7a002c460000")),
    ("a word as a number", bytes.fromhex("2f6d61726b65722f320000002c666673000000003f800000400000006869676800000000")),
    ("a word as Y", bytes.fromhex("2f6d61726b65722f322f79002c7300006c65667400000000")),
    ("nil as a number", bytes.fromhex("2f6d61726b65722f320000002c4e666600000000400000003f800000")),
    ("nil as X", bytes.fromhex("2f6d61726b65722f322f78002c4e0000")),
    ("a blob as X", bytes.fromhex("2f6d61726b65722f322f78002c6200000000000401020304")),
    ("a MIDI message as X", bytes.fromhex("2f6d61726b65722f322f78002c6d000000903c64")),
    ("a time as X", bytes.fromhex("2f6d61726b65722f322f78002c740000e000000000000000")),
    ("infinitum as X", bytes.fromhex("2f6d61726b65722f322f78002c490000")),
    ("a symbol as X", bytes.fromhex("2f6d61726b65722f322f78002c5300006c65667400000000")),
    ("a character as X", bytes.fromhex("2f6d61726b65722f322f78002c63000000000035")),
    ("no number", bytes.fromhex("2f6d61726b65722f320000002c000000")),
    ("two numbers instead of three", bytes.fromhex("2f6d61726b65722f320000002c6666003f80000040000000")),
    ("no number for X", bytes.fromhex("2f6d61726b65722f322f78002c000000")),
    ("two numbers for X", bytes.fromhex("2f6d61726b65722f322f78002c6666003f80000040000000")),
    ("X beyond 10 km", bytes.fromhex("2f6d61726b65722f320000002c66666600000000461c44003f8000003f800000")),
    ("Y beyond 10 km the other way", bytes.fromhex("2f6d61726b65722f322f79002c660000c61c4400")),
    ("the largest number", bytes.fromhex("2f6d61726b65722f322f7a002c6600007f7fffff")),
    ("a double beyond every float", bytes.fromhex("2f6d61726b65722f322f78002c6400007e37e43c8800759c")),
    ("not a number", bytes.fromhex("2f6d61726b65722f320000002c666666000000003f8000007fc000003f800000")),
    ("not a number as X", bytes.fromhex("2f6d61726b65722f322f78002c6600007fc00000")),
    ("infinity", bytes.fromhex("2f6d61726b65722f322f79002c6600007f800000")),
    ("less than any number", bytes.fromhex("2f6d61726b65722f320000002c666666000000003f8000003f800000ff800000")),
    ("a position for every marker", bytes.fromhex("2f6d61726b65722f616c6c002c666666000000003f800000400000003f800000")),
    ("X for every marker", bytes.fromhex("2f6d61726b65722f616c6c2f780000002c6600003f800000")),
    ("a marker without a number", bytes.fromhex("2f6d61726b6572002c666666000000003f800000400000003f800000")),
    ("a marker called two", bytes.fromhex("2f6d61726b65722f74776f002c666666000000003f800000400000003f800000")),
    ("marker -2", bytes.fromhex("2f6d61726b65722f2d3200002c666666000000003f800000400000003f800000")),
    ("marker 2.0", bytes.fromhex("2f6d61726b65722f322e30002c666666000000003f800000400000003f800000")),
    (
        "a marker of thirty digits",
        bytes.fromhex("""
        2f6d61726b65722f32323232323232323232323232323232323232323232323232323232323200002c666666000000003f800000
        400000003f800000
    """),
    ),
    ("an axis there is not", bytes.fromhex("2f6d61726b65722f322f77002c6600003f800000")),
    ("a longer address", bytes.fromhex("2f6d61726b65722f322f782f790000002c6600003f800000")),
    ("a capital letter", bytes.fromhex("2f4d61726b65722f320000002c666666000000003f800000400000003f800000")),
    (
        "a marker the station does not control",
        bytes.fromhex("2f6d61726b65722f330000002c66666600000000c0b000004060000040080000"),
    ),
)

# Their numbers are replaced: three for marker 1, and one for X and for Y of marker 2.
MARKER_1 = bytes.fromhex("2f6d61726b65722f310000002c666666000000003e8000003f0000003f800000")
MARKER_2_X = bytes.fromhex("2f6d61726b65722f322f78002c6600003e800000")
MARKER_2_Y = bytes.fromhex("2f6d61726b65722f322f79002c6600003f000000")

# One after the other. Marker 3 is not the station's.
PARKS = (
    Park("parked", bytes.fromhex("2f6d61726b65722f322f7061726b00002c000000"), {2}),
    Park("marker 3 parked", bytes.fromhex("2f6d61726b65722f332f7061726b00002c000000"), {2}),
    Park("unparked", bytes.fromhex("2f6d61726b65722f322f756e7061726b000000002c000000"), set()),
    Park(
        "parked, with a number that says nothing",
        bytes.fromhex("2f6d61726b65722f322f7061726b00002c69000000000000"),
        {2},
    ),
    Park(
        "unparked, with a number that says nothing",
        bytes.fromhex("2f6d61726b65722f322f756e7061726b000000002c6600003f800000"),
        set(),
    ),
    Park("every marker parked", bytes.fromhex("2f6d61726b65722f616c6c2f7061726b000000002c000000"), {1, 2}),
    Park("a marker called two parked", bytes.fromhex("2f6d61726b65722f74776f2f7061726b000000002c000000"), {1, 2}),
    Park("every marker unparked", bytes.fromhex("2f6d61726b65722f616c6c2f756e7061726b00002c000000"), set()),
)

PROFILES = (
    Profile(
        "fast", bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c7300006661737400000000"), {2: "fast"}
    ),
    Profile("1", bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c69000000000001"), {2: "slow"}),
    Profile("2.0", bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c66000040000000"), {2: "medium"}),
    Profile("off", bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c7300006f666600"), {}),
    Profile(
        "slow for every marker",
        bytes.fromhex("2f6d61726b65722f616c6c2f70726564696374696f6e00002c730000736c6f7700000000"),
        {1: "slow", 2: "slow"},
    ),
    Profile(
        "0 for every marker", bytes.fromhex("2f6d61726b65722f616c6c2f70726564696374696f6e00002c69000000000000"), {}
    ),
)

# No profiles, and one for a marker that is not the station's.
NO_PROFILES = (
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c69000000000004"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c690000ffffffff"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c6600003fc00000"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c730000717569636b000000"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c540000"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c6600007fc00000"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c000000"),
    bytes.fromhex("2f6d61726b65722f322f70726564696374696f6e000000002c7369006f66660000000000"),
    bytes.fromhex("2f6d61726b65722f332f70726564696374696f6e000000002c730000736c6f7700000000"),
)
