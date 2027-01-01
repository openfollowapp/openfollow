# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the station checks object to when the station restarts, shuts down or loses its power."""

from __future__ import annotations

import importlib
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._station_house import House

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
_CHECKS = ("restart", "shutdown", "loss_idle", "loss_saving", "loss_recording", "loss_together")


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("runner", "station", "picture", "moves", "agent", "checks.base", "checks.power")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


@pytest.mark.unit
@pytest.mark.parametrize("name", _CHECKS)
def test_a_station_that_starts_as_it_was_passes(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    house = House(tool, monkeypatch)
    getattr(tool.power, name)(house.context)
    assert house.boot == 2 and house.mains.is_on() and house.camera.is_on()
    assert {"ssh", "web", "running"} <= set(house.context.pictures)
    assert house.context.values["web_after_s"] >= 29
    assert house.context.recordings == list(house.recordings)  # the run deletes them
    assert house.context.fresh == (name != "loss_saving")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        ("restart", "it never went off", "the start did not happen"),
        ("restart", "it stays off", "the start did not happen"),
        ("restart", "a service failed", "failed services: some.service"),
        ("restart", "the marker does not follow", "after the start: marker 1 moved at 0.00"),
        ("shutdown", "it does not shut down", "the shutdown did not happen"),
        ("shutdown", "it hangs while it shuts down", "the shutdown did not happen"),
        ("shutdown", "a setting is lost", "changed since: psn.port"),
        ("loss_idle", "it stays off", "the start did not happen"),
        ("loss_idle", "it never went off", "the start did not happen"),
        ("loss_idle", "a setting is lost", "changed since: psn.port"),
        ("loss_idle", "the catalog is lost", "changed since: marker catalog"),
        ("loss_saving", "the settings are half saved", "changed since: grid"),
        ("loss_saving", "the catalog is lost", "changed since: marker catalog"),
        ("loss_saving", "OpenFollow refuses to save", "refused to save"),
        ("loss_recording", "half the recording plays", "s play"),
        ("loss_recording", "the recording still counts as running", "the recording is recording"),
        ("loss_together", "the camera stays lost", "the video of the camera did not happen"),
        ("loss_together", "a setting is lost", "changed since: psn.port"),
    ],
)
def test_a_power_check_finds(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    house = House(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        getattr(tool.power, name)(house.context)


@pytest.mark.unit
@pytest.mark.parametrize("fault", ["someone logged in", "someone records", "OpenFollow does not say"])
@pytest.mark.parametrize("name", _CHECKS)
def test_a_station_someone_else_may_use_keeps_its_power(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str
) -> None:
    house = House(tool, monkeypatch, fault)
    with pytest.raises(tool.station.RigError):
        getattr(tool.power, name)(house.context)
    assert house.boot == 1 and house.mains.off_from > house.now
    assert house.mains.is_on()
    assert house.camera.off_from > house.now or fault != "someone records"  # not even for a moment
    assert house.context.recordings == list(house.recordings)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        ("loss_idle", "the power stays", "the station still draws"),
        ("loss_recording", "the disk is full", "the station cannot record: the disk is full"),
    ],
)
def test_a_rig_that_fails_is_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    with pytest.raises(tool.station.RigError, match=reason):
        getattr(tool.power, name)(House(tool, monkeypatch, fault).context)


@pytest.mark.unit
def test_a_shutdown_that_is_interrupted_leaves_no_station_off(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    house = House(tool, monkeypatch)

    def interrupted() -> float:
        house.sleep(10)  # by now it is off
        raise KeyboardInterrupt

    monkeypatch.setattr(house.mains, "watts", interrupted)
    with pytest.raises(KeyboardInterrupt):
        tool.power.shutdown(house.context)
    house.sleep(60)
    house.connected = True
    assert house.boot == 2 and house.call("in_use", own_recording="") == ""


# --------------------------------------------------------------------------- #
# What the station says
# --------------------------------------------------------------------------- #


@pytest.fixture
def agent(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("HOME", str(tmp_path))  # on a Pi the real one names the gate that runs this
    monkeypatch.setattr(tool.agent, "MACHINE_ID", tmp_path / "machine-id")
    (tmp_path / "machine-id").write_text("one\n", encoding="utf-8")
    (tmp_path / "config.toml").write_text('web_pin = "2468"\n[grid]\nwidth = 12.0\n', encoding="utf-8")
    (tmp_path / "markers.toml").write_text("[[marker]]\nid = 1\n", encoding="utf-8")
    return tool.agent.Agent(tmp_path)


@pytest.mark.unit
def test_the_sums_name_what_changed_and_tell_no_value(agent: Any, tmp_path: Path) -> None:
    before = agent.op_digests()
    assert set(before) == {"web_pin", "grid.width", "marker catalog"}
    assert "2468" not in json.dumps(before) and before == agent.op_digests()
    (tmp_path / "config.toml").write_text('web_pin = "2468"\n[grid]\nwidth = 13.0\n', encoding="utf-8")
    (tmp_path / "markers.toml").write_text("", encoding="utf-8")
    after = agent.op_digests()
    assert {name for name in before if before[name] != after[name]} == {"grid.width", "marker catalog"}
    (tmp_path / "machine-id").write_text("another\n", encoding="utf-8")
    assert agent.op_digests()["web_pin"] != before["web_pin"]  # a sum of the PIN alone could be found by trying


@pytest.mark.unit
@pytest.mark.parametrize(
    ("records", "updating", "sessions", "own_recording", "wanted"),
    [
        (None, False, {}, "", ""),
        ("other", False, {}, "", "a recording"),
        ("other", False, {}, "own", "a recording"),
        ("own", False, {}, "own", ""),
        ("own", True, {}, "own", "an update"),
        (None, False, {"7": "Remote=yes\nState=active"}, "", "someone logged in"),
        (None, False, {"7": "Remote=yes\nState=closing"}, "", ""),
        (None, False, {"7": "Remote=no\nState=active"}, "", ""),
        (None, False, {"5": "Remote=yes\nState=active"}, "", ""),  # this one
    ],
)
def test_what_a_cut_would_end(
    tool: SimpleNamespace,
    agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    records: str | None,
    updating: bool,
    sessions: dict[str, str],
    own_recording: str,
    wanted: str,
) -> None:
    def run(command: list[str], **_options: Any) -> Any:
        if command[:2] == ["systemctl", "is-active"]:
            return SimpleNamespace(returncode=0 if updating else 3)
        if command[1] == "list-sessions":
            return SimpleNamespace(stdout="".join(f"{session} 1000 openfollow\n" for session in sessions))
        return SimpleNamespace(stdout=sessions[command[2]] + "\n")

    monkeypatch.setenv("XDG_SESSION_ID", "5")
    state = {"state": "recording" if records else "idle", "name": records}
    monkeypatch.setattr(agent, "op_http", lambda _path: state)
    monkeypatch.setattr(agent, "_gate", lambda: False)
    monkeypatch.setattr(tool.agent, "subprocess", SimpleNamespace(run=run))
    assert agent.op_in_use(own_recording) == wanted
    monkeypatch.setattr(agent, "_gate", lambda: True)
    assert agent.op_in_use(own_recording) == "a gate"


@pytest.mark.unit
def test_an_openfollow_that_does_not_answer_is_not_taken_for_idle(
    tool: SimpleNamespace, agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def silent(_path: str) -> None:
        raise TimeoutError("timed out")

    monkeypatch.setattr(agent, "op_http", silent)
    assert agent.op_occupied() == ""  # enough to begin a run, which ends no recording
    nobody = SimpleNamespace(returncode=3, stdout="")
    monkeypatch.setattr(tool.agent, "subprocess", SimpleNamespace(run=lambda *_, **_options: nobody))
    with pytest.raises(TimeoutError):
        agent.op_in_use()


@pytest.mark.unit
def test_a_recording_is_played_from_the_disk(
    tool: SimpleNamespace, agent: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "recordings" / "one"
    folder.mkdir(parents=True)
    (folder / "recording.json").write_text('{"state": "interrupted"}', encoding="utf-8")
    for number in (2, 1):
        (folder / f"one-0{number}.mkv").write_bytes(b"")
    asked = []

    def run(command: list[str], env: dict[str, str], **_options: Any) -> Any:
        asked.append((Path(command[-1]).name, env["GST_PLUGIN_FEATURE_RANK"]))
        return subprocess.CompletedProcess(command, 0, stdout=f"{len(asked) * 100} 4.5\n")

    monkeypatch.setattr(tool.agent, "NVME_RECORDINGS", tmp_path / "no-nvme")
    monkeypatch.setattr(tool.agent.subprocess, "run", run)
    found = agent.op_recording("one")
    assert found == {"about": {"state": "interrupted"}, "videos": [[100, 4.5], [200, 4.5]]}
    assert asked == [("one-01.mkv", "v4l2slh265dec:NONE"), ("one-02.mkv", "v4l2slh265dec:NONE")]


@pytest.mark.unit
def test_settings_are_saved_in_turn(agent: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[Any] = []
    done, end = threading.Event(), threading.Event()

    def http(path: str, body: Any) -> None:
        posted.append((path, body))
        if len(posted) == 5:
            done.set()
            end.wait()  # the power goes before this one is answered

    monkeypatch.setattr(agent, "op_http", http)
    agent.op_keep_saving("/here", [1, 2])
    assert done.wait(10)
    assert posted == [("/here", 1), ("/here", 2)] * 2 + [("/here", 1)]
    assert agent.op_saves() == 4


@pytest.mark.unit
def test_an_openfollow_that_refuses_to_save_is_noticed(agent: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_path: str, _body: Any) -> None:
        raise OSError("refused")

    monkeypatch.setattr(agent, "op_http", refuse)
    with pytest.raises(RuntimeError, match="refused to save after 0 times"):
        agent.op_saves()
    agent.op_keep_saving("/here", [1])
    agent._saving.join(10)
    with pytest.raises(RuntimeError, match="refused to save after 0 times"):
        agent.op_saves()
