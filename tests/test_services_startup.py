# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Integration tests for ``AppRuntimeServices`` construction and startup wiring:
GStreamer-availability guard, canvas/fullscreen setup, network-adapter selection
and state providers, privilege-broker wiring, and the network apply/renew handlers.
"""

from __future__ import annotations

import errno
import logging
import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import send_psn_tracker

import openfollow.privilege.broker as broker_module
import openfollow.services as services_module
from openfollow import net_utils
from openfollow.configuration import AppConfig
from openfollow.net_egress import Egress
from openfollow.network.adapter import ApplyResult, NetworkAdapter

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("every_feature_on")]


class _ReadOnlyAdapter(NetworkAdapter):
    """A backend the tests below give only the reads they need."""

    def apply_ipv4(self, iface, config):
        return ApplyResult(ok=False)

    def renew_lease(self, iface):
        return ApplyResult(ok=False)


class _FakeWindow:
    def __init__(self, width: int, height: int, title: str = "OpenFollow") -> None:
        self.width = width
        self.height = height
        self.title = title
        self.fullscreen_called = False
        self.handlers: dict[str, list] = {}
        self.pointer_base_visible: bool | None = None

    def add_event_handler(self, handler, event_type: str) -> None:  # noqa: ANN001
        self.handlers.setdefault(event_type, []).append(handler)

    def set_title(self, title: str) -> None:
        self.title = title

    def set_pointer_base_visible(self, visible: bool) -> None:
        self.pointer_base_visible = visible

    def fullscreen(self) -> None:
        self.fullscreen_called = True


class _DummyApp:
    def __init__(self, *, web_commands=None) -> None:
        self._config = AppConfig(psn_system_name="OpenFollow Test")
        self._canvas = None
        # web_commands read at construction; privilege broker wires
        # password prompter to the same queue the web UI uses.
        self._web_commands = web_commands

    def _on_key_down(self, _event: dict) -> None:
        pass

    def _on_key_up(self, _event: dict) -> None:
        pass

    def _on_wheel(self, _event: dict) -> None:
        pass

    def _on_resize(self, _event: dict) -> None:
        pass

    def _on_pointer_down(self, _event: dict) -> None:
        pass

    def _on_pointer_move(self, _event: dict) -> None:
        pass

    def _on_pointer_up(self, _event: dict) -> None:
        pass

    def _on_close(self, _event: dict) -> None:
        pass

    def _on_blur(self, _event: dict) -> None:
        pass


def test_runtime_services_exit_when_gstreamer_is_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(services_module, "gst_runtime_available", lambda: False)
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_setup_gc_tuning",
        staticmethod(lambda: None),
    )

    with pytest.raises(SystemExit):
        services_module.AppRuntimeServices(_DummyApp())


@pytest.mark.parametrize(
    ("is_pi", "kiosk", "fullscreen"),
    [
        (True, None, True),
        (False, "1", True),
        (False, None, False),
        (False, "0", False),
        (False, "", False),
    ],
    ids=["pi", "kiosk-session", "desktop", "kiosk-off", "kiosk-empty"],
)
def test_init_canvas_goes_fullscreen_on_a_pi_or_under_the_kiosk_session(
    monkeypatch, is_pi: bool, kiosk: str | None, fullscreen: bool
) -> None:
    """Under the kiosk session the window is fullscreen on any host, so it has
    no title bar and no close button that would end the session."""
    monkeypatch.setattr(services_module, "gst_runtime_available", lambda: True)
    monkeypatch.setattr(services_module, "GtkNativeSinkWindow", _FakeWindow)
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_setup_gc_tuning",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_is_raspberry_pi",
        staticmethod(lambda: is_pi),
    )
    if kiosk is None:
        monkeypatch.delenv(services_module.KIOSK_ENV, raising=False)
    else:
        monkeypatch.setenv(services_module.KIOSK_ENV, kiosk)

    app = _DummyApp()
    services = services_module.AppRuntimeServices(app)
    services.init_canvas()

    assert isinstance(app._canvas, _FakeWindow)
    assert app._canvas.fullscreen_called is fullscreen


def _init_canvas_with_mouse(monkeypatch, *, mouse_enabled: bool) -> _FakeWindow:
    monkeypatch.setattr(services_module, "gst_runtime_available", lambda: True)
    monkeypatch.setattr(services_module, "GtkNativeSinkWindow", _FakeWindow)
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_setup_gc_tuning",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_is_raspberry_pi",
        staticmethod(lambda: False),
    )
    app = _DummyApp()
    app._config.controller.mouse_enabled = mouse_enabled
    services = services_module.AppRuntimeServices(app)
    services.init_canvas()
    return app._canvas


def test_init_canvas_hides_pointer_when_mouse_disabled(monkeypatch) -> None:
    canvas = _init_canvas_with_mouse(monkeypatch, mouse_enabled=False)
    assert canvas.pointer_base_visible is False


def test_init_canvas_shows_pointer_when_mouse_enabled(monkeypatch) -> None:
    """With mouse input on, the operator needs the pointer to aim, so
    startup leaves it visible."""
    canvas = _init_canvas_with_mouse(monkeypatch, mouse_enabled=True)
    assert canvas.pointer_base_visible is True


# Network adapter wiring + state provider
def _build_services_with_psutil_backend(monkeypatch) -> services_module.AppRuntimeServices:
    """Construct AppRuntimeServices with the psutil backend forced.

    Side-steps the GStreamer / GC guards so the constructor reaches the
    network-adapter wiring path under test.
    """
    monkeypatch.setattr(services_module, "gst_runtime_available", lambda: True)
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_setup_gc_tuning",
        staticmethod(lambda: None),
    )
    monkeypatch.setenv("OPENFOLLOW_NETWORK_BACKEND", "psutil")
    return services_module.AppRuntimeServices(_DummyApp())


def test_network_adapter_property_returns_wired_adapter(monkeypatch) -> None:
    """Network adapter property exposes the selected backend."""
    services = _build_services_with_psutil_backend(monkeypatch)
    from openfollow.network.psutil_adapter import PsutilReadOnlyAdapter

    assert isinstance(services.network_adapter, PsutilReadOnlyAdapter)


def test_network_backend_choice_defaults_to_auto_without_config(monkeypatch) -> None:
    """Static helper must tolerate the no-config / no-network-section case."""
    from openfollow.services import AppRuntimeServices

    class _NoCfg:
        pass

    assert AppRuntimeServices._network_backend_choice(_NoCfg()) == "auto"


def test_network_backend_choice_reads_config_value(monkeypatch) -> None:
    from types import SimpleNamespace

    from openfollow.configuration import NetworkConfig
    from openfollow.services import AppRuntimeServices

    app = SimpleNamespace(_config=SimpleNamespace(network=NetworkConfig(backend="dhcpcd")))
    assert AppRuntimeServices._network_backend_choice(app) == "dhcpcd"


def test_network_backend_choice_falls_back_when_section_missing(monkeypatch) -> None:
    """``[network]`` may legitimately be absent in older configs."""
    from types import SimpleNamespace

    from openfollow.services import AppRuntimeServices

    app = SimpleNamespace(_config=SimpleNamespace())  # no .network attribute
    assert AppRuntimeServices._network_backend_choice(app) == "auto"


def test_network_state_provider_returns_none_when_no_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    assert services._network_state_provider() is None


def test_network_state_provider_returns_empty_when_no_interfaces(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return []

        def is_writable(self):
            return False

        def get_state(self, _iface):
            return None

    services._network_adapter = _FakeAdapter()
    snapshot = services._network_state_provider()
    assert snapshot == {"interfaces": [], "writable": False}


def test_network_state_provider_returns_full_state(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)

    from openfollow.network.adapter import (
        Ipv4Config,
        Ipv4Method,
        LeaseInfo,
        NetworkInterface,
        NetworkState,
    )

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake-dhcpcd"

        def list_interfaces(self):
            return [
                NetworkInterface(name="eth0", mac="aa:bb", kind="ethernet", is_up=True),
            ]

        def is_writable(self):
            return True

        def get_state(self, iface):
            return NetworkState(
                interface=NetworkInterface(name=iface, mac="aa:bb", kind="ethernet", is_up=True),
                ipv4=Ipv4Config(
                    method=Ipv4Method.DHCP,
                    address="192.168.1.50",
                    prefix=24,
                    router="192.168.1.1",
                    dns=("8.8.8.8",),
                ),
                lease=LeaseInfo(
                    address="192.168.1.50",
                    prefix=24,
                    router="192.168.1.1",
                    dns=("8.8.8.8",),
                    lease_seconds_remaining=600,
                ),
            )

    services._network_adapter = _FakeAdapter()
    snap = services._network_state_provider()
    assert snap["active_interface"] == "eth0"
    assert snap["address"] == "192.168.1.50"
    assert snap["method"] == "DHCP"
    assert snap["lease_remaining"] == 600
    assert snap["backend"] == "fake-dhcpcd"


def test_network_state_provider_filters_loopback(monkeypatch) -> None:
    """The ``_network_state_provider`` must skip loopback and pick the first real
    ``is_up`` interface to surface the correct device address in the web Overview."""
    services = _build_services_with_psutil_backend(monkeypatch)
    from openfollow.network.adapter import (
        Ipv4Config,
        Ipv4Method,
        NetworkInterface,
        NetworkState,
    )

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [
                NetworkInterface(name="lo", mac=None, kind=None, is_up=True),
                NetworkInterface(name="eth0", mac="aa:bb", kind="ethernet", is_up=True),
            ]

        def is_writable(self):
            return True

        def get_state(self, iface):
            return NetworkState(
                interface=NetworkInterface(name=iface, mac=None, kind=None, is_up=True),
                ipv4=Ipv4Config(method=Ipv4Method.DHCP, address="192.168.1.50", prefix=24),
                lease=None,
            )

    services._network_adapter = _FakeAdapter()
    snap = services._network_state_provider()
    assert snap["active_interface"] == "eth0"
    assert snap["interfaces"] == ["eth0"]


def test_network_state_provider_returns_empty_when_only_loopback(monkeypatch) -> None:
    """If the host only exposes loopback (e.g. CI sandboxes), surface
    an empty snapshot rather than picking ``lo`` as ``chosen``."""
    services = _build_services_with_psutil_backend(monkeypatch)
    from openfollow.network.adapter import NetworkInterface

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [NetworkInterface(name="lo", mac=None, kind="loopback", is_up=True)]

        def is_writable(self):
            return False

        def get_state(self, _iface):
            return None

    services._network_adapter = _FakeAdapter()
    snap = services._network_state_provider()
    assert snap == {"interfaces": [], "writable": False}


def test_network_state_provider_when_get_state_returns_none(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    from openfollow.network.adapter import NetworkInterface

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake-nm"

        def list_interfaces(self):
            return [
                NetworkInterface(name="eth0", mac=None, kind=None, is_up=False),
                NetworkInterface(name="wlan0", mac=None, kind=None, is_up=False),
            ]

        def is_writable(self):
            return True

        def get_state(self, _iface):
            return None

    services._network_adapter = _FakeAdapter()
    snap = services._network_state_provider()
    assert snap == {
        "interfaces": ["eth0", "wlan0"],
        "writable": True,
        "backend": "fake-nm",
    }


# Privilege broker wiring
def test_privilege_broker_property_returns_broker(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    from openfollow.privilege import PrivilegeBroker

    assert isinstance(services.privilege_broker, PrivilegeBroker)


def test_privilege_states_provider_returns_value_dict(monkeypatch) -> None:
    """``_privilege_states_provider`` flattens the broker's enum
    snapshot into a ``{name: state.value}`` dict the templates can
    diff against string literals."""
    services = _build_services_with_psutil_backend(monkeypatch)
    states = services._privilege_states_provider()
    assert isinstance(states, dict)
    # Every value must be a string (the enum's ``.value``), never an
    # Enum member – bottle templates compare to strings.
    assert all(isinstance(v, str) for v in states.values())


@pytest.mark.parametrize(("installed", "shown"), [(True, False), (False, True)])
def test_privilege_warning_provider_reads_the_running_broker(monkeypatch, installed: bool, shown: bool) -> None:
    from openfollow.privilege import readiness

    services = _build_services_with_psutil_backend(monkeypatch)
    monkeypatch.setattr(readiness, "sudo_installed", lambda: installed)
    assert (services._privilege_warning_provider() is readiness.NO_SUDO) is shown


def test_privilege_states_provider_returns_empty_without_broker(monkeypatch) -> None:
    """Test the defensive ``broker is None`` branch – when called
    before broker init completes (e.g. mid-bootstrap) the provider
    short-circuits to an empty dict instead of raising."""
    services = _build_services_with_psutil_backend(monkeypatch)
    delattr(services, "_privilege_broker")
    assert services._privilege_states_provider() == {}


# Autostart providers (boot-enablement read + write for the General tab)


def _stub_autostart(monkeypatch, *, read=None, write=None) -> None:
    import openfollow.privilege.autostart as autostart_module

    if read is not None:
        monkeypatch.setattr(autostart_module, "read_autostart", read)
    if write is not None:
        monkeypatch.setattr(autostart_module, "set_autostart", write)


def test_autostart_state_provider_flattens_the_host_read(monkeypatch) -> None:
    """Templates compare plain values, so the dataclass is flattened here."""
    from openfollow.privilege.autostart import AutostartState

    services = _build_services_with_psutil_backend(monkeypatch)
    seen: list[str] = []

    def _read(name):
        seen.append(name)
        return AutostartState(available=True, enabled=True, reason="")

    _stub_autostart(monkeypatch, read=_read)
    assert services._autostart_state_provider("openfollow") == {
        "available": True,
        "enabled": True,
        "reason": "",
    }
    assert seen == ["openfollow"]


def test_handle_autostart_apply_reports_the_state_after_the_write(monkeypatch) -> None:
    from openfollow.privilege.autostart import AutostartState

    services = _build_services_with_psutil_backend(monkeypatch)
    calls: list[tuple[str, bool]] = []

    def _write(_broker, name, *, enabled):
        calls.append((name, enabled))
        return AutostartState(available=True, enabled=enabled, reason="")

    _stub_autostart(monkeypatch, write=_write)
    result = services._handle_autostart_apply("openfollow", False)
    assert calls == [("openfollow", False)]
    assert result == {"ok": True, "error": "", "available": True, "enabled": False, "reason": ""}


def test_handle_autostart_apply_refuses_success_when_the_host_disagrees(monkeypatch) -> None:
    """A zero exit from systemctl is not the same as the setting having taken.

    Reporting ok on the exit code alone renders a success banner announcing the
    opposite of the switch drawn beside it.
    """
    from openfollow.privilege.autostart import AutostartState

    services = _build_services_with_psutil_backend(monkeypatch)
    _stub_autostart(
        monkeypatch,
        write=lambda _broker, _name, *, enabled: AutostartState(available=True, enabled=False, reason=""),
    )
    result = services._handle_autostart_apply("openfollow", True)
    assert result["ok"] is False
    assert result["error"] == "The station accepted the change but did not apply it."
    assert result["enabled"] is False


def test_handle_autostart_apply_surfaces_a_host_that_became_unswitchable(monkeypatch) -> None:
    """When the post-write read says why it can't be switched, that beats the
    generic "did not apply" sentence."""
    from openfollow.privilege.autostart import AutostartState

    services = _build_services_with_psutil_backend(monkeypatch)
    _stub_autostart(
        monkeypatch,
        write=lambda _broker, _name, *, enabled: AutostartState(
            available=False, enabled=False, reason="This service is masked on this host."
        ),
    )
    result = services._handle_autostart_apply("openfollow", True)
    assert result["ok"] is False
    assert result["error"] == "This service is masked on this host."


def test_handle_autostart_apply_rereads_the_host_when_the_write_fails(monkeypatch) -> None:
    """A refused change still has to answer with where the host actually is."""
    from openfollow.privilege.autostart import AutostartState
    from openfollow.privilege.broker import PrivilegeError

    services = _build_services_with_psutil_backend(monkeypatch)

    def _write(_broker, _name, *, enabled):
        raise PrivilegeError("Disable a systemd unit: Interactive authentication required.")

    _stub_autostart(
        monkeypatch,
        read=lambda _name: AutostartState(available=True, enabled=True, reason=""),
        write=_write,
    )
    result = services._handle_autostart_apply("openfollow", False)
    assert result["ok"] is False
    assert result["error"] == "Interactive authentication required."
    assert result["enabled"] is True


def test_handle_autostart_apply_without_a_broker_answers_the_full_shape(monkeypatch) -> None:
    """The renderer reads state keys unconditionally, so every path carries them."""
    services = _build_services_with_psutil_backend(monkeypatch)
    delattr(services, "_privilege_broker")
    result = services._handle_autostart_apply("openfollow", True)
    assert result["ok"] is False
    assert result["available"] is False
    assert result["enabled"] is False
    assert result["reason"] == result["error"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            f"Disable a systemd unit: {broker_module.PROMPT_CANCELLED_DETAIL}",
            "Cancelled - the setting was not changed.",
        ),
        ("Enable a systemd unit: Failed to enable unit.", "Failed to enable unit."),
        ("no colon here", "no colon here"),
        ("Enable a systemd unit: ", "The setting could not be changed."),
    ],
)
def test_autostart_failure_text_drops_the_capability_prefix(raw: str, expected: str) -> None:
    """The broker's prefix names internal plumbing; the operator reads the reason."""
    assert services_module._autostart_failure_text(Exception(raw)) == expected


def test_autostart_failure_text_does_not_promise_a_timeout_changed_nothing() -> None:
    """A command timeout may have applied the setting.

    Reporting it as "not changed" would sit above a switch showing the new
    state - the same contradiction the post-write check exists to prevent. Only
    a dismissed password prompt can promise nothing happened.
    """
    text = services_module._autostart_failure_text(Exception("Enable a systemd unit: timed out after 10s."))
    assert text == "timed out after 10s."


# Privilege prompter closure (created during init)
class _FakeWebCommands:
    """Stand-in for :class:`WebCommandQueue` that records calls without
    threading or events. Used to exercise the ``_prompt_for_password``
    closure registered on the broker at init."""

    def __init__(self, *, request_ok: bool = True, password: str | None = "hunter2") -> None:
        self.request_ok = request_ok
        self.password = password
        self.request_calls: list[tuple[str, str]] = []
        self.consume_calls: list[float] = []

    def request_privilege_password(self, *, reason: str, capability_name: str) -> bool:
        self.request_calls.append((reason, capability_name))
        return self.request_ok

    def consume_privilege_password(self, timeout: float):
        self.consume_calls.append(timeout)
        return self.password


def _build_services_with_web_commands(monkeypatch, web_commands):
    monkeypatch.setattr(services_module, "gst_runtime_available", lambda: True)
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_setup_gc_tuning",
        staticmethod(lambda: None),
    )
    monkeypatch.setenv("OPENFOLLOW_NETWORK_BACKEND", "psutil")
    app = _DummyApp(web_commands=web_commands)
    return services_module.AppRuntimeServices(app)


def test_prompter_returns_password_when_request_accepted(monkeypatch) -> None:
    """Happy path: broker calls the closure → it requests a prompt →
    queue accepts → consume returns the operator's password."""
    web = _FakeWebCommands(request_ok=True, password="hunter2")
    services = _build_services_with_web_commands(monkeypatch, web)
    from openfollow.privilege.capabilities import SERVICE_RESTART

    result = services._privilege_broker._prompter(SERVICE_RESTART, "Restart service")
    assert result == "hunter2"
    assert web.request_calls == [("Restart service", "service.restart")]
    assert web.consume_calls == [300.0]


def test_prompter_returns_none_when_queue_busy(monkeypatch) -> None:
    """When another prompt is already in flight, the closure refuses
    rather than parking and showing the wrong reason text."""
    web = _FakeWebCommands(request_ok=False)
    services = _build_services_with_web_commands(monkeypatch, web)
    from openfollow.privilege.capabilities import SERVICE_RESTART

    result = services._privilege_broker._prompter(SERVICE_RESTART, "x")
    assert result is None
    assert web.consume_calls == []


def test_prompter_short_circuits_when_web_commands_missing(monkeypatch) -> None:
    """Defensive branch – if web_commands is somehow None (test /
    headless construction path) the closure returns None instead of
    raising AttributeError."""
    services = _build_services_with_web_commands(monkeypatch, web_commands=None)
    assert services._privilege_broker._prompter is None


# format_lease_remaining: the web card's and the Operator Screen's lease
class TestFormatLeaseRemaining:
    """Compact human label for DHCP lease seconds-remaining. Covers
    every branch – the NM lease bug surfaced as "29664461 min" in the
    on-device screenshot because the previous renderer divided raw
    epoch by 60. The helper is the single source of truth now."""

    def test_none_returns_none(self) -> None:
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(None) is None

    def test_zero_renders_as_seconds(self) -> None:
        """Clamped lease shows 0s so the operator sees the lease is
        actively expiring rather than a stale display."""
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(0) == "0 s"

    def test_under_a_minute_renders_seconds(self) -> None:
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(45) == "45 s"

    def test_under_an_hour_renders_minutes(self) -> None:
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(3 * 60) == "3 min"
        assert format_lease_remaining(59 * 60) == "59 min"

    def test_under_a_day_renders_hours_and_minutes(self) -> None:
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(2 * 3600 + 13 * 60) == "2h 13m"
        # Zero-pad the minute slot so columns align in operator-facing UIs.
        assert format_lease_remaining(5 * 3600 + 7 * 60) == "5h 07m"

    def test_multi_day_renders_days_and_hours(self) -> None:
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(3 * 86400 + 4 * 3600) == "3d 04h"

    def test_negative_input_clamps_to_zero(self) -> None:
        """Belt-and-braces: even if a caller passes a negative value
        (the NM adapter clamps to 0 on its side, but other future
        adapters might not), the helper still produces a clean label."""
        from openfollow.network.adapter import format_lease_remaining

        assert format_lease_remaining(-100) == "0 s"


# Web network write providers / handlers (services layer)
class _FakeWritableAdapter(NetworkAdapter):
    """Minimal writable NetworkAdapter stand-in for network handlers."""

    backend_name = "fake"

    def __init__(self, interfaces, state) -> None:
        self._ifaces = interfaces
        self._state = state
        self.applied: list = []
        self.renewed: list = []
        self.vlans: list = []
        self.vlans_created: list = []
        self.vlans_deleted: list = []
        self.forgotten: list = []
        self.vlan_support = True
        self.vlan_list_raises = False

    def list_interfaces(self):
        return list(self._ifaces)

    def get_state(self, iface):
        return self._state

    def is_writable(self) -> bool:
        return True

    def apply_ipv4(self, iface, config):
        from openfollow.network.adapter import ApplyResult

        self.applied.append((iface, config))
        return ApplyResult(ok=True)

    def renew_lease(self, iface):
        from openfollow.network.adapter import ApplyResult

        self.renewed.append(iface)
        return ApplyResult(ok=True)

    def supports_vlans(self) -> bool:
        return self.vlan_support

    def list_vlans(self):
        if self.vlan_list_raises:
            raise RuntimeError("nmcli exploded")
        return list(self.vlans)

    def create_vlan(self, parent, vlan_id):
        from openfollow.network.adapter import ApplyResult

        self.vlans_created.append((parent, vlan_id))
        return ApplyResult(ok=True)

    def delete_vlan(self, name):
        from openfollow.network.adapter import ApplyResult

        self.vlans_deleted.append(name)
        return ApplyResult(ok=True)

    def forget_interface(self, name):
        from openfollow.network.adapter import ApplyResult

        self.forgotten.append(name)
        return ApplyResult(ok=True)


def _iface(name="eth0", up=True):
    from openfollow.network.adapter import NetworkInterface

    return NetworkInterface(name=name, mac=None, kind="ether", is_up=up)


def test_network_config_provider_none_without_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    assert services._network_config_provider() is None


def test_network_config_provider_empty_interfaces(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = _FakeWritableAdapter([], None)
    assert services._network_config_provider() == {
        "interfaces": [],
        "writable": True,
        "backend": "fake",
    }


def test_network_config_provider_no_state(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = _FakeWritableAdapter([_iface()], None)
    cfg = services._network_config_provider()
    assert cfg["active_interface"] == "eth0"
    assert cfg["method"] == "dhcp" and cfg["address"] == ""
    assert cfg["prefix"] is None and cfg["lease_display"] is None


def test_network_config_provider_full_state_with_lease(monkeypatch) -> None:
    from openfollow.network.adapter import (
        Ipv4Config,
        Ipv4Method,
        LeaseInfo,
        NetworkState,
    )

    services = _build_services_with_psutil_backend(monkeypatch)
    iface = _iface()
    state = NetworkState(
        interface=iface,
        ipv4=Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
            dns=("1.1.1.1",),
        ),
        lease=LeaseInfo(
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
            dns=("1.1.1.1",),
            lease_seconds_remaining=3600,
        ),
    )
    services._network_adapter = _FakeWritableAdapter([iface], state)
    cfg = services._network_config_provider(iface="eth0")
    assert cfg["method"] == "static"
    assert cfg["address"] == "10.0.0.5" and cfg["prefix"] == 24
    assert cfg["router"] == "10.0.0.1" and cfg["dns"] == ["1.1.1.1"]
    assert cfg["writable"] is True
    assert cfg["lease_display"]  # non-empty formatted label


def test_handle_network_apply_writable_calls_adapter(monkeypatch) -> None:
    from openfollow.network.adapter import Ipv4Config, Ipv4Method

    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    services._network_adapter = fake
    config = Ipv4Config(method=Ipv4Method.DHCP)
    result = services._handle_network_apply("eth0", config)
    assert result.ok is True
    assert fake.applied == [("eth0", config)]


def test_handle_network_apply_read_only_host(monkeypatch) -> None:
    # The psutil backend is read-only.
    services = _build_services_with_psutil_backend(monkeypatch)
    from openfollow.network.adapter import Ipv4Config, Ipv4Method

    result = services._handle_network_apply(
        "eth0",
        Ipv4Config(method=Ipv4Method.DHCP),
    )
    assert result.ok is False and "Read-only" in result.message


def test_handle_network_apply_no_adapter(monkeypatch) -> None:
    from openfollow.network.adapter import Ipv4Config, Ipv4Method

    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    result = services._handle_network_apply(
        "eth0",
        Ipv4Config(method=Ipv4Method.DHCP),
    )
    assert result.ok is False and "No network adapter" in result.message


def test_handle_network_renew_writable_calls_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    services._network_adapter = fake
    result = services._handle_network_renew("eth0")
    assert result.ok is True and fake.renewed == ["eth0"]


def test_handle_network_renew_read_only_host(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    result = services._handle_network_renew("eth0")
    assert result.ok is False and "Read-only" in result.message


def test_handle_network_renew_no_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    result = services._handle_network_renew("eth0")
    assert result.ok is False and "No network adapter" in result.message


# ---------------------------------------------------------------------------
# Diagnostics providers wired into the web server
# ---------------------------------------------------------------------------


def test_online_sync_status_provider_reports_nothing_before_the_worker_exists(monkeypatch) -> None:
    """``init_web_server`` runs before ``init_online_sync``, so the provider is
    handed to the server while the worker is still absent. It has to read as
    "not wired" rather than raise on a bundle downloaded during startup."""
    services = _build_services_with_psutil_backend(monkeypatch)
    assert services._online_sync_status_provider() == {}


def test_online_sync_status_provider_returns_the_workers_health(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._online_sync = SimpleNamespace(health=lambda: {"online": True, "cycles": 3})
    assert services._online_sync_status_provider() == {"online": True, "cycles": 3}


def test_online_sync_status_provider_copies_the_health_mapping(monkeypatch) -> None:
    """The worker publishes an immutable snapshot; the dict built from it is
    still handed across a thread boundary, so the provider does not share one
    the caller could mutate."""
    services = _build_services_with_psutil_backend(monkeypatch)
    live = {"online": False}
    services._online_sync = SimpleNamespace(health=lambda: live)
    handed_out = services._online_sync_status_provider()
    handed_out["online"] = True
    assert live == {"online": False}


# Pi camera setup providers (Video Source -> Pi Camera -> Camera setup)


def _camera_state(**kw):  # noqa: ANN003, ANN202
    from openfollow.privilege.camera_config import CameraSetupState

    return CameraSetupState(available=True, sensors=("imx708", "ov5647"), **kw)


def _camera_services(monkeypatch):  # noqa: ANN001, ANN202
    return _build_services_with_web_commands(monkeypatch, services_module.WebCommandQueue())


def _stub_camera(monkeypatch, *, read=None, apply=None, restart=None) -> None:  # noqa: ANN001
    import openfollow.privilege.camera_config as config_module
    import openfollow.privilege.camera_setup as setup_module

    if read is not None:
        monkeypatch.setattr(config_module, "read_camera_setup", read)
    if apply is not None:
        monkeypatch.setattr(setup_module, "apply_camera", apply)
    if restart is not None:
        monkeypatch.setattr(setup_module, "restart_station", restart)


def test_camera_setup_state_provider_flattens_the_host_read(monkeypatch) -> None:  # noqa: ANN001
    from openfollow.privilege.camera_config import Camera

    ov = Camera("ov5647", "cam0")
    import openfollow.video.inputs.picam as picam_module

    services = _camera_services(monkeypatch)
    _stub_camera(monkeypatch, read=lambda: _camera_state(configured=ov, managed=True, active=(ov,), live=ov))
    detected = [{"model": "ov5647", "path": "/base/ov5647@36"}]
    monkeypatch.setattr(picam_module, "discover_cameras", lambda: detected)
    assert services._camera_setup_state_provider() == {
        "available": True,
        "reason": "",
        "sensors": ["imx708", "ov5647"],
        "configured": "ov5647,cam0",
        "managed": True,
        "active": ["ov5647,cam0"],
        "live": "ov5647,cam0",
        "pending": False,
        "detected": detected,
    }


@pytest.mark.parametrize("changed", [True, False])
def test_camera_setup_apply_rebuilds_the_pipeline_only_after_a_live_change(monkeypatch, changed) -> None:  # noqa: ANN001
    from openfollow.privilege.camera_config import Camera

    services = _camera_services(monkeypatch)
    seen: list[object] = []

    def _apply(_broker, choice, release):  # noqa: ANN001, ANN202
        seen.append(choice)
        return _camera_state(configured=choice), changed

    _stub_camera(monkeypatch, apply=_apply)
    result = services._handle_camera_setup_apply("ov5647,cam0")
    assert seen == [Camera("ov5647", "cam0")]
    assert (result["ok"], result["configured"]) == (True, "ov5647,cam0")
    assert services._app._web_commands.consume_video_rebuild_requested() is changed


def test_camera_setup_apply_automatic_passes_none(monkeypatch) -> None:  # noqa: ANN001
    services = _camera_services(monkeypatch)
    seen: list[object] = []
    _stub_camera(monkeypatch, apply=lambda _b, choice, release: (seen.append(choice) or _camera_state(), False))
    assert services._handle_camera_setup_apply("automatic")["ok"] is True
    assert seen == [None]


def test_camera_setup_apply_refuses_a_token_that_is_no_camera(monkeypatch) -> None:  # noqa: ANN001
    services = _camera_services(monkeypatch)
    _stub_camera(monkeypatch, read=_camera_state, apply=lambda *_a, **_kw: pytest.fail("must not apply"))
    result = services._handle_camera_setup_apply("../etc,cam0")
    assert (result["ok"], result["error"], result["available"]) == (
        False,
        "That is not a camera this station offers.",
        True,
    )


def test_camera_setup_apply_reports_a_refused_change(monkeypatch) -> None:  # noqa: ANN001
    from openfollow.privilege.broker import PrivilegeError

    def _refuse(*_a, **_kw):  # noqa: ANN002, ANN003, ANN202
        raise PrivilegeError("Name the Pi camera in the boot configuration: This user is not in the sudoers file.")

    services = _camera_services(monkeypatch)
    _stub_camera(monkeypatch, read=_camera_state, apply=_refuse)
    result = services._handle_camera_setup_apply("ov5647,cam0")
    assert (result["ok"], result["error"]) == (False, "This user is not in the sudoers file.")
    assert result["sensors"] == ["imx708", "ov5647"]  # re-read from the host
    assert services._app._web_commands.consume_video_rebuild_requested() is False


@pytest.mark.parametrize("refused", [False, True], ids=["applied", "unload-refused"])
def test_camera_setup_rebuilds_after_every_release(monkeypatch, refused) -> None:  # noqa: ANN001
    """A pipeline stopped for an unload is built again, whether or not the change went through."""
    from openfollow.privilege.broker import PrivilegeError

    monkeypatch.setattr(services_module, "_CAMERA_RELEASE_TIMEOUT_S", 0.01)  # no main loop answers here
    services = _camera_services(monkeypatch)
    answers: list[bool] = []

    def _apply(_broker, _choice, release):  # noqa: ANN001, ANN202
        answers.append(release())
        if refused:
            raise PrivilegeError("Stop the Pi camera started earlier: refused")
        return _camera_state(pending=True), False

    _stub_camera(monkeypatch, read=_camera_state, apply=_apply)
    result = services._handle_camera_setup_apply("imx708,cam0")
    assert answers == [False]  # unanswered: apply_camera leaves the camera loaded
    assert result["ok"] is not refused
    assert services._app._web_commands.consume_video_rebuild_requested() is True


def test_camera_setup_applies_one_change_at_a_time(monkeypatch) -> None:  # noqa: ANN001
    import threading

    services = _camera_services(monkeypatch)
    inside: list[str] = []
    first_in = threading.Event()
    let_first_finish = threading.Event()

    def _apply(_broker, choice, release):  # noqa: ANN001, ANN202
        inside.append(f"enter {choice.sensor}")
        if choice.sensor == "ov5647":
            first_in.set()
            let_first_finish.wait(5)
        inside.append(f"leave {choice.sensor}")
        return _camera_state(), False

    _stub_camera(monkeypatch, apply=_apply)
    first = threading.Thread(target=services._handle_camera_setup_apply, args=("ov5647,cam0",))
    first.start()
    first_in.wait(5)
    second = threading.Thread(target=services._handle_camera_setup_apply, args=("imx708,cam0",))
    second.start()
    second.join(timeout=0.2)
    assert second.is_alive()  # held at the lock while the first change runs
    let_first_finish.set()
    first.join(5)
    second.join(5)
    assert inside == ["enter ov5647", "leave ov5647", "enter imx708", "leave imx708"]


def test_camera_setup_without_a_broker(monkeypatch) -> None:  # noqa: ANN001
    services = _camera_services(monkeypatch)
    delattr(services, "_privilege_broker")
    _stub_camera(monkeypatch, read=_camera_state)
    assert (
        services._handle_camera_setup_apply("ov5647,cam0")["error"]
        == "Elevated actions are not available on this build."
    )
    assert services._handle_camera_setup_restart() == {
        "ok": False,
        "error": "Elevated actions are not available on this build.",
    }


def test_camera_setup_restart(monkeypatch) -> None:  # noqa: ANN001
    from openfollow.privilege.broker import PrivilegeError

    services = _camera_services(monkeypatch)
    calls: list[object] = []
    _stub_camera(monkeypatch, restart=calls.append)
    assert services._handle_camera_setup_restart() == {"ok": True}
    assert calls == [services._privilege_broker]

    def _refuse(_broker):  # noqa: ANN001, ANN202
        raise PrivilegeError("Restart the station: refused")

    _stub_camera(monkeypatch, restart=_refuse)
    assert services._handle_camera_setup_restart() == {"ok": False, "error": "refused"}


# --------------------------------------------------------------------------- #
# _network_interfaces_provider – backs the Network Settings interface list
# --------------------------------------------------------------------------- #


def _ifrow(name: str, *, is_up: bool = True, kind: str = "ethernet"):
    from openfollow.network.adapter import NetworkInterface

    return NetworkInterface(name=name, mac="aa:bb", kind=kind, is_up=is_up)


def _ifrow_state(
    iface: str,
    *,
    address: str,
    prefix: int | None,
    method_value: str,
    router: str | None = None,
    dns: tuple[str, ...] = (),
    lease_seconds: int | None = None,
):
    from openfollow.network.adapter import Ipv4Config, Ipv4Method, LeaseInfo, NetworkState

    return NetworkState(
        interface=_ifrow(iface),
        ipv4=Ipv4Config(
            method=Ipv4Method(method_value),
            address=address,
            prefix=prefix,
            router=router,
            dns=dns,
        ),
        lease=None
        if lease_seconds is None
        else LeaseInfo(
            address=address,
            prefix=prefix,
            router=router,
            dns=dns,
            lease_seconds_remaining=lease_seconds,
        ),
    )


def test_network_interfaces_provider_returns_empty_without_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    assert services._network_interfaces_provider() == []


def test_network_interfaces_provider_lists_every_interface(monkeypatch) -> None:
    """The old form showed one adapter at a time; this backs the list that
    replaced it, so every adapter carries its own address and method."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("eth0"), _ifrow("eth1")]

        def is_writable(self):
            return True

        def get_state(self, iface):
            if iface == "eth0":
                return _ifrow_state(iface, address="192.168.1.5", prefix=24, method_value="dhcp")
            return _ifrow_state(iface, address="10.0.0.9", prefix=16, method_value="static")

    services._network_adapter = _FakeAdapter()
    rows = {r["name"]: r for r in services._network_interfaces_provider()}
    assert rows["eth0"]["address"] == "192.168.1.5"
    assert rows["eth0"]["method"] == "dhcp"
    assert rows["eth0"]["subnet_mask"] == "255.255.255.0"
    assert rows["eth1"]["address"] == "10.0.0.9"
    assert rows["eth1"]["method"] == "static"
    assert rows["eth1"]["prefix"] == 16


def test_network_interfaces_provider_carries_router_dns_and_lease(monkeypatch) -> None:
    """The card renders every interface's editor, not just the active one's,
    and does it off this list. ``get_state`` already returns router / DNS /
    lease, so dropping them here would cost a second backend read per row."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("eth0"), _ifrow("eth1")]

        def is_writable(self):
            return True

        def get_state(self, iface):
            if iface == "eth0":
                return _ifrow_state(
                    iface,
                    address="192.168.1.5",
                    prefix=24,
                    method_value="dhcp",
                    router="192.168.1.1",
                    dns=("1.1.1.1", "8.8.8.8"),
                    lease_seconds=3600,
                )
            return _ifrow_state(iface, address="10.0.0.9", prefix=16, method_value="static")

    services._network_adapter = _FakeAdapter()
    rows = {r["name"]: r for r in services._network_interfaces_provider()}
    assert rows["eth0"]["router"] == "192.168.1.1"
    assert rows["eth0"]["dns"] == ["1.1.1.1", "8.8.8.8"]
    assert rows["eth0"]["lease_display"]
    # A static interface has no lease and no router of its own here; the keys
    # are still present so the renderer never has to guess at a missing one.
    assert rows["eth1"]["router"] == ""
    assert rows["eth1"]["dns"] == []
    assert rows["eth1"]["lease_display"] is None


def test_network_interfaces_provider_defaults_the_detail_when_state_is_unreadable(monkeypatch) -> None:
    """A per-interface read can fail without invalidating the rest of the
    list, and the row still has to carry every key the editor renders."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("eth0")]

        def is_writable(self):
            return True

        def get_state(self, iface):
            raise RuntimeError("backend hiccup")

    services._network_adapter = _FakeAdapter()
    (row,) = services._network_interfaces_provider()
    assert row["router"] == ""
    assert row["dns"] == []
    assert row["lease_display"] is None


def test_network_interfaces_provider_skips_loopback(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("lo", kind="loopback"), _ifrow("eth0")]

        def is_writable(self):
            return True

        def get_state(self, iface):
            return _ifrow_state(iface, address="192.168.1.5", prefix=24, method_value="dhcp")

    services._network_adapter = _FakeAdapter()
    assert [r["name"] for r in services._network_interfaces_provider()] == ["eth0"]


def test_network_interfaces_provider_carries_the_device_type(monkeypatch) -> None:
    """The web card tells a VLAN device from a parent by it, whether or not a
    VLAN profile still names it."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("eth0"), _ifrow("eth0.10", kind="vlan")]

        def is_writable(self):
            return True

        def get_state(self, iface):
            return _ifrow_state(iface, address="192.168.1.5", prefix=24, method_value="dhcp")

    services._network_adapter = _FakeAdapter()
    rows = services._network_interfaces_provider()
    assert {r["name"]: r["kind"] for r in rows} == {"eth0": "ethernet", "eth0.10": "vlan"}


def test_network_interfaces_provider_reports_an_addressless_interface(monkeypatch) -> None:
    """An interface with no state still has to appear – "wlan0 has no address"
    is exactly what the operator needs to see."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("wlan0", is_up=False)]

        def is_writable(self):
            return True

        def get_state(self, _iface):
            return None

    services._network_adapter = _FakeAdapter()
    (row,) = services._network_interfaces_provider()
    assert row == {
        "name": "wlan0",
        "kind": "ethernet",
        "is_up": False,
        "address": "",
        "prefix": None,
        "subnet_mask": "",
        "method": "dhcp",
        "router": "",
        "dns": [],
        "lease_display": None,
    }


def test_network_interfaces_provider_degrades_one_failing_row(monkeypatch) -> None:
    """One adapter read failing (interface vanishing mid-scan, backend hiccup)
    must degrade that row, not drop the whole list."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _FakeAdapter(_ReadOnlyAdapter):
        backend_name = "fake"

        def list_interfaces(self):
            return [_ifrow("eth0"), _ifrow("eth1")]

        def is_writable(self):
            return True

        def get_state(self, iface):
            if iface == "eth0":
                raise RuntimeError("nmcli exploded")
            return _ifrow_state(iface, address="10.0.0.9", prefix=24, method_value="dhcp")

    services._network_adapter = _FakeAdapter()
    rows = {r["name"]: r for r in services._network_interfaces_provider()}
    assert rows["eth0"]["address"] == ""
    assert rows["eth1"]["address"] == "10.0.0.9"


# --------------------------------------------------------------------------- #
# One backend reading serves the web UI's network sections
# --------------------------------------------------------------------------- #


class _CountingAdapter(_ReadOnlyAdapter):
    """Each reading writes its own number into every interface's address."""

    backend_name = "fake-nm"

    def __init__(self) -> None:
        self.reads = 0
        self.during_read: list = []  # run inside the next read, once each

    def list_interfaces(self):
        return []

    def get_state(self, iface):
        return None

    def supports_vlans(self) -> bool:
        return True

    def read_network(self):
        from openfollow.network.adapter import (
            Ipv4Config,
            Ipv4Method,
            NetworkInterface,
            NetworkReading,
            NetworkState,
            VlanInterface,
        )

        self.reads += 1
        n = self.reads
        while self.during_read:
            self.during_read.pop()()
        eth0 = NetworkInterface("eth0", None, "ethernet", is_up=True)
        eth1 = NetworkInterface("eth1", None, "ethernet", is_up=True)
        return NetworkReading(
            (eth0, eth1),
            {
                "eth0": NetworkState(eth0, Ipv4Config(Ipv4Method.DHCP, f"192.0.2.{n}", 24), None),
                "eth1": NetworkState(eth1, Ipv4Config(Ipv4Method.DHCP, f"198.51.100.{n}", 24), None),
            },
            (VlanInterface(f"eth0.{n}", "eth0", n),),
        )


@pytest.fixture
def counted(monkeypatch):
    """A reading never ages out unless a test says so, so no assertion rests on the clock."""
    monkeypatch.setattr(services_module, "_NETWORK_READING_MAX_AGE_S", float("inf"))
    services = _build_services_with_psutil_backend(monkeypatch)
    adapter = _CountingAdapter()
    services._network_adapter = adapter
    return services, adapter


def test_the_network_sections_share_one_reading(counted) -> None:
    services, adapter = counted
    assert services._network_config_provider()["address"] == "192.0.2.1"
    assert services._network_state_provider()["address"] == "192.0.2.1"
    assert services._network_vlan_provider()["vlans"] == [{"name": "eth0.1", "parent": "eth0", "vlan_id": 1}]
    assert adapter.reads == 1


def test_a_reading_past_its_age_is_taken_again(counted, monkeypatch) -> None:
    services, adapter = counted
    monkeypatch.setattr(services_module, "_NETWORK_READING_MAX_AGE_S", 0.0)
    services._network_config_provider()
    assert services._network_config_provider()["address"] == "192.0.2.2"


def test_a_slow_read_is_shared_for_its_whole_age_after_it_completes(counted, monkeypatch) -> None:
    services, adapter = counted
    monkeypatch.setattr(services_module, "_NETWORK_READING_MAX_AGE_S", 1.0)
    clock = [100.0]
    # The services module's own reference only; the time module stays real everywhere else.
    monkeypatch.setattr(services_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    adapter.during_read.append(lambda: clock.__setitem__(0, 101.5))
    services._network_config_provider()
    clock[0] = 102.4
    services._network_config_provider()
    assert adapter.reads == 1
    clock[0] = 102.6
    services._network_config_provider()
    assert adapter.reads == 2


def test_the_interface_list_shares_the_reading_too(counted) -> None:
    services, adapter = counted
    assert services._network_config_provider()["address"] == "192.0.2.1"
    assert [r["address"] for r in services._network_interfaces_provider()] == ["192.0.2.1", "198.51.100.1"]
    assert adapter.reads == 1


def test_a_vlan_list_that_cannot_be_read_keeps_the_vlan_controls(counted) -> None:
    """A failed read is not evidence the backend lost its VLAN support."""
    services, adapter = counted

    def _read_network():
        raise RuntimeError("nmcli wedged")

    adapter.read_network = _read_network
    assert services._network_vlan_provider() == {"supported": True, "vlans": []}


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s._handle_network_apply("eth0", _dhcp()),
        lambda s: s._handle_network_renew("eth0"),
        lambda s: s._handle_network_vlan_create("eth0", 10),
        lambda s: s._handle_network_vlan_delete("eth0.10"),
        lambda s: s._handle_network_forget("enx001122334455"),
    ],
)
def test_a_change_from_the_web_ui_is_read_back_at_once(counted, change) -> None:
    services, _adapter = counted
    services._network_config_provider()
    change(services)
    assert services._network_config_provider()["address"] == "192.0.2.2"


def test_a_change_that_raises_still_drops_the_reading(counted) -> None:
    services, adapter = counted

    def _apply(iface, config):
        raise RuntimeError("nmcli wedged")

    adapter.apply_ipv4 = _apply
    services._network_config_provider()
    with pytest.raises(RuntimeError):
        services._handle_network_apply("eth0", _dhcp())
    assert services._network_config_provider()["address"] == "192.0.2.2"


def test_a_read_under_way_when_a_change_lands_is_not_kept(counted) -> None:
    """Its reading may predate the change, so the next render reads again."""
    services, adapter = counted
    adapter.during_read.append(services._forget_network_reading)
    services._network_config_provider()
    assert services._network_config_provider()["address"] == "192.0.2.2"
    services._network_config_provider()
    assert adapter.reads == 2


def test_a_read_that_started_first_does_not_replace_a_newer_one(counted) -> None:
    """A Scan that finishes before a slower read begun earlier keeps its reading."""
    services, adapter = counted
    adapter.during_read.append(services._read_network)
    services._network_config_provider()
    assert services._network_config_provider()["address"] == "192.0.2.2"
    assert adapter.reads == 2


def test_one_card_render_reads_the_backend_once(counted, monkeypatch, tmp_path) -> None:
    """Every section of the card comes from one reading; a render inside its age shares it, and Scan takes a new one."""
    import urllib.request

    import openfollow.web.discovery as discovery_module
    from openfollow.web.server import ConfigWebServer
    from tests._ports import live_on_free_port

    for attr in ("BeaconSender", "BeaconReceiver"):
        monkeypatch.setattr(getattr(discovery_module, attr), "start", lambda self: None)
        monkeypatch.setattr(getattr(discovery_module, attr), "stop", lambda self: None)
    services, adapter = counted
    config_path = tmp_path / "config.toml"
    config_path.write_text("controlled_marker_ids = [1]\n", encoding="utf-8")

    def _server(port: int) -> ConfigWebServer:
        return ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            network_config_provider=services._network_config_provider,
            network_interfaces_provider=services._network_interfaces_provider,
            network_vlan_provider=services._network_vlan_provider,
            network_rescan_handler=services._forget_network_reading,
        )

    with live_on_free_port(_server) as (_srv, base):

        def _render(path: str) -> str:
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as response:
                return response.read().decode()

        first = _render("/section/network/status")
        assert adapter.reads == 1
        _render("/section/network/status")
        assert adapter.reads == 1
        scanned = _render("/section/network/status?scan=1")
        assert adapter.reads == 2
    assert "192.0.2.1" in first and "198.51.100.1" in first
    assert "192.0.2.2" in scanned and "198.51.100.2" in scanned
    assert "192.0.2.1" not in scanned


def _dhcp():
    from openfollow.network.adapter import Ipv4Config, Ipv4Method

    return Ipv4Config(method=Ipv4Method.DHCP)


# --------------------------------------------------------------------------- #
# Network plane observer wiring
# --------------------------------------------------------------------------- #


def _fake_ifaces(monkeypatch, spec: dict[str, str]) -> None:
    import socket as _socket
    from types import SimpleNamespace

    import openfollow.net_utils as net_utils_module

    monkeypatch.setattr(
        net_utils_module.psutil,
        "net_if_addrs",
        lambda: {name: [SimpleNamespace(family=_socket.AF_INET, address=addr)] for name, addr in spec.items()},
    )


def test_planes_resolve_their_own_and_the_station_interface(monkeypatch) -> None:
    """PSN is the station itself; OTP inherits it only when its own pin is blank."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    services._app._config.psn_source_iface = "eth0"
    services._app._config.otp_output.source_iface = "eth1"

    resolved = {p.label: p.resolve() for p in services._build_network_planes()}
    assert resolved["PSN"] == ("192.168.1.5", "iface", "eth0")
    assert resolved["OTP output"] == ("10.0.0.9", "iface", "eth1")

    services._app._config.otp_output.source_iface = ""
    resolved = {p.label: p.resolve() for p in services._build_network_planes()}
    assert resolved["OTP output"] == ("192.168.1.5", "station", "eth0")


def _rttrpm_plane(services):
    return next(p for p in services._build_network_planes() if p.label == "RTTrPM output")


def test_rttrpm_is_a_plane_only_while_an_interface_is_configured(monkeypatch) -> None:
    """Unpinned, the OS routes RTTrPM. Following it anyway would compare the
    auto-detected address with an unbound socket and restart it every poll."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    cfg = services._app._config
    cfg.rttrpm_output.enabled = True
    cfg.rttrpm_output.host = "203.0.113.50"
    plane = _rttrpm_plane(services)
    assert plane.enabled() is False

    cfg.psn_source_iface = "eth0"
    assert plane.enabled() is True
    assert plane.resolve() == ("192.168.1.5", "station", "eth0")

    cfg.psn_source_iface = ""
    cfg.rttrpm_output.source_iface = "eth1"
    assert plane.enabled() is True
    assert plane.resolve() == ("10.0.0.9", "iface", "eth1")

    cfg.rttrpm_output.enabled = False
    assert plane.enabled() is False


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_rttrpm_to_this_box_is_not_a_plane(monkeypatch, host) -> None:
    """Its socket is never pinned, so there is no interface to follow, and
    comparing the station address with an unbound socket restarts it every poll."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    cfg = services._app._config
    cfg.rttrpm_output.enabled = True
    cfg.rttrpm_output.host = host
    cfg.psn_source_iface = "eth0"
    cfg.rttrpm_output.source_iface = "eth1"
    assert _rttrpm_plane(services).enabled() is False


def test_the_rttrpm_plane_drives_the_running_server(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._rttrpm_server = None
    plane = _rttrpm_plane(services)
    assert plane.current() is None
    plane.suspend()

    class _Server:
        stops = 0

        def bound_source_ip(self) -> str:
            return "10.0.0.9"

        def stop(self) -> None:
            self.stops += 1

    server = _Server()
    services._app._rttrpm_server = server
    assert plane.current() == "10.0.0.9"
    plane.suspend()
    assert server.stops == 1

    applied: list[object] = []
    monkeypatch.setattr(services, "apply_rttrpm_output_change", applied.append)
    plane.apply("10.0.0.10")
    assert applied == [services._app._config.rttrpm_output]


def _osc_routing(services, *dests, rows=(), zones=(), zones_enabled=False) -> None:
    from openfollow.configuration import (
        OscDestinationsConfig,
        OscTransmitterConfig,
        OscTransmittersConfig,
        TriggerZoneConfig,
    )

    cfg = services._app._config
    cfg.osc_destinations = OscDestinationsConfig(destinations=list(dests))
    cfg.osc_transmitters = OscTransmittersConfig(
        transmitters=[
            OscTransmitterConfig(id=f"row-{i}", enabled=on, destination_id=d) for i, (d, on) in enumerate(rows)
        ]
    )
    cfg.trigger_zones.enabled = zones_enabled
    cfg.trigger_zones.zones = [TriggerZoneConfig(destination_id=d) for d in zones]


def _dest(dest_id: str, source_iface: str = "", host: str = "198.51.100.20"):
    from openfollow.configuration import OscDestinationConfig

    return OscDestinationConfig(id=dest_id, host=host, source_iface=source_iface)


def _osc_output_planes(services):
    return [p for p in services._build_network_planes() if p.label == "OSC output"]


def test_osc_output_has_one_plane_per_interface_in_use(monkeypatch) -> None:
    """Per interface, so two destinations on one NIC cannot disagree about its
    address and the HUD lists the outage once."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _osc_routing(
        services,
        _dest("a", "eth1"),
        _dest("b", "eth1"),
        _dest("unused", "eth2"),
        _dest("local", "eth3", host="127.0.0.1"),
        rows=[("a", True), ("b", True), ("local", True)],
    )
    assert [p.key for p in _osc_output_planes(services)] == ["osc_out:eth1"]


def test_only_enabled_rows_and_armed_zones_put_an_interface_in_use(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _osc_routing(services, _dest("a", "eth1"), _dest("z", "eth2"), rows=[("a", False)], zones=["z"])
    assert _osc_output_planes(services) == []

    services._app._config.trigger_zones.enabled = True
    assert [p.key for p in _osc_output_planes(services)] == ["osc_out:eth2"]


def test_a_zone_that_sends_no_osc_puts_no_interface_in_use(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _osc_routing(services, _dest("z", "eth2"), zones=["z"], zones_enabled=True)
    services._app._config.trigger_zones.zones[0].send_osc = False
    assert _osc_output_planes(services) == []


def test_a_blank_destination_pin_follows_the_station_plane(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _osc_routing(services, _dest("a"), rows=[("a", True)])
    assert _osc_output_planes(services) == []

    services._app._config.psn_source_iface = "eth0"
    assert [p.key for p in _osc_output_planes(services)] == ["osc_out:eth0"]


def test_the_osc_output_plane_drives_the_egress_table(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    service = _RecordingOscService()
    services._osc_service = service
    dest = _dest("a", "eth1")
    _osc_routing(services, dest, rows=[("a", True)])
    services._restage_osc_egress(services._app._config.osc_destinations)
    (plane,) = _osc_output_planes(services)

    assert plane.resolve() == ("10.0.0.9", "iface", "eth1")
    assert plane.current() == "10.0.0.9"

    plane.suspend()
    assert plane.current() is None
    assert services._osc_egress.for_destination(dest).down is True

    plane.apply("10.0.0.10")
    assert services._osc_egress.for_destination(dest) == Egress("eth1", "10.0.0.10")
    assert service.evicted == ["eth1", "eth1"]


def test_a_station_change_restages_osc_destinations(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    dest = _dest("a")
    _osc_routing(services, dest, rows=[("a", True)])
    services._restage_osc_egress(services._app._config.osc_destinations)
    assert services._osc_egress.for_destination(dest) is None

    services._app._otp_server = None
    services._app._rttrpm_server = None
    services._app._config.psn_source_iface = "eth0"
    services.apply_station_iface_change()
    assert services._osc_egress.for_destination(dest) == Egress("eth0", "192.168.1.5")


def test_a_routing_change_restages_the_egress_table(monkeypatch) -> None:
    from openfollow.configuration import OscDestinationsConfig

    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._osc_transmitter_manager = SimpleNamespace(restart=lambda cfg, dests: None)
    moved = _dest("a", "eth1")
    services.apply_osc_transmitters_change(
        services._app._config.osc_transmitters, OscDestinationsConfig(destinations=[moved])
    )
    assert services._osc_egress.for_destination(moved) == Egress("eth1", "10.0.0.9")


@pytest.mark.parametrize(
    ("labels", "named"), [({}, "eth1"), ({"eth1": "Lighting"}, "Lighting (eth1)")], ids=["unlabelled", "labelled"]
)
def test_a_zone_test_send_to_a_down_interface_says_so(monkeypatch, labels, named) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.network_mode = "advanced"
    services._app._config.interface_labels = labels
    _fake_ifaces(monkeypatch, {})
    service = _RecordingOscService()
    service.sent = []
    service.send = lambda *a, **kw: service.sent.append(a)  # type: ignore[method-assign]
    services._osc_service = service
    _osc_routing(services, _dest("a", "eth1"), zones=["a"])
    services._app._config.trigger_zones.zones[0].osc_address_first_entry = "/go"
    services._restage_osc_egress(services._app._config.osc_destinations)

    assert services._zone_test_send(0, "first") == {"skipped": True, "reason": f"interface {named} is down"}
    assert service.sent == []


def test_a_down_plane_reports_down_not_another_interface(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    services._app._config.otp_output.source_iface = "eth_gone"

    resolved = {p.label: p.resolve() for p in services._build_network_planes()}
    assert resolved["OTP output"] == ("", "down", "eth_gone")


class _RecordingOscService:
    """Stands in for ``OscService`` on the observer's OSC plane.

    Models the membership the real service holds rather than only recording
    calls, so ``current`` can disagree with the pin the way the real pair can.
    """

    def __init__(self, *, port: int | None = 8765, group: str = "239.20.20.20") -> None:
        self.port = port
        self.group = group
        self.iface: str | None = ""
        # The kernel can refuse IP_ADD_MEMBERSHIP on an interface that resolves
        # perfectly well, so "which interface" and "is it subscribed" are
        # independent - a double that derives one from the other cannot tell a
        # failed join from a healthy one.
        self.join_ok = True
        # The index the routing table would name, and the one the membership was taken on.
        self.route = 0
        self.index = 0
        self.rejoins = 0
        self.calls: list[str | None] = []
        self.names: list[str] = []
        self.retained: list[object] = []
        self.evicted: list[str] = []

    def retain_egress(self, live: object) -> None:
        self.retained.append(live)

    def evict_egress(self, iface: str) -> None:
        self.evicted.append(iface)

    def listener_status(self) -> dict[str, object]:
        joined = self.port is not None and bool(self.group) and self.iface is not None and self.join_ok
        return {
            "port": self.port,
            "multicast_group": self.group,
            "multicast_iface": self.iface,
            "multicast_joined": joined,
            "multicast_index": self.index if joined else 0,
            "allowed_sender_ips": [],
        }

    def set_multicast_iface(self, iface: str | None, name: str = "", *, rejoin: bool = False) -> bool:
        if rejoin:
            self.rejoins += 1
            self.index = self.route if self.join_ok else 0
            return self.join_ok
        self.calls.append(iface)
        self.names.append(name)
        self.iface = iface
        return iface is not None and self.join_ok


def _osc_plane(services, service: _RecordingOscService):
    services._osc_service = service
    return next(p for p in services._build_network_planes() if p.label == "OSC input")


def test_osc_input_plane_follows_its_own_and_the_station_interface(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    services._app._config.psn_source_iface = "eth0"
    services._app._config.osc.listen_iface = "eth1"

    resolved = {p.label: p.resolve() for p in services._build_network_planes()}
    assert resolved["OSC input"] == ("10.0.0.9", "iface", "eth1")

    services._app._config.osc.listen_iface = ""
    resolved = {p.label: p.resolve() for p in services._build_network_planes()}
    assert resolved["OSC input"] == ("192.168.1.5", "station", "eth0")


def test_switched_off_osc_input_is_not_followed(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    services._app._config.osc.enabled = False
    assert _osc_plane(services, _RecordingOscService()).enabled() is False


_NO_PIN_GOVERNS = pytest.mark.parametrize(
    "setup",
    [
        pytest.param(lambda cfg: None, id="nothing pinned"),
        pytest.param(
            lambda cfg: (setattr(cfg, "psn_source_iface", "eth0"), setattr(cfg.osc, "multicast_group", "")),
            id="no multicast group",
        ),
    ],
)


@_NO_PIN_GOVERNS
def test_osc_input_with_no_pin_to_follow_follows_its_listener(monkeypatch, setup) -> None:
    """The membership is the routing table's, or there is none: the plane is the
    wildcard listener, running or not, and never an interface outage."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    setup(services._app._config)
    service = _RecordingOscService()
    plane = _osc_plane(services, service)

    assert plane.enabled() is True
    assert plane.resolve() == ("0.0.0.0", "primary", "")
    assert plane.current() == "0.0.0.0"
    service.port = None
    assert plane.current() is None


def test_osc_input_with_no_pin_to_follow_never_reads_as_down(monkeypatch) -> None:
    """A station with no address at all still holds its wildcard listener."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {})
    assert _osc_plane(services, _RecordingOscService()).resolve() == ("0.0.0.0", "primary", "")


class _ResumingInput:
    """Stands in for ``InputManager`` on the OSC plane: ``resume_osc`` binds the
    listener, with no membership yet, or raises like a port that is taken."""

    def __init__(self, service: _RecordingOscService, error: OSError | None = None) -> None:
        self.service = service
        self.error = error
        self.resumes = 0

    def resume_osc(self) -> None:
        self.resumes += 1
        if self.error is not None:
            raise self.error
        self.service.port = 8765
        self.service.iface = None


def _osc_plane_with_listener_down(monkeypatch, error: OSError | None = None):
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._app._config.osc.listen_iface = "eth1"
    service = _RecordingOscService(port=None)
    service.iface = None
    manager = _ResumingInput(service, error)
    services._app._input_manager = manager
    return _osc_plane(services, service), service, manager


def test_osc_input_plane_restarts_a_listener_that_is_down(monkeypatch) -> None:
    plane, service, manager = _osc_plane_with_listener_down(monkeypatch)

    plane.apply("10.0.0.9")

    assert manager.resumes == 1
    assert plane.current() == "10.0.0.9"


def test_osc_input_plane_raises_while_its_listener_cannot_bind(monkeypatch) -> None:
    plane, service, _manager = _osc_plane_with_listener_down(monkeypatch, OSError(98, "Address already in use"))

    with pytest.raises(OSError, match="Address already in use"):
        plane.apply("10.0.0.9")
    assert service.listener_status()["port"] is None


def test_osc_input_plane_restarts_its_listener_without_a_membership_while_down(monkeypatch) -> None:
    """Fails closed on the group only: unicast and broadcast still arrive."""
    plane, service, manager = _osc_plane_with_listener_down(monkeypatch)

    plane.suspend()

    assert manager.resumes == 1
    assert service.listener_status()["port"] == 8765
    assert plane.current() is None


def test_osc_input_plane_leaves_a_running_listener_to_the_membership_move(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._app._config.osc.listen_iface = "eth1"
    service = _RecordingOscService()
    manager = _ResumingInput(service)
    services._app._input_manager = manager
    plane = _osc_plane(services, service)

    plane.apply("10.0.0.9")
    plane.suspend()

    assert manager.resumes == 0


def test_osc_input_that_cannot_bind_is_reported_and_retried_with_the_backoff(monkeypatch) -> None:
    """The failed restart is a failing row until the port frees up, then OSC
    input is back with its membership, with no OSC save in between."""
    from openfollow.runtime.network_observer import NetworkPlaneObserver

    plane, service, manager = _osc_plane_with_listener_down(monkeypatch, OSError(98, "Address already in use"))
    now = [0.0]
    observer = NetworkPlaneObserver(planes=[plane], clock=lambda: now[0])

    observer.poll()
    assert observer.alerts() == ["OSC input: eth1 – [Errno 98] Address already in use"]
    now[0] += 1.0
    observer.poll()
    assert manager.resumes == 1, "retried inside the backoff"

    manager.error = None
    now[0] += 120.0
    observer.poll()
    assert manager.resumes == 2
    assert observer.alerts() == []
    assert service.listener_status()["multicast_joined"] is True


def _unpinned_osc_plane(monkeypatch, setup, error: OSError | None = None):
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    setup(services._app._config)
    service = _RecordingOscService(port=None)
    manager = _ResumingInput(service, error)
    services._app._input_manager = manager
    return _osc_plane(services, service), service, manager


@_NO_PIN_GOVERNS
def test_osc_input_with_no_pin_to_follow_that_cannot_bind_is_reported_and_retried(monkeypatch, setup) -> None:
    """No interface to name, so the row carries the reason alone. The listener
    comes back without a membership move: the plane pins none."""
    from openfollow.runtime.network_observer import NetworkPlaneObserver

    plane, service, manager = _unpinned_osc_plane(monkeypatch, setup, OSError(98, "Address already in use"))
    now = [0.0]
    observer = NetworkPlaneObserver(planes=[plane], clock=lambda: now[0])

    observer.poll()
    assert observer.alerts() == ["OSC input: [Errno 98] Address already in use"]
    (status,) = observer.snapshot()
    assert (status.state, status.bound) == ("failing", None)
    now[0] += 1.0
    observer.poll()
    assert manager.resumes == 1, "retried inside the backoff"

    manager.error = None
    now[0] += 120.0
    observer.poll()
    assert manager.resumes == 2
    assert observer.alerts() == []
    assert observer.snapshot()[0].state == "ok"
    assert service.calls == []


@_NO_PIN_GOVERNS
def test_a_running_osc_listener_with_no_pin_to_follow_is_left_alone(monkeypatch, setup) -> None:
    from openfollow.runtime.network_observer import NetworkPlaneObserver

    plane, service, manager = _unpinned_osc_plane(monkeypatch, setup)
    service.port = 8765
    now = [0.0]
    observer = NetworkPlaneObserver(planes=[plane], clock=lambda: now[0])

    for _ in range(3):
        observer.poll()
        now[0] += 1.0

    assert (manager.resumes, service.calls, observer.alerts()) == (0, [], [])


def _routed_osc_plane(monkeypatch):
    """An unpinned OSC plane in an observer; ``route(index)`` changes what the routing table names."""
    from openfollow.runtime.network_observer import NetworkPlaneObserver

    plane, service, _manager = _unpinned_osc_plane(monkeypatch, lambda cfg: None)
    service.port = 8765
    monkeypatch.setattr(services_module, "unpinned_multicast_iface", lambda group: ("", service.route))
    now = [0.0]
    observer = NetworkPlaneObserver(planes=[plane], clock=lambda: now[0])

    def poll(seconds: float = 1.0) -> None:
        now[0] += seconds
        observer.poll()

    return service, observer, poll


def test_an_unpinned_osc_group_is_joined_once_the_network_comes_up(monkeypatch) -> None:
    service, observer, poll = _routed_osc_plane(monkeypatch)
    service.join_ok = False  # as at a start with no route
    poll()
    assert (service.rejoins, observer.alerts()) == (0, [])

    service.join_ok = True
    service.route = 3
    poll()
    poll()
    assert service.rejoins == 1
    assert service.listener_status()["multicast_index"] == 3


@pytest.mark.parametrize("index", [4, 3], ids=["a new index", "the index it had"])
def test_an_unpinned_osc_group_is_joined_again_once_the_network_is_back(monkeypatch, index: int) -> None:
    """The membership went with the adapter, whatever index that gets when it returns."""
    service, _observer, poll = _routed_osc_plane(monkeypatch)
    service.route = service.index = 3
    poll()
    poll()
    service.route = 0
    poll()
    poll()
    assert service.rejoins == 0

    service.route = index
    poll()
    poll()
    assert service.rejoins == 1


def test_an_unpinned_osc_group_follows_to_another_interface(monkeypatch) -> None:
    service, _observer, poll = _routed_osc_plane(monkeypatch)
    service.route = service.index = 3
    poll()
    service.route = 5
    poll()
    poll()
    assert service.rejoins == 1


def test_an_unpinned_osc_group_that_cannot_be_joined_is_reported_and_retried(monkeypatch) -> None:
    service, observer, poll = _routed_osc_plane(monkeypatch)
    service.route = 3
    service.join_ok = False
    poll()
    assert observer.alerts() == ["OSC input: could not join the OSC multicast group"]

    service.join_ok = True
    poll(120.0)
    assert observer.alerts() == []
    assert service.rejoins == 2


def test_osc_input_without_a_group_asks_for_no_route(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.osc.multicast_group = ""
    monkeypatch.setattr(services_module, "unpinned_multicast_iface", lambda group: pytest.fail("no group to route"))
    plane = _osc_plane(services, _RecordingOscService())
    assert plane.resolve() == ("0.0.0.0", "primary", "")
    assert plane.current() == "0.0.0.0"


def test_osc_input_plane_reports_the_live_membership_not_the_pin(monkeypatch) -> None:
    """``current`` drives the observer's "already correct" short-circuit. Read
    from config it would report an interface the socket never subscribed on."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.osc.listen_iface = "eth1"
    service = _RecordingOscService()
    plane = _osc_plane(services, service)

    service.iface = "10.0.0.9"
    assert plane.current() == "10.0.0.9"

    # Pinned but down: no membership is held, which must not read as one.
    service.iface = None
    assert plane.current() is None

    # A refused join on an interface that resolves: the address is recorded but
    # nothing is subscribed, so this must read as "not bound" and let the
    # observer re-apply. Reporting the interface here would short-circuit it.
    service.iface = "10.0.0.9"
    service.join_ok = False
    assert plane.current() is None


def test_osc_input_plane_resubscribes_and_unsubscribes(monkeypatch) -> None:
    """Recovery is why this plane exists: suspend holds no membership, and
    apply takes it on the returned interface. The service moves it by rebinding
    the listener, which the subscriptions survive."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._app._config.osc.listen_iface = "eth1"
    service = _RecordingOscService()
    plane = _osc_plane(services, service)

    plane.suspend()
    assert service.calls[-1] is None
    assert service.listener_status()["multicast_joined"] is False

    plane.apply("10.0.0.9")
    assert service.calls[-1] == "10.0.0.9"
    assert service.names[-1] == "eth1"
    assert service.listener_status()["multicast_joined"] is True


def test_osc_input_plane_raises_when_the_membership_is_refused(monkeypatch) -> None:
    """A refused join must reach the observer as a failure.

    ``apply`` returning normally is how the observer is told the plane is well:
    it clears the outage, logs that the output resumed, and polls on with no
    backoff. Swallowing the refusal would retry once a second for the length of
    the show while every surface reported health.
    """
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._app._config.osc.listen_iface = "eth1"
    service = _RecordingOscService()
    service.join_ok = False
    plane = _osc_plane(services, service)

    with pytest.raises(OSError):
        plane.apply("10.0.0.9")


def test_osc_input_plane_does_not_raise_on_a_successful_move(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._app._config.osc.listen_iface = "eth1"
    plane = _osc_plane(services, _RecordingOscService())

    plane.apply("10.0.0.9")


def test_clearing_the_station_pin_repoints_an_inheriting_membership(monkeypatch) -> None:
    """The observer cannot cover this: clearing Station default leaves the
    plane unpinned, so it stops being followed while the socket still holds a
    membership on the interface that was just given up."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    service = _RecordingOscService()
    services._osc_service = service
    service.iface = "192.168.1.5"
    services._app._otp_server = None

    services._app._config.psn_source_iface = ""
    services.apply_station_iface_change()

    assert service.calls[-1] == ""


def test_an_inheriting_membership_follows_the_station_by_name(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    service = _RecordingOscService()
    services._osc_service = service
    services._app._otp_server = None

    services._app._config.psn_source_iface = "eth0"
    services.apply_station_iface_change()

    assert (service.calls[-1], service.names[-1]) == ("192.168.1.5", "eth0")


@pytest.mark.parametrize(
    ("label", "setup"),
    [
        ("own pin", lambda cfg: setattr(cfg.osc, "listen_iface", "eth1")),
        ("no group", lambda cfg: setattr(cfg.osc, "multicast_group", "")),
        ("osc disabled", lambda cfg: setattr(cfg.osc, "enabled", False)),
    ],
)
def test_the_station_pin_does_not_repoint_a_membership_it_does_not_own(monkeypatch, label, setup) -> None:
    """Only an inheriting membership follows the Station default row. Its own
    pin outranks the station, a station with no group has no membership, and a
    disabled receiver has no socket - moving any of them on a station edit
    would override a choice the operator made elsewhere."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    services._app._config.psn_source_iface = "eth0"
    setup(services._app._config)
    service = _RecordingOscService()
    services._osc_service = service
    services._app._otp_server = None

    services.apply_station_iface_change()

    assert service.calls == []


def test_suspending_psn_stops_both_directions(monkeypatch) -> None:
    """Leaving the receiver joined on a dead address would keep viewer markers
    showing stale positions."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _Stoppable:
        def __init__(self) -> None:
            self.stopped = 0

        def stop(self) -> None:
            self.stopped += 1

    server, receiver = _Stoppable(), _Stoppable()
    services._app._server = server
    services._app._psn_receiver = receiver
    psn = next(p for p in services._build_network_planes() if p.label == "PSN")
    psn.suspend()
    assert (server.stopped, receiver.stopped) == (1, 1)


# Generous, so a scheduler stall cannot flake it: the join a stop that does not
# wake the receive thread falls back on is stretched far past it instead.
_MAIN_LOOP_BUDGET_S = 5.0


def _running_psn_receiver(sockets, monkeypatch) -> object:
    """A started receiver whose thread has handled a packet and is back in its read."""
    from openfollow.psn.receiver import PsnReceiver, _RobustReceiver

    monkeypatch.setattr(_RobustReceiver, "_JOIN_TIMEOUT_S", 30.0)
    receiver = PsnReceiver(source_ip="127.0.0.1")
    receiver.start()
    send_psn_tracker(sockets[-1].getsockname(), 7)
    deadline = time.monotonic() + 2.0
    while receiver.get_marker(7) is None:
        assert time.monotonic() < deadline, "the receiver never handled its first packet"
        time.sleep(0.005)
    return receiver


def test_the_observer_suspends_psn_without_holding_up_the_main_loop(monkeypatch, psn_loopback_sockets) -> None:
    """The observer runs on the GTK main loop, which also runs the frame clock:
    a suspend that waited out the receiver's read froze every output."""
    from openfollow.runtime.network_observer import DOWN_POLLS_BEFORE_SUSPEND, NetworkPlaneObserver

    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    _fake_ifaces(monkeypatch, {})
    receiver = _running_psn_receiver(psn_loopback_sockets, monkeypatch)
    services._app._server = None
    services._app._psn_receiver = receiver
    now = [0.0]
    observer = NetworkPlaneObserver(
        planes=[p for p in services._build_network_planes() if p.label == "PSN"],
        clock=lambda: now[0],
    )
    try:
        for _ in range(DOWN_POLLS_BEFORE_SUSPEND - 1):
            observer.poll(force=True)
        assert receiver.bound_source_ip() == "127.0.0.1"

        start = time.monotonic()
        observer.poll(force=True)
        assert time.monotonic() - start < _MAIN_LOOP_BUDGET_S
        assert receiver.bound_source_ip() is None
    finally:
        receiver.stop()


def test_a_station_interface_change_rebinds_psn_input_promptly(monkeypatch, psn_loopback_sockets) -> None:
    """Saving the station interface rebinds the running receiver on the main loop."""
    services = _build_services_with_psutil_backend(monkeypatch)
    receiver = _running_psn_receiver(psn_loopback_sockets, monkeypatch)
    services._app._server = None
    services._app._psn_receiver = receiver
    try:
        start = time.monotonic()
        services.apply_psn_source_ip_change("127.0.0.1")
        assert time.monotonic() - start < _MAIN_LOOP_BUDGET_S
        send_psn_tracker(psn_loopback_sockets[-1].getsockname(), 8)
        deadline = time.monotonic() + 2.0
        while receiver.get_marker(8) is None:
            assert time.monotonic() < deadline, "the rebound receiver never heard its new socket"
            time.sleep(0.005)
    finally:
        receiver.stop()


def test_station_followers_are_repointed_without_a_web_request(monkeypatch) -> None:
    """These used to heal only from a request path, so a station whose address
    changed stayed stale unless somebody had a browser tab open."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"

    class _Server:
        def __init__(self) -> None:
            self.refreshes = 0

        def refresh_local_ip(self) -> bool:
            self.refreshes += 1
            return False

        def suspend_beacons(self) -> None:
            raise AssertionError("a healthy interface must not suspend the beacons")

    class _Sync:
        def __init__(self) -> None:
            self.ips: list[str] = []
            self.ifaces: list[str] = []

        def update_iface_ip(self, ip: str, *, iface: str = "", force: bool = False) -> None:
            self.ips.append(ip)
            self.ifaces.append(iface)

    server, sync = _Server(), _Sync()
    services._app._web_server = server
    services._app._marker_catalog_sync = sync
    services._follow_station_ip()
    assert server.refreshes == 1
    assert sync.ips == ["192.168.1.5"]
    assert sync.ifaces == ["eth0"]


def test_a_dark_station_interface_suspends_the_beacons(monkeypatch) -> None:
    """The one plane with no ``Plane`` entry of its own still has to stop.

    Discovery is the last thing left announcing the station's name, version and
    web port, so leaving it running while the observer stops PSN would put
    exactly the information a peer acts on onto an unchosen network.
    """
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "of-nodev0"  # configured, absent

    class _Server:
        def __init__(self) -> None:
            self.suspends = 0
            self.refreshes = 0

        def suspend_beacons(self) -> None:
            self.suspends += 1

        def refresh_local_ip(self) -> None:
            self.refreshes += 1

    server = _Server()
    services._app._web_server = server
    services._app._marker_catalog_sync = None

    # A blip shorter than the debounce must not drop the station out of every
    # peer's list: Apply and Renew DHCP lease each produce one.
    _drive_down_polls(services, 1)
    assert server.suspends == 0, "a single missing sample suspended discovery"

    _drive_down_polls(services)
    assert server.suspends == 1
    # Once, on the transition: the beacons are already silent, and re-suspending
    # every second for the length of the outage only refills the journal.
    _drive_down_polls(services)
    assert server.suspends == 1, "discovery was re-suspended while already quiet"
    assert server.refreshes == 0, "a dark interface must not repoint to anything"


def test_nothing_configured_does_not_suspend_the_beacons(monkeypatch) -> None:
    """ "Nothing configured and nothing auto-detected" is not a dark pin.

    Suspending there would take a station with no interface settings at all
    off the network, which is the default configuration.
    """
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {})
    # An empty adapter list is not enough: with no pin the resolver falls
    # through to the primary-address probe, which reaches the real host and
    # reports "primary". Neutralising it is what actually produces "none".
    import openfollow.net_utils as net_utils_module

    monkeypatch.setattr(net_utils_module, "get_primary_local_ipv4", lambda default="N/A": default)
    services._app._config.psn_source_iface = ""
    assert net_utils_module.resolve_plane_source_ip("", "")[1] == "none"

    class _Server:
        def __init__(self) -> None:
            self.suspends = 0

        def suspend_beacons(self) -> None:
            self.suspends += 1

        def refresh_local_ip(self) -> None:
            pass

    server = _Server()
    services._app._web_server = server
    services._app._marker_catalog_sync = None
    services._follow_station_ip()

    assert server.suspends == 0


def test_sync_recovers_from_a_station_booted_with_a_dark_interface(monkeypatch) -> None:
    """The gap a bench run found: the beacon self-healed and sync did not.

    Sync used not to be constructed at all when the station booted dark, and
    the recovery path can only repoint an object that exists - so marker names
    stayed unsynced until somebody restarted the station, long after the cable
    was back in.
    """
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    # Booted dark, so both followers start pointed nowhere - not at an address
    # they never had.
    sync, server = _FollowerSync(None), _FollowerServer(None)
    services._app._marker_catalog_sync = sync
    services._app._web_server = server

    _fake_ifaces(monkeypatch, {})
    _drive_down_polls(services)
    assert sync.ips == [None], "a dark interface must put sync into its silent state"
    assert sync.rebuilds == 0, "a sync that never pointed anywhere had nothing to tear down"

    # The cable goes back in. No restart, no config change.
    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()

    assert sync.ips == [None, _FOLLOWER_ADDRESS], "sync never came back after the interface returned"
    assert sync.rebuilds == 1, "the membership the kernel dropped was not rebuilt exactly once"


def test_the_startup_advisory_clears_once_the_pinned_interface_has_an_address(monkeypatch) -> None:
    """A station started without its cable must not report its pin missing once the cable is back."""
    from types import MethodType

    from openfollow.app import OpenFollowApp

    services = _build_services_with_psutil_backend(monkeypatch)
    app = services._app
    app._config.psn_source_iface = "eth0"
    app._web_server = None
    app._marker_catalog_sync = None
    app._refresh_psn_source_advisory = MethodType(OpenFollowApp._refresh_psn_source_advisory, app)

    _fake_ifaces(monkeypatch, {})
    banner = app._refresh_psn_source_advisory()
    assert services._psn_source_advisory()["banner"] == banner
    # Startup opened the Settings menu with the same text.
    app._settings_menu_banner = banner
    app._settings_menu_banner_action = ""

    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()
    assert services._psn_source_advisory() == {"status": "iface", "banner": "", "resolved_ip": _FOLLOWER_ADDRESS}
    assert app._settings_menu_banner == ""


def test_a_returned_pin_leaves_another_settings_banner_alone(monkeypatch) -> None:
    """Only the startup advisory's own text is cleared, never a banner something else put up since."""
    from types import MethodType

    from openfollow.app import OpenFollowApp

    services = _build_services_with_psutil_backend(monkeypatch)
    app = services._app
    app._config.psn_source_iface = "eth0"
    app._web_server = None
    app._marker_catalog_sync = None
    app._refresh_psn_source_advisory = MethodType(OpenFollowApp._refresh_psn_source_advisory, app)
    _fake_ifaces(monkeypatch, {})
    app._refresh_psn_source_advisory()
    app._settings_menu_banner = "Video from the camera stopped arriving."
    app._settings_menu_banner_action = "Check the camera."

    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()
    assert app._settings_menu_banner == "Video from the camera stopped arriving."
    assert app._settings_menu_banner_action == "Check the camera."


def test_a_station_with_no_web_server_still_silences_sync(monkeypatch) -> None:
    """The two followers stop independently.

    Each puts this station's identity on its own socket, so whichever one
    exists has to go quiet on the down edge regardless of the other. Guarding
    them together would leave marker names on an excluded network on any
    station whose web server had not been built.
    """
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    sync, _server = _wire_followers(services)
    services._app._web_server = None

    _fake_ifaces(monkeypatch, {})
    _drive_down_polls(services)

    assert sync.ips == [None], "sync kept sending because there was no web server to suspend alongside it"


def test_follow_station_ip_tolerates_missing_services(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._web_server = None
    services._app._marker_catalog_sync = None
    services._follow_station_ip()


def test_alerts_are_empty_before_the_first_poll(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    assert services.network_alerts() == []


def test_applying_psn_routes_through_the_rebind_orchestrator(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._server = None
    services._app._psn_receiver = None
    applied: list[str] = []
    services.apply_psn_source_ip_change = applied.append  # type: ignore[method-assign]
    psn = next(p for p in services._build_network_planes() if p.label == "PSN")
    psn.apply("10.0.0.9")
    assert applied == ["10.0.0.9"]


class _PsnSide:
    """A PSN server or receiver as the PSN plane sees and rebinds it."""

    def __init__(self, bound: str | None, *, enabled: bool = True, bind_ok: bool = True) -> None:
        self.bound = bound
        self.enabled = enabled
        self.bind_ok = bind_ok
        # Built with the station address whether or not it bound, like the real ones.
        self._source_ip = "192.168.1.5"
        self._source_iface = "eth0"
        self._mcast_ip = self.group = "236.10.10.10"
        self.rebinds: list[str] = []
        self.rebind_ifaces: list[object] = []

    def bound_source_ip(self) -> str | None:
        return self.bound

    def rebind(self, source_ip: str, **kwargs: object) -> None:
        self.rebinds.append(source_ip)
        self.rebind_ifaces.append(kwargs.get("source_iface"))
        self.bound = None
        if not self.bind_ok:
            raise OSError(f"PSN receiver failed to bind to source_ip={source_ip!r}")
        self.bound = self._source_ip = source_ip

    def stop(self) -> None:
        self.bound = None


def _psn_observer(monkeypatch, server: _PsnSide | None, receiver: _PsnSide | None):
    from openfollow.runtime.network_observer import NetworkPlaneObserver

    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    services._app._server = server
    services._app._psn_receiver = receiver
    now = [0.0]
    planes = [p for p in services._build_network_planes() if p.label == "PSN"]
    return NetworkPlaneObserver(planes=planes, clock=lambda: now[0]), now


def test_a_psn_receiver_that_never_bound_is_reported_and_retried(monkeypatch) -> None:
    """The PSN plane covers its input: a receiver that failed to bind at startup
    beside a running output used to read ``ok`` and never be started again."""
    server = _PsnSide("192.168.1.5")
    receiver = _PsnSide(None, bind_ok=False)
    observer, now = _psn_observer(monkeypatch, server, receiver)

    observer.poll()
    assert observer.alerts() == ["PSN: eth0 – PSN receiver failed to bind to source_ip='192.168.1.5'"]
    assert observer.snapshot()[0].state == "failing"
    assert server.bound == "192.168.1.5", "a receiver failure stopped the output"
    attempts = len(receiver.rebinds)
    now[0] += 1.0
    observer.poll()
    assert len(receiver.rebinds) == attempts, "retried inside the backoff"

    receiver.bind_ok = True
    now[0] += 120.0
    observer.poll()
    assert observer.alerts() == []
    assert receiver.bound == "192.168.1.5"
    assert set(receiver.rebind_ifaces) == {"eth0"}
    assert server.rebinds == [], "the input's retries recycled a healthy output"


def _refuse_psn_input_socket(monkeypatch) -> dict[str, bool]:
    """Every pinned PSN receive socket is refused, as while another program holds the port, until ``free`` is set."""
    import openfollow.psn.receiver as receiver_module

    port = {"free": False}

    def _open(_ip: str, _port: int, _iface: str, _group: str = "") -> socket.socket:
        if not port["free"]:
            raise OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        return sock

    monkeypatch.setattr(receiver_module, "_pinned_socket", _open)
    return port


def test_psn_output_returns_after_an_outage_while_input_cannot_bind(monkeypatch) -> None:
    """Another program holding the PSN port costs the input, never the output,
    which is back on the first poll that finds the address."""
    from openfollow.psn.receiver import PsnReceiver
    from openfollow.runtime.network_observer import DOWN_POLLS_BEFORE_SUSPEND

    port = _refuse_psn_input_socket(monkeypatch)
    receiver = PsnReceiver(source_ip="192.168.1.5", source_iface="eth0")
    receiver.start()
    server = _PsnSide("192.168.1.5")
    observer, now = _psn_observer(monkeypatch, server, receiver)
    input_failed = ["PSN: eth0 – PSN receiver failed to bind to source_ip='192.168.1.5'"]

    observer.poll()
    assert (server.bound, observer.alerts()) == ("192.168.1.5", input_failed)

    _fake_ifaces(monkeypatch, {})
    for _ in range(DOWN_POLLS_BEFORE_SUSPEND):
        now[0] += 1.0
        observer.poll()
    assert server.bound is None

    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    now[0] += 1.0
    observer.poll()
    assert server.bound == "192.168.1.5", "the dead input kept the output off"
    assert observer.alerts() == input_failed

    # The retries are the input's alone: the running output is not recycled for them.
    rebinds = len(server.rebinds)
    now[0] += 60.0
    observer.poll()
    assert observer.alerts() == input_failed
    port["free"] = True
    now[0] += 60.0
    observer.poll()
    try:
        assert receiver.bound_source_ip() == "192.168.1.5"
        assert observer.alerts() == []
        assert len(server.rebinds) == rebinds
    finally:
        receiver.stop()


def test_psn_output_is_rebuilt_after_an_outage_too_short_to_stop_it(monkeypatch) -> None:
    """The kernel dropped the socket's route with the address, so an output that
    still reads bound is rebuilt once, also while the input cannot bind."""
    server = _PsnSide("192.168.1.5")
    receiver = _PsnSide(None, bind_ok=False)
    observer, now = _psn_observer(monkeypatch, server, receiver)

    _fake_ifaces(monkeypatch, {})
    observer.poll()
    assert server.bound == "192.168.1.5"
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    for _ in range(3):
        now[0] += 60.0
        observer.poll()

    assert server.rebinds == ["192.168.1.5"]
    assert len(receiver.rebinds) == 3


def test_psn_output_follows_a_new_address_the_input_cannot(monkeypatch) -> None:
    """A renewed lease leaves nothing to go back to: the output moves on the same poll."""
    server = _PsnSide("192.168.1.5")
    receiver = _PsnSide("192.168.1.5", bind_ok=False)
    observer, _now = _psn_observer(monkeypatch, server, receiver)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.77"})

    observer.poll()

    assert server.bound == "192.168.1.77"
    assert observer.alerts() == ["PSN: eth0 – PSN receiver failed to bind to source_ip='192.168.1.77'"]


def test_psn_input_switched_off_leaves_the_plane_whole(monkeypatch) -> None:
    server = _PsnSide("192.168.1.5")
    receiver = _PsnSide(None, enabled=False)
    observer, _now = _psn_observer(monkeypatch, server, receiver)

    observer.poll()

    assert observer.alerts() == []
    assert (server.rebinds, receiver.rebinds) == ([], [])


def test_psn_input_without_an_output_is_left_bound(monkeypatch) -> None:
    """PSN output that failed to start leaves the receiver as the whole plane:
    a bound one is not torn down and rebound once a second."""
    receiver = _PsnSide("192.168.1.5")
    observer, now = _psn_observer(monkeypatch, None, receiver)

    observer.poll()
    now[0] += 1.0
    observer.poll()

    assert receiver.rebinds == []
    assert observer.snapshot()[0].state == "ok"


def test_suspending_psn_tolerates_a_service_that_never_started(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._server = None
    services._app._psn_receiver = None
    next(p for p in services._build_network_planes() if p.label == "PSN").suspend()


def test_applying_otp_re_resolves_through_its_orchestrator(monkeypatch) -> None:
    """The orchestrator resolves the pin itself, so it binds the address this
    poll observed rather than one the observer passed along."""
    services = _build_services_with_psutil_backend(monkeypatch)
    applied: list[object] = []
    services.apply_otp_output_change = applied.append  # type: ignore[method-assign]
    otp = next(p for p in services._build_network_planes() if p.label == "OTP output")
    otp.apply("10.0.0.9")
    assert applied == [services._app._config.otp_output]


def test_suspending_otp_stops_the_server(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)

    class _Server:
        def __init__(self) -> None:
            self.stopped = 0

        def stop(self) -> None:
            self.stopped += 1

    server = _Server()
    services._app._otp_server = server
    otp = next(p for p in services._build_network_planes() if p.label == "OTP output")
    otp.suspend()
    assert server.stopped == 1
    services._app._otp_server = None
    otp.suspend()  # no server to stop


def test_observe_builds_the_observer_once(monkeypatch) -> None:
    """Housekeeping calls this ~10x/s; rebuilding the plane list each time
    would re-enumerate interfaces on every tick."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    services.apply_psn_source_ip_change = lambda _ip: None  # type: ignore[method-assign]
    services._follow_station_ip = lambda: None  # type: ignore[method-assign]

    services.observe_network_planes()
    first = services._network_observer
    services.observe_network_planes()
    assert services._network_observer is first


def test_automatic_stays_where_it_settled_when_a_second_adapter_appears(monkeypatch, tmp_path) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    monkeypatch.setattr(net_utils, "pick_primary_ipv4", lambda: min(net_utils.get_local_ipv4_addresses()))
    now = [1000.0]
    monkeypatch.setattr("openfollow.services.time.monotonic", lambda: now[0])
    services._app._config_path = str(tmp_path / "config.toml")
    services._app._config.psn_source_iface = ""
    services._follow_station_ip = lambda: None  # type: ignore[method-assign]
    (tmp_path / "automatic-interface.txt").write_text("eth0\n")
    services.apply_psn_source_ip_change = lambda _ip: None  # type: ignore[method-assign]
    _fake_ifaces(monkeypatch, {"eth0": "192.0.2.20", "eth1": "192.0.2.10"})
    psn = services._build_network_planes()[0]
    assert psn.resolve()[0] == "192.0.2.10"
    try:
        services.init_automatic_interface()
        services.observe_network_planes()
        assert psn.resolve()[0] == "192.0.2.20"
        services._app._config.psn_source_iface = "eth1"
        now[0] += 2
        services.observe_network_planes()
        assert net_utils.home_interface() == ""
    finally:
        net_utils.set_home_interface("")


def test_station_followers_share_the_observer_throttle(monkeypatch) -> None:
    """Resolving the station address enumerates every adapter, and
    housekeeping runs at 100ms - paying that ten times a second on the render
    thread is exactly what the observer's own throttle exists to avoid."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    services.apply_psn_source_ip_change = lambda _ip: None  # type: ignore[method-assign]

    followed: list[int] = []
    services._follow_station_ip = lambda: followed.append(1)  # type: ignore[method-assign]

    services.observe_network_planes()
    services.observe_network_planes()  # same instant - throttled
    assert len(followed) == 1


def test_station_followers_do_not_move_to_another_interface(monkeypatch) -> None:
    """The station interface being down must not put this station's identity -
    its name, marker names and colours - on whatever else happens to be up, at
    the exact moment the observer is stopping PSN for that same reason."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    services._app._config.psn_source_iface = "eth0_gone"

    class _Sync:
        def __init__(self) -> None:
            self.ips: list[str] = []

        def update_iface_ip(self, ip: str, *, iface: str = "", force: bool = False) -> None:
            self.ips.append(ip)

    class _Server:
        def __init__(self) -> None:
            self.refreshes = 0
            self.suspends = 0

        def refresh_local_ip(self) -> None:
            self.refreshes += 1

        def suspend_beacons(self) -> None:
            self.suspends += 1

    sync, server = _Sync(), _Server()
    services._app._marker_catalog_sync = sync
    services._app._web_server = server
    _drive_down_polls(services)
    assert server.refreshes == 0
    # Not merely "not repointed": both followers are told to stop, so each
    # goes quiet by decision instead of waiting for a send on a dead address
    # to fail. None is the sync's own "stay silent" state.
    assert sync.ips == [None]
    assert server.suspends == 1


def test_suspending_psn_stops_the_receiver_even_if_the_server_raises(monkeypatch) -> None:
    """Aborting on the first failure left the receiver joined on the dead
    address - the exact outcome the suspend exists to prevent - and swallowed
    the HUD alert with it."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _Boom:
        def stop(self) -> None:
            raise OSError("stop failed")

    class _Stoppable:
        def __init__(self) -> None:
            self.stopped = 0

        def stop(self) -> None:
            self.stopped += 1

    receiver = _Stoppable()
    services._app._server = _Boom()
    services._app._psn_receiver = receiver
    psn = next(p for p in services._build_network_planes() if p.label == "PSN")
    with pytest.raises(OSError, match="stop failed"):
        psn.suspend()
    assert receiver.stopped == 1


def test_a_disabled_otp_output_is_not_a_plane_to_alert_on(monkeypatch) -> None:
    """The shipped default has OTP off; a false 'is down' row would put a
    second fault on the HUD for a protocol nobody enabled."""
    services = _build_services_with_psutil_backend(monkeypatch)
    otp = next(p for p in services._build_network_planes() if p.label == "OTP output")
    services._app._config.otp_output.enabled = False
    assert otp.enabled() is False
    services._app._config.otp_output.enabled = True
    assert otp.enabled() is True


def test_plane_current_reports_the_live_binding(monkeypatch) -> None:
    """Drives the 'already bound correctly, leave it alone' decision, which is
    what keeps the first poll from tearing down a healthy startup binding."""
    services = _build_services_with_psutil_backend(monkeypatch)

    class _Server:
        def bound_source_ip(self) -> str | None:
            return "192.168.1.5"

    services._app._server = _Server()
    services._app._psn_receiver = None
    services._app._otp_server = None
    planes = {p.label: p for p in services._build_network_planes()}
    assert planes["PSN"].current() == "192.168.1.5"
    assert planes["OTP output"].current() is None


# The address every follower test's interface resolves to.
_FOLLOWER_ADDRESS = "192.168.1.5"


class _FollowerSync:
    """Models the real short-circuit, not just the call.

    A double that only recorded the address could not tell one rebuild from
    two, which is exactly the defect this shape exists to catch: a forced
    reopen stacked on a repoint tears down sockets the worker may have just
    opened. ``rebuilds`` counts what the real object would actually do.
    """

    def __init__(self, iface_ip: str | None = None) -> None:
        self.ips: list[str | None] = []
        self.reopens = 0
        self.rebuilds = 0
        self._iface_ip = iface_ip

    def update_iface_ip(self, ip: str | None, *, iface: str = "", force: bool = False) -> None:
        self.ips.append(ip)
        if ip == self._iface_ip and not force:
            return
        self._iface_ip = ip
        self.reopen()

    def reopen(self) -> None:
        self.reopens += 1
        self.rebuilds += 1


class _FollowerServer:
    """Same contract as the real server: the refresh reports whether it
    repointed, so a caller can tell the rebuild has already happened."""

    def __init__(self, local_ip: str | None = None) -> None:
        self.refreshes = 0
        self.reopens = 0
        self.suspends = 0
        self.rebuilds = 0
        self._local_ip = local_ip

    def refresh_local_ip(self) -> bool:
        self.refreshes += 1
        if self._local_ip == _FOLLOWER_ADDRESS:
            return False
        self._local_ip = _FOLLOWER_ADDRESS
        self.rebuilds += 1
        return True

    def reopen_beacons(self) -> None:
        self.reopens += 1
        self.rebuilds += 1

    def suspend_beacons(self) -> None:
        self.suspends += 1
        self.rebuilds += 1
        self._local_ip = None


def _drive_down_polls(services, count: int | None = None) -> None:
    """Poll a down interface until the suspend debounce clears.

    The followers debounce on the same count as the observer's own planes, so a
    test that wants the suspended state has to earn it rather than assume the
    first poll does it.
    """
    from openfollow.runtime.network_observer import DOWN_POLLS_BEFORE_SUSPEND

    for _ in range(DOWN_POLLS_BEFORE_SUSPEND if count is None else count):
        services._follow_station_ip()


def _wire_followers(services):
    """Wired the way production starts: both followers already pointed at the
    station address, so a steady poll is a genuine no-op rather than an
    artefact of the double booting blank."""
    sync = _FollowerSync(_FOLLOWER_ADDRESS)
    server = _FollowerServer(_FOLLOWER_ADDRESS)
    services._app._marker_catalog_sync = sync
    services._app._web_server = server
    return sync, server


def test_station_followers_rebuild_after_a_same_lease_flap(monkeypatch) -> None:
    """The observer forces its own planes to rebuild after an outage even at an
    unchanged address; the followers short-circuit on an unchanged IP, so a
    replug returning the same lease left catalog sync and the beacon joined to
    memberships the kernel had already dropped - converging with nobody while
    looking healthy."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    sync, server = _wire_followers(services)

    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()
    assert (sync.rebuilds, server.rebuilds) == (0, 0)

    _fake_ifaces(monkeypatch, {})  # cable out
    _drive_down_polls(services)

    before = (sync.rebuilds, server.rebuilds)
    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})  # same lease back
    services._follow_station_ip()

    # Exactly one, not zero and not two: zero leaves both joined to
    # memberships the kernel dropped, and two tears down sockets the worker
    # may have just opened.
    assert sync.rebuilds - before[0] == 1
    assert server.rebuilds - before[1] == 1


def test_a_blip_shorter_than_the_debounce_still_forces_a_rebuild(monkeypatch) -> None:
    """The case the forced rebuild actually exists for.

    An outage too short to trip the suspend debounce never puts the followers
    into their silent state, so the address they hold is still the one that
    comes back - and their own short-circuit would skip the rebuild. The
    kernel dropped the membership and the egress route regardless of how long
    the cable was out, so the flag has to override that guard.
    """
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    sync, server = _wire_followers(services)

    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()
    assert (sync.rebuilds, server.rebuilds) == (0, 0)

    # One missed sample - below DOWN_POLLS_BEFORE_SUSPEND, so nothing suspends.
    _fake_ifaces(monkeypatch, {})
    services._follow_station_ip()
    assert server.suspends == 0, "the blip should not have reached the suspend"
    assert None not in sync.ips, "the blip should not have silenced sync"

    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()

    assert sync.rebuilds == 1, "the unchanged address skipped the rebuild the kernel needs"
    assert server.rebuilds == 1


def test_a_steady_station_never_forces_a_rebuild(monkeypatch) -> None:
    """Rebuilding sockets once a second would be worse than the bug."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    sync, server = _wire_followers(services)
    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    for _ in range(5):
        services._follow_station_ip()
    assert (sync.rebuilds, server.rebuilds) == (0, 0)


def test_the_outage_flag_clears_after_one_recovery(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.psn_source_iface = "eth0"
    sync, server = _wire_followers(services)
    _fake_ifaces(monkeypatch, {})
    _drive_down_polls(services)
    before = (sync.rebuilds, server.rebuilds)
    _fake_ifaces(monkeypatch, {"eth0": _FOLLOWER_ADDRESS})
    services._follow_station_ip()
    services._follow_station_ip()
    # The second healthy poll must not force a further rebuild.
    assert sync.rebuilds - before[0] == 1
    assert server.rebuilds - before[1] == 1


# VLAN providers / handlers
# --------------------------------------------------------------------------- #


def test_vlan_provider_reports_unsupported_without_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    assert services._network_vlan_provider() == {"supported": False, "vlans": []}


def test_vlan_provider_reports_unsupported_on_a_read_only_backend(monkeypatch) -> None:
    """The psutil backend reads interfaces; it cannot create links."""
    services = _build_services_with_psutil_backend(monkeypatch)
    assert services._network_vlan_provider() == {"supported": False, "vlans": []}


def test_vlan_provider_lists_the_backend_vlans(monkeypatch) -> None:
    from openfollow.network.adapter import VlanInterface

    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    fake.vlans = [VlanInterface(name="eth0.10", parent="eth0", vlan_id=10)]
    services._network_adapter = fake
    assert services._network_vlan_provider() == {
        "supported": True,
        "vlans": [{"name": "eth0.10", "parent": "eth0", "vlan_id": 10}],
    }


def test_vlan_provider_survives_a_backend_failure(monkeypatch) -> None:
    """Still reports supported – the backend does own links, this read just
    failed – so the card keeps the controls rather than pretending the
    station cannot do VLANs at all."""
    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    fake.vlan_list_raises = True
    services._network_adapter = fake
    assert services._network_vlan_provider() == {"supported": True, "vlans": []}


def test_vlan_create_calls_the_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    services._network_adapter = fake
    result = services._handle_network_vlan_create("eth0", 10)
    assert result.ok is True
    assert fake.vlans_created == [("eth0", 10)]


def test_vlan_create_refused_on_a_read_only_host(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    result = services._handle_network_vlan_create("eth0", 10)
    assert result.ok is False and "Read-only" in result.message


def test_vlan_create_refused_without_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    result = services._handle_network_vlan_create("eth0", 10)
    assert result.ok is False and "No network adapter" in result.message


def test_vlan_delete_calls_the_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    services._network_adapter = fake
    result = services._handle_network_vlan_delete("eth0.10")
    assert result.ok is True
    assert fake.vlans_deleted == ["eth0.10"]


def test_vlan_delete_refused_on_a_read_only_host(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    result = services._handle_network_vlan_delete("eth0.10")
    assert result.ok is False and "Read-only" in result.message


def test_vlan_delete_refused_without_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    result = services._handle_network_vlan_delete("eth0.10")
    assert result.ok is False and "No network adapter" in result.message


class _RecordingVideoReceiver:
    def __init__(self, pinned_to: str | None = None) -> None:
        self.pinned_to = pinned_to
        self.released: list[str] = []
        self.pin_outages: list[str] = []

    def release_for_pin(self, detail: str) -> None:
        self.released.append(detail)
        self.pinned_to = None

    def mark_pin_down(self, detail: str) -> None:
        self.pin_outages.append(detail)


def _video_plane(services, receiver):
    services._app._video_receiver = receiver
    return next(p for p in services._build_network_planes() if p.label == "Video input")


def test_video_input_plane_follows_its_own_and_the_station_interface(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    cfg = services._app._config
    cfg.video_source_type = "srt"
    cfg.psn_source_iface = "eth0"
    cfg.video_input_iface = "eth1"
    plane = _video_plane(services, _RecordingVideoReceiver())

    assert plane.resolve() == ("10.0.0.9", "iface", "eth1")
    cfg.video_input_iface = ""
    assert plane.resolve() == ("192.168.1.5", "station", "eth0")


@pytest.mark.parametrize(
    ("source", "pin", "has_receiver", "expected"),
    [
        ("srt", "eth1", True, True),
        ("rtsp", "eth1", True, True),
        ("rtp", "eth1", True, True),
        ("srt", "", True, False),
        ("testpattern", "eth1", True, False),
        ("ndi", "eth1", True, False),
        ("srt", "eth1", False, False),
    ],
    ids=["srt", "rtsp", "rtp", "nothing-pinned", "media-gallery", "ndi", "no-receiver"],
)
def test_video_input_is_a_plane_only_for_a_pinned_network_input(
    monkeypatch, source: str, pin: str, has_receiver: bool, expected: bool
) -> None:
    """An input that cannot honour the pin is not broken when its interface
    goes away, so it must not alert."""
    services = _build_services_with_psutil_backend(monkeypatch)
    cfg = services._app._config
    cfg.video_source_type = source
    cfg.video_input_iface = pin
    plane = _video_plane(services, _RecordingVideoReceiver() if has_receiver else None)
    assert plane.enabled() is expected


def test_a_blank_video_pin_is_followed_through_the_station(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    cfg = services._app._config
    cfg.video_source_type = "srt"
    cfg.psn_source_iface = "eth0"
    receiver = _RecordingVideoReceiver(pinned_to="192.168.1.5")
    plane = _video_plane(services, receiver)
    assert plane.enabled() is True
    plane.suspend()
    # The interface that went away is the station's, so the verdict names it.
    assert receiver.released == ["eth0 has no address"]


def test_a_video_pin_outage_names_the_interface_by_label(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.network_mode = "advanced"
    cfg = services._app._config
    cfg.video_source_type = "srt"
    cfg.video_input_iface = "eth1"
    cfg.interface_labels = {"eth1": "Video"}
    receiver = _RecordingVideoReceiver(pinned_to="10.0.0.9")
    _video_plane(services, receiver).suspend()
    assert receiver.released == ["Video (eth1) has no address"]


@pytest.mark.parametrize(
    ("source", "field", "url"),
    [
        ("srt", "srt_host", "srt://127.0.0.1:5000"),
        ("rtp", "rtp_url", "rtp://0.0.0.0:5004"),
    ],
    ids=["srt-loopback", "rtp-wildcard"],
)
def test_an_input_no_followed_pin_governs_is_not_a_plane(monkeypatch, source: str, field: str, url: str) -> None:
    """Its traffic never touches the station interface, so that interface going
    away must not stop it."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    cfg = services._app._config
    cfg.video_source_type = source
    setattr(cfg, field, url)
    cfg.psn_source_iface = "eth0"
    plane = _video_plane(services, _RecordingVideoReceiver())
    assert plane.enabled() is False


def _local_source_plane(monkeypatch, services, pin: str, receiver):  # noqa: ANN001
    cfg = services._app._config
    cfg.video_source_type = "rtsp"
    cfg.rtsp_url = "rtsp://192.168.1.5:8554/relay"
    cfg.psn_source_iface = "eth0"
    cfg.video_input_iface = pin
    swaps: list[object] = []
    monkeypatch.setattr(services, "swap_video", swaps.append)
    return _video_plane(services, receiver), swaps


def test_a_source_at_the_pinned_interfaces_own_address_is_rebuilt_when_it_returns(monkeypatch) -> None:
    """Whether the pin governs the input must not change with the addresses: a
    plane that switched itself off once its source was stopped never rebuilt it."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    receiver = _RecordingVideoReceiver(pinned_to="192.168.1.5")
    plane, swaps = _local_source_plane(monkeypatch, services, "", receiver)
    assert plane.enabled() is True

    _fake_ifaces(monkeypatch, {})
    assert plane.enabled() is True
    plane.suspend()
    # Its address went with the interface, so there is nothing left to receive from.
    assert receiver.released == ["eth0 has no address"]

    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    assert plane.enabled() is True
    plane.apply("192.168.1.5")
    assert len(swaps) == 1


def test_a_source_on_this_station_outlives_another_interface(monkeypatch) -> None:
    """Its traffic never leaves the box: the pinned interface going away neither stops nor rebuilds it."""
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    receiver = _RecordingVideoReceiver(pinned_to="10.0.0.9")
    plane, swaps = _local_source_plane(monkeypatch, services, "eth1", receiver)

    plane.suspend()
    plane.outage()
    assert receiver.released == []
    assert receiver.pin_outages == []

    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "10.0.0.9"})
    plane.apply("10.0.0.9")
    assert swaps == []
    # A different address is a different binding: rebuilt.
    plane.apply("10.0.0.10")
    assert len(swaps) == 1


def test_video_input_plane_reports_what_the_input_was_built_for(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    receiver = _RecordingVideoReceiver(pinned_to="10.0.0.9")
    plane = _video_plane(services, receiver)
    assert plane.current() == "10.0.0.9"

    receiver.pinned_to = None
    assert plane.current() is None
    services._app._video_receiver = None
    assert plane.current() is None


def test_video_input_plane_stops_and_rebuilds_the_input(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.video_source_type = "srt"
    services._app._config.video_input_iface = "eth1"
    receiver = _RecordingVideoReceiver(pinned_to="10.0.0.9")
    plane = _video_plane(services, receiver)
    swapped: list = []
    monkeypatch.setattr(services, "swap_video", swapped.append)

    plane.suspend()
    assert receiver.released == ["eth1 has no address"]

    plane.apply("10.0.0.9")
    assert swapped == [services._app._config]

    services._app._video_receiver = None
    plane.suspend()  # nothing to stop
    assert receiver.released == ["eth1 has no address"]


def test_video_input_plane_reports_the_outage_to_the_receiver(monkeypatch) -> None:
    """The card over the last picture appears with the interface's row, not once the plane is stopped."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.video_source_type = "srt"
    services._app._config.video_input_iface = "eth1"
    receiver = _RecordingVideoReceiver(pinned_to="10.0.0.9")
    plane = _video_plane(services, receiver)

    plane.outage()
    assert receiver.pin_outages == ["eth1 has no address"]
    assert receiver.released == []

    services._app._video_receiver = None
    plane.outage()  # nothing to mark
    assert receiver.pin_outages == ["eth1 has no address"]


def test_video_input_plane_looks_the_camera_up_again_before_rebuilding(monkeypatch) -> None:
    """A lookup that failed while the interface had no address must not hold the camera off once it returns."""
    from openfollow.video.inputs import _pin

    services = _build_services_with_psutil_backend(monkeypatch)
    cfg = services._app._config
    cfg.video_source_type = "rtsp"
    cfg.rtsp_url = "rtsp://camera.example:554/stream"
    cfg.video_input_iface = "eth1"
    forgotten: list[str] = []
    monkeypatch.setattr(_pin, "forget_failure", forgotten.append)
    swapped: list = []
    monkeypatch.setattr(services, "swap_video", lambda c: swapped.append(list(forgotten)))
    plane = _video_plane(services, _RecordingVideoReceiver(pinned_to=None))

    plane.apply("10.0.0.9")
    assert swapped == [["camera.example"]]


def test_address_sources_provider_hands_the_backends_readings_on(monkeypatch) -> None:
    from openfollow.network.adapter import AddressSourceReading, BackendReadError

    services = _build_services_with_psutil_backend(monkeypatch)
    provider = services._network_address_sources_provider

    class _Backend:
        readings: list[AddressSourceReading] | None = [
            AddressSourceReading("eth0", "192.0.2.5", "static", dns=("192.0.2.1",)),
            AddressSourceReading("eth1", "198.51.100.7", "unreadable", "nmcli failed (rc=8)", dns_reason="no answer"),
        ]

        def read_address_sources(self):
            if isinstance(self.readings, Exception):
                raise self.readings
            return self.readings

    backend = _Backend()
    services._network_adapter = backend
    assert provider() == [
        {"name": "eth0", "address": "192.0.2.5", "source": "static", "reason": ""}
        | {"dns": ("192.0.2.1",), "dns_reason": ""},
        {"name": "eth1", "address": "198.51.100.7", "source": "unreadable", "reason": "nmcli failed (rc=8)"}
        | {"dns": None, "dns_reason": "no answer"},
    ]
    backend.readings = None
    assert provider() is None
    backend.readings = BackendReadError("Error: NetworkManager is not running.")  # type: ignore[assignment]
    with pytest.raises(BackendReadError, match="not running"):
        provider()
    services._network_adapter = None
    assert provider() is None


def test_address_sources_provider_on_a_read_only_backend_says_it_cannot_tell(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    assert services._network_address_sources_provider() is None


def test_network_plane_status_reports_the_observer_snapshot(monkeypatch) -> None:
    from openfollow.runtime.network_observer import NetworkPlaneObserver, Plane

    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_observer = None
    assert services.network_plane_status() == []

    plane = Plane(
        label="PSN",
        resolve=lambda: ("192.0.2.10", "iface", "eth0"),
        current=lambda: "192.0.2.10",
        apply=lambda _address: None,
        suspend=lambda: None,
    )
    services._network_observer = NetworkPlaneObserver(planes=[plane], clock=lambda: 0.0)
    services._network_observer.poll()
    assert services.network_plane_status() == [
        {
            "label": "PSN",
            "iface": "eth0",
            "address": "192.0.2.10",
            "bound": "192.0.2.10",
            "state": "ok",
            "detail": "",
            "resolved": True,
        }
    ]


def test_an_outage_alert_names_the_adapter_by_its_label(monkeypatch) -> None:
    """The station's own labels name the interface on the HUD, and an adapter
    that is gone reads as not connected rather than down."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._config.network_mode = "advanced"
    _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
    services._app._config.psn_source_iface = "eth0"
    services._app._config.otp_output.enabled = True
    services._app._config.otp_output.source_iface = "enx00e04c68a1f2"
    services._app._config.interface_labels = {"enx00e04c68a1f2": "Lighting backup"}
    services.apply_psn_source_ip_change = lambda _ip: None  # type: ignore[method-assign]
    services._follow_station_ip = lambda: None  # type: ignore[method-assign]

    services.observe_network_planes()
    assert "OTP output: Lighting backup (enx00e04c68a1f2) is not connected" in services.network_alerts()


def _failing_sender(label: str, err: int, dest: str, *, platform: str = "linux") -> SimpleNamespace:
    """A sender whose sends have kept failing, exposed the way every real sender is."""
    from openfollow.send_health import FAILING_AFTER_S, SendHealth

    now = [100.0]
    health = SendHealth(label, clock=lambda: now[0], platform=platform)
    health.record_failure(OSError(err, os.strerror(err)), dest)
    now[0] += FAILING_AFTER_S
    health.record_failure(OSError(err, os.strerror(err)), dest)
    return SimpleNamespace(send_health=health)


def test_a_sender_whose_sends_keep_failing_is_a_network_row(monkeypatch) -> None:
    from openfollow.send_health import SEND_FAILING_ACTION, SendAlert

    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._rttrpm_server = _failing_sender("RTTrPM output", errno.EACCES, "192.0.2.20")

    row = SendAlert(f"RTTrPM output: sends keep failing ({os.strerror(errno.EACCES)})", SEND_FAILING_ACTION)
    assert services.network_alert_rows() == [row]
    assert services.network_alerts() == [row.text]


def test_the_viewer_streams_failing_sends_are_a_row_of_their_own(monkeypatch) -> None:
    from openfollow.send_health import SEND_FAILING_ACTION, SendAlert, SendHealth

    services = _build_services_with_psutil_backend(monkeypatch)
    viewer = _failing_sender("PSN viewer stream", errno.EACCES, "239.255.50.51")
    services._app._server = SimpleNamespace(send_health=SendHealth("PSN"), viewer=viewer)

    row = SendAlert(f"PSN viewer stream: sends keep failing ({os.strerror(errno.EACCES)})", SEND_FAILING_ACTION)
    assert services.network_alert_rows() == [row]


def test_the_viewer_stream_is_part_of_psns_plane(monkeypatch) -> None:
    from openfollow.runtime.network_observer import NetworkPlaneObserver, Plane
    from openfollow.send_health import SendHealth

    services = _build_services_with_psutil_backend(monkeypatch)
    plane = Plane(
        label="PSN",
        resolve=lambda: ("", "down", "eth0"),
        current=lambda: None,
        apply=lambda _address: None,
        suspend=lambda: None,
    )
    services._network_observer = NetworkPlaneObserver(planes=[plane], clock=lambda: 0.0)
    services._network_observer.poll()
    viewer = _failing_sender("PSN viewer stream", errno.ENETUNREACH, "239.255.50.51")
    services._app._server = SimpleNamespace(send_health=SendHealth("PSN"), viewer=viewer)

    assert services.network_alerts() == ["PSN: eth0 is down"]


def test_macos_refusing_every_sender_is_one_row_naming_local_network(monkeypatch) -> None:
    from openfollow.send_health import LOCAL_NETWORK_ACTION, LOCAL_NETWORK_HUD_TEXT, LOCAL_NETWORK_TEXT

    services = _build_services_with_psutil_backend(monkeypatch)
    refused = (errno.EHOSTUNREACH, "236.10.10.10")
    services._app._server = _failing_sender("PSN", *refused, platform="darwin")
    services._app._web_server = SimpleNamespace(beacon_sender=_failing_sender("Discovery", *refused, platform="darwin"))
    services._app._marker_catalog_sync = _failing_sender("Marker sync", *refused, platform="darwin")

    # The Operator Screen names the permission; the web states the observation, the permission under it.
    assert services.network_alerts() == [LOCAL_NETWORK_HUD_TEXT]
    assert services._network_stats()["alerts"] == [{"text": LOCAL_NETWORK_TEXT, "action": LOCAL_NETWORK_ACTION}]


def test_linux_refusing_the_same_way_never_names_local_network(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._server = _failing_sender("PSN", errno.EHOSTUNREACH, "236.10.10.10", platform="linux")

    assert services.network_alerts() == [f"PSN: sends keep failing ({os.strerror(errno.EHOSTUNREACH)})"]
    assert "Local Network" not in repr(services._network_stats())


def test_a_sender_on_a_plane_reported_down_is_not_reported_again(monkeypatch) -> None:
    """The observer's row already says why: the interface has no address."""
    from openfollow.runtime.network_observer import NetworkPlaneObserver, Plane

    services = _build_services_with_psutil_backend(monkeypatch)
    plane = Plane(
        label="PSN",
        resolve=lambda: ("", "down", "eth0"),
        current=lambda: None,
        apply=lambda _address: None,
        suspend=lambda: None,
    )
    services._network_observer = NetworkPlaneObserver(planes=[plane], clock=lambda: 0.0)
    services._network_observer.poll()
    services._app._server = _failing_sender("PSN", errno.ENETUNREACH, "236.10.10.10")
    beacon = _failing_sender("Discovery", errno.ENETUNREACH, "239.255.50.50")
    services._app._web_server = SimpleNamespace(beacon_sender=beacon)
    services._app._rttrpm_server = _failing_sender("RTTrPM output", errno.ENETUNREACH, "192.0.2.20")

    assert services.network_alerts() == [
        "PSN: eth0 is down",
        f"RTTrPM output: sends keep failing ({os.strerror(errno.ENETUNREACH)})",
    ]


def test_a_plane_row_carries_its_next_step_to_the_web(monkeypatch) -> None:
    from openfollow.runtime.network_observer import PLANE_DOWN_ACTION, NetworkPlaneObserver, Plane

    services = _build_services_with_psutil_backend(monkeypatch)
    plane = Plane(
        label="PSN",
        resolve=lambda: ("", "down", "eth0"),
        current=lambda: None,
        apply=lambda _address: None,
        suspend=lambda: None,
    )
    services._network_observer = NetworkPlaneObserver(planes=[plane], clock=lambda: 0.0)
    services._network_observer.poll()
    assert services._network_stats()["alerts"] == [{"text": "PSN: eth0 is down", "action": PLANE_DOWN_ACTION}]


def test_one_stats_snapshot_reads_each_record_once(monkeypatch) -> None:
    """A streak that ends between two reads must not leave a row beside a sender reading ok."""
    from openfollow.send_health import SendHealth

    class _Recovering(SendHealth):
        def status(self):  # type: ignore[no-untyped-def]
            status = super().status()
            # Every later read finds the streak over.
            self.reset()
            return status

    from openfollow.send_health import FAILING_AFTER_S

    now = [100.0]
    health = _Recovering("RTTrPM output", clock=lambda: now[0])
    health.record_failure(OSError(errno.EACCES, os.strerror(errno.EACCES)), "192.0.2.20")
    now[0] += FAILING_AFTER_S
    health.record_failure(OSError(errno.EACCES, os.strerror(errno.EACCES)), "192.0.2.20")
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._rttrpm_server = SimpleNamespace(send_health=health)

    stats = services._network_stats()
    assert [sender["state"] for sender in stats["senders"]] == ["failing"]
    assert len(stats["alerts"]) == 1


def test_only_real_send_records_are_read(monkeypatch) -> None:
    """A sender object that exposes no record, or something else under the name, is skipped."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._app._server = SimpleNamespace()
    services._app._otp_server = SimpleNamespace(send_health=object())
    services._app._web_server = None
    assert services.network_alerts() == []
    assert services._network_stats() == {"alerts": [], "senders": []}


class _OscClient:
    """A UDP OSC client whose sends to the hosts in ``refusing`` raise ``send_errno``."""

    refusing: set[str] = set()
    send_errno = errno.ENETUNREACH

    def __init__(self, host: str, port: int, allow_broadcast: bool = False) -> None:  # noqa: ARG002
        self.host = host
        self._sock = SimpleNamespace(setsockopt=lambda *_a: None, close=lambda: None)

    def send_message(self, _address: str, _args: list) -> None:
        if self.host in self.refusing:
            raise OSError(self.send_errno, os.strerror(self.send_errno))


@pytest.fixture
def osc_services(monkeypatch):
    """Services whose OSC output reaches fake clients, failing on the second failure of a streak."""
    import openfollow.osc.service as osc_service_module
    import openfollow.send_health as send_health_module
    from openfollow.configuration import OscDestinationConfig, OscTransmitterConfig

    monkeypatch.setattr(osc_service_module, "SimpleUDPClient", _OscClient)
    monkeypatch.setattr(osc_service_module, "_resolve_host", lambda host: host)
    monkeypatch.setattr(osc_service_module, "pin_socket_egress", lambda *_a, **_k: None)
    monkeypatch.setattr(send_health_module, "FAILING_AFTER_S", 0.0)
    monkeypatch.setattr(_OscClient, "refusing", set())
    monkeypatch.setattr(_OscClient, "send_errno", errno.ENETUNREACH)
    services = _build_services_with_psutil_backend(monkeypatch)
    cfg = services._app._config
    cfg.osc_destinations.destinations = [
        OscDestinationConfig(id="desk", name="Lighting desk", host="192.0.2.40", port=8000),
        OscDestinationConfig(id="media", name="", host="192.0.2.41", port=53000),
    ]
    cfg.osc_transmitters.transmitters = [
        OscTransmitterConfig(id="row1", enabled=True, destination_id="desk"),
        OscTransmitterConfig(id="row2", enabled=True, destination_id="media"),
    ]
    return services


def _send_osc(services, dest_id: str, times: int = 2) -> None:
    dest = services._app._config.osc_destinations.get(dest_id)
    egress = services._osc_egress.for_destination(dest)
    for _ in range(times):
        services._osc_service.send(
            "/x", host=dest.host, port=dest.port, protocol=dest.protocol, framing=dest.framing, egress=egress
        )


def test_an_osc_destination_whose_sends_keep_failing_is_a_row_named_after_it(osc_services) -> None:
    from openfollow.send_health import OSC_SEND_FAILING_ACTION, SendAlert

    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    _send_osc(osc_services, "media")

    unreachable = os.strerror(errno.ENETUNREACH)
    assert osc_services.network_alert_rows() == [
        SendAlert(f"OSC to Lighting desk: sends keep failing ({unreachable})", OSC_SEND_FAILING_ACTION)
    ]
    senders = {sender["label"]: sender["state"] for sender in osc_services._network_stats()["senders"]}
    assert senders == {"OSC to Lighting desk": "failing", "OSC to 192.0.2.41:53000": "ok"}


def test_an_osc_destination_whose_client_cannot_be_created_is_a_row_named_after_it(osc_services, monkeypatch) -> None:
    """A name the show network cannot resolve never gets a client, and still gets a row."""
    import openfollow.osc.service as osc_service_module
    from openfollow.send_health import OSC_SEND_FAILING_ACTION, SendAlert

    def _resolve(host: str) -> str:
        if host == "console.invalid":
            raise OSError(f"DNS lookup for {host!r} failed: Name or service not known")
        return host

    monkeypatch.setattr(osc_service_module, "_resolve_host", _resolve)
    monkeypatch.setattr(osc_service_module, "_CREATE_RETRY_S", 0.0)
    osc_services._app._config.osc_destinations.get("desk").host = "console.invalid"
    _send_osc(osc_services, "desk")
    _send_osc(osc_services, "media")

    assert osc_services.network_alert_rows() == [
        SendAlert(
            "OSC to Lighting desk: sends keep failing"
            " (DNS lookup for 'console.invalid' failed: Name or service not known)",
            OSC_SEND_FAILING_ACTION,
        )
    ]
    senders = {sender["label"]: sender["state"] for sender in osc_services._network_stats()["senders"]}
    assert senders == {"OSC to Lighting desk": "failing", "OSC to 192.0.2.41:53000": "ok"}


def test_an_unnamed_osc_destination_is_named_by_its_address(osc_services) -> None:
    _OscClient.refusing.add("192.0.2.41")
    _send_osc(osc_services, "media")
    assert osc_services.network_alerts() == [
        f"OSC to 192.0.2.41:53000: sends keep failing ({os.strerror(errno.ENETUNREACH)})"
    ]


@pytest.mark.parametrize("unused", ["row-disabled", "destination-repointed"])
def test_an_osc_record_nothing_sends_through_any_more_raises_no_row(osc_services, unused: str) -> None:
    """Cached clients outlive their rows and repoints, and a dead one would otherwise stay up for good."""
    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    cfg = osc_services._app._config
    if unused == "row-disabled":
        cfg.osc_transmitters.transmitters[0].enabled = False
    else:
        cfg.osc_destinations.destinations[0].host = "192.0.2.50"
    assert osc_services.network_alerts() == []


@pytest.mark.parametrize("leave", ["row-disabled", "zones-disarmed", "destination-repointed"])
def test_an_osc_target_back_in_use_starts_with_a_clean_record(osc_services, leave: str) -> None:
    """Its cached client outlived the row, and the target may well be reachable by the time it returns."""
    from openfollow.configuration import TriggerZoneConfig

    cfg = osc_services._app._config
    if leave == "zones-disarmed":
        cfg.osc_transmitters.transmitters = []
        cfg.trigger_zones.zones = [TriggerZoneConfig(destination_id="desk")]
        cfg.trigger_zones.enabled = True
    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    assert len(osc_services.network_alerts()) == 1

    if leave == "row-disabled":
        cfg.osc_transmitters.transmitters[0].enabled = False
    elif leave == "zones-disarmed":
        cfg.trigger_zones.enabled = False
    else:
        cfg.osc_destinations.destinations[0].host = "192.0.2.50"
    osc_services.forget_idle_osc_send_records()
    _OscClient.refusing.clear()
    if leave == "row-disabled":
        cfg.osc_transmitters.transmitters[0].enabled = True
    elif leave == "zones-disarmed":
        cfg.trigger_zones.enabled = True
    else:
        cfg.osc_destinations.destinations[0].host = "192.0.2.40"

    assert osc_services.network_alerts() == []


def test_forgetting_idle_osc_records_keeps_a_streak_still_in_use(osc_services) -> None:
    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    osc_services._app._config.osc_transmitters.transmitters[1].enabled = False
    osc_services.forget_idle_osc_send_records()
    assert [row.split(":")[0] for row in osc_services.network_alerts()] == ["OSC to Lighting desk"]


def test_a_trigger_zone_destination_is_in_use_while_zones_are_armed(osc_services) -> None:
    from openfollow.configuration import TriggerZoneConfig

    cfg = osc_services._app._config
    cfg.osc_transmitters.transmitters = []
    cfg.trigger_zones.zones = [TriggerZoneConfig(destination_id="desk")]
    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    assert osc_services.network_alerts() == []
    cfg.trigger_zones.enabled = True
    assert [row.split(":")[0] for row in osc_services.network_alerts()] == ["OSC to Lighting desk"]


def test_two_destinations_sharing_one_target_are_one_row(osc_services) -> None:
    from openfollow.configuration import OscDestinationConfig, OscTransmitterConfig

    cfg = osc_services._app._config
    cfg.osc_destinations.destinations.append(
        OscDestinationConfig(id="desk2", name="Desk backup", host="192.0.2.40", port=8000)
    )
    cfg.osc_transmitters.transmitters.append(OscTransmitterConfig(id="row3", enabled=True, destination_id="desk2"))
    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    assert osc_services.network_alerts() == [
        f"OSC to Lighting desk, Desk backup: sends keep failing ({os.strerror(errno.ENETUNREACH)})"
    ]


def test_an_osc_destination_on_a_plane_reported_down_is_not_reported_again(osc_services) -> None:
    from openfollow.runtime.network_observer import NetworkPlaneObserver, Plane

    cfg = osc_services._app._config
    cfg.osc_destinations.destinations[0].source_iface = "eth1"
    osc_services._osc_egress.restage("", cfg.osc_destinations.destinations, resolve=lambda _iface: "192.0.2.5")
    _OscClient.refusing.add("192.0.2.40")
    _send_osc(osc_services, "desk")
    assert len(osc_services.network_alerts()) == 1

    plane = Plane(
        label="OSC output",
        key="osc_out:eth1",
        resolve=lambda: ("", "down", "eth1"),
        current=lambda: "192.0.2.5",
        apply=lambda _address: None,
        suspend=lambda: None,
    )
    osc_services._network_observer = NetworkPlaneObserver(planes=[plane], clock=lambda: 0.0)
    osc_services._network_observer.poll()
    assert osc_services.network_alerts() == ["OSC output: eth1 is down"]


def test_macos_refusing_osc_too_stays_one_row(osc_services) -> None:
    from openfollow.send_health import LOCAL_NETWORK_HUD_TEXT

    osc_services._app._server = _failing_sender("PSN", errno.EHOSTUNREACH, "236.10.10.10", platform="darwin")
    _OscClient.refusing.add("192.0.2.40")
    _OscClient.send_errno = errno.EHOSTUNREACH
    _send_osc(osc_services, "desk")
    assert osc_services.network_alerts() == [LOCAL_NETWORK_HUD_TEXT]


class _FqdnAdapter:
    """Records what the station asked its network backend to send by DHCP."""

    backend_name = "fake"

    def __init__(self, *, writable: bool = True, result=None) -> None:
        from openfollow.network.adapter import ApplyResult

        self.writable = writable
        self.sent: list[str] = []
        self.result = result or ApplyResult(ok=True, message="Applied.")

    def is_writable(self) -> bool:
        return self.writable

    def set_dhcp_fqdn(self, fqdn: str):
        self.sent.append(fqdn)
        return self.result


@pytest.fixture
def fqdn_services(monkeypatch):
    """Services with no reconnect delay, and /etc/hosts writes recorded instead of made."""
    services = _build_services_with_psutil_backend(monkeypatch)
    services._fqdn_reconnect_delay_s = 0.0
    monkeypatch.setattr(services_module.sys, "platform", "linux")
    hosts: list[tuple[object, str, str]] = []
    monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", lambda: "openfollow-noble-bear")
    monkeypatch.setattr(
        "openfollow.privilege.device_repair.sync_etc_hosts",
        lambda broker, hostname, fqdn="": hosts.append((broker, hostname, fqdn)),
    )
    return services, hosts


@pytest.mark.parametrize("raises", [False, True])
def test_the_reconnect_for_a_new_station_fqdn_is_read_back_at_once(fqdn_services, monkeypatch, raises) -> None:
    """Every interface reconnects, so a reading from before it no longer describes them."""
    from openfollow.network.adapter import ApplyResult

    services, _hosts = fqdn_services
    monkeypatch.setattr(services_module, "_NETWORK_READING_MAX_AGE_S", float("inf"))
    counting = _CountingAdapter()
    services._network_adapter = counting
    services._network_config_provider()

    def _set_dhcp_fqdn(fqdn, *, reconnect=True):
        if raises:
            raise RuntimeError("nmcli wedged")
        return ApplyResult(ok=True, message="Applied.")

    counting.set_dhcp_fqdn = _set_dhcp_fqdn
    if raises:
        with pytest.raises(RuntimeError):
            services._apply_station_fqdn("of-1.stage.example.com", services._fqdn_generation)
    else:
        services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert services._network_config_provider()["address"] == "192.0.2.2"


def test_a_new_station_fqdn_reaches_etc_hosts_and_dhcp(fqdn_services) -> None:
    services, hosts = fqdn_services
    adapter = services._network_adapter = _FqdnAdapter()
    services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert hosts == [(services.privilege_broker, "openfollow-noble-bear", "of-1.stage.example.com")]
    assert adapter.sent == ["of-1.stage.example.com"]


def test_a_read_only_backend_still_gets_the_hosts_line(fqdn_services) -> None:
    services, hosts = fqdn_services
    adapter = services._network_adapter = _FqdnAdapter(writable=False)
    services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert [h[2] for h in hosts] == ["of-1.stage.example.com"]
    assert adapter.sent == []


def test_no_backend_still_gets_the_hosts_line(fqdn_services) -> None:
    services, hosts = fqdn_services
    services._network_adapter = None
    services.apply_station_fqdn_change("").join(timeout=5)
    assert [h[2] for h in hosts] == [""]


def test_of_two_quick_changes_only_the_last_is_sent(fqdn_services) -> None:
    """Two saves inside the reconnect delay reconnect every interface once, with the newer name."""
    services, hosts = fqdn_services
    adapter = services._network_adapter = _FqdnAdapter()
    with services._network_op_lock:  # an apply in flight holds both workers back
        first = services.apply_station_fqdn_change("old.example.com")
        second = services.apply_station_fqdn_change("of-1.stage.example.com")
    first.join(timeout=5)
    second.join(timeout=5)
    assert adapter.sent == ["of-1.stage.example.com"]
    assert [h[2] for h in hosts] == ["of-1.stage.example.com"]


def test_an_older_change_never_reports_over_a_newer_one(fqdn_services) -> None:
    """The older change finishes first; the newer one, run to the end in the gap after the older
    lets go of the lock, must be the one the field and the Network screen report on."""
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    inside, finish = threading.Event(), threading.Event()

    class _Adapter(_FqdnAdapter):
        def set_dhcp_fqdn(self, fqdn: str):
            if fqdn == "old.example.com":
                inside.set()
                finish.wait(5)
                return ApplyResult(ok=True, message="Applied.")
            return ApplyResult(ok=False, message="No profile could be updated.")

    lock, exits = threading.Lock(), []

    class _GapAfterRelease:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_exc):
            lock.release()
            exits.append(1)
            pause = threading.Event()
            for _ in range(500):
                if len(exits) > 1 or (services._fqdn_last or ("",))[0] == "of-1.stage.example.com":
                    break
                pause.wait(0.01)

    services._network_adapter = _Adapter()
    services._network_op_lock = _GapAfterRelease()
    services._app._config.station_fqdn = "of-1.stage.example.com"
    older = services.apply_station_fqdn_change("old.example.com")
    assert inside.wait(5)
    newer = services.apply_station_fqdn_change("of-1.stage.example.com")
    finish.set()
    older.join(timeout=5)
    newer.join(timeout=5)
    assert services.station_fqdn_problems() == ("No profile could be updated.",)


def test_what_the_backend_could_not_do_is_logged(fqdn_services, caplog) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    services._network_adapter = _FqdnAdapter(
        result=ApplyResult(ok=True, message="Applied.", partial_failures=("eth1 could not be reconnected.",))
    )
    with caplog.at_level("WARNING", logger="openfollow.services"):
        services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert "Station FQDN: eth1 could not be reconnected." in caplog.text

    services._network_adapter = _FqdnAdapter(result=ApplyResult(ok=False, message="No profile could be updated."))
    with caplog.at_level("WARNING", logger="openfollow.services"):
        services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert "Station FQDN 'of-1.stage.example.com' not applied to DHCP: No profile could be updated." in caplog.text


@pytest.mark.parametrize(
    ("fqdn", "line"),
    [
        (
            "of-1.stage.example.com",
            "Station FQDN 'of-1.stage.example.com' applied to DHCP; every interface with a link reconnected",
        ),
        ("", "Station FQDN removal applied to DHCP; every interface with a link reconnected"),
    ],
    ids=["named", "removed"],
)
def test_a_clean_change_says_so_once(fqdn_services, caplog, fqdn: str, line: str) -> None:
    services, _ = fqdn_services
    services._network_adapter = _FqdnAdapter()
    with caplog.at_level("INFO", logger="openfollow.services"):
        services.apply_station_fqdn_change(fqdn).join(timeout=5)
    assert line in caplog.text


def test_a_change_with_an_interface_left_behind_never_claims_every_interface(fqdn_services, caplog) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    services._network_adapter = _FqdnAdapter(
        result=ApplyResult(ok=True, message="Applied.", partial_failures=("eth1 could not be reconnected.",))
    )
    with caplog.at_level("INFO", logger="openfollow.services"):
        services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert "every interface with a link reconnected" not in caplog.text


def test_off_linux_the_hosts_file_is_left_alone(fqdn_services, monkeypatch) -> None:
    """127.0.1.1 is not configured on a Mac's loopback; a line there maps the hostname to nothing."""
    services, hosts = fqdn_services
    monkeypatch.setattr(services_module.sys, "platform", "darwin")
    adapter = services._network_adapter = _FqdnAdapter()
    services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert hosts == []
    assert adapter.sent == ["of-1.stage.example.com"]


class _ReconcilingAdapter(_FqdnAdapter):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.reconnects: list[bool] = []

    def set_dhcp_fqdn(self, fqdn: str, *, reconnect: bool = True):
        self.reconnects.append(reconnect)
        return super().set_dhcp_fqdn(fqdn)


def test_startup_brings_the_dhcp_side_in_line_without_reconnecting(fqdn_services) -> None:
    services, hosts = fqdn_services
    adapter = services._network_adapter = _ReconcilingAdapter()
    services.reconcile_station_fqdn("of-1.stage.example.com").join(timeout=5)
    assert (adapter.sent, adapter.reconnects) == (["of-1.stage.example.com"], [False])
    assert hosts == []


def test_a_save_during_startup_is_not_undone_by_the_startup_reconcile(fqdn_services) -> None:
    """The web server is up before the reconcile runs; whichever worker gets the lock first,
    the name saved since startup is the one the profiles end up with."""
    services, _ = fqdn_services
    adapter = services._network_adapter = _ReconcilingAdapter()
    with services._network_op_lock:  # an apply in flight holds both workers back
        startup = services.reconcile_station_fqdn("old.example.com")
        saved = services.apply_station_fqdn_change("of-1.stage.example.com")
    startup.join(timeout=5)
    saved.join(timeout=5)
    assert (adapter.sent, adapter.reconnects) == (["of-1.stage.example.com"], [True])


def test_startup_leaves_a_read_only_backend_alone(fqdn_services) -> None:
    services, _ = fqdn_services
    adapter = services._network_adapter = _ReconcilingAdapter(writable=False)
    services.reconcile_station_fqdn("of-1.stage.example.com").join(timeout=5)
    assert adapter.sent == []


def test_what_dhcp_could_not_do_is_reported_for_the_configured_name_only(fqdn_services) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    assert services.station_fqdn_problems() == ()
    services._network_adapter = _FqdnAdapter(
        result=ApplyResult(
            ok=False, message="No profile could be updated.", partial_failures=("Profile 'X' was not updated.",)
        )
    )
    services._app._config.station_fqdn = "of-1.stage.example.com"
    services.apply_station_fqdn_change("of-1.stage.example.com").join(timeout=5)
    assert services.station_fqdn_problems() == ("No profile could be updated.", "Profile 'X' was not updated.")
    services._app._config.station_fqdn = "other.example.com"
    assert services.station_fqdn_problems() == ()


def test_a_web_change_holds_the_lock_the_operator_screen_takes(monkeypatch) -> None:
    """The Operator Screen changes the network inside ``network_change``, so it and a
    web apply exclude each other only if both hold the same lock."""
    from openfollow.network.adapter import ApplyResult, Ipv4Config, Ipv4Method

    services = _build_services_with_psutil_backend(monkeypatch)
    held: list[bool] = []

    class _Adapter:
        def is_writable(self) -> bool:
            return True

        def apply_ipv4(self, iface, config):
            held.append(services._network_op_lock.locked())
            return ApplyResult(ok=True)

    services._network_adapter = _Adapter()
    services._handle_network_apply("eth0", Ipv4Config(method=Ipv4Method.DHCP))
    with services.network_change():
        held.append(services._network_op_lock.locked())
    assert held == [True, True]
    assert not services._network_op_lock.locked()


def test_a_change_from_the_operator_screen_is_read_back_at_once(counted) -> None:
    services, _adapter = counted
    services._network_config_provider()
    with services.network_change():
        pass
    assert services._network_config_provider()["address"] == "192.0.2.2"


@pytest.mark.parametrize(
    ("result", "level", "line"),
    [
        (("ok", "Applied."), "INFO", "brought in line with DHCP; it goes out at each interface's next connect"),
        (
            ("fail", "No profile could be updated."),
            "WARNING",
            "not brought in line with DHCP: No profile could be updated.",
        ),
    ],
    ids=["written", "refused"],
)
def test_the_startup_reconcile_says_what_it_changed(fqdn_services, caplog, result, level: str, line: str) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    services._network_adapter = _ReconcilingAdapter(result=ApplyResult(ok=result[0] == "ok", message=result[1]))
    with caplog.at_level("INFO", logger="openfollow.services"):
        services.reconcile_station_fqdn("of-1.stage.example.com").join(timeout=5)
    assert [(r.levelname, line in r.getMessage()) for r in caplog.records if "Station FQDN" in r.getMessage()] == [
        (level, True)
    ]


def test_a_startup_with_nothing_to_change_logs_nothing(fqdn_services, caplog) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    services._network_adapter = _ReconcilingAdapter(result=ApplyResult(ok=True, message="Unchanged."))
    with caplog.at_level("INFO", logger="openfollow.services"):
        services.reconcile_station_fqdn("of-1.stage.example.com").join(timeout=5)
    assert not [r for r in caplog.records if "Station FQDN" in r.getMessage()]


def test_a_profile_the_startup_reconcile_could_not_write_is_named(fqdn_services, caplog) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    services._network_adapter = _ReconcilingAdapter(
        result=ApplyResult(ok=True, message="Applied.", partial_failures=("Profile 'X' was not updated.",))
    )
    with caplog.at_level("WARNING", logger="openfollow.services"):
        services.reconcile_station_fqdn("of-1.stage.example.com").join(timeout=5)
    assert "Station FQDN: Profile 'X' was not updated." in caplog.text


def test_a_removal_brought_in_line_at_startup_is_named_as_one(fqdn_services, caplog) -> None:
    from openfollow.network.adapter import ApplyResult

    services, _ = fqdn_services
    services._network_adapter = _ReconcilingAdapter(result=ApplyResult(ok=True, message="Applied."))
    with caplog.at_level("INFO", logger="openfollow.services"):
        services.reconcile_station_fqdn("").join(timeout=5)
    assert "Station FQDN removal brought in line with DHCP" in caplog.text


def test_each_saved_interface_is_listed_as_the_card_shows_it(monkeypatch) -> None:
    from openfollow.network.adapter import (
        Ipv4Config,
        Ipv4Method,
        NetworkReading,
        SavedInterface,
    )

    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    fake.read_network = lambda: NetworkReading(
        saved=(
            SavedInterface(
                "enx001122334455", Ipv4Config(Ipv4Method.STATIC, "192.0.2.5", 24, "192.0.2.1", ("192.0.2.53",))
            ),
            SavedInterface("enx001122334455.2", Ipv4Config(Ipv4Method.DHCP), "enx001122334455", 2),
        )
    )
    services._network_adapter = fake
    assert services._network_saved_provider() == [
        {
            "name": "enx001122334455",
            "kind": None,
            "address": "192.0.2.5",
            "prefix": 24,
            "subnet_mask": "255.255.255.0",
            "method": "static",
            "router": "192.0.2.1",
            "dns": ["192.0.2.53"],
            "lease_display": None,
            "vlan_parent": "",
            "vlan_id": None,
        },
        {
            "name": "enx001122334455.2",
            "kind": "vlan",
            "address": "",
            "prefix": None,
            "subnet_mask": "",
            "method": "dhcp",
            "router": "",
            "dns": [],
            "lease_display": None,
            "vlan_parent": "enx001122334455",
            "vlan_id": 2,
        },
    ]


def test_no_adapter_lists_no_saved_interfaces(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    assert services._network_saved_provider() == []


def test_forget_calls_the_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    fake = _FakeWritableAdapter([_iface()], None)
    services._network_adapter = fake
    assert services._handle_network_forget("enx001122334455").ok is True
    assert fake.forgotten == ["enx001122334455"]


def test_forget_refused_on_a_read_only_host(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    result = services._handle_network_forget("enx001122334455")
    assert result.ok is False and "Read-only" in result.message


def test_forget_refused_without_adapter(monkeypatch) -> None:
    services = _build_services_with_psutil_backend(monkeypatch)
    services._network_adapter = None
    result = services._handle_network_forget("enx001122334455")
    assert result.ok is False and "No network adapter" in result.message


@pytest.mark.parametrize("supported", [False, True], ids=["unsupported", "supported"])
def test_startup_logs_an_unsupported_platform_once(monkeypatch, caplog, supported: bool) -> None:
    from openfollow import platform_support

    monkeypatch.setattr(platform_support, "current", lambda: platform_support.PlatformSupport(supported, "Windows"))
    monkeypatch.setattr(services_module.AppRuntimeServices, "_is_raspberry_pi", staticmethod(lambda: False))
    with caplog.at_level(logging.WARNING, logger=services_module.__name__):
        services_module.AppRuntimeServices(_DummyApp())
    warned = [r.getMessage() for r in caplog.records if "Unsupported platform" in r.getMessage()]
    assert warned == ([] if supported else [f"Unsupported platform: Windows. {platform_support.STEP}"])


# ---------------------------------------------------------------------------
# The web UI follows the interface it was started on
# ---------------------------------------------------------------------------


class _PinnedWebServer:
    def __init__(self, bind_host: str) -> None:
        self.bind_host = bind_host
        self.moves: list[tuple[str, float]] = []

    def rebind(self, host: str, *, wait_s: float = 0.0) -> None:
        self.bind_host = host
        self.moves.append((host, wait_s))


def _pinned_web(monkeypatch, addresses: dict[str, str], *, web_bind: str = "") -> tuple:
    services = _build_services_with_psutil_backend(monkeypatch)
    _fake_ifaces(monkeypatch, addresses)
    services._app._config.web_bind_iface = "eth0"
    services._app._config.web_bind = web_bind
    services._app._web_server = server = _PinnedWebServer(services._resolve_web_bind())
    return services, server


def test_the_web_ui_follows_a_new_address_of_its_interface(monkeypatch) -> None:
    services, server = _pinned_web(monkeypatch, {"eth0": "192.0.2.5"})
    services._follow_web_bind()
    assert server.moves == []
    _fake_ifaces(monkeypatch, {"eth0": "192.0.2.77"})
    services._follow_web_bind()
    assert server.moves == [("192.0.2.77", 0.0)]
    assert services._web_bind_advisory()["resolved_ip"] == "192.0.2.77"


def test_the_web_ui_opens_to_every_interface_once_its_own_stays_away_and_goes_back(monkeypatch) -> None:
    from openfollow.runtime.network_observer import DOWN_POLLS_BEFORE_SUSPEND

    services, server = _pinned_web(monkeypatch, {"eth0": "192.0.2.5", "eth1": "198.51.100.5"})
    _fake_ifaces(monkeypatch, {"eth1": "198.51.100.5"})
    for _ in range(DOWN_POLLS_BEFORE_SUSPEND - 1):
        services._follow_web_bind()
    assert server.moves == []
    services._follow_web_bind()
    assert server.moves == [("0.0.0.0", 0.0)]
    assert services._web_bind_advisory()["status"] == "down"
    _fake_ifaces(monkeypatch, {"eth0": "192.0.2.5"})
    services._follow_web_bind()
    assert server.bind_host == "192.0.2.5"
    assert services._web_bind_advisory()["banner"] == ""


@pytest.mark.parametrize("case", ["another pin saved", "an address configured", "no server"])
def test_the_web_ui_stays_where_it_is_with(monkeypatch, case: str) -> None:
    services, server = _pinned_web(
        monkeypatch,
        {"eth0": "192.0.2.5", "eth1": "198.51.100.5"},
        web_bind="192.0.2.5" if case == "an address configured" else "",
    )
    if case == "another pin saved":
        services._app._config.web_bind_iface = "eth1"
    else:
        _fake_ifaces(monkeypatch, {"eth0": "192.0.2.77"})
    if case == "no server":
        services._app._web_server = None
    services._follow_web_bind()
    assert server.moves == []


def test_a_cleared_pin_never_takes_the_web_ui_back_to_its_interface(monkeypatch) -> None:
    """The switch to Simple clears the pin without a restart while the web UI answers everywhere."""
    services, server = _pinned_web(monkeypatch, {"eth1": "198.51.100.5"})
    assert server.bind_host == "0.0.0.0"
    services._app._config.web_bind_iface = ""
    _fake_ifaces(monkeypatch, {"eth0": "192.0.2.5", "eth1": "198.51.100.5"})
    services._follow_web_bind()
    assert server.moves == []
    assert services._web_bind_advisory()["banner"] == ""


def test_an_apply_waits_for_a_move_the_poll_began(monkeypatch) -> None:
    services, server = _pinned_web(monkeypatch, {"eth0": "192.0.2.5"})
    _fake_ifaces(monkeypatch, {"eth0": "192.0.2.77"})
    services._follow_web_bind()
    services._follow_web_bind(wait_s=3.0)
    assert server.moves == [("192.0.2.77", 0.0), ("192.0.2.77", 3.0)]


@pytest.mark.parametrize("pending", [False, True])
def test_an_applied_address_is_served_before_the_answer_goes_out(monkeypatch, pending: bool) -> None:
    from openfollow.network.adapter import ApplyResult, Ipv4Config, Ipv4Method

    services, server = _pinned_web(monkeypatch, {"eth0": "192.0.2.5"})
    adapter = _FakeWritableAdapter([_iface()], None)

    def _apply(_iface_name: str, _config: Ipv4Config) -> ApplyResult:
        _fake_ifaces(monkeypatch, {"eth0": "192.0.2.77"})
        return ApplyResult(ok=True, message="", pending=pending)

    adapter.apply_ipv4 = _apply
    services._network_adapter = adapter
    services._handle_network_apply("eth0", Ipv4Config(method=Ipv4Method.DHCP))
    assert [host for host, wait_s in server.moves if wait_s > 0] == ([] if pending else ["192.0.2.77"])
