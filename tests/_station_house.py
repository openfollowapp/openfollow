# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""A station, its camera, their plugs, a 3D Mouse and the capture card, on a clock of their own."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tests._station_screen import HEIGHT, WIDTH, ball, yuyv

FAR = 1e9
BOOT_S = 30.0  # from the power to OpenFollow


class Plug:
    def __init__(self, house: House, watts: float) -> None:
        self._house, self._watts, self.off_from, self.off_until = house, watts, FAR, FAR

    def cut(self, seconds: float) -> None:
        self.off_from, self.off_until = self._house.now, self._house.now + seconds
        if self is self._house.mains and self._house.fault != "the power stays":
            self._house.lose_power(self.off_until)

    def restore(self) -> None:
        self.off_until = min(self.off_until, self._house.now)

    def is_on(self) -> bool:
        return not self.off_from <= self._house.now < self.off_until

    def watts(self) -> float:
        if self is self._house.mains and self._house.halted_from <= self._house.now:
            dips = self._house.fault == "it hangs while it shuts down" and self._house.now % 4 > 2
            return (6.0 if dips else 1.9) if self.is_on() else 0.0
        return self._watts if self.is_on() or self._house.fault == "the power stays" else 0.0

    def wait_below(self, watts: float, wait_s: float) -> float:
        if self.watts() >= watts:
            raise self._house.tool.station.RigError(f"the station still draws {self.watts()} W")
        return 0.0


class House:
    """``fault`` is what is wrong with it."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> None:
        self.tool, self.fault, self.now = tool, fault, 100.0
        self.camera, self.mains = Plug(self, 1.7), Plug(self, 6.2)
        self.started, self.up_from, self.boot, self.halted_from = 0.0, 0.0, 1, FAR
        self.connected, self.plugged, self.pushed = True, True, False
        self.places = {1: [0.0, 0.0, 1.6], 2: [0.0, 0.0, 1.6]}
        self.settings, self.saving = {"psn.port": "a", "marker catalog": "c"}, False
        self.recordings: dict[str, dict[str, Any]] = {}
        self.motions: list[Any] = []
        self.played, self.unplugged = "", FAR
        self.picos = {1: self}
        self._motion: Any = None
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)
        for module in (
            tool.moves,
            *(getattr(tool, name) for name in ("video", "power", "base", "long") if name in vars(tool)),
        ):
            monkeypatch.setattr(module, "time", clock)
        rig = tool.runner.Rig(receivers=self, card=self, camera_plug=self.camera, station_plug=self.mains)
        self.context = tool.runner.Context(self, self.picos, rig)

    # -- its power

    def lose_power(self, until: float) -> None:
        self._start_at(until + BOOT_S)
        if self.fault == "the settings are half saved":
            self.settings |= {"grid.max_height": "1.0", "grid.origin_length": "2.0"}
        if self.fault == "a setting is lost":
            del self.settings["psn.port"]
        if self.fault == "the catalog is lost":
            self.settings["marker catalog"] = "empty"
        for each in self.recordings.values():
            if each["until"] is None:
                each |= {"until": self.now, "state": "interrupted"}

    def _start_at(self, at: float) -> None:
        self.up_from = self.started = FAR if self.fault == "it stays off" else at
        self.boot += self.fault != "it never went off"
        self.halted_from, self.saving = FAR, False

    def _up(self) -> bool:
        return self.now >= self.up_from and self.now < self.halted_from

    def drop(self) -> None:
        self.connected = False

    def wait_boot(self, earlier: str, seconds: float) -> None:
        self.connected = True
        self.wait_until("the start", lambda: self._up() and f"boot {self.boot}" != earlier, seconds)

    def wait_ready(self) -> None:
        pass

    # -- the agent

    def call(self, op: str, timeout: float = 0, **values: Any) -> Any:
        if not (self.connected and self._up()):
            raise self.tool.station.StationLost(f"no answer from the station to {op}")
        return getattr(self, f"_{op}")(**values)

    def _camera_light(self) -> float | None:
        return {"a dark room": 3.0, "a silent camera": None}.get(self.fault, 90.0)

    def _boot_id(self) -> str:
        return f"boot {self.boot}"

    def _in_use(self, own_recording: str) -> str:
        if self.fault == "OpenFollow does not say":
            raise self.tool.station.StationError("in_use: timed out")
        if self.fault == "someone logged in":
            return self.fault
        return "a recording" if set(self._running()) - {own_recording} else ""

    def _own_recording(self, name: str) -> None:
        assert name in self.recordings

    def _running(self) -> list[str]:
        others = ["another"] if self.fault == "someone records" else []
        return others + [name for name, each in self.recordings.items() if each["until"] is None]

    def _digests(self) -> dict[str, str]:
        return dict(self.settings)

    def _failed_services(self) -> list[str]:
        return ["some.service"] if self.fault == "a service failed" and self.boot > 1 else []

    def _keep_saving(self, path: str, bodies: Any) -> None:
        self.saving = True

    def _saves(self) -> int:
        if self.fault == "OpenFollow refuses to save":
            raise self.tool.station.StationError("saves: OpenFollow refused to save after 1 times")
        return 9 if self.saving else 0

    def _recording(self, name: str) -> dict[str, Any]:
        each = self.recordings[name]
        lasts = each["until"] - each["from"]
        plays = lasts / 2 if self.fault == "half the recording plays" else lasts - 1
        state = "recording" if self.fault == "the recording still counts as running" else each["state"]
        files = [{"started_s": 1.5}, {"started_s": None}]
        return {"about": {"state": state, "files": files}, "videos": [[100, plays - 11.5], [300, 10.0]]}

    def _time(self) -> float:
        return self.now

    def _play(self, rows: str) -> None:
        self.played = rows

    def _play_stop(self) -> bool:
        self.played = ""
        return self.fault != "the movement ends"

    def _memory(self) -> float:
        growth = 60 if self.fault == "the memory grows" else 5
        return 400 + 100 * min(1.0, self.now / 1200) + growth * self.now / 3600

    def _log_errors(self, since: float) -> list[str]:
        outage = since <= self.camera.off_from < self.now
        lines = ["[ERROR] cannot reach the camera"] if outage else []
        if self.fault == "a crash without the camera" and outage:
            lines.append("Traceback of a crash")
        if self.fault == "an error without the 3D Mouse" and since <= self.unplugged < self.now:
            lines.append("[ERROR] no mouse")
        if self.fault == "the log has errors" and since <= 9000 < self.now:
            lines.append("[ERROR] broken")
        return lines

    # -- the receivers

    @contextlib.contextmanager
    def record(self) -> Iterator[Any]:
        begun, last = self.now, SimpleNamespace(until=0.0)
        rate = 58.0

        def frames(output: str) -> list[Any]:
            if self.fault == f"{output} is unreadable":
                raise self.tool.outputs.Unreadable("a bit is wrong")
            slow = self.fault == f"{output} is slow" and begun > 5000
            return [SimpleNamespace(systems=set())] * round((last.until - begun) * (20.0 if slow else rate))

        yield SimpleNamespace(frames=frames)
        last.until = self.now

    # -- the web interface

    def post(self, path: str, body: Any) -> Any:
        if path == "/api/config/grid":
            self.settings |= {f"grid.{name}": str(value) for name, value in body.items()}
        elif path.startswith("/api/station/"):
            if path.endswith("restart"):
                self._start_at(self.now + BOOT_S)
            elif self.fault != "it does not shut down":
                self.halted_from = self.now + 5
            raise self.tool.station.StationLost("no answer from the station to http")
        elif path.endswith("start"):
            name = f"recording {len(self.recordings) + 1}"
            self.recordings[name] = {"from": self.now, "until": None, "state": "recording"}
            return {"name": name}
        return {}

    def get(self, path: str) -> dict[str, Any]:
        assert path == "/api/recording"
        running = self._running()
        can_start = not running and self.fault != "the disk is full"
        return {
            "state": "recording" if running else "idle",
            "name": running[0] if running else None,
            "elapsed_s": self.now - self.recordings.get(running[0], {"from": 0})["from"] if running else 0.0,
            "can_start": can_start,
            "reason": None if can_start else self.fault,
        }

    def video(self) -> bool:
        lost = self.camera.off_from + (60 if self.fault == "the loss is reported late" else 4)
        back = self.camera.off_until + (500 if self.fault == "the camera stays lost" else 15)
        return not lost <= self.now < back

    def _menu(self) -> bool:
        late = self.fault == "the settings stay closed"
        return self.started > self.camera.off_from and self.now > self.started + 5 and not self.video() and not late

    def stats(self) -> dict[str, Any]:
        reason = "lost" if self.fault == "a failure is reported" else ""
        size = 0 if self.fault == "the video has no size" else 1920
        video = {"connected": self.video(), "phase": "decoding", "failure_text": reason, "source_fps": 30.0}
        rate = 30 if self.fault == "the frame clock is slow" else 60
        return {
            "timestamp": self.now,
            "video": video | {"resolution": {"width": size}},
            "playback": {"frame_count_total": round(self.now * rate)},
            "system": {
                "temperature_c": 85.0 if self.fault == "the Pi is hot" else 60.0,
                "power": {"under_voltage": self.fault == "undervoltage", "throttled": False},
            },
            "network": {"senders": []},
        }

    def slot(self, _number: int) -> dict[str, Any]:
        return {"connected": self.plugged}

    def wait_until(self, what: str, true: Any, seconds: float) -> None:
        end = self.now + seconds
        while not true():
            if self.now >= end:
                raise self.tool.station.StationError(f"{what} did not happen within {seconds:.0f} s")
            self.sleep(0.1)

    def restart(self) -> None:
        self.started = self.now

    def place(self, places: dict[int, Any]) -> None:
        self.places |= {marker: list(place) for marker, place in places.items()}

    def position(self, marker: int) -> tuple[float, ...]:
        return tuple(self.places[marker])

    def project(self, *places: Any) -> list[tuple[float, float]]:
        return [(960.0 - 90 * x, 700.0 - 60 * y - 80 * z) for x, y, z in places]

    @contextlib.contextmanager
    def track(self, *markers: int) -> Iterator[Any]:
        self._motion = self.tool.station.Motion()
        self._motion.samples = {marker: [(self.now, *self.places[marker])] for marker in markers}
        yield self._motion
        self._motion = None

    # -- the 3D Mouse

    def do(self, command: str) -> None:
        stuck = self.fault == "the marker does not follow" and not (self.video() and self.boot == 1)
        self.pushed = command != "release" and not stuck and not self._menu()

    def unplug(self) -> None:
        self.unplugged = self.now
        self.plugged = False

    def plug(self, _device: str) -> None:
        self.plugged = self.fault != "the 3D Mouse stays lost"

    def sleep(self, seconds: float) -> None:
        if self._motion is None:
            self.now += seconds
            return
        for _ in range(round(seconds / 0.02)):
            self.now += 0.02
            self.places[1][0] += 0.04 * self.pushed
            for marker, samples in self._motion.samples.items():
                samples.append((self.now, *self.places[marker]))

    # -- the capture card

    def next(self) -> Any:
        image = np.full((HEIGHT, WIDTH, 3), 90, dtype=np.uint8)
        lost = not self.video()
        if (
            (lost and (self.started > self.camera.off_from or self.fault == "the picture is gone"))
            or (not lost and self.camera.off_until < self.now and self.fault == "the picture stays black")
            or self.fault in ("a dark room", "a silent camera")
        ):
            image[:] = 0
        if lost and not self.started > self.camera.off_from and self.fault != "nothing says so":
            image[440:640, 660:1260] = 30
        if self._menu():
            image[340:400, 540:1380] = (92, 18, 22)
        elif self.fault != "no marker on HDMI":
            ball(image, *self.project(self.places[1])[0], (255, 255, 0), 16)
        return self.tool.picture.Picture(yuyv(image))

    def newest(self) -> Any:
        return self.tool.picture.Picture(b"") if self.fault != "no capture card" else None
