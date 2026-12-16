# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the marker catalog + selection HTTP endpoints.

Spins up a real :class:`ConfigWebServer` and feeds requests through
``urllib`` – same pattern as ``test_web_osc_bindings.py``. The catalog
is wired through a provider callback so each test can configure its
own catalog without sharing state across tests.
"""

from __future__ import annotations

import json
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.configuration import load_config, save_config, save_config_fields, save_park_changes
from openfollow.marker_catalog import MarkerCatalog
from openfollow.marker_catalog.sync import PeerSelection
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port

pytestmark = pytest.mark.integration


class _FakeSync:
    """Stand-in for MarkerCatalogSync – records delta requests and serves peers."""

    def __init__(self) -> None:
        self.delta_requests: list[list[int]] = []
        self.peers: list[PeerSelection] = []

    def request_delta(self, ids: list[int]) -> None:
        self.delta_requests.append(list(ids))

    def get_peer_selections(self) -> list[PeerSelection]:
        return list(self.peers)


@pytest.fixture
def live_server(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"
    catalog = MarkerCatalog()
    sync = _FakeSync()
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="OpenFollow test",
            marker_catalog_provider=lambda: catalog,
            marker_catalog_sync_provider=lambda: sync,
        )
    ) as (server, base):
        yield server, base, str(config_path), catalog, sync


@pytest.fixture
def live_server_with_outputs(tmp_path, monkeypatch):
    """A live server wired to a station whose outputs record each rename handed to them."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)
    catalog = MarkerCatalog()
    renamed: list[list[int]] = []
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(tmp_path / "config.toml"),
            host="127.0.0.1",
            port=port,
            system_name="OpenFollow test",
            marker_catalog_provider=lambda: catalog,
            marker_catalog_sync_provider=lambda: _FakeSync(),
            marker_rename_handler=renamed.append,
        )
    ) as (_server, base):
        yield base, catalog, renamed


class TestRenameReachesTheOutputs:
    """A rename saved on this station reaches its running outputs, as one from a peer does."""

    def test_a_saved_rename_is_handed_to_the_outputs(self, live_server_with_outputs) -> None:
        base, catalog, renamed = live_server_with_outputs
        catalog.upsert(1, "Lead", "#ff0000")
        status, _ = _request(base, "/api/markers/catalog/1", method="PUT", body={"name": "Spot", "color": "#ff0000"})
        assert status == 200
        assert renamed == [[1]]

    def test_outputs_that_fail_to_take_the_name_leave_the_save_standing(
        self, live_server_with_outputs, monkeypatch, caplog
    ) -> None:
        base, catalog, _renamed = live_server_with_outputs
        catalog.upsert(1, "Lead", "#ff0000")

        def _broken(self, ids):  # noqa: ANN001
            raise RuntimeError("server tearing down")

        monkeypatch.setattr(ConfigWebServer, "apply_marker_renames", _broken)
        status, body = _request(base, "/api/markers/catalog/1", method="PUT", body={"name": "Spot", "color": "#ff0000"})
        assert status == 200
        assert json.loads(body)["entry"]["name"] == "Spot"
        assert "did not take the new name" in caplog.text

    def test_the_rename_reaches_a_real_psn_server(self, tmp_path, monkeypatch) -> None:
        """Route, app and output, all real: the seam the station runs."""
        import types

        from openfollow.app import OpenFollowApp
        from openfollow.psn.server import PsnServer

        for cls in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
            monkeypatch.setattr(cls, "start", lambda self: None)
            monkeypatch.setattr(cls, "stop", lambda self: None)
        catalog = MarkerCatalog()
        catalog.upsert(1, "Lead", "#ff0000")
        from openfollow.configuration import marker_name_for_runtime

        app = types.SimpleNamespace(_controlled_ids=[1], _marker_catalog=catalog)
        psn = app._server = PsnServer(mcast_ip=None, name_of=lambda i: marker_name_for_runtime(app, i))
        psn.add_marker(1, "ignored")
        app._apply_catalog_names = types.MethodType(OpenFollowApp._apply_catalog_names, app)
        with live_on_free_port(
            lambda port: ConfigWebServer(
                config_path=str(tmp_path / "config.toml"),
                host="127.0.0.1",
                port=port,
                system_name="OpenFollow test",
                marker_catalog_provider=lambda: catalog,
                marker_rename_handler=app._apply_catalog_names,
            )
        ) as (_server, base):
            status, _ = _request(
                base, "/api/markers/catalog/1", method="PUT", body={"name": "Spot", "color": "#ff0000"}
            )
        assert status == 200
        assert psn.get_marker(1).name == "Spot"

    def test_a_rename_that_failed_to_save_is_not(self, live_server_with_outputs, monkeypatch) -> None:
        from openfollow.web import routes as routes_module

        base, catalog, renamed = live_server_with_outputs
        catalog.upsert(1, "Lead", "#ff0000")

        def boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr(routes_module, "save_catalog", boom)
        status, _ = _request(base, "/api/markers/catalog/1", method="PUT", body={"name": "Spot", "color": "#ff0000"})
        assert status == 500
        assert renamed == []


def _request(base: str, path: str, method: str = "GET", body: dict | None = None):
    url = base + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


class TestCatalogEndpoints:
    def test_get_empty_catalog(self, live_server) -> None:
        _, base, _, _, _ = live_server
        status, body = _request(base, "/api/markers/catalog")
        assert status == 200
        data = json.loads(body)
        assert data["entries"] == []
        assert data["this_station"]["station_name"]
        assert data["peer_selections"] == []
        assert data["next_free_id"] == 1

    def test_put_creates_entry_and_requests_delta(self, live_server) -> None:
        _, base, _, catalog, sync = live_server
        status, body = _request(
            base,
            "/api/markers/catalog/1",
            method="PUT",
            body={"name": "Spot 1", "color": "#ff0000"},
        )
        assert status == 200
        assert catalog.get(1) is not None
        assert catalog.get(1).name == "Spot 1"
        assert sync.delta_requests == [[1]]

    def test_put_caps_an_overlong_name(self, live_server) -> None:
        """An over-length name is truncated on save and the truncated value is
        echoed back, so the UI can't show a name peers will never receive."""
        _, base, _, catalog, _ = live_server
        status, body = _request(
            base,
            "/api/markers/catalog/5",
            method="PUT",
            body={"name": "N" * 300, "color": "#ff0000"},
        )
        assert status == 200
        entry = catalog.get(5)
        assert entry is not None
        assert entry.name == "N" * 64
        assert json.loads(body)["entry"]["name"] == "N" * 64

    def test_put_id_zero_rejected(self, live_server) -> None:
        _, base, _, _, _ = live_server
        status, _ = _request(
            base,
            "/api/markers/catalog/0",
            method="PUT",
            body={"name": "X", "color": "#ff0000"},
        )
        assert status == 400

    def test_delete_tombstones(self, live_server) -> None:
        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "Spot", "#ff0000")
        status, _ = _request(base, "/api/markers/catalog/1", method="DELETE")
        assert status == 200
        assert catalog.get(1) is None
        assert catalog.get_any(1) is not None
        assert catalog.get_any(1).tombstone is True

    def test_delete_unknown_id_returns_404(self, live_server) -> None:
        _, base, _, _, _ = live_server
        status, _ = _request(base, "/api/markers/catalog/99", method="DELETE")
        assert status == 404

    def test_delete_prunes_id_from_selection(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        catalog.upsert(1, "Keep", "#ff0000")
        catalog.upsert(2, "Drop", "#00ff00")
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [1, 2], "viewer_ids": [2]},
        )
        assert status == 200
        _request(base, "/api/markers/prediction/2", method="PUT", body={"horizon_ms": 500})
        status, _ = _request(base, "/api/markers/catalog/2", method="DELETE")
        assert status == 200
        cfg = load_config(cfg_path)
        # Deleted id pruned from both selection lists and the predictions; the survivor stays, viewed.
        assert cfg.controlled_marker_ids == [1]
        assert cfg.viewer_marker_ids == [1]
        assert cfg.marker_prediction_ms == {}
        assert catalog.get(2) is None
        assert catalog.get(1) is not None

    def test_delete_succeeds_when_selection_persist_fails(
        self,
        live_server,
        monkeypatch,
    ) -> None:
        """The selection prune is best-effort: if ``save_config`` fails
        (read-only fs / disk full), the delete still returns 200 – the
        catalog tombstone is the authoritative delete and the startup
        prune reconciles the selection on the next restart."""
        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "Spot", "#ff0000")
        # Seed the selection while writes still work, then break them.
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [1], "viewer_ids": []},
        )
        assert status == 200

        def boom(*_a, **_k):
            raise OSError("read-only fs")

        monkeypatch.setattr("openfollow.web.routes.save_config", boom)
        status, _ = _request(base, "/api/markers/catalog/1", method="DELETE")
        assert status == 200
        assert catalog.get(1) is None
        assert catalog.get_any(1).tombstone is True

    def test_put_rolls_back_in_memory_on_persist_failure(
        self,
        live_server,
        monkeypatch,
    ) -> None:
        """If ``save_catalog`` raises (disk full, fs read-only, permission
        denied), the handler returns 500. Without rollback the
        in-memory ``upsert`` already mutated state, so the UI / poll
        responses would show the change despite the operator seeing
        the error – and the value would never make it to peers via
        ``request_delta`` either. Roll back the in-memory entry so the
        catalog stays consistent with the on-disk snapshot the
        operator's last successful save left behind."""
        from openfollow.web import routes as routes_module

        _, base, _, catalog, sync = live_server
        catalog.upsert(1, "Original", "#ff0000")

        def boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr(routes_module, "save_catalog", boom)
        status, _ = _request(
            base,
            "/api/markers/catalog/1",
            method="PUT",
            body={"name": "Changed", "color": "#00ff00"},
        )
        assert status == 500
        # In-memory entry restored to its pre-upsert state.
        entry = catalog.get(1)
        assert entry is not None
        assert entry.name == "Original"
        assert entry.color == "#ff0000"
        # No delta beacon sent for a write that never persisted.
        assert sync.delta_requests == []

    def test_put_rolls_back_create_on_persist_failure(
        self,
        live_server,
        monkeypatch,
    ) -> None:
        """Same rollback as above, fresh-create variant: the entry
        didn't exist before, so rollback means removing it entirely
        (not restoring a non-existent previous version)."""
        from openfollow.web import routes as routes_module

        _, base, _, catalog, _ = live_server

        def boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr(routes_module, "save_catalog", boom)
        status, _ = _request(
            base,
            "/api/markers/catalog/7",
            method="PUT",
            body={"name": "New", "color": "#0000ff"},
        )
        assert status == 500
        # The would-be-new entry is gone – neither live nor
        # tombstoned. ``get_any`` covers both.
        assert catalog.get_any(7) is None

    def test_put_skips_rollback_when_peer_merges_during_save(
        self,
        live_server,
        monkeypatch,
    ) -> None:
        import time

        from openfollow.marker_catalog import MarkerEntry
        from openfollow.web import routes as routes_module

        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "Original", "#ff0000")

        def boom_with_peer_merge(catalog_arg, _path):
            # Mid-save peer race: a newer remote entry merges into the
            # catalog before save_catalog raises. ``catalog_arg`` is
            # the same MarkerCatalog instance the route handler passed.
            # Higher version than the local edit -> the peer write wins.
            local_version = catalog_arg.get_any(1).version
            peer = MarkerEntry(
                id=1,
                name="From peer",
                color="#0000ff",
                updated_at=time.time() + 10.0,
                tombstone=False,
                version=local_version + 1,
            )
            catalog_arg.merge_entry(peer)
            raise OSError("disk full")

        monkeypatch.setattr(routes_module, "save_catalog", boom_with_peer_merge)
        status, _ = _request(
            base,
            "/api/markers/catalog/1",
            method="PUT",
            body={"name": "Local change", "color": "#00ff00"},
        )
        assert status == 500
        # Rollback was SKIPPED – peer's newer state still in place.
        entry = catalog.get(1)
        assert entry is not None
        assert entry.name == "From peer"
        assert entry.color == "#0000ff"

    def test_delete_rolls_back_in_memory_on_persist_failure(
        self,
        live_server,
        monkeypatch,
    ) -> None:
        """Same rollback shape for DELETE: if ``save_catalog`` fails
        after ``catalog.delete()`` has already installed the tombstone
        in memory, restore the live entry so the UI / poll responses
        don't show the marker disappeared. Without the rollback the
        operator sees the marker gone while the disk snapshot still
        has it."""
        from openfollow.web import routes as routes_module

        _, base, _, catalog, sync = live_server
        catalog.upsert(1, "Spot", "#ff0000")

        def boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr(routes_module, "save_catalog", boom)
        status, _ = _request(base, "/api/markers/catalog/1", method="DELETE")
        assert status == 500
        # Live entry restored; no tombstone left over.
        entry = catalog.get(1)
        assert entry is not None
        assert entry.name == "Spot"
        assert entry.tombstone is False
        # No delta beacon for a delete that never persisted.
        assert sync.delta_requests == []

    def test_delete_skips_rollback_when_peer_merges_during_save(
        self,
        live_server,
        monkeypatch,
    ) -> None:
        import time

        from openfollow.marker_catalog import MarkerEntry
        from openfollow.web import routes as routes_module

        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "Spot", "#ff0000")

        def boom_with_peer_merge(catalog_arg, _path):
            # Peer broadcasts a newer live entry while our save_catalog
            # is in flight. ``merge_entry`` replaces our local tombstone
            # because the remote ``version`` is higher.
            local_version = catalog_arg.get_any(1).version
            peer = MarkerEntry(
                id=1,
                name="Revived by peer",
                color="#0000ff",
                updated_at=time.time() + 10.0,
                tombstone=False,
                version=local_version + 1,
            )
            catalog_arg.merge_entry(peer)
            raise OSError("disk full")

        monkeypatch.setattr(routes_module, "save_catalog", boom_with_peer_merge)
        status, _ = _request(base, "/api/markers/catalog/1", method="DELETE")
        assert status == 500
        # Rollback skipped: the peer's live entry survives, not our
        # would-be-tombstoned-then-restored "Spot".
        entry = catalog.get(1)
        assert entry is not None
        assert entry.name == "Revived by peer"
        assert entry.tombstone is False


class TestSelectionEndpoint:
    def test_persists_selection(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        catalog.upsert(1, "A", "#ff0000")
        catalog.upsert(2, "B", "#00ff00")
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [1, 2], "viewer_ids": [1]},
        )
        assert status == 200
        cfg = load_config(cfg_path)
        assert cfg.controlled_marker_ids == [1, 2]
        assert cfg.viewer_marker_ids == [1, 2]

    def test_unknown_id_rejected(self, live_server) -> None:
        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "A", "#ff0000")
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [99], "viewer_ids": []},
        )
        assert status == 400

    def test_zero_id_rejected(self, live_server) -> None:
        _, base, _, _, _ = live_server
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [0], "viewer_ids": []},
        )
        assert status == 400

    def test_duplicates_collapsed_before_persist(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        catalog.upsert(1, "A", "#ff0000")
        catalog.upsert(2, "B", "#00ff00")
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [1, 1, 2, 1], "viewer_ids": [2, 2]},
        )
        assert status == 200
        cfg = load_config(cfg_path)
        assert cfg.controlled_marker_ids == [1, 2]
        assert cfg.viewer_marker_ids == [2, 1]

    def test_a_newly_controlled_marker_takes_the_next_slot(self, live_server) -> None:
        """Controller slots follow ``controlled_marker_ids`` (C1 = first): markers already
        controlled keep their place and a new one appends, whatever order the table posts."""
        _, base, cfg_path, catalog, _ = live_server
        for mid in (3, 5, 7):
            catalog.upsert(mid, f"M{mid}", "#ff0000")
        cfg = load_config(cfg_path)
        cfg.controlled_marker_ids = [7, 5]
        cfg.viewer_marker_ids = [5, 7, 3]
        save_config(cfg, cfg_path)
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [3, 5, 7], "viewer_ids": [3, 5, 7]},
        )
        assert status == 200
        cfg = load_config(cfg_path)
        assert cfg.controlled_marker_ids == [7, 5, 3]
        assert cfg.viewer_marker_ids == [5, 7, 3]

    def test_releasing_a_marker_keeps_the_others_in_order(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        for mid in (3, 5, 7):
            catalog.upsert(mid, f"M{mid}", "#ff0000")
        cfg = load_config(cfg_path)
        cfg.controlled_marker_ids = [7, 5, 3]
        save_config(cfg, cfg_path)
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [3, 7], "viewer_ids": [3, 5, 7]},
        )
        assert status == 200
        assert load_config(cfg_path).controlled_marker_ids == [7, 3]

    def test_a_controlled_marker_is_saved_as_viewed(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        catalog.upsert(2, "B", "#00ff00")
        status, _ = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [2], "viewer_ids": []},
        )
        assert status == 200
        # Read the file as written: loading it would apply the rule again and hide a route that skipped it.
        saved = tomllib.loads(Path(cfg_path).read_text(encoding="utf-8"))
        assert saved["controlled_marker_ids"] == [2]
        assert saved["viewer_marker_ids"] == [2]


class TestParkedSelection:
    def _post(self, base: str, body: dict) -> int:
        status, _ = _request(base, "/api/markers/selection", method="POST", body=body)
        return status

    def _catalog(self, catalog: MarkerCatalog) -> None:
        for mid in (1, 2, 3):
            catalog.upsert(mid, f"M{mid}", "#ff0000")

    def _parked(self, cfg_path: str) -> list[int]:
        return tomllib.loads(Path(cfg_path).read_text(encoding="utf-8"))["parked_marker_ids"]

    def test_a_p_click_parks_and_unparks_exactly_that_row(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._catalog(catalog)
        assert self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": [], "park": {"2": True}}) == 200
        assert self._parked(cfg_path) == [2]
        assert self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": [], "park": {"3": True}}) == 200
        assert self._parked(cfg_path) == [2, 3]
        assert self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": [], "park": {"2": False}}) == 200
        assert self._parked(cfg_path) == [3]
        _, body = _request(base, "/api/markers/catalog")
        assert json.loads(body)["this_station"]["parked_ids"] == [3]

    def test_an_osc_park_survives_an_unrelated_selection_save(self, live_server) -> None:
        """The frame thread saves an OSC park on its own; a page that has not seen it yet must not undo it."""
        _, base, cfg_path, catalog, _ = live_server
        self._catalog(catalog)
        self._post(base, {"controlled_ids": [1, 2], "viewer_ids": []})
        running = load_config(cfg_path)
        running.parked_marker_ids = [2]
        save_config_fields(running, cfg_path, ("parked_marker_ids",))
        assert self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": [], "park": {}}) == 200
        assert self._parked(cfg_path) == [2]
        assert self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": [], "park": {"1": True}}) == 200
        assert self._parked(cfg_path) == [2, 1]

    def test_a_p_click_survives_an_osc_park_saved_from_a_stale_running_config(self, live_server) -> None:
        """The frame thread's config lags the file by up to a reload poll; its save must build on the file."""
        _, base, cfg_path, catalog, _ = live_server
        self._catalog(catalog)
        self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": []})
        running = load_config(cfg_path)
        assert self._post(base, {"controlled_ids": [1, 2, 3], "viewer_ids": [], "park": {"2": True}}) == 200
        assert save_park_changes(running, cfg_path, {3: True}) is True
        assert self._parked(cfg_path) == [2, 3]

    def test_only_a_controlled_marker_stays_parked(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._catalog(catalog)
        body = {"controlled_ids": [1, 2], "viewer_ids": [3], "park": {"1": True, "2": True, "3": True}}
        assert self._post(base, body) == 200
        assert self._parked(cfg_path) == [1, 2]
        assert self._post(base, {"controlled_ids": [1], "viewer_ids": [2, 3]}) == 200
        assert self._parked(cfg_path) == [1]

    @pytest.mark.parametrize(
        "park",
        [
            "2",
            None,
            True,
            [2],
            {"2": 1},
            {"2": "true"},
            {"2": None},
            {"x": True},
            {"0": True},
            {"99": True},
            {"-1": True},
        ],
    )
    def test_a_malformed_park_change_is_rejected(self, live_server, park: object) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._catalog(catalog)
        assert self._post(base, {"controlled_ids": [1, 2], "viewer_ids": [], "park": park}) == 400
        assert load_config(cfg_path).parked_marker_ids == []

    def test_deleting_a_parked_marker_drops_its_park(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._catalog(catalog)
        self._post(base, {"controlled_ids": [1, 2], "viewer_ids": [], "park": {"1": True, "2": True}})
        status, _ = _request(base, "/api/markers/catalog/2", method="DELETE")
        assert status == 200
        assert self._parked(cfg_path) == [1]


class TestCatalogPolling:
    def test_peer_selections_surface_in_payload(self, live_server) -> None:
        _, base, _, catalog, sync = live_server
        catalog.upsert(1, "A", "#ff0000")
        sync.peers.append(
            PeerSelection(
                station_id="peer-x",
                station_name="OpenFollow bright-fox",
                controlled_ids=[1],
                viewer_ids=[1],
                last_seen=time.time(),
            )
        )
        status, body = _request(base, "/api/markers/catalog")
        assert status == 200
        data = json.loads(body)
        peers = data["peer_selections"]
        assert len(peers) == 1
        assert peers[0]["station_id"] == "peer-x"
        assert peers[0]["controlled_ids"] == [1]


@pytest.fixture
def live_server_with_stats(tmp_path, monkeypatch):
    """A server whose runtime stats the test sets, as the frame loop publishes them."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)
    catalog = MarkerCatalog()
    sync = _FakeSync()
    stats: dict = {}
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(tmp_path / "config.toml"),
            host="127.0.0.1",
            port=port,
            system_name="OpenFollow test",
            marker_catalog_provider=lambda: catalog,
            marker_catalog_sync_provider=lambda: sync,
            runtime_stats_provider=lambda: stats,
        )
    ) as (_server, base):
        yield base, catalog, sync, stats


class TestCatalogConflicts:
    """The table flags the conflicts the runtime decided, never a count of its own."""

    def test_the_runtimes_conflicts_reach_the_table(self, live_server_with_stats) -> None:
        base, catalog, _, stats = live_server_with_stats
        catalog.upsert(3, "Lead", "#ff0000")
        conflict = {"marker_id": 3, "stations": ["Stage Left"], "this_station": True}
        stats["marker_conflicts"] = [conflict]
        status, body = _request(base, "/api/markers/catalog")
        assert status == 200
        assert json.loads(body)["marker_conflicts"] == [conflict]

    def test_a_shared_marker_the_runtime_has_not_flagged_is_no_conflict(self, live_server_with_stats) -> None:
        """A peer's beacon alone does not make a conflict here: the runtime's publish decides it."""
        base, catalog, sync, stats = live_server_with_stats
        catalog.upsert(1, "A", "#ff0000")
        sync.peers.append(
            PeerSelection(station_id="peer-x", station_name="Stage Left", controlled_ids=[1], last_seen=time.time())
        )
        stats["marker_conflicts"] = []
        _, body = _request(base, "/api/markers/catalog")
        assert json.loads(body)["marker_conflicts"] == []

    @pytest.mark.parametrize("published", [{}, {"marker_conflicts": None}], ids=["no-stats", "null"])
    def test_no_published_decision_reads_as_no_conflict(self, live_server_with_stats, published) -> None:
        base, catalog, _, stats = live_server_with_stats
        catalog.upsert(1, "A", "#ff0000")
        stats.update(published)
        _, body = _request(base, "/api/markers/catalog")
        assert json.loads(body)["marker_conflicts"] == []


class TestMarkersPageRetired:
    def test_standalone_route_returns_404(self, live_server) -> None:
        """The standalone ``/markers`` page was retired in favour of
        the inline catalog renderer inside the Markers & Zones tab on
        ``/``. Pinned so a regression can't quietly resurrect it."""
        _, base, _, _, _ = live_server
        status, _ = _request(base, "/markers")
        assert status == 404


@pytest.fixture
def live_server_no_providers(tmp_path, monkeypatch):
    """Server with marker_catalog/sync providers absent – exercises None branches."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="OpenFollow test",
        )
    ) as (server, base):
        yield server, base, str(config_path)


class TestCatalogUnavailable:
    """Cover the catalog=None / sync=None branches in routes.py."""

    def test_get_returns_empty_when_catalog_absent(self, live_server_no_providers) -> None:
        _, base, _ = live_server_no_providers
        status, body = _request(base, "/api/markers/catalog")
        assert status == 200
        data = json.loads(body)
        assert data["entries"] == []
        assert data["peer_selections"] == []
        assert data["marker_conflicts"] == []
        assert data["this_station"]["parked_ids"] == []
        assert "next_free_id" not in data

    def test_put_503_when_catalog_absent(self, live_server_no_providers) -> None:
        _, base, _ = live_server_no_providers
        status, body = _request(
            base,
            "/api/markers/catalog/1",
            method="PUT",
            body={"name": "X", "color": "#ffffff"},
        )
        assert status == 503
        assert "catalog unavailable" in body

    def test_delete_503_when_catalog_absent(self, live_server_no_providers) -> None:
        _, base, _ = live_server_no_providers
        status, body = _request(base, "/api/markers/catalog/1", method="DELETE")
        assert status == 503
        assert "catalog unavailable" in body

    def test_selection_503_when_catalog_absent(self, live_server_no_providers) -> None:
        _, base, _ = live_server_no_providers
        status, body = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [], "viewer_ids": []},
        )
        assert status == 503


@pytest.fixture
def live_server_no_sync(tmp_path, monkeypatch):
    """Server with catalog provider but no sync provider – exercises sync=None branches."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"
    catalog = MarkerCatalog()
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="OpenFollow test",
            marker_catalog_provider=lambda: catalog,
        )
    ) as (server, base):
        yield server, base, str(config_path), catalog


class TestSyncUnavailable:
    """Sync=None branches in GET/PUT/DELETE."""

    def test_get_omits_peer_selections_when_sync_absent(self, live_server_no_sync) -> None:
        _, base, _, catalog = live_server_no_sync
        catalog.upsert(1, "A", "#ff0000")
        status, body = _request(base, "/api/markers/catalog")
        assert status == 200
        data = json.loads(body)
        assert data["peer_selections"] == []
        assert len(data["entries"]) == 1

    def test_put_skips_delta_request_when_sync_absent(self, live_server_no_sync) -> None:
        _, base, _, catalog = live_server_no_sync
        status, _ = _request(
            base,
            "/api/markers/catalog/2",
            method="PUT",
            body={"name": "B", "color": "#00ff00"},
        )
        assert status == 200
        assert catalog.get(2) is not None

    def test_delete_skips_delta_request_when_sync_absent(self, live_server_no_sync) -> None:
        _, base, _, catalog = live_server_no_sync
        catalog.upsert(3, "C", "#0000ff")
        status, _ = _request(base, "/api/markers/catalog/3", method="DELETE")
        assert status == 200
        assert catalog.get(3) is None


class TestBadJsonBodies:
    def test_put_invalid_json(self, live_server) -> None:
        _, base, _, _, _ = live_server
        url = base + "/api/markers/catalog/1"
        req = urllib.request.Request(
            url,
            data=b"[1,2,3]",  # list, not dict
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status, body = resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read().decode("utf-8")
        assert status == 400
        assert "Invalid JSON body" in body

    def test_put_coerces_non_string_name_and_color(self, live_server) -> None:
        _, base, _, catalog, _ = live_server
        status, _ = _request(
            base,
            "/api/markers/catalog/5",
            method="PUT",
            body={"name": 123, "color": ["not", "a", "string"]},
        )
        assert status == 200
        entry = catalog.get(5)
        assert entry is not None
        assert entry.name == ""
        assert entry.color == "#ffffff"

    def test_selection_invalid_json_body(self, live_server) -> None:
        _, base, _, _, _ = live_server
        url = base + "/api/markers/selection"
        req = urllib.request.Request(
            url,
            data=b'"a string, not a dict"',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        assert status == 400

    def test_selection_non_list_field_rejected(self, live_server) -> None:
        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "A", "#ff0000")
        status, body = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": "not-a-list", "viewer_ids": []},
        )
        assert status == 400
        assert "invalid id list" in body

    def test_selection_bool_value_rejected(self, live_server) -> None:
        _, base, _, catalog, _ = live_server
        catalog.upsert(1, "A", "#ff0000")
        status, body = _request(
            base,
            "/api/markers/selection",
            method="POST",
            body={"controlled_ids": [True], "viewer_ids": []},
        )
        assert status == 400
        assert "invalid id list" in body


class TestDeleteIdValidation:
    def test_delete_id_zero_rejected(self, live_server) -> None:
        _, base, _, _, _ = live_server
        status, body = _request(base, "/api/markers/catalog/0", method="DELETE")
        assert status == 400
        assert "marker id must be >= 1" in body


@pytest.fixture
def live_server_bad_catalog_path(tmp_path, monkeypatch):
    """Server whose config points markers_catalog_path at a non-existent dir."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    from openfollow.configuration import load_config, save_config

    config_path = tmp_path / "config.toml"
    cfg = load_config(str(config_path))
    cfg.markers_catalog_path = str(tmp_path / "does-not-exist-dir" / "markers.toml")
    save_config(cfg, str(config_path))

    catalog = MarkerCatalog()
    sync = _FakeSync()
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="OpenFollow test",
            marker_catalog_provider=lambda: catalog,
            marker_catalog_sync_provider=lambda: sync,
        )
    ) as (server, base):
        yield server, base, str(config_path), catalog, sync


class TestCatalogPersistenceFailure:
    """OSError branches in PUT/DELETE when save_catalog raises."""

    def test_put_returns_500_on_disk_error(self, live_server_bad_catalog_path) -> None:
        _, base, _, _, _ = live_server_bad_catalog_path
        status, body = _request(
            base,
            "/api/markers/catalog/7",
            method="PUT",
            body={"name": "Z", "color": "#ffffff"},
        )
        assert status == 500
        assert "could not persist catalog" in body

    def test_delete_returns_500_on_disk_error(self, live_server_bad_catalog_path) -> None:
        _, base, _, catalog, _ = live_server_bad_catalog_path
        catalog.upsert(8, "Z", "#ffffff")
        status, body = _request(base, "/api/markers/catalog/8", method="DELETE")
        assert status == 500
        assert "could not persist catalog" in body


class TestResolveMarkerCatalogPath:
    def test_absolute_path_passes_through(self, tmp_path) -> None:
        from openfollow.web.routes import _resolve_marker_catalog_path

        abs_path = str(tmp_path / "markers.toml")
        out = _resolve_marker_catalog_path("/etc/openfollow/config.toml", abs_path)
        assert out == abs_path

    def test_relative_path_joins_to_config_parent(self) -> None:
        from openfollow.web.routes import _resolve_marker_catalog_path

        out = _resolve_marker_catalog_path("/etc/openfollow/config.toml", "markers.toml")
        assert out == "/etc/openfollow/markers.toml"


class TestPredictionReturnEndpoint:
    """The station-wide output prediction return time."""

    @pytest.mark.parametrize("return_ms", [0, 750, 2000])
    def test_a_return_time_is_saved_and_read_back(self, live_server, return_ms: int) -> None:
        _, base, cfg_path, _, _ = live_server
        status, _ = _request(base, "/api/markers/prediction-return", method="PUT", body={"return_ms": return_ms})
        assert status == 200
        assert load_config(cfg_path).marker.prediction_return_ms == return_ms
        _, body = _request(base, "/api/config/movement")
        assert json.loads(body)["prediction_return_ms"] == return_ms

    @pytest.mark.parametrize("return_ms", [-1, 2001, 99999])
    def test_an_out_of_range_return_time_is_refused(self, live_server, return_ms: int) -> None:
        _, base, cfg_path, _, _ = live_server
        status, body = _request(base, "/api/markers/prediction-return", method="PUT", body={"return_ms": return_ms})
        assert status == 400
        assert "0 to 2000" in json.loads(body)["error"]
        assert load_config(cfg_path).marker.prediction_return_ms == 400

    @pytest.mark.parametrize("return_ms", [None, "abc", "300", True, 12.5, [300]])
    def test_a_wrong_type_return_time_is_refused(self, live_server, return_ms: object) -> None:
        _, base, cfg_path, _, _ = live_server
        status, _ = _request(base, "/api/markers/prediction-return", method="PUT", body={"return_ms": return_ms})
        assert status == 400
        assert load_config(cfg_path).marker.prediction_return_ms == 400

    @pytest.mark.parametrize("body", [[], "x", {}, {"return": 300}])
    def test_a_malformed_body_is_refused(self, live_server, body: object) -> None:
        _, base, _, _, _ = live_server
        status, _ = _request(base, "/api/markers/prediction-return", method="PUT", body=body)  # type: ignore[arg-type]
        assert status == 400


class TestOutputPredictionEndpoint:
    """The station-wide output prediction every marker without its own follows."""

    @pytest.mark.parametrize("prediction_ms", [0, 150, 1000])
    def test_a_prediction_is_saved_and_read_back(self, live_server, prediction_ms: int) -> None:
        _, base, cfg_path, _, _ = live_server
        status, _ = _request(
            base, "/api/markers/output-prediction", method="PUT", body={"prediction_ms": prediction_ms}
        )
        assert status == 200
        assert load_config(cfg_path).marker.prediction_ms == prediction_ms
        _, body = _request(base, "/api/config/movement")
        assert json.loads(body)["prediction_ms"] == prediction_ms

    @pytest.mark.parametrize("prediction_ms", [-1, 1001, 99999])
    def test_an_out_of_range_prediction_is_refused(self, live_server, prediction_ms: int) -> None:
        _, base, cfg_path, _, _ = live_server
        status, body = _request(
            base, "/api/markers/output-prediction", method="PUT", body={"prediction_ms": prediction_ms}
        )
        assert status == 400
        assert "0 to 1000" in json.loads(body)["error"]
        assert load_config(cfg_path).marker.prediction_ms == 0

    @pytest.mark.parametrize("prediction_ms", [None, "abc", "300", True, 12.5, [300]])
    def test_a_wrong_type_prediction_is_refused(self, live_server, prediction_ms: object) -> None:
        _, base, cfg_path, _, _ = live_server
        status, _ = _request(
            base, "/api/markers/output-prediction", method="PUT", body={"prediction_ms": prediction_ms}
        )
        assert status == 400
        assert load_config(cfg_path).marker.prediction_ms == 0

    @pytest.mark.parametrize("body", [[], "x", {}, {"prediction": 300}])
    def test_a_malformed_body_is_refused(self, live_server, body: object) -> None:
        _, base, _, _, _ = live_server
        status, _ = _request(base, "/api/markers/output-prediction", method="PUT", body=body)  # type: ignore[arg-type]
        assert status == 400


class TestOutputSmoothingEndpoint:
    """The station-wide output smoothing."""

    @pytest.mark.parametrize("smoothing_ms", [0, 300, 1000])
    def test_a_smoothing_is_saved_and_read_back(self, live_server, smoothing_ms: int) -> None:
        _, base, cfg_path, _, _ = live_server
        status, _ = _request(base, "/api/markers/output-smoothing", method="PUT", body={"smoothing_ms": smoothing_ms})
        assert status == 200
        assert load_config(cfg_path).marker.output_smoothing_ms == smoothing_ms
        _, body = _request(base, "/api/config/movement")
        assert json.loads(body)["output_smoothing_ms"] == smoothing_ms

    @pytest.mark.parametrize("smoothing_ms", [-1, 1001, 99999])
    def test_an_out_of_range_smoothing_is_refused(self, live_server, smoothing_ms: int) -> None:
        _, base, cfg_path, _, _ = live_server
        status, body = _request(
            base, "/api/markers/output-smoothing", method="PUT", body={"smoothing_ms": smoothing_ms}
        )
        assert status == 400
        assert "0 to 1000" in json.loads(body)["error"]
        assert load_config(cfg_path).marker.output_smoothing_ms == 0

    @pytest.mark.parametrize("smoothing_ms", [None, "abc", "300", True, 12.5, [300]])
    def test_a_wrong_type_smoothing_is_refused(self, live_server, smoothing_ms: object) -> None:
        _, base, cfg_path, _, _ = live_server
        status, _ = _request(base, "/api/markers/output-smoothing", method="PUT", body={"smoothing_ms": smoothing_ms})
        assert status == 400
        assert load_config(cfg_path).marker.output_smoothing_ms == 0

    @pytest.mark.parametrize("body", [[], "x", {}, {"smoothing": 300}])
    def test_a_malformed_body_is_refused(self, live_server, body: object) -> None:
        _, base, _, _, _ = live_server
        status, _ = _request(base, "/api/markers/output-smoothing", method="PUT", body=body)  # type: ignore[arg-type]
        assert status == 400


class TestPredictionEndpoint:
    """The catalog table's Prediction (ms) column: one controlled marker's output prediction horizon."""

    @staticmethod
    def _control(base: str, catalog: MarkerCatalog, *ids: int) -> None:
        for mid in ids:
            catalog.upsert(mid, f"M{mid}", "#ff0000")
        status, _ = _request(
            base, "/api/markers/selection", method="POST", body={"controlled_ids": list(ids), "viewer_ids": list(ids)}
        )
        assert status == 200

    def test_a_prediction_is_saved_and_listed_by_the_catalog(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._control(base, catalog, 1, 2)
        status, _ = _request(base, "/api/markers/prediction/2", method="PUT", body={"horizon_ms": 450})
        assert status == 200
        assert load_config(cfg_path).marker_prediction_ms == {2: 450}
        _, body = _request(base, "/api/markers/catalog")
        assert json.loads(body)["this_station"]["prediction_ms"] == {"2": 450}

    def test_zero_turns_the_prediction_off_and_null_follows_the_station(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._control(base, catalog, 1)
        _request(base, "/api/markers/prediction/1", method="PUT", body={"horizon_ms": 300})
        status, _ = _request(base, "/api/markers/prediction/1", method="PUT", body={"horizon_ms": 0})
        assert status == 200
        assert load_config(cfg_path).marker_prediction_ms == {1: 0}
        _, body = _request(base, "/api/markers/catalog")
        assert json.loads(body)["this_station"]["prediction_ms"] == {"1": 0}
        status, _ = _request(base, "/api/markers/prediction/1", method="PUT", body={"horizon_ms": None})
        assert status == 200
        assert load_config(cfg_path).marker_prediction_ms == {}

    def test_the_catalog_lists_the_station_prediction(self, live_server) -> None:
        _, base, _, _, _ = live_server
        _request(base, "/api/markers/output-prediction", method="PUT", body={"prediction_ms": 120})
        _, body = _request(base, "/api/markers/catalog")
        assert json.loads(body)["this_station"]["prediction_default_ms"] == 120

    @pytest.mark.parametrize("horizon", [-1, 1001, 99999])
    def test_an_out_of_range_prediction_is_refused(self, live_server, horizon: int) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._control(base, catalog, 1)
        status, body = _request(base, "/api/markers/prediction/1", method="PUT", body={"horizon_ms": horizon})
        assert status == 400
        assert "0 to 1000" in json.loads(body)["error"]
        assert load_config(cfg_path).marker_prediction_ms == {}

    @pytest.mark.parametrize("horizon", ["abc", "300", True, 12.5, [300]])
    def test_a_wrong_type_prediction_is_refused(self, live_server, horizon: object) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._control(base, catalog, 1)
        status, _ = _request(base, "/api/markers/prediction/1", method="PUT", body={"horizon_ms": horizon})
        assert status == 400
        assert load_config(cfg_path).marker_prediction_ms == {}

    @pytest.mark.parametrize("body", [[], "x", {}, {"horizon": 300}])
    def test_a_malformed_body_is_refused(self, live_server, body: object) -> None:
        _, base, _, catalog, _ = live_server
        self._control(base, catalog, 1)
        status, _ = _request(base, "/api/markers/prediction/1", method="PUT", body=body)  # type: ignore[arg-type]
        assert status == 400

    def test_a_marker_this_station_does_not_control_is_refused(self, live_server) -> None:
        _, base, cfg_path, catalog, _ = live_server
        self._control(base, catalog, 1)
        status, _ = _request(base, "/api/markers/prediction/2", method="PUT", body={"horizon_ms": 300})
        assert status == 409
        assert load_config(cfg_path).marker_prediction_ms == {}

    def test_leaving_view_and_control_drops_the_prediction(self, live_server) -> None:
        """A dropped prediction cannot come back unseen when the marker is controlled again."""
        _, base, cfg_path, catalog, _ = live_server
        self._control(base, catalog, 1, 2)
        _request(base, "/api/markers/prediction/1", method="PUT", body={"horizon_ms": 300})
        _request(base, "/api/markers/prediction/2", method="PUT", body={"horizon_ms": 500})
        status, _ = _request(
            base, "/api/markers/selection", method="POST", body={"controlled_ids": [2], "viewer_ids": [1, 2]}
        )
        assert status == 200
        assert load_config(cfg_path).marker_prediction_ms == {2: 500}
