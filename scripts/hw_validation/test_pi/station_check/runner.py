# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""One run: hold the station, swap its settings, run the checks, put everything back, write the report."""

from __future__ import annotations

import contextlib
import json
import signal
import socket
import time
import tomllib
import traceback
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from . import shown, testdata
from .capture import Capture
from .picture import Picture
from .plug import Plug
from .receivers import OSC, RTTRPM, Receivers
from .registry import Check
from .station import CheckFailed, RigError, Station, StationError

PROFILE = Path(__file__).with_name("station_profile.toml").read_text(encoding="utf-8")
BUSY_MINUTES = 30  # renewed before every check, so a run that died frees the station by itself
ANSWER_S = 60.0
START_S = 600.0  # a station that was just switched on, or a network that is
REACH_PAUSE_S = 20.0
RESTORE_TRIES = 6
DELETE_S = 60.0
RESTORE_PAUSE_S = 20.0
# The still picture in station_profile.toml, and what the checks that send a video need besides its address.
VIDEO = (
    "video_source_type", "testpattern_selected_media",
    "rtsp_url", "rtsp_user", "rtsp_password", "rtsp_orientation", "video_input_iface",
)  # fmt: skip
DEVICE = "mouse3d"  # what a Pico is that a check does not need
# What OpenFollow calls the controllers among the devices.
CONTROLLERS = {"mouse3d": "SpaceNavigator", "gamepad": "Logitech Dual Action", "xbox": "Xbox 360 Controller"}
HOME = (0.0, 0.0, 1.6)  # where every check begins, the default position in station_profile.toml
SPEED = 2.0  # marker_move_speeds there
RECOGNISE_S = {"midi": 4.0, "mouse": 2.0, "pointer": 2.0}  # after plugging: OpenFollow does not say that it sees them

PASSED, FAILED, UNSTABLE, ERROR, SKIPPED = "passed", "failed", "unstable", "error", "skipped"


class Port(Protocol):
    def send(self, command: str) -> str: ...

    def close(self) -> None: ...


class Pico:
    """A simulated USB device on the station."""

    def __init__(self, number: int, port: Port) -> None:
        self.number, self._port = number, port
        self.serial = f"OFTEST{number}"
        self._device = ""
        self.sent: list[tuple[float, str]] = []

    def do(self, *commands: str) -> dict[str, str]:
        """Send the commands; the values of the last reply."""
        reply = ""
        for command in commands:
            self.sent.append((time.monotonic(), command))
            try:
                reply = self._port.send(command)
            except (OSError, TimeoutError) as exc:
                raise RigError(f"Pico {self.number}: {exc}") from exc
            if not reply.startswith("ok"):
                raise RigError(f"Pico {self.number} refused {command!r}: {reply}")
        return dict(word.split("=", 1) for word in reply.split() if "=" in word)

    def plug(self, device: str, serial: str = "") -> bool:
        """Become ``device`` with nothing pressed; ``False`` when it was that already and stayed on the bus."""
        wanted = f"{device} {serial or self.serial}"
        if self._device == wanted and self.do("status").get("open") == "1":
            self.do("release")
            return False
        self._device = ""
        if self.do(f"plug {wanted}").get("open") != "1":
            raise RigError(f"Pico {self.number}: the station did not open the {device}")
        self._device = wanted
        return True

    def unplug(self) -> None:
        self.do("unplug")

    def press(self, button: str, seconds: float = 0.1) -> None:
        self.do(f"button {button} 1")
        time.sleep(seconds)
        self.do(f"button {button} 0")

    def close(self) -> None:
        self._port.close()


@dataclass
class Rig:
    """What is there besides the Picos. A check that needs a missing part is skipped."""

    receivers: Receivers | None = None
    card: Capture | None = None
    camera_plug: Plug | None = None
    station_plug: Plug | None = None
    test_video: bool | None = None  # whether this machine can send one


PARTS = {
    "receivers": "the receivers",
    "card": "the capture card",
    "camera_plug": "the plug of the camera",
    "station_plug": "the plug of the station",
    "test_video": "the packages for test videos",
}


class Context:
    """What a check works with."""

    def __init__(
        self,
        station: Station,
        picos: dict[int, Pico],
        rig: Rig | None = None,
        renew: Callable[[], None] = lambda: None,
    ) -> None:
        self.renew = renew  # to be called every few minutes, so the station does not count as free
        self.station, self.picos, self._rig = station, picos, rig or Rig()
        self.values: dict[str, Any] = {}
        self.limits: dict[str, str] = {}
        self.pictures: dict[str, Picture] = {}
        self.recordings: list[str] = []  # those the check made
        self.fresh = True

    @property
    def receivers(self) -> Receivers:
        """What the station sends to the network."""
        if self._rig.receivers is None:
            raise RigError("nothing receives the outputs")
        return self._rig.receivers

    @property
    def camera_plug(self) -> Plug:
        if self._rig.camera_plug is None:
            raise RigError("the camera has no plug")
        return self._rig.camera_plug

    def cut_camera(self, seconds: float) -> None:
        """Take the camera's power away, unless someone records what it shows."""
        if self.station.get("/api/recording")["state"] != "idle":
            raise RigError("the camera keeps its power: the station is recording")
        self.camera_plug.cut(seconds)

    @property
    def station_plug(self) -> Plug:
        if self._rig.station_plug is None:
            raise RigError("the station has no plug")
        return self._rig.station_plug

    @property
    def card(self) -> Capture:
        if self._rig.card is None:
            raise RigError("there is no capture card")
        return self._rig.card

    def picture(self) -> Picture:
        """What the station shows from now on."""
        picture = self.card.next()
        if picture is None:
            raise RigError("the capture card delivers no picture")
        return picture

    def keep_picture(self, name: str) -> None:
        """Put what the station shows now beside the report, whether the check passes or not."""
        if self._rig.card is not None and (picture := self._rig.card.newest()) is not None:
            self.pictures[name] = picture

    def record(self) -> str:
        """Start a recording; the run deletes it, and no other, once the check is over."""
        state = self.station.get("/api/recording")
        if not state["can_start"]:
            raise RigError(f"the station cannot record: {state['reason']}")
        self.recordings.append(self.station.post("/api/recording/start", {})["name"])
        self.station.call("own_recording", name=self.recordings[-1])
        return self.recordings[-1]

    def spend_settings(self) -> None:
        """Say that the check changes the station's settings, so the next one needs them loaded again."""
        self.fresh = False

    def note(self, name: str, value: Any, limit: str = "") -> None:
        """Keep a measured value for the report, with what the check wants it to be: ``at most 5``."""
        self.values[name] = value
        if limit:
            self.limits[name] = limit

    def expect(self, true: bool, otherwise: str) -> None:
        if not true:
            raise CheckFailed(otherwise)


@dataclass
class Attempt:
    outcome: str
    reason: str
    seconds: float
    values: dict[str, Any]
    limits: dict[str, str] = field(default_factory=dict)  # of some values, what they had to be
    files: list[str] = field(default_factory=list)
    pictures: str = shown.INTERNAL  # their class


@dataclass
class Result:
    name: str
    area: str
    title: str
    outcome: str
    attempts: list[Attempt] = field(default_factory=list)


@dataclass
class Run:
    started: float
    directory: Path
    about: dict[str, str] = field(default_factory=dict)
    results: list[Result] = field(default_factory=list)
    ended: float = 0.0
    trouble: list[str] = field(default_factory=list)
    settings: str = "not changed"
    by: str = ""  # who started it
    source: str = ""  # which version of the checks this is
    wanted: dict[str, Any] = field(default_factory=dict)  # the profile, areas and checks somebody asked for
    planned: int = 0  # how many checks it was to run
    plan: list[dict[str, Any]] = field(default_factory=list)  # those, each with its number of runs
    now: str = ""  # the check that is going on
    waits_for: str = ""  # what keeps it from beginning

    def clean(self) -> bool:
        return not self.trouble and all(result.outcome == PASSED for result in self.results)


class Stopped(BaseException):
    """The run was asked to end; no check may take it for a failure."""


class Signals:
    """The first Ctrl-C, ``stop`` or hangup raises ``Stopped``; later ones, and all once shielded, do nothing."""

    NUMBERS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def __init__(self) -> None:
        self._reason = ""
        self._waits = False

    def shield(self) -> None:
        for number in self.NUMBERS:
            signal.signal(number, signal.SIG_IGN)

    def stop(self, number: int, _frame: Any) -> None:
        self.shield()
        self._reason = f"stopped by {signal.Signals(number).name}"
        if not self._waits:
            self.check()

    @contextlib.contextmanager
    def later(self) -> Iterator[None]:
        """A signal that comes meanwhile counts afterwards."""
        self._waits = True
        try:
            yield
        finally:
            self._waits = False
        self.check()

    def check(self) -> None:
        """Raise again: an error during the cleanup of a check may have taken the place of ``Stopped``."""
        if self._reason:
            raise Stopped(self._reason)


@contextlib.contextmanager
def stop_on_signals() -> Iterator[Signals]:
    signals = Signals()
    previous = {number: signal.getsignal(number) for number in Signals.NUMBERS}
    for number in previous:
        signal.signal(number, signals.stop)
    try:
        yield signals
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


class Runner:
    def __init__(
        self,
        station: Station,
        picos: dict[int, Pico],
        run: Run,
        *,
        rig: Rig | None = None,
        log: Callable[[str], None],
    ) -> None:
        self.station, self.picos, self.run, self.log = station, picos, run, log
        self.rig = rig or Rig()
        # The same for every run from here: only one goes on at a time, and it follows one that died.
        self._busy_id = f"check-{socket.gethostname()}"
        self._fresh = False  # whether OpenFollow runs with the test settings as they are in the file
        self._own_video = False  # which settings those are
        self._recordings: list[str] = []  # those the checks made and nobody deleted yet
        self._own_keyboards = 0  # plugged into the station besides the Picos
        self.progress: Callable[[], None] = lambda: None  # called whenever ``run`` has news
        # Told whether somebody may look at HDMI from now on. An internal picture stays on the test Pi.
        self.may_be_seen: Callable[[bool], None] = lambda _may: None

    # -- holding the station ------------------------------------------------------

    def _take(self) -> str:
        """Hold the station; the text says who else does, empty once it is held."""
        status, holder = self.station.busy("take", self._busy_id, str(BUSY_MINUTES), "a station check")
        return holder if status else ""

    def _renew(self) -> None:
        if holder := self._take():
            raise RigError(f"the station was taken by {holder}")

    def _reach(self, wait_s: float) -> None:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                self.station.connect()
                return
            except RigError as exc:
                if time.monotonic() >= deadline:
                    raise
                self.log(f"Waiting for the station: {exc}")
                self._say_waiting(str(exc))
            time.sleep(REACH_PAUSE_S)

    def hold(self, wait_s: float) -> None:
        deadline = time.monotonic() + wait_s
        said = ""
        while holder := self._take() or self.station.call("occupied"):
            what = holder.partition(",")[0]
            if time.monotonic() >= deadline:
                raise RigError(f"the station is busy: {holder}")
            if what != said:
                self.log(f"Waiting for the station: {holder}")
                self._say_waiting(holder)
                said = what
            time.sleep(min(20.0, max(0.0, deadline - time.monotonic())))
        self._say_waiting("")

    def _say_waiting(self, what: str) -> None:
        if what != self.run.waits_for:
            self.run.waits_for = what
            self.progress()

    # -- the run --------------------------------------------------------------------

    def execute(self, picked: Sequence[tuple[Check, int]], *, wait_s: float = 0.0) -> None:
        """Run the checks. Whatever happens, the station's settings are put back at the end."""
        self.run.planned = sum(count for _, count in picked)
        self.run.plan = [
            {"name": check.name, "area": check.area, "title": check.title, "seconds": check.seconds, "runs": count}
            for check, count in picked
        ]
        self.progress()
        with stop_on_signals() as signals:
            try:
                self._reach(min(wait_s, START_S))
                self.hold(wait_s)
                self._begin()
                for check, count in picked:
                    for _ in range(count):
                        self.run.now = check.name
                        self.progress()
                        self._one(check, signals)
            except Stopped as exc:
                self.run.trouble.append(str(exc))
            except (CheckFailed, RigError) as exc:
                self.run.trouble.append(str(exc))
            finally:
                signals.shield()
                self.run.now = self.run.waits_for = ""
                with contextlib.suppress(OSError):  # a full disk must not keep the station from its settings
                    self.progress()
                self._end()

    def _begin(self) -> None:
        if self.rig.camera_plug is not None:
            with contextlib.suppress(RigError):  # somebody may have switched it off by hand
                self.rig.camera_plug.restore()
        self.run.about = self.station.call("about")
        self.log(f"OpenFollow {self.run.about.get('openfollow') or 'of an unknown version'}")
        if self.station.call("pending"):
            self.log("An earlier run did not finish: restoring the station's settings first.")
            self._let_go()
            self._delete_earlier_recordings()
            self.station.restore(earlier=True)
        try:  # it may still be starting
            self.station.wait_until("an answer", lambda: bool(self.station.stats()), ANSWER_S)
        except CheckFailed as exc:
            raise RigError(f"OpenFollow does not answer on 127.0.0.1 of the station: {exc}") from exc
        if holder := self.station.call("occupied"):  # until it answered it could not say that it records
            raise RigError(f"the station is busy: {holder}")
        profile = tomllib.loads(PROFILE)
        markers = [*profile["controlled_marker_ids"], *profile["viewer_marker_ids"]]
        if missing := self.station.call("missing_markers", markers=markers):
            raise RigError(
                f"the station's marker catalog lacks marker {' and '.join(map(str, missing))}: add it there first. "
                "The test settings would, and it would stay, here and on every station of the network"
            )
        self.run.settings = "not restored"
        self._load()

    def _load(self) -> None:
        """Start OpenFollow with the test settings, slot 1 bound to the socket Pico 1 is in and slot 2 to Pico 2's."""
        self.log("Loading the test settings.")
        self.may_be_seen(False)
        for pico in self.picos.values():
            pico.plug(DEVICE)
        serials = [pico.serial for pico in self.picos.values()]
        try:
            self.station.wait_until("the Picos", lambda: set(serials) <= set(self.station.sockets()), 10)
        except CheckFailed as exc:
            raise RigError(f"the station's USB: {exc}") from exc
        sockets = self.station.sockets()
        profile = tomllib.loads(PROFILE)
        if self._own_video:
            for name in VIDEO:
                del profile[name]
        profile["controller"]["slot_pins"] = [
            {"slot": number, "key": sockets[pico.serial], "kind": DEVICE, "label": ""}
            for number, pico in self.picos.items()
        ]
        if self.rig.receivers is not None:
            self._send_here(profile, self.rig.receivers)
        self.station.load(profile)
        self._own_keyboards = self.station.keyboards()
        self._fresh = True

    def _send_here(self, profile: dict[str, Any], receivers: Receivers) -> None:
        """Have RTTrPM and OSC sent to this machine and accepted from it, and join the groups PSN and OTP go to."""
        network = self.station.call("network")
        here = network["test_pi"]
        if network["elsewhere"]:
            raise RigError("the station sends on another interface than the one the test Pi reaches it on")
        try:
            receivers.listen(here, network["station"], network["psn_group"], profile["otp_output"]["system_number"])
        except OSError as exc:
            raise RigError(f"the outputs of the station cannot be received: {exc}") from exc
        profile["rttrpm_output"] |= {"host": here, "port": receivers.port(RTTRPM)}
        (destination,) = profile["osc_destinations"]["destinations"]
        destination |= {"host": here, "port": receivers.port(OSC)}
        profile["osc"]["allowed_sender_ips"].append(here)

    def _end(self) -> None:
        self.may_be_seen(False)  # the station's own video may be anything
        with contextlib.suppress(OSError):
            self._picture("last")
        self._let_go()
        if self.rig.camera_plug is not None:
            with contextlib.suppress(RigError):
                self.rig.camera_plug.restore()
        if self.rig.station_plug is not None:
            with contextlib.suppress(RigError):
                self.rig.station_plug.finish_cut()
        with contextlib.suppress(CheckFailed, RigError):  # the station's own settings may have recording off
            self._delete_recordings()
        if self.run.settings == "not restored":
            self.log("Restoring the station's settings.")
            self._restore()
        try:
            self._delete_recordings()
        except (CheckFailed, RigError) as exc:
            left = ", ".join(self._recordings)
            self.run.trouble.append(f"These recordings of the checks are still on the station: {left}: {exc}")
            self.log(self.run.trouble[-1])
        with contextlib.suppress(RigError):
            self.station.busy("release", self._busy_id)
        self.station.close()
        for pico in self.picos.values():
            with contextlib.suppress(RigError):
                pico.plug(DEVICE)
        self.run.ended = time.time()

    def _let_go(self) -> None:
        """Release what the Picos hold: the station would start with its own settings and move its own marker."""
        for pico in self.picos.values():
            with contextlib.suppress(RigError):
                pico.do("release")

    def restore_earlier(self) -> bool:
        """Put back what a run that died left; ``False`` when there is nothing."""
        try:
            self.station.connect()
            self.hold(0.0)
            self._let_go()
            self._delete_earlier_recordings()
            return self.station.restore(earlier=True)
        finally:
            with contextlib.suppress(RigError):
                self.station.busy("release", self._busy_id)
            self.station.close()

    def _restore(self) -> None:
        for left in reversed(range(RESTORE_TRIES)):
            try:
                self.station.connect()
                self.station.restore()
                self.run.settings = "restored"
                return
            except (CheckFailed, RigError) as exc:
                reason = str(exc)
            if left:
                time.sleep(RESTORE_PAUSE_S)
        self.run.trouble.append(f"The station may still have the test settings, run the restore command: {reason}")
        self.log(self.run.trouble[-1])

    def _delete_recordings(self) -> None:
        failed = None
        for name in tuple(self._recordings):
            try:
                self.station.wait_until("deleting a recording", partial(self._delete, name), DELETE_S)
                self._recordings.remove(name)
            except CheckFailed as exc:
                failed = exc
        if failed is not None:
            raise failed

    def _delete_earlier_recordings(self) -> None:
        """Those of a run that died, one of which may still go on."""
        with contextlib.suppress(CheckFailed, RigError):  # the settings matter more
            self._recordings += self.station.call("own_recordings")
            self._delete_recordings()

    def _delete(self, name: str) -> bool:
        state = self.station.get("/api/recording")
        if state["state"] != "idle" and state["name"] == name:
            self.station.post("/api/recording/stop", {})
        try:
            self.station.submit("/section/recording/delete", name=name)
        except StationError as exc:
            if "HTTP Error 404" not in str(exc):  # it is gone already
                raise
        return True

    # -- one check --------------------------------------------------------------------

    def _one(self, check: Check, signals: Signals) -> None:
        result = Result(check.name, check.area, check.title, SKIPPED)
        missing = [f"Pico {number}" for number in check.picos if number not in self.picos]
        missing += [PARTS[part] for part in check.needs if getattr(self.rig, part) is None]
        if check.data and (absent := testdata.missing(check.data)):
            missing.append(absent)
        if missing:
            result.attempts.append(Attempt(SKIPPED, f"needs {' and '.join(missing)}", 0.0, {}))
        else:
            self._attempt(check, result)
            signals.check()
            if result.attempts[0].outcome != PASSED:
                self._attempt(check, result)
                signals.check()
            last = result.attempts[-1].outcome
            result.outcome = UNSTABLE if len(result.attempts) > 1 and last == PASSED else last
        reason = "" if result.outcome == PASSED else f": {result.attempts[0].reason}"
        self.run.results.append(result)
        self.log(f"{result.outcome:8} {check.name}{reason}")

    def _attempt(self, check: Check, result: Result) -> None:
        context = Context(self.station, self.picos, self.rig, self._renew)
        context.recordings = self._recordings
        begun, clock, before = time.monotonic(), 0.0, shown.INTERNAL
        self.station.motions.clear()
        for pico in self.picos.values():
            pico.sent.clear()
        outcome, reason = PASSED, ""
        data = shown.of_data(check.data)
        if data == shown.INTERNAL:
            self.may_be_seen(False)
        try:
            clock = self._baseline(check)
            before = self._shown()
            self.may_be_seen(shown.strictest(before, data) != shown.INTERNAL)
            check.run(context)
        except CheckFailed as exc:
            outcome, reason = FAILED, str(exc)
        except RigError as exc:
            outcome, reason = ERROR, str(exc)
        except Exception:
            outcome, reason = ERROR, traceback.format_exc(limit=-3)
        attempt = Attempt(outcome, reason, round(time.monotonic() - begun, 1), context.values, context.limits)
        attempt.pictures = shown.strictest(before, self._shown(), data)
        result.attempts.append(attempt)
        # What a failed check left behind must not fail the next one.
        self._fresh = context.fresh and outcome == PASSED
        name = f"{len(self.run.results) + 1:03}-{check.name}-{len(result.attempts)}"
        for title, picture in context.pictures.items():
            attempt.files.append(f"{name}-{title}.png")
            (self.run.directory / attempt.files[-1]).write_bytes(picture.png())
        if outcome != PASSED:
            self._keep_evidence(name, clock, attempt)

    def _baseline(self, check: Check) -> float:
        """The same start for every check; the station's time when it began."""
        if not self.station.connected:  # a check before this one may have restarted it
            self.station.wait_boot()
        clock: float = self.station.call("time")
        with contextlib.suppress(CheckFailed, RigError):  # tried again at the end
            self._delete_recordings()
        self._renew()
        if not self._fresh or self._own_video != check.own_video:
            self._own_video = check.own_video
            self._load()
        devices = {number: check.picos.get(number, DEVICE) for number in self.picos}
        plugged = [devices[number] for number, pico in self.picos.items() if pico.plug(devices[number])]
        self.station.lock(False)
        self.station.wait_until("the devices of the check", lambda: self._there(devices), 10)
        time.sleep(max((RECOGNISE_S.get(device, 0.5) for device in plugged), default=0.0))
        # Parking a marker moves the selection off it, so this selects marker 1.
        self.station.call("osc", messages=[["/marker/2/park"]])
        time.sleep(0.1)
        self.station.call("osc", messages=[["/marker/2/unpark"]])
        self.station.place({1: HOME, 2: HOME})
        return clock

    def _there(self, devices: dict[int, str]) -> bool:
        """Whether OpenFollow sees the devices as far as it says so, each controller in the slot of its Pico."""
        stats = self.station.stats()
        slots = {item["controller_index"] + 1: item for item in stats["controllers"]["items"] if item["connected"]}
        keyboards = self._own_keyboards + sum(device == "keyboard" for device in devices.values())
        return self.station.keyboards() == keyboards and all(
            slots.get(number, {}).get("name") == CONTROLLERS.get(device) for number, device in devices.items()
        )

    def _shown(self) -> str:
        """The class of the video the station has now; the strictest when it does not say."""
        try:
            return shown.of_video(*self.station.call("video_source"))
        except (CheckFailed, RigError):
            return shown.INTERNAL

    def _picture(self, name: str) -> bool:
        return self.rig.card is not None and self.rig.card.save(self.run.directory / f"{name}.png")

    def _keep_evidence(self, name: str, clock: float, attempt: Attempt) -> None:
        if self._picture(name):
            attempt.files.append(f"{name}.png")
        if self.station.motions:
            motions = [
                {
                    "markers": motion.samples,
                    "picos": {n: [(at - motion.begun, text) for at, text in p.sent] for n, p in self.picos.items()},
                }
                for motion in self.station.motions
            ]
            (self.run.directory / f"{name}.json").write_text(json.dumps(motions), encoding="utf-8")
            attempt.files.append(f"{name}.json")
        for retry in (False, True):
            try:
                if retry:
                    self.station.connect()
                if clock:
                    (self.run.directory / f"{name}.log").write_text(
                        self.station.call("log", since=clock), encoding="utf-8"
                    )
                    attempt.files.append(f"{name}.log")
                return
            except (CheckFailed, RigError):
                continue
