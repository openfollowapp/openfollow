# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Packets to try a reader on, with values that no code of OpenFollow had a hand in.

PSN, OTP and OSC were packed by software from elsewhere, out of the values beside them. For RTTrPM no such encoder
was at hand: there OpenFollow packed the bytes, and the values are what the protocol's own sample code read in them.
None of the projects' code is here. liblo is under the LGPL 2.1, the others are under the MIT license.

- PSN: ``psn_encoder`` of https://github.com/vyv/psn-cpp at 0e0677cb, built for a 64-bit machine, where the
  packet header ends in 4 bytes of padding that hold whatever was in memory
- OTP: the layers of https://github.com/dsmurfin/OTPKit at 159b1f25
- RTTrPM: the Python classes of https://github.com/RTTrP/RTTrP-v2.4.2.0 at 372a569e
- OSC: liblo 0.36 of https://github.com/radarsat1/liblo, one address for each number of zeros that fill a text up

The packets called ``station`` are recorded from a station instead, those with places while marker 1 was moving. What
they hold is what the same software read in them; psn-cpp was built with the 12 byte header of the document for it.
Only the name of the station and its OTP component id are replaced, by others of the same length.
"""

from __future__ import annotations

from typing import Any, NamedTuple


class Packet(NamedTuple):
    output: str  # as the readers are called
    data: bytes
    holds: dict[str, Any]  # by the names of the fields of ``Frame``


PACKETS = {
    "psn data": Packet(
        "psn",
        bytes.fromhex("""
        556794800000100039300000000000000200c901d8df576f01007c800100648000000c009eef83c00000b8400000204001000c00
        0000004000000000000000bf02000c000000803e0000003f0000403f030004000000003f04000c0000001041000000410000e040
        05000c00000080bf000000c0000040c0060008000c30000000000000409c108000000c00000000006f1283ba00509a44
        """),
        {
            "output": "psn",
            "sent": 12345,
            "measured": {1: 12300},
            "sequence": 201,
            "places": {1: (-4.123, 5.75, 2.5), 40000: (0.0, -0.001, 1234.5)},
            "speeds": {1: (2.0, 0.0, -0.5)},
            "valid": {1: 0.5},
        },
    ),
    "psn info": Packet(
        "psn",
        bytes.fromhex("""
        56674c8000001000393000000000000002000401d8df576f01000900412073746174696f6e0200278001000a800000060053c3b8
        72656e0700048000000000409c0d8000000900e697a5e69cace8aa9e
        """),
        {
            "output": "psn info",
            "sent": 12345,
            "sender": "A station",
            "sequence": 4,
            "names": {1: "Søren", 7: "", 40000: "日本語"},
        },
    ),
    "otp transform": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e3539000000000101010000000102030405060708090a0b0c0d0e0fee6b28000000000000000000004120737461
        74696f6e0000000000000000000000000000000000000000000000000100bec80000000000003039800000000000010057640001
        00000001000000000000300c00000000000000001a0002001e848000000000fff85ee00000000900000008000000070000000f00
        0100ffc116880057bcf0002625a00000000e0003055d4a8000000000000000010001002764000200011170000000000000300c00
        000000000000000f00018000000000ffffffff0012d6440001002664000100000003000000000000300c00000000000000000e00
        03000000010000000200000003
        """),
        {
            "output": "otp",
            "sender": "A station",
            "sent": 12345,
            "full": True,
            "measured": {1: 12300, 70000: 12300, 3: 12300},
            "points": {(1, 1), (2, 70000), (1, 3)},
            "priorities": {1: 100, 70000: 100, 3: 100},
            "modules": {(0, 1), (0, 2), (0, 3)},
            "sequence": 4_000_000_000,
            "systems": {200},
            "places": {1: (-4.123, 5.75, 2.5), 70000: (0.0, -0.001, 1234.5)},  # in micrometres, in millimetres
        },
    ),
    "otp names": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e35390000000002009e0000000102030405060708090a0b0c0d0e0f000000050000000000000000004120737461
        74696f6e00000000000000000000000000000000000000000000000002005b000000000001005380000000000700010000000153
        c3b872656e0000000000000000000000000000000000000000000000000000c8000200011170466f6c6c6f7773706f7420737461
        67652072696768742c2066726f6e74206c65
        """),
        {
            "output": "otp names",
            "sender": "A station",
            "points": {(1, 1), (2, 70000)},
            "sequence": 5,
            "systems": {7, 200},
            "names": {1: "Søren", 70000: "Followspot stage right, front le"},
        },
    ),
    "otp modules": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e3539000000000200570000000102030405060708090a0b0c0d0e0f000000060000000000000000004120737461
        74696f6e000000000000000000000000000000000000000000000000010014000000000001000c000000000000000100000003
        """),
        {"output": "otp names", "sender": "A station", "modules": {(0, 1), (0, 3)}, "sequence": 6},
    ),
    "otp systems": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e3539000000000200520000000102030405060708090a0b0c0d0e0f000000070000000000000000004120737461
        74696f6e00000000000000000000000000000000000000000000000003000f0000000000010007800000000007c8
        """),
        {"output": "otp names", "sender": "A station", "sequence": 7, "systems": {7, 200}},
    ),
    "otp asks for systems": Packet(
        "otp",
        bytes.fromhex(
            "4f54502d45312e3539000000000200500000000102030405060708090a0b0c0d0e0f0000000800000000000000000041"
            "207265636569766572000000000000000000000000000000000000000000000003000d00000000000100050000000000"
        ),
        {"output": "otp names", "sender": "A receiver", "sequence": 8},
    ),
    "otp asks for names": Packet(
        "otp",
        bytes.fromhex(
            "4f54502d45312e3539000000000200500000000102030405060708090a0b0c0d0e0f0000000900000000000000000041"
            "207265636569766572000000000000000000000000000000000000000000000002000d00000000000100050000000000"
        ),
        {"output": "otp names", "sender": "A receiver", "sequence": 9},
    ),
    "rttrpm": Packet(
        "rttrpm",
        bytes.fromhex("""
        415443340002ee6b280000007200000000020100280653706f7420310102001d0000c0107df3b645a1cb40170000000000004004
        00000000000001003816466f6c6c6f7773706f742073746167652072696768740102001d00000000000000000000bf50624dd2f1
        a9fc40934a0000000000
        """),
        {
            "output": "rttrpm",
            "context": 0,
            "latencies": {"Spot 1": 0, "Followspot stage right": 0},
            "sequence": 4_000_000_000,
            "places": {"Spot 1": (-4.123, 5.75, 2.5), "Followspot stage right": (0.0, -0.001, 1234.5)},
        },
    ),
    "rttrpm with context and latency": Packet(
        "rttrpm",
        bytes.fromhex("""
        415443340002ee6b2800000072fedcba98020100280653706f7420310102001d000cc0107df3b645a1cb40170000000000004004
        00000000000001003816466f6c6c6f7773706f742073746167652072696768740102001dffff0000000000000000bf50624dd2f1
        a9fc40934a0000000000
        """),
        {
            "output": "rttrpm",
            "context": 4275878552,
            "latencies": {"Spot 1": 12, "Followspot stage right": 65535},
            "sequence": 4000000000,
            "places": {"Spot 1": (-4.123, 5.75, 2.5), "Followspot stage right": (0.0, -0.001, 1234.5)},
        },
    ),
    "osc marker 1": Packet(
        "osc",
        bytes.fromhex("2f73746174696f6e2d636865636b2f31000000002c66666600000000c083ef9e40b8000040200000"),
        {"output": "osc", "places": {1: (-4.123, 5.75, 2.5)}},
    ),
    "osc marker 42": Packet(
        "osc",
        bytes.fromhex("2f73746174696f6e2d636865636b2f34320000002c6666660000000000000000ba83126f449a5000"),
        {"output": "osc", "places": {42: (0.0, -0.001, 1234.5)}},
    ),
    "osc marker 365": Packet(
        "osc",
        bytes.fromhex("2f73746174696f6e2d636865636b2f33363500002c66666600000000c4fa000042c7c0003e000000"),
        {"output": "osc", "places": {365: (-2000.0, 99.875, 0.125)}},
    ),
    "osc marker 4095": Packet(
        "osc",
        bytes.fromhex("2f73746174696f6e2d636865636b2f34303935002c6666660000000040bff7cf3e800000bf000000"),
        {"output": "osc", "places": {4095: (5.999, 0.25, -0.5)}},
    ),
    "station psn": Packet(
        "psn",
        bytes.fromhex("""
        5567e48000000c00482cc50200000000020030010100d0800100648000000c005aeefbbebd5355406210704001000c0000000000
        000000400000000002000c00000000000000000000000000030004000000803f04000c0000000000000000000000000005000c00
        00000000000000000000000006000800d525c502000000000200648000000c00cff7bf400000803e0000003e01000c0000000000
        000000000000000002000c00000000000000000000000000030004000000803f04000c0000000000000000000000000005000c00
        00000000000000000000000006000800ed25c50200000000
        """),
        {
            "output": "psn",
            "sent": 46476360,
            "measured": {1: 46474709, 2: 46474733},
            "sequence": 48,
            "places": {1: (-0.492052853, 3.33323598, 3.75099993), 2: (5.99900007, 0.25, 0.125)},
            "speeds": {1: (0.0, 2.0, 0.0), 2: (0.0, 0.0, 0.0)},
            "valid": {1: 1.0, 2: 1.0},
        },
    ),
    "station otp": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e3539000000000100a70000000102030405060708090a0b0c0d0e0f00000a3d0000000000000000004f70656e46
        6f6c6c6f77206f662074686520636865636b73000000000000000000010064c80000000002b27aba800000000000010027640001
        000000010000000002b2425000000000000000000f000100fff87dec00325f5100393c5700010027640001000000020000000002
        b2426f00000000000000000f000100005b89980003d0900001e848
        """),
        {
            "output": "otp",
            "sender": "OpenFollow of the checks",
            "sent": 45251258,
            "full": True,
            "measured": {1: 45236816, 2: 45236847},
            "points": {(1, 1), (1, 2)},
            "priorities": {1: 100, 2: 100},
            "modules": {(0, 1)},
            "sequence": 2621,
            "systems": {200},
            "places": {1: (-0.492052, 3.301201, 3.750999), 2: (5.999, 0.25, 0.125)},
        },
    ),
    "station rttrpm": Packet(
        "rttrpm",
        bytes.fromhex("""
        41544334000200000a3d000066000000000201002a084d61726b657220310102001d0000bfdf7dcb4dd80000400aaa77a61f1000
        400e020c4000000001002a084d61726b657220320102001d00004017fef9e00000003fd00000000000003fc0000000000000
        """),
        {
            "output": "rttrpm",
            "context": 0,
            "latencies": {"Marker 1": 0, "Marker 2": 0},
            "sequence": 2621,
            "places": {
                "Marker 1": (-0.4920528660004493, 3.3332360246877215, 3.750999927520752),
                "Marker 2": (5.999000072479248, 0.25, 0.125),
            },
        },
    ),
    "station osc": Packet(
        "osc",
        bytes.fromhex("""
        2f73746174696f6e2d636865636b2f31000000002c66666600000000befbee5a405553bd40701062
        """),
        {"output": "osc", "places": {1: (-0.4920528531074524, 3.3332359790802, 3.750999927520752)}},
    ),
    "station psn info": Packet(
        "psn",
        bytes.fromhex("""
        5667508000000c00365253010000000002001401010018004f70656e466f6c6c6f77206f662074686520636865636b7302002080
        01000c80000008004d61726b6572203102000c80000008004d61726b65722032
        """),
        {
            "output": "psn info",
            "sent": 22237750,
            "sender": "OpenFollow of the checks",
            "sequence": 20,
            "names": {1: "Marker 1", 2: "Marker 2"},
        },
    ),
    "station otp modules": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e3539000000000200530000000102030405060708090a0b0c0d0e0f000000030000000000000000004f70656e46
        6f6c6c6f77206f662074686520636865636b7300000000000000000001001000000000000100080000000000000001
        """),
        {"output": "otp names", "sender": "OpenFollow of the checks", "modules": {(0, 1)}, "sequence": 3},
    ),
    "station otp names": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e35390000000002009e0000000102030405060708090a0b0c0d0e0f000000030000000000000000004f70656e46
        6f6c6c6f77206f662074686520636865636b7300000000000000000002005b00000000000100538000000000c80001000000014d
        61726b65722031000000000000000000000000000000000000000000000000c80001000000024d61726b65722032000000000000
        000000000000000000000000000000000000
        """),
        {
            "output": "otp names",
            "sender": "OpenFollow of the checks",
            "points": {(1, 1), (1, 2)},
            "sequence": 3,
            "systems": {200},
            "names": {1: "Marker 1", 2: "Marker 2"},
        },
    ),
    "station otp systems": Packet(
        "otp",
        bytes.fromhex("""
        4f54502d45312e3539000000000200510000000102030405060708090a0b0c0d0e0f000000030000000000000000004f70656e46
        6f6c6c6f77206f662074686520636865636b7300000000000000000003000e00000000000100068000000000c8
        """),
        {"output": "otp names", "sender": "OpenFollow of the checks", "sequence": 3, "systems": {200}},
    ),
}
