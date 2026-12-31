# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Check the OpenFollow version installed on a station. Runs on the test Pi, in the directory above this one.

    python3 -m station_check list
    python3 -m station_check run --profile short --scope mouse3d
    python3 -m station_check run --test base.mouse3d --repeat 20
    python3 -m station_check stop
    python3 -m station_check restore

``run`` holds the station, loads its test settings and puts its own back at the end. ``restore`` does that by hand
after a run that could not. The exit status of a run is 1 when a check did not pass or the run did not finish.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from pico_command import PORTS
from pico_command import Pico as SerialPort

from . import capture, registry, report
from .plug import load_plugs
from .receivers import Receivers
from .runner import Pico, Rig, Run, Runner, stop_on_signals
from .station import CheckFailed, RigError, Station

RUNS = Path.home() / "station-checks"
PID = RUNS / "running.pid"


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
    commands.add_parser("list", help="show the checks and profiles")
    commands.add_parser("stop", help="end a run; it still restores the station's settings")
    commands.add_parser("restore", help="put the station's settings back")
    run = commands.add_parser("run", help="run checks")
    run.add_argument("--profile", help="a set of checks from profiles.toml, short without --test")
    run.add_argument("--scope", action="append", default=[], help="also every check of this area")
    run.add_argument("--test", action="append", default=[], help="also this check")
    run.add_argument("--repeat", type=int, help="how often --test and --scope run", default=1)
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


def _list() -> None:
    checks = registry.load_checks()
    for item in checks.values():
        print(f"{item.name:32} {item.title}, about {item.seconds} s")
    for name, wanted in registry.load_profiles().items():
        picked = registry.select(checks, wanted)
        print(f"profile {name}: {len(picked)} checks, about {registry.duration(picked) / 60:.0f} min")


def _running() -> int | None:
    try:
        pid = int(PID.read_text(encoding="utf-8"))
        if b"station_check" in Path(f"/proc/{pid}/cmdline").read_bytes():
            return pid
    except (OSError, ValueError):
        pass
    return None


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


def _run(options: argparse.Namespace) -> int:
    picked = registry.select(registry.load_checks(), _wanted(options))
    plugs = load_plugs()
    if _running() is not None:
        raise ValueError("a run is going on already; end it with stop")
    started = time.time()
    directory = RUNS / time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    directory.mkdir(parents=True)
    PID.write_text(str(os.getpid()), encoding="utf-8")
    run = Run(started, directory)
    picos = _open_picos()
    device = capture.find_device()
    card = capture.Capture.open(device) if device else None
    if card is None:
        log("No capture card: no pictures, and no checks of the Operator Screen.")
    station = Station(options.station, options.data_dir, options.python)
    receivers = Receivers()
    runner = Runner(station, picos, run, rig=Rig(receivers, card, plugs.get("camera"), plugs.get("station")), log=log)
    try:
        runner.execute(picked, wait_s=options.wait * 60)
    finally:
        report.write(run)
        receivers.close()
        for pico in picos.values():
            pico.close()
        if card is not None:
            card.close()
        PID.unlink(missing_ok=True)
    for trouble in run.trouble:
        log(trouble)
    print(f"\n{report.summary(run)}\nReport: {directory}", flush=True)
    return 0 if run.clean() else 1


def _restore(options: argparse.Namespace) -> int:
    if _running() is not None:
        raise ValueError("a run is going on; end it with stop, it restores the settings")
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
        if options.command == "run":
            return _run(options)
        if options.command == "restore":
            return _restore(options)
        if options.command == "list":
            _list()
        elif (pid := _running()) is None:
            log("No run is going on.")
        else:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            log("The run ends and restores the station's settings.")
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (CheckFailed, RigError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
