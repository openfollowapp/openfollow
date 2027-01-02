# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station as the checks see it: its web interface, its settings and its busy entry, all over ssh."""

from __future__ import annotations

import base64
import contextlib
import json
import queue
import re
import shlex
import subprocess
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import picture

# Read once: station-check.sh replaces the files, also for a command given while a run is going on.
AGENT = Path(__file__).with_name("agent.py").read_text(encoding="utf-8")
# Beside station_check/ on the test Pi, in scripts/ in a checkout.
BUSY = next(
    path.read_text(encoding="utf-8")
    for path in (Path(__file__).parents[1] / "station_busy.py", Path(__file__).parents[3] / "station_busy.py")
    if path.exists()
)
SSH = (
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=5",
    "-o",
    "ServerAliveCountMax=3",
)
HELD = 3  # station_busy.py: someone else holds the station
READY_S = 90.0
# Without a gamepad OpenFollow 0.6.0 looks for one every 2 s in its first 16 s, and each look halts the markers.
SETTLE_S = 20.0
CLOSE_S = 120.0  # the station may be in the middle of changing its settings


class CheckFailed(Exception):
    """OpenFollow did not do what the check expects."""


class StationError(CheckFailed):
    """The station refused or did not answer a request."""


class RigError(Exception):
    """The test setup did not work, which says nothing about OpenFollow."""


class StationLost(RigError):
    """The ssh connection to the station ended."""


class Motion:
    """Where markers were over time: per marker, tuples of seconds, x, y and z."""

    def __init__(self) -> None:
        self.samples: dict[int, list[tuple[float, float, float, float]]] = {}
        self.begun = time.monotonic()  # here, while the samples count on the station

    def of(self, marker: int) -> list[tuple[float, float, float, float]]:
        samples = self.samples.get(marker, [])
        if len(samples) < 2:
            raise StationError(f"the station did not say where marker {marker} is")
        return samples

    def moved(self, marker: int) -> tuple[float, float, float]:
        """How far the marker is from where it began, per axis."""
        samples = self.of(marker)
        first, last = samples[0], samples[-1]
        return last[1] - first[1], last[2] - first[2], last[3] - first[3]

    def speed(self, marker: int, axis: int) -> float:
        """The speed along ``axis`` (0 to 2) in the middle half of the way, so start and stop do not count."""
        samples = self.of(marker)
        begin, way = samples[0][axis + 1], self.moved(marker)[axis]
        middle = [s for s in samples if way and 0.25 <= (s[axis + 1] - begin) / way <= 0.75]
        if len(middle) < 2 or middle[-1][0] == middle[0][0]:
            return 0.0
        return (middle[-1][axis + 1] - middle[0][axis + 1]) / (middle[-1][0] - middle[0][0])


class Station:
    def __init__(self, host: str, data_dir: str, python: str) -> None:
        self.host, self.data_dir, self.python = host, data_dir, python
        self._agent: subprocess.Popen[str] | None = None
        self._asked = 0
        self.motions: list[Motion] = []
        self._answers: queue.SimpleQueue[str | None] = queue.SimpleQueue()

    # -- the connection --------------------------------------------------------

    def connect(self) -> None:
        self.close()
        load = f"import sys; exec(compile(sys.stdin.read({len(AGENT)}), 'agent.py', 'exec'))"
        command = shlex.join([self.python, "-I", "-u", "-c", load, self.data_dir])
        agent = subprocess.Popen(
            [*SSH, self.host, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            start_new_session=True,  # Ctrl-C ends the run, not the connection its cleanup needs
        )  # fmt: skip
        answers: queue.SimpleQueue[str | None] = queue.SimpleQueue()

        def read() -> None:
            assert agent.stdout is not None
            for line in agent.stdout:
                answers.put(line)
            answers.put(None)

        threading.Thread(target=read, daemon=True).start()
        self._agent, self._answers = agent, answers
        assert agent.stdin is not None
        with contextlib.suppress(OSError):
            agent.stdin.write(AGENT)
            agent.stdin.flush()
        self.call("time")

    @property
    def connected(self) -> bool:
        return self._agent is not None

    def close(self) -> None:
        """End the connection, letting the station finish what it is doing."""
        if self._agent is None:
            return
        agent, self._agent = self._agent, None
        assert agent.stdin is not None
        with contextlib.suppress(OSError):
            agent.stdin.close()
        try:
            agent.wait(timeout=CLOSE_S)
        except subprocess.TimeoutExpired:
            agent.kill()
            agent.wait()

    def drop(self) -> None:
        """End the connection at once: there is nothing on the other side any more."""
        if self._agent is not None:
            self._agent.kill()
            self.close()

    def call(self, op: str, *, timeout: float = 30.0, **values: Any) -> Any:
        agent = self._agent
        if agent is None:
            raise StationLost("not connected to the station")
        assert agent.stdin is not None
        self._asked += 1
        answer: dict[str, Any] = {}
        deadline = time.monotonic() + timeout
        try:
            agent.stdin.write(json.dumps({"id": self._asked, "op": op, **values}) + "\n")
            agent.stdin.flush()
            while answer.get("id") != self._asked:  # an older one was asked for by a call that was interrupted
                line = self._answers.get(timeout=max(0.0, deadline - time.monotonic()))
                if line is None:
                    raise BrokenPipeError
                answer = json.loads(line)
        except (OSError, queue.Empty) as exc:
            self.close()
            raise StationLost(f"no answer from the station to {op}") from exc
        if "error" in answer:
            raise StationError(f"{op}: {answer['error']}")
        return answer["ok"]

    # -- what it says ------------------------------------------------------------

    def get(self, path: str) -> Any:
        return self.call("http", path=path)

    def post(self, path: str, body: Any) -> Any:
        return self.call("http", path=path, body=body)

    def submit(self, path: str, **form: str) -> Any:
        return self.call("http", path=path, form=form)

    def stats(self) -> dict[str, Any]:
        stats: dict[str, Any] = self.get("/api/stats")
        return stats

    def position(self, marker: int) -> tuple[float, float, float]:
        place = self.get(f"/api/paths/marker/{marker}")
        return place["x"], place["y"], place["z"]

    def is_at(self, marker: int, place: Sequence[float], within: float = 0.005) -> bool:
        return all(abs(is_ - wanted) <= within for is_, wanted in zip(self.position(marker), place, strict=True))

    def place(self, places: Mapping[int, Sequence[float]]) -> None:
        """Put each marker in its place over OSC, which needs none of the devices the checks are about."""
        self.call("osc", messages=[[f"/marker/{marker}", *place] for marker, place in places.items()])
        self.wait_until("the move over OSC", lambda: all(self.is_at(*item) for item in places.items()), 3)

    def screenshot(self) -> list[tuple[float, float, float]]:
        """The Operator Screen as the station's compositor has it, in the blocks of ``Picture.blocks``."""
        return picture.ppm_blocks(zlib.decompress(base64.b64decode(self.call("screenshot"))))

    def project(self, *places: Sequence[float], video: picture.Box = picture.WHOLE) -> list[tuple[float, float]]:
        """Where places on the stage are in the picture of the capture card, which shows the video in that box."""
        left, top, right, bottom = video
        body = {"w": right - left, "h": bottom - top, "points": [list(place) for place in places]}
        return [(left + x, top + y) for x, y in self.post("/api/scene/project", body)["points"]]

    def marker_names(self) -> dict[int, str]:
        """What the outputs call each marker of the catalog; one without a name goes by its number."""
        return {
            entry["id"]: entry["name"] or f"Marker {entry['id']}"
            for entry in self.get("/api/markers/catalog")["entries"]
        }

    def slot(self, number: int) -> dict[str, Any]:
        """What is in controller slot ``number``, empty when there is none."""
        items = self.stats()["controllers"]["items"]
        return next((item for item in items if item["controller_index"] == number - 1), {})

    def speed(self, number: int) -> float:
        """The speed the controller in slot ``number`` moves its marker at."""
        return round(self.slot(number).get("effective_speed", 0.0), 3)

    def keyboards(self) -> int:
        """How many keyboards OpenFollow reads."""
        return self.stats()["keyboard"]["devices"] or 0

    def fader(self, number: int) -> tuple[float, bool]:
        """The value of a virtual fader, and whether its device has picked it up."""
        page = self.get("/section/midi/faders/values")
        found = re.search(rf'id="midi-fader-strip-value-{number}"[^>]*>([\d.]+)<span[^>]*?( data-picked-up)?>', page)
        if found is None:
            raise StationError(f"the station shows no fader {number}")
        return float(found[1]), found[2] is not None

    def lock(self, locked: bool) -> None:
        self.post("/api/surface-lock", {"locked": locked})
        self.wait_until(f"Surface Lock {'on' if locked else 'off'}", lambda: self.locked() == locked, 3)

    def locked(self) -> bool:
        locked: bool = self.stats()["surface_lock"]["locked"]
        return locked

    @contextlib.contextmanager
    def track(self, *markers: int) -> Iterator[Motion]:
        """Record the markers inside the block; the motion can be read after it."""
        self.call("track", markers=list(markers))
        motion = Motion()
        self.motions.append(motion)
        try:
            yield motion
        finally:
            for marker, *sample in self.call("track_stop"):
                motion.samples.setdefault(marker, []).append(tuple(sample))

    def wait_until(self, what: str, true: Callable[[], bool], seconds: float) -> None:
        """Ask until ``true``; what the station refuses meanwhile counts as not yet."""
        deadline = time.monotonic() + seconds
        reason = ""
        while True:
            try:
                if true():
                    return
                reason = ""
            except StationError as exc:
                reason = f" ({exc})"
            if time.monotonic() >= deadline:
                raise StationError(f"{what} did not happen within {seconds:.0f} s{reason}")
            time.sleep(0.1)

    def wait_boot(self, earlier: str = "", seconds: float = READY_S) -> None:
        """Connect to a station that is starting: its boot id is not ``earlier``."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                self.connect()
                if self.call("boot_id") != earlier:
                    return
                self.drop()
            except (StationError, StationLost):
                pass
            time.sleep(1)
        raise StationError(f"the station did not start within {seconds:.0f} s")

    def wait_ready(self) -> None:
        """Wait until OpenFollow answers and its frame clock runs."""

        def running() -> bool:
            playback = self.stats()["playback"]
            return playback["frame_count_total"] > 0 and not playback["stalled"]

        self.wait_until("the start of OpenFollow", running, READY_S)

    def restart(self) -> None:
        """Start OpenFollow again with the settings it has; it answers when this returns, its start may go on."""
        self.call("restart", timeout=100)
        self.wait_ready()

    # -- its settings --------------------------------------------------------------

    def sockets(self) -> dict[str, str]:
        sockets: dict[str, str] = self.call("sockets")
        return sockets

    def load(self, profile: dict[str, Any], *, settle_s: float | None = None) -> None:
        """Lay ``profile`` over the station's settings and wait until OpenFollow runs evenly with them."""
        self.call("load", profile=profile, timeout=200)
        self.wait_ready()
        time.sleep(SETTLE_S if settle_s is None else settle_s)

    def restore(self, *, earlier: bool = False) -> bool:
        """Put the station's own settings back and wait for OpenFollow; ``False`` when none were saved."""
        restored: bool = self.call("restore", timeout=200, earlier=earlier)
        self.wait_ready()
        return restored

    # -- its busy entry --------------------------------------------------------------

    def busy(self, *words: str) -> tuple[int, str]:
        command = shlex.join(["python3", "-I", "-", *words])
        done = run_ssh([*SSH, self.host, command], BUSY)
        if done.returncode not in (0, HELD):
            raise StationLost(f"the station's busy entry could not be used: {done.stderr.strip()}")
        return done.returncode, done.stdout.strip()


def run_ssh(command: Sequence[str], text: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, input=text, capture_output=True, text=True, timeout=30, start_new_session=True)
    except subprocess.TimeoutExpired as exc:
        raise StationLost("the station does not answer") from exc
