# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for ``openfollow.runtime.app_modes_network``: the on-screen Pi
network settings screen – interface and method pickers, IPv4 field
editing, and the apply/renew worker lifecycle (generation-guarded drain)."""

from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

import openfollow.runtime.app_modes_network as anm
from openfollow.configuration import AppConfig, load_config, save_config
from openfollow.network.adapter import (
    ApplyResult,
    Ipv4Config,
    Ipv4Method,
    LeaseInfo,
    NetworkAdapter,
    NetworkInterface,
    NetworkState,
    SavedInterface,
)
from openfollow.runtime import ipv4_digit_grid

pytestmark = pytest.mark.unit


class _FakeAdapter(NetworkAdapter):
    backend_name = "fake"

    def __init__(self, writable: bool = True) -> None:
        self._writable = writable
        self._interfaces = [
            NetworkInterface(name="eth0", mac="aa:bb", kind="ethernet", is_up=True),
            NetworkInterface(name="wlan0", mac="cc:dd", kind="wifi", is_up=False),
        ]
        # How the address was come by; the screen shows this as a pill.
        self.method = Ipv4Method.DHCP
        self.apply_calls: list[tuple[str, Ipv4Config]] = []
        self.renew_calls: list[str] = []
        self.apply_result = ApplyResult(ok=True, message="Applied.")
        self.renew_result = ApplyResult(ok=True, message="Renewed.")

    def is_writable(self) -> bool:
        return self._writable

    def list_interfaces(self):
        return list(self._interfaces)

    def get_state(self, iface: str):
        return NetworkState(
            interface=self._interfaces[0] if iface == "eth0" else self._interfaces[1],
            ipv4=Ipv4Config(
                method=self.method,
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
                lease_seconds_remaining=3600,
            ),
        )

    def apply_ipv4(self, iface: str, config: Ipv4Config):
        self.apply_calls.append((iface, config))
        return self.apply_result

    def renew_lease(self, iface: str):
        self.renew_calls.append(iface)
        return self.renew_result


class _FakeWebServer:
    """Stand-in for the running ``ConfigWebServer``.

    The screen reads the **live** bind off this, never the config pin, so
    tests set the two apart deliberately - that gap is the fail-open case.
    """

    def __init__(self, bind_host: str = "0.0.0.0", display_port: int = 80, banner: str = "") -> None:
        self.bind_host = bind_host
        self.display_port = display_port
        self._banner = banner

    def get_web_bind_advisory(self) -> dict[str, str]:
        return {"status": "down" if self._banner else "", "banner": self._banner, "resolved_ip": ""}


def _make_app(adapter: _FakeAdapter | None = None) -> SimpleNamespace:
    if adapter is None:
        adapter = _FakeAdapter()
    apply_calls: list[str] = []
    fqdn_changes: list[str] = []
    services = SimpleNamespace(
        network_adapter=adapter,
        apply_psn_source_ip_change=lambda ip: apply_calls.append(ip),
        apply_station_fqdn_change=fqdn_changes.append,
        fqdn_changes=fqdn_changes,
    )
    # The screen reads ``psn_source_iface`` only to prove it never writes it;
    # ``web_bind_iface`` is the one config field it does own.
    config = SimpleNamespace(psn_source_iface="", web_bind_iface="", web_port=80)
    app = SimpleNamespace(
        _runtime_services=services,
        _input_manager=None,
        _config=config,
        _config_path="config.toml",
        _config_mtime=0.0,
        _pi_network_active=False,
        _pi_network_index=0,
        _pi_network_interfaces=[],
        _pi_network_active_iface="",
        _pi_network_open_iface="",
        _pi_network_state_cache=None,
        _pi_network_pending_config=None,
        _pi_network_static_edit=False,
        _pi_network_field_edit_active=False,
        _pi_network_field_name="",
        _pi_network_field_value="",
        _pi_network_banner="",
        _pi_network_busy=False,
        _pi_network_worker=None,
        _pi_network_worker_generation=0,
        _pi_network_worker_lock=threading.Lock(),
        _pi_network_pending_result=None,
    )

    def _enter_settings_menu(*, banner: str = "") -> None:  # noqa: ARG001
        app._enter_settings_called = True

    def _get_config_mtime() -> float:
        return 0.0

    app._enter_settings_menu = _enter_settings_menu
    app._get_config_mtime = _get_config_mtime
    app._web_server = _FakeWebServer()
    app._restart_requests = 0
    app._updating = False

    def _restart_unless_updating() -> bool:
        if app._updating:
            return False
        app._restart_requests += 1
        return True

    app._web_commands = SimpleNamespace(
        request_restart=lambda: setattr(app, "_restart_requests", app._restart_requests + 1),
        request_restart_unless_updating=_restart_unless_updating,
    )
    app._advisory_refreshes = 0

    def _refresh_psn_source_advisory() -> str:
        app._advisory_refreshes += 1
        return ""

    app._refresh_psn_source_advisory = _refresh_psn_source_advisory
    app._enter_settings_called = False
    app._apply_calls = apply_calls
    return app


def _row_index(app: SimpleNamespace, key: str) -> int | None:
    rows = anm.build_pi_network_rows(app)
    return next((i for i, r in enumerate(rows) if r.get("key") == key), None)


def _open_iface(app: SimpleNamespace, name: str = "") -> None:
    """Drill into an interface's own screen, where its actions live."""
    anm._open_pi_network_iface(app, name or app._pi_network_active_iface)


def _confirm_key(app: SimpleNamespace, key: str) -> None:
    """Put the cursor on the row carrying ``key`` and confirm it.

    Going through the rendered rows (rather than calling the action helper
    directly) is what keeps these tests honest about the row actually being
    reachable, which is the thing a reframe can silently break.

    Per-interface actions sit one level in, so a key absent from the list
    screen is looked for inside the interface that screen would open - and
    still fails loudly if it is nowhere, rather than quietly drilling until
    something matches.
    """
    index = _row_index(app, key)
    if index is None:
        if key.startswith(anm._IFACE_ROW_PREFIX):
            anm._close_pi_network_iface(app)
        elif not getattr(app, "_pi_network_open_iface", ""):
            _open_iface(app)
        index = _row_index(app, key)
    assert index is not None, f"no reachable row carries the key {key!r}"
    app._pi_network_index = index
    anm._pi_network_confirm(app)


class TestPiNetworkScreen:
    def test_enter_populates_state(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        assert app._pi_network_active is True
        assert app._pi_network_active_iface == "eth0"
        assert app._pi_network_state_cache is not None
        assert app._pi_network_pending_config.address == "192.168.1.50"

    def test_build_rows_emits_headers_and_actions(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        kinds = [r.get("kind") for r in rows]
        keys = [r.get("key") for r in rows if r.get("key")]
        assert "header" in kinds
        assert "iface:eth0" in keys
        assert "back" not in keys
        # The per-interface actions live on that interface's own screen.
        _open_iface(app, "eth0")
        assert "dhcp" in [r.get("key") for r in anm.build_pi_network_rows(app) if r.get("key")]

    def test_back_returns_to_settings(self) -> None:
        """Leaving the Network screen goes straight to Settings; the wrapper
        submenu was removed. There is no Back row - every on-screen menu leaves
        by the cancel button."""
        app = _make_app()
        anm.enter_pi_network(app)
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_active is False
        assert app._enter_settings_called is True

    def test_static_action_reveals_the_editable_fields(self) -> None:
        """The fields appear only after the operator asks for a static
        address, so the screen opens on the URL list it exists to show."""
        app = _make_app()
        anm.enter_pi_network(app)
        assert [r for r in anm.build_pi_network_rows(app) if r.get("key") == "address"] == []

        _confirm_key(app, "static")
        rows = anm.build_pi_network_rows(app)
        assert next(r for r in rows if r.get("key") == "address")["kind"] == "text"
        assert next(r for r in rows if r.get("key") == "prefix")["kind"] == "text"
        assert next(r for r in rows if r.get("key") == "router")["kind"] == "text"

    def test_readonly_adapter_omits_apply_and_renew(self) -> None:
        adapter = _FakeAdapter(writable=False)
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        keys = [r.get("key") for r in rows]
        assert "apply" not in keys
        assert "renew" not in keys
        assert "back" not in keys

    def test_cursor_skips_header_rows(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm._pi_network_move(app, +1)
        rows = anm.build_pi_network_rows(app)
        assert rows[app._pi_network_index].get("kind") in {"choice", "text", "action"}

    def test_move_snaps_to_selectable_when_index_lands_on_header(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_index = 0
        anm._pi_network_move(app, +1)
        rows = anm.build_pi_network_rows(app)
        assert rows[app._pi_network_index].get("kind") in {"choice", "text", "action"}

    def test_enter_lands_on_first_selectable_not_header(self) -> None:
        """``enter_pi_network`` must set the index to the first selectable row, not the header."""
        app = _make_app()
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        assert rows[app._pi_network_index].get("kind") in {"choice", "text", "action"}

    def test_loopback_filtered_from_interface_list(self) -> None:
        """Loopback must be filtered from the interface list so it doesn't become the default selection."""
        adapter = _FakeAdapter()
        adapter._interfaces = [
            NetworkInterface(name="lo", mac=None, kind=None, is_up=True),
            NetworkInterface(name="eth0", mac="aa:bb", kind="ethernet", is_up=True),
        ]
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        names = [i.name for i in app._pi_network_interfaces]
        assert "lo" not in names
        assert app._pi_network_active_iface == "eth0"

    def test_loopback_filtered_by_kind_even_when_named_differently(self) -> None:
        """nm_adapter populates ``kind='loopback'`` on the dummy 'lo:0'
        alias – name-only matching would miss it."""
        adapter = _FakeAdapter()
        adapter._interfaces = [
            NetworkInterface(name="loop1", mac=None, kind="loopback", is_up=True),
            NetworkInterface(name="eth0", mac="aa:bb", kind="ethernet", is_up=True),
        ]
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        names = [i.name for i in app._pi_network_interfaces]
        assert "loop1" not in names


class TestFieldEdit:
    def test_enter_field_seeds_value_from_pending(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        assert app._pi_network_field_value == "192.168.1.50"

    def test_only_digits_and_dots_accepted(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = ""
        for k in "1.2.A.3":
            anm.handle_pi_network_field_edit_key(app, k)
        # A is rejected
        assert app._pi_network_field_value == "1.2..3"

    def test_invalid_address_keeps_editor_open_with_banner(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = "1.2.3"  # invalid IPv4
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_field_edit_active is True
        assert "Invalid IPv4" in app._pi_network_banner

    def test_valid_address_commits_to_pending(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = "10.0.0.5"
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_field_edit_active is False
        assert app._pi_network_pending_config.address == "10.0.0.5"

    def test_prefix_accepts_mask(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "prefix")
        app._pi_network_field_value = "255.255.255.0"
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.prefix == 24


class TestApplyAndRenew:
    def test_apply_uses_worker_and_calls_adapter(self) -> None:
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="192.168.1.50",
            prefix=24,
            router="192.168.1.1",
        )
        rows = anm.build_pi_network_rows(app)
        idx = next(i for i, r in enumerate(rows) if r.get("key") == "apply")
        app._pi_network_index = idx
        anm.handle_pi_network_key(app, "Enter")
        # Worker is a daemon thread; wait briefly for completion, then drain
        # the stashed result on the (test's) main thread.
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert adapter.apply_calls
        assert app._pi_network_busy is False
        assert app._pi_network_banner == "eth0 is now static at 192.168.1.50/24, router 192.168.1.1."
        assert app._pi_network_banner_level == "success"

    def test_start_worker_refuses_while_previous_worker_alive(self) -> None:
        # #552: an orphaned, still-running worker (exit/re-enter cleared busy)
        # must block a second concurrent privileged apply/renew on the same NIC.
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_worker = SimpleNamespace(is_alive=lambda: True)
        ran: list[str] = []
        anm._start_worker(app, lambda: ran.append("ran") or ApplyResult(ok=True, message=""), "Apply", done="")
        assert ran == []  # fn never ran – no second worker launched
        assert app._pi_network_busy is False
        assert app._pi_network_banner  # operator gets feedback, not a silent no-op

    def test_start_worker_launches_after_previous_worker_finished(self) -> None:
        # A finished (dead) previous worker must not block a new launch.
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_worker = SimpleNamespace(is_alive=lambda: False)
        ran: list[str] = []
        anm._start_worker(app, lambda: ran.append("ran") or ApplyResult(ok=True, message=""), "Apply", done="")
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        assert ran == ["ran"]

    def test_apply_rejects_invalid_static(self) -> None:
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address=None,
            prefix=None,
            router=None,
        )
        anm._apply_pi_network(app)
        assert adapter.apply_calls == []
        assert app._pi_network_banner  # banner set with first error

    def test_renew_calls_adapter(self) -> None:
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        anm._renew_pi_network(app)
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert adapter.renew_calls == ["eth0"]
        assert app._pi_network_banner == "eth0 renewed its DHCP lease."

    def test_set_dhcp_says_which_interface_now_uses_it(self) -> None:
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        anm._set_pi_network_dhcp(app)
        app._pi_network_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert app._pi_network_banner == "eth0 now uses DHCP."

    def test_a_failed_apply_still_says_it_failed(self) -> None:
        adapter = _FakeAdapter()
        adapter.apply_result = ApplyResult(ok=False, message="nmcli refused")
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        anm._set_pi_network_dhcp(app)
        app._pi_network_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert app._pi_network_banner == "Apply failed: nmcli refused"

    def test_readonly_adapter_blocks_apply_and_renew(self) -> None:
        adapter = _FakeAdapter(writable=False)
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        anm._apply_pi_network(app)
        anm._renew_pi_network(app)
        assert adapter.apply_calls == []
        assert adapter.renew_calls == []
        assert "Read-only" in app._pi_network_banner


class TestGamepadFieldEditCancel:
    """Gamepad Cancel must exit field editor; gamepad-only operator
    can't get stranded inside text input."""

    def _fake_input(self, **pressed: bool):
        """Build the real input dataclass, not a stand-in.

        A hand-rolled namespace silently stops matching the moment a button is
        added, and the poll then fails on an attribute the production code is
        entitled to read.
        """
        from openfollow.input.gamepad import SettingsMenuInput

        return SettingsMenuInput(**{f"{name}_pressed": value for name, value in pressed.items()})

    def test_cancel_exits_editor(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "router")
        # Wire a fake gamepad poll to return a Cancel-pressed event.
        from types import SimpleNamespace as NS

        gp = NS(read_settings_menu_input=lambda: self._fake_input(cancel=True))
        app._input_manager = NS(gamepad_handler=gp)
        anm.process_pi_network_field_edit_input(app)
        assert app._pi_network_field_edit_active is False

    def test_confirm_commits(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "router")
        app._pi_network_field_value = "9.9.9.9"
        from types import SimpleNamespace as NS

        gp = NS(read_settings_menu_input=lambda: self._fake_input(confirm=True))
        app._input_manager = NS(gamepad_handler=gp)
        anm.process_pi_network_field_edit_input(app)
        assert app._pi_network_field_edit_active is False
        assert app._pi_network_pending_config.router == "9.9.9.9"


class TestDpadEntryThroughTheGamepadPoll:
    """Driven through the poll rather than the helpers it calls.

    The poll is the only thing a gamepad actually reaches; testing the cursor
    and digit helpers directly leaves the wiring between the two untested, which
    is where a missing button or a swapped direction would live.
    """

    def _editing(self, value: str = "192.168.1.5"):
        from types import SimpleNamespace as NS

        from openfollow.input.gamepad import SettingsMenuInput

        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = value

        def press(**pressed: bool) -> None:
            inp = SettingsMenuInput(**{f"{k}_pressed": v for k, v in pressed.items()})
            app._input_manager = NS(gamepad_handler=NS(read_settings_menu_input=lambda: inp))
            anm.process_pi_network_field_edit_input(app)

        return app, press

    def test_up_raises_the_digit_under_the_cursor(self) -> None:
        """Seeded low so the hundreds digit has room in both directions.

        From ``192`` the only valid hundreds values are 0 and 1, so up and
        down land on the same digit and the test could not tell them apart.
        """
        app, press = self._editing("10.0.0.5")
        press(up=True)
        assert app._pi_network_field_value == "110.000.000.005"

    def test_down_lowers_it(self) -> None:
        """Down from 0 lands on the highest hundreds an octet can hold, not 9."""
        app, press = self._editing("10.0.0.5")
        press(down=True)
        assert app._pi_network_field_value == "210.000.000.005"

    def test_right_then_up_moves_to_the_next_digit(self) -> None:
        app, press = self._editing()
        press(right=True)
        press(up=True)
        assert app._pi_network_field_value == "102.168.001.005"

    def test_left_walks_back(self) -> None:
        app, press = self._editing()
        press(right=True)
        press(right=True)
        press(left=True)
        press(up=True)
        assert app._pi_network_field_value == "102.168.001.005"

    def test_the_cursor_stops_at_the_first_digit(self) -> None:
        """Wrapping to the far end would read as the value jumping."""
        app, press = self._editing("10.0.0.5")
        press(left=True)
        press(up=True)
        assert app._pi_network_field_value == "110.000.000.005"


class TestGamepadEntryOnTheSubnetField:
    """The Subnet field accepts a bare prefix length as well as a mask.

    A bare ``24`` has no digit grid: read as one it means ``24.0.0.0``, which
    is not a contiguous mask, so a single d-pad press would rewrite the
    operator's value into one the parser then rejects - with no way back to
    ``24`` but retyping it.
    """

    def _editing_prefix(self, value: str):
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "prefix")
        app._pi_network_field_value = value
        return app

    def test_a_bare_prefix_becomes_the_mask_it_means(self) -> None:
        app = self._editing_prefix("24")
        anm._bump_field_digit(app, 0)
        assert app._pi_network_field_value == "255.255.255.000"

    def test_and_still_commits_as_the_same_subnet(self) -> None:
        from openfollow.network.validate import parse_prefix

        app = self._editing_prefix("24")
        anm._bump_field_digit(app, 0)
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.prefix == 24
        assert parse_prefix(app._pi_network_field_value or "255.255.255.0") is not None

    def test_moving_the_cursor_expands_it_too(self) -> None:
        """The cursor is meaningless against a value the grid cannot address.

        Asserted through ``strip_padding`` because a move now also pads: the
        padding is what gives the cursor a character to sit under, and commit
        takes it back off.
        """
        app = self._editing_prefix("24")
        anm._move_field_digit_cursor(app, 1)
        assert ipv4_digit_grid.strip_padding(app._pi_network_field_value) == "255.255.255.0"

    def test_a_mask_is_left_alone(self) -> None:
        """Padded for the cursor, but the same mask - not rewritten into
        another one."""
        app = self._editing_prefix("255.255.255.0")
        anm._move_field_digit_cursor(app, 1)
        assert ipv4_digit_grid.strip_padding(app._pi_network_field_value) == "255.255.255.0"

    def test_an_unparseable_prefix_is_not_invented_into_one(self) -> None:
        app = self._editing_prefix("99")
        anm._bump_field_digit(app, 0)
        assert app._pi_network_field_value != "255.255.255.000"

    def test_an_address_field_is_not_treated_as_a_prefix(self) -> None:
        """Only Subnet accepts the bare form; ``24`` in Address is a partial
        address, not a /24."""
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = "24"
        anm._bump_field_digit(app, 0)
        assert app._pi_network_field_value == "024.000.000.000"


class TestTheScreenDoesNotAssignInterfaces:
    """No on-screen path writes ``psn_source_iface``.

    Picking an interface here used to rebind the whole PSN plane and persist the
    choice, so configuring a NIC's *address* silently repointed where stage data
    left the station. Assignment is a web-UI decision; this screen only says
    what address an interface has, and how to reach the web UI.

    Asserted across every action the screen offers rather than against the one
    function that used to do it, because the guarantee is about the screen, not
    about a since-deleted helper.
    """

    def _actions(self, app):
        """Every selectable row the screen offers, confirmed in turn.

        Driven off the rendered rows so a row added later is covered without
        anyone remembering to extend this list.
        """
        seen: set[str] = set()
        while True:
            keys = [
                str(r["key"])
                for r in anm.build_pi_network_rows(app)
                if r.get("kind") in {"choice", "text", "action"} and str(r.get("key", "")) not in seen | {"back"}
            ]
            if not keys:
                return
            key = keys[0]
            seen.add(key)
            _confirm_key(app, key)
            if app._pi_network_field_edit_active:
                app._pi_network_field_value = "192.168.1.77"
                anm.confirm_pi_network_field_edit(app)

    def test_no_action_repoints_the_psn_plane(self) -> None:
        app = _make_app()
        app._config.psn_source_iface = "wlan0"
        anm.enter_pi_network(app)

        self._actions(app)

        assert app._config.psn_source_iface == "wlan0", "the network screen reassigned the PSN interface"
        assert app._apply_calls == [], "the network screen rebound the PSN sockets"

    def test_picking_an_interface_still_changes_what_the_screen_shows(self) -> None:
        """Selecting an interface row keeps its real job - naming the one the
        Fix-reachability actions act on - without the side effect."""
        app = _make_app()
        anm.enter_pi_network(app)
        second = app._pi_network_interfaces[1].name
        _confirm_key(app, f"iface:{second}")

        assert app._pi_network_active_iface == second
        assert app._config.psn_source_iface == ""


class TestRefreshPiNetworkEdgeCases:
    def test_no_adapter_clears_state(self) -> None:
        app = _make_app(adapter=_FakeAdapter())
        app._runtime_services = SimpleNamespace(network_adapter=None)
        anm._refresh_pi_network(app)
        assert app._pi_network_state_cache is None
        assert app._pi_network_pending_config is None

    def test_no_interfaces_clears_state(self) -> None:
        adapter = _FakeAdapter()
        adapter._interfaces = []
        app = _make_app(adapter)
        anm._refresh_pi_network(app)
        assert app._pi_network_state_cache is None
        assert app._pi_network_pending_config is None

    def test_active_iface_not_in_list_resets_to_first(self) -> None:
        app = _make_app()
        app._pi_network_active_iface = "ghost0"
        anm._refresh_pi_network(app)
        assert app._pi_network_active_iface == "eth0"

    def test_get_state_none_defaults_to_dhcp(self) -> None:
        adapter = _FakeAdapter()

        def stub_get_state(_iface):
            return None

        adapter.get_state = stub_get_state
        app = _make_app(adapter)
        anm._refresh_pi_network(app)
        assert app._pi_network_pending_config is not None
        from openfollow.network.adapter import Ipv4Method

        assert app._pi_network_pending_config.method == Ipv4Method.DHCP

    def test_every_interface_comes_from_one_reading(self) -> None:
        """The backend's whole reading, never one read per interface."""
        adapter = _FakeAdapter()
        adapter.method = Ipv4Method.STATIC
        reading = adapter.read_network()
        readings: list[int] = []

        def _read_network():
            readings.append(1)
            return reading

        def _per_interface(*_args):
            raise AssertionError("read per interface")

        adapter.read_network = _read_network
        adapter.list_interfaces = adapter.get_state = _per_interface
        app = _make_app(adapter)
        anm._refresh_pi_network(app)
        assert readings == [1]
        assert [i.name for i in app._pi_network_interfaces] == ["eth0", "wlan0"]
        assert app._pi_network_methods == {"eth0": "Static", "wlan0": "Static"}
        assert app._pi_network_state_cache is reading.states["eth0"]


class TestPiNetworkMove:
    def test_move_with_empty_rows_is_no_op(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_state_cache = None
        app._pi_network_pending_config = None
        # build_pi_network_rows still emits headers/back, so total >0 in
        # practice – emulate empty by monkey-patching the builder.
        original = anm.build_pi_network_rows
        anm.build_pi_network_rows = lambda _app: []
        try:
            anm._pi_network_move(app, +1)
        finally:
            anm.build_pi_network_rows = original

    def test_move_up_wraps(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        # Find the first selectable row, then move up once – should wrap.
        rows = anm.build_pi_network_rows(app)
        first_selectable = next(i for i, r in enumerate(rows) if r.get("kind") in {"choice", "text", "action"})
        app._pi_network_index = first_selectable
        anm._pi_network_move(app, -1)
        # After wrap, index points to the LAST selectable row.
        last_selectable = max(i for i, r in enumerate(rows) if r.get("kind") in {"choice", "text", "action"})
        assert app._pi_network_index == last_selectable

    def test_confirm_on_header_row_is_no_op(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        header_idx = next(i for i, r in enumerate(rows) if r.get("kind") == "header")
        app._pi_network_index = header_idx
        # Should silently return – no state change.
        anm._pi_network_confirm(app)
        assert app._pi_network_active is True  # still on the screen

    def test_confirm_out_of_range_is_no_op(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_index = 9999
        anm._pi_network_confirm(app)
        assert app._pi_network_active is True


class TestPiNetworkInputDispatchers:
    """Cover the gamepad-poll input dispatchers (cancel / confirm / move)."""

    def _fake_input(self, **pressed: bool):
        """Build the real input dataclass, not a stand-in.

        A hand-rolled namespace silently stops matching the moment a button is
        added, and the poll then fails on an attribute the production code is
        entitled to read.
        """
        from openfollow.input.gamepad import SettingsMenuInput

        return SettingsMenuInput(**{f"{name}_pressed": value for name, value in pressed.items()})

    def _attach_gamepad(self, app, inp_obj):
        from types import SimpleNamespace

        app._input_manager = SimpleNamespace(
            gamepad_handler=SimpleNamespace(
                read_settings_menu_input=lambda: inp_obj,
            ),
        )

    def test_process_pi_network_input_handles_all_actions(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        # Up/Down/Confirm/Cancel paths.
        self._attach_gamepad(app, self._fake_input(down=True))
        anm.process_pi_network_input(app)
        self._attach_gamepad(app, self._fake_input(up=True))
        anm.process_pi_network_input(app)
        # Cancel exits to Settings.
        self._attach_gamepad(app, self._fake_input(cancel=True))
        anm.process_pi_network_input(app)
        assert app._enter_settings_called is True

    def test_process_pi_network_input_no_input_manager(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._input_manager = None
        anm.process_pi_network_input(app)  # no crash

    def test_process_pi_network_input_swallows_exception(self) -> None:
        from types import SimpleNamespace

        def boom():
            raise RuntimeError("read failed")

        app = _make_app()
        anm.enter_pi_network(app)
        app._input_manager = SimpleNamespace(
            gamepad_handler=SimpleNamespace(read_settings_menu_input=boom),
        )
        anm.process_pi_network_input(app)  # no crash

    def test_process_field_edit_input_no_manager(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "dns_1")
        app._input_manager = None
        anm.process_pi_network_field_edit_input(app)

    def test_process_field_edit_input_exception(self) -> None:
        from types import SimpleNamespace

        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "dns_1")
        app._input_manager = SimpleNamespace(
            gamepad_handler=SimpleNamespace(
                read_settings_menu_input=lambda: (_ for _ in ()).throw(RuntimeError("x")),
            ),
        )
        anm.process_pi_network_field_edit_input(app)


class TestFieldEditAllFields:
    def test_prefix_field_seed_value(self) -> None:
        """Pre-fill in the dotted-mask form so the operator edits in
        the shape they recognise. ``parse_prefix`` still accepts
        ``/24`` on commit for the operators that prefer CIDR."""
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC, prefix=24)
        anm.enter_pi_network_field_edit(app, "prefix")
        assert app._pi_network_field_value == "255.255.255.0"

    def test_prefix_field_seed_falls_back_when_mask_unrenderable(self) -> None:
        """``prefix_to_mask`` returns ``None`` for an out-of-range
        prefix integer – covers the ``mask or str(prefix)`` fallback
        in the field-editor seed."""
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        # 99 is outside 0..32, so prefix_to_mask returns None.
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC, prefix=99)
        anm.enter_pi_network_field_edit(app, "prefix")
        assert app._pi_network_field_value == "99"

    def test_prefix_field_seed_when_pending_has_no_prefix(self) -> None:
        """An empty Subnet opens as the usual /24, with its digits ready to edit."""
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            prefix=None,
        )
        anm.enter_pi_network_field_edit(app, "prefix")
        assert app._pi_network_field_value == "255.255.255.000"
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.prefix == 24

    def test_prefix_display_falls_back_to_em_dash_when_mask_unrenderable(self) -> None:
        """``_prefix_value`` in the row builder shows ``–`` when the
        prefix is set but out-of-range – covers the ``mask is None``
        false-branch of the dotted-mask render path."""
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        # prefix=99 → prefix_to_mask returns None → row should show "–".
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=99,
            router="10.0.0.1",
        )
        rows = anm.build_pi_network_rows(app)
        prefix_row = next(r for r in rows if r.get("key") == "prefix")
        assert prefix_row["value"] == "–"

    def test_router_field_seed_value(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC, router="10.0.0.1")
        anm.enter_pi_network_field_edit(app, "router")
        assert app._pi_network_field_value == "10.0.0.1"

    def test_a_missing_dns_server_opens_on_digits_to_edit(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.DHCP, dns=())
        anm.enter_pi_network_field_edit(app, "dns_2")
        assert app._pi_network_field_value == anm._ROUTER_SEED
        assert app._pi_network_field_seeded is True

    def test_field_edit_no_pending_config_resets_value(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = None
        anm.enter_pi_network_field_edit(app, "address")
        assert app._pi_network_field_value == ""

    def test_field_edit_unknown_field_resets_value(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "unknown_field")
        assert app._pi_network_field_value == ""

    def test_invalid_prefix_sets_banner(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "prefix")
        app._pi_network_field_value = "999"
        anm.confirm_pi_network_field_edit(app)
        assert "Subnet prefix" in app._pi_network_banner

    def test_invalid_router_sets_banner(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "router")
        app._pi_network_field_value = "not-an-ip"
        anm.confirm_pi_network_field_edit(app)
        assert "router" in app._pi_network_banner.lower()

    def test_clearing_address_sets_none(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
        )
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = ""
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.address is None

    def test_confirm_with_no_pending_config_exits_silently(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_pending_config = None
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_field_edit_active is False

    def test_confirm_with_empty_field_name_exits_silently(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_name = ""
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_field_edit_active is False

    def test_key_press_backspace_shortens_buffer(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = "192."
        anm.handle_pi_network_field_edit_key(app, "Backspace")
        assert app._pi_network_field_value == "192"

    def test_key_press_rejects_alphanumeric(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = ""
        anm.handle_pi_network_field_edit_key(app, "A")  # not in [0-9.]
        anm.handle_pi_network_field_edit_key(app, "1")
        assert app._pi_network_field_value == "1"

    def test_key_press_accepts_numpad_digits_and_decimal(self) -> None:
        # Keypad keys arrive normalized as "Numpad5" / "KP_Decimal", not the
        # bare characters the top number row sends; they must still type.
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = ""
        for key in ("Numpad1", "Numpad9", "Numpad2", "KP_Decimal", "Numpad0"):
            anm.handle_pi_network_field_edit_key(app, key)
        assert app._pi_network_field_value == "192.0"

    def test_handle_pi_network_key_arrow_navigation(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.handle_pi_network_key(app, "ArrowDown")
        anm.handle_pi_network_key(app, "ArrowUp")
        # No crash; cursor sits on a selectable row.


class TestApplyEdgeCases:
    def test_apply_with_no_adapter_sets_banner(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._runtime_services = SimpleNamespace(network_adapter=None)
        anm._apply_pi_network(app)
        assert "No network adapter" in app._pi_network_banner

    def test_renew_with_no_adapter_sets_banner(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._runtime_services = SimpleNamespace(network_adapter=None)
        anm._renew_pi_network(app)
        assert "No network adapter" in app._pi_network_banner

    def test_busy_blocks_repeat_apply(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_busy = True
        # Force STATIC w/ valid fields so validation passes.
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        anm._apply_pi_network(app)
        # No worker started (still busy).
        assert app._pi_network_worker is None

    def test_apply_worker_exception_path(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        adapter = _FakeAdapter()

        def boom(_iface, _cfg):
            raise RuntimeError("adapter crashed")

        adapter.apply_ipv4 = boom
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        anm._apply_pi_network(app)
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert "Apply failed" in app._pi_network_banner

    def test_a_failed_reread_after_apply_still_finishes_the_action(self) -> None:
        """The apply ran; only the refresh after it failed. The screen must say
        so and take the next action, not sit on "in progress" until it is left."""
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        shown = list(app._pi_network_interfaces)

        def boom():
            raise RuntimeError("backend went away")

        adapter.list_interfaces = boom
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        anm._apply_pi_network(app)
        app._pi_network_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)

        assert app._pi_network_busy is False
        assert app._pi_network_banner.startswith("eth0 is now static at 10.0.0.5/24, router 10.0.0.1.")
        assert "could not re-read" in app._pi_network_banner
        assert app._pi_network_banner_level == "caution"
        assert app._pi_network_interfaces == shown  # last-known state kept

        first = app._pi_network_worker
        anm._renew_pi_network(app)
        assert app._pi_network_worker is not first

    @pytest.mark.parametrize("warnings", [(), ("nmcli con down: timed out",)])
    def test_a_pending_apply_says_when_it_takes_effect(self, warnings) -> None:
        """Saved for an adapter with no link: not "Apply ok.", which reads as live."""
        from openfollow.network.adapter import ApplyResult

        adapter = _FakeAdapter()
        adapter.apply_result = ApplyResult(
            ok=True,
            pending=True,
            message="Saved; the settings take effect when eth1 has a link.",
            partial_failures=warnings,
        )
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        anm._apply_pi_network(app)
        app._pi_network_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)

        assert app._pi_network_banner.startswith("Saved; the settings take effect when eth1 has a link.")
        assert app._pi_network_banner_level == "info"
        assert ("timed out" in app._pi_network_banner) is bool(warnings)

    def test_apply_partial_failure_warning(self) -> None:
        from openfollow.network.adapter import ApplyResult, Ipv4Config, Ipv4Method

        adapter = _FakeAdapter()
        adapter.apply_result = ApplyResult(ok=True, message="ok", partial_failures=("warn-1",))
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        anm._apply_pi_network(app)
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert "warn-1" in app._pi_network_banner


class TestTheInterfaceListSaysHowEachAddressWasCome_By:
    """The pill is the glanceable half of the row: an operator scanning the
    list wants to know which interfaces are fine and which are not, before
    reading a single address."""

    def test_a_normal_lease_reads_as_dhcp(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert _list_pills(app)["eth0"] == "DHCP"

    def test_a_static_address_says_so(self, monkeypatch) -> None:
        from openfollow.network.adapter import Ipv4Method

        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        adapter = _FakeAdapter()
        adapter.method = Ipv4Method.STATIC
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        assert _list_pills(app)["eth0"] == "Static"

    def test_a_link_local_address_outranks_its_method(self, monkeypatch) -> None:
        """A 169.254 address reads like a working lease to anyone who does not
        know the prefix, and "DHCP" on that row would confirm the mistake -
        the interface has no DHCP server, which is the whole point."""
        _patch_ifaces(monkeypatch, {"eth0": "169.254.7.7"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert _list_pills(app)["eth0"] == "fallback"

    def test_an_unserved_interface_outranks_its_method(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        app._config.web_bind_iface = "wlan0"
        app._web_server = _FakeWebServer(bind_host="172.16.4.20")
        anm.enter_pi_network(app)
        assert _list_pills(app)["eth0"] == "web UI not here"

    def test_a_method_the_backend_assumed_gets_no_pill(self, monkeypatch) -> None:
        """A backend that never read the method (a Mac) reports DHCP for every interface."""

        class _Assumed(_FakeAdapter):
            def reports_ipv4_method(self) -> bool:
                return False

        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app(_Assumed(writable=False))
        anm.enter_pi_network(app)
        assert _list_pills(app)["eth0"] == ""

    def test_an_unreadable_interface_gets_no_pill_rather_than_a_guess(self, monkeypatch) -> None:
        """``get_state`` returning None is a real backend answer. Inventing
        "DHCP" for it would put a claim on screen nothing checked."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_methods = {}
        assert _list_pills(app)["eth0"] == ""


class TestTheDrillDownCoversItsEdges:
    """Paths the two-screen shape introduced, each reachable on a real station."""

    def test_a_read_only_host_says_so_instead_of_offering_actions(self, monkeypatch) -> None:
        """A dhcpcd station cannot be addressed from here. Silently dropping
        the actions would leave a screen whose only content is a URL and a way
        out, with nothing saying why."""
        monkeypatch.setattr(anm.sys, "platform", "linux")
        app = _make_app(_FakeAdapter(writable=False))
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        rows = anm.build_pi_network_rows(app)
        assert any("cannot be changed" in str(r.get("label", "")) for r in rows)
        assert [r for r in rows if r.get("key") in {"dhcp", "static", "renew"}] == []
        # No Back row: every on-screen menu leaves by the cancel button.
        assert [r for r in rows if r.get("kind") == "action"] == []

    def test_opening_no_interface_is_a_noop(self) -> None:
        """The rows are rebuilt every frame, so a name can go away between the
        render the cursor was placed against and the confirm that follows."""
        app = _make_app()
        anm.enter_pi_network(app)
        anm._open_pi_network_iface(app, "")
        assert app._pi_network_open_iface == ""

    def test_cancel_inside_an_interface_returns_to_the_list(self) -> None:
        """Backing out of a sub-screen must not skip the level above it and
        drop the operator into Settings."""
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_open_iface == ""
        assert app._pi_network_active is True

    def test_cancel_on_the_list_leaves_the_screen(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_active is False

    def test_focusing_a_row_that_is_gone_falls_back_to_the_nearest_above(self) -> None:
        """Every reshape re-seats the cursor by key, and a key can be absent -
        an index left past the end leaves confirm doing nothing with nothing on
        screen explaining why."""
        app = _make_app()
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        app._pi_network_index = len(rows) - 1
        anm._focus_row(app, "no-such-row")
        landed = anm.build_pi_network_rows(app)[app._pi_network_index]
        assert landed.get("kind") in anm._SELECTABLE_KINDS


class TestBusyShortCircuit:
    """While an apply/renew worker is in flight, ignore confirm except for Back,
    and never let a late worker mutate state after the operator exits the screen."""

    def test_confirm_ignored_while_busy_except_back(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app)
        rows = anm.build_pi_network_rows(app)
        # Land on the Set-to-static row, which would normally reveal the
        # address fields.
        app._pi_network_index = next(i for i, r in enumerate(rows) if r.get("key") == "static")
        app._pi_network_busy = True
        anm._pi_network_confirm(app)
        assert app._pi_network_static_edit is False
        # Leaving is unaffected by busy: it is the cancel button, which does
        # not come through confirm at all. A hung station must never trap the
        # operator, one level down or otherwise.
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_open_iface == ""
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_active is False

    def test_late_worker_drops_result_after_exit(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        # Block adapter so the worker can't finish before we exit.
        block = threading.Event()
        release = threading.Event()
        adapter = _FakeAdapter()
        original_apply = adapter.apply_ipv4

        def slow_apply(iface, cfg):
            block.set()
            release.wait(timeout=2.0)
            return original_apply(iface, cfg)

        adapter.apply_ipv4 = slow_apply
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        anm._apply_pi_network(app)
        # Wait until the worker is actually inside apply, then exit.
        assert block.wait(timeout=2.0)
        anm.exit_pi_network(app)
        app._pi_network_banner = "operator-set"  # would be clobbered by stale worker
        release.set()
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        # Drain detected the generation mismatch (screen exited) and
        # left the banner alone.
        assert app._pi_network_banner == "operator-set"
        # Busy claim cleared so a future entry sees a clean slate.
        assert app._pi_network_busy is False

    def test_second_apply_orphans_first_worker_completion(self) -> None:
        """If a second worker launches while the first is in flight,
        the first worker's late completion is dropped (generation
        mismatch) – the second worker's result is the only one that
        writes the banner."""
        from openfollow.network.adapter import ApplyResult, Ipv4Config, Ipv4Method

        block = threading.Event()
        release = threading.Event()
        adapter = _FakeAdapter()

        def slow_apply(iface, cfg):
            block.set()
            release.wait(timeout=2.0)
            return ApplyResult(ok=True, message="first")

        adapter.apply_ipv4 = slow_apply
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        anm._apply_pi_network(app)
        assert block.wait(timeout=2.0)
        # Simulate the operator cancelling + relaunching by clearing busy
        # and bumping the generation (the bump that normally happens
        # inside ``_start_worker`` for a second call).
        app._pi_network_busy = False
        app._pi_network_worker_generation += 1
        app._pi_network_banner = "second-result-here"
        release.set()
        first_worker = app._pi_network_worker
        assert first_worker is not None
        first_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        # First worker's late ``_finish_worker`` saw the bumped generation
        # and dropped its result.
        assert app._pi_network_banner == "second-result-here"


class TestExits:
    def test_exit_pi_network_clears_banner(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_banner = "Some msg"
        anm.exit_pi_network(app)
        assert app._pi_network_active is False
        assert app._pi_network_banner == ""


class TestConfirmDispatchEachRow:
    """Cover the per-key branches inside _pi_network_confirm."""

    def _confirm_row_by_key(self, app, key: str) -> None:
        _confirm_key(app, key)

    def test_enter_on_address_opens_field_editor(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        self._confirm_row_by_key(app, "address")
        assert app._pi_network_field_edit_active is True
        assert app._pi_network_field_name == "address"

    def test_enter_on_apply_runs_apply(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC,
            address="10.0.0.5",
            prefix=24,
            router="10.0.0.1",
        )
        self._confirm_row_by_key(app, "apply")
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        assert adapter.apply_calls  # apply was dispatched

    def test_enter_on_renew_runs_renew(self) -> None:
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        # DHCP method shows Renew row.
        self._confirm_row_by_key(app, "renew")
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)
        assert adapter.renew_calls == ["eth0"]


class TestKeyboardEscape:
    def test_pi_network_escape_returns_to_settings(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_active is False
        assert app._enter_settings_called is True


class TestRowCoverageEdges:
    def test_addr_helper_with_no_pending_returns_dash(self) -> None:
        """A missing pending config renders a dash rather than crashing the
        screen an operator opened because nothing else was reachable."""
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        app._pi_network_pending_config = None
        app._pi_network_state_cache = None
        rows = anm.build_pi_network_rows(app)
        assert next(r for r in rows if r.get("key") == "address")["value"] == "\u2013"

    def test_prefix_value_em_dash_when_no_pending(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        app._pi_network_pending_config = None
        rows = anm.build_pi_network_rows(app)
        assert next(r for r in rows if r.get("key") == "prefix")["value"] == "\u2013"


class TestRouterAndDnsFieldEdit:
    def test_router_valid_commits(self) -> None:
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC)
        anm.enter_pi_network_field_edit(app, "router")
        app._pi_network_field_value = "10.0.0.1"
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.router == "10.0.0.1"


class TestNetworkAdapterHelperGuards:
    def test_returns_none_when_services_missing(self) -> None:
        from types import SimpleNamespace

        app = SimpleNamespace()  # no _runtime_services attribute
        assert anm._network_adapter(app) is None


class TestProcessInputConfirmsAndCancels:
    """Cover the confirm-button paths in the input handlers (lines 291,
    411->exit, 496->exit, 623->exit)."""

    def _fake_input(self, **pressed: bool):
        """Build the real input dataclass, not a stand-in.

        A hand-rolled namespace silently stops matching the moment a button is
        added, and the poll then fails on an attribute the production code is
        entitled to read.
        """
        from openfollow.input.gamepad import SettingsMenuInput

        return SettingsMenuInput(**{f"{name}_pressed": value for name, value in pressed.items()})

    def test_process_pi_network_confirm_branch(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        # Land on an interface row, then send a Confirm event.
        rows = anm.build_pi_network_rows(app)
        idx = next(i for i, r in enumerate(rows) if str(r.get("key", "")).startswith(anm._IFACE_ROW_PREFIX))
        app._pi_network_index = idx
        from types import SimpleNamespace

        app._input_manager = SimpleNamespace(
            gamepad_handler=SimpleNamespace(
                read_settings_menu_input=lambda: self._fake_input(confirm=True),
            ),
        )
        anm.process_pi_network_input(app)
        # Confirm on an interface row opens that interface's screen.
        assert app._pi_network_open_iface == "eth0"

    def test_field_edit_no_action_when_no_buttons(self) -> None:
        from types import SimpleNamespace

        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "dns_1")
        app._input_manager = SimpleNamespace(
            gamepad_handler=SimpleNamespace(
                read_settings_menu_input=lambda: self._fake_input(),
            ),
        )
        anm.process_pi_network_field_edit_input(app)
        # Still active – no button.
        assert app._pi_network_field_edit_active is True


class TestKeyboardFallthroughs:
    """Cover the final 'unrecognised key' branches on every key handler."""

    def test_pi_network_key_unrecognised(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.handle_pi_network_key(app, "Tab")  # not handled
        # No state change.
        assert app._pi_network_active is True

    def test_field_edit_key_escape_via_handler(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "address")
        anm.handle_pi_network_field_edit_key(app, "Escape")
        assert app._pi_network_field_edit_active is False

    def test_field_edit_key_enter_via_handler(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        anm.enter_pi_network_field_edit(app, "router")
        app._pi_network_field_value = "9.9.9.9"
        anm.handle_pi_network_field_edit_key(app, "Enter")
        assert app._pi_network_field_edit_active is False
        assert app._pi_network_pending_config.router == "9.9.9.9"


class TestConfirmFieldEditUnknownField:
    """Covers the 'no matching elif' fall-through in confirm_pi_network_field_edit."""

    def test_unknown_field_still_writes_pending(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        # Bypass the normal enter path to force an unknown field name.
        app._pi_network_field_edit_active = True
        app._pi_network_field_name = "completely_unknown"
        app._pi_network_field_value = ""
        anm.confirm_pi_network_field_edit(app)
        # Exits the editor without mutating pending config.
        assert app._pi_network_field_edit_active is False


class TestMoveAndConfirmDefensiveBranches:
    """Exercise the defensive guards that fire only when every row is
    non-selectable, or when a row carries an unrecognised key."""

    def test_move_when_no_row_is_selectable(self, monkeypatch) -> None:
        """Forces the inner snap-to-first loop AND the outer move loop to
        complete without finding a selectable row (branches 242->246,
        246->exit)."""
        app = _make_app()
        anm.enter_pi_network(app)
        monkeypatch.setattr(
            anm,
            "build_pi_network_rows",
            lambda _app: [{"kind": "header", "label": "Only"}],
        )
        anm._pi_network_move(app, +1)
        # No crash; index unchanged.

    def test_confirm_with_unrecognised_key_is_no_op(self, monkeypatch) -> None:
        """Covers the elif fall-through (branch 273->exit) when the row's
        key isn't in the known action set."""
        app = _make_app()
        anm.enter_pi_network(app)
        monkeypatch.setattr(
            anm,
            "build_pi_network_rows",
            lambda _app: [{"kind": "action", "key": "future_action", "label": "X"}],
        )
        app._pi_network_index = 0
        anm._pi_network_confirm(app)
        # No state change.
        assert app._pi_network_active is True


class TestNetworkWorkerDrain:
    def test_bounded_refresh_times_out_keeps_querying_banner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app = _make_app()
        monkeypatch.setattr(anm, "_ENTRY_READ_BUDGET_S", 0.05)
        block = threading.Event()

        def _slow_read(_app: object) -> anm._NetworkSnapshot:
            block.wait(timeout=1.0)
            return anm._NetworkSnapshot(True, [], "", None, None)

        monkeypatch.setattr(anm, "_read_pi_network", _slow_read)
        anm._refresh_pi_network_bounded(app)
        assert app._pi_network_banner == "Querying network status…"
        block.set()

    def test_drain_without_lock_is_noop(self) -> None:
        app = SimpleNamespace()
        anm.drain_pi_network_worker(app)  # must not raise

    def test_drain_without_pending_is_noop(self) -> None:
        app = _make_app()
        app._pi_network_banner = "untouched"
        anm.drain_pi_network_worker(app)
        assert app._pi_network_banner == "untouched"


def _patch_ifaces(monkeypatch, ifaces: dict[str, str]) -> None:
    import socket as _socket

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {n: [SimpleNamespace(family=_socket.AF_INET, address=a)] for n, a in ifaces.items()},
    )


def _rows_by_kind(app, kind: str) -> list[dict]:
    return [r for r in anm.build_pi_network_rows(app) if r.get("kind") == kind]


def _labels(app) -> list[str]:
    return [str(r.get("label", "")) for r in anm.build_pi_network_rows(app)]


def _detail_labels(app, name: str) -> list[str]:
    """Labels on ``name``'s own screen, which is where its URL lives.

    The list screen names interfaces and their addresses; the URL an operator
    types belongs to the interface, so it is shown on the screen that is about
    that interface.
    """
    _open_iface(app, name)
    return _labels(app)


def _list_values(app) -> dict[str, str]:
    """Interface list rows as ``{name: value}``."""
    return {
        str(r.get("label")): str(r.get("value"))
        for r in anm.build_pi_network_rows(app)
        if str(r.get("key", "")).startswith(anm._IFACE_ROW_PREFIX)
    }


def _list_pills(app) -> dict[str, str]:
    """Interface list rows as ``{name: pill}``."""
    return {
        str(r.get("label")): str(r.get("pill", ""))
        for r in anm.build_pi_network_rows(app)
        if str(r.get("key", "")).startswith(anm._IFACE_ROW_PREFIX)
    }


class TestTheScreenAnswersHowToReachTheWebUi:
    """The screen exists to hand the operator an address that works.

    Everything here is about that one job: the URLs it lists, and refusing to
    show one that would not answer.
    """

    def test_each_interface_gets_the_url_that_reaches_it(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert "http://192.168.1.5" in _detail_labels(app, "eth0")
        assert "http://172.16.4.20" in _detail_labels(app, "wlan0")

    def test_a_non_default_port_is_part_of_the_url(self, monkeypatch) -> None:
        """An operator types what is on the screen; a URL missing the port
        would send them to a port nothing is listening on."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_port = 8080
        app._web_server = _FakeWebServer(display_port=8080)
        anm.enter_pi_network(app)
        assert "http://192.168.1.5:8080" in _detail_labels(app, "eth0")

    def test_the_url_carries_the_port_that_actually_bound(self, monkeypatch) -> None:
        """An unprivileged station that could not take :80 is serving on the
        fallback. Printing the configured port would hand out an address
        nothing answers on - the one thing this screen must not do."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_port = 80
        app._web_server = _FakeWebServer(display_port=8080)
        anm.enter_pi_network(app)
        labels = _detail_labels(app, "eth0")
        assert "http://192.168.1.5:8080" in labels
        assert "http://192.168.1.5" not in labels

    def test_an_interface_with_no_address_says_so_instead_of_a_url(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert _list_pills(app)["wlan0"] == "no address"
        assert "-- no address --" in _detail_labels(app, "wlan0")

    def test_a_pinned_web_ui_shows_a_url_only_where_it_answers(self, monkeypatch) -> None:
        """Listing every address while the UI answers on one is how an
        operator concludes the station is dead when it is merely pinned."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        app._config.web_bind_iface = "wlan0"
        app._web_server = _FakeWebServer(bind_host="172.16.4.20")
        anm.enter_pi_network(app)
        assert "http://172.16.4.20" in _detail_labels(app, "wlan0")
        assert "-- web UI not served here --" in _detail_labels(app, "eth0")

    def test_the_mdns_name_leads_and_is_not_selectable(self, monkeypatch) -> None:
        """It reaches the station on any interface and is the line an operator
        can read out over comms, so it goes first - but it names no interface,
        so there is no action it could drive."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", lambda: "openfollow-noble-bear")
        app = _make_app()
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        mdns = next(r for r in rows if r.get("key") == "web_host")
        assert mdns["label"] == "http://openfollow-noble-bear.local"
        assert mdns["kind"] not in {"choice", "text", "action"}
        assert rows.index(mdns) < min(i for i, r in enumerate(rows) if r.get("kind") == "choice")

    def test_an_unusable_hostname_is_omitted_rather_than_guessed(self, monkeypatch) -> None:
        """A station that never got renamed answers to ``localhost.local``
        nowhere; showing it would be an address that cannot work."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", lambda: "localhost")
        app = _make_app()
        anm.enter_pi_network(app)
        assert [r for r in anm.build_pi_network_rows(app) if r.get("key") == "web_host"] == []

    def test_a_failing_hostname_lookup_does_not_blank_the_screen(self, monkeypatch) -> None:
        """This screen is the last surface an operator has; a hostname lookup
        raising must cost the one line, not the page."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})

        def _boom() -> str:
            raise OSError("no hostname")

        monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", _boom)
        app = _make_app()
        anm.enter_pi_network(app)
        assert "http://192.168.1.5" in _detail_labels(app, "eth0")


class TestTheScreenCallsOutWhatBreaksReachability:
    def test_a_link_local_address_is_flagged_as_a_dhcp_failure(self, monkeypatch) -> None:
        """169.254.x reads like a working lease to anyone who does not know
        the prefix, which is most people reading this screen at 2am.

        The list says it in a pill and the interface's own screen says it in a
        sentence. Repeating the sentence once per adapter turned the bottom of
        a five-interface list into a block of warnings that added nothing.
        """
        _patch_ifaces(monkeypatch, {"eth0": "169.254.8.31"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert _list_pills(app)["eth0"] == "fallback"
        assert [str(r["label"]) for r in _rows_by_kind(app, "notice")] == []

        _open_iface(app, "eth0")
        notices = [str(r["label"]) for r in _rows_by_kind(app, "notice")]
        assert any("No DHCP server answered" in n and "169.254.8.31" in n for n in notices)

    def test_a_routable_address_raises_no_notice(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert _rows_by_kind(app, "notice") == []

    def test_a_restricted_web_ui_is_called_out_by_its_address(self, monkeypatch) -> None:
        """Named by the address that works, not by the interface that was
        asked for - the address is what the operator has to type."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        notices = [str(r["label"]) for r in _rows_by_kind(app, "notice")]
        assert any("served only at 192.168.1.5" in n for n in notices)

    def test_notices_are_not_selectable(self, monkeypatch) -> None:
        """They carry no action, so landing on one would be a dead stop for a
        gamepad operator working down the list."""
        _patch_ifaces(monkeypatch, {"eth0": "169.254.8.31"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert all(r["kind"] not in {"choice", "text", "action"} for r in _rows_by_kind(app, "notice"))


class TestASlowReadLeavesNoOtherInterfacesValues:
    def test_apply_during_an_unanswered_read_says_it_is_still_reading(self, monkeypatch) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        gate = _stall_reads(monkeypatch)
        anm._refresh_pi_network_bounded(app)
        gate.set()
        anm._apply_pi_network(app)
        assert app._pi_network_banner == "Still reading the interface. Try again in a moment."

    def test_opening_an_interface_whose_read_overruns_offers_nothing_of_the_last_one(self, monkeypatch) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        assert app._pi_network_pending_config is not None
        anm._close_pi_network_iface(app)
        gate = _stall_reads(monkeypatch)
        _open_iface(app, "wlan0")
        gate.set()
        assert app._pi_network_pending_config is None
        assert app._pi_network_state_cache is None


class TestServeOnAllInterfacesIsTheLockoutEscape:
    def test_it_clears_the_pin_and_asks_for_a_restart(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        saved: list[object] = []
        monkeypatch.setattr(
            "openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: saved.append(names) or True
        )
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        anm.enter_pi_network(app)

        _confirm_key(app, "web_unpin")

        assert app._config.web_bind_iface == ""
        assert saved == [("web_bind", "web_bind_iface")], "the cleared pins were not written to disk"
        assert app._restart_requests == 1

    def test_a_pin_already_cleared_but_still_held_restarts(self, monkeypatch) -> None:
        """Saved clear, but the listener keeps the pin it started on until a restart."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_bind = ""
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        _confirm_key(app, "web_unpin")
        assert app._restart_requests == 1
        assert app._pi_network_banner_level == "info"

    def test_a_pin_already_cleared_waits_for_a_running_update(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._updating = True
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        _confirm_key(app, "web_unpin")
        assert app._restart_requests == 0
        assert app._pi_network_banner == "An update is running, so OpenFollow was not restarted."

    def test_it_is_offered_only_while_the_ui_is_pinned(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert "web_unpin" not in [r.get("key") for r in anm.build_pi_network_rows(app)]

    def test_it_survives_a_read_only_network_backend(self, monkeypatch) -> None:
        """The escape writes config, not the network stack. A host whose
        addressing this build cannot manage is exactly where a lockout would
        otherwise be permanent."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: True)
        app = _make_app(_FakeAdapter(writable=False))
        app._config.web_bind_iface = "eth0"
        anm.enter_pi_network(app)

        assert "web_unpin" in [r.get("key") for r in anm.build_pi_network_rows(app)]
        _confirm_key(app, "web_unpin")
        assert app._config.web_bind_iface == ""

    def test_a_failed_save_keeps_the_pin_and_asks_for_no_restart(self, monkeypatch) -> None:
        """Restarting on an unwritten change would reboot the station into the
        same lockout and look like the escape simply did not work."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: False)
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        anm.enter_pi_network(app)

        _confirm_key(app, "web_unpin")

        assert app._config.web_bind_iface == "eth0"
        assert app._restart_requests == 0
        assert "still pinned" in app._pi_network_banner

    def test_it_works_on_a_config_file_that_no_longer_parses(self, monkeypatch, tmp_path) -> None:
        """A hand edit that broke the file must not block the way back in."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config = AppConfig(network_mode="advanced", web_bind_iface="eth0", psn_system_name="Stage Left")
        app._config_path = str(tmp_path / "config.toml")
        (tmp_path / "config.toml").write_text("web_bind_iface = [unclosed", encoding="utf-8")
        anm.enter_pi_network(app)

        _confirm_key(app, "web_unpin")

        saved = load_config(app._config_path, strict=True)
        assert (saved.web_bind_iface, saved.psn_system_name) == ("", "Stage Left")
        assert app._restart_requests == 1


class TestTheStationFqdn:
    """A name the venue's DNS gives the station replaces its ``.local`` name here,
    and this screen is where a wrong one is taken back off."""

    _FQDN = "of-1.stage.example.com"

    def _app(
        self, monkeypatch, *, fqdn: str = _FQDN, adapter: _FakeAdapter | None = None, config_path=None
    ) -> SimpleNamespace:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", lambda: "openfollow-noble-bear")
        app = _make_app(adapter)
        app._config.station_fqdn = fqdn
        if config_path is not None:
            save_config(AppConfig(station_fqdn=fqdn), config_path)
            app._config_path = str(config_path)
        anm.enter_pi_network(app)
        return app

    @staticmethod
    def _keys(app: SimpleNamespace) -> list[object]:
        return [r.get("key") for r in anm.build_pi_network_rows(app)]

    def test_it_replaces_the_local_name_and_claims_no_interface(self, monkeypatch) -> None:
        """The ``.local`` name answers on every interface; an FQDN points wherever the
        venue's DNS does, so its row names none. The IP addresses stay listed."""
        app = self._app(monkeypatch)
        rows = anm.build_pi_network_rows(app)
        host = next(r for r in rows if r.get("key") == "web_host")
        assert (host["label"], host["value"]) == ("http://of-1.stage.example.com", "")
        assert "http://openfollow-noble-bear.local" not in [r.get("label") for r in rows]
        assert "http://192.168.1.5" in _detail_labels(app, "eth0")

    def test_it_carries_the_port_the_ui_is_served_on(self, monkeypatch) -> None:
        app = self._app(monkeypatch)
        app._web_server = _FakeWebServer(display_port=8080)
        host = next(r for r in anm.build_pi_network_rows(app) if r.get("key") == "web_host")
        assert host["label"] == "http://of-1.stage.example.com:8080"

    def test_a_mac_shows_its_own_name_and_offers_no_removal(self, monkeypatch) -> None:
        """macOS names the station: a name left in its config is neither shown nor removable here."""
        import socket

        from openfollow import station_fqdn

        app = self._app(monkeypatch)
        monkeypatch.setattr(station_fqdn, "macos_owns_fqdn", lambda: True)
        monkeypatch.setattr(socket, "gethostname", lambda: "studio-mac.venue.example")
        rows = anm.build_pi_network_rows(app)
        host = next(r for r in rows if r.get("key") == "web_host")
        assert (host["label"], host["value"]) == ("http://studio-mac.venue.example", "")
        assert "fqdn_remove" not in [r.get("key") for r in rows]
        assert "If you still can't reach it" not in [r.get("label") for r in rows]

    def test_remove_fqdn_is_offered_only_while_one_is_set(self, monkeypatch) -> None:
        assert "fqdn_remove" not in self._keys(self._app(monkeypatch, fqdn=""))
        rows = anm.build_pi_network_rows(self._app(monkeypatch))
        keys = [r.get("key") for r in rows]
        heading = next(i for i, r in enumerate(rows) if r.get("label") == "If you still can't reach it")
        assert keys.index("fqdn_remove") == heading + 1

    @pytest.mark.parametrize(
        ("writable", "label"),
        [(True, "Remove FQDN (interrupts network traffic)"), (False, "Remove FQDN")],
        ids=["managed-network", "read-only-backend"],
    )
    def test_the_button_warns_where_it_reconnects_the_interfaces(self, monkeypatch, writable: bool, label: str) -> None:
        app = self._app(monkeypatch, adapter=_FakeAdapter(writable=writable))
        row = next(r for r in anm.build_pi_network_rows(app) if r.get("key") == "fqdn_remove")
        assert row["label"] == label

    def test_remove_fqdn_clears_it_and_names_the_local_address_again(self, monkeypatch, tmp_path) -> None:
        app = self._app(monkeypatch, config_path=tmp_path / "config.toml")

        _confirm_key(app, "fqdn_remove")

        assert app._config.station_fqdn == ""
        assert load_config(str(tmp_path / "config.toml")).station_fqdn == ""
        assert app._runtime_services.fqdn_changes == [""], "the hostname is never sent by DHCP again"
        assert (app._pi_network_banner, app._pi_network_banner_level) == ("FQDN removed.", "success")
        assert app._restart_requests == 0
        rows = anm.build_pi_network_rows(app)
        host = next(r for r in rows if r.get("key") == "web_host")
        assert (host["label"], host["value"]) == ("http://openfollow-noble-bear.local", "any interface")
        assert "fqdn_remove" not in [r.get("key") for r in rows]
        assert "If you still can't reach it" not in [r.get("label") for r in rows]
        assert rows[app._pi_network_index].get("kind") in {"choice", "text", "action"}

    def test_a_failed_save_keeps_the_fqdn(self, monkeypatch, tmp_path) -> None:
        app = self._app(monkeypatch)
        app._config_path = str(tmp_path / "missing" / "config.toml")

        _confirm_key(app, "fqdn_remove")

        assert app._config.station_fqdn == self._FQDN
        assert app._runtime_services.fqdn_changes == []
        assert (app._pi_network_banner, app._pi_network_banner_level) == (
            "Could not save - the FQDN is still set.",
            "error",
        )

    def test_it_survives_a_read_only_network_backend(self, monkeypatch, tmp_path) -> None:
        """It writes config, not the network stack, like the unpin escape beside it."""
        app = self._app(monkeypatch, adapter=_FakeAdapter(writable=False), config_path=tmp_path / "config.toml")
        _confirm_key(app, "fqdn_remove")
        assert app._config.station_fqdn == ""

    def test_a_web_save_not_yet_reloaded_is_kept(self, monkeypatch, tmp_path) -> None:
        """Only the one field is written, into the file as it is on disk: saving the whole
        running config would put back what a web save changed a moment earlier."""
        path = tmp_path / "config.toml"
        app = self._app(monkeypatch, config_path=path)
        save_config(AppConfig(station_fqdn=self._FQDN, psn_system_name="Renamed on the web"), path)

        _confirm_key(app, "fqdn_remove")

        on_disk = load_config(str(path))
        assert (on_disk.station_fqdn, on_disk.psn_system_name) == ("", "Renamed on the web")

    def test_both_escapes_share_one_heading(self, monkeypatch) -> None:
        app = self._app(monkeypatch)
        app._config.web_bind_iface = "eth0"
        rows = anm.build_pi_network_rows(app)
        keys = [r.get("key") for r in rows]
        assert [r.get("label") for r in rows].count("If you still can't reach it") == 1
        assert keys[-2:] == ["web_unpin", "fqdn_remove"]


class TestNetworkActionsShareTheStationsLock:
    def test_an_apply_holds_the_lock_the_web_and_the_fqdn_change_hold(self, monkeypatch) -> None:
        """dhcpcd.conf and the NM profiles are read, changed and written back; two writers interleaving
        lose one change with nothing to say so."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        lock = threading.Lock()
        held: list[bool] = []
        adapter = _FakeAdapter()
        apply = adapter.apply_ipv4

        def _apply(iface, config):
            held.append(lock.locked())
            return apply(iface, config)

        adapter.apply_ipv4 = _apply  # type: ignore[method-assign]
        app = _make_app(adapter)
        app._runtime_services.network_change = lambda: lock
        anm.enter_pi_network(app)

        _confirm_key(app, "dhcp")
        app._pi_network_worker.join(timeout=2.0)

        assert held == [True]
        assert not lock.locked()


class TestDhcpProblemsOnTheNetworkScreen:
    def test_what_dhcp_could_not_do_is_a_caution_under_the_name(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.station_fqdn = "of-1.stage.example.com"
        app._runtime_services.station_fqdn_problems = lambda: ("Profile 'Wired connection 1' was not updated.",)
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        at = next(i for i, r in enumerate(rows) if r.get("key") == "web_host")
        assert rows[at + 1] == {
            "kind": "notice",
            "level": "caution",
            "label": "DHCP: Profile 'Wired connection 1' was not updated.",
            "value": "",
        }

    def test_nothing_to_report_adds_no_row(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._runtime_services.station_fqdn_problems = lambda: ()
        anm.enter_pi_network(app)
        assert not [r for r in anm.build_pi_network_rows(app) if str(r.get("label", "")).startswith("DHCP:")]


class TestFixReachabilityActions:
    def test_dhcp_applies_without_a_form(self, monkeypatch) -> None:
        """A venue that just needs the lease back should not have to type an
        address on a d-pad to get it."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)

        _confirm_key(app, "dhcp")
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)

        assert [iface for iface, _cfg in adapter.apply_calls] == ["eth0"]
        assert adapter.apply_calls[0][1].method is Ipv4Method.DHCP

    def test_the_actions_name_the_selected_interface(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        assert app._pi_network_open_iface == "eth0"
        # The screen is titled after the interface, so its actions do not
        # repeat the name - which is what stopped them reading as a sentence
        # about whichever interface came to mind.
        assert any(label == "Set to DHCP" for label in _labels(app))

        _confirm_key(app, "iface:wlan0")
        assert app._pi_network_open_iface == "wlan0"
        assert any(label == "Set to DHCP" for label in _labels(app))

    def test_switching_interface_drops_a_half_typed_address(self, monkeypatch) -> None:
        """The typed values belong to the interface they were started on;
        carrying them across would apply one venue's address to another NIC."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        assert app._pi_network_static_edit is True

        _confirm_key(app, "iface:wlan0")
        assert app._pi_network_static_edit is False

    def test_reselecting_the_same_interface_keeps_the_editor(self, monkeypatch) -> None:
        """Confirming the row already selected is a no-op, not a reset - it is
        the easiest thing to hit by accident while navigating."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")

        _confirm_key(app, "iface:eth0")
        assert app._pi_network_static_edit is False

    def test_cancel_leaves_the_static_editor(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")

        _confirm_key(app, "cancel_static")

        assert app._pi_network_static_edit is False
        assert [r for r in anm.build_pi_network_rows(app) if r.get("key") == "address"] == []

    def test_the_static_editor_is_seeded_from_the_live_address(self, monkeypatch) -> None:
        """Correcting one octet should be one digit on a d-pad, not a whole
        address typed from scratch."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)

        _confirm_key(app, "static")

        assert app._pi_network_pending_config.address == "192.168.1.50"
        assert app._pi_network_pending_config.method is Ipv4Method.STATIC

    def test_a_read_only_host_offers_no_addressing_actions(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app(_FakeAdapter(writable=False))
        anm.enter_pi_network(app)
        keys = [r.get("key") for r in anm.build_pi_network_rows(app)]
        assert "dhcp" not in keys
        assert "static" not in keys
        assert "renew" not in keys
        assert "back" not in keys


class TestTheScreenNoLongerEditsRouterAndDns:
    def test_no_dns_rows_are_offered(self, monkeypatch) -> None:
        """Neither is needed to reach a station on the same LAN, and both are
        the fiddliest things to type on a gamepad. They stay in the web UI."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        keys = [str(r.get("key", "")) for r in anm.build_pi_network_rows(app)]
        assert not any(k.startswith("dns") for k in keys)

    def test_the_router_stays_because_a_static_venue_needs_a_gateway(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        assert "router" in [r.get("key") for r in anm.build_pi_network_rows(app)]


class TestDefensivePathsOnTheReachabilityScreen:
    """Guards that only fire on a malformed adapter row or a stale row.

    A row is rendered from one snapshot and confirmed against a later one, so
    "the row was offered" is not proof the action is still valid. These are
    the paths that close that window, and none of them may leave the screen
    in a half-applied state.
    """

    def test_an_unnamed_interface_is_skipped(self, monkeypatch) -> None:
        """A blank name resolves to no address and names nothing an action
        could act on, so the row would be a dead stop for a gamepad
        operator working down the list."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_interfaces = [
            NetworkInterface(name="", mac=None, kind=None, is_up=True),
            NetworkInterface(name="eth0", mac="aa:bb", kind="ethernet", is_up=True),
        ]
        labels = [r.get("label") for r in anm.build_pi_network_rows(app) if r.get("kind") == "choice"]
        assert labels == ["eth0"]

    def test_unpinning_an_already_unpinned_ui_writes_nothing(self, monkeypatch) -> None:
        """The row is only offered while pinned, so reaching this means the
        pin was cleared since it was rendered - the work is already done."""
        saved: list[object] = []
        monkeypatch.setattr(
            "openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: saved.append(names) or True
        )
        app = _make_app()
        anm.enter_pi_network(app)

        anm._unpin_web_ui(app)

        assert saved == []
        assert app._restart_requests == 0

    def test_removing_an_fqdn_already_gone_writes_nothing(self, tmp_path) -> None:
        """The row is only offered while a name is set, so reaching this means it
        was cleared since the row was rendered - by a web save, say."""
        app = _make_app()
        app._config_path = str(tmp_path / "config.toml")
        anm.enter_pi_network(app)

        anm._remove_fqdn(app)

        assert not (tmp_path / "config.toml").exists()
        assert app._pi_network_banner == ""

    def test_dhcp_without_an_adapter_says_so_instead_of_raising(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._runtime_services = SimpleNamespace(network_adapter=None)

        anm._set_pi_network_dhcp(app)

        assert app._pi_network_banner == "No network adapter available."
        assert app._pi_network_worker is None

    def test_dhcp_on_a_read_only_host_says_so_instead_of_applying(self) -> None:
        adapter = _FakeAdapter(writable=False)
        app = _make_app(adapter)
        anm.enter_pi_network(app)

        anm._set_pi_network_dhcp(app)

        assert "Read-only host" in app._pi_network_banner
        assert adapter.apply_calls == []


class TestTheScreenReportsTheLiveBindNotThePin:
    """The pin fails open, so the config is not evidence of where the UI is.

    This is the scenario the screen exists for, and reading the pin instead
    of the bind inverts its answer in exactly that case.
    """

    def test_a_pin_that_missed_still_shows_every_working_url(self, monkeypatch) -> None:
        """Pinned to a dark interface, the runtime serves everywhere. A screen
        that echoed the pin would show zero usable URLs for a station that is
        reachable at all of them."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        app._config.web_bind_iface = "eth_gone"
        app._web_server = _FakeWebServer(bind_host="0.0.0.0")
        anm.enter_pi_network(app)

        assert "http://192.168.1.5" in _detail_labels(app, "eth0")
        assert "http://172.16.4.20" in _detail_labels(app, "wlan0")
        assert "-- web UI not served here --" not in _detail_labels(app, "eth0")

    def test_a_pin_that_missed_is_explained_rather_than_hidden(self, monkeypatch) -> None:
        """Serving everywhere contradicts the config, so the screen carries
        the runtime's own account of why."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_bind_iface = "eth_gone"
        app._web_server = _FakeWebServer(
            bind_host="0.0.0.0",
            banner="Web UI is pinned to 'eth_gone', which has no address.",
        )
        anm.enter_pi_network(app)
        notices = [str(r["label"]) for r in _rows_by_kind(app, "notice")]
        assert any("eth_gone" in n for n in notices)

    def test_a_literal_bind_address_restricts_the_rows_too(self, monkeypatch) -> None:
        """``web_bind`` outranks the interface pin, so a station using it is
        just as restricted - and the screen has to say so."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        app._config.web_bind = "192.168.1.5"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)

        assert "http://192.168.1.5" in _detail_labels(app, "eth0")
        assert "-- web UI not served here --" in _detail_labels(app, "wlan0")

    def test_a_literal_bind_address_is_cleared_by_the_escape(self, monkeypatch) -> None:
        """Clearing only the interface pin would leave this station exactly
        as unreachable while reporting the escape succeeded."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: True)
        app = _make_app()
        app._config.web_bind = "192.168.1.5"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)

        _confirm_key(app, "web_unpin")

        assert app._config.web_bind == ""
        assert app._restart_requests == 1

    def test_a_failed_save_restores_both_pins(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: False)
        app = _make_app()
        app._config.web_bind = "192.168.1.5"
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)

        _confirm_key(app, "web_unpin")

        assert (app._config.web_bind, app._config.web_bind_iface) == ("192.168.1.5", "eth0")
        assert app._restart_requests == 0


class TestTheCursorSurvivesRowsAppearingAndDisappearing:
    """The cursor is a bare index into a list rebuilt every frame.

    A row appearing or vanishing under it moves the highlight onto a
    different action, and an index past the end makes Enter a silent no-op.
    """

    def _key_under_cursor(self, app) -> str:
        rows = anm.build_pi_network_rows(app)
        idx = app._pi_network_index
        assert 0 <= idx < len(rows), f"cursor {idx} is outside a {len(rows)}-row list"
        return str(rows[idx].get("key", ""))

    def test_opening_the_static_editor_lands_on_the_first_field(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        assert self._key_under_cursor(app) == "address"

    def test_cancelling_returns_the_cursor_to_the_action_it_came_from(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        _confirm_key(app, "cancel_static")
        assert self._key_under_cursor(app) == "static"

    def test_unpinning_does_not_leave_the_cursor_on_apply_dhcp(self, monkeypatch) -> None:
        """The escape removes its own row. Landing on the next action down
        means a second Enter tap reconfigures the interface."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: True)
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        app._pi_network_index = next(i for i, r in enumerate(rows) if r.get("key") == "web_unpin")

        anm._pi_network_confirm(app)

        # The escape stays offered until the restart actually moves the bind,
        # so the cursor may well still be on it - what must never happen is
        # landing on something that changes an address under the next tap.
        assert self._key_under_cursor(app) not in {"dhcp", "static", "renew", "apply"}
        adapter = app._runtime_services.network_adapter
        assert adapter.apply_calls == []

    def test_opening_an_interface_lands_on_its_first_action(self, monkeypatch) -> None:
        """Not on the title above them: the cursor belongs on the first row
        that changes something, or confirm does nothing on arrival."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "iface:wlan0")
        assert app._pi_network_open_iface == "wlan0"
        assert self._key_under_cursor(app) == "dhcp"

    def test_backing_out_returns_the_cursor_to_the_interface_it_came_from(self, monkeypatch) -> None:
        """Otherwise a station with five adapters drops the operator at the top
        of the list every time they look inside one."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "iface:wlan0")
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_open_iface == ""
        assert self._key_under_cursor(app) == "iface:wlan0"


class TestApplyingAStaticAddressKeepsDns:
    def test_dns_survives_the_static_editor(self, monkeypatch) -> None:
        """DNS is not editable here, but the apply path writes whatever the
        config holds - so dropping it would clear the station's nameservers
        as a side effect of setting an address, taking NTP and the update
        check down with it."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        assert app._pi_network_pending_config.dns == ("8.8.8.8",)

        _confirm_key(app, "static")

        assert app._pi_network_pending_config.dns == ("8.8.8.8",)

    def test_the_applied_config_still_carries_dns(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        _confirm_key(app, "apply")
        worker = app._pi_network_worker
        assert worker is not None
        worker.join(timeout=2.0)

        assert adapter.apply_calls[0][1].dns == ("8.8.8.8",)


class TestTheScreenNeverBlocksTheFrameLoop:
    def test_cancelling_the_static_editor_uses_the_bounded_read(self, monkeypatch) -> None:
        """A hung nmcli must cost this screen its refresh, not the frame loop
        every output depends on - each adapter call has an 8 s timeout."""
        calls: list[str] = []
        monkeypatch.setattr(anm, "_refresh_pi_network_bounded", lambda app: calls.append("bounded"))
        monkeypatch.setattr(anm, "_refresh_pi_network", lambda app: calls.append("UNBOUNDED"))
        app = _make_app()
        app._pi_network_static_edit = True

        anm._cancel_static_edit(app)

        assert calls == ["bounded"]


class TestTheScreenEnumeratesInterfacesSparingly:
    """The rows are rebuilt on the frame loop - the clock that also drives
    marker state and every output - so what they read off the OS is held
    rather than re-walked on every tick."""

    @staticmethod
    def _spy(monkeypatch) -> list[int]:
        from openfollow.runtime import app_modes_network as mod

        calls = [0]

        def _enumerate() -> list[tuple[str, str]]:
            calls[0] += 1
            return [("eth0", "192.168.1.5"), ("wlan0", "169.254.8.31")]

        monkeypatch.setattr(mod, "list_iface_ipv4", _enumerate, raising=False)
        monkeypatch.setattr("openfollow.net_utils.list_iface_ipv4", _enumerate)
        return calls

    def test_a_build_enumerates_once_not_once_per_interface(self, monkeypatch) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        calls = self._spy(monkeypatch)

        app._pi_network_addr_ts = 0.0  # cold, as it is on entry
        anm.build_pi_network_rows(app)

        assert calls[0] == 1

    def test_a_later_build_reuses_the_held_enumeration(self, monkeypatch) -> None:
        """Rebuilding every frame is what makes this worth holding: without
        it the screen walks every NIC roughly 60 times a second for an
        address that changes on a human timescale."""
        app = _make_app()
        anm.enter_pi_network(app)
        calls = self._spy(monkeypatch)

        app._pi_network_addr_ts = 0.0
        anm.build_pi_network_rows(app)
        anm.build_pi_network_rows(app)
        anm.build_pi_network_rows(app)

        assert calls[0] == 1

    def test_a_finished_action_shows_its_result_without_waiting(self, monkeypatch) -> None:
        """Every change this screen makes lands through the snapshot apply, so
        that is what drops the held copy - an applied address must not be up
        to an interval late on the one screen an operator has left."""
        app = _make_app()
        anm.enter_pi_network(app)
        calls = self._spy(monkeypatch)

        app._pi_network_addr_ts = 0.0
        anm.build_pi_network_rows(app)
        assert calls[0] == 1

        anm._apply_pi_network_snapshot(app, anm._read_pi_network(app))
        anm.build_pi_network_rows(app)

        assert calls[0] == 2


class TestTheAdvisoryNeverBlanksTheScreen:
    """The screen is the last surface an operator has when the web UI is gone.

    Everything it reads off the running server is optional decoration on a
    page whose job is fixing reachability, so none of it may cost the URLs.
    """

    def test_a_raising_advisory_costs_the_notice_not_the_page(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})

        class _Boom:
            bind_host = "0.0.0.0"
            display_port = 80

            def get_web_bind_advisory(self) -> dict[str, str]:
                raise RuntimeError("no runtime")

        app = _make_app()
        app._web_server = _Boom()
        anm.enter_pi_network(app)

        assert "http://192.168.1.5" in _detail_labels(app, "eth0")
        assert _rows_by_kind(app, "notice") == []

    def test_a_server_without_the_advisory_is_tolerated(self, monkeypatch) -> None:
        """Boot and unit contexts hand over a partially wired server; the
        screen has to render from whatever is there."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._web_server = SimpleNamespace(bind_host="0.0.0.0", display_port=80)
        anm.enter_pi_network(app)

        assert "http://192.168.1.5" in _detail_labels(app, "eth0")

    def test_no_server_at_all_falls_back_to_the_configured_bind(self, monkeypatch) -> None:
        """Before ``init_web_server`` runs there is nothing to read, so the
        screen resolves what the server *would* bind rather than rendering
        blank."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._web_server = None
        anm.enter_pi_network(app)

        assert "http://192.168.1.5" in _detail_labels(app, "eth0")


class TestTheDpadCursorIsVisibleBeforeItChangesAnything:
    """Navigation has to pad the buffer, not the first digit change.

    The cursor can only sit under a character once the value is in grid form.
    Padding on the first *edit* instead means the operator navigates blind and
    meets the cursor for the first time on a digit they have already altered.
    """

    def _editing(self, value: str = "192.168.1.50"):
        app = _make_app()
        anm.enter_pi_network(app)
        _confirm_key(app, "static")
        anm.enter_pi_network_field_edit(app, "address")
        app._pi_network_field_value = value
        return app

    def test_one_move_puts_the_value_in_grid_form(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = self._editing()
        assert ipv4_digit_grid.is_grid_form(app._pi_network_field_value) is False

        anm._move_field_digit_cursor(app, +1)

        assert ipv4_digit_grid.is_grid_form(app._pi_network_field_value) is True

    def test_moving_changes_no_digit(self, monkeypatch) -> None:
        """Padding is not editing: the octets must read the same afterwards."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = self._editing()

        for _ in range(5):
            anm._move_field_digit_cursor(app, +1)

        assert ipv4_digit_grid.strip_padding(app._pi_network_field_value) == "192.168.1.50"

    def test_a_navigated_value_still_commits(self, monkeypatch) -> None:
        """Padding is display-only: it must come back off before anything
        parses the value, or ``ipaddress`` rejects the leading zeros."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = self._editing()
        anm._move_field_digit_cursor(app, +1)

        anm.confirm_pi_network_field_edit(app)

        assert app._pi_network_pending_config.address == "192.168.1.50"
        assert app._pi_network_banner == ""

    def test_the_cursor_lands_on_the_digit_it_names(self, monkeypatch) -> None:
        """Checked in the third octet, past the first zero-padded one.

        In the leading octets the padded and unpadded strings happen to agree
        character for character, so an unpadded buffer would pass there by
        coincidence - the mapping only diverges once a short octet has been
        widened.
        """
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = self._editing()

        for _ in range(8):  # into the third octet, which seeds as a single "1"
            anm._move_field_digit_cursor(app, +1)

        value = app._pi_network_field_value
        offset = ipv4_digit_grid.caret_offset(app._pi_network_field_digit_index)
        assert value == "192.168.001.050"
        assert value[offset] == "1", "the cursor is not under the digit it reports"


class TestAStaleBindIsNamedRatherThanLeftLookingDead:
    def test_a_bind_no_interface_has_any_more_is_called_out(self, monkeypatch) -> None:
        """The socket is fixed for the life of the process, so a DHCP lease
        that moves under a pinned web UI leaves it answering nowhere. Reporting
        only "served at X" would read as working."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.77"})  # lease moved
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")  # opened on the old one
        anm.enter_pi_network(app)

        notices = [str(r["label"]) for r in _rows_by_kind(app, "notice")]
        assert any("no interface has any more" in n and "192.168.1.5" in n for n in notices)
        assert any("restart" in n for n in notices), "the operator was not told what fixes it"

    def test_a_live_restricted_bind_is_not_called_stale(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)

        notices = [str(r["label"]) for r in _rows_by_kind(app, "notice")]
        assert any("served only at 192.168.1.5" in n for n in notices)
        assert not any("no interface has" in n for n in notices)


def _notice_levels(app) -> dict[str, str]:
    return {str(r["label"]): str(r.get("level", "")) for r in _rows_by_kind(app, "notice")}


def _pill_levels(app) -> dict[str, str]:
    return {
        str(r.get("label")): str(r.get("pill_level", ""))
        for r in anm.build_pi_network_rows(app)
        if str(r.get("key", "")).startswith(anm._IFACE_ROW_PREFIX)
    }


class TestEachReachabilityStateHasItsLevel:
    """The level is the consequence: error where the station cannot be reached
    until someone acts, caution where it works with a limitation, info for a
    fact. An adapter with no address is neutral - nobody may have plugged it in."""

    def test_a_fallback_is_an_error_and_no_address_is_neutral(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "169.254.7.7", "wlan0": ""})
        app = _make_app()
        anm.enter_pi_network(app)
        assert _pill_levels(app) == {"eth0": "error", "wlan0": ""}

    def test_how_an_address_was_come_by_is_neutral(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        assert (_list_pills(app)["eth0"], _pill_levels(app)["eth0"]) == ("DHCP", "")

    def test_a_pill_for_an_interface_the_web_ui_is_not_on_is_info(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5", "wlan0": "172.16.4.20"})
        app = _make_app()
        app._config.web_bind_iface = "wlan0"
        app._web_server = _FakeWebServer(bind_host="172.16.4.20")
        anm.enter_pi_network(app)
        assert _pill_levels(app)["eth0"] == "info"

    def test_a_restricted_web_ui_is_a_fact(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        assert list(_notice_levels(app).values()) == ["info"]

    def test_a_bind_no_interface_has_is_an_error(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.77"})
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        assert list(_notice_levels(app).values()) == ["error"]

    def test_a_pin_that_missed_is_a_caution(self, monkeypatch) -> None:
        """It still answers everywhere; what is missing is the isolation the pin asked for."""
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        app._config.web_bind_iface = "eth_gone"
        app._web_server = _FakeWebServer(bind_host="0.0.0.0", banner="Web UI is pinned to 'eth_gone'.")
        anm.enter_pi_network(app)
        assert _notice_levels(app) == {"Web UI is pinned to 'eth_gone'.": "caution"}

    def test_a_link_local_fallback_is_an_error_on_its_own_screen(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "169.254.8.31"})
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        assert list(_notice_levels(app).values()) == ["error"]

    @pytest.mark.parametrize(
        ("method", "read", "pill", "says"),
        [
            ("DHCP", True, "fallback", "No DHCP server answered"),
            ("STATIC", True, "link-local", "is set to"),
            ("DHCP", False, "link-local", "has the link-local address"),
        ],
        ids=["dhcp-gave-itself-one", "set-by-hand", "method-never-read"],
    )
    def test_only_dhcp_is_blamed_for_a_link_local_address(
        self, monkeypatch, method: str, read: bool, pill: str, says: str
    ) -> None:
        """A 169.254 address an operator typed in is theirs. Calling it a
        fallback, and blaming a missing DHCP server, sends them looking for a
        fault that is not there. It is still an error: other machines will not
        reach the station at it."""
        from openfollow.network.adapter import Ipv4Method

        _patch_ifaces(monkeypatch, {"eth0": "169.254.7.7"})
        adapter = _FakeAdapter()
        adapter.method = getattr(Ipv4Method, method)
        adapter.reports_ipv4_method = lambda: read
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        assert (_list_pills(app)["eth0"], _pill_levels(app)["eth0"]) == (pill, "error")
        _open_iface(app, "eth0")
        (notice,) = _notice_levels(app)
        assert says in notice
        assert "169.254.7.7" in notice

    def test_a_read_only_host_is_a_fact(self, monkeypatch) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app(_FakeAdapter(writable=False))
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        assert list(_notice_levels(app).values()) == ["info"]


class TestAResultLineBelongsToItsInterface:
    def test_leaving_an_interface_takes_its_result_line_with_it(self, monkeypatch) -> None:
        """The line reports an action on that interface; left on the list it
        reads as a fault of the list."""
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _make_app()
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC, address="192.168.1.50", prefix=24, router="10.0.0.1"
        )
        anm._apply_pi_network(app)
        assert "Router" in app._pi_network_banner

        anm._leave_pi_network_level(app)
        assert app._pi_network_open_iface == ""
        assert app._pi_network_banner == ""


class TestTheResultLineCarriesItsLevel:
    def _apply(self, result) -> SimpleNamespace:  # noqa: ANN001
        from openfollow.network.adapter import Ipv4Config, Ipv4Method

        adapter = _FakeAdapter()
        adapter.apply_result = result
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC, address="10.0.0.5", prefix=24)
        anm._apply_pi_network(app)
        assert app._pi_network_banner_level == "info"  # in progress
        app._pi_network_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        return app

    def test_an_apply_that_worked_is_a_success(self) -> None:
        from openfollow.network.adapter import ApplyResult

        assert self._apply(ApplyResult(ok=True, message="ok"))._pi_network_banner_level == "success"

    def test_an_apply_that_worked_with_warnings_is_a_caution(self) -> None:
        from openfollow.network.adapter import ApplyResult

        app = self._apply(ApplyResult(ok=True, message="ok", partial_failures=("warn-1",)))
        assert app._pi_network_banner_level == "caution"

    def test_an_apply_that_failed_is_an_error(self) -> None:
        from openfollow.network.adapter import ApplyResult

        assert self._apply(ApplyResult(ok=False, message="refused"))._pi_network_banner_level == "error"

    def test_an_invalid_entry_is_an_error(self) -> None:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = None
        anm._apply_pi_network(app)
        assert (app._pi_network_banner, app._pi_network_banner_level) == ("No network adapter available.", "error")

    def test_a_slow_read_is_reported_as_info(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app = _make_app()
        monkeypatch.setattr(anm, "_ENTRY_READ_BUDGET_S", 0.05)
        block = threading.Event()
        monkeypatch.setattr(anm, "_read_pi_network", lambda _app: block.wait(1.0) and None)
        anm._refresh_pi_network_bounded(app)
        block.set()
        assert app._pi_network_banner_level == "info"

    @pytest.mark.parametrize(("saved", "level"), [(True, "info"), (False, "error")])
    def test_the_unpin_escape(self, monkeypatch, saved: bool, level: str) -> None:
        _patch_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda app, *names, **_kw: saved)
        app = _make_app()
        app._config.web_bind_iface = "eth0"
        app._web_server = _FakeWebServer(bind_host="192.168.1.5")
        anm.enter_pi_network(app)
        _confirm_key(app, "web_unpin")
        assert app._pi_network_banner_level == level


class TestEmptyFieldsOpenWithDigits:
    """An empty Router used to open blank, with nothing to edit until a d-pad
    press; it opens as 0.0.0.0, which means no router."""

    @staticmethod
    def _static(router: str | None = None) -> SimpleNamespace:
        app = _make_app()
        anm.enter_pi_network(app)
        app._pi_network_pending_config = Ipv4Config(
            method=Ipv4Method.STATIC, address="192.0.2.50", prefix=24, router=router
        )
        return app

    def test_an_empty_router_opens_as_zeros_ready_for_the_d_pad(self) -> None:
        app = self._static()
        anm.enter_pi_network_field_edit(app, "router")
        assert app._pi_network_field_value == "000.000.000.000"
        assert ipv4_digit_grid.is_grid_form(app._pi_network_field_value)

    def test_a_router_left_at_zeros_means_no_router_and_applies(self) -> None:
        adapter = _FakeAdapter()
        app = _make_app(adapter)
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC, address="192.0.2.50", prefix=24)
        anm.enter_pi_network_field_edit(app, "router")
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.router is None
        anm._apply_pi_network(app)
        app._pi_network_worker.join(timeout=2.0)
        anm.drain_pi_network_worker(app)
        assert adapter.apply_calls[-1][1].router is None
        assert app._pi_network_banner == "eth0 is now static at 192.0.2.50/24."

    def test_a_typed_zero_router_also_means_no_router(self) -> None:
        app = self._static(router="192.0.2.1")
        anm.enter_pi_network_field_edit(app, "router")
        app._pi_network_field_value = "0.0.0.0"
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.router is None

    def test_an_existing_router_opens_as_itself(self) -> None:
        app = self._static(router="192.0.2.1")
        anm.enter_pi_network_field_edit(app, "router")
        assert app._pi_network_field_value == "192.0.2.1"
        anm.handle_pi_network_field_edit_key(app, "0")
        assert app._pi_network_field_value == "192.0.2.10"

    @pytest.mark.parametrize("field", ["router", "prefix"])
    def test_the_first_key_typed_replaces_the_opening_digits(self, field: str) -> None:
        app = self._static()
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC, address="192.0.2.50")
        anm.enter_pi_network_field_edit(app, field)
        anm.handle_pi_network_field_edit_key(app, "1")
        anm.handle_pi_network_field_edit_key(app, "0")
        assert app._pi_network_field_value == "10"

    def test_backspace_clears_the_opening_digits_at_once(self) -> None:
        app = self._static()
        anm.enter_pi_network_field_edit(app, "router")
        anm.handle_pi_network_field_edit_key(app, "Backspace")
        assert app._pi_network_field_value == ""

    def test_once_the_d_pad_edits_them_the_digits_are_the_operators(self) -> None:
        app = self._static()
        anm.enter_pi_network_field_edit(app, "router")
        anm._bump_field_digit(app, 1)
        assert app._pi_network_field_value == "100.000.000.000"
        anm.handle_pi_network_field_edit_key(app, "Backspace")
        assert app._pi_network_field_value == "100.000.000.00"

    def test_moving_the_cursor_also_adopts_the_digits(self) -> None:
        app = self._static()
        anm.enter_pi_network_field_edit(app, "router")
        anm._move_field_digit_cursor(app, 1)
        anm.handle_pi_network_field_edit_key(app, "1")
        assert app._pi_network_field_value == "000.000.000.0001"

    def test_an_empty_address_still_opens_empty(self) -> None:
        """0.0.0.0 would pass as an address without anyone noticing."""
        app = self._static()
        app._pi_network_pending_config = Ipv4Config(method=Ipv4Method.STATIC)
        anm.enter_pi_network_field_edit(app, "address")
        assert app._pi_network_field_value == ""


class TestAdaptersByLabel:
    """The station screen says which adapter each name is: label first, the
    unplugged labelled ones listed, and an interface's own screen names the
    hardware behind it."""

    @staticmethod
    def _labelled(labels: dict[str, str]) -> SimpleNamespace:
        app = _make_app()
        app._config.interface_labels = labels
        anm.enter_pi_network(app)
        return app

    def test_a_labelled_interface_reads_label_then_name(self) -> None:
        app = self._labelled({"eth0": "Production"})
        rows = {r["key"]: r for r in anm.build_pi_network_rows(app) if r.get("key")}
        assert rows["iface:eth0"]["label"] == "Production (eth0)"
        assert rows["iface:wlan0"]["label"] == "wlan0"

    def test_an_unplugged_labelled_adapter_is_listed_with_nothing_to_open(self) -> None:
        app = self._labelled({"enx00e04c68a1f2": "Lighting backup", "eth0": "Production"})
        rows = anm.build_pi_network_rows(app)
        absent = next(r for r in rows if r.get("key") == "absent:enx00e04c68a1f2")
        assert absent == {
            "kind": "display",
            "key": "absent:enx00e04c68a1f2",
            "label": "Lighting backup (enx00e04c68a1f2)",
            "value": "",
            "pill": "not connected",
            "pill_level": "",
        }
        # Listed under the present ones, and the cursor never lands on it.
        keys = [r.get("key") for r in rows]
        assert keys.index("absent:enx00e04c68a1f2") == keys.index("iface:wlan0") + 1
        assert "absent:eth0" not in keys
        for _ in range(len(rows) * 2):
            anm._pi_network_move(app, 1)
            assert rows[app._pi_network_index].get("key") != "absent:enx00e04c68a1f2"

    def test_an_unplugged_adapter_with_saved_settings_is_listed_labelled_or_not(self) -> None:
        """The same adapters the web card keeps: each VLAN under its parent, a static one with its address."""

        class _Saved(_FakeAdapter):
            def read_network(self):
                return replace(
                    super().read_network(),
                    saved=(
                        SavedInterface("enx0011223344.2", Ipv4Config(Ipv4Method.DHCP), "enx001122334455", 2),
                        SavedInterface("enx001122334455", Ipv4Config(Ipv4Method.STATIC, "192.0.2.5", 24)),
                    ),
                )

        app = _make_app(_Saved())
        app._config.interface_labels = {"enx001122334455": "Lighting", "enx00e04c68a1f2": "Spare"}
        anm.enter_pi_network(app)
        rows = anm.build_pi_network_rows(app)
        absent = [
            (r["key"], r["label"], r["value"], r["pill"]) for r in rows if str(r.get("key")).startswith("absent:")
        ]
        assert absent == [
            ("absent:enx001122334455", "Lighting (enx001122334455)", "192.0.2.5", "not connected"),
            ("absent:enx0011223344.2", "enx0011223344.2", "", "not connected"),
            ("absent:enx00e04c68a1f2", "Spare (enx00e04c68a1f2)", "", "not connected"),
        ]

    def test_a_saved_interface_that_is_present_is_not_listed_twice(self) -> None:
        class _Saved(_FakeAdapter):
            def read_network(self):
                return replace(super().read_network(), saved=(SavedInterface("eth0", Ipv4Config(Ipv4Method.DHCP)),))

        app = _make_app(_Saved())
        anm.enter_pi_network(app)
        assert "absent:eth0" not in [r.get("key") for r in anm.build_pi_network_rows(app)]

    def test_an_interface_screen_names_its_adapter(self, tmp_path) -> None:
        from openfollow import net_adapters

        base = tmp_path / "class" / "net" / "eth0"
        base.mkdir(parents=True)
        (base / "ifindex").write_text("2\n")
        (base / "address").write_text("88:a2:9e:df:04:e3\n")
        (tmp_path / "devices" / "platform" / "1f00100000.ethernet").mkdir(parents=True)
        (base / "device").symlink_to(tmp_path / "devices" / "platform" / "1f00100000.ethernet")
        net_adapters.set_reader(net_adapters.AdapterReader(sysfs_root=tmp_path, platform="linux"))
        app = self._labelled({})
        _open_iface(app, "eth0")
        rows = anm.build_pi_network_rows(app)
        keys = [r.get("key") or r["label"] for r in rows]
        start = keys.index("Adapter")
        assert rows[start + 1 : start + 3] == [
            {"kind": "display", "key": "adapter_port", "label": "Port", "value": "Built-in Ethernet"},
            {"kind": "display", "key": "adapter_mac", "label": "MAC address", "value": "88:a2:9e:df:04:e3"},
        ]
        # Before the actions, so it is read with the address, not after them.
        assert start < keys.index("Change this interface")

    def test_rows_built_every_frame_never_read_an_adapter(self) -> None:
        """Describing one can run ``ip`` or ``networksetup``; the rows are rebuilt
        on the frame clock, so it happens with the snapshot read, off-thread."""
        from openfollow import net_adapters

        reads: list[str] = []

        class _Counting(net_adapters.AdapterReader):
            def read(self, name: str) -> net_adapters.Adapter:
                reads.append(name)
                return net_adapters.Adapter(name, port="Built-in Ethernet")

        net_adapters.set_reader(_Counting())
        app = self._labelled({})
        _open_iface(app, "eth0")
        read_at_entry = len(reads)
        assert read_at_entry >= 1
        for _ in range(5):
            assert "Built-in Ethernet" in [r.get("value") for r in anm.build_pi_network_rows(app)]
        assert len(reads) == read_at_entry

    def test_an_adapter_nothing_is_known_about_adds_no_section(self) -> None:
        app = self._labelled({})
        _open_iface(app, "wlan0")
        assert "Adapter" not in [r["label"] for r in anm.build_pi_network_rows(app)]


# --------------------------------------------------------------------------- #
# Simple network mode: one screen for the station interface
# --------------------------------------------------------------------------- #


def _simple_app(monkeypatch, tmp_path, *, station: str = "", auto: str = "eth0", adapter=None) -> SimpleNamespace:
    from openfollow.configuration import AppConfig, save_config

    monkeypatch.setattr(anm, "auto_station_iface", lambda: auto)

    def _addresses(app_: SimpleNamespace) -> list[tuple[str, str]]:
        # Like the real one: the kernel's addresses, for the interfaces the backend lists.
        app_._pi_network_addr_cache = {"eth0": "192.168.1.50"}
        listed = [str(i.name) for i in getattr(app_, "_pi_network_interfaces", [])]
        return [(name, app_._pi_network_addr_cache.get(name, "")) for name in listed]

    monkeypatch.setattr(anm, "_iface_addresses", _addresses)
    app = _make_app(adapter)
    app._config.network_mode = "simple"
    app._config.psn_source_iface = station
    app._config.station_fqdn = ""
    app._config.interface_labels = {"eth0": "Show LAN"}
    app._config_path = str(tmp_path / "config.toml")
    save_config(AppConfig(psn_source_iface=station), app._config_path)
    app._reloads = 0
    # Polled once a second like the real check, and just polled.
    app._last_config_check = 1e9

    app._reload_applies = True

    def _check_config_reload() -> None:
        from openfollow.configuration import load_config

        if app._last_config_check < 1.0:
            app._reloads += 1
            if app._reload_applies:
                app._config.psn_source_iface = load_config(app._config_path).psn_source_iface

    app._check_config_reload = _check_config_reload
    app._events = []
    app._settle_osc_settings = lambda: app._events.append(("settle", app._reloads))
    anm.enter_pi_network(app)
    return app


def _stall_reads(monkeypatch) -> threading.Event:
    """Every network read blocks until the returned event is set, and the screen waits for none."""
    gate = threading.Event()
    real = anm._read_pi_network

    def _slow(app):
        gate.wait(5)
        return real(app)

    monkeypatch.setattr(anm, "_read_pi_network", _slow)
    monkeypatch.setattr(anm, "_ENTRY_READ_BUDGET_S", 0.0)
    return gate


def _keys(app: SimpleNamespace) -> list[str]:
    return [str(row.get("key")) for row in anm.build_pi_network_rows(app) if row.get("key")]


def _row(app: SimpleNamespace, key: str) -> dict:
    return next(row for row in anm.build_pi_network_rows(app) if row.get("key") == key)


class TestTheSimpleScreen:
    def test_it_is_one_screen_for_the_station_interface(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        assert _keys(app) == [
            "web_host",
            "interface",
            "method",
            "address",
            "prefix",
            "router",
            "lease",
            "dns_1",
            "dns_2",
            "dns_3",
            "apply",
            "renew",
        ]

    def test_automatic_names_what_it_resolved_to(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        assert _row(app, "interface")["value"] == "Automatic (Show LAN (eth0))"
        assert app._pi_network_active_iface == "eth0"

    def test_configure_reads_unknown_where_the_backend_never_read_the_method(self, monkeypatch, tmp_path) -> None:
        class _Assumed(_FakeAdapter):
            def reports_ipv4_method(self) -> bool:
                return False

        assumed = _simple_app(monkeypatch, tmp_path, adapter=_Assumed(writable=False))
        read = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        assert (_row(assumed, "method")["value"], _row(read, "method")["value"]) == ("Unknown", "DHCP")

    def test_automatic_that_resolves_nowhere_says_only_automatic(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, auto="")
        assert _row(app, "interface")["value"] == "Automatic"

    def test_a_pinned_interface_the_backend_does_not_manage_is_not_called_unplugged(
        self, monkeypatch, tmp_path
    ) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="br0")

        def _addresses(app_: SimpleNamespace) -> list[tuple[str, str]]:
            # The kernel has br0 up; the network backend does not list it.
            app_._pi_network_addr_cache = {"eth0": "192.168.1.50", "br0": "198.51.100.2"}
            return [("eth0", "192.168.1.50"), ("wlan0", "")]

        monkeypatch.setattr(anm, "_iface_addresses", _addresses)
        app._config.interface_labels = {"br0": "Bridge"}
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert "Bridge (br0)'s addressing is not managed here." in labels
        assert "Bridge (br0) is not connected." not in labels
        assert "apply" not in _keys(app)

    def test_a_station_interface_that_is_gone_edits_nothing_in_its_place(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="eth9")
        assert app._pi_network_active_iface == "eth9"
        assert _row(app, "interface")["value"] == "eth9"
        app._config.interface_labels = {"eth9": "Old"}
        assert any(row.get("label") == "Old (eth9) is not connected." for row in anm.build_pi_network_rows(app))
        assert _row(app, "method")["kind"] == "display"
        assert "apply" not in _keys(app) and "renew" not in _keys(app)

    def test_automatic_with_nothing_resolved_never_edits_a_leftover_interface(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, auto="")
        app._pi_network_active_iface = "wlan0"
        anm._refresh_pi_network(app)
        assert app._pi_network_active_iface == "eth0"

    def test_a_web_ui_served_at_one_address_says_so(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        app._web_server = _FakeWebServer(bind_host="192.168.1.50")
        labels = [row.get("label") for row in anm.build_pi_network_rows(app) if row.get("kind") == "notice"]
        assert "Web UI is served only at 192.168.1.50" in labels

    def test_the_ipv4_heading_names_the_interface_it_edits(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, auto="")
        headers = [row.get("label") for row in anm.build_pi_network_rows(app) if row.get("kind") == "header"]
        assert "IPv4 \u2013 Show LAN (eth0)" in headers

    def test_an_empty_reading_leaves_nothing_of_an_earlier_visit(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        assert app._pi_network_active_iface == "eth0"
        anm.exit_pi_network(app)
        adapter._interfaces = []
        anm.enter_pi_network(app)
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert "This station has no network interface." in labels
        assert "IPv4" in labels

    def test_a_reentry_read_that_overruns_leaves_nothing_to_apply(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        anm.exit_pi_network(app)
        gate = _stall_reads(monkeypatch)
        anm.enter_pi_network(app)
        gate.set()
        assert app._pi_network_pending_config is None
        assert "apply" not in _keys(app)
        # Still being read: no notice claims the interface is gone or changed, and nothing of the last one shows.
        notices = [row for row in anm.build_pi_network_rows(app) if row.get("kind") == "notice"]
        assert notices == []
        assert _row(app, "interface")["pill"] == ""
        assert "IPv4" in [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert app._pi_network_banner == "Querying network status…"

    def test_a_slow_first_read_is_not_reported_as_no_interface(self, monkeypatch, tmp_path) -> None:
        gate = threading.Event()
        monkeypatch.setattr(anm, "_ENTRY_READ_BUDGET_S", 0.0)
        real = anm._read_pi_network
        monkeypatch.setattr(anm, "_read_pi_network", lambda app: (gate.wait(5), real(app))[1])
        app = _simple_app(monkeypatch, tmp_path)
        gate.set()
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert "This station has no network interface." not in labels
        assert "apply" not in _keys(app)

    def test_a_lease_with_more_servers_than_shown_still_applies(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        four = ("192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4")
        real = adapter.get_state

        def _four_servers(iface: str):
            state = real(iface)
            return replace(state, ipv4=replace(state.ipv4, dns=four), lease=replace(state.lease, dns=four))

        adapter.get_state = _four_servers  # type: ignore[method-assign]
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        assert app._pi_network_pending_config.dns == four[:3]
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        # Still the lease's own: none pinned.
        assert adapter.apply_calls[0][1].dns == ()

    @pytest.mark.parametrize(
        ("platform", "notice"),
        [
            ("darwin", "This Mac's addressing is set in System Settings \u203a Network."),
            ("linux", "This station's addressing cannot be changed from here."),
        ],
    )
    def test_a_read_only_station_says_where_its_addressing_is_changed(
        self, monkeypatch, tmp_path, platform: str, notice: str
    ) -> None:
        app = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        monkeypatch.setattr(anm.sys, "platform", platform)
        assert notice in [row.get("label") for row in anm.build_pi_network_rows(app)]

    def test_without_a_network_backend_the_traffic_interface_is_still_named(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(anm.sys, "platform", "linux")
        app = _simple_app(monkeypatch, tmp_path)
        app._runtime_services.network_adapter = None
        anm.exit_pi_network(app)
        anm.enter_pi_network(app)
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert "This station has no network interface." not in labels
        assert _row(app, "interface")["value"] == "Automatic (Show LAN (eth0))"
        assert "This station's addressing cannot be changed from here." in labels
        _confirm_key(app, "interface")
        assert "pick:eth0" in _keys(app)

    def test_a_station_with_no_interface_says_so(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        adapter._interfaces = []
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        assert any(
            row.get("label") == "This station has no network interface." for row in anm.build_pi_network_rows(app)
        )

    def test_a_named_interface_is_the_one_loaded(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="wlan0")
        assert _row(app, "interface")["value"] == "wlan0"
        assert app._pi_network_active_iface == "wlan0"
        assert _row(app, "interface")["pill"] == "no address"

    def test_a_labelled_interface_is_named_by_its_label(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="eth0")
        assert _row(app, "interface")["value"] == "Show LAN (eth0)"
        _confirm_key(app, "interface")
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert labels[2:] == ["Show LAN (eth0)", "wlan0"]

    def test_the_lease_reads_as_the_web_card_shows_it(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        state = app._pi_network_state_cache
        app._pi_network_state_cache = replace(state, lease=replace(state.lease, lease_seconds_remaining=12494 * 60))
        assert _row(app, "lease")["value"] == "8d 16h"

    def test_the_cursor_opens_on_the_interface(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        assert anm.build_pi_network_rows(app)[app._pi_network_index]["key"] == "interface"

    def test_a_read_only_host_offers_no_change(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        assert _row(app, "method")["kind"] == "display"
        assert _row(app, "dns_1")["kind"] == "display"
        assert "apply" not in _keys(app)
        assert any(row.get("kind") == "notice" for row in anm.build_pi_network_rows(app))

    def test_a_web_bind_address_keeps_the_lockout_escape(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr("openfollow.runtime.app_modes._persist_config", lambda _app, *_names, **_kw: True)
        app = _simple_app(monkeypatch, tmp_path)
        assert "web_unpin" not in _keys(app)
        app._config.web_bind = "192.168.1.50"
        app._web_server = _FakeWebServer(bind_host="192.168.1.50")
        _confirm_key(app, "web_unpin")
        assert app._config.web_bind == ""
        assert app._restart_requests == 1

    @pytest.mark.parametrize(
        ("method", "read", "pill"),
        [
            (Ipv4Method.DHCP, True, "fallback"),
            (Ipv4Method.STATIC, True, "link-local"),
            (Ipv4Method.DHCP, False, "link-local"),
        ],
    )
    def test_a_link_local_address_is_called_out(self, monkeypatch, tmp_path, method, read, pill) -> None:
        adapter = _FakeAdapter()
        adapter.method = method
        adapter.reports_ipv4_method = lambda: read
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        monkeypatch.setattr(anm, "_iface_addresses", lambda _app: [("eth0", "169.254.7.7")])
        assert (_row(app, "interface")["pill"], _row(app, "interface")["pill_level"]) == (pill, "error")
        notices = [row for row in anm.build_pi_network_rows(app) if row.get("kind") == "notice"]
        assert str(notices[0]["label"]).startswith("Show LAN (eth0) has the link-local address 169.254.7.7.")

    def test_dhcp_name_problems_and_a_missing_host_are_shown_as_they_are(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        monkeypatch.setattr(anm, "_web_ui_host", lambda _app: "")
        monkeypatch.setattr(anm, "_fqdn_problems", lambda _app: ["wlan0 does not send it"])
        rows = anm.build_pi_network_rows(app)
        assert "web_host" not in _keys(app)
        assert rows[1]["label"] == "DHCP: wlan0 does not send it"

    def test_an_fqdn_can_be_removed_here(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        app._config.station_fqdn = "of-1.stage.example.com"
        assert _row(app, "fqdn_remove")["label"] == "Remove FQDN (interrupts network traffic)"

    def test_a_mac_offers_no_removal_of_the_name_it_gives_itself(self, monkeypatch, tmp_path) -> None:
        import socket

        from openfollow import station_fqdn

        app = _simple_app(monkeypatch, tmp_path)
        app._config.station_fqdn = "of-1.stage.example.com"
        monkeypatch.setattr(station_fqdn, "macos_owns_fqdn", lambda: True)
        monkeypatch.setattr(socket, "gethostname", lambda: "studio-mac.venue.example")
        assert "fqdn_remove" not in _keys(app)
        assert _row(app, "web_host")["label"] == "http://studio-mac.venue.example"


class TestTheSimpleInterfacePicker:
    def test_it_lists_automatic_then_every_interface(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "interface")
        assert _keys(app) == ["pick:", "pick:eth0", "pick:wlan0"]
        assert _row(app, "pick:")["pill"] == "current"
        assert _row(app, "pick:")["value"] == "now Show LAN (eth0) – 192.168.1.50"
        assert anm.build_pi_network_rows(app)[app._pi_network_index]["key"] == "pick:"

    def test_a_pinned_interface_that_is_gone_is_still_listed_as_current(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="eth9")
        _confirm_key(app, "interface")
        assert _row(app, "pick:eth9")["pill"] == "current"

    def test_choosing_an_interface_saves_it_and_applies_it_now(self, monkeypatch, tmp_path) -> None:
        from openfollow.configuration import load_config

        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        assert load_config(app._config_path).psn_source_iface == "wlan0"
        assert app._reloads == 1
        # The OSC settings held live are put back right after that reload, before a frame runs.
        assert app._events == [("settle", 1)]
        assert app._config.psn_source_iface == "wlan0"
        assert app._pi_network_active_iface == "wlan0"
        assert app._pi_network_picker == ""
        # wlan0 has no address: every plane fails closed, so this is no success.
        assert app._pi_network_banner_level == "caution"
        assert "no address" in app._pi_network_banner
        assert anm.build_pi_network_rows(app)[app._pi_network_index]["key"] == "interface"

    def test_a_pick_the_reload_did_not_apply_is_not_reported_as_done(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        app._reload_applies = False
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        assert app._pi_network_banner_level == "caution"
        # Still read for eth0, so nothing on the screen edits wlan0 with eth0's values.
        assert app._pi_network_active_iface == "eth0"

    def test_a_read_that_overruns_leaves_nothing_to_apply(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        gate = _stall_reads(monkeypatch)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        gate.set()
        assert app._pi_network_pending_config is None
        assert "apply" not in _keys(app)

    def test_a_change_made_elsewhere_while_open_locks_the_fields(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        app._config.psn_source_iface = "wlan0"
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert "The network settings changed. Close and reopen this screen." in labels
        assert "apply" not in _keys(app)

    def test_choosing_an_interface_with_an_address_reports_success(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:eth0")
        assert app._pi_network_banner_level == "success"
        assert app._pi_network_banner == "All traffic now uses Show LAN (eth0)."

    def test_the_automatic_row_names_where_traffic_would_go_while_pinned(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="wlan0")
        _confirm_key(app, "interface")
        assert _row(app, "pick:")["value"] == "now Show LAN (eth0) \u2013 192.168.1.50"

    def test_choosing_automatic_clears_the_pin(self, monkeypatch, tmp_path) -> None:
        from openfollow.configuration import load_config

        app = _simple_app(monkeypatch, tmp_path, station="eth0")
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:")
        assert load_config(app._config_path).psn_source_iface == ""

    def test_choosing_the_current_one_writes_nothing(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, station="eth0")
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:eth0")
        assert app._reloads == 0

    def test_a_missing_config_file_is_never_replaced_by_defaults(self, monkeypatch, tmp_path) -> None:
        import os

        app = _simple_app(monkeypatch, tmp_path)
        os.remove(app._config_path)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        assert not os.path.exists(app._config_path)
        assert app._reloads == 0
        assert app._pi_network_banner_level == "error"

    def test_a_config_file_that_vanished_after_a_check_is_never_replaced_by_defaults(
        self, monkeypatch, tmp_path
    ) -> None:
        import os

        app = _simple_app(monkeypatch, tmp_path)
        os.remove(app._config_path)
        monkeypatch.setattr(os.path, "exists", lambda _p: True)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        monkeypatch.undo()
        assert not os.path.exists(app._config_path)
        assert app._pi_network_banner_level == "error"

    @pytest.mark.parametrize(
        ("content", "why"),
        [
            (b"", "The settings file is empty. Restart OpenFollow to start again with default settings"),
            (
                b"grid = 5\n",
                "The settings file could not be read. Import a settings file or restore a backup to replace it",
            ),
        ],
        ids=["empty", "not-a-config"],
    )
    def test_a_save_refused_by_the_settings_file_says_why(self, monkeypatch, tmp_path, content, why) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        with open(app._config_path, "wb") as f:
            f.write(content)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        assert app._pi_network_banner == f"Could not save - the interface is unchanged. {why}, then pick it again."
        assert app._pi_network_banner_level == "error"

    def test_a_failed_save_says_so_and_moves_nothing(self, monkeypatch, tmp_path) -> None:
        import openfollow.configuration as configuration

        app = _simple_app(monkeypatch, tmp_path)

        def _fail(*_args, **_kwargs):
            raise OSError("read-only file system")

        monkeypatch.setattr(configuration, "save_config", _fail)
        _confirm_key(app, "interface")
        _confirm_key(app, "pick:wlan0")
        assert app._reloads == 0
        assert app._pi_network_banner_level == "error"

    def test_cancel_closes_the_picker_before_the_screen(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "interface")
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_active is True
        assert anm.build_pi_network_rows(app)[app._pi_network_index]["key"] == "interface"
        anm.handle_pi_network_key(app, "Escape")
        assert app._pi_network_active is False


class TestTheSimpleMethodAndDns:
    def test_static_makes_every_address_field_editable(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        assert _row(app, "address")["kind"] == "display"
        _confirm_key(app, "method")
        _confirm_key(app, "method:static")
        assert [_row(app, key)["kind"] for key in ("address", "prefix", "router")] == ["text"] * 3
        # Still on DHCP until applied: its lease and Renew stay.
        assert "renew" in _keys(app) and "lease" in _keys(app)

    def test_a_static_interface_offers_no_renew_whatever_is_picked(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        adapter.method = Ipv4Method.STATIC
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, "method")
        _confirm_key(app, "method:dhcp")
        assert "renew" not in _keys(app) and "lease" not in _keys(app)

    def test_an_automatic_interface_this_screen_does_not_manage_is_not_edited(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path, auto="docker0")
        assert app._pi_network_active_iface == "docker0"
        labels = [row.get("label") for row in anm.build_pi_network_rows(app)]
        assert "docker0's addressing is not managed here." in labels
        assert "apply" not in _keys(app)

    def test_dhcp_with_a_manual_address_owns_only_the_address(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "method")
        _confirm_key(app, "method:dhcp_manual")
        assert [_row(app, key)["kind"] for key in ("address", "prefix", "router")] == ["text", "display", "display"]
        assert app._pi_network_pending_config.prefix is None

    def test_back_to_dhcp_drops_the_address_and_keeps_dns(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "method")
        _confirm_key(app, "method:static")
        _confirm_key(app, "method")
        _confirm_key(app, "method:dhcp")
        pending = app._pi_network_pending_config
        assert (pending.method, pending.address, pending.dns) == (Ipv4Method.DHCP, None, ("8.8.8.8",))

    def test_an_unknown_method_changes_nothing(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        before = app._pi_network_pending_config
        anm._pick_method(app, "pppoe")
        assert app._pi_network_pending_config == before

    @pytest.mark.parametrize(
        ("field", "typed", "expected"),
        [
            ("dns_1", "192.0.2.53", ("192.0.2.53",)),
            ("dns_2", "192.0.2.53", ("8.8.8.8", "192.0.2.53")),
            # An apply refuses an empty server, so none is left between two.
            ("dns_3", "192.0.2.53", ("8.8.8.8", "192.0.2.53")),
            ("dns_1", "", ()),
            ("dns_1", "0.0.0.0", ()),
        ],
    )
    def test_a_dns_server_is_edited_in_place(self, monkeypatch, tmp_path, field, typed, expected) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, field)
        assert app._pi_network_field_edit_active
        app._pi_network_field_value = typed
        app._pi_network_field_seeded = False
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.dns == expected

    def test_typing_the_read_servers_back_undoes_the_edit(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        for typed in ("192.0.2.53", "8.8.8.8"):
            _confirm_key(app, "dns_1")
            app._pi_network_field_value = typed
            app._pi_network_field_seeded = False
            anm.confirm_pi_network_field_edit(app)
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        assert adapter.apply_calls[0][1].dns == ()

    @pytest.mark.parametrize("field", ["dns_1", "dns_2"])
    def test_confirming_a_dns_server_unchanged_edits_nothing(self, monkeypatch, tmp_path, field) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, field)
        anm.confirm_pi_network_field_edit(app)
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        # Still the lease's own servers, so none are pinned.
        assert adapter.apply_calls[0][1].dns == ()

    def test_static_to_dhcp_keeps_servers_typed_here(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        adapter.method = Ipv4Method.STATIC
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, "dns_1")
        app._pi_network_field_value = "192.0.2.53"
        app._pi_network_field_seeded = False
        anm.confirm_pi_network_field_edit(app)
        _confirm_key(app, "method")
        _confirm_key(app, "method:dhcp")
        assert app._pi_network_pending_config.dns == ("192.0.2.53",)

    @pytest.mark.parametrize("picked", ["method:dhcp", "method:dhcp_manual"])
    def test_static_to_dhcp_leaves_the_static_dns_behind(self, monkeypatch, tmp_path, picked) -> None:
        adapter = _FakeAdapter()
        adapter.method = Ipv4Method.STATIC
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, "method")
        _confirm_key(app, picked)
        assert app._pi_network_pending_config.dns == ()
        assert _row(app, "dns_1")["value"] == ""

    def test_an_empty_dns_slot_opens_on_digits_to_edit(self, monkeypatch, tmp_path) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "dns_2")
        assert app._pi_network_field_seeded is True
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_pending_config.dns == ("8.8.8.8",)

    @pytest.mark.parametrize("typed", ["999.1.1.1", "dns", "1.2.3"])
    def test_an_invalid_dns_server_is_refused(self, monkeypatch, tmp_path, typed) -> None:
        app = _simple_app(monkeypatch, tmp_path)
        _confirm_key(app, "dns_1")
        app._pi_network_field_value = typed
        app._pi_network_field_seeded = False
        anm.confirm_pi_network_field_edit(app)
        assert app._pi_network_field_edit_active
        assert app._pi_network_banner == "Invalid DNS server address."
        assert app._pi_network_pending_config.dns == ("8.8.8.8",)

    def test_a_dhcp_apply_keeps_manual_dns_that_is_not_the_leases(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        app._pi_network_pending_config = replace(app._pi_network_pending_config, dns=("192.0.2.53",))
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        assert adapter.apply_calls[0][1].dns == ("192.0.2.53",)

    @pytest.mark.parametrize("picked", ["method:dhcp", "method:dhcp_manual"])
    def test_a_dhcp_apply_pins_no_dns_the_operator_did_not_edit(self, monkeypatch, tmp_path, picked) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, "method")
        _confirm_key(app, picked)
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        assert adapter.apply_calls[0][1].dns == ()

    @pytest.mark.parametrize("method", [Ipv4Method.STATIC, Ipv4Method.DHCP_WITH_MANUAL_ADDRESS])
    def test_an_apply_with_a_manual_address_keeps_the_dns_shown(self, monkeypatch, tmp_path, method) -> None:
        """A manual address on NetworkManager is a manual profile: no lease, so its DNS is the operator's."""
        adapter = _FakeAdapter()
        adapter.method = method
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        app._pi_network_state_cache = replace(app._pi_network_state_cache, lease=None)
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        assert adapter.apply_calls[0][1].dns == ("8.8.8.8",)

    def test_apply_writes_the_station_interface_with_its_dns(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, "dns_2")
        app._pi_network_field_value = "192.0.2.53"
        app._pi_network_field_seeded = False
        anm.confirm_pi_network_field_edit(app)
        _confirm_key(app, "apply")
        app._pi_network_worker.join(timeout=5)
        assert adapter.apply_calls[0][0] == "eth0"
        assert adapter.apply_calls[0][1].dns == ("8.8.8.8", "192.0.2.53")

    def test_renew_renews_the_station_interface(self, monkeypatch, tmp_path) -> None:
        adapter = _FakeAdapter()
        app = _simple_app(monkeypatch, tmp_path, adapter=adapter)
        _confirm_key(app, "renew")
        app._pi_network_worker.join(timeout=5)
        assert adapter.renew_calls == ["eth0"]


class TestTheSimpleScreenTitles:
    @pytest.mark.parametrize(
        ("picker", "title"), [("", "Network"), ("interface", "Interface"), ("method", "Configure IPv4")]
    )
    def test_each_screen_names_itself(self, monkeypatch, tmp_path, picker, title) -> None:
        from openfollow.runtime.overlay_state import OverlayState
        from openfollow.runtime.services_marker_visuals import _populate_pi_network_overlay

        app = _simple_app(monkeypatch, tmp_path)
        app._pi_network_picker = picker
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.title == title
        assert state.pi_network.subtitle

    def test_advanced_keeps_its_interface_title(self) -> None:
        from openfollow.runtime.overlay_state import OverlayState
        from openfollow.runtime.services_marker_visuals import _populate_pi_network_overlay

        app = _make_app()
        app._config.network_mode = "advanced"
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.title == "Network Interface: eth0"
        assert state.pi_network.subtitle == ""


@pytest.mark.parametrize("offered", [True, False], ids=["mac", "elsewhere"])
def test_the_operator_screen_offers_loopback_on_a_mac_only(monkeypatch, tmp_path, offered) -> None:
    import openfollow.net_utils as net_utils

    monkeypatch.setattr(net_utils, "LOOPBACK_OFFERED", offered)
    app = _simple_app(monkeypatch, tmp_path)

    def _addresses(app_):  # noqa: ANN001
        app_._pi_network_addr_cache = {"eth0": "192.168.1.50", "lo0": "127.0.0.1"}
        return [("eth0", "192.168.1.50")]

    monkeypatch.setattr(anm, "_iface_addresses", _addresses)
    app._pi_network_picker = "interface"
    rows = [r for r in anm.build_pi_network_rows(app) if r.get("kind") == "choice"]
    loopback = [r for r in rows if str(r.get("key", "")).endswith("lo0")]
    if offered:
        assert [(r["label"], r["value"]) for r in loopback] == [("Loopback (lo0)", "127.0.0.1")]
    else:
        assert loopback == []


class TestNetworkManagerMissing:
    """A Linux station that is read only because NetworkManager is not installed names that, with the next step,
    where the screen says addresses can't be set."""

    _CAUSE = "NetworkManager is not installed. Install it over SSH: openfollow.app/docs/install-packages"

    @staticmethod
    def _no_nmcli(monkeypatch) -> None:
        from openfollow import optional_packages

        real = optional_packages.network_manager_missing
        monkeypatch.setattr(anm.sys, "platform", "linux")
        monkeypatch.setattr(optional_packages, "_has_command", lambda _name: False)
        monkeypatch.setattr(
            optional_packages, "network_manager_missing", lambda *, writable: real(writable=writable, platform="linux")
        )

    @staticmethod
    def _notices(app: SimpleNamespace) -> list[tuple[object, object]]:
        return [(r.get("level"), r.get("label")) for r in anm.build_pi_network_rows(app) if r.get("kind") == "notice"]

    def test_the_interface_screen_names_the_missing_package(self, monkeypatch) -> None:
        self._no_nmcli(monkeypatch)
        app = _make_app(_FakeAdapter(writable=False))
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        notices = self._notices(app)
        reason = ("info", "This station's addressing cannot be changed from here.")
        assert notices[notices.index(reason) + 1] == ("caution", self._CAUSE)

    def test_simple_names_the_missing_package(self, monkeypatch, tmp_path) -> None:
        self._no_nmcli(monkeypatch)
        app = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        assert ("caution", self._CAUSE) in self._notices(app)

    def test_with_networkmanager_installed_only_the_read_only_line_shows(self, monkeypatch, tmp_path) -> None:
        from openfollow import optional_packages

        self._no_nmcli(monkeypatch)
        monkeypatch.setattr(optional_packages, "_has_command", lambda name: name == "nmcli")
        app = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        notices = self._notices(app)
        assert ("info", "This station's addressing cannot be changed from here.") in notices
        assert ("caution", self._CAUSE) not in notices

    def test_a_host_that_sets_addresses_without_it_shows_neither(self, monkeypatch) -> None:
        """dhcpcd writes the network, so no NetworkManager is needed."""
        self._no_nmcli(monkeypatch)
        app = _make_app(_FakeAdapter(writable=True))
        anm.enter_pi_network(app)
        _open_iface(app, "eth0")
        assert self._notices(app) == []

    def test_a_later_reading_with_it_installed_drops_the_cause(self, monkeypatch, tmp_path) -> None:
        """The cause is read on every visit, never kept from an earlier one."""
        from openfollow import optional_packages

        self._no_nmcli(monkeypatch)
        app = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        assert ("caution", self._CAUSE) in self._notices(app)
        monkeypatch.setattr(optional_packages, "_has_command", lambda _name: True)
        anm.exit_pi_network(app)
        anm.enter_pi_network(app)
        assert ("caution", self._CAUSE) not in self._notices(app)

    def test_a_read_that_overruns_keeps_no_earlier_cause(self, monkeypatch, tmp_path) -> None:
        """An entry read that is still running says only that it is querying, never a cause from an earlier visit."""
        self._no_nmcli(monkeypatch)
        app = _simple_app(monkeypatch, tmp_path, adapter=_FakeAdapter(writable=False))
        assert ("caution", self._CAUSE) in self._notices(app)
        monkeypatch.setattr(anm, "_ENTRY_READ_BUDGET_S", 0.05)
        block = threading.Event()

        def _slow_read(_app: object) -> anm._NetworkSnapshot:
            block.wait(timeout=1.0)
            return anm._NetworkSnapshot(True, [], "", None, None, nm_missing=True)

        monkeypatch.setattr(anm, "_read_pi_network", _slow_read)
        anm.exit_pi_network(app)
        anm.enter_pi_network(app)
        try:
            assert ("caution", self._CAUSE) not in self._notices(app)
        finally:
            block.set()
