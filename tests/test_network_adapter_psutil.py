# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for PsutilReadOnlyAdapter: interface/state reads, /proc route + resolv.conf DNS parsing, read-only apply."""

from __future__ import annotations

import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

import openfollow.network.psutil_adapter as psutil_adapter
from openfollow import net_adapters, net_utils
from openfollow.network.adapter import (
    VLAN_UNSUPPORTED_MESSAGE,
    ApplyResult,
    BackendReadError,
    Ipv4Config,
    Ipv4Method,
    NetworkAdapter,
    NetworkInterface,
    NetworkState,
    VlanInterface,
)
from openfollow.network.psutil_adapter import PsutilReadOnlyAdapter
from tests import _netstat_routes

pytestmark = pytest.mark.unit


@pytest.fixture
def fake_psutil(monkeypatch):
    addrs = {
        "eth0": [
            SimpleNamespace(family=socket.AF_INET, address="192.168.1.50", netmask="255.255.255.0"),
        ],
        "lo": [
            SimpleNamespace(family=socket.AF_INET, address="127.0.0.1", netmask="255.0.0.0"),
        ],
    }
    stats = {
        "eth0": SimpleNamespace(isup=True),
        "lo": SimpleNamespace(isup=True),
    }
    monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: addrs)
    monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: stats)
    return addrs, stats


class TestPsutilAdapter:
    def test_list_interfaces(self, fake_psutil) -> None:
        adapter = PsutilReadOnlyAdapter()
        names = {i.name for i in adapter.list_interfaces()}
        assert names == {"eth0", "lo"}

    def test_get_state_reads_address_and_prefix(self, fake_psutil, monkeypatch, tmp_path) -> None:
        resolv = tmp_path / "resolv.conf"
        resolv.write_text("nameserver 8.8.8.8\nnameserver 1.1.1.1\n")
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", resolv)

        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", tmp_path / "missing.route")
        adapter = PsutilReadOnlyAdapter()
        state = adapter.get_state("eth0")
        assert state is not None
        assert state.ipv4.address == "192.168.1.50"
        assert state.ipv4.prefix == 24
        assert state.ipv4.dns == ("8.8.8.8", "1.1.1.1")

    def test_get_state_unknown_iface_returns_none(self, fake_psutil) -> None:
        assert PsutilReadOnlyAdapter().get_state("nope0") is None

    def test_apply_and_renew_return_failure(self) -> None:
        adapter = PsutilReadOnlyAdapter()
        res = adapter.apply_ipv4("eth0", Ipv4Config(method=Ipv4Method.DHCP))
        assert res.ok is False
        assert "Read-only" in res.message
        renew = adapter.renew_lease("eth0")
        assert renew.ok is False
        assert "Read-only" in renew.message

    def test_is_writable_false(self) -> None:
        assert PsutilReadOnlyAdapter().is_writable() is False

    def test_the_method_is_assumed_not_read(self) -> None:
        assert PsutilReadOnlyAdapter().reports_ipv4_method() is False

    @staticmethod
    def _routes(monkeypatch, tmp_path, *rows: tuple[str, str, str, int]) -> None:
        """``(iface, destination, gateway, metric)`` rows the way the kernel prints them."""
        import sys

        def word(address: str) -> str:
            return f"{int.from_bytes(socket.inet_aton(address), sys.byteorder):08X}"

        header = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT"
        lines = [
            f"{iface}\t{word(dest)}\t{word(gw)}\t0003\t0\t0\t{metric}\t{word(mask)}\t0\t0\t0"
            for iface, dest, gw, metric in rows
            for mask in ["0.0.0.0" if dest == "0.0.0.0" else "255.255.255.0"]
        ]
        route = tmp_path / "route"
        route.write_text("\n".join([header, *lines, "short"]) + "\n")
        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", route)

    def _router(self, monkeypatch, tmp_path) -> str | None:
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", tmp_path / "missing.resolv")
        state = PsutilReadOnlyAdapter().get_state("eth0")
        assert state is not None
        return state.ipv4.router

    def test_the_router_is_the_interfaces_default_gateway(self, fake_psutil, monkeypatch, tmp_path) -> None:
        self._routes(monkeypatch, tmp_path, ("eth0", "0.0.0.0", "192.168.1.1", 100))
        assert self._router(monkeypatch, tmp_path) == "192.168.1.1"

    def test_the_lowest_metric_default_wins(self, fake_psutil, monkeypatch, tmp_path) -> None:
        self._routes(
            monkeypatch, tmp_path, ("eth0", "0.0.0.0", "192.168.1.254", 600), ("eth0", "0.0.0.0", "192.168.1.1", 100)
        )
        assert self._router(monkeypatch, tmp_path) == "192.168.1.1"

    @pytest.mark.parametrize(
        "row",
        [
            ("eth0", "192.168.1.0", "192.168.1.1", 100),
            ("eth0", "0.0.0.0", "0.0.0.0", 100),
            ("wlan0", "0.0.0.0", "192.168.1.1", 100),
        ],
        ids=["not-default", "directly-connected", "other-interface"],
    )
    def test_no_router_without_a_default_gateway_on_the_interface(
        self, fake_psutil, monkeypatch, tmp_path, row: tuple[str, str, str, int]
    ) -> None:
        self._routes(monkeypatch, tmp_path, row)
        assert self._router(monkeypatch, tmp_path) is None

    def test_no_router_without_a_route_table(self, fake_psutil, monkeypatch, tmp_path) -> None:

        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", tmp_path / "missing.route")
        assert self._router(monkeypatch, tmp_path) is None

    @pytest.mark.parametrize(("iface", "router"), [("en0", "192.0.2.1"), ("en7", "198.51.100.1"), ("utun3", None)])
    def test_the_router_on_macos_comes_from_netstat(
        self, monkeypatch, tmp_path, iface: str, router: str | None
    ) -> None:
        stats = {name: SimpleNamespace(isup=True) for name in ("en0", "en7", "utun3")}
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: stats)
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: {name: [] for name in stats})
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", tmp_path / "missing.resolv")
        _netstat_routes.install(monkeypatch, _netstat_routes.netstat_run())
        state = PsutilReadOnlyAdapter().get_state(iface)
        assert state is not None
        assert state.ipv4.router == router

    def test_one_reading_reads_the_route_table_once(self, monkeypatch, tmp_path) -> None:
        stats = {name: SimpleNamespace(isup=True) for name in ("en0", "en7", "utun3")}
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: stats)
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: {name: [] for name in stats})
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", tmp_path / "missing.resolv")
        calls: list[list[str]] = []
        run = _netstat_routes.netstat_run()

        def counted(argv, **kwargs):
            calls.append(argv)
            return run(argv, **kwargs)

        _netstat_routes.install(monkeypatch, counted)
        reading = PsutilReadOnlyAdapter().read_network()
        assert {name: state.ipv4.router for name, state in reading.states.items()} == {
            "en0": "192.0.2.1",
            "en7": "198.51.100.1",
            "utun3": None,
        }
        assert len(calls) == 1

    def test_read_dns_missing_file(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", tmp_path / "missing")
        assert psutil_adapter._read_dns() == ()

    def test_read_dns_skips_non_nameserver_lines(self, monkeypatch, tmp_path) -> None:
        resolv = tmp_path / "resolv.conf"
        resolv.write_text("search example.com\nnameserver 8.8.8.8\n# comment\n")
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", resolv)
        assert psutil_adapter._read_dns() == ("8.8.8.8",)

    def test_read_dns_caps_at_three(self, monkeypatch, tmp_path) -> None:
        resolv = tmp_path / "resolv.conf"
        resolv.write_text("\n".join(f"nameserver 8.8.8.{i}" for i in range(1, 6)) + "\n")
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", resolv)
        result = psutil_adapter._read_dns()
        assert len(result) == 3

    def test_read_dns_skips_malformed_nameserver_lines(self, monkeypatch, tmp_path) -> None:
        resolv = tmp_path / "resolv.conf"
        resolv.write_text(
            "nameserver\n"  # no second token at all
            "nameserver localhost\n"  # second token but no dot
            "nameserver 8.8.8.8\n"
        )
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", resolv)
        assert psutil_adapter._read_dns() == ("8.8.8.8",)

    def test_netmask_to_prefix_invalid(self) -> None:
        assert psutil_adapter._netmask_to_prefix(None) is None
        assert psutil_adapter._netmask_to_prefix("not-a-mask") is None
        # non-contiguous mask
        assert psutil_adapter._netmask_to_prefix("255.0.255.0") is None

    def test_list_interfaces_handles_psutil_error(self, monkeypatch) -> None:
        def _boom():
            raise RuntimeError("psutil unavailable")

        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", _boom)
        assert PsutilReadOnlyAdapter().list_interfaces() == []
        with pytest.raises(BackendReadError, match="psutil unavailable"):
            psutil_adapter.read_interfaces()

    def test_cannot_say_where_an_address_came_from(self, fake_psutil) -> None:
        assert PsutilReadOnlyAdapter().read_address_sources() is None

    def test_get_state_handles_psutil_error_inside_addrs(
        self,
        fake_psutil,
        monkeypatch,
        tmp_path,
    ) -> None:
        # Only the first read (the interface list) succeeds; every later one inside get_state raises.
        # Point the resolver and route files away from the host's real ones.
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", tmp_path / "resolv.conf")
        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", tmp_path / "missing.route")
        original = psutil_adapter.psutil.net_if_addrs
        call_count = {"n": 0}

        def flaky_addrs():
            call_count["n"] += 1
            if call_count["n"] == 1:
                return original()
            raise RuntimeError("addrs unavailable")

        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", flaky_addrs)
        adapter = PsutilReadOnlyAdapter()
        state = adapter.get_state("eth0")
        assert state is not None
        assert state.ipv4.address is None
        assert state.ipv4.prefix is None

    def test_list_interfaces_skips_link_layer_mac_when_absent(
        self,
        monkeypatch,
    ) -> None:
        import socket
        from types import SimpleNamespace

        addrs = {"eth0": [SimpleNamespace(family=socket.AF_INET, address="10.0.0.1", netmask="255.0.0.0")]}
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: addrs)
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: {"eth0": SimpleNamespace(isup=True)})
        ifaces = PsutilReadOnlyAdapter().list_interfaces()
        assert ifaces[0].mac is None

    def test_list_interfaces_picks_mac_from_link_address(
        self,
        monkeypatch,
    ) -> None:
        from types import SimpleNamespace

        fake_family = SimpleNamespace(name="AF_PACKET")
        addrs = {
            "eth0": [
                SimpleNamespace(family=fake_family, address="aa:bb:cc:dd:ee:ff", netmask=None),
            ],
        }
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: addrs)
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: {"eth0": SimpleNamespace(isup=True)})
        ifaces = PsutilReadOnlyAdapter().list_interfaces()
        assert ifaces[0].mac == "aa:bb:cc:dd:ee:ff"


_MAC_SERVICES = "(1) Wi-Fi\n(Hardware Port: Wi-Fi, Device: en0)\n(2) USB LAN\n(Hardware Port: USB LAN, Device: en7)\n"
_MAC_LINKS = ("en0", "en7", "anpi0", "en4", "en1", "ap1", "bridge0", "awdl0", "llw0", "utun0")


@pytest.fixture
def mac_links(monkeypatch):
    """A MacBook's links: Wi-Fi with an address, a USB adapter without, and macOS's own."""
    addrs = {name: [] for name in _MAC_LINKS}
    addrs["en0"] = [SimpleNamespace(family=socket.AF_INET, address="192.0.2.10", netmask="255.255.255.0")]
    addrs["utun0"] = [SimpleNamespace(family=socket.AF_INET, address="198.51.100.2", netmask="255.255.255.255")]
    monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: addrs)
    monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: {n: SimpleNamespace(isup=True) for n in addrs})
    monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", Path("/nonexistent/resolv.conf"))
    monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", Path("/nonexistent/route"))


def _platform(monkeypatch, platform: str, stdout: str = _MAC_SERVICES) -> None:
    def run(argv, **_kwargs):
        return SimpleNamespace(stdout=stdout if argv[1] == "-listnetworkserviceorder" else "", returncode=0)

    monkeypatch.setattr(net_adapters, "_reader", net_adapters.AdapterReader(platform=platform, run=run))


class TestOperatorInterfaces:
    def test_a_mac_card_lists_only_the_system_settings_services(self, mac_links, monkeypatch) -> None:
        _platform(monkeypatch, "darwin")
        reading = PsutilReadOnlyAdapter().read_network()
        assert [i.name for i in reading.interfaces] == ["en0", "en7"]
        assert set(reading.states) == {"en0", "en7"}

    def test_a_mac_without_the_service_list_still_leaves_out_its_own_links(self, mac_links, monkeypatch) -> None:
        _platform(monkeypatch, "darwin", stdout="")
        names = [i.name for i in PsutilReadOnlyAdapter().list_interfaces()]
        assert names == ["en0", "en7", "en4", "en1", "bridge0"]

    def test_a_hidden_interface_has_no_state(self, mac_links, monkeypatch) -> None:
        _platform(monkeypatch, "darwin")
        assert PsutilReadOnlyAdapter().get_state("awdl0") is None

    def test_linux_lists_every_interface_as_before(self, mac_links, monkeypatch) -> None:
        _platform(monkeypatch, "linux")
        assert [i.name for i in PsutilReadOnlyAdapter().list_interfaces()] == list(_MAC_LINKS)

    def test_a_mac_whose_addresses_cannot_be_read_lists_only_its_services(self, mac_links, monkeypatch) -> None:
        _platform(monkeypatch, "darwin")
        links = dict(psutil_adapter.psutil.net_if_addrs())
        links["en4"] = [SimpleNamespace(family=socket.AF_INET, address="203.0.113.4", netmask="255.255.255.0")]
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: links)
        assert [i.name for i in PsutilReadOnlyAdapter().list_interfaces()] == ["en0", "en7", "en4"]
        calls = iter([links])

        def addrs():
            try:
                return next(calls)
            except StopIteration:
                raise RuntimeError("addrs unavailable") from None

        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", addrs)
        assert [i.name for i in PsutilReadOnlyAdapter().list_interfaces()] == ["en0", "en7"]


class TestAdapterDefaults:
    """Verify concrete defaults on the base adapter trait."""

    def test_is_writable_default_true(self) -> None:
        from openfollow.network.dhcpcd_adapter import DhcpcdAdapter

        # DhcpcdAdapter inherits the default; we don't override.
        assert DhcpcdAdapter().is_writable() is True

    def test_get_ipv6_state_default_none(self) -> None:
        from openfollow.network.dhcpcd_adapter import DhcpcdAdapter

        assert DhcpcdAdapter().get_ipv6_state("eth0") is None


class _Listed(NetworkAdapter):
    """A backend answering per interface: eth0 reads, eth1 has no state, eth2 raises."""

    def __init__(self, vlans: Exception | list[VlanInterface]) -> None:
        self._vlans = vlans

    def list_interfaces(self):
        return [NetworkInterface(name, None, kind, True) for name, kind in _LISTED]

    def get_state(self, iface):
        if iface == "eth2":
            raise RuntimeError("eth2 vanished")
        if iface != "eth0":
            return None
        return NetworkState(NetworkInterface("eth0", None, "ethernet", True), Ipv4Config(Ipv4Method.DHCP), None)

    def list_vlans(self):
        if isinstance(self._vlans, Exception):
            raise self._vlans
        return self._vlans

    def apply_ipv4(self, iface, config):
        return ApplyResult(ok=False)

    def renew_lease(self, iface):
        return ApplyResult(ok=False)


_LISTED = [("lo", "loopback"), ("eth0", "ethernet"), ("eth1", "ethernet"), ("eth2", "ethernet")]


class TestReadNetworkDefault:
    """A backend without a reading of its own is asked per interface."""

    def test_reads_each_interface_but_loopback(self, caplog) -> None:
        vlan = VlanInterface("eth0.10", "eth0", 10)
        reading = _Listed([vlan]).read_network()
        assert [i.name for i in reading.interfaces] == ["eth0", "eth1", "eth2"]
        assert set(reading.states) == {"eth0"}
        assert reading.vlans == (vlan,)
        assert "Network state read failed for eth2" in caplog.text

    def test_an_unreadable_vlan_list_lists_none(self, caplog) -> None:
        reading = _Listed(RuntimeError("nmcli exploded")).read_network()
        assert reading.vlans == ()
        assert set(reading.states) == {"eth0"}
        assert "VLAN list read failed" in caplog.text

    def test_the_psutil_backend_reads_through_it(self, fake_psutil, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", tmp_path / "resolv.conf")
        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", tmp_path / "route")
        reading = PsutilReadOnlyAdapter().read_network()
        assert [i.name for i in reading.interfaces] == ["eth0"]
        assert reading.states["eth0"].ipv4.address == "192.168.1.50"
        assert reading.vlans == ()


class TestResolvAndRouteOsError:
    def test_read_dns_handles_oserror(self, monkeypatch, tmp_path) -> None:
        """Path exists but reading it raises OSError mid-read (e.g. fs flaky)."""

        resolv = tmp_path / "resolv.conf"
        resolv.write_text("nameserver 8.8.8.8\n")
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", resolv)

        def boom(self, *args, **kwargs):
            raise OSError("flaky")

        monkeypatch.setattr(Path, "read_text", boom)
        assert psutil_adapter._read_dns() == ()


class TestGetStateInnerErrors:
    def test_get_state_when_iface_listed_but_no_addrs(self, monkeypatch) -> None:
        """list_interfaces returns eth0; net_if_addrs on second call returns
        no entry for eth0 – the inner loop is empty (covers 121->129)."""
        from types import SimpleNamespace

        addrs = {"eth0": []}
        stats = {"eth0": SimpleNamespace(isup=True)}
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: addrs)
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: stats)
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", Path("/nope/resolv.conf"))
        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", Path("/nope/route"))
        state = PsutilReadOnlyAdapter().get_state("eth0")
        assert state is not None
        assert state.ipv4.address is None

    def test_get_state_with_only_ipv6_addr_skips(self, monkeypatch) -> None:
        import socket  # noqa: F401  # imported for the AF_INET6 constant ref below
        from types import SimpleNamespace

        addrs = {
            "eth0": [
                SimpleNamespace(family=socket.AF_INET6, address="fe80::1", netmask=None),
            ],
        }
        stats = {"eth0": SimpleNamespace(isup=True)}
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_addrs", lambda: addrs)
        monkeypatch.setattr(psutil_adapter.psutil, "net_if_stats", lambda: stats)
        monkeypatch.setattr(psutil_adapter, "_RESOLV_CONF", Path("/nope/resolv.conf"))
        monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", Path("/nope/route"))
        state = PsutilReadOnlyAdapter().get_state("eth0")
        assert state is not None
        assert state.ipv4.address is None


class TestVlansUnsupported:
    """psutil reads interfaces, it does not create links."""

    def test_reports_unsupported(self) -> None:
        assert PsutilReadOnlyAdapter().supports_vlans() is False

    def test_lists_nothing(self) -> None:
        assert PsutilReadOnlyAdapter().list_vlans() == []

    def test_create_refuses(self) -> None:
        result = PsutilReadOnlyAdapter().create_vlan("eth0", 10)
        assert result.ok is False
        assert result.message == VLAN_UNSUPPORTED_MESSAGE

    def test_delete_refuses(self) -> None:
        result = PsutilReadOnlyAdapter().delete_vlan("eth0.10")
        assert result.ok is False
        assert result.message == VLAN_UNSUPPORTED_MESSAGE


def test_a_read_only_host_cannot_register_a_name_by_dhcp() -> None:
    from openfollow.network.adapter import DHCP_FQDN_UNSUPPORTED_MESSAGE
    from openfollow.network.psutil_adapter import PsutilReadOnlyAdapter

    result = PsutilReadOnlyAdapter().set_dhcp_fqdn("of-1.stage.example.com")
    assert (result.ok, result.message) == (False, DHCP_FQDN_UNSUPPORTED_MESSAGE)


def test_forget_interface_is_unsupported() -> None:
    from openfollow.network.adapter import FORGET_UNSUPPORTED_MESSAGE

    result = PsutilReadOnlyAdapter().forget_interface("enx001122334455")
    assert (result.ok, result.message) == (False, FORGET_UNSUPPORTED_MESSAGE)
