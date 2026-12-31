# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Send commands to a simulating Pico from the test Pi, standard library only.

    python3 pico_command.py 1 "plug xbox" "axis lx 500" "release"
    python3 pico_command.py 2 "button w 1" "wait 300" "button w 0"

Commands are listed in pico/main.py; ``wait <ms>`` pauses in between. The exit status is 1
when a Pico refuses one or does not answer.
"""

import os
import select
import sys
import termios
import time
import tty

# Pico 1 on GPIO 14/15, Pico 2 on GPIO 4/5 (overlays uart0-pi5 and uart2-pi5).
PORTS = {"1": "/dev/ttyAMA0", "2": "/dev/ttyAMA2"}
TIMEOUT_S = 8.0  # plug answers once the host has set the device up, after five seconds at the latest


class Pico:
    def __init__(self, port: str) -> None:
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(self.fd, termios.TCSANOW)
        attributes = termios.tcgetattr(self.fd)
        attributes[4] = attributes[5] = termios.B115200
        termios.tcsetattr(self.fd, termios.TCSANOW, attributes)
        os.write(self.fd, b"\n")  # ends a line a dead sender left half written
        time.sleep(0.05)
        termios.tcflush(self.fd, termios.TCIFLUSH)

    def close(self) -> None:
        os.close(self.fd)

    def send(self, command: str, timeout: float = TIMEOUT_S) -> str:
        """The Pico's reply line; raises ``TimeoutError`` without one."""
        # Tells the reply from one a sender that was stopped did not wait for.
        tag = f"#{os.urandom(3).hex()} ".encode()
        os.write(self.fd, tag + command.encode() + b"\n")
        received = b""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError(f"no answer to {command!r}, got {received!r}")
            received += os.read(self.fd, 256)
            _, found, rest = received.partition(tag)  # a Pico that restarts can leave a stray byte before it
            if found and b"\n" in rest:
                return rest.partition(b"\n")[0].decode(errors="replace").strip()


def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] not in PORTS:
        print(__doc__)
        return 2
    pico = Pico(PORTS[sys.argv[1]])
    failed = False
    for command in sys.argv[2:]:
        if command.startswith("wait "):
            time.sleep(int(command[5:]) / 1000)
            continue
        try:
            reply = pico.send(command)
        except TimeoutError as exc:
            reply = f"error {exc}"
        print(f"{command}: {reply}")
        failed = failed or not reply.startswith("ok")
    pico.close()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
