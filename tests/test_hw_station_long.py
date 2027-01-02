# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The show of three hours on the test Pi, and the test data it needs."""

from __future__ import annotations

import base64
import gzip
import hashlib
import importlib
import re
import struct
import sys
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._station_house import House
from tests.test_hw_station_picture import _TEST_PI


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("runner", "station", "picture", "moves", "agent", "testdata", "checks.outputs", "checks.long")
    tool = SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )
    monkeypatch.setattr(tool.long, "FOLDER", tmp_path)
    return tool


@pytest.fixture
def show(tmp_path: Path) -> Path:
    """Two markers for a moment, with an interval of a quarter of an hour cut out."""
    folder = tmp_path / "show-2h"
    folder.mkdir()
    for marker in (1, 2):
        rows = [f"{at},{marker},{place},1.5,9,9,9,0,0,0,1" for at, place in ((0.0, 1.0), (0.25, 2.0), (900.0, 3.0))]
        text = "\n".join(["t,input_x,input_y,input_z,output_x,output_y,output_z,vx,vy,vz,light", *rows])
        (folder / f"marker{marker}.csv.gz").write_bytes(gzip.compress(text.encode()))
    return folder


def _rows(packed: str) -> list[tuple[float, ...]]:
    return list(struct.iter_unpack("<7f", zlib.decompress(base64.b64decode(packed))))


@pytest.mark.unit
def test_the_movement_goes_on_across_the_interval(tool: SimpleNamespace, show: Path) -> None:
    assert _rows(tool.long.movement(show)) == [
        (0.0, 1.0, 1.0, 1.5, 2.0, 1.0, 1.5),
        (0.25, 1.0, 2.0, 1.5, 2.0, 2.0, 1.5),
        (1.25, 1.0, 3.0, 1.5, 2.0, 3.0, 1.5),
    ]


@pytest.mark.unit
def test_the_station_plays_the_movement_until_it_is_told_to_stop(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []
    third = threading.Event()

    def osc(messages: Any) -> None:
        sent.append((time.monotonic(), messages))
        if len(sent) == 3:
            third.set()

    agent = tool.agent.Agent(tmp_path)
    monkeypatch.setattr(agent, "op_osc", osc)
    assert not agent.op_play_stop()  # nothing plays
    packed = zlib.compress(struct.pack("<7f", 0.0, 1, 2, 3, 4, 5, 6) + struct.pack("<7f", 0.25, 1, 2, 3, 4, 5, 7))
    agent.op_play(base64.b64encode(packed).decode())
    assert third.wait(10)
    assert agent.op_play_stop()
    count = len(sent)
    time.sleep(0.3)
    assert len(sent) == count
    first = [["/marker/1", 1.0, 2.0, 3.0], ["/marker/2", 4.0, 5.0, 6.0]]
    then = [["/marker/1", 1.0, 2.0, 3.0], ["/marker/2", 4.0, 5.0, 7.0]]
    assert [messages for _at, messages in sent[:3]] == [first, then, first]
    assert sent[1][0] - sent[0][0] >= 0.24


@pytest.mark.unit
def test_a_movement_that_ended_by_itself_is_noticed(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = tool.agent.Agent(tmp_path)
    monkeypatch.setattr(agent, "op_osc", lambda _messages: sys.exit())  # as quiet an end as a thread can have
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    agent.op_play(base64.b64encode(zlib.compress(struct.pack("<7f", *range(7)))).decode())
    agent._playing[0].join(10)
    assert not agent.op_play_stop()


@pytest.mark.unit
def test_a_show_without_trouble_passes(tool: SimpleNamespace, show: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    house = House(tool, monkeypatch)
    cuts, begun = [], house.now
    cut = house.camera.cut
    monkeypatch.setattr(house.camera, "cut", lambda seconds: (cuts.append(house.now), cut(seconds)))
    renewed, played = [], []
    play = house._play
    monkeypatch.setattr(house, "_play", lambda rows: (played.append(rows), play(rows)))
    house.context.renew = lambda: renewed.append(house.now)
    tool.long.show(house.context)
    assert len(renewed) > 170
    assert 3 * 3600 <= house.now - begun < 3 * 3600 + 300
    assert len(cuts) == 3 and house.plugged and house.camera.is_on()
    assert len(played) == 1 and _rows(played[0]) and not house.played  # it is over
    values = house.context.values
    assert (values["slowest_psn_per_s"], values["slowest_frames_per_s"], values["hottest_c"]) == (58.0, 60.0, 60.0)
    assert 0 < values["memory_growth_mb_per_h"] < 10  # what it takes at the start does not count


_EVENT = re.compile(r"(.+) lost at ([\d.]+) min with (\d+) MB and back at ([\d.]+) min with (\d+) MB")


@pytest.mark.unit
def test_the_report_says_when_the_memory_moved(
    tool: SimpleNamespace, show: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    house = House(tool, monkeypatch)
    begun, read = house.now, []
    memory = house._memory

    def grown() -> float:
        mb = memory() + 40 * (house.camera.off_until < house.now)
        read.append(f"{(house.now - begun) / 60:.1f}={mb:.0f}")
        return mb

    monkeypatch.setattr(house, "_memory", grown)
    tool.long.show(house.context)
    found = [_EVENT.fullmatch(event) for event in house.context.values["events"]]
    assert all(found)
    events = [
        (what, float(lost), int(held), float(back), int(then))
        for what, lost, held, back, then in map(re.Match.groups, found)
    ]
    assert [what for what, *_ in events] == ["camera", "3D Mouse"] * 3
    for number, (what, lost, held, back, then) in enumerate(events):
        planned, least = (25, 60 + 15) if what == "camera" else (40, 10)
        assert 0 <= lost - planned - number // 2 * 60 < 1.1  # minutes
        assert least / 60 - 0.1 <= back - lost < least / 60 + 0.2
        assert then - held - 40 * (number == 0) in (0, 1)  # it also grows on its own
        read.remove(f"{lost:.1f}={held}")
        read.remove(f"{back:.1f}={then}")
    assert house.context.values["memory_mb_by_minute"] == read and len(read) > 170


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fault", "last"),
    [
        ("the camera stays lost", r"camera lost at 25\.0 min with 502 MB"),
        ("the 3D Mouse stays lost", r"3D Mouse lost at 40\.\d min with 503 MB"),
    ],
)
def test_an_early_end_keeps_what_happened_until_then(
    tool: SimpleNamespace, show: Path, monkeypatch: pytest.MonkeyPatch, fault: str, last: str
) -> None:
    house = House(tool, monkeypatch, fault)

    def gone() -> bool:
        raise tool.station.StationLost("no answer from the station to play_stop")

    monkeypatch.setattr(house, "_play_stop", gone)  # the connection is found dead only here
    with pytest.raises(tool.station.RigError):
        tool.long.show(house.context)
    values = house.context.values
    assert re.fullmatch(last, values["events"][-1])
    assert len(values["memory_mb_by_minute"]) >= 25 and values["frames_per_s"]


@pytest.mark.unit
def test_a_camera_that_keeps_its_power_was_not_lost(
    tool: SimpleNamespace, show: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    house = House(tool, monkeypatch, "someone records")
    with pytest.raises(tool.station.RigError, match="the station is recording"):
        tool.long.show(house.context)
    assert house.context.values["events"] == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("the memory grows", "takes 60 MB more memory every hour"),
        ("the frame clock is slow", "after 0 min the frame clock made 30 steps"),
        ("otp is slow", "OTP brings 20 packets a second"),
        ("the Pi is hot", "the Pi has 85 degrees"),
        ("undervoltage", "lacks voltage"),
        ("the camera stays lost", "the video of the camera did not happen"),
        ("the 3D Mouse stays lost", "the 3D Mouse did not happen"),
        ("the movement ends", "the movement ended early"),
        ("the log has errors", "the log has errors:\n.*broken"),
        ("a crash without the camera", "the log has errors:\nTraceback of a crash"),
        ("an error without the 3D Mouse", "the log has errors:\n.*no mouse"),
        ("psn is unreadable", "a packet cannot be read: a bit is wrong"),
    ],
)
def test_the_show_finds(
    tool: SimpleNamespace, show: Path, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str
) -> None:
    house = House(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        tool.long.show(house.context)
    measured = house.context.values  # until then
    assert ("slowest_frames_per_s" in measured) == bool(measured["frames_per_s"])
    assert measured.get("hottest_c", 1) > 0  # nothing that was not measured looks like a failure
    assert not house.played  # nor do the markers move on in the next check


# --------------------------------------------------------------------------- #
# The test data
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_the_list_names_the_data_every_check_needs(tool: SimpleNamespace) -> None:
    known = tool.testdata.load_list()
    needed = {check.data for check in importlib.import_module("station_check.registry").load_checks().values()} - {""}
    assert needed and needed <= set(known)
    assert all(len(digest) == 64 for files in known.values() for digest in files.values())


@pytest.mark.unit
@pytest.mark.parametrize("kind", ['class = "secret"', ""])
def test_data_without_a_class_is_refused(tool: SimpleNamespace, tmp_path: Path, kind: str) -> None:
    path = tmp_path / "list.toml"
    path.write_text(f"[one]\n{kind}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="one needs a class: free, anonymised, internal"):
        tool.testdata.load_list(path)


@pytest.mark.unit
def test_data_that_is_missing_or_changed_is_not_used(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = {"one": {"a.csv": hashlib.sha256(b"a").hexdigest()}}
    monkeypatch.setattr(tool.testdata, "load_list", lambda _path: listed)
    assert tool.testdata.missing("one", tmp_path) == "the test data one"
    (tmp_path / "one").mkdir()
    (tmp_path / "one/a.csv").write_bytes(b"b")
    assert tool.testdata.missing("one", tmp_path) == "the test data one as it was, but a.csv changed"
    (tmp_path / "one/a.csv").write_bytes(b"a")
    assert tool.testdata.missing("one", tmp_path) == ""


# --------------------------------------------------------------------------- #
# What the station says
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_the_log_is_searched_for_errors(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = tool.agent.Agent(tmp_path)
    log = "a [INFO] error: none\nb [ERROR] broken\nTraceback (most recent call last):\nc [CRITICAL] gone\n"
    monkeypatch.setattr(agent, "op_log", lambda since: log if since == 5.0 else "")
    assert agent.op_log_errors(5.0) == ["b [ERROR] broken", "Traceback (most recent call last):", "c [CRITICAL] gone"]


@pytest.mark.unit
def test_the_memory_of_all_processes_counts(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = tmp_path / "cgroup/system.slice/openfollow.service"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("11\n12\n13\n", encoding="utf-8")
    for process, held in ((11, 300 * 1024), (12, 20 * 1024)):  # 13 has just ended
        (tmp_path / f"proc/{process}").mkdir(parents=True)
        status = f"Name:\tx\nVmRSS:\t999999 kB\nRssAnon:\t{held} kB\n"
        (tmp_path / f"proc/{process}/status").write_text(status, encoding="utf-8")
    monkeypatch.setattr(tool.agent, "PROC", tmp_path / "proc")
    monkeypatch.setattr(tool.agent, "CGROUPS", tmp_path / "cgroup")
    shown = SimpleNamespace(stdout="/system.slice/openfollow.service\n")
    monkeypatch.setattr(tool.agent, "subprocess", SimpleNamespace(run=lambda *_a, **_o: shown))
    assert tool.agent.Agent(tmp_path).op_memory() == 320.0
