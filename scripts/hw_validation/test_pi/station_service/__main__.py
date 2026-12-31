# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Run station checks on request. On the test Pi, in the directory above this one.

    python3 -m station_service serve
    python3 -m station_service pin
    python3 -m station_service key add "laptop"
    python3 -m station_service key list
    python3 -m station_service key remove "laptop"
    python3 -m station_service allow-cut
    python3 -m station_service allow-pictures 20300131-020000

``pin`` asks for the PIN people use. ``key add`` prints a key for an assistant, once. ``allow-cut`` lets an assistant
take the power from a station that does not say what it is doing, once in the next ten minutes.
``allow-pictures`` lets assistants see what the camera of the station showed during one run.
"""

from __future__ import annotations

import argparse
import getpass
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .access import Access
from .api import PORT, Server
from .jobs import Jobs
from .reports import Reports
from .service import Service
from .versions import Versions

STATE = Path.home() / ".local/state/station-service"
RUNS = Path.home() / "station-checks"
CHECKS = Path(__file__).parents[1]


def log(text: str) -> None:
    print(text, flush=True)  # journald adds the time


def _parser() -> argparse.ArgumentParser:
    assert __doc__ is not None
    parser = argparse.ArgumentParser(
        prog="station_service", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="take orders until stopped")
    serve.add_argument("--port", type=int, default=PORT)
    commands.add_parser("pin", help="set the PIN")
    pictures = commands.add_parser("allow-pictures", help="let assistants see the room camera's pictures of a run")
    pictures.add_argument("report")
    pictures.add_argument("--no-longer", action="store_true")
    commands.add_parser("allow-cut", help="agree to cut the power of a silent station")
    key = commands.add_parser("key", help="the keys of assistants").add_subparsers(dest="action", required=True)
    key.add_parser("list", help="show their names")
    for action, title in (("add", "make a key"), ("remove", "take a key away")):
        key.add_parser(action, help=title).add_argument("name")
    return parser


def _serve(access: Access, port: int) -> None:
    RUNS.mkdir(parents=True, exist_ok=True)
    jobs = Jobs(STATE, CHECKS, RUNS, log=log)
    server = Server(("0.0.0.0", port), Service(jobs, Reports(RUNS), Versions(STATE, CHECKS), access), access, log)
    stop = threading.Event()
    worker = threading.Thread(target=jobs.work, args=(stop,))

    def end(*_: Any) -> None:
        threading.Thread(target=server.shutdown).start()  # it waits for serve_forever, which this has interrupted

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    worker.start()
    log(f"Waiting for orders on port {server.server_port}.")
    try:
        server.serve_forever()
    finally:
        stop.set()
        worker.join()
        server.server_close()
    log("The service ends; a run goes on without it.")


def _ask_pin(access: Access) -> None:
    caller = access.caller(f"PIN {getpass.getpass('PIN: ')}", "127.0.0.1")
    if caller is None or not caller.person:
        raise ValueError("that is not the PIN")


def _key(access: Access, action: str, name: str) -> None:
    if action == "add":
        print(access.add_key(name))
        print("Copy the key now, it cannot be shown again.", file=sys.stderr)
    elif action == "remove":
        access.remove_key(name)
        print(f"The key {name} is no longer accepted.")
    else:
        for known, created in access.keys().items():
            print(f"{known}, since {time.strftime('%Y-%m-%d', time.localtime(created))}")


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    access = Access(STATE / "access.json")
    try:
        if options.command == "serve":
            _serve(access, options.port)
        elif options.command == "pin":
            pin = getpass.getpass("New PIN: ")
            if pin != getpass.getpass("Again: "):
                raise ValueError("these were two different ones")
            access.set_pin(pin)
            print("The PIN is set.")
        elif options.command == "allow-pictures":
            if Reports(RUNS).load(options.report) is None:
                raise ValueError(f"no such report: {options.report}")
            _ask_pin(access)
            access.allow_pictures(options.report, not options.no_longer)
            print("No longer." if options.no_longer else "Until it is taken back with --no-longer.")
        elif options.command == "allow-cut":
            _ask_pin(access)
            access.permit_cut()
            print("Once in the next ten minutes.")
        else:
            _key(access, options.action, getattr(options, "name", ""))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
