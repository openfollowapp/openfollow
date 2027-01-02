# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the multicast catalog sync service.

Loops over the network are exercised hermetically by feeding bytes
through ``_parse_beacon`` / ``_build_beacon`` directly. Full socket
plumbing has its own integration coverage via the live LAN test.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import socket as _socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import openfollow.marker_catalog.sync as marker_sync
from openfollow.marker_catalog.catalog import MarkerCatalog, MarkerEntry
from openfollow.marker_catalog.sync import (
    _MAX_HEARTBEAT_CHUNKS,
    _MAX_TX_PACKET,
    CATALOG_MCAST_GROUP,
    CATALOG_PORT,
    DELTA_DEBOUNCE,
    HEARTBEAT_INTERVAL,
    MarkerCatalogSync,
    PeerSelection,
    _build_beacon,
    _chunk_entries,
    _coerce_id_list,
    _entry_from_dict,
    _parse_beacon,
)

pytestmark = pytest.mark.unit


def _make_sync(catalog: MarkerCatalog | None = None, **kwargs):
    return MarkerCatalogSync(
        catalog if catalog is not None else MarkerCatalog(),
        station_id="station-A",
        station_name_provider=kwargs.get("station_name_provider", lambda: "OpenFollow X"),
        selection_provider=kwargs.get("selection_provider", lambda: ([], [])),
        on_change=kwargs.get("on_change"),
    )


class TestConstants:
    def test_port_is_50506(self) -> None:
        assert CATALOG_PORT == 50506

    def test_group_matches_discovery(self) -> None:
        # Same multicast group as web.discovery; we pick a different port
        # to keep the protocols cleanly separable.
        assert CATALOG_MCAST_GROUP == "239.255.50.50"

    def test_heartbeat_interval_is_five_seconds(self) -> None:
        assert HEARTBEAT_INTERVAL == 5.0

    def test_delta_debounce_is_three_hundred_ms(self) -> None:
        assert DELTA_DEBOUNCE == 0.3


class TestTwoStationsWithOneIdentity:
    """A copied SD card or config.toml gives two stations the same ``station_id``."""

    @staticmethod
    def _beacon_of(sync: MarkerCatalogSync, name: str) -> bytes:
        sent: list[bytes] = []
        sync._send_packet(
            SimpleNamespace(sendto=lambda data, _addr: sent.append(data)),
            kind="heartbeat",
            entries=[MarkerEntry(id=1, name=name, color="#ff0000", updated_at=1.0, version=3)],
        )
        return sent[0]

    def test_they_exchange_names_and_say_so_once(self, caplog) -> None:
        here, twin = _make_sync(), _make_sync()
        for _ in range(2):
            here._handle_packet(self._beacon_of(twin, "Hamlet"), "192.0.2.9")
        assert here._catalog.get(1).name == "Hamlet"
        assert len(here.get_peer_selections()) == 1
        assert here.get_peer_selections()[0].station_id != here._station_id
        assert caplog.text.count("192.0.2.9 has the same identity") == 1

    def test_a_station_ignores_its_own_beacon(self) -> None:
        here = _make_sync()
        here._handle_packet(self._beacon_of(here, "Hamlet"), "192.0.2.9")
        assert here._catalog.get(1) is None
        assert here.get_peer_selections() == []


class TestBeaconWireFormat:
    def test_roundtrip(self) -> None:
        entries = [
            MarkerEntry(id=1, name="Spot", color="#ff0000", updated_at=1.0),
            MarkerEntry(id=2, name="Lead", color="#00ff00", updated_at=2.0, tombstone=True),
        ]
        data = _build_beacon(
            kind="heartbeat",
            station_id="abc",
            station_name="OpenFollow bright-fox",
            controlled_ids=[1],
            viewer_ids=[1, 2],
            entries=entries,
        )
        parsed = _parse_beacon(data)
        assert parsed is not None
        assert parsed["type"] == "openfollow-markers"
        assert parsed["station_id"] == "abc"
        assert parsed["station_name"] == "OpenFollow bright-fox"
        assert parsed["controlled_ids"] == [1]
        assert parsed["viewer_ids"] == [1, 2]
        raw_entries = parsed["entries"]
        assert isinstance(raw_entries, list)
        e1 = _entry_from_dict(raw_entries[0])
        e2 = _entry_from_dict(raw_entries[1])
        assert e1 is not None
        assert e2 is not None
        assert e1.id == 1 and not e1.tombstone
        assert e2.id == 2 and e2.tombstone

    def test_rejects_non_json(self) -> None:
        assert _parse_beacon(b"\xff\xfe not json") is None

    def test_rejects_non_dict_top_level(self) -> None:
        assert _parse_beacon(json.dumps([1, 2]).encode("utf-8")) is None

    def test_rejects_unknown_type(self) -> None:
        payload = {"type": "openfollow", "station_id": "x"}
        assert _parse_beacon(json.dumps(payload).encode("utf-8")) is None

    def test_rejects_oversized_packet(self) -> None:
        data = b"x" * (60 * 1024 + 1)
        assert _parse_beacon(data) is None


class TestIdCoercion:
    def test_drops_bools_and_negatives_and_zero(self) -> None:
        assert _coerce_id_list([1, 2, 0, -3, True, False, "x"]) == [1, 2]

    def test_non_list_returns_empty(self) -> None:
        assert _coerce_id_list("not a list") == []


class TestRequestDelta:
    def test_queues_ids(self) -> None:
        sync = _make_sync()
        sync.request_delta([3, 7])
        assert sync._pending_delta_ids == {3, 7}
        assert sync._delta_due_at is not None

    def test_drops_invalid_ids(self) -> None:
        sync = _make_sync()
        sync.request_delta([0, -1, 5])
        assert sync._pending_delta_ids == {5}

    def test_empty_list_is_noop(self) -> None:
        sync = _make_sync()
        sync.request_delta([])
        assert sync._pending_delta_ids == set()
        assert sync._delta_due_at is None

    def test_consume_pending_drains(self) -> None:
        sync = _make_sync()
        sync.request_delta([3, 7])
        drained = sync._consume_pending_ids()
        assert drained == {3, 7}
        # Subsequent consume sees an empty set.
        assert sync._consume_pending_ids() == set()


class TestAStationThatJoins:
    """A station brings its own catalog along; the running show's markers stay as they are."""

    _OWN = ("Anna", "#ff0000")

    def _running(self, *, controlled=(2,), up_s: float = 600.0):
        cat = MarkerCatalog()
        for marker_id in (1, 2, 3):
            cat.upsert(marker_id, *self._OWN, origin="station-A")
        changes: list[list[int]] = []
        sync = _make_sync(cat, on_change=changes.append, selection_provider=lambda: (list(controlled), [1, 2, 3]))
        sync._listening_since = time.monotonic() - up_s
        return sync, cat, changes

    @staticmethod
    def _beacon(
        *entries: MarkerEntry,
        sender: str = "station-B",
        kind: str = "heartbeat",
        controlled=(),
        instance: str = "",
        listening_s: int = 0,
    ) -> bytes:
        return _build_beacon(
            kind=kind,
            station_id=sender,
            station_name="Rental",
            controlled_ids=list(controlled),
            viewer_ids=[],
            entries=list(entries),
            instance=instance,
            listening_s=listening_s,
        )

    @staticmethod
    def _entry(marker_id: int, version: int, *, name: str = "Old", tombstone: bool = False) -> MarkerEntry:
        return MarkerEntry(
            id=marker_id,
            name=name,
            color="#00ff00",
            updated_at=5.0,
            tombstone=tombstone,
            version=version,
            origin="station-B",
        )

    @pytest.mark.parametrize("tombstone", [True, False], ids=["deleted there", "named there"])
    def test_a_marker_controlled_here_stays_and_wins_on_every_station(self, tombstone: bool) -> None:
        sync, cat, changes = self._running()
        theirs = self._entry(2, 90, tombstone=tombstone)

        sync._handle_packet(self._beacon(theirs))

        kept = cat.get(2)
        assert kept is not None
        assert (kept.name, kept.color) == self._OWN
        assert changes == [[2]], "the new version is saved"
        assert sync._consume_pending_ids() == {2}
        joined = MarkerCatalog()
        joined.merge_entry(self._entry(2, 1))
        joined.merge_entry(theirs)
        assert joined.merge_entry(kept), "the joining station takes it over"

    def test_every_other_marker_follows_the_higher_version_as_ever(self) -> None:
        sync, cat, changes = self._running()
        sync._handle_packet(self._beacon(self._entry(1, 90), self._entry(3, 91, tombstone=True)))
        assert cat.get(1).name == "Old"
        assert cat.get(3) is None
        assert changes == [[1, 3]]

    def test_an_edit_made_in_contact_still_arrives_by_delta(self) -> None:
        sync, cat, _changes = self._running()
        sync._handle_packet(self._beacon(self._entry(2, 90, name="Berta"), kind="delta"))
        assert cat.get(2).name == "Berta"

    def test_an_edit_made_in_contact_arrives_by_heartbeat_when_its_delta_was_lost(self) -> None:
        sync, cat, _changes = self._running()
        sync._handle_packet(self._beacon(self._entry(2, 1)))
        sync._handle_packet(self._beacon(self._entry(2, 90, tombstone=True)))
        assert cat.get(2) is None

    def test_a_station_silent_for_a_while_has_not_joined_anew(self, monkeypatch) -> None:
        sync, cat, _changes = self._running()
        sync._handle_packet(self._beacon(self._entry(2, 1)))
        now = time.monotonic()
        monkeypatch.setattr("openfollow.marker_catalog.sync.time.monotonic", lambda: now + 600.0)
        sync._handle_packet(self._beacon(self._entry(2, 90, name="Berta")))
        assert cat.get(2).name == "Berta"

    @pytest.mark.parametrize(
        ("up_s", "sender_s", "name"),
        [(5.0, 0, "Berta"), (600.0, 571, "Berta"), (600.0, 569, "Anna"), (40.0, 3600, "Berta"), (40.0, 0, "Anna")],
        ids=["both new", "about as long", "longer here", "restarted here", "a station that does not say"],
    )
    def test_the_station_that_has_listened_longer_keeps_its_marker(self, up_s: float, sender_s: int, name: str) -> None:
        """However late the first packet arrives, a restarted station takes over a rename it missed."""
        sync, cat, _changes = self._running(up_s=up_s)
        sync._handle_packet(self._beacon(self._entry(2, 90, name="Berta"), listening_s=sender_s))
        assert cat.get(2).name == name

    @pytest.mark.parametrize("said", [None, True, "600", -1, 10**10, float("nan"), float("inf")])
    def test_a_sender_that_says_no_usable_time_counts_as_the_one_joining(self, said: object) -> None:
        sync, cat, _changes = self._running()
        decoded = json.loads(self._beacon(self._entry(2, 90, name="Berta")))
        sync._handle_packet(json.dumps({**decoded, "listening_s": said}).encode())
        assert cat.get(2).name == "Anna"

    def test_a_linked_rack_that_ran_alone_does_not_undo_the_show(self) -> None:
        """Both control marker 2 and both have run for long; the show for longer, and edited it more often."""
        show, cat_show, _ = self._running(up_s=7200.0)
        for name in ("Ben", "Cleo"):
            cat_show.upsert(2, name, "#ff0000", origin="station-A")
        rack, cat_rack, _ = self._running(up_s=600.0)
        rack._station_id = "station-B"
        cat_rack.upsert(2, "Old", "#00ff00", origin="station-B")
        for _round in range(3):
            from_show, from_rack = cat_show.get(2), cat_rack.get(2)
            rack._handle_packet(self._beacon(from_show, sender="station-A", controlled=[2], listening_s=7200))
            show._handle_packet(self._beacon(from_rack, sender="station-B", controlled=[2], listening_s=600))
        assert cat_show.get(2).name == cat_rack.get(2).name == "Cleo"

    def test_a_station_back_from_a_restart_has_joined_anew(self) -> None:
        sync, cat, _changes = self._running()
        sync._handle_packet(self._beacon(self._entry(2, 1), instance="a1", listening_s=500))
        sync._handle_packet(self._beacon(self._entry(2, 90, tombstone=True), instance="b2", listening_s=3))
        assert cat.get(2).name == "Anna"

    def test_a_marker_another_station_controls_stays_here_too(self) -> None:
        """Dropping it here would take it out of this station's view, which its return would not restore."""
        sync, cat, changes = self._running(controlled=())
        sync._handle_packet(self._beacon(sender="station-C", controlled=[2]))
        sync._handle_packet(self._beacon(self._entry(2, 90, tombstone=True)))
        assert cat.get(2).name == "Anna"
        assert changes == []
        assert sync._consume_pending_ids() == set(), "its controller answers"
        sync._handle_packet(self._beacon(self._entry(2, 90, tombstone=True)))
        assert cat.get(2).name == "Anna", "heard again, it is still what the station came with"

    def test_a_marker_its_controller_left_follows_the_version_again(self, monkeypatch) -> None:
        sync, cat, _changes = self._running(controlled=())
        sync._handle_packet(self._beacon(sender="station-C", controlled=[2]))
        now = time.monotonic()
        monkeypatch.setattr("openfollow.marker_catalog.sync.time.monotonic", lambda: now + marker_sync.PEER_TIMEOUT + 1)
        sync._handle_packet(self._beacon(self._entry(2, 90, name="Berta")))
        assert cat.get(2).name == "Berta"

    def test_a_viewing_station_follows_two_that_control_the_marker(self) -> None:
        """Refusing each for the other's sake would leave this station with its old entry for good."""
        sync, cat, _changes = self._running(controlled=())
        sync._handle_packet(self._beacon(sender="station-C", controlled=[2]))
        sync._handle_packet(self._beacon(self._entry(2, 90, name="Berta"), controlled=[2]))
        assert cat.get(2).name == "Berta"

    def test_an_edit_made_here_after_keeping_an_entry_wins_over_it(self) -> None:
        sync, cat, _changes = self._running(controlled=())
        sync._handle_packet(self._beacon(sender="station-C", controlled=[2]))
        theirs = self._entry(2, 90, name="Berta")
        sync._handle_packet(self._beacon(theirs))
        cat.upsert(2, "Cleo", "#ff0000", origin="station-A")
        joined = MarkerCatalog()
        joined.merge_entry(theirs)
        assert joined.merge_entry(cat.get(2))

    def test_a_version_nothing_can_follow_is_merged(self) -> None:
        sync, cat, _changes = self._running()
        sync._handle_packet(self._beacon(self._entry(2, 2**63 - 1, name="Berta")))
        assert cat.get(2).name == "Berta"

    def test_the_joining_stations_own_claim_protects_nothing(self) -> None:
        sync, cat, _changes = self._running(controlled=())
        sync._handle_packet(self._beacon(self._entry(2, 90, name="Berta"), controlled=[2]))
        assert cat.get(2).name == "Berta"

    def test_a_placeholder_takes_the_name_a_joining_station_brings(self) -> None:
        sync, cat, _changes = self._running(controlled=(7,))
        cat.seed(7, "Marker 7", "#ff0000")
        sync._handle_packet(self._beacon(self._entry(7, 4, name="Berta")))
        assert cat.get(7).name == "Berta"

    def test_a_placeholder_under_control_is_not_deleted(self) -> None:
        sync, cat, _changes = self._running(controlled=(7,))
        cat.seed(7, "Marker 7", "#ff0000")
        sync._handle_packet(self._beacon(self._entry(7, 4, tombstone=True)))
        assert cat.get(7).name == "Marker 7"

    def test_an_entry_that_says_the_same_is_merged_without_an_answer(self) -> None:
        sync, cat, _changes = self._running()
        same = MarkerEntry(id=2, name="Anna", color="#ff0000", updated_at=5.0, version=90, origin="station-B")
        sync._handle_packet(self._beacon(same))
        assert cat.get(2).version == 90
        assert sync._consume_pending_ids() == set()

    def test_two_controlling_stations_end_with_one_name(self) -> None:
        """A healed network: each keeps its own entry at first, then the later stamp wins on both."""
        a, cat_a, _ = self._running()
        b, cat_b, _ = self._running()
        b._station_id = "station-B"
        cat_b.upsert(2, "Berta", "#00ff00", origin="station-B")
        for _round in range(3):
            from_a, from_b = cat_a.get(2), cat_b.get(2)
            b._handle_packet(self._beacon(from_a, sender="station-A", controlled=[2]))
            a._handle_packet(self._beacon(from_b, sender="station-B", controlled=[2]))
        assert cat_a.get(2) == cat_b.get(2)

    def test_what_was_first_heard_is_bounded(self, monkeypatch) -> None:
        monkeypatch.setattr("openfollow.marker_catalog.sync._MAX_FIRST_HEARD", 2)
        sync, _cat, _changes = self._running()
        sync._handle_packet(self._beacon(*(self._entry(i, 1) for i in range(10, 20))))
        assert len(sync._first_heard) == 2


class TestPacketHandling:
    def test_self_packets_are_ignored(self) -> None:
        cat = MarkerCatalog()
        sync = _make_sync(cat)
        data = _build_beacon(
            kind="heartbeat",
            station_id="station-A",  # same as sync's station_id
            station_name="X",
            controlled_ids=[],
            viewer_ids=[],
            entries=[MarkerEntry(id=1, name="Spot", color="#ff0000", updated_at=1.0)],
        )
        sync._handle_packet(data)
        # Catalog stayed empty; peer list stayed empty.
        assert len(cat) == 0
        assert sync.get_peer_selections() == []

    def test_remote_packet_merges_and_records_peer(self) -> None:
        cat = MarkerCatalog()
        changes: list[list[int]] = []
        sync = _make_sync(cat, on_change=changes.append)
        data = _build_beacon(
            kind="heartbeat",
            station_id="station-B",
            station_name="OpenFollow bright-fox",
            controlled_ids=[1],
            viewer_ids=[1, 2],
            entries=[
                MarkerEntry(id=1, name="Spot", color="#ff0000", updated_at=10.0),
            ],
        )
        sync._handle_packet(data)
        assert cat.get(1) is not None
        assert cat.get(1).name == "Spot"
        peers = sync.get_peer_selections()
        assert len(peers) == 1
        assert peers[0].station_id == "station-B"
        assert peers[0].station_name == "OpenFollow bright-fox"
        assert peers[0].controlled_ids == [1]
        assert peers[0].viewer_ids == [1, 2]
        assert changes == [[1]]

    def test_no_change_callback_when_merge_returns_false(self) -> None:
        cat = MarkerCatalog()
        cat.upsert(1, "Newer", "#00ff00", updated_at=100.0)
        changes: list[list[int]] = []
        sync = _make_sync(cat, on_change=changes.append)
        data = _build_beacon(
            kind="heartbeat",
            station_id="station-B",
            station_name="Y",
            controlled_ids=[],
            viewer_ids=[],
            entries=[
                MarkerEntry(id=1, name="Older", color="#ff0000", updated_at=1.0),
            ],
        )
        sync._handle_packet(data)
        # Peer entry was still recorded for UI, but on_change wasn't invoked.
        assert sync.get_peer_selections()[0].station_id == "station-B"
        assert changes == []

    def test_malformed_packet_silently_ignored(self) -> None:
        sync = _make_sync()
        sync._handle_packet(b"junk")  # must not raise


class TestPeerTableHardening:
    """#542 – bound the untrusted-keyed peer-selection table + sanitize text."""

    @staticmethod
    def _beacon(station_id: str, station_name: str = "X", entries=None) -> bytes:
        return _build_beacon(
            kind="heartbeat",
            station_id=station_id,
            station_name=station_name,
            controlled_ids=[],
            viewer_ids=[],
            entries=entries or [],
        )

    def test_station_id_length_is_capped(self) -> None:
        sync = _make_sync()
        sync._handle_packet(self._beacon("z" * 300))
        peers = sync.get_peer_selections()
        assert len(peers) == 1
        assert peers[0].station_id == "z" * marker_sync._STATION_ID_MAX_LEN

    def test_station_id_control_chars_stripped(self) -> None:
        sync = _make_sync()
        sync._handle_packet(self._beacon("ok\x07id\x1b"))
        assert sync.get_peer_selections()[0].station_id == "okid"

    def test_station_id_all_control_chars_is_rejected(self) -> None:
        cat = MarkerCatalog()
        sync = _make_sync(cat)
        entry = MarkerEntry(id=1, name="Spot", color="#ff0000", updated_at=1.0)
        sync._handle_packet(self._beacon("\x00\x07\x1b", entries=[entry]))
        # Empty after sanitizing → no peer recorded and no catalog merge.
        assert sync.get_peer_selections() == []
        assert len(cat) == 0

    def test_station_name_sanitized_and_capped(self) -> None:
        sync = _make_sync()
        sync._handle_packet(self._beacon("station-B", station_name="bad\x1bname" + "y" * 300))
        name = sync.get_peer_selections()[0].station_name
        assert "\x1b" not in name
        assert name.startswith("badname")
        assert len(name) == marker_sync._STATION_NAME_MAX_LEN

    def test_non_string_station_name_becomes_empty(self) -> None:
        sync = _make_sync()
        raw = json.dumps(
            {
                "type": "openfollow-markers",
                "kind": "heartbeat",
                "station_id": "station-B",
                "station_name": 123,  # non-string from a crafted peer
                "controlled_ids": [],
                "viewer_ids": [],
                "entries": [],
            }
        ).encode("utf-8")
        sync._handle_packet(raw)
        assert sync.get_peer_selections()[0].station_name == ""

    def test_peer_table_is_capped_under_flood(self) -> None:
        sync = _make_sync()
        for i in range(marker_sync.MAX_PEER_SELECTIONS):
            sync._handle_packet(self._beacon(f"s-{i}"))
        assert len(sync.get_peer_selections()) == marker_sync.MAX_PEER_SELECTIONS
        # Further distinct stations are refused; repeated refusals also exercise
        # the throttled cap-log path.
        for i in range(3):
            sync._handle_packet(self._beacon(f"flood-{i}"))
        peers = sync.get_peer_selections()
        assert len(peers) == marker_sync.MAX_PEER_SELECTIONS
        assert all(not p.station_id.startswith("flood-") for p in peers)

    def test_cap_prunes_stale_before_refusing(self) -> None:
        sync = _make_sync()
        old = time.monotonic() - (marker_sync.PEER_TIMEOUT + 100)
        with sync._peer_lock:
            for i in range(marker_sync.MAX_PEER_SELECTIONS):
                sync._peer_selections[f"stale-{i}"] = PeerSelection(
                    station_id=f"stale-{i}", station_name="", last_seen=old
                )
        sync._handle_packet(self._beacon("fresh"))
        assert [p.station_id for p in sync.get_peer_selections()] == ["fresh"]

    def test_entries_still_merge_when_peer_refused(self) -> None:
        cat = MarkerCatalog()
        sync = _make_sync(cat)
        for i in range(marker_sync.MAX_PEER_SELECTIONS):
            sync._handle_packet(self._beacon(f"s-{i}"))
        # Table full of live peers: the new station is refused for UI display,
        # but its catalog entries still merge (the two concerns are decoupled).
        entry = MarkerEntry(id=7, name="Spot7", color="#abcdef", updated_at=5.0)
        sync._handle_packet(self._beacon("overflow", entries=[entry]))
        assert cat.get(7) is not None
        assert all(p.station_id != "overflow" for p in sync.get_peer_selections())

    def test_first_cap_warning_fires_at_low_monotonic(self, monkeypatch, caplog) -> None:
        # #606 review: _peer_cap_log_ts starts at -inf so the first cap warning
        # fires even when time.monotonic() starts below _PEER_CAP_LOG_INTERVAL at
        # boot (a 0.0 init would suppress it for ~30s during a startup flood).
        import logging

        sync = _make_sync()
        monkeypatch.setattr(marker_sync.time, "monotonic", lambda: 5.0)
        with caplog.at_level(logging.WARNING, logger="openfollow.marker_catalog.sync"):
            sync._note_peer_cap()
        assert any("peer-selection table full" in r.message for r in caplog.records)


class TestEntryFromDict:
    def test_tombstone_must_be_real_bool(self) -> None:
        """``bool("false")`` is ``True`` in Python, so accepting any
        truthy value would let a malformed/hostile peer smuggle in a
        delete via ``tombstone: "false"``. Defense: require an actual
        JSON boolean and default to False otherwise."""
        entry = _entry_from_dict(
            {
                "id": 5,
                "name": "X",
                "color": "#ff0000",
                "updated_at": 1.0,
                "tombstone": "false",  # non-bool – must not be coerced to True
            }
        )
        assert entry is not None
        assert entry.tombstone is False

    def test_tombstone_int_one_is_not_treated_as_true(self) -> None:
        entry = _entry_from_dict(
            {
                "id": 5,
                "name": "X",
                "color": "#ff0000",
                "updated_at": 1.0,
                "tombstone": 1,
            }
        )
        assert entry is not None
        assert entry.tombstone is False

    def test_real_bool_true_is_accepted(self) -> None:
        entry = _entry_from_dict(
            {
                "id": 5,
                "name": "X",
                "color": "#ff0000",
                "updated_at": 1.0,
                "tombstone": True,
            }
        )
        assert entry is not None
        assert entry.tombstone is True

    def test_non_dict_returns_none(self) -> None:
        assert _entry_from_dict("not a dict") is None  # type: ignore[arg-type]

    def test_value_error_returns_none(self) -> None:
        # id="abc" raises ValueError inside int() – _entry_from_dict
        # catches it and returns None.
        assert _entry_from_dict({"id": "abc"}) is None

    def test_bool_id_rejected(self) -> None:
        """``bool`` is an ``int`` subclass – ``int(True)`` is ``1``. A
        malformed or hostile peer beacon carrying ``"id": true`` would
        otherwise deserialise as ``id=1`` and overwrite the real
        marker 1 entry on LWW merge. Same trap class as
        ``load_catalog``'s id coercion guards."""
        assert (
            _entry_from_dict(
                {
                    "id": True,
                    "name": "x",
                    "color": "#ff0000",
                    "updated_at": 1.0,
                }
            )
            is None
        )
        assert (
            _entry_from_dict(
                {
                    "id": False,
                    "name": "x",
                    "color": "#ff0000",
                    "updated_at": 1.0,
                }
            )
            is None
        )

    def test_non_string_name_normalised_to_empty(self) -> None:
        """``_entry_from_dict`` hands the raw ``name`` through to
        ``MarkerEntry.__post_init__`` rather than ``str()``-coercing
        at the loader boundary, so a malformed peer payload with
        ``name: 123`` lands as ``""`` instead of the surprising
        ``"123"``."""
        entry = _entry_from_dict(
            {
                "id": 5,
                "name": 123,
                "color": "#ff0000",
                "updated_at": 1.0,
            }
        )
        assert entry is not None
        assert entry.name == ""


class TestSendPacket:
    def _sync(self, **kwargs):
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=kwargs.get("station_name_provider", lambda: "OpenFollow X"),
            selection_provider=kwargs.get("selection_provider", lambda: ([1, 2], [3])),
        )

    def test_normal_path_calls_sendto(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[])
        assert sock.sendto.call_count == 1
        data, addr = sock.sendto.call_args[0]
        assert addr == (CATALOG_MCAST_GROUP, CATALOG_PORT)
        decoded = _parse_beacon(data)
        assert decoded is not None
        assert decoded["station_id"] == "station-A"

    @pytest.mark.parametrize(
        ("listening_since", "said"), [(70.5, 29), (float("inf"), 0), (-1e12, 10**9)], ids=["running", "not yet", "cap"]
    )
    def test_it_says_how_long_the_station_has_listened(self, monkeypatch, listening_since: float, said: int) -> None:
        sync = self._sync()
        monkeypatch.setattr("openfollow.marker_catalog.sync.time.monotonic", lambda: 100.0)
        sync._listening_since = listening_since
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[])
        assert _parse_beacon(sock.sendto.call_args[0][0])["listening_s"] == said

    def test_station_name_provider_raises_falls_back_to_empty(self) -> None:
        def bad_provider() -> str:
            raise RuntimeError("provider boom")

        sync = self._sync(station_name_provider=bad_provider)
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[])
        data, _ = sock.sendto.call_args[0]
        decoded = _parse_beacon(data)
        assert decoded is not None
        assert decoded["station_name"] == ""

    def test_station_name_provider_returning_non_string_falls_back_to_empty(self) -> None:
        """A provider that returns a bad value rather than raising must degrade
        the same way: the send loop only recovers from OSError, so a TypeError
        here would kill the sender thread and stop the catalog syncing."""
        sync = self._sync(station_name_provider=lambda: None)
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(3))
        data, _ = sock.sendto.call_args[0]
        decoded = _parse_beacon(data)
        assert decoded is not None
        assert decoded["station_name"] == ""
        assert _sent_ids(sock) == {1, 2, 3}

    def test_selection_provider_raises_falls_back_to_empty(self) -> None:
        def bad_provider():
            raise RuntimeError("provider boom")

        sync = self._sync(selection_provider=bad_provider)
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[])
        data, _ = sock.sendto.call_args[0]
        decoded = _parse_beacon(data)
        assert decoded is not None
        assert decoded["controlled_ids"] == []
        assert decoded["viewer_ids"] == []

    def test_irreducible_envelope_drops_beacon(self) -> None:
        """Pathological case: the envelope busts the cap even with the whole
        selection and station name cut away (only a station_id past the cap
        gets here). Drop the beacon rather than wire-poison peers with a
        truncated invalid packet."""
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="x" * 70000,
            station_name_provider=lambda: "OpenFollow X",
            selection_provider=lambda: ([1, 2], [3]),
        )
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[])
        assert sock.sendto.call_count == 0


def _catalog_entries(n: int, *, name: str = "Follow") -> list[MarkerEntry]:
    """A realistic catalog: 32-hex origin (a station UUID) on every entry."""
    return [
        MarkerEntry(
            id=i,
            name=f"{name} {i}",
            color="#ff0000",
            updated_at=1755900000.123456,
            tombstone=False,
            version=i,
            origin="c" * 32,
        )
        for i in range(1, n + 1)
    ]


def _sent_ids(sock: MagicMock) -> set[int]:
    ids: set[int] = set()
    for call in sock.sendto.call_args_list:
        decoded = _parse_beacon(call[0][0])
        assert decoded is not None
        raw_entries = decoded["entries"]
        assert isinstance(raw_entries, list)
        for raw in raw_entries:
            entry = _entry_from_dict(raw)
            assert entry is not None
            ids.add(entry.id)
    return ids


class TestChunkEntries:
    """Packing contract for the pure chunker."""

    def test_no_entries_yields_no_chunks(self) -> None:
        assert _chunk_entries([], 1000) == ([], [])

    def test_everything_fitting_stays_one_chunk(self) -> None:
        entries = _catalog_entries(3)
        chunks, skipped = _chunk_entries(entries, 10_000)
        assert skipped == []
        assert [e.id for e in chunks[0]] == [1, 2, 3]
        assert len(chunks) == 1

    def test_splits_at_the_budget_boundary(self) -> None:
        """Two entries that exactly fill the budget share a chunk; one byte
        less of budget splits them."""
        entries = _catalog_entries(2)
        exact = sum(len(json.dumps(marker_sync._entry_to_dict(e)).encode()) for e in entries) + 2
        chunks, _ = _chunk_entries(entries, exact)
        assert len(chunks) == 1
        chunks, _ = _chunk_entries(entries, exact - 1)
        assert [[e.id for e in c] for c in chunks] == [[1], [2]]

    def test_preserves_every_entry_in_order(self) -> None:
        entries = _catalog_entries(40)
        chunks, skipped = _chunk_entries(entries, 1200)
        assert skipped == []
        assert len(chunks) > 1
        assert [e.id for c in chunks for e in c] == list(range(1, 41))

    def test_entry_too_large_for_any_chunk_is_reported_not_dropped_silently(self) -> None:
        """A budget below one entry's own size can't be satisfied by splitting;
        the id is reported so the caller can log it, and its neighbours still pack."""
        entries = _catalog_entries(3)
        one = len(json.dumps(marker_sync._entry_to_dict(entries[1])).encode())
        chunks, skipped = _chunk_entries(entries, one)
        # Every entry here is the same size, so all three are individually
        # sendable at this budget – one per chunk.
        assert skipped == []
        assert len(chunks) == 3
        chunks, skipped = _chunk_entries(entries, one - 1)
        assert chunks == []
        assert skipped == [1, 2, 3]


class TestChunkedBeacons:
    """A catalog larger than one datagram must still reach peers."""

    def _sync(self, **kwargs):
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="c" * 32,
            station_name_provider=kwargs.get("station_name_provider", lambda: "OpenFollow bright-weasel"),
            selection_provider=kwargs.get("selection_provider", lambda: ([1, 2], [3])),
        )

    def test_eight_entries_still_reach_peers(self) -> None:
        """Eight entries overflow a single beacon: they must be chunked across
        datagrams, not replaced by an empty-entries fallback."""
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(8))
        assert sock.sendto.call_count > 1
        assert _sent_ids(sock) == set(range(1, 9))

    @pytest.mark.parametrize("count", [8, 20, 40])
    def test_every_datagram_stays_under_the_mtu_cap(self, count: int) -> None:
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(count))
        sizes = [len(call[0][0]) for call in sock.sendto.call_args_list]
        assert sizes and max(sizes) <= _MAX_TX_PACKET
        assert _sent_ids(sock) == set(range(1, count + 1))

    def test_each_datagram_carries_the_station_selection(self) -> None:
        """Selection repeats in every chunk, so a dropped datagram costs
        entries but never the 'controlled by' display."""
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(20))
        for call in sock.sendto.call_args_list:
            decoded = _parse_beacon(call[0][0])
            assert decoded is not None
            assert decoded["station_id"] == "c" * 32
            assert decoded["controlled_ids"] == [1, 2]
            assert decoded["viewer_ids"] == [3]
            assert call[0][1] == (CATALOG_MCAST_GROUP, CATALOG_PORT)

    def test_a_peer_converges_on_the_full_catalog_without_reassembly(self) -> None:
        """Each chunk is a standalone beacon: merging them in any order
        reproduces the sender's catalog, names and colours intact."""
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(40))
        packets = [call[0][0] for call in sock.sendto.call_args_list]

        received = MarkerCatalog()
        peer = MarkerCatalogSync(
            received,
            station_id="peer-B",
            station_name_provider=lambda: "peer",
            selection_provider=lambda: ([], []),
        )
        for data in reversed(packets):
            peer._handle_packet(data)
        assert {e.id: e.name for e in received.live_entries()} == {i: f"Follow {i}" for i in range(1, 41)}
        assert {e.color for e in received.live_entries()} == {"#ff0000"}

    def test_heartbeat_burst_is_capped(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(200))
        assert sock.sendto.call_count == _MAX_HEARTBEAT_CHUNKS

    def test_heartbeat_window_rotates_until_every_entry_is_sent(self) -> None:
        """Past the burst cap the window advances each heartbeat, so a large
        catalog still converges rather than silently truncating at the cap."""
        sync = self._sync()
        entries = _catalog_entries(200)
        seen: set[int] = set()
        for _ in range(20):
            sock = MagicMock()
            sync._send_packet(sock, kind="heartbeat", entries=entries)
            seen |= _sent_ids(sock)
            if seen == set(range(1, 201)):
                break
        assert seen == set(range(1, 201))

    def test_delta_beacons_are_not_capped(self) -> None:
        """Deltas carry only locally-edited ids, so they send in full rather
        than deferring part of an operator's edit to the next heartbeat."""
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="delta", entries=_catalog_entries(200))
        assert sock.sendto.call_count > _MAX_HEARTBEAT_CHUNKS
        assert _sent_ids(sock) == set(range(1, 201))

    def test_entries_that_cannot_be_serialised_small_enough_are_skipped(self) -> None:
        """MarkerEntry bounds name/origin in code points, but json escapes
        non-ASCII to up to 12 bytes apiece - so a bounded entry can still
        outgrow a datagram. It is skipped; its neighbours still go out."""
        sync = self._sync()
        huge = MarkerEntry(id=7, name="M", color="#ff0000", updated_at=0.0, origin="\N{PERFORMING ARTS}" * 128)
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[*_catalog_entries(3), huge])
        assert _sent_ids(sock) == {1, 2, 3}
        assert all(len(call[0][0]) <= _MAX_TX_PACKET for call in sock.sendto.call_args_list)

    def test_a_huge_station_name_does_not_starve_the_entries(self) -> None:
        """The envelope is trimmed to fit rather than allowed to crowd the
        catalog out of its own beacon."""
        sync = self._sync(station_name_provider=lambda: "x" * 1150)
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(4))
        assert _sent_ids(sock) == {1, 2, 3, 4}
        assert all(len(call[0][0]) <= _MAX_TX_PACKET for call in sock.sendto.call_args_list)

    def test_a_large_selection_does_not_drop_the_beacon(self) -> None:
        """A station viewing every marker on the LAN serialises hundreds of
        ids. The empty-entries envelope must stay under the cap, or the beacon
        is dropped outright and the failure is silent."""
        sync = self._sync(selection_provider=lambda: (list(range(1, 151)), list(range(1, 151))))
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(10))
        assert sock.sendto.call_count > 0
        assert _sent_ids(sock) == set(range(1, 11))
        assert all(len(call[0][0]) <= _MAX_TX_PACKET for call in sock.sendto.call_args_list)

    def test_mid_burst_send_error_propagates_to_the_caller(self) -> None:
        """The send loop owns socket rebuild + back-off; a failure partway
        through a burst must reach it instead of being swallowed."""
        sync = self._sync()
        sock = MagicMock()
        sock.sendto.side_effect = [None, OSError(errno.ENETDOWN, "down")]
        with pytest.raises(OSError):
            sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(40))


class TestEnvelopeFitting:
    """The envelope must never crowd out the entries it wraps."""

    def _fit(self, name: object, controlled: list[int], viewer: list[int]):
        name, controlled, viewer, _values, trimmed = marker_sync._fit_envelope(
            kind="heartbeat",
            station_id="c" * 32,
            station_name=name,
            controlled_ids=controlled,
            viewer_ids=viewer,
        )
        return name, controlled, viewer, trimmed

    def test_a_normal_envelope_is_left_alone(self) -> None:
        name, controlled, viewer, trimmed = self._fit("OpenFollow bright-weasel", [1, 2], [3])
        assert (name, controlled, viewer, trimmed) == ("OpenFollow bright-weasel", [1, 2], [3], False)

    @pytest.mark.parametrize("count", [150, 400])
    def test_a_huge_selection_is_trimmed_to_leave_room_for_entries(self, count: int) -> None:
        name, controlled, viewer, trimmed = self._fit("station", list(range(1, count)), list(range(1, count)))
        assert trimmed
        shell = _build_beacon(
            kind="heartbeat",
            station_id="c" * 32,
            station_name=name,
            controlled_ids=controlled,
            viewer_ids=viewer,
            entries=[],
        )
        assert _MAX_TX_PACKET - len(shell) >= marker_sync._MIN_ENTRY_BUDGET

    def test_both_id_lists_are_trimmed_evenly(self) -> None:
        _, controlled, viewer, _ = self._fit("station", list(range(1, 200)), list(range(1, 200)))
        assert abs(len(controlled) - len(viewer)) <= 1
        assert controlled and viewer

    def test_station_name_is_shortened_once_the_ids_are_gone(self) -> None:
        name, controlled, viewer, trimmed = self._fit("\N{PERFORMING ARTS}" * 128, [], [])
        assert trimmed
        assert len(name) < 128
        assert (controlled, viewer) == ([], [])

    @pytest.mark.parametrize("name", [None, 42, ["OpenFollow"]])
    def test_a_non_string_station_name_is_dropped_rather_than_raising(self, name: object) -> None:
        """The station name is provider-supplied and reaches the fitter
        unvalidated; a non-string must degrade to an empty name instead of
        raising past the send loop, which only recovers from OSError."""
        fitted, controlled, viewer, trimmed = self._fit(name, [1], [2])
        assert (fitted, controlled, viewer, trimmed) == ("", [1], [2], True)

    def test_an_irreducible_envelope_gives_up_rather_than_looping(self) -> None:
        name, controlled, viewer, _values, trimmed = marker_sync._fit_envelope(
            kind="heartbeat",
            station_id="x" * 5000,
            station_name="station",
            controlled_ids=[1],
            viewer_ids=[2],
        )
        assert (name, controlled, viewer) == ("", [], [])
        assert trimmed

    def test_envelope_trim_warning_is_throttled(self, caplog: pytest.LogCaptureFixture) -> None:
        sync = _make_sync()
        with caplog.at_level("WARNING", logger="openfollow.marker_catalog.sync"):
            sync._note_envelope_trim()
            sync._note_envelope_trim()
            sync._envelope_log_ts -= marker_sync._CHUNK_LOG_INTERVAL
            sync._note_envelope_trim()
        assert sum("selection too large" in r.message for r in caplog.records) == 2


class TestHeartbeatCursor:
    """Rotation resumes by marker id, so repacking can't starve an entry."""

    def _sync(self):
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="c" * 32,
            station_name_provider=lambda: "OpenFollow bright-weasel",
            selection_provider=lambda: ([], []),
        )

    def test_order_is_untouched_from_a_fresh_cursor(self) -> None:
        sync = self._sync()
        entries = _catalog_entries(5)
        assert [e.id for e in sync._heartbeat_order(entries)] == [1, 2, 3, 4, 5]

    def test_order_resumes_above_the_cursor(self) -> None:
        sync = self._sync()
        sync._heartbeat_cursor_id = 3
        assert [e.id for e in sync._heartbeat_order(_catalog_entries(5))] == [4, 5, 1, 2, 3]

    def test_a_cursor_past_the_last_id_wraps_to_the_start(self) -> None:
        sync = self._sync()
        sync._heartbeat_cursor_id = 999
        assert [e.id for e in sync._heartbeat_order(_catalog_entries(3))] == [1, 2, 3]

    def test_an_empty_catalog_is_returned_unchanged(self) -> None:
        assert self._sync()._heartbeat_order([]) == []

    def test_cursor_survives_entries_being_removed_between_beats(self) -> None:
        """A chunk-index window would re-derive an arbitrary slice when the
        catalog repacks; an id cursor resumes where it actually left off."""
        sync = self._sync()
        sync._heartbeat_cursor_id = 60
        shrunk = [e for e in _catalog_entries(100) if e.id % 2 == 0]
        assert [e.id for e in sync._heartbeat_order(shrunk)][0] == 62

    def test_cursor_does_not_advance_when_the_burst_fails(self) -> None:
        """Otherwise a link flap mid-burst skips a whole window of entries
        until the cursor wraps all the way round."""
        sync = self._sync()
        sock = MagicMock()
        sock.sendto.side_effect = [None, OSError(errno.ENETDOWN, "down")]
        with pytest.raises(OSError):
            sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(200))
        assert sync._heartbeat_cursor_id == 0

    def test_cursor_advances_to_the_last_id_actually_sent(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(200))
        assert sync._heartbeat_cursor_id == max(_sent_ids(sock))

    def test_a_delta_leaves_the_heartbeat_cursor_alone(self) -> None:
        sync = self._sync()
        sync._heartbeat_cursor_id = 42
        sync._send_packet(MagicMock(), kind="delta", entries=_catalog_entries(3))
        assert sync._heartbeat_cursor_id == 42


class TestChunkNotices:
    def _sync(self):
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="c" * 32,
            station_name_provider=lambda: "OpenFollow bright-weasel",
            selection_provider=lambda: ([], []),
        )

    def test_rotation_warning_is_throttled(self, caplog: pytest.LogCaptureFixture) -> None:
        sync = self._sync()
        with caplog.at_level("WARNING", logger="openfollow.marker_catalog.sync"):
            sync._note_chunk_rotation(30)
            sync._note_chunk_rotation(30)
        assert sum("rotating the window" in r.message for r in caplog.records) == 1

    def test_rotation_warning_fires_again_after_the_interval(self, caplog: pytest.LogCaptureFixture) -> None:
        sync = self._sync()
        with caplog.at_level("WARNING", logger="openfollow.marker_catalog.sync"):
            sync._note_chunk_rotation(30)
            sync._rotation_log_ts -= marker_sync._CHUNK_LOG_INTERVAL
            sync._note_chunk_rotation(30)
        assert sum("rotating the window" in r.message for r in caplog.records) == 2

    @pytest.mark.parametrize(("chunks", "seconds"), [(9, 10), (16, 10), (17, 15), (21, 15)])
    def test_rotation_warning_rounds_convergence_up_to_whole_beats(
        self, chunks: int, seconds: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Covering 9 chunks 8-at-a-time takes two beats, not 1.125 - the
        operator-facing estimate must not undersell how long a big catalog
        takes to reach every station."""
        sync = self._sync()
        with caplog.at_level("WARNING", logger="openfollow.marker_catalog.sync"):
            sync._note_chunk_rotation(chunks)
        assert f"within {seconds}s" in caplog.records[0].message

    def test_unchunkable_error_is_throttled(self, caplog: pytest.LogCaptureFixture) -> None:
        sync = self._sync()
        with caplog.at_level("ERROR", logger="openfollow.marker_catalog.sync"):
            sync._note_unchunkable([1, 2])
            sync._note_unchunkable([1, 2])
        assert sum("too large for a" in r.message for r in caplog.records) == 1

    def test_unchunkable_error_fires_again_after_the_interval(self, caplog: pytest.LogCaptureFixture) -> None:
        sync = self._sync()
        with caplog.at_level("ERROR", logger="openfollow.marker_catalog.sync"):
            sync._note_unchunkable(list(range(1, 30)))
            sync._unchunkable_log_ts -= marker_sync._CHUNK_LOG_INTERVAL
            sync._note_unchunkable([7])
        messages = [r.message for r in caplog.records if "too large for a" in r.message]
        assert len(messages) == 2
        # Only the first ten ids are named, so the line can't grow unbounded.
        assert messages[0].endswith("(ids: 1, 2, 3, 4, 5, 6, 7, 8, 9, 10).")


class TestHandleSendError:
    def _sync(self) -> MarkerCatalogSync:
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )

    def test_transient_errno_returns_none_and_closes_sock(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        exc = OSError(errno.ENETDOWN, "network down")
        result = sync._handle_send_error(sock, exc)
        assert result is None
        assert sock.close.call_count == 1

    def test_close_failure_during_transient_is_swallowed(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        sock.close.side_effect = OSError("already closed")
        exc = OSError(errno.ENETDOWN, "network down")
        # Must not raise – _handle_send_error swallows close errors.
        result = sync._handle_send_error(sock, exc)
        assert result is None

    def test_permanent_errno_keeps_sock(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        exc = OSError(errno.EACCES, "denied")
        result = sync._handle_send_error(sock, exc)
        assert result is sock
        assert sock.close.call_count == 0


class TestSendHealth:
    def test_every_datagram_of_a_burst_counts_as_sent(self) -> None:
        sync = _make_sync()
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=_catalog_entries(40))
        assert sync.send_health.status().sent_total == sock.sendto.call_count > 1

    @pytest.mark.parametrize("err", [errno.EHOSTUNREACH, errno.EACCES], ids=["transient", "permanent"])
    def test_a_failed_send_is_recorded_against_the_catalog_group(self, err: int) -> None:
        sync = _make_sync()
        sync._handle_send_error(MagicMock(), OSError(err, os.strerror(err)))
        status = sync.send_health.status()
        assert (status.state, status.failed, status.errno) == ("retrying", 1, err)

    def test_the_failure_is_logged_once_by_the_record_not_per_rebuild(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # However long the three rebuilds take, they never reach failing.
        monkeypatch.setattr("openfollow.send_health.FAILING_AFTER_S", float("inf"))
        sync = _make_sync()
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                sync._handle_send_error(MagicMock(), OSError(errno.ENETDOWN, "network down"))
        assert [r.getMessage() for r in caplog.records] == [
            f"Marker sync: send failed: [Errno {errno.ENETDOWN}] network down"
        ]

    def test_a_repoint_starts_a_new_record(self) -> None:
        sync = _make_sync()
        sync._handle_send_error(MagicMock(), OSError(errno.ENETDOWN, "network down"))
        sync.update_iface_ip("192.0.2.7", iface="eth0")
        assert sync.send_health.status().state == "ok"


class TestSendLoopOneIteration:
    """Drive ``_send_loop`` for a single iteration via mocked sockets +
    a pre-fired stop event, so the threaded loop's normal-path / error
    branches stay reachable in unit tests."""

    def _sync(self, **kwargs) -> MarkerCatalogSync:
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=kwargs.get("station_name_provider", lambda: "X"),
            selection_provider=kwargs.get("selection_provider", lambda: ([], [])),
        )

    def test_open_tx_socket_failure_continues_until_stop(self) -> None:
        sync = self._sync()
        # First call: raise. Then set stop.
        call_count = [0]

        def open_tx_or_stop():
            call_count[0] += 1
            sync._stop_event.set()
            raise RuntimeError("simulated open failure")

        with patch.object(sync, "_open_tx_socket", side_effect=open_tx_or_stop):
            sync._send_loop()
        assert call_count[0] == 1

    def test_heartbeat_path_sends_packet_then_stops(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        sent_data: list[bytes] = []

        def capture_sendto(data, _addr):
            sent_data.append(data)
            sync._stop_event.set()

        sock.sendto.side_effect = capture_sendto
        with patch.object(sync, "_open_tx_socket", return_value=sock):
            sync._send_loop()
        assert len(sent_data) == 1
        # Heartbeat covers ``next_heartbeat`` branch + final ``sock.close()``.
        assert sock.close.call_count == 1

    def test_an_adapter_back_under_a_new_index_gets_a_new_socket(self, monkeypatch) -> None:
        """The old socket names an interface index that no longer exists, so every send on it fails."""
        monkeypatch.setattr(marker_sync, "HEARTBEAT_INTERVAL", 0.0)
        monkeypatch.setattr(marker_sync, "_SEND_ERROR_BACKOFF", 0.0)
        sync = self._sync()
        stale, fresh = MagicMock(), MagicMock()

        def refuse(_data, _addr) -> None:
            if stale.sendto.call_count >= 3:
                sync._stop_event.set()
            raise OSError(errno.ENODEV, "No such device")

        stale.sendto.side_effect = refuse
        fresh.sendto.side_effect = lambda _data, _addr: sync._stop_event.set()
        with patch.object(sync, "_open_tx_socket", side_effect=[stale, fresh]):
            sync._send_loop()

        assert (stale.sendto.call_count, fresh.sendto.call_count) == (1, 1)
        stale.close.assert_called_once()

    def test_delta_path_sends_filtered_entries(self) -> None:
        cat = MarkerCatalog()
        cat.upsert(1, "Spot 1", "#ff0000", updated_at=1.0)
        cat.upsert(2, "Spot 2", "#00ff00", updated_at=2.0)
        sync = MarkerCatalogSync(
            cat,
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        sync.request_delta([1])
        sync._delta_due_at = time.monotonic() - 1  # force "due"
        sock = MagicMock()

        def capture(data, _addr):
            sync._stop_event.set()

        sock.sendto.side_effect = capture
        with patch.object(sync, "_open_tx_socket", return_value=sock):
            sync._send_loop()
        # Delta + heartbeat both sent in the same iteration.
        assert sock.sendto.call_count >= 1
        first_data = sock.sendto.call_args_list[0][0][0]
        decoded = _parse_beacon(first_data)
        assert decoded is not None
        entries = decoded.get("entries", [])
        ids = [e["id"] for e in entries] if isinstance(entries, list) else []
        # Delta beacon should contain only id=1.
        assert ids == [1] or 1 in ids

    def test_delta_with_no_matching_entries_skips_send(self) -> None:
        """request_delta queued an id that isn't in the catalog – the
        send loop notices the empty filter and skips that send (but
        still does the heartbeat below)."""
        sync = self._sync()
        sync.request_delta([99])
        sync._delta_due_at = time.monotonic() - 1
        sock = MagicMock()

        def capture(data, _addr):
            sync._stop_event.set()

        sock.sendto.side_effect = capture
        with patch.object(sync, "_open_tx_socket", return_value=sock):
            sync._send_loop()
        # Heartbeat fires; delta was a no-op because no matching entries.
        assert sock.sendto.call_count == 1

    def test_delta_send_error_resets_socket(self) -> None:
        """Delta send raises OSError on a transient errno; the loop
        rebuilds the socket on the next iteration. Distinct from the
        heartbeat-error path above – both arms have to be reached."""
        cat = MarkerCatalog()
        cat.upsert(1, "Spot", "#ff0000", updated_at=1.0)
        sync = MarkerCatalogSync(
            cat,
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        sync.request_delta([1])
        sync._delta_due_at = time.monotonic() - 1

        sock1 = MagicMock()
        sock2 = MagicMock()
        send_calls = [0]

        def first_sendto(_data, _addr):
            send_calls[0] += 1
            # First send is the delta – fail transiently.
            raise OSError(errno.ENETDOWN, "down")

        def second_sendto(_data, _addr):
            sync._stop_event.set()

        sock1.sendto.side_effect = first_sendto
        sock2.sendto.side_effect = second_sendto
        sockets = iter([sock1, sock2])
        # Zero the post-error backoff so the loop reaches the rebuilt
        # socket immediately instead of sleeping the real interval.
        with (
            patch.object(marker_sync, "_SEND_ERROR_BACKOFF", 0.0),
            patch.object(sync, "_open_tx_socket", side_effect=lambda: next(sockets)),
        ):
            sync._send_loop()
        assert sock1.sendto.call_count == 1
        assert sock2.sendto.call_count == 1

    def test_close_on_exit_swallows_oserror(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        sock.close.side_effect = OSError("close boom")

        def stop_immediately(_data, _addr):
            sync._stop_event.set()

        sock.sendto.side_effect = stop_immediately
        with patch.object(sync, "_open_tx_socket", return_value=sock):
            # Must not propagate the close error.
            sync._send_loop()
        sock.close.assert_called_once()

    def test_open_tx_socket_no_iface_skips_multicast_if(self) -> None:
        """With no ``iface_ip`` configured, the ``IP_MULTICAST_IF``
        ``setsockopt`` block is skipped – exercising the False arm of
        the ``if self._iface_ip:`` branch."""
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip="",
        )
        sock = MagicMock()
        with patch.object(_socket, "socket", return_value=sock):
            result = sync._open_tx_socket()
        assert result is sock
        # Only IP_MULTICAST_TTL was set; IP_MULTICAST_IF was not.
        opts_called = [c.args[1] for c in sock.setsockopt.call_args_list]
        assert _socket.IP_MULTICAST_TTL in opts_called
        assert _socket.IP_MULTICAST_IF not in opts_called
        sock.bind.assert_not_called()

    def test_open_tx_socket_sends_from_the_station_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Bound, so the beacon's source address is the one the PSN viewer stream is matched by."""
        monkeypatch.setattr(marker_sync, "bind_multicast_send_iface", lambda *_args: None)
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip="192.0.2.10",
            iface="eth0",
        )
        sock = MagicMock()
        with patch.object(_socket, "socket", return_value=sock):
            assert sync._open_tx_socket() is sock
        sock.bind.assert_called_once_with(("192.0.2.10", 0))

    def test_open_tx_socket_that_cannot_bind_is_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(marker_sync, "bind_multicast_send_iface", lambda *_args: None)
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip="192.0.2.10",
        )
        sock = MagicMock()
        sock.bind.side_effect = OSError(errno.EADDRNOTAVAIL, "gone")
        with patch.object(_socket, "socket", return_value=sock), pytest.raises(OSError):
            sync._open_tx_socket()
        sock.close.assert_called_once()

    def test_two_iterations_reuses_sock_and_skips_heartbeat(self) -> None:
        """Drive two iterations: the first opens a socket + fires the
        heartbeat (sets ``next_heartbeat`` 5 s in the future), and the
        second reuses the sock + skips the heartbeat (``now <
        next_heartbeat``). Covers ``248->256`` and ``275->285`` branches."""
        sync = self._sync()
        sock = MagicMock()
        iteration_count = [0]
        original_wait = sync._stop_event.wait

        def short_wait(timeout):
            iteration_count[0] += 1
            if iteration_count[0] >= 2:
                sync._stop_event.set()
            # Tiny wait so we don't actually sleep 5 s in the test.
            return original_wait(0.001)

        sync._stop_event.wait = short_wait  # type: ignore[method-assign]
        open_count = [0]

        def open_once():
            open_count[0] += 1
            return sock

        with patch.object(sync, "_open_tx_socket", side_effect=open_once):
            sync._send_loop()
        # _open_tx_socket called only once across both iterations.
        assert open_count[0] == 1
        # Heartbeat fired exactly once (second iteration skipped).
        assert sock.sendto.call_count == 1

    def test_delta_consume_drains_to_empty_skips_send(self) -> None:
        sync = self._sync()
        sync._delta_due_at = time.monotonic() - 1  # force "due"
        sync._pending_delta_ids = set()  # already drained
        sock = MagicMock()

        def capture(_data, _addr):
            sync._stop_event.set()

        sock.sendto.side_effect = capture
        with patch.object(sync, "_open_tx_socket", return_value=sock):
            sync._send_loop()
        # Only the heartbeat fired; the delta path was skipped because
        # consume returned an empty set.
        assert sock.sendto.call_count == 1

    def test_delta_with_pending_keeps_wake_short(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A queued delta that is not yet due must bound the sleep, so it ships
        on time instead of a heartbeat late.

        Drives the time source: against a real clock a long enough deschedule
        makes the delta due, consumes it, and the branch never runs - which
        showed up as a coverage-only gate failure rather than a test failure.
        """
        now = [1000.0]
        monkeypatch.setattr("openfollow.marker_catalog.sync.time.monotonic", lambda: now[0])
        sync = self._sync()
        sync._pending_delta_ids = {1}
        # Inside the repoint cap, which otherwise bounds every wait on its own.
        due_in = marker_sync._REPOINT_CHECK_INTERVAL_S / 2
        sync._delta_due_at = now[0] + due_in
        sock = MagicMock()
        waits: list[float] = []

        def capture(_data, _addr):
            sync._stop_event.set()

        def record_wait(timeout: float | None = None) -> bool:
            # Already set by the send above, so the loop exits whatever the
            # value; record it rather than sleeping on it.
            waits.append(float(timeout or 0.0))
            return True

        sock.sendto.side_effect = capture
        with (
            patch.object(sync, "_open_tx_socket", return_value=sock),
            patch.object(sync._stop_event, "wait", side_effect=record_wait),
        ):
            sync._send_loop()

        # Heartbeat fired and the loop exited cleanly.
        assert sock.sendto.call_count == 1
        # The delta bounded the wait, not the heartbeat at +5.0s.
        assert waits == [pytest.approx(due_in)], (
            f"woke after {waits}s against a {marker_sync.HEARTBEAT_INTERVAL:.1f}s heartbeat: "
            "the pending delta did not shorten the wait"
        )

    def test_send_error_resets_socket(self) -> None:
        sync = self._sync()
        sock1 = MagicMock()
        sock2 = MagicMock()
        # First sendto raises a transient error → handler returns None.
        sock1.sendto.side_effect = OSError(errno.ENETDOWN, "down")

        def capture(data, _addr):
            sync._stop_event.set()

        sock2.sendto.side_effect = capture
        sockets = iter([sock1, sock2])
        with (
            patch.object(marker_sync, "_SEND_ERROR_BACKOFF", 0.0),
            patch.object(sync, "_open_tx_socket", side_effect=lambda: next(sockets)),
        ):
            sync._send_loop()
        # Both sockets used: first failed, second sent successfully.
        assert sock1.sendto.call_count == 1
        assert sock2.sendto.call_count == 1

    def test_persistent_send_error_backs_off_instead_of_spinning(self) -> None:
        """Regression: a send that fails on every attempt (dead/stale
        iface, unreachable net) must NOT busy-loop. Before the fix the
        heartbeat error path ``continue``d without advancing
        ``next_heartbeat``, so the loop re-opened the socket and retried
        as fast as the CPU allowed – hundreds of cycles/sec, flooding
        journald and starving the box (RTSP decode missed its deadline).
        Now each persistent failure backs off by ``_SEND_ERROR_BACKOFF``."""
        sync = self._sync()
        sock = MagicMock()

        waits: list[float | None] = []
        real_event = sync._stop_event

        def fake_wait(timeout: float | None = None) -> bool:
            waits.append(timeout)
            # Stop after the first backoff so the loop can't run forever
            # (and so a regression that never calls wait would instead
            # trip the sendto safety-stop below and fail the count check).
            real_event.set()
            return True

        send_calls = [0]

        def guarded_sendto(_data, _addr):  # noqa: ANN001
            send_calls[0] += 1
            if send_calls[0] > 20:  # safety: never hang on regression
                real_event.set()
                return None
            raise OSError(errno.ENETUNREACH, "unreachable")

        sock.sendto.side_effect = guarded_sendto

        with (
            patch.object(sync, "_open_tx_socket", return_value=sock),
            patch.object(sync._stop_event, "wait", side_effect=fake_wait),
        ):
            sync._send_loop()

        # Exactly one send attempt before the loop backed off – not a
        # tight retry storm.
        assert sock.sendto.call_count == 1
        # The backoff used the dedicated interval.
        assert marker_sync._SEND_ERROR_BACKOFF in waits


def _sync_beacon(station_id: str = "station-B", **extra: object) -> bytes:
    return json.dumps({"type": "openfollow-markers", "station_id": station_id, **extra}).encode()


class TestRecvLoopOneIteration:
    """Drive ``_recv_loop`` for a single iteration with mocked sockets."""

    def _sync(self) -> MarkerCatalogSync:
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )

    def test_bind_failure_retries_across_a_dhcp_release(self, monkeypatch) -> None:
        """The retry budget has to outlast a DHCP re-lease (5-15s), because
        that is the window it exists to cover. Giving up sooner fails in
        exactly the case it was added for."""
        assert marker_sync._RX_OPEN_MAX_RETRIES * marker_sync._RX_OPEN_RETRY_S >= 15.0

    def test_bind_failure_parks_instead_of_killing_the_thread(self, monkeypatch) -> None:
        """The receive thread is never restarted - ``start()`` short-circuits
        while it exists - so returning at the cap would disable sync input for
        the process with no way back.

        Driven on a daemon thread with an external terminator: the park calls
        nothing, so a terminator that depends on the loop's own internals can
        never fire.
        """
        monkeypatch.setattr(marker_sync, "_RX_OPEN_RETRY_S", 0.001)
        monkeypatch.setattr(marker_sync, "_RX_OPEN_MAX_RETRIES", 2)
        sync = self._sync()
        bad_sock = MagicMock()
        bad_sock.bind.side_effect = OSError("port busy")

        with patch.object(_socket, "socket", return_value=bad_sock):
            worker = threading.Thread(target=sync._recv_loop, daemon=True)
            worker.start()
            time.sleep(0.2)
            assert worker.is_alive(), "gave up and exited instead of parking"
            sync._stop_event.set()
            worker.join(timeout=5.0)
        assert not worker.is_alive(), "park did not honour the stop event"

    def test_a_repoint_revives_a_parked_receive_loop(self, monkeypatch) -> None:
        """Parking is only safe if something can wake it - otherwise it is the
        same dead end as returning, just quieter."""
        monkeypatch.setattr(marker_sync, "_RX_OPEN_RETRY_S", 0.001)
        monkeypatch.setattr(marker_sync, "_RX_OPEN_MAX_RETRIES", 2)
        sync = self._sync()
        opens = [0]
        bad_sock = MagicMock()
        bad_sock.bind.side_effect = OSError("port busy")

        def _factory(*_a, **_kw):
            opens[0] += 1
            return bad_sock

        with patch.object(_socket, "socket", _factory):
            worker = threading.Thread(target=sync._recv_loop, daemon=True)
            worker.start()
            time.sleep(0.2)
            parked_at = opens[0]
            sync.reopen()
            time.sleep(0.2)
            assert opens[0] > parked_at, "repoint did not wake the parked loop"
            sync._stop_event.set()
            worker.join(timeout=5.0)

    def test_reuseport_attribute_error_swallowed(self) -> None:
        """SO_REUSEPORT is absent on some platforms; its absence must not stop
        the socket being opened."""
        sync = self._sync()
        sock = MagicMock()

        def setsockopt(level, opt, val):
            if opt == _socket.SO_REUSEPORT:
                raise AttributeError("not available")

        sock.setsockopt.side_effect = setsockopt
        with patch.object(_socket, "socket", return_value=sock):
            assert sync._open_rx_socket() is sock

    def test_no_wildcard_join_when_the_iface_is_unavailable(self) -> None:
        """A failed join on the pinned interface must not retry on 0.0.0.0.

        Subscribing on every interface puts marker names and colours - this
        station's identity - on a network the operator excluded, at the moment
        the observer is stopping PSN for that same reason.
        """
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip="10.0.0.5",
        )
        sock = MagicMock()
        membership_calls: list[bytes] = []

        def setsockopt(level, opt, val):
            if opt == _socket.IP_ADD_MEMBERSHIP:
                membership_calls.append(val)
                raise OSError("iface gone")

        sock.setsockopt.side_effect = setsockopt
        with patch.object(_socket, "socket", return_value=sock):
            with pytest.raises(marker_sync.InterfaceUnavailable):
                sync._open_rx_socket()
        # Exactly one attempt, on the pinned interface - never a wildcard retry.
        assert len(membership_calls) == 1
        assert membership_calls[0].endswith(_socket.inet_aton("10.0.0.5"))
        sock.close.assert_called_once()

    def test_recv_timeout_continues_until_stop(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        recv_count = [0]

        def recv_or_stop(_size):
            recv_count[0] += 1
            if recv_count[0] == 1:
                raise TimeoutError()
            if recv_count[0] == 2:
                sync._stop_event.set()
                raise OSError("misc")
            return (b"junk", ("127.0.0.1", 12345))  # pragma: no cover

        sock.recvfrom.side_effect = recv_or_stop
        with patch.object(_socket, "socket", return_value=sock):
            sync._recv_loop()
        sock.close.assert_called_once()

    def test_received_packet_dispatches_to_handle(self) -> None:
        sync = self._sync()
        sock = MagicMock()
        data = _build_beacon(
            kind="heartbeat",
            station_id="station-B",
            station_name="Peer",
            controlled_ids=[1],
            viewer_ids=[],
            entries=[],
        )
        calls = [0]

        def recv_or_stop(_size):
            calls[0] += 1
            if calls[0] == 1:
                return (data, ("192.0.2.21", 50506))
            sync._stop_event.set()
            raise TimeoutError()

        sock.recvfrom.side_effect = recv_or_stop
        with patch.object(_socket, "socket", return_value=sock):
            sync._recv_loop()
        # The peer beacon registered in the peer table, with the address it came from.
        peers = sync.get_peer_selections()
        assert [(p.station_id, p.address) for p in peers] == [("station-B", "192.0.2.21")]

    def test_a_station_counts_as_joining_from_when_it_first_listens(self, monkeypatch) -> None:
        """Not from a later repoint: a running station whose interface came back is no new one."""
        sync = self._sync()
        now = [1000.0]
        monkeypatch.setattr(marker_sync.time, "monotonic", lambda: now[0])
        self._receive(sync)
        now[0] += 500.0
        sync._stop_event.clear()
        self._receive(sync)
        assert sync._listening_since == 1000.0

    def _receive(self, sync: MarkerCatalogSync, *packets: bytes) -> None:
        """Run the receive loop over *packets*, then stop it."""
        queue = list(packets)

        def recv_or_stop(_size):
            if queue:
                return (queue.pop(0), ("192.0.2.21", 50506))
            sync._stop_event.set()
            raise TimeoutError()

        sock = MagicMock()
        sock.recvfrom.side_effect = recv_or_stop
        with patch.object(_socket, "socket", return_value=sock):
            sync._recv_loop()

    @pytest.mark.parametrize(
        "packet",
        [
            b"[" * 60_000,
            b'{"type": "openfollow-markers", "station_id": "x", "n": ' + b"9" * 5000 + b"}",
            _sync_beacon(
                station_id="x",
                controlled_ids=[1],
                control_values={"1": {"speed": 10**400, "min": 0, "max": 1, "profile": "off"}},
            ),
            _sync_beacon(station_id="x", entries=[{"id": 1, "name": "A", "updated_at": 10**400}]),
        ],
        ids=["deep nesting", "endless number", "huge speed", "huge time"],
    )
    def test_a_malformed_datagram_does_not_end_the_sync(self, packet: bytes, caplog) -> None:
        sync = self._sync()
        self._receive(sync, packet, _sync_beacon())
        assert "station-B" in [p.station_id for p in sync.get_peer_selections()]
        assert caplog.records == []

    def test_a_datagram_nothing_foresaw_is_logged_once_and_dropped(self, monkeypatch, caplog) -> None:
        sync = self._sync()
        real, seen = sync._handle_packet, []

        def handle(data: bytes, sender_ip: str = "") -> None:
            seen.append(data)
            if len(seen) < 3:
                raise RuntimeError("unforeseen")
            real(data, sender_ip)

        monkeypatch.setattr(sync, "_handle_packet", handle)
        self._receive(sync, b"a", b"b", _sync_beacon())
        assert [p.station_id for p in sync.get_peer_selections()] == ["station-B"]
        assert [r.getMessage() for r in caplog.records] == [
            "MarkerCatalogSync: dropped a datagram that could not be handled"
        ]


class TestHandlePacketEdges:
    def test_missing_station_id_silently_ignored(self) -> None:
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        data = json.dumps({"type": "openfollow-markers"}).encode("utf-8")
        sync._handle_packet(data)
        assert sync.get_peer_selections() == []

    def test_non_string_station_name_coerced_empty(self) -> None:
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        # Hand-craft a beacon with a non-string station_name.
        payload = {
            "type": "openfollow-markers",
            "station_id": "station-B",
            "station_name": 42,  # not a string
            "controlled_ids": [],
            "viewer_ids": [],
            "entries": [],
        }
        sync._handle_packet(json.dumps(payload).encode("utf-8"))
        peers = sync.get_peer_selections()
        assert len(peers) == 1
        assert peers[0].station_name == ""

    def test_entries_not_list_recorded_peer_but_no_merge(self) -> None:
        cat = MarkerCatalog()
        sync = MarkerCatalogSync(
            cat,
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        payload = {
            "type": "openfollow-markers",
            "station_id": "station-B",
            "station_name": "Peer",
            "controlled_ids": [],
            "viewer_ids": [],
            "entries": "not a list",  # malformed
        }
        sync._handle_packet(json.dumps(payload).encode("utf-8"))
        peers = sync.get_peer_selections()
        assert len(peers) == 1
        assert len(cat) == 0

    def test_malformed_entry_in_list_skipped(self) -> None:
        cat = MarkerCatalog()
        sync = MarkerCatalogSync(
            cat,
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        payload = {
            "type": "openfollow-markers",
            "station_id": "station-B",
            "station_name": "Peer",
            "controlled_ids": [],
            "viewer_ids": [],
            # Mix of valid + invalid: the string entry returns None
            # from _entry_from_dict, the dict entry merges.
            "entries": [
                "not-a-dict",
                {
                    "id": 5,
                    "name": "X",
                    "color": "#ff0000",
                    "updated_at": 1.0,
                    "tombstone": False,
                },
            ],
        }
        sync._handle_packet(json.dumps(payload).encode("utf-8"))
        assert cat.get(5) is not None

    def test_on_change_callback_exception_swallowed(self) -> None:
        cat = MarkerCatalog()

        def boom(_ids: list[int]) -> None:
            raise RuntimeError("callback boom")

        sync = MarkerCatalogSync(
            cat,
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            on_change=boom,
        )
        data = _build_beacon(
            kind="heartbeat",
            station_id="station-B",
            station_name="Peer",
            controlled_ids=[],
            viewer_ids=[],
            entries=[MarkerEntry(id=1, name="X", color="#ff0000", updated_at=1.0)],
        )
        # Must not propagate the callback error.
        sync._handle_packet(data)
        assert cat.get(1) is not None


class TestStartStop:
    def test_double_start_is_idempotent(self) -> None:
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        # Pre-set a sentinel thread so start() short-circuits.
        sync._send_thread = threading.Thread(target=lambda: None)
        sync.start()  # must not start a new thread
        # Clean up
        sync._send_thread = None

    def test_start_then_stop_launches_and_joins_threads(self) -> None:
        """Drive the full start/stop lifecycle with a fast stop_event so
        the daemon threads exit promptly. Covers ``start()``'s thread
        creation and ``stop()``'s join branches."""
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )

        # Stub out the actual socket work so the threads exit fast.
        def quick_send_loop() -> None:
            sync._stop_event.wait(0.01)

        def quick_recv_loop() -> None:
            sync._stop_event.wait(0.01)

        with (
            patch.object(sync, "_send_loop", side_effect=quick_send_loop),
            patch.object(sync, "_recv_loop", side_effect=quick_recv_loop),
        ):
            sync.start()
            assert sync._send_thread is not None
            assert sync._recv_thread is not None
            sync.stop()
        assert sync._send_thread is None
        assert sync._recv_thread is None

    def test_stop_without_start_is_safe(self) -> None:
        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
        )
        # Must not raise – neither thread was ever started.
        sync.stop()


class TestOpenTxSocket:
    def test_iface_ip_failure_refuses_the_socket_instead_of_roaming(self) -> None:
        """A TX socket that could not be pinned must not reach the send loop:
        unpinned multicast follows the routing table, not "all interfaces".
        """
        from openfollow.net_utils import InterfaceUnavailable

        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip="10.0.0.5",
        )
        sock = MagicMock()

        def setsockopt(level, opt, _val):
            if opt == _socket.IP_MULTICAST_IF:
                raise OSError("iface gone")

        sock.setsockopt.side_effect = setsockopt
        with patch.object(_socket, "socket", return_value=sock), pytest.raises(InterfaceUnavailable):
            sync._open_tx_socket()
        sock.close.assert_called_once()


class TestPeerExpiry:
    def test_stale_peers_are_dropped(self) -> None:
        sync = _make_sync()
        sync._peer_selections["x"] = PeerSelection(
            station_id="x",
            station_name="Stale",
            controlled_ids=[],
            viewer_ids=[],
            last_seen=time.monotonic() - 1000,
        )
        sync._peer_selections["y"] = PeerSelection(
            station_id="y",
            station_name="Fresh",
            controlled_ids=[],
            viewer_ids=[],
            last_seen=time.monotonic(),
        )
        peers = sync.get_peer_selections()
        ids = [p.station_id for p in peers]
        assert "y" in ids
        assert "x" not in ids


class TestEntryFromDictIdStrictness:
    """_entry_from_dict must require a real int id from peers – coercing
    str/float ids lets a malformed payload collide with a valid marker."""

    def test_string_id_rejected(self) -> None:
        from openfollow.marker_catalog.sync import _entry_from_dict

        assert _entry_from_dict({"id": "5", "name": "x", "updated_at": 1.0}) is None

    def test_float_id_rejected(self) -> None:
        from openfollow.marker_catalog.sync import _entry_from_dict

        assert _entry_from_dict({"id": 5.9, "name": "x", "updated_at": 1.0}) is None

    def test_bool_id_rejected(self) -> None:
        from openfollow.marker_catalog.sync import _entry_from_dict

        assert _entry_from_dict({"id": True, "name": "x", "updated_at": 1.0}) is None

    def test_real_int_id_accepted(self) -> None:
        from openfollow.marker_catalog.sync import _entry_from_dict

        entry = _entry_from_dict({"id": 5, "name": "x", "color": "#ff0000", "updated_at": 1.0})
        assert entry is not None and entry.id == 5


def test_entry_from_dict_non_numeric_updated_at_returns_none() -> None:
    """A valid int id passes the strict guard, but a non-numeric
    updated_at makes float() raise → caught → None (construction except)."""
    from openfollow.marker_catalog.sync import _entry_from_dict

    assert _entry_from_dict({"id": 5, "updated_at": "soon"}) is None


# --------------------------------------------------------------------------- #
# Logical-clock fields on the wire (version / origin)
# --------------------------------------------------------------------------- #


def test_entry_dict_round_trips_version_and_origin() -> None:
    from openfollow.marker_catalog.sync import _entry_from_dict, _entry_to_dict

    entry = MarkerEntry(id=1, name="A", color="#ffffff", updated_at=2.0, version=7, origin="st-9")
    raw = _entry_to_dict(entry)
    assert raw["version"] == 7
    assert raw["origin"] == "st-9"
    back = _entry_from_dict(raw)
    assert back is not None
    assert back.version == 7
    assert back.origin == "st-9"


def test_entry_from_dict_defaults_missing_version_and_origin() -> None:
    """An old-format peer omits version/origin -> 0 / "" (sorts below any edit)."""
    from openfollow.marker_catalog.sync import _entry_from_dict

    back = _entry_from_dict({"id": 1, "name": "A", "color": "#ffffff", "updated_at": 1.0})
    assert back is not None
    assert back.version == 0
    assert back.origin == ""


@pytest.mark.parametrize("bad", [True, False, "5", 1.5, None, [1]])
def test_entry_from_dict_bad_version_coerced_to_zero(bad: object) -> None:
    from openfollow.marker_catalog.sync import _entry_from_dict

    back = _entry_from_dict({"id": 1, "name": "A", "color": "#ffffff", "version": bad})
    assert back is not None
    assert back.version == 0


def test_entry_from_dict_sanitizes_origin() -> None:
    from openfollow.marker_catalog.sync import _entry_from_dict

    back = _entry_from_dict({"id": 1, "name": "A", "color": "#ffffff", "origin": "st\x00\n\x1bX"})
    assert back is not None
    # Control chars (NUL, LF, ESC) dropped; printable remainder kept.
    assert back.origin == "stX"


def test_entry_from_dict_caps_and_sanitizes_name() -> None:
    """A peer-supplied name is bounded on intake, so no inbound entry can grow
    past what one beacon chunk holds - or smuggle escapes into the UI."""
    from openfollow.marker_catalog.sync import _entry_from_dict

    back = _entry_from_dict({"id": 1, "name": "Spo\x1bt" + "z" * 300, "color": "#ffffff"})
    assert back is not None
    assert back.name == "Spot" + "z" * 60
    assert len(back.name) == 64


def test_entry_from_dict_caps_huge_version() -> None:
    """An unbounded version from an untrusted peer is clamped to the 64-bit cap
    so it can't poison the clock or produce spec-violating markers.toml."""
    from openfollow.marker_catalog.sync import _entry_from_dict

    back = _entry_from_dict({"id": 1, "name": "A", "color": "#ffffff", "version": 10**30})
    assert back is not None
    assert back.version == 2**63 - 1


class TestUpdateIfaceIp:
    """Sync has to follow the station onto a new address.

    Both sockets pin the interface at open time - TX via IP_MULTICAST_IF, RX
    via IP_ADD_MEMBERSHIP - and an idle recv times out rather than raising, so
    without an explicit repoint sync silently stops converging after an
    interface switch.
    """

    def _sync(self, iface_ip: str = "192.168.1.5") -> MarkerCatalogSync:
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip=iface_ip,
        )

    def test_new_address_arms_both_loops(self) -> None:
        sync = self._sync()
        sync.update_iface_ip("10.0.0.9")
        assert sync._iface_ip == "10.0.0.9"
        assert sync._tx_reopen.is_set()
        assert sync._rx_reopen.is_set()

    def test_unchanged_address_is_a_no_op(self) -> None:
        """A steady station must not rebuild its sockets on every poll."""
        sync = self._sync()
        sync.update_iface_ip("192.168.1.5")
        assert not sync._tx_reopen.is_set()
        assert not sync._rx_reopen.is_set()

    def test_a_new_interface_at_the_same_address_arms_both_loops(self) -> None:
        """A VLAN child can hold its parent's link-local address, so the
        interface is compared by name as well."""
        sync = self._sync()
        sync.update_iface_ip("192.168.1.5", iface="eth1")
        assert sync._tx_reopen.is_set()
        assert sync._rx_reopen.is_set()
        assert sync._iface == "eth1"

    def test_both_sockets_select_the_named_interface(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from openfollow.marker_catalog import sync as sync_module

        sync = MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip="169.254.7.7",
            iface="eth1",
        )
        sends: list[tuple] = []
        joins: list[tuple] = []
        monkeypatch.setattr(sync_module, "bind_multicast_send_iface", lambda *a: sends.append(a[1:]))
        monkeypatch.setattr(sync_module, "join_multicast_group_on_iface", lambda *a: joins.append(a[1:]))
        with patch.object(_socket, "socket", return_value=MagicMock()):
            sync._open_tx_socket()
            sync._open_rx_socket()
        assert sends == [("169.254.7.7", "eth1")]
        assert joins == [(sync_module.CATALOG_MCAST_GROUP, "169.254.7.7", "eth1")]

    def test_reopen_forces_a_rebuild_at_the_same_address(self) -> None:
        """A link that dropped and came back with the same lease has had its
        memberships torn down by the kernel; the address string cannot show
        that, so the caller has to be able to force it."""
        sync = self._sync()
        sync.reopen()
        assert sync._tx_reopen.is_set()
        assert sync._rx_reopen.is_set()

    def test_the_loops_do_not_consume_each_others_event(self) -> None:
        """One shared event is a trap: RX wakes within its 1s socket timeout
        while TX is parked for a whole heartbeat, so RX would clear the flag
        and TX would keep IP_MULTICAST_IF on the dead address forever."""
        sync = self._sync()
        sync.reopen()
        # Model the RX loop reaching its clear first.
        sync._rx_reopen.clear()
        assert sync._tx_reopen.is_set(), "RX consumed the TX repoint"

    def test_tx_socket_is_rebuilt_on_a_repoint(self) -> None:
        """The behaviour the whole fix exists for. Driven on a daemon thread so
        a regression fails the assertion instead of hanging the suite."""
        sync = self._sync()
        opened: list[MagicMock] = []

        def _open():
            sock = MagicMock()
            opened.append(sock)
            return sock

        sync._open_tx_socket = _open  # type: ignore[method-assign]
        worker = threading.Thread(target=sync._send_loop, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 3.0
            while not opened and time.monotonic() < deadline:
                time.sleep(0.01)
            assert opened, "send loop never opened a socket"
            before = len(opened)
            sync.reopen()
            deadline = time.monotonic() + 3.0
            while len(opened) == before and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(opened) > before, "TX socket was not rebuilt after the repoint"
            assert opened[before - 1].close.called
        finally:
            sync._stop_event.set()
            worker.join(timeout=5.0)

    def test_rx_socket_joins_on_the_new_address(self) -> None:
        sync = self._sync()
        sync.update_iface_ip("10.0.0.9")
        sock = MagicMock()
        memberships: list[bytes] = []

        def setsockopt(level, opt, val):
            if opt == _socket.IP_ADD_MEMBERSHIP:
                memberships.append(val)

        sock.setsockopt.side_effect = setsockopt
        with patch.object(_socket, "socket", return_value=sock):
            assert sync._open_rx_socket() is sock
        assert memberships[0].endswith(_socket.inet_aton("10.0.0.9"))


class TestABackoffDoesNotSleepThroughARepoint:
    """A failed TX open is the state most likely to be parked when the address
    moves, because a down interface is what produces it.

    Parked on the full heartbeat, the loop would keep IP_MULTICAST_IF pointed at
    the dead address for up to HEARTBEAT_INTERVAL after the operator's interface
    came back - the same delay the normal-path wait is capped to avoid.
    """

    def _sync(self) -> MarkerCatalogSync:
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip=None,
        )

    def test_a_pending_repoint_ends_the_backoff_early(self) -> None:
        sync = self._sync()
        sync._tx_reopen.set()
        started = time.monotonic()
        sync._wait_before_reopen(30.0)
        assert time.monotonic() - started < 1.0, "the backoff slept through a repoint"

    def test_a_stop_ends_the_backoff_early(self) -> None:
        sync = self._sync()
        sync._stop_event.set()
        started = time.monotonic()
        sync._wait_before_reopen(30.0)
        assert time.monotonic() - started < 1.0, "the backoff slept through a stop"

    def test_it_waits_when_nothing_is_pending(self) -> None:
        """It is still a backoff: without a repoint it must not spin."""
        sync = self._sync()
        started = time.monotonic()
        sync._wait_before_reopen(0.05)
        assert time.monotonic() - started >= 0.05

    def test_the_receive_backoff_ends_on_a_repoint(self) -> None:
        """RX parks on the same kind of wait and needs the same escape: the
        down interface returning is precisely when it must stop waiting."""
        sync = self._sync()
        sync._rx_reopen.set()
        started = time.monotonic()
        sync._wait_before_rx_reopen(30.0)
        assert time.monotonic() - started < 1.0, "the receive backoff slept through a repoint"

    def test_the_receive_backoff_ends_on_a_stop(self) -> None:
        sync = self._sync()
        sync._stop_event.set()
        started = time.monotonic()
        sync._wait_before_rx_reopen(30.0)
        assert time.monotonic() - started < 1.0, "the receive backoff slept through a stop"

    def test_the_receive_backoff_still_backs_off(self) -> None:
        """Without it the loop would re-attempt the join as fast as the CPU
        allows for the whole outage."""
        sync = self._sync()
        started = time.monotonic()
        sync._wait_before_rx_reopen(0.05)
        assert time.monotonic() - started >= 0.05


class TestADarkInterfaceStaysQuiet:
    """Both loops retry for as long as the pinned interface is out, and say so
    at most once a minute.

    An interface with no address is an expected state on this path, not a
    fault: the loops are *meant* to sit there retrying until the cable comes
    back. Reporting each attempt puts a line in the journal every heartbeat for
    the whole outage, which buries whatever the operator is actually looking
    for - so the retry is silent after the first line.
    """

    def _sync(self, iface_ip: str | None = None) -> MarkerCatalogSync:
        return MarkerCatalogSync(
            MarkerCatalog(),
            station_id="station-A",
            station_name_provider=lambda: "X",
            selection_provider=lambda: ([], []),
            iface_ip=iface_ip,
        )

    def test_the_send_loop_keeps_retrying_and_logs_once(self, monkeypatch, caplog) -> None:
        monkeypatch.setattr(marker_sync, "HEARTBEAT_INTERVAL", 0.0)
        sync = self._sync()
        attempts: list[int] = []

        def open_dark():
            attempts.append(1)
            if len(attempts) >= 3:
                sync._stop_event.set()
            raise marker_sync.InterfaceUnavailable("the configured interface has no address")

        with caplog.at_level("WARNING", logger=marker_sync.logger.name):
            with patch.object(sync, "_open_tx_socket", side_effect=open_dark):
                sync._send_loop()

        assert len(attempts) == 3, "the send loop stopped retrying while the interface was out"
        own = [r for r in caplog.records if r.name == marker_sync.logger.name]
        assert len(own) == 1, "every retry reported itself instead of only the first"

    def _pinned_sync(self, monkeypatch) -> MarkerCatalogSync:
        """A sync pinned to ``eth1``, which is present whether or not it holds the address."""
        monkeypatch.setattr(_socket, "if_nametoindex", lambda _name: 3)
        sync = self._sync("192.0.2.10")
        sync.update_iface_ip("192.0.2.10", iface="eth1")
        return sync

    def _send_loop_records(self, monkeypatch, caplog, bind_error: OSError) -> list[logging.LogRecord]:
        """What three tries of the send loop log while the pinned interface is selected but the bind fails."""
        monkeypatch.setattr(marker_sync, "HEARTBEAT_INTERVAL", 0.0)
        sync = self._pinned_sync(monkeypatch)
        sock = MagicMock()

        def refuse(_address) -> None:
            if sock.bind.call_count >= 3:
                sync._stop_event.set()
            raise bind_error

        sock.bind.side_effect = refuse
        with caplog.at_level("WARNING", logger=marker_sync.logger.name):
            with patch.object(_socket, "socket", return_value=sock):
                sync._send_loop()

        assert sock.bind.call_count == 3, "the send loop stopped retrying"
        assert sock.close.call_count == 3, "a socket that could not bind was left open"
        return [r for r in caplog.records if r.name == marker_sync.logger.name]

    def test_an_address_that_just_left_is_an_interface_without_one(self, monkeypatch, caplog) -> None:
        """The interface is selected by index, so only the bind notices that the address is gone."""
        own = self._send_loop_records(monkeypatch, caplog, OSError(errno.EADDRNOTAVAIL, "cannot assign"))

        assert [(r.levelname, r.exc_info) for r in own] == [("WARNING", None)]
        assert "192.0.2.10" in own[0].getMessage()

    def test_the_row_for_an_address_that_left_is_one_short_line(self, monkeypatch) -> None:
        monkeypatch.setattr(marker_sync, "HEARTBEAT_INTERVAL", 0.0)
        monkeypatch.setattr("openfollow.send_health.FAILING_AFTER_S", 0.0)
        sync = self._pinned_sync(monkeypatch)
        sock = MagicMock()

        def refuse(_address) -> None:
            if sock.bind.call_count >= 2:
                sync._stop_event.set()
            raise OSError(errno.EADDRNOTAVAIL, "cannot assign")

        sock.bind.side_effect = refuse
        with patch.object(_socket, "socket", return_value=sock):
            sync._send_loop()

        status = sync.send_health.status()
        assert (status.state, status.error) == ("failing", "interface address 192.0.2.10 is unavailable")

    def test_any_other_bind_failure_keeps_its_traceback(self, monkeypatch, caplog) -> None:
        own = self._send_loop_records(monkeypatch, caplog, OSError(errno.EACCES, "denied"))

        assert [r.levelname for r in own] == ["ERROR"] * 3
        assert all(r.exc_info for r in own)

    @pytest.mark.parametrize("step", ["setsockopt", "bind"])
    def test_an_open_keeps_to_the_address_it_began_with(self, monkeypatch, step: str) -> None:
        """The station can drop the address from another thread at any point of the open."""
        sync = self._pinned_sync(monkeypatch)
        sock = MagicMock()

        def refuse(address) -> None:
            if address != ("192.0.2.10", 0):
                raise TypeError(f"bound to {address}")
            if step == "bind":
                sync.update_iface_ip(None)
            raise OSError(errno.EADDRNOTAVAIL, "cannot assign")

        if step == "setsockopt":
            sock.setsockopt.side_effect = lambda *_args: (
                sync.update_iface_ip(None) if sock.setsockopt.call_count == 2 else None
            )
        sock.bind.side_effect = refuse
        with patch.object(_socket, "socket", return_value=sock):
            with pytest.raises(marker_sync.InterfaceUnavailable, match=r"192\.0\.2\.10"):
                sync._open_tx_socket()
        sock.close.assert_called_once()

    @pytest.mark.parametrize(
        "refusal",
        [
            marker_sync.InterfaceUnavailable("the configured interface has no address"),
            RuntimeError("no multicast route"),
        ],
        ids=["interface-down", "open-failed"],
    )
    def test_a_send_socket_that_will_not_open_raises_a_row_named_by_its_error(
        self, monkeypatch, refusal: Exception
    ) -> None:
        """No heartbeat leaves while the socket is down, though no send ever failed."""
        monkeypatch.setattr(marker_sync, "HEARTBEAT_INTERVAL", 0.0)
        monkeypatch.setattr("openfollow.send_health.FAILING_AFTER_S", 0.0)
        sync = self._sync()
        attempts: list[int] = []

        def open_refused():
            attempts.append(1)
            if len(attempts) >= 2:
                sync._stop_event.set()
            raise refusal

        with patch.object(sync, "_open_tx_socket", side_effect=open_refused):
            sync._send_loop()

        status = sync.send_health.status()
        assert (status.state, status.error) == ("failing", str(refusal))

    def test_the_receive_loop_keeps_retrying_and_logs_once(self, monkeypatch, caplog) -> None:
        monkeypatch.setattr(marker_sync, "_RX_OPEN_RETRY_S", 0.0)
        sync = self._sync()
        attempts: list[int] = []

        def open_dark():
            attempts.append(1)
            if len(attempts) >= 3:
                sync._stop_event.set()
            raise marker_sync.InterfaceUnavailable("the configured interface has no address")

        with caplog.at_level("WARNING", logger=marker_sync.logger.name):
            with patch.object(sync, "_open_rx_socket", side_effect=open_dark):
                sync._recv_loop()

        assert len(attempts) == 3, "the receive loop stopped retrying while the interface was out"
        assert len(caplog.records) == 1, "every retry reported itself instead of only the first"

    def test_a_dark_interface_never_retires_the_receive_loop(self, monkeypatch, caplog) -> None:
        """The failure budget exists to give up on a port this station will
        never get. A pinned interface with no address is the opposite: it comes
        back when the cable does, so counting it would retire sync input with
        an ERROR for a condition the operator already knows about - and the
        rate-limited warning above would have been pointless.
        """
        monkeypatch.setattr(marker_sync, "_RX_OPEN_RETRY_S", 0.0)
        monkeypatch.setattr(marker_sync, "_RX_OPEN_MAX_RETRIES", 3)
        sync = self._sync()
        attempts: list[int] = []

        def open_dark():
            attempts.append(1)
            if len(attempts) >= marker_sync._RX_OPEN_MAX_RETRIES * 3:
                sync._stop_event.set()
            raise marker_sync.InterfaceUnavailable("the configured interface has no address")

        with caplog.at_level("ERROR", logger=marker_sync.logger.name):
            with patch.object(sync, "_open_rx_socket", side_effect=open_dark):
                sync._recv_loop()

        assert len(attempts) == marker_sync._RX_OPEN_MAX_RETRIES * 3
        assert caplog.records == [], "an expected outage was escalated to an ERROR"

    def test_a_real_open_failure_still_spends_the_budget(self, monkeypatch, caplog) -> None:
        """The distinction has to cut both ways: a port this station cannot
        have must still give up and say so, rather than retrying forever."""
        monkeypatch.setattr(marker_sync, "_RX_OPEN_RETRY_S", 0.0)
        monkeypatch.setattr(marker_sync, "_RX_OPEN_MAX_RETRIES", 3)
        sync = self._sync()
        attempts: list[int] = []

        def open_failed():
            attempts.append(1)
            if len(attempts) >= marker_sync._RX_OPEN_MAX_RETRIES:
                sync._stop_event.set()
            return None

        with caplog.at_level("ERROR", logger=marker_sync.logger.name):
            with patch.object(sync, "_open_rx_socket", side_effect=open_failed):
                sync._recv_loop()

        assert [r.levelname for r in caplog.records] == ["ERROR"]

    def test_an_unpinned_join_failure_is_still_reported(self, caplog) -> None:
        """Blank is "nothing configured", so a failed join there is a real fault.

        It is not the outage this class is about and must not be rate-limited
        into the same quiet path - nobody asked for that interface, so nothing
        is expected to bring it back.
        """
        sync = self._sync(iface_ip="")
        sock = MagicMock()

        def setsockopt(level, opt, val):
            if opt == _socket.IP_ADD_MEMBERSHIP:
                raise OSError("no such device")

        sock.setsockopt.side_effect = setsockopt
        with caplog.at_level("ERROR", logger=marker_sync.logger.name):
            with patch.object(_socket, "socket", return_value=sock):
                assert sync._open_rx_socket() is None

        assert [r.levelname for r in caplog.records] == ["ERROR"]
        # And it stays inside the failure budget, unlike the pinned outage:
        # nothing is expected to bring an unconfigured interface back.
        sock.close.assert_called_once()


# --------------------------------------------------------------------------- #
# Control values: a controlled marker's speed, speed range and profile
# --------------------------------------------------------------------------- #

_FAST = marker_sync.ControlValues(speed=2.0, min_speed=0.1, max_speed=3.0, profile="fast")
_GOOD_WIRE = {"speed": 2.0, "min": 0.1, "max": 3.0, "profile": "fast"}


def _peer_from(payload: dict[str, object]) -> PeerSelection:
    """The peer a raw beacon from station-B records, at station-A."""
    sync = _make_sync()
    beacon = {"type": "openfollow-markers", "kind": "heartbeat", "station_id": "station-B", "station_name": "B"}
    sync._handle_packet(json.dumps({**beacon, **payload}).encode("utf-8"))
    (peer,) = sync.get_peer_selections()
    return peer


class TestControlValuesOnTheWire:
    def test_values_round_trip_through_a_beacon(self) -> None:
        data = _build_beacon(
            kind="heartbeat",
            station_id="station-B",
            station_name="B",
            controlled_ids=[3, 4],
            viewer_ids=[3],
            entries=[],
            control_values={3: _FAST, 4: marker_sync.ControlValues(0.5, 0.2, 1.5, "off")},
        )
        sync = _make_sync()
        sync._handle_packet(data)
        (peer,) = sync.get_peer_selections()
        assert peer.control_values == {3: _FAST, 4: marker_sync.ControlValues(0.5, 0.2, 1.5, "off")}

    def test_speeds_are_rounded_on_the_wire(self) -> None:
        values = marker_sync.ControlValues(speed=0.1 + 0.2, min_speed=0.1, max_speed=3.0, profile="slow")
        assert values.to_wire() == {"speed": 0.3, "min": 0.1, "max": 3.0, "profile": "slow"}

    def test_a_beacon_without_values_leaves_the_key_out(self) -> None:
        data = _build_beacon(
            kind="heartbeat", station_id="s", station_name="n", controlled_ids=[1], viewer_ids=[], entries=[]
        )
        assert "control_values" not in json.loads(data)

    def test_a_beacon_from_a_version_without_the_values_still_records_the_selection(self) -> None:
        peer = _peer_from({"controlled_ids": [3], "viewer_ids": [3, 5], "entries": []})
        assert (peer.controlled_ids, peer.viewer_ids, peer.control_values) == ([3], [3, 5], {})

    @pytest.mark.parametrize("raw", [None, [1, 2], "fast", 3, True])
    def test_values_that_are_not_an_object_are_ignored(self, raw: object) -> None:
        peer = _peer_from({"controlled_ids": [3], "control_values": raw})
        assert (peer.controlled_ids, peer.control_values) == ([3], {})

    def test_values_for_a_marker_the_sender_does_not_control_are_ignored(self) -> None:
        peer = _peer_from(
            {"controlled_ids": [3], "viewer_ids": [4], "control_values": {"3": _GOOD_WIRE, "4": _GOOD_WIRE}}
        )
        assert peer.control_values == {3: _FAST}

    @pytest.mark.parametrize("key", ["abc", "-3", "3.0", " 3", "", "0", "\N{DEVANAGARI DIGIT THREE}", "3" * 5000])
    def test_a_key_that_is_not_a_controlled_marker_id_is_ignored(self, key: str) -> None:
        peer = _peer_from({"controlled_ids": [3], "control_values": {key: _GOOD_WIRE}})
        assert peer.control_values == {}

    @pytest.mark.parametrize("field_name", ["speed", "min", "max"])
    @pytest.mark.parametrize(
        "bad",
        [None, "abc", "2.0", True, False, [2.0], {"v": 2.0}],
        ids=["none", "abc", "numeric-string", "true", "false", "list", "object"],
    )
    def test_a_speed_of_the_wrong_type_drops_that_marker(self, field_name: str, bad: object) -> None:
        peer = _peer_from(
            {"controlled_ids": [3, 4], "control_values": {"3": {**_GOOD_WIRE, field_name: bad}, "4": _GOOD_WIRE}}
        )
        assert peer.control_values == {4: _FAST}

    @pytest.mark.parametrize("field_name", ["speed", "min", "max"])
    @pytest.mark.parametrize("bad", [-0.1, 1000.5, 1e308], ids=["negative", "over-cap", "huge"])
    def test_a_speed_out_of_range_drops_that_marker(self, field_name: str, bad: float) -> None:
        peer = _peer_from(
            {"controlled_ids": [3, 4], "control_values": {"3": {**_GOOD_WIRE, field_name: bad}, "4": _GOOD_WIRE}}
        )
        assert peer.control_values == {4: _FAST}

    @pytest.mark.parametrize("field_name", ["speed", "min", "max"])
    @pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
    def test_a_non_finite_speed_drops_that_marker(self, field_name: str, token: str) -> None:
        """Python's JSON reader accepts these tokens, so a crafted beacon can carry them."""
        good = json.dumps(_GOOD_WIRE)
        bad = json.dumps({**_GOOD_WIRE, field_name: 0.0}).replace(f'"{field_name}": 0.0', f'"{field_name}": {token}')
        sync = _make_sync()
        sync._handle_packet(
            (
                '{"type": "openfollow-markers", "station_id": "station-B", "controlled_ids": [3, 4], '
                f'"control_values": {{"3": {bad}, "4": {good}}}}}'
            ).encode()
        )
        (peer,) = sync.get_peer_selections()
        assert peer.control_values == {4: _FAST}

    def test_a_minimum_above_the_maximum_drops_that_marker(self) -> None:
        peer = _peer_from(
            {
                "controlled_ids": [3, 4],
                "control_values": {"3": {**_GOOD_WIRE, "min": 3.0, "max": 0.1}, "4": _GOOD_WIRE},
            }
        )
        assert peer.control_values == {4: _FAST}

    def test_a_station_with_one_fixed_speed_is_kept(self) -> None:
        peer = _peer_from({"controlled_ids": [3], "control_values": {"3": {**_GOOD_WIRE, "min": 2.0, "max": 2.0}}})
        assert (peer.control_values[3].min_speed, peer.control_values[3].max_speed) == (2.0, 2.0)

    @pytest.mark.parametrize("profile", ["Fast", "ultra", "", 3, None, True, ["fast"]])
    def test_an_unknown_profile_drops_that_marker(self, profile: object) -> None:
        peer = _peer_from(
            {"controlled_ids": [3, 4], "control_values": {"3": {**_GOOD_WIRE, "profile": profile}, "4": _GOOD_WIRE}}
        )
        assert peer.control_values == {4: _FAST}

    @pytest.mark.parametrize("missing", ["speed", "min", "max", "profile"])
    def test_a_missing_field_drops_that_marker(self, missing: str) -> None:
        partial = {k: v for k, v in _GOOD_WIRE.items() if k != missing}
        peer = _peer_from({"controlled_ids": [3, 4], "control_values": {"3": partial, "4": _GOOD_WIRE}})
        assert peer.control_values == {4: _FAST}

    @pytest.mark.parametrize("entry", [None, "fast", [2.0, 0.1, 3.0, "fast"], 2.0])
    def test_an_entry_that_is_not_an_object_drops_that_marker(self, entry: object) -> None:
        peer = _peer_from({"controlled_ids": [3, 4], "control_values": {"3": entry, "4": _GOOD_WIRE}})
        assert peer.control_values == {4: _FAST}

    def test_integral_speeds_and_the_limits_are_accepted(self) -> None:
        peer = _peer_from(
            {"controlled_ids": [3], "control_values": {"3": {"speed": 0, "min": 0, "max": 1000, "profile": "off"}}}
        )
        assert peer.control_values == {3: marker_sync.ControlValues(0.0, 0.0, 1000.0, "off")}

    def test_a_peer_silent_for_the_peer_timeout_drops_its_values_with_its_selection(self) -> None:
        sync = _make_sync()
        sync._handle_packet(
            _build_beacon(
                kind="heartbeat",
                station_id="station-B",
                station_name="B",
                controlled_ids=[3],
                viewer_ids=[],
                entries=[],
                control_values={3: _FAST},
            )
        )
        later = time.monotonic() + marker_sync.PEER_TIMEOUT + 0.5
        with patch.object(marker_sync.time, "monotonic", return_value=later):
            assert sync.get_peer_selections() == []


class TestControlValuesInTheEnvelope:
    def _fit(self, controlled: list[int], viewer: list[int], values: dict[int, marker_sync.ControlValues]):
        return marker_sync._fit_envelope(
            kind="heartbeat",
            station_id="c" * 32,
            station_name="station",
            controlled_ids=controlled,
            viewer_ids=viewer,
            control_values=values,
        )

    def test_values_fitting_the_budget_are_kept(self) -> None:
        values = dict.fromkeys(range(1, 9), _FAST)
        _, controlled, _, kept, trimmed = self._fit(list(range(1, 9)), list(range(1, 30)), values)
        assert (controlled, kept, trimmed) == (list(range(1, 9)), values, False)

    def test_values_for_a_marker_not_controlled_are_not_sent(self) -> None:
        _, _, _, kept, trimmed = self._fit([3], [4], {3: _FAST, 4: _FAST})
        assert (kept, trimmed) == ({3: _FAST}, False)

    def test_values_count_against_the_budget(self) -> None:
        controlled = list(range(1, 41))
        name, fitted, viewer, kept, trimmed = self._fit(controlled, [], dict.fromkeys(controlled, _FAST))
        assert trimmed
        shell = _build_beacon(
            kind="heartbeat",
            station_id="c" * 32,
            station_name=name,
            controlled_ids=fitted,
            viewer_ids=viewer,
            entries=[],
            control_values=kept,
        )
        assert _MAX_TX_PACKET - len(shell) >= marker_sync._MIN_ENTRY_BUDGET

    def test_values_go_before_any_controlled_id(self) -> None:
        controlled = list(range(1, 41))
        _, fitted, _, kept, _ = self._fit(controlled, [], dict.fromkeys(controlled, _FAST))
        assert fitted == controlled
        assert len(kept) < len(controlled)
        assert list(kept) == controlled[: len(kept)]

    def test_viewer_ids_outnumbering_the_controlled_ones_go_first(self) -> None:
        controlled = list(range(1, 9))
        _, fitted, viewer, kept, trimmed = self._fit(controlled, list(range(1, 400)), dict.fromkeys(controlled, _FAST))
        assert trimmed
        assert (fitted, kept) == (controlled, dict.fromkeys(controlled, _FAST))
        assert len(viewer) < 399

    def test_the_sent_beacon_carries_the_values(self) -> None:
        sync = _make_sync(selection_provider=lambda: ([3], [3]))
        sync.set_control_values({3: _FAST, 9: _FAST})
        sock = MagicMock()
        sync._send_packet(sock, kind="heartbeat", entries=[])
        decoded = _parse_beacon(sock.sendto.call_args[0][0])
        assert decoded is not None
        assert decoded["control_values"] == {"3": _GOOD_WIRE}


class TestControlValuesBeaconAtOnce:
    def test_a_change_makes_a_beacon_due_after_the_debounce(self) -> None:
        sync = _make_sync()
        with patch.object(marker_sync.time, "monotonic", return_value=100.0):
            sync.set_control_values({3: _FAST})
        assert sync._selection_due_at == pytest.approx(100.0 + DELTA_DEBOUNCE)

    def test_the_same_values_make_no_beacon_due(self) -> None:
        sync = _make_sync()
        sync.set_control_values({3: _FAST})
        sync._selection_due_at = None
        sync.set_control_values({3: marker_sync.ControlValues(2.0, 0.1, 3.0, "fast")})
        assert sync._selection_due_at is None

    def test_a_later_change_does_not_push_the_beacon_back(self) -> None:
        """A held speed button changes the values every tick; the beacon must still go out."""
        sync = _make_sync()
        with patch.object(marker_sync.time, "monotonic", return_value=100.0):
            sync.set_control_values({3: _FAST})
        with patch.object(marker_sync.time, "monotonic", return_value=100.2):
            sync.set_control_values({3: marker_sync.ControlValues(2.1, 0.1, 3.0, "fast")})
        assert sync._selection_due_at == pytest.approx(100.0 + DELTA_DEBOUNCE)

    def test_the_caller_cannot_change_the_handed_values_afterwards(self) -> None:
        sync = _make_sync()
        values = {3: _FAST}
        sync.set_control_values(values)
        values[4] = _FAST
        assert sync._control_values == {3: _FAST}

    def _run_one_iteration(self, sync: MarkerCatalogSync) -> list[dict]:
        sock = MagicMock()
        sock.sendto.side_effect = lambda _data, _addr: sync._stop_event.set()
        with patch.object(sync, "_open_tx_socket", return_value=sock):
            sync._send_loop()
        beacons = [_parse_beacon(c[0][0]) for c in sock.sendto.call_args_list]
        assert all(b is not None for b in beacons)
        return beacons  # type: ignore[return-value]

    def test_a_due_change_is_sent_as_an_entry_less_delta(self) -> None:
        cat = MarkerCatalog()
        cat.upsert(1, "Spot", "#ff0000", updated_at=1.0)
        sync = _make_sync(cat, selection_provider=lambda: ([3], [3]))
        sync.set_control_values({3: _FAST})
        sync._selection_due_at = time.monotonic() - 1
        # The first iteration sends the heartbeat after it.
        beacon = self._run_one_iteration(sync)[0]
        assert (beacon["kind"], beacon["entries"], beacon["control_values"]) == ("delta", [], {"3": _GOOD_WIRE})
        assert sync._selection_due_at is None

    def test_a_catalog_delta_due_at_the_same_time_carries_the_values(self) -> None:
        cat = MarkerCatalog()
        cat.upsert(1, "Spot", "#ff0000", updated_at=1.0)
        sync = _make_sync(cat, selection_provider=lambda: ([3], [3]))
        sync.set_control_values({3: _FAST})
        sync.request_delta([1])
        sync._selection_due_at = sync._delta_due_at = time.monotonic() - 1
        beacon, heartbeat = self._run_one_iteration(sync)
        assert heartbeat["kind"] == "heartbeat"
        assert beacon["kind"] == "delta"
        assert [e["id"] for e in beacon["entries"]] == [1]
        assert beacon["control_values"] == {"3": _GOOD_WIRE}

    def test_nothing_due_sends_only_the_heartbeat(self) -> None:
        sync = _make_sync(selection_provider=lambda: ([3], [3]))
        (beacon,) = self._run_one_iteration(sync)
        assert beacon["kind"] == "heartbeat"

    def test_the_loop_wakes_for_a_due_beacon_before_the_heartbeat(self) -> None:
        sync = _make_sync()
        waits: list[float] = []
        sock = MagicMock()

        def _wait(timeout: float) -> bool:
            waits.append(timeout)
            sync._stop_event.set()
            return True

        # The heartbeat goes first; then only a change due in 0.1 s should bound the wait.
        with patch.object(sync, "_open_tx_socket", return_value=sock), patch.object(sync._stop_event, "wait", _wait):
            sync._selection_due_at = time.monotonic() + 0.1
            sync._send_loop()
        assert waits and waits[0] <= 0.1 + 1e-3
