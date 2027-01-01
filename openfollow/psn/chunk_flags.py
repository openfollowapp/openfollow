# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The sub-chunk bit of the PSN packets ``pypsn`` encodes.

A PSN chunk header is an id and a length whose top bit says whether the chunk
holds further chunks. ``pypsn`` sets that bit on every chunk; a receiver that
follows the spec then reads a name or a position as chunks.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator

import pypsn

_CHUNK_HEADER = struct.Struct("<HH")
_LENGTH_MASK = 0x7FFF

_TRACKER_LIST_IDS = {
    int(pypsn.PsnV2Chunck.PSN_DATA_PACKET): int(pypsn.PsnDataChunk.PSN_DATA_TRACKER_LIST),
    int(pypsn.PsnV2Chunck.PSN_INFO_PACKET): int(pypsn.PsnInfoChunk.PSN_INFO_TRACKER_LIST),
}


def _chunks(packet: bytearray, start: int, end: int) -> Iterator[tuple[int, int, int]]:
    """Id, body start and body end of each chunk in ``packet[start:end]``."""
    while start < end:
        chunk_id, field = _CHUNK_HEADER.unpack_from(packet, start)
        body = start + _CHUNK_HEADER.size
        start = body + (field & _LENGTH_MASK)
        yield chunk_id, body, start


def clear_data_chunk_bits(packet: bytes) -> bytes:
    """*packet* with the sub-chunk bit only on the packet, the tracker list and each tracker.

    *packet* is one data or info packet as ``pypsn`` encodes it. Its length does
    not change, and a packet that is already correct comes back equal.
    """
    out = bytearray(packet)
    ((packet_id, root, root_end),) = _chunks(out, 0, len(out))
    for chunk_id, body, end in _chunks(out, root, root_end):
        if chunk_id != _TRACKER_LIST_IDS[packet_id]:
            out[body - 1] &= 0x7F
            continue
        for _tracker_id, tracker, tracker_end in _chunks(out, body, end):
            for _field_id, field, _field_end in _chunks(out, tracker, tracker_end):
                out[field - 1] &= 0x7F
    return bytes(out)
