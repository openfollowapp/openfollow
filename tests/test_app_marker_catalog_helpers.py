# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Coverage for OpenFollowApp's marker catalog wiring.

These helpers are short bound methods on the app – too heavy to
instantiate the full app for, so we drive them via a SimpleNamespace
``self`` and unbound-method invocation. Covers:

- ``_bootstrap_station_identity``: seed UUID + name, persist failure
- ``_marker_catalog_path``: absolute vs relative resolution
- ``_load_or_seed_marker_catalog``: seed-from-selection, save failure
- ``_init_marker_catalog_sync._on_change``: rename routing + save failure
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from openfollow.app import OpenFollowApp
from openfollow.configuration import AppConfig
from openfollow.marker_catalog.catalog import MarkerCatalog, MarkerEntry

pytestmark = pytest.mark.unit


def _bind(fake, *names):
    """Bind the listed ``OpenFollowApp`` methods onto ``fake`` so the
    methods can call each other via ``self.X()`` during the test."""
    for name in names:
        method = getattr(OpenFollowApp, name)
        setattr(fake, name, types.MethodType(method, fake))


class TestBootstrapStationIdentity:
    def test_seeds_station_id_and_name_when_blank(self, tmp_path, monkeypatch) -> None:
        cfg = AppConfig(station_id="", psn_system_name="")
        config_path = str(tmp_path / "config.toml")
        save_calls: list = []

        def fake_save(_cfg, path):
            save_calls.append(path)

        monkeypatch.setattr("openfollow.app.save_config", fake_save)
        fake = types.SimpleNamespace(_config=cfg, _config_path=config_path)
        OpenFollowApp._bootstrap_station_identity(fake)  # type: ignore[arg-type]
        assert cfg.station_id != ""
        assert cfg.psn_system_name.startswith("OpenFollow ")
        assert save_calls == [config_path]

    def test_overrides_legacy_openfollow_name(self, tmp_path, monkeypatch) -> None:
        """The literal historical default ``"OpenFollow"`` is treated as
        unset so a freshly-upgraded fleet picks up unique names rather
        than every station rendering with the same string."""
        cfg = AppConfig(station_id="abc123", psn_system_name="OpenFollow")
        monkeypatch.setattr("openfollow.app.save_config", lambda *_a, **_k: None)
        fake = types.SimpleNamespace(_config=cfg, _config_path=str(tmp_path / "config.toml"))
        OpenFollowApp._bootstrap_station_identity(fake)  # type: ignore[arg-type]
        assert cfg.psn_system_name != "OpenFollow"
        assert cfg.psn_system_name.startswith("OpenFollow ")

    def test_keeps_operator_chosen_name(self, tmp_path, monkeypatch) -> None:
        cfg = AppConfig(station_id="abc", psn_system_name="Stage Left")
        saved: list = []
        monkeypatch.setattr(
            "openfollow.app.save_config",
            lambda *_a, **_k: saved.append(1),
        )
        path = tmp_path / "c.toml"
        path.write_text('network_mode = "simple"\n')
        fake = types.SimpleNamespace(_config=cfg, _config_path=str(path))
        OpenFollowApp._bootstrap_station_identity(fake)  # type: ignore[arg-type]
        # No save: station_id was set, psn_system_name is operator-chosen and the mode is stored.
        assert saved == []
        assert cfg.psn_system_name == "Stage Left"

    def test_a_config_without_a_stored_mode_saves_the_one_it_started_in(self, tmp_path, monkeypatch) -> None:
        cfg = AppConfig(station_id="abc", psn_system_name="Stage Left")
        saved: list = []
        monkeypatch.setattr("openfollow.app.save_config", lambda *_a, **_k: saved.append(1))
        path = tmp_path / "c.toml"
        path.write_text('psn_system_name = "Stage Left"\n')
        fake = types.SimpleNamespace(_config=cfg, _config_path=str(path))
        OpenFollowApp._bootstrap_station_identity(fake)  # type: ignore[arg-type]
        assert saved == [1]

    def test_oserror_on_save_is_logged_not_raised(self, tmp_path, monkeypatch) -> None:
        cfg = AppConfig(station_id="", psn_system_name="")
        config_path = str(tmp_path / "config.toml")

        def boom(*_a, **_kw):
            raise OSError("permission denied")

        monkeypatch.setattr("openfollow.app.save_config", boom)
        fake = types.SimpleNamespace(_config=cfg, _config_path=config_path)
        OpenFollowApp._bootstrap_station_identity(fake)  # type: ignore[arg-type]
        # No raise – the failure is logged.


class TestMarkerCatalogPath:
    def test_absolute_path_returned_verbatim(self, tmp_path) -> None:
        cfg = AppConfig(markers_catalog_path=str(tmp_path / "absolute.toml"))
        fake = types.SimpleNamespace(_config=cfg, _config_path="/etc/openfollow/config.toml")
        out = OpenFollowApp._marker_catalog_path(fake)  # type: ignore[arg-type]
        assert out == str(tmp_path / "absolute.toml")

    def test_relative_path_resolved_against_config_dir(self) -> None:
        cfg = AppConfig(markers_catalog_path="markers.toml")
        fake = types.SimpleNamespace(_config=cfg, _config_path="/etc/openfollow/config.toml")
        out = OpenFollowApp._marker_catalog_path(fake)  # type: ignore[arg-type]
        assert out == str(Path("/etc/openfollow") / "markers.toml")

    def test_empty_path_defaults_to_markers_toml(self) -> None:
        cfg = AppConfig(markers_catalog_path="")
        fake = types.SimpleNamespace(_config=cfg, _config_path="/etc/openfollow/config.toml")
        out = OpenFollowApp._marker_catalog_path(fake)  # type: ignore[arg-type]
        assert out.endswith("markers.toml")


class TestLoadOrSeedMarkerCatalog:
    def test_seeds_from_selection_when_catalog_empty(self, tmp_path) -> None:
        cfg = AppConfig(
            controlled_marker_ids=[1, 2],
            viewer_marker_ids=[3],
            markers_catalog_path=str(tmp_path / "markers.toml"),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        assert catalog.get(1) is not None
        assert catalog.get(2) is not None
        assert catalog.get(3) is not None
        # Seeded catalog is persisted so a restart preserves the names.
        assert (tmp_path / "markers.toml").exists()

    @pytest.mark.parametrize("version", [0, 1])
    def test_a_name_set_on_another_station_wins_over_a_seed(self, tmp_path, version: int) -> None:
        """A new station would otherwise rename every station's markers to ``Marker N``."""
        cfg = AppConfig(
            controlled_marker_ids=[1, 2, 3], markers_catalog_path=str(tmp_path / "markers.toml"), station_id="zz"
        )
        fake = types.SimpleNamespace(_config=cfg, _config_path=str(tmp_path / "config.toml"))
        _bind(fake, "_marker_catalog_path")
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        named = MarkerEntry(id=3, name="Hamlet", color="#ff0000", updated_at=100.0, version=version, origin="aa")
        other = MarkerCatalog()
        other.merge_entry(named)
        assert other.merge_entry(catalog.get(3)) is False
        assert catalog.merge_entry(named) is True

    def test_skips_invalid_ids_in_selection(self, tmp_path) -> None:
        """Defense-in-depth: a selection list with ``0`` or negative
        entries does NOT crash the seed loop (``MarkerEntry.__init__``
        would raise) – we filter ``< 1`` first."""
        cfg = AppConfig(
            controlled_marker_ids=[0, 1],
            viewer_marker_ids=[-3, 2],
            markers_catalog_path=str(tmp_path / "markers.toml"),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        assert catalog.get(1) is not None
        assert catalog.get(2) is not None
        assert catalog.get(0) is None

    def test_existing_catalog_not_overwritten(self, tmp_path) -> None:
        """When the catalog file already exists with an entry, the
        seeder doesn't replace it – the seed loop only fills gaps."""
        from openfollow.marker_catalog.catalog import save_catalog as _save

        catalog_path = tmp_path / "markers.toml"
        pre = MarkerCatalog()
        pre.upsert(1, "OperatorName", "#abc123", updated_at=100.0)
        _save(pre, str(catalog_path))

        cfg = AppConfig(
            controlled_marker_ids=[1, 2],
            markers_catalog_path=str(catalog_path),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        # Existing entry preserved.
        assert catalog.get(1).name == "OperatorName"
        # Missing entry seeded.
        assert catalog.get(2) is not None
        assert catalog.get(2).name == "Marker 2"

    def test_save_failure_during_seed_is_logged(self, tmp_path, monkeypatch) -> None:
        cfg = AppConfig(
            controlled_marker_ids=[1],
            markers_catalog_path=str(tmp_path / "markers.toml"),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")

        def boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr("openfollow.app.save_catalog", boom)
        # Must not raise – failure is logged.
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        assert catalog.get(1) is not None

    def test_tombstoned_selection_id_not_resurrected_and_pruned(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        """Regression: create a marker, delete it (tombstone), restart.

        Before the fix the seeder consulted ``catalog.get`` (which hides
        tombstones) and re-``upsert``ed the deleted id as a live entry,
        so the marker reappeared after restart. Now seeding consults
        ``get_any`` and the tombstoned id is also pruned out of the
        per-station selection.
        """
        from openfollow.marker_catalog.catalog import save_catalog as _save

        catalog_path = tmp_path / "markers.toml"
        pre = MarkerCatalog()
        pre.upsert(1, "Live", "#abc123", updated_at=100.0)
        pre.upsert(2, "Doomed", "#222222", updated_at=100.0)
        pre.delete(2)  # tombstone marker 2
        _save(pre, str(catalog_path))

        cfg = AppConfig(
            controlled_marker_ids=[1, 2],
            viewer_marker_ids=[2],
            markers_catalog_path=str(catalog_path),
        )
        saved: list = []
        monkeypatch.setattr(
            "openfollow.app.save_config",
            lambda c, p: saved.append((list(c.controlled_marker_ids), list(c.viewer_marker_ids), p)),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]

        # Tombstone respected: marker 2 stays deleted (not resurrected),
        # marker 1 untouched.
        assert catalog.get(2) is None
        assert catalog.get_any(2) is not None and catalog.get_any(2).tombstone
        assert catalog.get(1) is not None
        # Selection pruned of the deleted id, and persisted exactly once.
        assert cfg.controlled_marker_ids == [1]
        assert cfg.viewer_marker_ids == []
        assert saved == [([1], [], str(tmp_path / "config.toml"))]

    def test_no_config_write_when_no_tombstones_to_prune(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        """The selection-prune save only fires when something is dropped;
        a clean selection leaves ``config.toml`` untouched."""
        cfg = AppConfig(
            controlled_marker_ids=[1, 2],
            markers_catalog_path=str(tmp_path / "markers.toml"),
        )
        saved: list = []
        monkeypatch.setattr(
            "openfollow.app.save_config",
            lambda *_a, **_k: saved.append(1),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")
        OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        assert saved == []

    def test_prune_save_failure_during_load_is_logged(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        """If persisting the pruned selection fails, the catalog still
        loads (failure logged, not raised). The marker stays tombstoned
        and the in-memory selection is still pruned; the next boot
        retries the on-disk write."""
        from openfollow.marker_catalog.catalog import save_catalog as _save

        catalog_path = tmp_path / "markers.toml"
        pre = MarkerCatalog()
        pre.upsert(1, "Live", "#abc123", updated_at=100.0)
        pre.upsert(2, "Doomed", "#222222", updated_at=100.0)
        pre.delete(2)
        _save(pre, str(catalog_path))

        cfg = AppConfig(
            controlled_marker_ids=[1, 2],
            markers_catalog_path=str(catalog_path),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")

        def boom(*_a, **_kw):
            raise OSError("disk full")

        monkeypatch.setattr("openfollow.app.save_config", boom)
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        assert catalog.get(2) is None  # tombstone respected
        assert cfg.controlled_marker_ids == [1]  # in-memory prune still applied

    def test_seed_uses_palette_auto_pick_order(self, tmp_path) -> None:
        """Seeded entries pick their colour from
        ``openfollow.palette.AUTO_PICK_ORDER`` by id-modulo. The
        user-editable palette field was retired. Palette module is the
        single source of truth."""
        from openfollow.palette import AUTO_PICK_ORDER

        cfg = AppConfig(
            controlled_marker_ids=[1],
            markers_catalog_path=str(tmp_path / "markers.toml"),
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
        )
        _bind(fake, "_marker_catalog_path")
        catalog = OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]
        # ``MarkerEntry`` normalizes colour to lowercase on store
        # (``_coerce_hex_color``); the palette ships canonical
        # uppercase. Assert against the stored form.
        assert catalog.get(1).color == AUTO_PICK_ORDER[1 % len(AUTO_PICK_ORDER)].lower()


class TestInitMarkerCatalogSyncOnChange:
    """Drive the ``_on_change`` closure that wires sync receiver updates
    back into the running PSN server + the on-disk catalog."""

    def _build_fake(self, tmp_path, *, server=None, controlled=None, station_ip="10.0.0.5"):
        cfg = AppConfig(
            controlled_marker_ids=controlled or [1, 2],
            markers_catalog_path=str(tmp_path / "markers.toml"),
            station_id="station-A",
        )
        catalog = MarkerCatalog()
        catalog.upsert(1, "Renamed", "#ff0000", updated_at=10.0)
        catalog.upsert(2, "AlsoRenamed", "#00ff00", updated_at=10.0)
        # _init_marker_catalog_sync reads the iface IP via
        # station_source_ip_or_none. Stub to a stable value to avoid a host
        # network dependency; None means the station interface is down.
        runtime_services = types.SimpleNamespace(
            _resolved_source_ip=lambda: "10.0.0.5",
            station_source_ip_or_none=lambda: station_ip,
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
            _marker_catalog=catalog,
            _server=server,
            _controlled_ids=controlled or [1, 2],
            _viewer_ids=[],
            _marker_catalog_sync=None,
            _runtime_services=runtime_services,
        )
        _bind(fake, "_marker_catalog_path", "_prune_selection_ids", "_apply_catalog_names")
        return fake

    def _capture_on_change(self, fake, monkeypatch):
        """Invoke ``_init_marker_catalog_sync`` and return the captured
        ``_on_change`` closure without actually starting any threads."""
        captured: dict = {}

        class FakeSync:
            def __init__(self, *args, **kwargs):
                captured["on_change"] = kwargs.get("on_change")
                captured["selection_provider"] = kwargs.get("selection_provider")
                captured["station_name_provider"] = kwargs.get("station_name_provider")

            def start(self):
                pass

        monkeypatch.setattr(
            "openfollow.marker_catalog.sync.MarkerCatalogSync",
            FakeSync,
        )
        OpenFollowApp._init_marker_catalog_sync(fake)  # type: ignore[arg-type]
        return captured

    def test_on_change_renames_controlled_marker(self, tmp_path, monkeypatch) -> None:
        renames: list = []

        class FakeServer:
            def rename_markers(self, ids):
                renames.extend(ids)

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1])
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([1])
        assert renames == [1]

    def test_on_change_leaves_which_markers_it_holds_to_the_server(self, tmp_path, monkeypatch) -> None:
        renames: list = []

        class FakeServer:
            def rename_markers(self, ids):
                renames.extend(ids)

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1])
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([2])  # not controlled: the server holds no marker 2 and ignores it
        assert renames == [2]

    def test_outputs_failing_to_take_a_peer_rename_leave_it_saved(self, tmp_path, monkeypatch, caplog) -> None:
        from openfollow.marker_catalog.catalog import load_catalog

        class FakeServer:
            def rename_markers(self, ids):
                raise RuntimeError("server tearing down")

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1])
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([1])
        assert load_catalog(fake._marker_catalog_path()).get(1).name == "Renamed"
        assert "did not take the names" in caplog.text

    def test_without_psn_a_peer_rename_is_still_saved(self, tmp_path, monkeypatch) -> None:
        """PSN failing to start must not stop the station keeping its peers' catalog."""
        from openfollow.marker_catalog.catalog import load_catalog

        fake = self._build_fake(tmp_path, server=None)
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([1])
        assert load_catalog(fake._marker_catalog_path()).get(1).name == "Renamed"

    def test_on_change_skips_a_tombstone_and_names_an_unnamed_marker_as_at_startup(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        renames: list = []

        class FakeServer:
            def rename_markers(self, ids):
                renames.extend(ids)

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[5, 6])
        # Make 5 a tombstone (entry comes back as None from .get) and 6
        # have an empty name (skipped).
        fake._marker_catalog.upsert(5, "", "#0000ff", updated_at=1.0)
        fake._marker_catalog.delete(5)
        fake._marker_catalog.upsert(6, "", "#ff00ff", updated_at=1.0)
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([5, 6])
        # The tombstone is left to the prune; the server names marker 6 as at startup.
        assert renames == [6]

    def test_on_change_prunes_selection_when_peer_deletes(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        """A peer's delete (tombstone) for a marker this station was
        controlling/viewing is pruned out of our on-disk selection, so
        the animate-loop config hot-reload tears down the live PSN
        marker here too – no restart needed."""
        from openfollow.configuration import load_config, save_config

        class FakeServer:
            def rename_markers(self, ids):
                pass

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1, 2])
        fake._viewer_ids = [2]
        # Persist a real config carrying the selection on disk – the
        # prune reads disk, not the in-memory _config.
        fake._config.controlled_marker_ids = [1, 2]
        fake._config.viewer_marker_ids = [2]
        save_config(fake._config, fake._config_path)
        # Peer tombstones marker 2.
        fake._marker_catalog.delete(2)
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([2])
        cfg = load_config(fake._config_path)
        assert cfg.controlled_marker_ids == [1]
        # 2 is pruned from both lists; the still-controlled 1 is viewed.
        assert cfg.viewer_marker_ids == [1]

    def test_on_change_no_config_write_for_undriven_peer_delete(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        """A peer deletes a marker this station never controlled/viewed:
        the catalog still tombstones (handled by the merge), but our
        selection is untouched, so no config write happens."""
        from openfollow.configuration import save_config

        class FakeServer:
            def rename_markers(self, ids):
                pass

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1])
        fake._viewer_ids = []
        fake._config.controlled_marker_ids = [1]
        fake._config.viewer_marker_ids = []
        save_config(fake._config, fake._config_path)
        # Catalog knows marker 9, then a peer tombstones it; we never
        # drove it.
        fake._marker_catalog.upsert(9, "Theirs", "#abcdef", updated_at=1.0)
        fake._marker_catalog.delete(9)
        saves: list = []
        monkeypatch.setattr(
            "openfollow.app.save_config",
            lambda *_a, **_k: saves.append(1),
        )
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([9])
        assert saves == []

    def test_on_change_ignores_fully_unknown_changed_id(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:

        class FakeServer:
            def rename_markers(self, ids):
                assert not ids, "must not rename an unknown id"

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1])
        saves: list = []
        monkeypatch.setattr(
            "openfollow.app.save_config",
            lambda *_a, **_k: saves.append(1),
        )
        captured = self._capture_on_change(fake, monkeypatch)
        captured["on_change"]([99])  # 99 absent from the catalog entirely
        assert saves == []

    def test_on_change_save_failure_logged_not_raised(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        class FakeServer:
            def rename_markers(self, ids):
                pass

        fake = self._build_fake(tmp_path, server=FakeServer(), controlled=[1])

        def boom(*_a, **_kw):
            raise OSError("disk full")

        captured = self._capture_on_change(fake, monkeypatch)
        monkeypatch.setattr("openfollow.app.save_catalog", boom)
        # Must not raise.
        captured["on_change"]([1])

    def test_selection_provider_returns_lists(self, tmp_path, monkeypatch) -> None:
        fake = self._build_fake(tmp_path, server=None, controlled=[1, 2])
        fake._viewer_ids = [3]
        captured = self._capture_on_change(fake, monkeypatch)
        ctrl, view = captured["selection_provider"]()
        assert ctrl == [1, 2]
        assert view == [3]
        # Returned copies, not aliases – mutating the result doesn't
        # corrupt app state.
        ctrl.append(99)
        assert fake._controlled_ids == [1, 2]


class TestPruneSelectionIds:
    """Direct coverage for ``_prune_selection_ids`` (called from the sync
    receiver thread when a peer's delete tombstones a marker)."""

    def test_a_peer_delete_drops_the_park_and_prediction_of_the_deleted_marker(self, tmp_path) -> None:
        import tomllib

        from openfollow.configuration import save_config

        config_path = tmp_path / "config.toml"
        save_config(
            AppConfig(
                controlled_marker_ids=[1, 2],
                parked_marker_ids=[1, 2],
                marker_prediction_profiles={1: "slow", 2: "fast"},
            ),
            str(config_path),
        )
        fake = types.SimpleNamespace(_config=AppConfig(), _config_path=str(config_path))

        OpenFollowApp._prune_selection_ids(fake, [2])  # type: ignore[arg-type]

        saved = tomllib.loads(config_path.read_text(encoding="utf-8"))
        assert (saved["controlled_marker_ids"], saved["parked_marker_ids"]) == ([1], [1])
        assert saved["marker_prediction_profiles"] == {"1": "slow"}

    def test_a_startup_prune_of_a_tombstoned_marker_drops_its_park(self, tmp_path, monkeypatch) -> None:
        from openfollow.marker_catalog.catalog import save_catalog as _save

        catalog_path = tmp_path / "markers.toml"
        pre = MarkerCatalog()
        pre.upsert(1, "Live", "#abc123", updated_at=100.0)
        pre.upsert(2, "Doomed", "#222222", updated_at=100.0)
        pre.delete(2)
        _save(pre, str(catalog_path))
        cfg = AppConfig(controlled_marker_ids=[1, 2], parked_marker_ids=[2, 1], markers_catalog_path=str(catalog_path))
        saved: list[list[int]] = []
        monkeypatch.setattr("openfollow.app.save_config", lambda c, _p: saved.append(list(c.parked_marker_ids)))
        fake = types.SimpleNamespace(_config=cfg, _config_path=str(tmp_path / "config.toml"))
        _bind(fake, "_marker_catalog_path")

        OpenFollowApp._load_or_seed_marker_catalog(fake)  # type: ignore[arg-type]

        assert saved == [[1]]

    def test_save_failure_is_logged_not_raised(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        from openfollow.configuration import save_config

        cfg = AppConfig(controlled_marker_ids=[1, 2], viewer_marker_ids=[2])
        config_path = str(tmp_path / "config.toml")
        save_config(cfg, config_path)  # real selection on disk
        fake = types.SimpleNamespace(_config=cfg, _config_path=config_path)

        def boom(*_a, **_kw):
            raise OSError("read-only fs")

        monkeypatch.setattr("openfollow.app.save_config", boom)
        # Must not raise even though persisting the prune fails.
        OpenFollowApp._prune_selection_ids(fake, [2])  # type: ignore[arg-type]

    @pytest.mark.parametrize("content", ["", "  \n\t\n", "not [[ toml"], ids=["empty", "whitespace", "unparseable"])
    def test_a_broken_file_is_left_alone_and_logged(self, tmp_path, caplog, content: str) -> None:
        from openfollow.configuration import save_config

        config_path = tmp_path / "config.toml"
        for _ in range(2):
            save_config(AppConfig(controlled_marker_ids=[1, 2], viewer_marker_ids=[2]), str(config_path))
        config_path.write_text(content, encoding="utf-8")
        fake = types.SimpleNamespace(_config=AppConfig(), _config_path=str(config_path))

        with caplog.at_level("ERROR"):
            OpenFollowApp._prune_selection_ids(fake, [2])  # type: ignore[arg-type]

        assert config_path.read_text(encoding="utf-8") == content
        assert "Failed to persist selection" in caplog.text


class TestInitMarkerCatalogSyncIfaceResolution:
    """Regression for the one-way-multicast bug: without resolving the iface
    IP the kernel picks an arbitrary outbound interface. Resolution goes
    through ``station_source_ip_or_none`` so a down interface stops sync
    rather than handing it an empty address, which means the same thing."""

    def _build_fake(self, tmp_path, *, resolved_ip: str = "10.0.0.42"):
        cfg = AppConfig(
            controlled_marker_ids=[1],
            markers_catalog_path=str(tmp_path / "markers.toml"),
            station_id="station-A",
        )
        catalog = MarkerCatalog()
        runtime_services = types.SimpleNamespace(
            _resolved_source_ip=lambda: resolved_ip,
            station_source_ip_or_none=lambda: resolved_ip,
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
            _marker_catalog=catalog,
            _server=None,
            _controlled_ids=[1],
            _viewer_ids=[],
            _marker_catalog_sync=None,
            _runtime_services=runtime_services,
        )
        _bind(fake, "_marker_catalog_path")
        return fake

    def _capture_kwargs(self, fake, monkeypatch):
        captured: dict = {}

        class FakeSync:
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)

            def start(self):
                pass

        monkeypatch.setattr(
            "openfollow.marker_catalog.sync.MarkerCatalogSync",
            FakeSync,
        )
        OpenFollowApp._init_marker_catalog_sync(fake)  # type: ignore[arg-type]
        return captured

    def test_uses_runtime_services_resolved_source_ip(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        fake = self._build_fake(tmp_path, resolved_ip="10.0.0.42")
        captured = self._capture_kwargs(fake, monkeypatch)
        assert captured["iface_ip"] == "10.0.0.42"

    def test_explicit_psn_source_ip_resolves_through_shared_helper(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        """When the operator pinned an IP, ``_resolved_source_ip``
        returns it directly so the sync's bind matches the server's."""
        fake = self._build_fake(tmp_path, resolved_ip="192.168.0.50")
        captured = self._capture_kwargs(fake, monkeypatch)
        assert captured["iface_ip"] == "192.168.0.50"


class TestMarkerCatalogSyncFollowsTheStationInterface:
    """Sync carries this station's marker names to its peers, so it follows the
    station interface and stops with it.

    It used to take ``_resolved_source_ip()``, which collapses "configured but
    down" into ``""`` - and an empty iface_ip joins the multicast group on
    whatever interface the OS picks, so a station whose interface was gone kept
    exchanging names over a network nobody chose.
    """

    def _fake(self, tmp_path, station_ip):
        cfg = AppConfig(
            controlled_marker_ids=[1],
            markers_catalog_path=str(tmp_path / "markers.toml"),
            station_id="station-A",
        )
        fake = types.SimpleNamespace(
            _config=cfg,
            _config_path=str(tmp_path / "config.toml"),
            _marker_catalog=MarkerCatalog(),
            _server=None,
            _controlled_ids=[1],
            _viewer_ids=[],
            _marker_catalog_sync=None,
            _runtime_services=types.SimpleNamespace(
                _resolved_source_ip=lambda: "",
                station_source_ip_or_none=lambda: station_ip,
            ),
        )
        _bind(fake, "_marker_catalog_path", "_prune_selection_ids", "_apply_catalog_names")
        return fake

    def _run(self, fake, monkeypatch):
        built: list[dict] = []

        class FakeSync:
            def __init__(self, *args, **kwargs):
                built.append(kwargs)

            def start(self):
                pass

        monkeypatch.setattr("openfollow.marker_catalog.sync.MarkerCatalogSync", FakeSync)
        OpenFollowApp._init_marker_catalog_sync(fake)  # type: ignore[arg-type]
        return built

    def test_is_built_silent_when_the_interface_is_down(self, tmp_path, monkeypatch) -> None:
        """Down means silent, not absent.

        Returning early here left a station that BOOTED dark with no sync
        object at all, and the observer's recovery path can only repoint one
        that exists - so marker names never synced again until the next
        restart, long after the cable was back. ``None`` is the "stay silent"
        state the sync itself understands.
        """
        fake = self._fake(tmp_path, None)
        built = self._run(fake, monkeypatch)
        assert [k["iface_ip"] for k in built] == [None]
        assert fake._marker_catalog_sync is not None

    def test_starts_bound_to_the_station_address(self, tmp_path, monkeypatch) -> None:
        fake = self._fake(tmp_path, "10.20.0.5")
        fake._config.psn_source_iface = "eth1"
        built = self._run(fake, monkeypatch)
        assert [k["iface_ip"] for k in built] == ["10.20.0.5"]
        assert [k["iface"] for k in built] == ["eth1"]


def test_a_peer_change_after_a_restore_is_logged_as_the_restart(tmp_path, monkeypatch, caplog) -> None:  # noqa: ANN001
    from openfollow import restore_hold

    helper = TestInitMarkerCatalogSyncOnChange()
    fake = helper._build_fake(tmp_path, server=types.SimpleNamespace(rename_markers=lambda *_: None))
    captured = helper._capture_on_change(fake, monkeypatch)
    (tmp_path / "markers.toml").write_text("[[marker]]\nid = 4\n", encoding="utf-8")
    restore_hold.hold(tmp_path / "markers.toml")

    with caplog.at_level("INFO"):
        captured["on_change"]([1])

    assert (tmp_path / "markers.toml").read_text(encoding="utf-8") == "[[marker]]\nid = 4\n"
    assert "OpenFollow is restarting after a restore" in caplog.text
    assert [r for r in caplog.records if r.levelname in ("ERROR", "WARNING")] == []


def test_a_peer_delete_after_a_restore_is_logged_as_the_restart(tmp_path, monkeypatch, caplog) -> None:  # noqa: ANN001
    from openfollow import restore_hold
    from openfollow.configuration import save_config

    helper = TestInitMarkerCatalogSyncOnChange()
    fake = helper._build_fake(tmp_path, server=types.SimpleNamespace(rename_markers=lambda *_: None))
    save_config(fake._config, fake._config_path)
    before = Path(fake._config_path).read_bytes()
    fake._marker_catalog.delete(2)
    captured = helper._capture_on_change(fake, monkeypatch)
    restore_hold.hold(fake._config_path, tmp_path / "markers.toml")

    with caplog.at_level("INFO"):
        captured["on_change"]([2])

    assert Path(fake._config_path).read_bytes() == before
    assert "Selection after a peer deleted markers [2] not saved: OpenFollow is restarting" in caplog.text
    assert [r for r in caplog.records if r.levelname in ("ERROR", "WARNING")] == []


class TestApplyCatalogNames:
    """A catalog rename reaches the running outputs under the name a restart would give."""

    def _station(self, controlled):
        from openfollow.configuration import marker_name_for_runtime
        from openfollow.psn.server import PsnServer

        catalog = MarkerCatalog()
        catalog.upsert(1, "Lead", "#ff0000")
        catalog.upsert(2, "", "#00ff00")
        catalog.upsert(3, "Gone", "#0000ff")
        catalog.delete(3)
        fake = types.SimpleNamespace(_controlled_ids=controlled, _marker_catalog=catalog)
        fake._server = PsnServer(mcast_ip=None, name_of=lambda i: marker_name_for_runtime(fake, i))
        for marker_id in controlled:
            fake._server.add_marker(marker_id, "ignored")
        for marker_id in controlled:
            fake._server.get_marker(marker_id).set_name("Old")
        _bind(fake, "_apply_catalog_names")
        return fake

    def test_held_markers_take_the_catalog_name_and_a_tombstone_keeps_its_own(self) -> None:
        fake = self._station([1, 2, 3])
        fake._apply_catalog_names([1, 2, 3, 4])
        assert [fake._server.get_marker(i).name for i in (1, 2, 3)] == ["Lead", "Marker 2", "Old"]
        assert fake._server.get_marker(4) is None

    def test_a_marker_still_being_added_is_renamed_too(self) -> None:
        """A live selection change adds the marker before it commits the controlled ids."""
        fake = self._station([1])
        fake._controlled_ids = []
        fake._apply_catalog_names([1])
        assert fake._server.get_marker(1).name == "Lead"

    def test_no_outputs_yet_is_a_no_op(self) -> None:
        fake = types.SimpleNamespace(_server=None, _controlled_ids=[1], _marker_catalog=MarkerCatalog())
        _bind(fake, "_apply_catalog_names")
        fake._apply_catalog_names([1])
