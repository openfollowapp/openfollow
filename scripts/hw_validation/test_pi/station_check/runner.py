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
from pathlib import Path
from typing import Any, Protocol

from .registry import Check
from .station import CheckFailed, RigError, Station

PROFILE = Path(__file__).with_name("station_profile.toml")
BUSY_MINUTES = 30  # renewed before every check, so a run that died frees the station by itself
RESTORE_TRIES = 6
RESTORE_PAUSE_S = 20.0
DEVICE = "mouse3d"  # what every Pico is between two checks

PASSED, FAILED, UNSTABLE, ERROR, SKIPPED = "passed", "failed", "unstable", "error", "skipped"


class Port(Protocol):
    def send(self, command: str) -> str: ...

    def close(self) -> None: ...


class Pico:
    """A simulated USB device on the station."""

    def __init__(self, number: int, port: Port) -> None:
        self.number, self._port = number, port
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

    def plug(self, device: str) -> None:
        """Become ``device`` with nothing pressed, leaving the bus only when it is another one."""
        status = self.do("status")
        if status["device"] == device and status["open"] == "1":
            self.do("release")
        elif self.do(f"plug {device}")["open"] != "1":
            raise RigError(f"Pico {self.number}: the station did not open the {device}")

    def press(self, button: str, seconds: float = 0.1) -> None:
        self.do(f"button {button} 1")
        time.sleep(seconds)
        self.do(f"button {button} 0")

    def close(self) -> None:
        self._port.close()


class Context:
    """What a check works with."""

    def __init__(self, station: Station, picos: dict[int, Pico]) -> None:
        self.station, self.picos = station, picos
        self.values: dict[str, Any] = {}

    def note(self, name: str, value: Any) -> None:
        """Keep a measured value for the report."""
        self.values[name] = value

    def expect(self, true: bool, otherwise: str) -> None:
        if not true:
            raise CheckFailed(otherwise)


@dataclass
class Attempt:
    outcome: str
    reason: str
    seconds: float
    values: dict[str, Any]
    files: list[str] = field(default_factory=list)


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

    def clean(self) -> bool:
        return not self.trouble and all(result.outcome in (PASSED, SKIPPED) for result in self.results)


class Stopped(BaseException):
    """The run was asked to end; no check may take it for a failure."""


@contextlib.contextmanager
def stop_on_signals() -> Iterator[Callable[[], None]]:
    """Turn the first Ctrl-C, ``stop`` or hangup into ``Stopped``; the function given shields what follows."""

    def stop(number: int, _frame: Any) -> None:
        shield()
        raise Stopped(f"stopped by {signal.Signals(number).name}")

    def shield() -> None:
        for number in previous:
            signal.signal(number, signal.SIG_IGN)

    previous = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    for number in previous:
        signal.signal(number, stop)
    try:
        yield shield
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
        picture: Callable[[Path], bool],
        log: Callable[[str], None],
    ) -> None:
        self.station, self.picos, self.run = station, picos, run
        self.picture, self.log = picture, log
        # The same for every run from here: only one goes on at a time, and it follows one that died.
        self._busy_id = f"check-{socket.gethostname()}"

    # -- holding the station ------------------------------------------------------

    def _take(self) -> str:
        """Hold the station; the text says who else does, empty once it is held."""
        status, holder = self.station.busy("take", self._busy_id, str(BUSY_MINUTES), "a station check")
        return holder if status else ""

    def hold(self, wait_s: float) -> None:
        deadline = time.monotonic() + wait_s
        said = ""
        while holder := self._take() or self.station.call("occupied"):
            what = holder.partition(",")[0]
            if time.monotonic() >= deadline:
                raise RigError(f"the station is busy: {holder}")
            if what != said:
                self.log(f"Waiting for the station: {holder}")
                said = what
            time.sleep(min(20.0, max(0.0, deadline - time.monotonic())))

    # -- the run --------------------------------------------------------------------

    def execute(self, picked: Sequence[tuple[Check, int]], *, wait_s: float = 0.0) -> None:
        """Run the checks. Whatever happens, the station's settings are put back at the end."""
        with stop_on_signals() as shield:
            try:
                self.station.connect()
                self.hold(wait_s)
                self._begin()
                for check, count in picked:
                    for _ in range(count):
                        self._one(check)
            except Stopped as exc:
                self.run.trouble.append(str(exc))
            except (CheckFailed, RigError) as exc:
                self.run.trouble.append(str(exc))
            finally:
                shield()
                self.picture(self.run.directory / "last.jpg")
                self._end()

    def _begin(self) -> None:
        self.run.about = self.station.call("about")
        self.log(f"OpenFollow {self.run.about.get('openfollow') or 'of an unknown version'}")
        if self.station.call("pending"):
            self.log("An earlier run did not finish: restoring the station's settings first.")
            self.station.restore()
        self.log("Loading the test settings.")
        self.run.settings = "not restored"
        self.station.load(tomllib.loads(PROFILE.read_text(encoding="utf-8")))

    def _end(self) -> None:
        for pico in self.picos.values():
            with contextlib.suppress(RigError):
                pico.plug(DEVICE)
        if self.run.settings == "not restored":
            self.log("Restoring the station's settings.")
            self._restore()
        with contextlib.suppress(RigError):
            self.station.busy("release", self._busy_id)
        self.station.close()
        self.run.ended = time.time()

    def _restore(self) -> None:
        for left in reversed(range(RESTORE_TRIES)):
            try:
                self.station.connect()
                self.run.settings = "restored" if self.station.restore() else "not changed"
                return
            except (CheckFailed, RigError) as exc:
                reason = str(exc)
            if left:
                time.sleep(RESTORE_PAUSE_S)
        self.run.trouble.append(f"The station still has the test settings, run the restore command: {reason}")
        self.log(self.run.trouble[-1])

    # -- one check --------------------------------------------------------------------

    def _one(self, check: Check) -> None:
        result = Result(check.name, check.area, check.title, SKIPPED)
        missing = [number for number in check.picos if number not in self.picos]
        if missing:
            result.attempts.append(Attempt(SKIPPED, f"needs Pico {' and '.join(map(str, missing))}", 0.0, {}))
        else:
            self._attempt(check, result)
            if result.attempts[0].outcome != PASSED:
                self._attempt(check, result)
            last = result.attempts[-1].outcome
            result.outcome = UNSTABLE if len(result.attempts) > 1 and last == PASSED else last
        reason = "" if result.outcome == PASSED else f": {result.attempts[0].reason}"
        self.run.results.append(result)
        self.log(f"{result.outcome:8} {check.name}{reason}")

    def _attempt(self, check: Check, result: Result) -> None:
        context = Context(self.station, self.picos)
        begun, clock = time.monotonic(), 0.0
        self.station.motions.clear()
        for pico in self.picos.values():
            pico.sent.clear()
        outcome, reason = PASSED, ""
        try:
            clock = self._baseline()
            check.run(context)
        except CheckFailed as exc:
            outcome, reason = FAILED, str(exc)
        except RigError as exc:
            outcome, reason = ERROR, str(exc)
        except Exception:
            outcome, reason = ERROR, traceback.format_exc(limit=-3)
        attempt = Attempt(outcome, reason, round(time.monotonic() - begun, 1), context.values)
        result.attempts.append(attempt)
        if outcome != PASSED:
            self._keep_evidence(f"{len(self.run.results) + 1:03}-{check.name}-{len(result.attempts)}", clock, attempt)

    def _baseline(self) -> float:
        """The same start for every check; the station's time when it began."""
        if not self.station.connected:
            self.station.connect()
        clock: float = self.station.call("time")
        holder = self._take()
        if holder:
            raise RigError(f"the station was taken by {holder}")
        for pico in self.picos.values():
            pico.plug(DEVICE)
        self.station.post("/api/surface-lock", {"locked": False})
        count = len(self.picos)
        self.station.wait_until(
            f"the return of {count} controllers",
            lambda: self.station.stats()["controllers"]["connected_count"] >= count,
            10,
        )
        for pico in self.picos.values():
            pico.press("left")  # btn_reset in station_profile.toml
        return clock

    def _keep_evidence(self, name: str, clock: float, attempt: Attempt) -> None:
        if self.picture(self.run.directory / f"{name}.jpg"):
            attempt.files.append(f"{name}.jpg")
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
