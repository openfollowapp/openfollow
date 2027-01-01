# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the service can do. The API and every other way in calls these methods."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .access import Access, Caller
from .jobs import BUSY, RESTORE, RUN, RUNNING, WAITING, Jobs, Refused
from .reports import INTERNAL, RELEASED, ROOM, Reports, compare, missed, outcomes, time_of
from .versions import MAIN, Version, Versions

LIST_S, TESTBENCH_S, HAND_S = 30.0, 120.0, 240.0
WRONG, SILENT = 2, 3  # station_check: a command that makes no sense, and a station that does not say what it is doing
COMMAND_LINE = "the command line"
AHEAD_S = 30 * 24 * 3600.0
LATE_S = 60.0  # a time of the current minute is still meant for now
MAX_REPEAT = 1000
SHOWN = 20
ASK_A_PERSON = (
    "What it is doing would be cut off, so a person has to agree: on the test Pi, in ~/station-service, "
    "`python3 -m station_service allow-cut`. Then order it again with although_silent."
)


class Wrong(ValueError):
    """The caller asked for something that does not exist or makes no sense."""


class NotFound(Wrong):
    pass


class Silent(Refused):
    """The station does not say what it is doing."""


def _names(order: Mapping[str, Any], key: str) -> list[str]:
    names = order.get(key, [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise Wrong(f"{key} is a list of names")
    return list(dict.fromkeys(names))


def told(answer: Mapping[str, Any]) -> str:
    """For the log: what an action came to."""
    return f"order {answer['id']}" if "id" in answer else json.dumps(answer)


def _time(text: float | None) -> str | None:
    return None if text is None else datetime.fromtimestamp(text).astimezone().isoformat(timespec="seconds")


class Service:
    def __init__(self, jobs: Jobs, reports: Reports, versions: Versions, access: Access) -> None:
        self._jobs, self._reports, self._versions, self._access = jobs, reports, versions, access

    def _version(self, branch: Any) -> Version:
        if not isinstance(branch, str):
            raise Wrong("branch is a name")
        return self._versions.get(branch, self._jobs.in_use())

    def _ask(self, command: str, *arguments: str, wait_s: float, checks: Path | None = None) -> dict[str, Any]:
        """The last line ``station_check`` prints."""
        try:
            done = subprocess.run(
                [sys.executable, "-m", "station_check", command, *arguments],
                cwd=checks or self._jobs.checks,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=wait_s,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"the checks did not answer: {exc}") from exc
        said = done.stderr.strip()
        if done.returncode == SILENT:
            raise Silent(said)
        if done.returncode == BUSY:
            raise Refused(self._why_busy())
        if done.returncode == WRONG and said:
            raise Wrong(said.splitlines()[-1])
        if done.returncode == 1 and said and "Traceback" not in said:
            raise Refused(said)
        if done.returncode:
            raise Refused(f"the checks did not answer: {' '.join(said.splitlines()[-3:])}")
        try:
            answer: dict[str, Any] = json.loads(done.stdout.splitlines()[-1])
        except (IndexError, ValueError) as exc:
            raise Refused("the checks did not answer") from exc
        return answer

    def _why_busy(self) -> str:
        going = self.going()
        if going is None:
            return "the Testbench is in use for a moment, try again"
        if "id" in going:
            return f"order {going['id']} of {going['by']} goes on; wait for it, or stop it"
        return "a run goes on that was started on the command line; `make station-check ARGS=stop` ends it"

    # -- what there is ----------------------------------------------------------

    def checks(self, branch: str = MAIN) -> dict[str, Any]:
        """Every check of a branch with its area, and the profiles."""
        version = self._version(branch)
        return {"source": version.source} | self._ask("list", "--json", wait_s=LIST_S, checks=version.path)

    def going(self) -> dict[str, Any] | None:
        """The run that goes on, without an ``id`` when it is one from the command line."""
        if (since := self._jobs.unordered()) is None:  # first: an order only finds out about that one when it starts
            job = self._jobs.running()
            return None if job is None else self._shown(job)
        going: dict[str, Any] = {"kind": RUN, "state": RUNNING, "by": COMMAND_LINE}
        name = next(iter(self._reports.names()), "")
        fresh = name and abs(time_of(name).timestamp() - since) < 5  # else one of a run that died before
        if fresh and (head := self._reports.head(name)) is not None and not head["finished"]:
            going |= {"by": head["by"] or COMMAND_LINE, **head["wanted"], **self._progress(head)}
        return going

    def testbench(self) -> dict[str, Any]:
        """What of the Testbench is there. During a run only that it goes on, which already shows most of it."""
        if (going := self.going()) is not None:
            return {"in_use": going}
        try:
            return self._ask("testbench", wait_s=TESTBENCH_S)
        except Wrong as exc:  # a file of the Testbench itself, such as the one with its plugs
            raise Refused(str(exc)) from exc

    # -- by hand --------------------------------------------------------------------

    def switch(self, caller: Caller, plug: str, order: Mapping[str, Any]) -> dict[str, Any]:
        """Switch a plug on, or off for a time; not while someone uses the station."""
        if unknown := set(order) - {"on", "seconds", "although_silent"}:
            raise Wrong(f"no such field: {', '.join(sorted(unknown))}")
        on, seconds, silent = order.get("on"), order.get("seconds", 10), order.get("although_silent", False)
        if type(on) is not bool or type(silent) is not bool:
            raise Wrong("on and although_silent are true or false")
        if type(seconds) is not int or not 5 <= seconds <= 600:
            raise Wrong("seconds is a number from 5 to 600")
        if on:
            return self._ask("plug", plug, "on", wait_s=HAND_S)
        words = (plug, "off", f"--seconds={seconds}")
        try:
            return self._ask("plug", *words, wait_s=HAND_S)
        except Silent as exc:
            if not silent:
                raise Refused(f"{exc}. {ASK_A_PERSON}") from exc
            if not caller.person and not self._access.use_permit():
                raise Refused(f"nobody has agreed to that. {ASK_A_PERSON}") from exc
        return self._ask("plug", *words, "--although-silent", wait_s=HAND_S)

    def use_device(self, _caller: Caller, pico: int, order: Mapping[str, Any]) -> dict[str, Any]:
        """Send commands to a Pico, which is a USB device on the station; not while someone uses that."""
        if unknown := set(order) - {"commands", "hold"}:
            raise Wrong(f"no such field: {', '.join(sorted(unknown))}")
        commands, hold = order.get("commands"), order.get("hold", False)
        if not isinstance(commands, list) or not commands or not all(isinstance(each, str) for each in commands):
            raise Wrong("commands is a list of commands")
        if type(hold) is not bool:
            raise Wrong("hold is true or false")
        return self._ask("pico", *(["--hold"] if hold else []), "--", str(pico), *commands, wait_s=HAND_S)

    # -- runs ---------------------------------------------------------------------

    def start(self, caller: Caller, order: Mapping[str, Any]) -> dict[str, Any]:
        """Order a run of a profile, areas or single checks, now or at a time; the answer does not wait for it."""
        if unknown := set(order) - {"profile", "scopes", "tests", "repeat", "at", "branch"}:
            raise Wrong(f"no such field: {', '.join(sorted(unknown))}")
        profile, repeat = order.get("profile"), order.get("repeat", 1)
        scopes, tests = _names(order, "scopes"), _names(order, "tests")
        if type(repeat) is not int or not 1 <= repeat <= MAX_REPEAT:
            raise Wrong(f"repeat is a number from 1 to {MAX_REPEAT}")
        at = self._at(order.get("at"))
        version = self._version(order.get("branch", MAIN))
        known = self._ask("list", "--json", wait_s=LIST_S, checks=version.path)
        if profile is not None and profile not in list(known["profiles"]):
            raise Wrong(f"no such profile: {profile}; there are {', '.join(known['profiles'])}")
        for names, there, what in (
            (scopes, {check["area"] for check in known["checks"]}, "area"),
            (tests, {check["name"] for check in known["checks"]}, "check"),
        ):
            if missing := [name for name in names if name not in there]:
                raise Wrong(f"no such {what}: {', '.join(missing)}")
        arguments = [f"--profile={profile}"] if profile else []
        arguments += [f"--scope={name}" for name in scopes] + [f"--test={name}" for name in tests]
        job = self._jobs.add(
            RUN,
            caller.name,
            [*arguments, f"--repeat={repeat}", f"--source={version.source}"],
            at=at,
            checks=version.path,
            merged=version.merged,
            source=version.source,
            profile=profile or (None if tests else "short"),
            scopes=scopes,
            tests=tests,
            repeat=repeat,
        )
        return self._shown(job)

    @staticmethod
    def _at(text: Any) -> float | None:
        if text is None:
            return None
        try:
            at = datetime.fromisoformat(text).timestamp()  # without an offset in the time of the test Pi
        except (TypeError, ValueError, OverflowError) as exc:
            raise Wrong("at is a time like 2030-01-31T02:00") from exc
        if not -LATE_S <= at - time.time() <= AHEAD_S:
            raise Wrong("at is a time in the next 30 days")
        return at

    def runs(self) -> dict[str, Any]:
        """The run that goes on, the orders that wait and the last ones that are over."""
        jobs = self._jobs.all()
        over = [job for job in jobs if job["state"] not in (WAITING, RUNNING)]
        return {
            "running": [self._shown(job) for job in jobs if job["state"] == RUNNING],
            "waiting": [self._shown(job) for job in jobs if job["state"] == WAITING],
            "over": [self._shown(job) for job in reversed(over[-SHOWN:])],
        }

    def _job(self, number: int) -> dict[str, Any]:
        job = self._jobs.get(number)
        if job is None:
            raise NotFound(f"no such order: {number}")
        return job

    def run(self, number: int) -> dict[str, Any]:
        """How far an order is."""
        return self._shown(self._job(number), results=True)

    def stop(self, caller: Caller, number: int) -> dict[str, Any]:
        """Take a waiting order from the list or stop its run."""
        self._job(number)
        return self._shown(self._jobs.end(number, caller.name))

    def restore(self, caller: Caller) -> dict[str, Any]:
        """Have the station get its own settings back after a run that could not do that."""
        for job in self._jobs.all():
            if job["kind"] == RESTORE and job["state"] in (WAITING, RUNNING):
                return self._shown(job)
        return self._shown(self._jobs.add(RESTORE, caller.name, []))

    def _shown(self, job: dict[str, Any], *, results: bool = False) -> dict[str, Any]:
        shown = {
            "id": job["id"],
            "kind": job["kind"],
            "state": "stopping" if job["state"] == RUNNING and job["stopping"] else job["state"],
            "by": job["by"],
            "asked": _time(job["asked"]),
            "at": _time(job["at"]),
            "started": _time(job["started"]),
            "ended": _time(job["ended"]),
            "why": job["why"],
            **job["wanted"],
        }
        if job["state"] == WAITING:
            shown["waits_for"] = self._jobs.waits_for(job)
        if job["report"] and (head := self._reports.head(job["report"])) is not None:
            shown |= self._progress(head)
        if results and job["report"] and (report := self._reports.load(job["report"])) is not None:
            shown["results"] = outcomes(report)
            if job["state"] != RUNNING:
                shown["missed"] = missed(report)
            shown["trouble"], shown["settings"] = report["trouble"], report["settings"]
        if job["state"] == RUNNING and results:
            shown["output"] = self._jobs.tail(job)
        return shown

    @staticmethod
    def _progress(head: dict[str, Any]) -> dict[str, Any]:
        going = {"report": head["name"]} | {name: head[name] for name in ("planned", "done", "now")}
        return going | ({"waits_for": head["waits_for"]} if head["waits_for"] else {})

    # -- reports --------------------------------------------------------------------

    def reports(self) -> dict[str, Any]:
        """The names of the reports, the newest first; the first ones with version and outcome."""
        names = self._reports.names()
        newest = [head for name in names[:SHOWN] if (head := self._reports.head(name)) is not None]
        return {"newest": newest, "older": names[SHOWN:]}

    def report(self, name: str, earlier: str | None = None) -> dict[str, Any]:
        """What a run found; with the name of an ``earlier`` one also what differs."""
        run = self._reports.shown(name)
        if run is None:
            raise NotFound(f"no such report: {name}")
        if earlier is not None:
            other = self._reports.shown(earlier)
            if other is None:
                raise NotFound(f"no such report: {earlier}")
            run["compared"] = compare(run, other)
        if not self._jobs.merged(name):  # these checks could call anything released
            for attempt in (attempt for result in run["results"] for attempt in result["attempts"]):
                attempt["pictures"] = {
                    file: ROOM if shows == RELEASED else shows for file, shows in attempt["pictures"].items()
                }
        run["room_camera_allowed"] = self._access.pictures_allowed(name)
        going = self.going() if not run["ended"] else None
        run["missed"] = [] if going is not None and going.get("report") == name else missed(run)
        return run

    def picture(self, caller: Caller, name: str, file: str) -> bytes:
        """What HDMI showed, as a PNG, unless its class keeps it from the caller."""
        run = self.report(name)
        attempts = [attempt for result in run["results"] for attempt in result["attempts"]]
        shows = next((attempt["pictures"][file] for attempt in attempts if file in attempt["pictures"]), None)
        if shows is None:
            raise NotFound(f"no such picture: {file}")
        if shows == INTERNAL:
            raise Refused("this picture is internal, it stays on the test Pi")
        if shows != RELEASED and not (caller.person or run["room_camera_allowed"]):
            raise Refused(
                "this picture may show the room of the test camera, so a person has to allow it for this run: on the "
                f"test Pi, in ~/station-service, `python3 -m station_service allow-pictures {name}`"
            )
        data = self._reports.picture(name, file)
        if data is None:
            raise NotFound(f"no such picture: {file}")
        return data

    def allow_pictures(self, caller: Caller, name: str, order: Mapping[str, Any]) -> dict[str, Any]:
        """A person lets assistants see the pictures of the room camera of one run, or no longer."""
        if not caller.person:
            raise Refused("only a person can allow that, with the PIN")
        if set(order) != {"allow"} or type(order["allow"]) is not bool:
            raise Wrong("allow is true or false")
        if self._reports.load(name) is None:
            raise NotFound(f"no such report: {name}")
        self._access.allow_pictures(name, order["allow"])
        return {"report": name, "room_camera_allowed": order["allow"]}

    def log(self, name: str, file: str) -> dict[str, Any]:
        """The station's log during an attempt that did not pass."""
        text = self._reports.log(name, file)
        if text is None:
            raise NotFound(f"no such log: {file}")
        return {"log": text}
