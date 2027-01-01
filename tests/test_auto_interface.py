# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Automatic keeps the interface it settled on while that one has an address."""

from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from openfollow import net_adapters, net_utils
from openfollow.auto_interface import REPLACE_S, SETTLE_S, STATE_FILE, AutomaticInterface
from openfollow.net_utils import auto_station_iface, resolve_plane_source_ip

pytestmark = pytest.mark.unit


class _Host:
    """A station's adapters and default route, and the app polling them once a second."""

    def __init__(self, directory: Path) -> None:
        self.adapters: dict[str, list[str]] = {"lo": ["127.0.0.1"]}
        self.router = ""  # the interface with the default route
        self.now = 1000.0
        self.pinned = ""
        self.unreadable: set[str] = set()
        self.path = directory / STATE_FILE
        self.start()

    def start(self) -> None:
        """A new run of the app, which knows only what the file says."""
        net_utils.set_home_interface("")
        self._automatic = AutomaticInterface(self.path, clock=lambda: self.now)
        self._automatic.load()

    def run(self, seconds: float = SETTLE_S + 2) -> None:
        for _ in range(int(seconds)):
            self.now += 1
            self._automatic.observe(self.pinned)
        for thread in threading.enumerate():
            if thread.name == "AutomaticInterface":
                thread.join(5)

    def read(self, name: str) -> net_adapters.Adapter:
        """As ``net_adapters.AdapterReader.read``: what sits behind *name*."""
        if name in self.unreadable or name not in self.adapters or not name.startswith(("eth", "wlan")):
            return net_adapters.Adapter(name)
        if "." in name:
            return net_adapters.Adapter(name, vlan_parent=name.partition(".")[0])
        return net_adapters.Adapter(name, port="a port", wireless=name.startswith("wlan"))

    def net_if_addrs(self) -> dict[str, list[SimpleNamespace]]:
        return {
            name: [SimpleNamespace(family=socket.AF_INET, address=ip) for ip in addresses]
            for name, addresses in self.adapters.items()
        }

    def routed_socket(self, *_args: object) -> _RoutedSocket:
        return _RoutedSocket(self.adapters.get(self.router, []))

    @property
    def output(self) -> str:
        """Where an output on Automatic sends from."""
        address, _status = resolve_plane_source_ip("", self.pinned)
        return address


class _RoutedSocket:
    def __init__(self, source: list[str]) -> None:
        self._source = source

    def __enter__(self) -> _RoutedSocket:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def connect(self, _address: tuple[str, int]) -> None:
        if not self._source:
            raise OSError("Network is unreachable")

    def getsockname(self) -> tuple[str, int]:
        return self._source[0], 0


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Host]:
    station = _Host(tmp_path)
    monkeypatch.setattr(net_utils.psutil, "net_if_addrs", station.net_if_addrs)
    monkeypatch.setattr(net_utils.socket, "socket", station.routed_socket)
    previous = net_adapters.set_reader(station)  # type: ignore[arg-type]
    yield station
    net_adapters.set_reader(previous)
    net_utils.set_home_interface("")


def _on_a_lighting_network(host: _Host) -> None:
    host.adapters["eth0"] = ["192.0.2.20"]
    host.run()
    assert host.output == "192.0.2.20"


def test_a_second_adapter_with_a_lower_address_does_not_take_over(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters["eth1"] = ["192.0.2.5"]
    host.run()
    assert host.output == "192.0.2.20"
    assert auto_station_iface() == "eth0"


def test_a_wifi_with_a_router_does_not_take_over(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters["wlan0"], host.router = ["198.51.100.3"], "wlan0"
    host.run()
    assert host.output == "192.0.2.20"


def test_the_first_choice_is_the_network_with_the_router(host: _Host) -> None:
    host.adapters.update(eth0=["192.0.2.20"], eth1=["198.51.100.3"])
    host.router = "eth1"
    host.run()
    assert host.output == "198.51.100.3"


def test_a_new_lease_on_the_interface_is_followed(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters.update(eth0=["192.0.2.99"], eth1=["192.0.2.5"])
    assert host.output == "192.0.2.99"


def test_a_pulled_cable_lends_the_output_to_the_other_network_until_it_is_back(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters["wlan0"], host.router = ["198.51.100.3"], "wlan0"
    host.adapters["eth0"] = []
    host.run(REPLACE_S * 3)
    assert host.output == "198.51.100.3"
    host.adapters["eth0"] = ["192.0.2.20"]
    assert host.output == "192.0.2.20"


def test_an_unplugged_adapter_is_returned_to(host: _Host) -> None:
    _on_a_lighting_network(host)
    del host.adapters["eth0"]
    host.adapters["eth1"] = ["198.51.100.3"]
    host.run(REPLACE_S * 3)
    assert host.output == "198.51.100.3"
    host.adapters["eth0"] = ["192.0.2.20"]
    assert host.output == "192.0.2.20"


def test_a_station_started_before_its_switch_returns_to_its_network(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters.update(eth0=[], wlan0=["198.51.100.3"])
    host.router = "wlan0"
    host.start()
    host.run(REPLACE_S * 3)
    assert host.output == "198.51.100.3"
    host.adapters["eth0"] = ["192.0.2.20"]
    assert host.output == "192.0.2.20"


def test_a_start_without_the_adapter_settles_on_another(host: _Host) -> None:
    _on_a_lighting_network(host)
    del host.adapters["eth0"]
    host.adapters["eth1"] = ["198.51.100.30"]
    host.start()
    host.run(REPLACE_S - 5)
    assert net_utils.home_interface() == "eth0"
    host.run(10)
    host.adapters["eth2"] = ["198.51.100.3"]
    assert host.output == "198.51.100.30"
    host.start()
    assert host.output == "198.51.100.30"


def test_a_wired_network_replaces_a_wifi_from_the_workshop(host: _Host) -> None:
    host.adapters["wlan0"] = ["203.0.113.9"]
    host.run()
    host.adapters.update(eth0=["192.0.2.20"], wlan0=[])
    host.start()
    host.run(REPLACE_S - 5)
    assert net_utils.home_interface() == "wlan0"  # a Wi-Fi beside a camera adapter may still come up
    host.run(10)
    host.adapters["wlan0"], host.router = ["203.0.113.9"], "wlan0"
    host.run(REPLACE_S * 2)
    assert host.output == "192.0.2.20"


@pytest.mark.parametrize("outage", [SETTLE_S + 10, REPLACE_S * 2])
def test_a_wifi_that_was_out_gets_the_output_back_from_a_camera_adapter(host: _Host, outage: float) -> None:
    host.adapters.update(wlan0=["192.0.2.9"], eth1=["198.51.100.5"])
    host.router = "wlan0"
    host.run()
    host.adapters["wlan0"] = []
    host.run(outage)
    assert host.output == "198.51.100.5"
    host.adapters["wlan0"] = ["192.0.2.9"]
    assert host.output == "192.0.2.9"


def test_a_switch_turned_on_long_after_the_station_gets_the_output_back_from_a_camera(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters.update(eth0=[], eth1=["198.51.100.5"])
    host.start()
    host.run(REPLACE_S * 3)
    host.adapters["eth0"] = ["192.0.2.20"]
    assert host.output == "192.0.2.20"


def test_a_wired_network_with_a_router_replaces_one_not_in_use_since_the_start(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters.update(eth0=[], eth1=["198.51.100.30"])
    host.router = "eth1"
    host.start()
    host.run(REPLACE_S - 5)
    assert net_utils.home_interface() == "eth0"
    host.run(10)
    host.adapters["eth0"] = ["192.0.2.20"]
    assert host.output == "198.51.100.30"


def test_a_wired_network_with_a_router_does_not_replace_one_in_use(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters["eth1"], host.router = ["198.51.100.30"], "eth1"
    host.run(REPLACE_S * 2)
    host.adapters["eth0"] = []
    host.run(REPLACE_S * 2)
    assert host.output == "198.51.100.30"
    host.adapters["eth0"] = ["192.0.2.20"]
    assert host.output == "192.0.2.20"


def test_an_adapter_that_cannot_be_read_is_no_reason_to_leave_it(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters["wlan0"], host.router = ["203.0.113.9"], "wlan0"
    host.unreadable = {"eth0"}
    host.run(REPLACE_S * 2)
    assert host.output == "192.0.2.20"


def test_an_adapter_that_could_not_be_read_once_is_read_again(host: _Host) -> None:
    host.adapters["eth0"] = ["192.0.2.20"]
    host.unreadable = {"eth0"}
    host.run()
    assert net_utils.home_interface() == ""
    host.unreadable = set()
    host.run()
    assert net_utils.home_interface() == "eth0"


def test_a_wired_network_with_a_router_that_comes_up_late_replaces_the_wifi(host: _Host) -> None:
    host.adapters["wlan0"], host.router = ["192.0.2.9"], "wlan0"
    host.run(300)
    host.adapters["eth0"], host.router = ["198.51.100.20"], "eth0"
    host.run()
    assert host.output == "198.51.100.20"


def test_a_camera_adapter_does_not_take_a_wifi_with_a_router_over(host: _Host) -> None:
    host.adapters["wlan0"], host.router = ["192.0.2.9"], "wlan0"
    host.run()
    host.adapters["eth1"] = ["192.0.2.5"]
    host.run(REPLACE_S * 2)
    assert host.output == "192.0.2.9"


@pytest.mark.parametrize("virtual", ["docker0", "tailscale0", "bridge100", "utun8"])
def test_a_virtual_interface_never_keeps_the_output(host: _Host, virtual: str) -> None:
    host.adapters[virtual] = ["192.0.2.1"]
    host.run(REPLACE_S * 2)
    assert host.output == "192.0.2.1"
    host.adapters["eth0"], host.router = ["192.0.2.20"], "eth0"
    assert host.output == "192.0.2.20"


def test_nothing_is_settled_before_the_adapters_had_time_to_come_up(host: _Host) -> None:
    host.adapters["wlan0"] = ["198.51.100.30"]
    host.run(SETTLE_S - 5)
    host.adapters["eth0"] = ["192.0.2.20"]
    host.run(SETTLE_S - 5)
    assert not host.path.exists()
    host.run()
    assert host.path.read_text(encoding="utf-8").strip() == "eth0"


@pytest.mark.parametrize("addresses", [[], ["169.254.7.7"]])
def test_an_interface_without_a_real_address_is_never_settled_on(host: _Host, addresses: list[str]) -> None:
    host.adapters["eth0"] = addresses
    host.run(REPLACE_S * 3)
    assert net_utils.home_interface() == ""


def test_a_link_local_address_gives_way_to_a_real_one_elsewhere(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters.update(eth0=["169.254.7.7"], eth1=["198.51.100.3"])
    assert host.output == "198.51.100.3"
    del host.adapters["eth1"]
    assert host.output == "169.254.7.7"


def test_with_link_local_addresses_only_the_interface_keeps_the_output(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters.update(eth0=["169.254.7.7"], eth1=["169.254.1.1"])
    assert host.output == "169.254.7.7"


def test_of_two_addresses_the_one_in_use_is_kept(host: _Host) -> None:
    host.adapters["eth0"], host.router = ["198.51.100.20", "192.0.2.20"], "eth0"
    host.run()
    assert host.output == "198.51.100.20"
    host.adapters["wlan0"], host.router = ["203.0.113.3"], "wlan0"
    assert host.output == "198.51.100.20"


def test_choosing_automatic_again_picks_afresh(host: _Host) -> None:
    _on_a_lighting_network(host)
    host.adapters["eth1"] = ["192.0.2.5"]
    host.pinned = "eth0"
    host.run(3)
    assert not host.path.exists()
    host.pinned = ""
    host.run(3)
    assert host.output == "192.0.2.5"


def test_the_time_before_a_chosen_interface_does_not_count(host: _Host) -> None:
    host.adapters["eth0"] = ["192.0.2.20"]
    host.run(30)
    host.pinned = "eth0"
    host.run()
    host.pinned = ""
    host.run(30)
    assert net_utils.home_interface() == ""


@pytest.mark.parametrize("content", [b"", b"\n", b"../etc\n", b"a name\n", b"x" * 400, b"\xff\xfe\x00"])
def test_a_damaged_file_means_a_fresh_pick(host: _Host, content: bytes) -> None:
    host.path.write_bytes(content)
    host.start()
    assert net_utils.home_interface() == ""
    _on_a_lighting_network(host)
    assert host.path.read_text(encoding="utf-8").strip() == "eth0"


def test_a_file_that_cannot_be_written_is_logged_and_the_choice_holds(
    host: _Host, caplog: pytest.LogCaptureFixture
) -> None:
    host.path.mkdir()
    _on_a_lighting_network(host)
    host.adapters["eth1"] = ["192.0.2.5"]
    assert host.output == "192.0.2.20"
    assert [r.levelno for r in caplog.records if "Keeping the Automatic interface" in r.message] == [logging.WARNING]
