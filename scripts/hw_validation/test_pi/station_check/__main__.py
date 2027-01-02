# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Check the OpenFollow version installed on a station. Runs on the test Pi, in the directory above this one.

    python3 -m station_check list
    python3 -m station_check run --profile short --scope mouse3d
    python3 -m station_check run --test base.mouse3d --repeat 20
    python3 -m station_check stop
    python3 -m station_check restore
    python3 -m station_check testbench
    python3 -m station_check plug camera off --seconds 30
    python3 -m station_check pico 1 "plug xbox" "axis lx 500" "wait 1000"
    python3 -m station_check video show --picture clock --size 2160p --protocol srt

``run`` holds the station, loads its test settings and puts its own back at the end. ``restore`` does that by hand
after a run that could not. ``testbench`` says as JSON what of the Testbench is there. ``plug`` and ``pico`` do by hand
what the checks do; a plug that is switched off comes on again after its seconds. ``move`` plays a movement run of
movements.toml, ``restart`` starts OpenFollow again. ``video show`` makes this machine the station's video source until
``stop``, for 30 minutes at most; ``video cut`` interrupts it for 5 seconds.

The exit status of a run is 1 when a check did not pass or the run did not finish, of any command 4 when a run is going
on that it cannot go beside, and of ``plug`` and ``restart`` 3 when the station does not say what it is doing
(``--although-silent``).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from pico_command import PORTS
from pico_command import Pico as SerialPort

from . import capture, hand, live, movement, registry, report, video
from .plug import NAMES, Plug, load_plugs
from .receivers import Receivers
from .runner import Pico, Rig, Run, Runner, Stopped, stop_on_signals
from .station import CheckFailed, RigError, Station

RUNS = Path.home() / "station-checks"
LOCK = "running.lock"  # in RUNS, held against every other command
PID = RUNS / "running.pid"
MOVING = "moving.json"  # in RUNS, the movement run that goes on
VIDEO = "video.json"  # in RUNS, what the video source does, or left behind: see ``video.State``
VIDEO_LOCK = "video.lock"  # in RUNS, held as long as its program runs
CARD = "card.lock"  # in RUNS, held by whoever has the capture card open
CARD_S = 10.0  # the service, which shows its picture in a browser, lets go of it as soon as a run begins
LOCK_S = 120.0  # ``testbench`` holds it for a moment, longer when the station is silent; the longest movement run 70 s
SILENT, BUSY = 3, 4  # exit statuses


class RunGoesOn(Exception):
    """Another run uses the station and the Picos."""


def log(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def _parser() -> argparse.ArgumentParser:
    assert __doc__ is not None
    parser = argparse.ArgumentParser(
        prog="station_check", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--station", default="station", help="ssh name of the station")
    parser.add_argument("--data-dir", default="/var/lib/openfollow", help="where the station keeps its settings")
    parser.add_argument("--python", default="/opt/openfollow/venv/bin/python3", help="OpenFollow's Python there")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="show the checks and profiles")
    listing.add_argument("--json", action="store_true", help="for a program to read")
    commands.add_parser("testbench", help="show what of the Testbench is there")
    commands.add_parser("stop", help="end a run; it still restores the station's settings")
    commands.add_parser("restore", help="put the station's settings back")
    plug = commands.add_parser("plug", help="switch a plug by hand")
    plug.add_argument("name", choices=NAMES)
    plug.add_argument("state", choices=("on", "off"))
    plug.add_argument("--seconds", type=int, default=10, help="until it switches on again by itself")
    plug.add_argument("--although-silent", action="store_true", help="also when the station does not say who uses it")
    pico = commands.add_parser("pico", help="use a simulated device by hand; the commands are listed in pico/main.py")
    pico.add_argument("number", choices=sorted(PORTS))
    pico.add_argument("commands", nargs="+")
    pico.add_argument("--hold", action="store_true", help="leave pressed what is pressed at the end")
    move = commands.add_parser("move", help="play a short movement run on a simulated device")
    move.add_argument("number", choices=sorted(PORTS))
    move.add_argument("device", choices=movement.DEVICES)
    move.add_argument("name", help="of the run in movements.toml, typical for a minute of movement from a show")
    restart = commands.add_parser("restart", help="start OpenFollow again")
    restart.add_argument(
        "--although-silent", action="store_true", help="also when the station does not say who uses it"
    )
    source = commands.add_parser("video", help="have the station show a test video from this machine")
    source.add_argument("what", choices=("show", "cut", "missing"), help="missing: packages this machine needs for it")
    source.add_argument("--picture", choices=video.pictures(), default="clock")
    source.add_argument("--size", choices=video.SIZES, default="1080p")
    source.add_argument("--fps", type=int, choices=video.RATES, default=30)
    source.add_argument("--codec", choices=video.CODECS, default="h264")
    source.add_argument("--protocol", choices=video.PROTOCOLS, default="rtsp")
    run = commands.add_parser("run", help="run checks")
    run.add_argument("--profile", help="a set of checks from profiles.toml, short without --test")
    run.add_argument("--scope", action="append", default=[], help="also every check of this area")
    run.add_argument("--test", action="append", default=[], help="also this check")
    run.add_argument("--repeat", type=int, help="how often --test and --scope run", default=1)
    run.add_argument("--by", default="", help="who started the run, for its report")
    run.add_argument("--source", default="", help="where these checks come from, for the report")
    run.add_argument("--report", type=Path, help="a directory for the report, a new one in ~/station-checks without")
    run.add_argument("--wait", type=float, default=90, help="minutes to wait for a busy station")
    return parser


def _wanted(options: argparse.Namespace) -> dict[str, int]:
    if not 1 <= options.repeat <= registry.MAX_REPEAT:
        raise ValueError(f"--repeat takes 1 to {registry.MAX_REPEAT}")
    profiles = registry.load_profiles()
    name = options.profile or (None if options.test else "short")
    if name is not None and name not in profiles:
        raise ValueError(f"no such profile: {name}; there are {', '.join(profiles)}")
    wanted = dict(profiles[name]) if name else {}
    return wanted | dict.fromkeys([*options.scope, *options.test], options.repeat)


def _list(as_json: bool) -> None:
    checks = registry.load_checks()
    if as_json:
        profiles = {}
        for name, wanted in registry.load_profiles().items():
            picked = registry.select(checks, wanted)
            profiles[name] = {
                "checks": {item.name: count for item, count in picked},
                "seconds": registry.duration(picked),
            }
        shown = [
            {name: value for name, value in vars(item).items() if name != "run"} | {"needs": list(item.needs)}
            for item in checks.values()
        ]
        print(json.dumps({"checks": shown, "profiles": profiles}))
        return
    for item in checks.values():
        print(f"{item.name:32} {item.title}, about {item.seconds} s")
    for name, wanted in registry.load_profiles().items():
        picked = registry.select(checks, wanted)
        print(f"profile {name}: {len(picked)} checks, about {registry.duration(picked) / 60:.0f} min")


def _ours(pid: int) -> bool:
    try:
        return b"station_check" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def _running() -> int | None:
    try:
        pid = int(PID.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return pid if _ours(pid) else None


def _moving() -> dict[str, Any] | None:
    """What a movement run left that goes on or died."""
    try:
        left: dict[str, Any] = json.loads((RUNS / MOVING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return left


def _video_source() -> dict[str, Any] | None:
    """What the video source does, unless its program died."""
    state = video.read_state(RUNS / VIDEO)
    return state if state is not None and _ours(state["pid"]) else None


def _shows_video() -> bool:
    """Whether it has the station, which it needs only once the video is prepared."""
    state = _video_source()
    return state is not None and state["phase"] != video.PREPARING and state["pid"] != os.getpid()


def _let_go_of(left: dict[str, Any]) -> None:
    """The Pico of a movement run that died still has pressed what was pressed."""
    try:
        pico = Pico(left["pico"], SerialPort(PORTS[str(left["pico"])]))
        try:
            pico.do("release")
        finally:
            pico.close()
    except (OSError, KeyError, RigError) as exc:
        log(f"A movement run that died may have left something pressed: {exc}")


@contextlib.contextmanager
def _alone() -> Iterator[None]:
    """Hold the station and the Picos against every other command on this machine."""
    RUNS.mkdir(parents=True, exist_ok=True)
    with (RUNS / LOCK).open("a") as file:
        deadline = time.monotonic() + LOCK_S
        while True:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if _shows_video():
                    raise RunGoesOn("the station shows a test video of the test Pi; end it with stop") from None
                pid = _running()
                if (pid is not None and pid != os.getpid()) or time.monotonic() >= deadline:
                    raise RunGoesOn("a run or a movement run is going on already; end it with stop") from None
            time.sleep(0.2)
        if _running() not in (None, os.getpid()):  # one that does not take the lock
            raise RunGoesOn("a run is going on already; end it with stop")
        if (moved := _moving()) is not None:
            _let_go_of(moved)
        for left in (PID, RUNS / MOVING):  # by one that died, its number may be that of another program by now
            left.unlink(missing_ok=True)
        yield


def _open_picos() -> dict[int, Pico]:
    picos = {}
    for number, port in PORTS.items():
        try:
            pico = Pico(int(number), SerialPort(port))
            pico.do("status")
        except (OSError, RigError) as exc:
            log(f"Pico {number} is not used: {exc}")
            continue
        picos[int(number)] = pico
    return picos


def _picos_there() -> list[int]:
    picos = _open_picos()
    for pico in picos.values():
        pico.close()
    return list(picos)


def _testbench(options: argparse.Namespace) -> int:
    found: dict[str, Any] = {"station": {"answers": False}, "picos": _picos_there()}
    found["capture_card"] = capture.find_device() is not None
    try:
        found["video_source"] = {"missing": video.missing()}
    except RigError as exc:
        found["video_source"] = {"trouble": str(exc)}
    found["plugs"] = {}
    for name, plug in load_plugs().items():
        try:
            found["plugs"][name] = {"on": plug.is_on(), "watts": plug.watts()}
        except RigError:
            found["plugs"][name] = {"answers": False}
    station = Station(options.station, options.data_dir, options.python)
    try:
        station.connect()
        found["station"] = {"answers": True, **station.call("about")}
        held, holder = station.busy("show")
        found["station"]["in_use_by"] = (holder if held else "") or station.call("occupied")
        found["station"]["has_test_settings"] = bool(station.call("pending"))
    except (CheckFailed, RigError) as exc:
        found["station"]["trouble"] = str(exc)
    finally:
        station.close()
    print(json.dumps(found))
    return 0


def _plug(options: argparse.Namespace) -> int:
    plug = load_plugs().get(options.name)
    if plug is None:
        raise RigError(f"the {options.name} has no plug")
    if options.state == "on":
        done = hand.switch_on(plug)
    else:
        station = Station(options.station, options.data_dir, options.python)
        done = hand.switch_off(station, plug, options.seconds, although_silent=options.although_silent)
    print(json.dumps(done))
    return 0


def _pico(options: argparse.Namespace) -> int:
    hand.checked(options.commands)
    try:
        pico = Pico(int(options.number), SerialPort(PORTS[options.number]))
    except OSError as exc:
        raise RigError(f"Pico {options.number}: {exc}") from exc
    try:
        station = Station(options.station, options.data_dir, options.python)
        print(json.dumps(hand.use(station, pico, options.commands, hold=options.hold)))
    finally:
        pico.close()
    return 0


def _restart(options: argparse.Namespace) -> int:
    station = Station(options.station, options.data_dir, options.python)
    print(json.dumps(hand.restart(station, although_silent=options.although_silent)))
    return 0


def _move(options: argparse.Namespace) -> int:
    wanted = movement.find(options.device, options.name)
    try:
        pico = Pico(int(options.number), SerialPort(PORTS[options.number]))
    except OSError as exc:
        raise RigError(f"Pico {options.number}: {exc}") from exc
    state = {"pid": os.getpid(), "pico": pico.number, "device": wanted.device, "name": wanted.name}
    state |= {"title": wanted.title, "seconds": wanted.seconds}

    def tell(begun: float | None) -> None:
        whole = RUNS / f"{MOVING}.new"
        whole.write_text(json.dumps(state | {"begun": begun}), encoding="utf-8")
        whole.replace(RUNS / MOVING)

    def begun() -> None:
        tell(time.time())
        print(json.dumps({name: value for name, value in state.items() if name != "pid"}), flush=True)

    try:
        tell(None)
        ended = movement.play(Station(options.station, options.data_dir, options.python), pico, wanted, begun)
    finally:
        pico.close()
        (RUNS / MOVING).unlink(missing_ok=True)
    log("The movement run is over." if ended else "The movement run was stopped.")
    return 0


def _video(options: argparse.Namespace) -> int:
    if options.what == "missing":
        print(json.dumps({"missing": video.missing()}))
        return 0
    if options.what == "cut":
        shows = _video_source()
        if shows is None or shows["phase"] != video.SHOWN:
            raise RigError("the station shows no test video")
        os.kill(shows["pid"], signal.SIGUSR1)
        print(json.dumps({"cut_s": video.CUT_S}))
        return 0
    source = video.Source(options.picture, options.size, options.fps, options.codec, options.protocol)
    RUNS.mkdir(parents=True, exist_ok=True)
    with (RUNS / VIDEO_LOCK).open("a") as file, stop_on_signals() as signals:
        for left in reversed(range(5)):  # whoever asks whether it is held has it for a moment
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not left:
                    raise RigError("the test Pi is a video source already; end that first") from None
            time.sleep(0.1)
        state = video.State(RUNS / VIDEO, source)
        try:
            if absent := video.missing():
                raise RigError(f"the test Pi needs these packages to be a video source: {' '.join(absent)}")
            print(json.dumps({"title": source.title, "prepared": source.clip().exists()}), flush=True)
            clip = video.prepare(source, state, RUNS / LOCK)
            with _alone():
                state.tell(phase=video.STARTING, done=1.0)
                video.show(Station(options.station, options.data_dir, options.python), source, clip, state, signals)
            log("The test video is over, the station has its own settings again.")
        except Stopped:
            log("The test video was stopped.")
        finally:
            state.over()
    return 0


def _run(options: argparse.Namespace) -> int:
    picked = registry.select(registry.load_checks(), _wanted(options))
    plugs = load_plugs()
    with _alone():
        return _run_checks(options, picked, plugs)


@contextlib.contextmanager
def _card() -> Iterator[capture.Capture | None]:
    """The capture card, for as long as a run lasts."""
    device = capture.find_device()
    with (RUNS / CARD).open("a") as file:
        deadline = time.monotonic() + CARD_S
        while device:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    log("Another program has the capture card.")
                    device = None
            time.sleep(0.1)
        card = capture.Capture.open(device) if device else None
        try:
            yield card
        finally:
            if card is not None:
                card.close()


def _can_send_video() -> bool | None:
    try:
        return True if not video.missing() else None
    except RigError as exc:
        log(f"No test videos: {exc}")
        return None


def _run_checks(options: argparse.Namespace, picked: list[tuple[registry.Check, int]], plugs: dict[str, Plug]) -> int:
    started = time.time()
    directory = options.report or RUNS / time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    directory.mkdir(parents=True)
    PID.write_text(str(os.getpid()), encoding="utf-8")
    profile = options.profile or (None if options.test else "short")
    wanted = {"profile": profile, "scopes": options.scope, "tests": options.test, "repeat": options.repeat}
    run = Run(started, directory, by=options.by, source=options.source, wanted=wanted)
    picos = _open_picos()
    station = Station(options.station, options.data_dir, options.python)
    receivers = Receivers()
    try:
        with _card() as card:
            if card is None:
                log("No capture card: no pictures, and no checks of the Operator Screen.")
            rig = Rig(receivers, card, plugs.get("camera"), plugs.get("station"), _can_send_video())
            runner = Runner(station, picos, run, rig=rig, log=log)
            runner.progress = lambda: report.write(run)
            memory = live.directory()
            watched: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
            if card and memory:
                seen = live.Live(memory)
                runner.may_be_seen, watched = seen.allow, seen.shown(card.newest)
            with watched:
                runner.execute(picked, wait_s=options.wait * 60)
    finally:
        report.write(run)
        receivers.close()
        for pico in picos.values():
            pico.close()
        PID.unlink(missing_ok=True)
    for trouble in run.trouble:
        log(trouble)
    print(f"\n{report.summary(run)}\nReport: {directory}", flush=True)
    return 0 if run.clean() else 1


def _stop() -> None:
    going = {
        "The run ends and restores the station's settings.": _running(),
        "The test video ends and the station gets its own settings back.": (_video_source() or {}).get("pid"),
        "The movement run ends and lets go of everything.": (_moving() or {}).get("pid"),
    }
    ends = {words: pid for words, pid in going.items() if pid is not None and _ours(pid)}
    for words, pid in ends.items():
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        log(words)
    if not ends:
        log("No run is going on.")


def _restore(options: argparse.Namespace) -> int:
    station = Station(options.station, options.data_dir, options.python)
    picos = _open_picos()
    runner = Runner(station, picos, Run(time.time(), RUNS), log=log)
    with stop_on_signals() as signals:
        signals.shield()
        try:
            restored = runner.restore_earlier()
        finally:
            for pico in picos.values():
                pico.close()
    log("The station has its own settings again." if restored else "Nothing to restore.")
    return 0


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    try:
        if options.command in ("run", "video"):
            return _run(options) if options.command == "run" else _video(options)
        act = {
            "restore": _restore,
            "testbench": _testbench,
            "plug": _plug,
            "pico": _pico,
            "move": _move,
            "restart": _restart,
        }.get(options.command)
        if act is not None:
            with _alone():
                return act(options)
        if options.command == "list":
            _list(options.json)
        else:
            _stop()
    except RunGoesOn as exc:
        print(exc, file=sys.stderr)
        return BUSY
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    except hand.Silent as exc:
        print(exc, file=sys.stderr)
        return SILENT
    except (CheckFailed, RigError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
