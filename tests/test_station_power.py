# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""Restarting and shutting down the station: what is offered, how it runs, and the web side."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.configuration import AppConfig, save_config
from openfollow.privilege.capabilities import (
    ALL_CAPABILITIES,
    SYSTEM_POWEROFF,
    SYSTEM_REBOOT,
    CapabilityState,
)
from openfollow.privilege.drop_in import render_drop_in
from openfollow.runtime.station_power import (
    NOT_OFFERED,
    RESTART,
    SHUTDOWN,
    STARTED,
    UPDATE_RUNNING,
    StationPower,
)
from openfollow.services import WebCommandQueue
from openfollow.web.server import ConfigWebServer
from tests._fake_broker import FakeBroker, make_failure
from tests._ports import live_on_free_port


def _broker(**states: CapabilityState) -> FakeBroker:
    return FakeBroker(states_map=dict(states))


_PASSWORDLESS = CapabilityState.PASSWORDLESS
_NEEDS_PASSWORD = CapabilityState.NEEDS_PASSWORD
_UNAVAILABLE = CapabilityState.UNAVAILABLE


@pytest.mark.unit
class TestOffered:
    def test_shut_down_is_a_capability_of_its_own_in_the_drop_in(self) -> None:
        assert SYSTEM_POWEROFF in ALL_CAPABILITIES
        assert SYSTEM_POWEROFF.probe_argv == ("/usr/bin/systemctl", "poweroff")
        assert "/usr/bin/systemctl poweroff" in render_drop_in("openfollow")

    @pytest.mark.parametrize(
        ("reboot", "poweroff", "offered"),
        [
            (_PASSWORDLESS, _PASSWORDLESS, {RESTART, SHUTDOWN}),
            (_PASSWORDLESS, _NEEDS_PASSWORD, {RESTART}),
            (_UNAVAILABLE, _PASSWORDLESS, {SHUTDOWN}),
            (_NEEDS_PASSWORD, _UNAVAILABLE, set()),
        ],
    )
    def test_only_what_runs_without_a_password_is_offered(
        self, reboot: CapabilityState, poweroff: CapabilityState, offered: set[str]
    ) -> None:
        power = StationPower(_broker(**{SYSTEM_REBOOT.name: reboot, SYSTEM_POWEROFF.name: poweroff}), platform="linux")
        assert power.offered == frozenset()
        assert power.refresh() == offered
        assert power.offered == offered

    def test_a_grant_withdrawn_later_is_no_longer_offered(self) -> None:
        broker = _broker()
        power = StationPower(broker, platform="linux")
        assert power.refresh() == {RESTART, SHUTDOWN}
        broker.states_map[SYSTEM_POWEROFF.name] = _NEEDS_PASSWORD
        assert power.refresh() == {RESTART}

    @pytest.mark.parametrize("platform", ["darwin", "win32"])
    def test_a_computer_that_is_not_linux_is_never_offered(self, platform: str) -> None:
        assert StationPower(_broker(), platform=platform).refresh() == frozenset()

    def test_no_broker_offers_nothing(self) -> None:
        assert StationPower(None, platform="linux").refresh() == frozenset()


@pytest.mark.unit
class TestRun:
    @pytest.mark.parametrize(
        ("action", "capability", "verb"),
        [(RESTART, SYSTEM_REBOOT, "reboot"), (SHUTDOWN, SYSTEM_POWEROFF, "poweroff")],
    )
    def test_each_action_asks_systemd_without_a_password_prompt(self, action: str, capability: Any, verb: str) -> None:
        broker = _broker()
        StationPower(broker, platform="linux").run(action)
        (call,) = broker.calls
        assert call.capability is capability
        assert call.argv == ["/usr/bin/systemctl", verb]
        assert call.allow_prompt is False

    def test_a_refused_command_raises(self) -> None:
        from openfollow.privilege.broker import PrivilegeError

        broker = _broker()
        broker.exceptions.append(make_failure("denied"))
        with pytest.raises(PrivilegeError):
            StationPower(broker, platform="linux").run(RESTART)


@pytest.mark.unit
class TestNoUpdateCutsIn:
    @pytest.fixture(autouse=True)
    def _no_installer_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import openfollow.services as services_module

        monkeypatch.setattr(services_module, "clear_detached_update_state", lambda: None)

    @pytest.mark.parametrize("action", [RESTART, SHUTDOWN])
    def test_a_claimed_station_lets_no_update_and_no_second_action_start(self, action: str) -> None:
        queue = WebCommandQueue()
        assert queue.take_power(action) is None
        assert queue.request_deb_update("openfollow") is False
        assert queue.take_power(RESTART) is STARTED[action]
        assert queue.take_power(SHUTDOWN) is STARTED[action]
        assert queue.power_action() == action

    @pytest.mark.parametrize("state", ["queued", "running", "restarting"])
    def test_a_busy_update_refuses_the_claim(self, state: str) -> None:
        queue = WebCommandQueue()
        queue.set_update_status(state)
        assert queue.take_power(RESTART) is UPDATE_RUNNING
        queue.set_update_status("idle")
        assert queue.request_deb_update("openfollow") is True

    def test_a_released_claim_lets_updates_and_actions_start_again(self) -> None:
        queue = WebCommandQueue()
        queue.take_power(SHUTDOWN)
        queue.release_power()
        assert queue.power_action() is None
        assert queue.take_power(RESTART) is None
        queue.release_power()
        assert queue.request_deb_update("openfollow") is True

    def test_a_release_leaves_a_taken_restart_alone(self) -> None:
        queue = WebCommandQueue()
        queue.request_restart()
        assert queue.consume_restart_requested() is True
        queue.take_power(RESTART)
        queue.release_power()
        assert queue.is_restart_pending() is True
        assert queue.request_deb_update("openfollow") is False


# -- web ---------------------------------------------------------------------------------


def _serve(tmp_path, monkeypatch, **kwargs: Any):  # noqa: ANN001, ANN202
    for cls in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
        monkeypatch.setattr(cls, "start", lambda self: None)
        monkeypatch.setattr(cls, "stop", lambda self: None)
    config_path = tmp_path / "config.toml"
    save_config(AppConfig(), str(config_path))
    return live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path), host="127.0.0.1", port=port, system_name="TestSystem", **kwargs
        )
    )


def _post(base: str, path: str) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(f"{base}{path}", data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _get(base: str, path: str) -> str:
    with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
        return r.read().decode()


def _power_buttons(html: str) -> list[str]:
    group = html[html.index('id="diagnostics-power"') :]
    # The group's one row holds only buttons, so its first closing tag ends them.
    return re.findall(r">([^<]+)</button>", group[: group.index("</div>")])


@pytest.mark.integration
class TestRoutes:
    @pytest.mark.parametrize(
        ("path", "action"), [("/api/station/restart", RESTART), ("/api/station/shutdown", SHUTDOWN)]
    )
    def test_a_started_action_answers_with_this_instance(self, tmp_path, monkeypatch, path: str, action: str) -> None:
        asked: list[str] = []

        def handler(what: str) -> None:
            asked.append(what)

        with _serve(tmp_path, monkeypatch, station_power_handler=handler) as (server, base):
            status, body = _post(base, path)
            assert (status, body) == (200, {"success": True, "instance": server.instance_id})
        assert asked == [action]

    def test_a_refusal_says_why_and_what_to_do(self, tmp_path, monkeypatch) -> None:
        with _serve(tmp_path, monkeypatch, station_power_handler=lambda _a: UPDATE_RUNNING) as (_server, base):
            status, body = _post(base, "/api/station/shutdown")
        assert status == 409
        assert (body["error"], body["action"]) == (UPDATE_RUNNING.error, UPDATE_RUNNING.action)

    @pytest.mark.parametrize(
        ("action", "error"),
        [(RESTART, "The station is restarting."), (SHUTDOWN, "The station is shutting down.")],
    )
    def test_an_update_after_a_station_action_says_what_the_station_is_doing(
        self, tmp_path, monkeypatch, action: str, error: str
    ) -> None:
        import openfollow.services as services_module

        monkeypatch.setattr(services_module, "clear_detached_update_state", lambda: None)
        queue = WebCommandQueue()
        queue.take_power(action)
        with _serve(tmp_path, monkeypatch, command_queue=queue) as (_server, base):
            _status, body = _post(base, "/section/general/deb-update")
        assert body["error"] == error

    def test_an_unwired_station_cannot_do_it(self, tmp_path, monkeypatch) -> None:
        with _serve(tmp_path, monkeypatch) as (_server, base):
            status, body = _post(base, "/api/station/restart")
        assert (status, body["error"]) == (409, NOT_OFFERED.error)

    def test_a_handler_that_raises_is_a_refusal_not_a_500(self, tmp_path, monkeypatch) -> None:
        def handler(_action: str) -> None:
            raise RuntimeError("boom")

        with _serve(tmp_path, monkeypatch, station_power_handler=handler) as (_server, base):
            status, body = _post(base, "/api/station/restart")
        assert status == 409
        assert (body["error"], body["action"]) == (
            "The station could not be restarted or shut down.",
            "Details in Logs.",
        )

    @pytest.mark.parametrize(
        ("offered", "buttons"),
        [
            (frozenset(), ["Restart OpenFollow"]),
            (frozenset({RESTART}), ["Restart OpenFollow", "Restart Station"]),
            (frozenset({SHUTDOWN}), ["Restart OpenFollow", "Shut Down Station"]),
            (frozenset({RESTART, SHUTDOWN}), ["Restart OpenFollow", "Restart Station", "Shut Down Station"]),
        ],
    )
    def test_overview_lists_only_what_this_station_can_do(
        self, tmp_path, monkeypatch, offered: frozenset[str], buttons: list[str]
    ) -> None:
        with _serve(tmp_path, monkeypatch, station_power_provider=lambda: offered) as (_server, base):
            html = _get(base, "/")
        assert _power_buttons(html) == buttons
        group = html[html.index('id="diagnostics-power"') : html.index('id="tab-general"')]
        assert "not available" not in group.lower()

    def test_they_sit_on_overview_below_bundle_and_tools(self, tmp_path, monkeypatch) -> None:
        with _serve(tmp_path, monkeypatch, station_power_provider=lambda: frozenset({RESTART, SHUTDOWN})) as (
            _server,
            base,
        ):
            html = _get(base, "/")
        overview = html[html.index('id="tab-overview"') : html.index('id="tab-general"')]
        assert overview.index("Bundle &amp; tools") < overview.index('id="diagnostics-power"')
        assert html.count('openfollowStationShutdown()"') == 1

    def test_a_provider_that_raises_lists_only_restart_openfollow(self, tmp_path, monkeypatch) -> None:
        def provider() -> frozenset[str]:
            raise RuntimeError("sudo exploded")

        with _serve(tmp_path, monkeypatch, station_power_provider=provider) as (_server, base):
            html = _get(base, "/")
        assert _power_buttons(html) == ["Restart OpenFollow"]
