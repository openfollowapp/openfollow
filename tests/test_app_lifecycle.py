# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for :class:`openfollow.app.OpenFollowApp`.

The app is a thin shell that composes subsystems via
``AppRuntimeServices`` and delegates events to the ``runtime/`` package.
Tests here cover the parts that aren't already reached through the
runtime-helper tests:

* ``__init__`` dependency wiring (config load, mtime capture, default
  attribute surface).
* ``run()`` – happy path + resilient init-loop error handling + source-IP
  warning + iface-selection redirect.
* ``_on_close`` – shutdown delegate.
* A sampling of the ~25 event delegators (they're all trivial
  one-liners; we assert each forwards to its runtime helper).
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import openfollow.app as app_module
from openfollow.app import OpenFollowApp
from openfollow.configuration import AppConfig

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# Shared app fixture: stub out services + load_config for a real construction.
# --------------------------------------------------------------------------- #


class _FakeRuntimeServices:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.calls: list[str] = []
        self.init_errors: dict[str, Exception] = {}
        self._status_flags: dict[str, Any] = {}

    def init_canvas(self) -> None:
        self.calls.append("init_canvas")

    def init_camera(self) -> None:
        self.calls.append("init_camera")

    def init_video(self) -> None:
        self.calls.append("init_video")

    def start_deferred_video(self) -> None:
        self.calls.append("start_deferred_video")
        if "video" in self.init_errors:
            raise self.init_errors["video"]

    def init_web_server(self) -> None:
        self.calls.append("init_web_server")
        if "web_server" in self.init_errors:
            raise self.init_errors["web_server"]

    def init_psn(self) -> None:
        self.calls.append("init_psn")
        if "psn" in self.init_errors:
            raise self.init_errors["psn"]
        # Real ``init_psn`` constructs the foundational PSN server; model it so
        # the server-dependent init group isn't skipped by the None gate.
        self.app._server = object()

    def init_markers(self) -> None:
        self.calls.append("init_markers")

    def init_otp(self) -> None:
        self.calls.append("init_otp")
        if "otp" in self.init_errors:
            raise self.init_errors["otp"]

    def init_rttrpm(self) -> None:
        self.calls.append("init_rttrpm")

    def init_osc_transmitters(self) -> None:
        self.calls.append("init_osc_transmitters")

    def init_psn_receiver(self) -> None:
        self.calls.append("init_psn_receiver")

    def init_zone_engine(self) -> None:
        self.calls.append("init_zone_engine")

    def init_input_manager(self) -> None:
        self.calls.append("init_input_manager")

    def init_midi(self) -> None:
        self.calls.append("init_midi")

    def init_virtual_faders(self) -> None:
        self.calls.append("init_virtual_faders")

    def init_automatic_interface(self) -> None:
        self.calls.append("init_automatic_interface")

    def init_clock_sync(self) -> None:
        self.calls.append("init_clock_sync")

    def init_online_sync(self) -> None:
        self.calls.append("init_online_sync")
        if "online_sync" in self.init_errors:
            raise self.init_errors["online_sync"]

    def init_station_power(self) -> None:
        self.calls.append("init_station_power")

    def shutdown(self) -> None:
        self.calls.append("shutdown")


def _network_answers(
    monkeypatch: pytest.MonkeyPatch, *answers: str | None, web: tuple[bool, ...] = (True,), expired: bool = False
) -> list[dict[str, object]]:
    """The startup wait answers *answers* poll by poll, and the web UI's readiness *web*, the last of each
    repeating; returns what each wait was built with."""
    from openfollow import net_utils

    built: list[dict[str, object]] = []

    def _next(pending: list) -> object:
        return pending.pop(0) if len(pending) > 1 else pending[0]

    def _wait(
        iface: str = "", timeout_s: float = 0.0, *, web_bind: str = "", web_bind_iface: str = ""
    ) -> SimpleNamespace:
        built.append({"iface": iface, "timeout_s": timeout_s, "web_bind": web_bind, "web_bind_iface": web_bind_iface})
        pending, web_pending = list(answers), list(web)
        return SimpleNamespace(
            poll=lambda: _next(pending), web_listener_ready=lambda: _next(web_pending), expired=expired
        )

    monkeypatch.setattr(net_utils, "SourceIpWait", _wait)
    return built


def _drive_network_wait(app: OpenFollowApp) -> None:
    """Stand-in for the main loop: poll the startup wait until the network-bound parts have started."""
    while app._poll_network_wait():
        pass


@pytest.fixture
def patched_ctor(monkeypatch: pytest.MonkeyPatch, tmp_path):  # noqa: ANN001
    """Patch ``AppRuntimeServices`` + ``load_config`` + mtime + native loop.

    Returns the patched module so tests can reach into it after construction
    (e.g. to verify the init-loop call order).
    """
    # Neutralise load_config to return a deterministic config.
    cfg = AppConfig(psn_system_name="LifecycleTest")
    monkeypatch.setattr(app_module, "load_config", lambda *a, **kw: cfg)
    # Don't instantiate the real services class (which fails without GStreamer).
    monkeypatch.setattr(app_module, "AppRuntimeServices", _FakeRuntimeServices)
    # The GTK main loop's only startup duty here: the network wait, answered at once without real network I/O.
    monkeypatch.setattr(app_module, "runtime_run_native_loop", _drive_network_wait)
    _network_answers(monkeypatch, "10.0.0.1")
    # Config path needs to exist so os.path.getmtime doesn't fall back to 0.0
    # and surprise us – but the actual mtime is what it is.
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("# test\n")
    return SimpleNamespace(cfg_path=str(cfg_path))


# --------------------------------------------------------------------------- #
# __init__
# --------------------------------------------------------------------------- #


class TestConstruction:
    def test_default_attributes(self, patched_ctor) -> None:  # noqa: ANN001
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        # Runtime attribute surface (alphabetical, so breakage is easy to spot).
        assert app._button_detection is None
        assert app._camera is None
        assert app._canvas is None
        assert app._controlled_ids == []
        assert app._input_manager is None
        assert app._otp_server is None
        assert app._psn_receiver is None
        assert app._rttrpm_server is None
        assert app._selected_id is None
        assert app._server is None
        assert app._settings_menu_active is False
        assert app._settings_menu_index == 0
        assert app._show_hud_help is False
        assert app._speed_key_streak == {}
        assert app._update_worker is None
        assert app._viewer_ids == []
        assert app._video_logged is False
        assert app._video_receiver is None
        assert app._web_server is None

    @pytest.mark.parametrize("locked", [True, False])
    def test_a_station_locked_before_a_restart_comes_back_locked(
        self,
        patched_ctor,  # noqa: ANN001
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        locked: bool,
    ) -> None:
        monkeypatch.setattr(app_module, "load_config", lambda *a, **kw: AppConfig(surface_locked=locked))
        with caplog.at_level(logging.INFO, logger="openfollow.app"):
            app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        assert app._surface_lock.locked is locked
        assert ("Surface locked (restored at startup)." in caplog.messages) is locked

    def test_config_path_is_absolute(self, patched_ctor) -> None:  # noqa: ANN001
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        import os

        assert os.path.isabs(app._config_path)

    def test_web_commands_and_runtime_services_wired(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        from openfollow.services import WebCommandQueue

        assert isinstance(app._web_commands, WebCommandQueue)
        # Our fake services was instantiated with the app itself.
        assert isinstance(app._runtime_services, _FakeRuntimeServices)
        assert app._runtime_services.app is app

    def test_config_mtime_captured_from_existing_file(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        assert app._config_mtime > 0.0


_EMPTY = pytest.mark.parametrize("content", ["", "  \n\t\n"], ids=["empty", "whitespace"])


@pytest.fixture
def real_load(monkeypatch: pytest.MonkeyPatch, tmp_path):  # noqa: ANN001, ANN201
    """Construction that reads ``config.toml`` for real; the backup holds the station's settings."""
    from openfollow.configuration import save_config

    monkeypatch.setattr(app_module, "AppRuntimeServices", _FakeRuntimeServices)
    path = tmp_path / "config.toml"
    for _ in range(2):  # the second save leaves the first as the backup
        save_config(
            AppConfig(psn_system_name="Backup Name", station_id="abc123", network_mode="advanced"),
            str(path),
        )
    return path


class TestStartupOnABrokenConfigFile:
    @_EMPTY
    def test_an_empty_file_is_restored_from_the_backup_and_saves_work_again(
        self,
        real_load,
        caplog,  # noqa: ANN001
        content: str,
    ) -> None:
        from openfollow.configuration import load_config, save_config

        backup = real_load.with_name("config.toml.bak").read_bytes()
        real_load.write_text(content, encoding="utf-8")

        with caplog.at_level("WARNING"):
            app = OpenFollowApp(config_path=str(real_load))

        assert (app._config.psn_system_name, app._config.station_id) == ("Backup Name", "abc123")
        assert real_load.read_bytes() == backup
        assert real_load.with_name("config.toml.bak").read_bytes() == backup
        assert f"is empty – restored it from {real_load}.bak" in caplog.text
        assert [r.message for r in caplog.records if r.levelname == "ERROR"] == []
        save_config(app._config, str(real_load))
        assert load_config(str(real_load), strict=True).station_id == "abc123"

    def test_an_unreadable_file_runs_on_the_backup_and_is_left_alone(self, real_load, caplog) -> None:  # noqa: ANN001
        real_load.write_text("not [[ toml", encoding="utf-8")

        with caplog.at_level("WARNING"):
            app = OpenFollowApp(config_path=str(real_load))

        assert (app._config.psn_system_name, app._config.station_id) == ("Backup Name", "abc123")
        assert real_load.read_text(encoding="utf-8") == "not [[ toml"
        assert f"recovered from {real_load}.bak" in caplog.text
        assert [r.message for r in caplog.records if r.levelname == "ERROR"] == []

    @_EMPTY
    @pytest.mark.parametrize("example", [False, True], ids=["bare", "with-example"])
    def test_an_empty_file_without_a_backup_starts_as_a_first_run(
        self,
        real_load,  # noqa: ANN001
        content: str,
        example: bool,
    ) -> None:
        from openfollow.configuration import load_config

        real_load.with_name("config.toml.bak").unlink()
        real_load.write_text(content, encoding="utf-8")
        if example:
            real_load.with_name("config.example.toml").write_text('psn_source_iface = "eth9"\n', encoding="utf-8")

        app = OpenFollowApp(config_path=str(real_load))

        saved = load_config(str(real_load), strict=True)
        assert app._config.station_id not in ("", "abc123")
        assert saved.station_id == app._config.station_id
        assert saved.psn_source_iface == ("eth9" if example else "")

    @pytest.mark.parametrize("content", ["", "not [[ toml"], ids=["empty", "unparseable"])
    def test_a_backup_that_is_not_utf8_counts_as_no_backup(self, real_load, content: str) -> None:  # noqa: ANN001
        real_load.with_name("config.toml.bak").write_bytes(b'psn_system_name = "\xff\xfe"\n')
        real_load.write_text(content, encoding="utf-8")

        app = OpenFollowApp(config_path=str(real_load))

        assert app._config.station_id not in ("", "abc123")

    def test_a_file_that_is_no_config_runs_on_the_backup_and_is_left_alone(self, real_load) -> None:  # noqa: ANN001
        real_load.write_text("grid = 5\n", encoding="utf-8")

        app = OpenFollowApp(config_path=str(real_load))

        assert (app._config.psn_system_name, app._config.station_id) == ("Backup Name", "abc123")
        assert real_load.read_text(encoding="utf-8") == "grid = 5\n"

    def test_an_empty_file_whose_backup_is_no_config_starts_as_a_first_run(self, real_load) -> None:  # noqa: ANN001
        from openfollow.configuration import load_config

        real_load.with_name("config.toml.bak").write_text('camera = "x"\n', encoding="utf-8")
        real_load.write_text("", encoding="utf-8")

        app = OpenFollowApp(config_path=str(real_load))

        assert app._config.station_id not in ("", "abc123")
        assert load_config(str(real_load), strict=True).station_id == app._config.station_id
        assert real_load.with_name("config.toml.bak").read_text(encoding="utf-8") == 'camera = "x"\n'

    def test_an_unreadable_file_without_a_backup_runs_on_the_defaults_and_writes_nothing(
        self,
        real_load,
        caplog,  # noqa: ANN001
    ) -> None:
        real_load.with_name("config.toml.bak").unlink()
        real_load.write_text("not [[ toml", encoding="utf-8")

        with caplog.at_level("WARNING"):
            app = OpenFollowApp(config_path=str(real_load))

        assert app._config.station_id != "abc123"
        assert real_load.read_text(encoding="utf-8") == "not [[ toml"
        assert "Failed to persist seeded station identity" in caplog.text


# --------------------------------------------------------------------------- #
# run()
# --------------------------------------------------------------------------- #


class TestRun:
    def test_happy_path_calls_every_init_in_order(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.run()
        # Unguarded trio first, then the try/except isolated init loop.
        assert app._runtime_services.calls == [
            "init_canvas",
            "init_camera",
            "init_video",
            "init_automatic_interface",
            "start_deferred_video",
            "init_web_server",
            "init_psn",
            "init_markers",
            "init_otp",
            "init_rttrpm",
            "init_osc_transmitters",
            "init_psn_receiver",
            "init_zone_engine",
            "init_input_manager",
            "init_midi",
            "init_virtual_faders",
            "init_clock_sync",
            "init_online_sync",
            "init_station_power",
        ]

    def test_init_failure_in_isolated_loop_does_not_abort_startup(
        self,
        patched_ctor,
        caplog,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._runtime_services.init_errors["otp"] = RuntimeError("OTP failed")
        with caplog.at_level("ERROR"):
            app.run()
        # OTP raised, but later inits still ran.
        assert "init_otp" in app._runtime_services.calls
        assert "init_rttrpm" in app._runtime_services.calls
        assert any("OTP output" in r.message for r in caplog.records)

    def test_psn_failure_skips_dependent_inits_and_badges(
        self,
        patched_ctor,
        caplog,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._runtime_services.init_errors["psn"] = RuntimeError("PSN failed")
        with caplog.at_level("ERROR"):
            app.run()
        calls = app._runtime_services.calls
        # Foundational PSN failed → the server-dependent group is skipped.
        assert "init_psn" in calls
        for skipped in ("init_markers", "init_otp", "init_rttrpm", "init_osc_transmitters"):
            assert skipped not in calls
        # Independent inits still run.
        assert "init_psn_receiver" in calls
        assert "init_zone_engine" in calls
        assert app._runtime_services._status_flags.get("psn_init_failed")

    def test_check_pi_network_worker_drains_without_pending(self, patched_ctor) -> None:  # noqa: ANN001
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        # No worker result stashed → the main-tick drain is a no-op.
        app._check_pi_network_worker()
        assert app._pi_network_pending_result is None

    def test_check_diagnostics_export_posts_a_finished_hud_export(self, patched_ctor) -> None:  # noqa: ANN001
        import threading

        from openfollow.runtime.diagnostics_export import HUD, DiagnosticsExport
        from openfollow.runtime.removable_media import Media, WriteResult

        stick = Media("sda1", "/dev/sda1", "SanDisk Ultra", "SanDisk Ultra · FAT32 · 32 GB", None, True)
        saved = WriteResult("b.txt", stick, "Saved b.txt.", "It can be removed now.")
        export = DiagnosticsExport(lambda: ("b.txt", "bundle"), lambda *_a: saved)
        export.start("sda1", "SanDisk Ultra", HUD)
        for worker in [t for t in threading.enumerate() if t.name == "DiagnosticsExport"]:
            worker.join(5)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._runtime_services.diagnostics_export = export
        app._check_diagnostics_export()
        assert app._runtime_services._status_flags["diagnostics_export"] == (
            "success",
            "Diagnostics saved to SanDisk Ultra",
        )

    def test_check_pushed_settings_posts_the_newest_push(self, patched_ctor) -> None:  # noqa: ANN001
        from types import SimpleNamespace

        from openfollow.web.pushed_settings import PushedSettings

        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        register = PushedSettings()
        register.record("Stage Left", "198.51.100.7", "Grid")
        app._web_server = SimpleNamespace(pushed_settings=register)
        app._check_pushed_settings()
        assert app._runtime_services._status_flags["pushed_settings"] == ("info", "Settings pushed from Stage Left")

    def test_loopback_resolution_logs_degraded_warning_not_ready(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,
        caplog,  # noqa: ANN001
    ) -> None:
        """When the bounded IP wait times out (returns loopback), startup
        proceeds but logs a WARNING about degraded/no-recovery mode rather
        than the misleading "Network ready" INFO."""

        _network_answers(monkeypatch, "")
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        with caplog.at_level("INFO"):
            app.run()
        assert any(r.levelname == "WARNING" and "without a network address" in r.message for r in caplog.records)
        assert not any("Network ready" in r.message for r in caplog.records)

    @pytest.mark.parametrize(
        ("station_iface", "osc_listen_iface", "osc_input", "expected"),
        [
            ("eth0", "", "on", ""),
            ("", "eth1", "on", ""),
            ("", "", "off", ""),
            ("", "", "no group", ""),
            ("", "", "on", " Until a restart, OSC input stays out of multicast group 239.20.20.20."),
        ],
    )
    def test_the_no_network_warning_names_only_what_waits_for_a_restart(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,
        caplog,  # noqa: ANN001
        station_iface: str,
        osc_listen_iface: str,
        osc_input: str,
        expected: str,
    ) -> None:
        """A pinned OSC membership follows the address like every plane; only what binds once is named."""
        from dataclasses import replace

        _network_answers(monkeypatch, "")
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config = replace(
            app._config,
            network_mode="advanced",
            psn_source_iface=station_iface,
            osc=replace(
                app._config.osc,
                enabled=osc_input != "off",
                listen_iface=osc_listen_iface,
                multicast_group="" if osc_input == "no group" else "239.20.20.20",
            ),
        )
        monkeypatch.setattr(app, "_refresh_psn_source_advisory", lambda: "")
        with caplog.at_level("WARNING"):
            app.run()
        (warning,) = [r.message for r in caplog.records if "without a network address" in r.message]
        assert warning.endswith("follow one once it appears." + expected)

    def test_the_web_ui_alone_waits_for_its_listen_address(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """It binds once; everything else follows the address and starts with the station's."""
        _network_answers(monkeypatch, "10.0.0.1", web=(False, False, True))
        monkeypatch.setattr(app_module, "runtime_run_native_loop", lambda app: None)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.run()
        svc = app._runtime_services
        assert app._poll_network_wait() is False
        assert "init_psn" in svc.calls
        assert "init_web_server" not in svc.calls
        app._canvas = SimpleNamespace(is_closing=False)
        assert app._run_web_listener_wait() is True
        assert "init_web_server" not in svc.calls
        assert app._poll_web_listener_wait() is False
        assert svc.calls.count("init_web_server") == 1
        # Started once only.
        app._poll_web_listener_wait()
        assert svc.calls.count("init_web_server") == 1

    @pytest.mark.parametrize(
        ("web_bind", "web_bind_iface", "warning"),
        [
            (
                "",
                "eth9",
                "Web UI interface eth9 has no settled address after 25 s. Until a restart, the web UI keeps",
            ),
            ("198.51.100.7", "", "Web UI address 198.51.100.7 is not on this station after 25 s."),
        ],
    )
    def test_at_the_deadline_the_web_ui_starts_without_its_address_and_says_so(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,
        caplog,  # noqa: ANN001
        web_bind: str,
        web_bind_iface: str,
        warning: str,
    ) -> None:
        from dataclasses import replace

        _network_answers(monkeypatch, "10.0.0.1", web=(False,), expired=True)
        monkeypatch.setattr(app_module, "runtime_run_native_loop", lambda app: None)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config = replace(app._config, network_mode="advanced", web_bind=web_bind, web_bind_iface=web_bind_iface)
        app.run()
        with caplog.at_level("WARNING"):
            assert app._poll_network_wait() is False
        assert app._runtime_services.calls.count("init_web_server") == 1
        assert any(r.message.startswith(warning) for r in caplog.records)

    def test_a_station_on_loopback_starts_ready(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,
        caplog,  # noqa: ANN001
    ) -> None:
        """On a Mac, a lo0 pin resolves to 127.0.0.1: the station's address, which is no timeout."""
        from dataclasses import replace

        _network_answers(monkeypatch, "127.0.0.1")
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config = replace(app._config, psn_source_iface="lo0")
        with caplog.at_level("INFO"):
            app.run()
        assert not any("without a network address" in r.message for r in caplog.records)
        assert any("Network ready for startup – local IP 127.0.0.1" in r.message for r in caplog.records)

    def test_the_window_and_video_start_before_the_network(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """Until an address arrives only the picture runs, and the HUD says why the rest has not started."""
        _network_answers(monkeypatch, None, "10.0.0.1")
        monkeypatch.setattr(app_module, "runtime_run_native_loop", lambda app: None)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.run()
        svc = app._runtime_services
        assert svc.calls == ["init_canvas", "init_camera", "init_video", "init_automatic_interface"]
        assert svc._status_flags[app_module.NETWORK_WAIT_FLAG] == ("info", "Waiting for network…")

        assert app._poll_network_wait() is True
        assert svc.calls == ["init_canvas", "init_camera", "init_video", "init_automatic_interface"]
        assert app._poll_network_wait() is False
        assert svc.calls[4:6] == ["start_deferred_video", "init_web_server"]
        assert svc._status_flags[app_module.NETWORK_WAIT_FLAG] is None
        # Once started, a stray poll starts nothing twice.
        started = list(svc.calls)
        assert app._poll_network_wait() is False
        assert svc.calls == started

    def test_saves_leave_the_main_loop_before_it_runs(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        _network_answers(monkeypatch, "10.0.0.1")
        savers: list[threading.Thread] = []

        def _loop(app: OpenFollowApp) -> None:
            app._config_writer.put("a", {}, lambda _changes: savers.append(threading.current_thread()), what="a")

        monkeypatch.setattr(app_module, "runtime_run_native_loop", _loop)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.run()
        app._config_writer.stop(5.0)
        assert len(savers) == 1
        assert savers[0] is not threading.current_thread()

    def test_the_main_loop_tick_starts_housekeeping_once_the_network_is_up(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        import gi.repository as repo

        timeouts: list[tuple[int, object]] = []
        monkeypatch.setattr(
            repo,
            "GLib",
            SimpleNamespace(timeout_add=lambda ms, cb: timeouts.append((ms, cb))),
            raising=False,
        )
        _network_answers(monkeypatch, None, "10.0.0.1")
        monkeypatch.setattr(app_module, "runtime_run_native_loop", lambda app: None)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.run()
        app._canvas = SimpleNamespace(is_closing=False)
        assert app._run_network_wait() is True
        assert timeouts == []
        assert app._run_network_wait() is False
        assert [cb for _ms, cb in timeouts] == [app._run_housekeeping]

    def test_the_disconnect_prompt_counts_from_the_network_start(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """A camera reached over the network cannot connect before there is one."""
        _network_answers(monkeypatch, None, "10.0.0.1")
        monkeypatch.setattr(app_module, "runtime_run_native_loop", lambda app: None)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.run()
        assert app._video_disconnect_deadline == float("inf")
        app._poll_network_wait()
        app._poll_network_wait()
        assert app._video_disconnect_deadline != float("inf")

    def test_the_disconnect_prompt_is_armed_when_the_pin_advisory_raises(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """The main loop survives a failing advisory; the camera prompt must still be armed."""
        from dataclasses import replace

        _network_answers(monkeypatch, "10.0.0.1")
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config = replace(app._config, psn_source_iface="eth1")

        def _raise() -> str:
            raise RuntimeError("advisory failed")

        monkeypatch.setattr(app, "_refresh_psn_source_advisory", _raise)
        with pytest.raises(RuntimeError, match="advisory failed"):
            app.run()
        assert app._video_disconnect_deadline != float("inf")

    def test_a_network_video_input_that_fails_to_start_ends_the_session(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """As a local input failing in run(): the crash restart rebuilds the session, nothing else starts."""
        _network_answers(monkeypatch, "10.0.0.1")
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._runtime_services.init_errors["video"] = RuntimeError("receiver failed")
        closed: list[bool] = []
        app._canvas = SimpleNamespace(close=lambda: closed.append(True))
        with pytest.raises(RuntimeError, match="receiver failed"):
            app.run()
        assert closed == [True]
        assert app._runtime_services.calls[-1] == "start_deferred_video"

    def test_the_wait_follows_the_station_pin_and_outlasts_the_stations_own(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """The session starts beside network-online.target, so the app's wait must not give up first.

        The web UI binds once, so the wait covers its address too."""
        import re
        from dataclasses import replace
        from pathlib import Path

        conf = Path(__file__).resolve().parent.parent / "packaging" / "debian" / "nm-wait-online-timeout.conf"
        station_cap = float(re.findall(r"nm-wait-online\.sh (\d+)", conf.read_text(encoding="utf-8"))[-1])
        built = _network_answers(monkeypatch, "10.0.0.1")
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config = replace(
            app._config, network_mode="advanced", psn_source_iface="eth1", web_bind="", web_bind_iface="eth2"
        )
        app.run()
        assert built == [
            {
                "iface": "eth1",
                "timeout_s": app_module.STARTUP_NETWORK_WAIT_S,
                "web_bind": "",
                "web_bind_iface": "eth2",
            }
        ]
        assert station_cap < app_module.STARTUP_NETWORK_WAIT_S

    @pytest.mark.parametrize("locked", [False, True])
    def test_stale_pin_with_multi_nic_opens_settings_with_banner(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
        locked: bool,
    ) -> None:
        """Auto-open Settings when pinned iface missing on multi-homed host; a locked station opens nothing."""
        from openfollow.surface_lock import SurfaceLock

        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._surface_lock = SurfaceLock(locked)
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="ghost0")

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "get_local_ipv4_addresses",
            lambda: {"127.0.0.1", "10.0.0.1"},
        )
        # ≥2 non-loopback candidates → ambiguous → prompt.
        monkeypatch.setattr(
            net_utils,
            "list_iface_ipv4",
            lambda: [("eth0", "10.0.0.1"), ("wlan0", "10.0.0.2")],
        )
        monkeypatch.setattr(
            net_utils,
            "get_primary_local_ipv4",
            lambda default="": "10.0.0.1",
        )

        banners: list[str] = []
        monkeypatch.setattr(
            app_module,
            "runtime_enter_settings_menu",
            lambda a, *, banner="", action="": banners.append(banner),
        )
        app.run()
        assert len(banners) == (0 if locked else 1)
        assert all("ghost0" in banner for banner in banners)

    def test_a_mac_with_one_nic_is_not_made_ambiguous_by_loopback(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="ghost0")

        from openfollow import net_utils

        monkeypatch.setattr(net_utils, "LOOPBACK_OFFERED", True)
        monkeypatch.setattr(net_utils, "get_local_ipv4_addresses", lambda: {"127.0.0.1", "10.0.0.1"})
        monkeypatch.setattr(net_utils, "list_iface_ipv4", lambda: [("en0", "10.0.0.1"), ("lo0", "127.0.0.1")])
        monkeypatch.setattr(net_utils, "get_primary_local_ipv4", lambda default="": "10.0.0.1")
        banners: list[str] = []
        monkeypatch.setattr(
            app_module, "runtime_enter_settings_menu", lambda a, *, banner="", action="": banners.append(banner)
        )
        app.run()
        assert banners == []

    def test_stale_pin_with_single_nic_proceeds_silently(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="ghost0")

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "get_local_ipv4_addresses",
            lambda: {"127.0.0.1", "10.0.0.1"},
        )
        monkeypatch.setattr(
            net_utils,
            "list_iface_ipv4",
            lambda: [("eth0", "10.0.0.1")],
        )
        monkeypatch.setattr(
            net_utils,
            "get_primary_local_ipv4",
            lambda default="": "10.0.0.1",
        )

        banners: list[str] = []
        monkeypatch.setattr(
            app_module,
            "runtime_enter_settings_menu",
            lambda a, *, banner="", action="": banners.append(banner),
        )
        app.run()
        assert banners == []
        # Degraded surface populated so the web UI / overlay can render
        # the advisory.
        assert app._psn_source_status == "primary"
        assert app._psn_source_resolved_ip == "10.0.0.1"
        assert "ghost0" in app._psn_source_banner

    def test_empty_iface_skips_check(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        # Default config leaves psn_source_iface="".
        banners: list[str] = []
        monkeypatch.setattr(
            app_module,
            "runtime_enter_settings_menu",
            lambda a, *, banner="", action="": banners.append(banner),
        )
        app.run()
        assert banners == []

    def test_offline_host_with_pin_logs_no_usable_ip_banner(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """Offline host shows "no usable interface" instead of Settings menu."""
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="eth0")

        from openfollow import net_utils

        _network_answers(monkeypatch, "")
        monkeypatch.setattr(net_utils, "list_iface_ipv4", lambda: [])
        monkeypatch.setattr(net_utils, "get_local_ipv4_addresses", lambda: {"127.0.0.1"})
        monkeypatch.setattr(net_utils, "get_primary_local_ipv4", lambda default="": "")
        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {},
        )

        banners: list[str] = []
        monkeypatch.setattr(
            app_module,
            "runtime_enter_settings_menu",
            lambda a, *, banner="", action="": banners.append(banner),
        )
        app.run()
        assert banners == []  # zero candidates → no Settings prompt
        assert app._psn_source_status == "none"
        assert app._psn_source_banner == "Pinned network interface 'eth0' is not available. No usable interface."

    def test_iface_pin_resolves_and_skips_settings(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """Live pinned iface resolves cleanly without prompts or degraded banner."""
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="eth0")

        import socket as _socket
        from types import SimpleNamespace

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {
                "eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")],
            },
        )
        monkeypatch.setattr(
            net_utils,
            "get_local_ipv4_addresses",
            lambda: {"192.168.178.59"},
        )

        banners: list[str] = []
        monkeypatch.setattr(
            app_module,
            "runtime_enter_settings_menu",
            lambda a, *, banner="", action="": banners.append(banner),
        )
        app.run()
        assert banners == []
        assert app._psn_source_status == "iface"
        assert app._psn_source_resolved_ip == "192.168.178.59"


# --------------------------------------------------------------------------- #
# _refresh_psn_source_advisory – keeps the PSN web advisory in sync with
# the active iface pin after live rebinds.
# --------------------------------------------------------------------------- #


class TestRefreshPsnSourceAdvisory:
    @staticmethod
    def _mock_ifaces(monkeypatch, mapping: dict[str, str]) -> None:
        import socket as _socket
        from types import SimpleNamespace

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {name: [SimpleNamespace(family=_socket.AF_INET, address=ip)] for name, ip in mapping.items()},
        )

    def test_clears_stale_banner_when_pin_becomes_live(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """Fixing a missed pin live clears the startup advisory on next refresh."""
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        # Simulate the startup state after a missed pin.
        app._psn_source_status = "primary"
        app._psn_source_resolved_ip = "10.0.0.1"
        app._psn_source_banner = "Pinned network interface 'ghost0' is not available."
        # Operator picked a live iface; config now reflects it.
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="eth0")
        self._mock_ifaces(monkeypatch, {"eth0": "192.168.1.5"})

        banner = app._refresh_psn_source_advisory()

        assert banner == ""
        assert app._psn_source_status == "iface"
        assert app._psn_source_resolved_ip == "192.168.1.5"
        assert app._psn_source_banner == ""

    def test_arms_banner_when_pin_goes_stale(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._psn_source_status = "iface"
        app._psn_source_banner = ""
        from dataclasses import replace

        app._config = replace(app._config, psn_source_iface="ghost0")
        # ghost0 absent; a different live NIC provides the fallback primary.
        self._mock_ifaces(monkeypatch, {"eth0": "10.0.0.7"})
        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "get_primary_local_ipv4",
            lambda default="": "10.0.0.7",
        )

        banner = app._refresh_psn_source_advisory()

        assert "ghost0" in banner
        assert app._psn_source_status == "primary"
        assert app._psn_source_resolved_ip == "10.0.0.7"
        assert "ghost0" in app._psn_source_banner

    def test_clears_everything_when_pin_removed(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        """Switching to auto-detect (empty iface) wipes the advisory –
        there is no pin left to warn about."""
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._psn_source_status = "primary"
        app._psn_source_resolved_ip = "10.0.0.1"
        app._psn_source_banner = "Pinned network interface 'ghost0' is not available."
        # Default config leaves psn_source_iface="".

        banner = app._refresh_psn_source_advisory()

        assert banner == ""
        assert app._psn_source_status == ""
        assert app._psn_source_resolved_ip == ""
        assert app._psn_source_banner == ""


# --------------------------------------------------------------------------- #
# _on_close delegates to shutdown
# --------------------------------------------------------------------------- #


class TestOnClose:
    def test_on_close_invokes_services_shutdown(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._on_close({})
        assert "shutdown" in app._runtime_services.calls


# --------------------------------------------------------------------------- #
# Event + mode delegators
#
# Each method in OpenFollowApp forwards to a ``runtime_*`` helper imported
# at module load time.  We patch the helper, call the method, and assert
# the forwarded payload – that's the entirety of the delegator's contract.
# --------------------------------------------------------------------------- #


class TestDelegators:
    @pytest.mark.parametrize(
        ("method_name", "helper_name", "call_args"),
        [
            ("_animate", "runtime_animate", ()),
            ("_check_restart_request", "runtime_check_restart_request", ()),
            ("_run_housekeeping", "runtime_housekeeping", ()),
            ("_check_update_request", "runtime_check_update_request", ()),
            ("_check_button_detection_request", "runtime_check_button_detection_request", ()),
            ("_check_controller_slot_actions", "runtime_check_controller_slot_actions", ()),
            ("_check_camera_setup_requests", "runtime_check_camera_setup_requests", ()),
            ("_check_latency_requests", "runtime_check_latency_requests", ()),
            ("_process_source_selection_input", "runtime_process_source_selection_input", ()),
            ("_enter_source_selection", "runtime_enter_source_selection", ()),
            ("_enter_button_detection", "runtime_enter_button_detection", ()),
            ("_process_button_detection", "runtime_process_button_detection", ()),
            ("_exit_button_detection", "runtime_exit_button_detection", ()),
            ("_enter_settings_menu", "runtime_enter_settings_menu", ()),
            ("_exit_settings_menu", "runtime_exit_settings_menu", ()),
            ("_process_settings_menu_input", "runtime_process_settings_menu_input", ()),
            ("_enter_source_type_selection", "runtime_enter_source_type_selection", ()),
            ("_exit_source_type_selection", "runtime_exit_source_type_selection", ()),
            ("_process_source_type_selection_input", "runtime_process_source_type_selection_input", ()),
            ("_confirm_source_type_selection", "runtime_confirm_source_type_selection", ()),
            ("_enter_url_editor", "runtime_enter_url_editor", ()),
            ("_exit_url_editor", "runtime_exit_url_editor", ()),
            ("_cancel_url_editor", "runtime_cancel_url_editor", ()),
            ("_confirm_url_editor", "runtime_confirm_url_editor", ()),
            ("_enter_field_choice_picker", "runtime_enter_field_choice_picker", ()),
            ("_exit_field_choice_picker", "runtime_exit_field_choice_picker", ()),
            ("_cancel_field_choice_picker", "runtime_cancel_field_choice_picker", ()),
            ("_confirm_field_choice_picker", "runtime_confirm_field_choice_picker", ()),
            ("_process_field_choice_picker_input", "runtime_process_field_choice_picker_input", ()),
            ("_enter_browser", "runtime_enter_browser", ()),
            ("_exit_browser", "runtime_exit_browser", ()),
            ("_process_browser_input", "runtime_process_browser_input", ()),
            ("_check_video_disconnect_banner", "runtime_check_video_disconnect_banner", ()),
            ("_restart_app", "runtime_restart_app", ()),
            ("_check_config_reload", "runtime_check_config_reload", ()),
            ("_check_marker_speeds_persist", "runtime_check_marker_speeds_persist", ()),
            ("_publish_control_values", "runtime_publish_control_values", ()),
            ("_check_frame_loop_stall", "runtime_check_frame_loop_stall", ()),
            ("_run_frame", "runtime_run_frame", ()),
        ],
    )
    def test_no_arg_delegators(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
        method_name: str,
        helper_name: str,
        call_args: tuple,
    ) -> None:
        hits: list[Any] = []
        monkeypatch.setattr(app_module, helper_name, lambda *a, **kw: hits.append(a))

        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        getattr(app, method_name)(*call_args)
        assert len(hits) == 1
        # All helpers take ``app`` as first arg.
        assert hits[0][0] is app

    def test_enter_settings_menu_forwards_the_banner_and_its_step(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        hits: list[dict[str, str]] = []
        monkeypatch.setattr(app_module, "runtime_enter_settings_menu", lambda _app, **kw: hits.append(kw))

        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._enter_settings_menu(banner="Seen.", action="Do this.")
        assert hits == [{"banner": "Seen.", "action": "Do this."}]

    @pytest.mark.parametrize("verdict", [True, False])
    def test_run_frame_forwards_the_helpers_verdict(
        self,
        patched_ctor,  # noqa: ANN001
        monkeypatch: pytest.MonkeyPatch,
        verdict: bool,
    ) -> None:
        """GLib reads this return value to decide whether to keep the frame
        clock armed. A delegator that dropped the ``return`` would hand back
        None, the source would be removed, and marker state would freeze with
        every output still transmitting - the failure the frame clock exists to
        prevent, reintroduced one keyword away."""
        monkeypatch.setattr(app_module, "runtime_run_frame", lambda _app: verdict)

        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        assert app._run_frame() is verdict

    def test_observe_network_planes_delegates_to_services(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        """Housekeeping drives this ~10x/s; it must reach the observer that
        keeps each plane on its configured interface."""
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        hits: list[int] = []
        app._runtime_services.observe_network_planes = lambda: hits.append(1)
        app._observe_network_planes()
        assert hits == [1]

    def test_poll_recording_delegates_to_services(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        hits: list[int] = []
        app._runtime_services.poll_recording = lambda: hits.append(1)
        app._poll_recording()
        assert hits == [1]

    @pytest.mark.parametrize(
        ("method_name", "helper_name", "payload"),
        [
            ("_on_key_down", "runtime_on_key_down", {"key": "a"}),
            ("_on_key_up", "runtime_on_key_up", {"key": "a"}),
            ("_on_wheel", "runtime_on_wheel", {"dy": 1.0}),
            ("_on_pointer_down", "runtime_on_pointer_down", {"x": 1, "y": 2}),
            ("_on_pointer_move", "runtime_on_pointer_move", {"x": 3, "y": 4}),
            ("_on_pointer_up", "runtime_on_pointer_up", {"x": 5, "y": 6}),
            ("_on_resize", "runtime_on_resize", {"width": 800, "height": 600}),
        ],
    )
    def test_event_delegators_pass_event_dict(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
        method_name: str,
        helper_name: str,
        payload: dict,
    ) -> None:
        received: list[dict] = []
        monkeypatch.setattr(app_module, helper_name, lambda app, ev: received.append(ev))
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        getattr(app, method_name)(payload)
        assert received == [payload]

    def test_handle_key_press_forwards_key_string(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        received: list[str] = []
        monkeypatch.setattr(
            app_module,
            "runtime_handle_key_press",
            lambda app, key: received.append(key),
        )
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._handle_key_press("Escape")
        assert received == ["Escape"]

    def test_process_input_forwards_dt(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        received: list[float] = []
        monkeypatch.setattr(
            app_module,
            "runtime_process_input",
            lambda app, dt: received.append(dt),
        )
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._process_input(0.0167)
        assert received == [0.0167]

    def test_adjust_move_speed_forwards_direction(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        # Thread marker_id to runtime for gamepad bumper resolution.
        move_calls: list[tuple[int, int | None]] = []
        monkeypatch.setattr(
            app_module,
            "runtime_adjust_move_speed",
            lambda app, d, *, marker_id=None: move_calls.append((d, marker_id)),
        )
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app.adjust_move_speed(1)
        app.adjust_move_speed(-1, marker_id=3)
        assert move_calls == [(1, None), (-1, 3)]

    def test_get_marker_move_speed_returns_per_marker_value_or_default(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        """get_marker_move_speed falls back to global when marker has no override."""
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config.marker.max_speed = 10.0
        app._config.marker.move_speed = 2.0
        app._config.marker_move_speeds = {5: 4.5}
        assert app.get_marker_move_speed(5) == pytest.approx(4.5)
        assert app.get_marker_move_speed(99) == pytest.approx(2.0)
        assert app.get_marker_move_speed(None) == pytest.approx(2.0)

    def test_a_lowered_max_speed_applies_to_every_marker_at_once(
        self,
        patched_ctor,  # noqa: ANN001
    ) -> None:
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._config.marker.max_speed = 3.0
        app._config.marker.move_speed = 2.0
        app._config.marker_move_speeds = {5: 3.0, 6: 0.5}
        app._config.marker.max_speed = 1.0
        assert [app.get_marker_move_speed(marker_id) for marker_id in (5, 6, 99, None)] == [1.0, 0.5, 1.0, 1.0]
        # The next step counts from the speed in use, not from the one before the change.
        app.adjust_move_speed(-1, marker_id=5)
        assert app.get_marker_move_speed(5) == pytest.approx(0.9)

    def test_run_deb_update_forwards_request(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        received: list[dict] = []
        monkeypatch.setattr(
            app_module,
            "runtime_run_deb_update",
            lambda app, req: received.append(req),
        )
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._run_deb_update({"kind": "deb", "service_name": "openfollow"})
        assert received == [{"kind": "deb", "service_name": "openfollow"}]

    def test_run_local_update_forwards_request(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        received: list[dict] = []
        monkeypatch.setattr(
            app_module,
            "runtime_run_local_update",
            lambda app, req: received.append(req),
        )
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        req = {"kind": "deb-local", "service_name": "openfollow", "deb_path": "/tmp/openfollow-update-x.deb"}
        app._run_local_update(req)
        assert received == [req]

    def test_get_default_marker_position_forwards(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setattr(
            app_module,
            "runtime_get_default_marker_position",
            lambda app: (1.0, 2.0, 3.0),
        )
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        assert app._get_default_marker_position() == (1.0, 2.0, 3.0)

    def test_get_config_mtime_forwards(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setattr(app_module, "runtime_get_config_mtime", lambda app: 123.45)
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        assert app._get_config_mtime() == pytest.approx(123.45)

    def test_normalize_key_is_static_delegator(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setattr(app_module, "runtime_normalize_key", lambda key: key.upper())
        assert OpenFollowApp._normalize_key("h") == "H"

    def test_run_native_loop_forwards_self(
        self,
        patched_ctor,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        received: list[OpenFollowApp] = []
        monkeypatch.setattr(app_module, "runtime_run_native_loop", lambda app: received.append(app))
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        app._run_native_loop()
        assert received == [app]


def test_the_system_hostname_follows_the_station_name_from_boot() -> None:
    named: list[str] = []
    fake = SimpleNamespace(
        _runtime_services=SimpleNamespace(sync_system_hostname=named.append),
        _config=SimpleNamespace(psn_system_name="Station X"),
    )
    OpenFollowApp._sync_system_hostname(fake)
    assert named == ["Station X"]


class TestBlurHandler:
    """``_on_blur`` clears held keys when the window loses focus."""

    def test_on_blur_clears_keyboard_when_input_manager_present(self, patched_ctor) -> None:  # noqa: ANN001
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        cleared: list[bool] = []
        app._input_manager = SimpleNamespace(
            keyboard_handler=SimpleNamespace(clear=lambda: cleared.append(True)),
        )
        app._on_blur({})
        assert cleared == [True]

    def test_on_blur_noop_without_input_manager(self, patched_ctor) -> None:  # noqa: ANN001
        app = OpenFollowApp(config_path=patched_ctor.cfg_path)
        assert app._input_manager is None
        app._on_blur({})  # must not raise


def test_startup_reconciles_the_station_fqdn() -> None:
    """The DHCP side is brought in line with the config at every start, by the runtime services."""
    asked: list[str] = []
    fake = SimpleNamespace(
        _runtime_services=SimpleNamespace(reconcile_station_fqdn=asked.append),
        _config=SimpleNamespace(station_fqdn="of-1.stage.example.com"),
    )
    OpenFollowApp._reconcile_station_fqdn(fake)
    assert asked == ["of-1.stage.example.com"]


def test_a_restore_cut_short_is_put_right_before_the_catalog_loads(patched_ctor) -> None:  # noqa: ANN001
    state = Path(patched_ctor.cfg_path).parent
    staged = state / ".lens-calibrations.abcd1234.restore"
    staged.mkdir()
    (staged / "tele.json").write_text("{}", encoding="utf-8")
    (state / ".markers.toml.efgh5678.restore").write_text("[[marker]]\nid = 3\n", encoding="utf-8")
    # The restore had committed; its journal names the catalog.
    (state / ".restore-commit").write_text(json.dumps({"catalog": str(state / "markers.toml")}), encoding="utf-8")

    OpenFollowApp(config_path=patched_ctor.cfg_path)

    assert [p.name for p in (state / "lens-calibrations").iterdir()] == ["tele.json"]
    assert (state / "markers.toml").read_text(encoding="utf-8") == "[[marker]]\nid = 3\n"
    assert sorted(p.name for p in state.iterdir() if p.name.startswith(".")) == []


def test_a_new_instance_starts_with_nothing_a_restore_held(patched_ctor) -> None:  # noqa: ANN001
    from openfollow import restore_hold

    restore_hold.hold(patched_ctor.cfg_path)  # an instance that crashed in its restart's grace
    OpenFollowApp(config_path=patched_ctor.cfg_path)
    assert not restore_hold.is_held(patched_ctor.cfg_path)
