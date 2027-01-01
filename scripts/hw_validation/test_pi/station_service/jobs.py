# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The orders: which runs wait, which one goes on, what became of the others.

A run is a process of its own. It goes on when the service restarts, and holds a lock on its output file as long as it
lives, which tells the next service that it does.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from station_check.video import PREPARING

from .files import read_json, write_json

WAITING, RUNNING = "waiting", "running"
FINISHED, STOPPED, BROKEN_OFF, REFUSED = "finished", "stopped", "broken off", "refused"
CANCELLED, LAPSED = "cancelled", "lapsed"
RUN, RESTORE = "run", "restore"
LATE_S = 3600.0
RETRY_S = 15.0  # while a run from the command line goes on
RESTORE_RETRY_S = 60.0  # while the station is not there
KEPT = 200
MAX_WAITING = 50
BUSY = 4  # station_check: another run goes on
TICK_S = 1.0
MOVING = "moving.json"  # written by station_check while it plays a movement run
VIDEO, VIDEO_LOCK = "video.json", "video.lock"  # the same while it is the station's video source
SERVICE = "the service"


class Refused(Exception):
    """An order that cannot be carried out."""


def _alive(output: Path) -> bool:
    try:
        with output.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False
    return False


class Jobs:
    def __init__(
        self,
        state: Path,
        checks: Path,
        runs: Path,
        *,
        log: Callable[[str], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._file, self._outputs = state / "jobs.json", state / "output"
        self.checks, self.runs, self._log, self._clock = checks, runs, log, clock
        self._lock = threading.RLock()
        self._child: subprocess.Popen[bytes] | None = None
        self._next = 1
        self._jobs: list[dict[str, Any]] = []
        self._outputs.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        try:
            kept = read_json(self._file)
            self._next, self._jobs = int(kept["next"]), list(kept["jobs"])
            for job in self._jobs:
                job.setdefault("checks", str(self.checks))
        except FileNotFoundError:
            return
        except (ValueError, KeyError, TypeError) as exc:
            self._log(f"The list of orders is damaged and starts anew: {exc}")
            self._file.replace(self._file.with_name("jobs.json.damaged"))

    def _save(self) -> None:
        over = [job for job in self._jobs if job["state"] not in (WAITING, RUNNING)]
        for job in over[: max(0, len(over) - KEPT)]:
            self._jobs.remove(job)
            self.output(job).unlink(missing_ok=True)
        write_json(self._file, {"next": self._next, "jobs": self._jobs})

    def output(self, job: dict[str, Any]) -> Path:
        return self._outputs / f"{job['id']}.out"

    # -- orders ---------------------------------------------------------------

    def add(
        self,
        kind: str,
        by: str,
        arguments: list[str],
        *,
        at: float | None = None,
        checks: Path | None = None,
        merged: bool = False,
        **shown: Any,
    ) -> dict[str, Any]:
        """``checks`` is the directory of those to run, without it the ones installed with the service.

        ``merged``: they come from the main branch, so what their report says about its pictures can be relied on.
        """
        with self._lock:
            if by != SERVICE and sum(job["state"] == WAITING for job in self._jobs) >= MAX_WAITING:
                raise Refused(f"{MAX_WAITING} orders are waiting already")
            job = {
                "id": self._next,
                "kind": kind,
                "by": by,
                "asked": self._clock(),
                "at": at,
                "due": at is None,
                "state": WAITING,
                "arguments": arguments,
                "checks": str(checks or self.checks),
                "merged": merged,
                "wanted": shown,
                "report": None,
                "started": None,
                "ended": None,
                "why": "",
                "stopping": False,
                "not_before": 0.0,
            }
            self._next += 1
            self._jobs.append(job)
            self._save()
            return dict(job)

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(job) for job in self._jobs]

    def get(self, number: int) -> dict[str, Any] | None:
        return next((job for job in self.all() if job["id"] == number), None)

    def merged(self, report: str) -> bool:
        """Whether a run with merged checks wrote ``report``; not for one from the command line."""
        return any(job["report"] == report and job.get("merged", False) for job in self.all())

    def in_use(self) -> set[str]:
        """The directories of checks an order still needs."""
        return {job["checks"] for job in self.all() if job["state"] in (WAITING, RUNNING)}

    def running(self) -> dict[str, Any] | None:
        return next((job for job in self.all() if job["state"] == RUNNING), None)

    def unordered(self) -> float | None:
        """Since when a run goes on that nobody ordered here, one from the command line."""
        if not _alive(self.runs / "running.lock"):
            return None
        file, ours = self.runs / "running.pid", self.running()
        try:
            pid, since = int(file.read_text(encoding="utf-8")), file.stat().st_mtime
            os.kill(pid, 0)
        except (OSError, ValueError):  # the lock is held for a moment by a command that is no run
            return None
        return None if ours is not None and ours["pid"] == pid else since

    def run_goes_on(self) -> bool:
        return self.running() is not None or self.unordered() is not None

    def movement(self) -> dict[str, Any] | None:
        """The movement run that is played, also one from the command line; not one whose program died."""
        try:
            going = read_json(self.runs / MOVING)
            os.kill(going["pid"], 0)
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return dict(going) if _alive(self.runs / "running.lock") else None

    def video(self) -> dict[str, Any] | None:
        """What the video source does, also one from the command line; not one whose program died."""
        try:
            going = dict(read_json(self.runs / VIDEO))
        except (OSError, ValueError, TypeError):
            return None
        return going if _alive(self.runs / VIDEO_LOCK) else None

    def shows_video(self) -> bool:
        """Whether the video source has the station, which it needs only once the video is prepared."""
        going = self.video()
        return going is not None and going["phase"] != PREPARING

    def _give_back_video(self) -> None:
        """A video source that died, or could not do it, left the station with its settings."""
        try:
            left = bool(read_json(self.runs / VIDEO)["loaded"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if left and not _alive(self.runs / VIDEO_LOCK):
            self._have_restored()

    def _have_restored(self) -> None:
        open_ = (job for job in self._jobs if job["state"] in (WAITING, RUNNING) and job["kind"] == RESTORE)
        if not any(job["by"] == SERVICE for job in open_):  # those of others are tried only once
            self.add(RESTORE, SERVICE, [])

    def waits_for(self, job: dict[str, Any]) -> str:
        """What keeps an order from starting."""
        going = self.running()
        if not job["due"]:
            return "its time"
        if going is not None and self.unordered() is None:
            return f"order {going['id']}"
        if self.shows_video():
            return "the end of the test video"
        if job["not_before"] > self._clock():
            if job["kind"] == RESTORE:
                return "the next try"
            return (
                "a run from the command line"
                if self.unordered() is not None
                else "the Testbench, which is in use for a moment"
            )
        return "its turn"

    def end(self, number: int, by: str) -> dict[str, Any]:
        """Take a waiting order from the list, or stop the run; that still restores the station's settings."""
        with self._lock:
            job = next(job for job in self._jobs if job["id"] == number)
            if job["state"] == WAITING:
                self._close(job, CANCELLED, f"by {by}")
            elif job["state"] != RUNNING:
                raise Refused(f"order {number} is over: {job['state']}")
            elif job["kind"] == RESTORE:
                raise Refused("the station is getting its settings back, which cannot be stopped")
            elif not job["stopping"]:  # a second signal could hit the run while it cleans up
                job["stopping"], job["why"] = True, f"by {by}"
                if _alive(self.output(job)):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(job["pid"], signal.SIGTERM)
                self._save()
            return dict(job)

    # -- carrying them out ----------------------------------------------------

    def work(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # a full disk, for one; the orders must go on afterwards
                self._log(f"The orders are held up: {type(exc).__name__}: {exc}")
            stop.wait(TICK_S)

    def tick(self) -> None:
        with self._lock:
            now = self._clock()
            for job in self._jobs:
                if job["state"] == WAITING and not job["due"] and job["at"] <= now:
                    if now - job["at"] > LATE_S:
                        self._close(job, LAPSED, "the test Pi was off at its time")
                    else:
                        job["due"] = True
                        self._save()
            going = next((job for job in self._jobs if job["state"] == RUNNING), None)
            if going is not None:
                status = self._child.poll() if self._child is not None else None
                if status is None and (self._child is not None or _alive(self.output(going))):
                    return
                self._child = None
                self._over(going, status)
            if self.shows_video():
                return
            self._give_back_video()
            ready = [j for j in self._jobs if j["state"] == WAITING and j["due"] and j["not_before"] <= now]
            if ready:
                self._start(min(ready, key=lambda j: (j["kind"] != RESTORE, j["at"] or j["asked"], j["id"])))

    def _start(self, job: dict[str, Any]) -> None:
        arguments = [job["kind"], *job["arguments"]]
        if job["kind"] == RUN:
            job["report"] = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._clock()))
            arguments += [f"--by={job['by']}", f"--report={self.runs / job['report']}"]
        with self.output(job).open("wb") as output:
            fcntl.flock(output, fcntl.LOCK_EX)
            try:
                self._child = subprocess.Popen(
                    [sys.executable, "-u", "-m", "station_check", *arguments],
                    cwd=job["checks"],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:
                self._close(job, REFUSED, f"the checks cannot be started: {exc.strerror}")
                return
        job["state"], job["pid"], job["started"] = RUNNING, self._child.pid, self._clock()
        self._save()
        self._log(f"Order {job['id']} starts: {job['kind']} for {job['by']}")

    def _over(self, job: dict[str, Any], status: int | None) -> None:
        """``status`` is ``None`` for a run an earlier service started."""
        unknown = status is None and job["kind"] == RESTORE  # doing it twice does no harm
        if (status == BUSY or unknown) and not job["stopping"]:
            job["state"], job["report"], job["started"] = WAITING, None, None
            job["not_before"] = self._clock() + (0.0 if unknown else RETRY_S)
            self._save()
            return
        if job["kind"] == RESTORE:
            if status == 0:
                if not _alive(self.runs / VIDEO_LOCK):
                    (self.runs / VIDEO).unlink(missing_ok=True)
                self._close(job, FINISHED, "")
            elif job["by"] == SERVICE:  # nobody else would see that the station still has the test settings
                job["state"], job["why"] = WAITING, self.tail(job)
                job["not_before"] = self._clock() + RESTORE_RETRY_S
                self._save()
            else:
                self._close(job, BROKEN_OFF, self.tail(job))
            return
        if status == 2:
            self._close(job, REFUSED, self.tail(job))
            return
        done, trouble, restored = self._result(job)
        if not restored:
            self._have_restored()  # first, so a full disk cannot lose it
        if job["stopping"]:
            self._close(job, STOPPED, job["why"])
        elif done and restored:
            self._close(job, FINISHED, trouble)
        else:
            self._close(job, BROKEN_OFF, trouble or self.tail(job))

    def _result(self, job: dict[str, Any]) -> tuple[bool, str, bool]:
        """Whether every check ran, what went wrong besides the checks, and whether the settings are back."""
        try:
            report = read_json(self.runs / str(job["report"]) / "report.json")
            if not report["ended"]:
                return False, "", False
            done = len(report["results"]) >= report["planned"]
            return done, "\n".join(report["trouble"]), report["settings"] != "not restored"
        except (OSError, ValueError, KeyError, TypeError):
            return False, "", False

    def tail(self, job: dict[str, Any], lines: int = 5) -> str:
        try:
            return "\n".join(self.output(job).read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
        except OSError:
            return ""

    def _close(self, job: dict[str, Any], state: str, why: str) -> None:
        job["state"], job["why"], job["ended"] = state, why, self._clock()
        self._save()
        self._log(f"Order {job['id']} is {state}")
