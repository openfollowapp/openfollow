# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Copy files to a MicroPython board over its USB console, standard library only.

    python3 pico_upload.py /dev/ttyACM0 pico/roles.py:roles.py pico/main.py:main.py

Within the first seconds after power-on, before main.py makes the board a simulated device.
"""

import os
import select
import sys
import termios
import time
import tty


class Board:
    def __init__(self, port: str) -> None:
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(self.fd, termios.TCSANOW)

    def write(self, data: bytes) -> None:
        while data:
            data = data[os.write(self.fd, data[:64]) :]
            time.sleep(0.002)

    def read_until(self, end: bytes, timeout: float = 5.0) -> bytes:
        got = b""
        deadline = time.monotonic() + timeout
        while not got.endswith(end):
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError(f"waited for {end!r}, got {got[-200:]!r}")
            got += os.read(self.fd, 1)
        return got

    def enter(self) -> None:
        self.write(b"\r\x03\x03")
        time.sleep(0.3)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        self.write(b"\r\x01")
        self.read_until(b"raw REPL; CTRL-B to exit\r\n>")

    def run(self, code: str) -> str:
        self.write(code.encode() + b"\x04")
        self.read_until(b"OK")
        out = self.read_until(b"\x04")[:-1]
        err = self.read_until(b"\x04>")[:-2]
        if err:
            raise RuntimeError(err.decode(errors="replace"))
        return out.decode(errors="replace")


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    board = Board(sys.argv[1])
    board.enter()
    print(board.run("import sys; print(sys.version, sys.implementation._machine)").strip())
    for pair in sys.argv[2:]:
        source, _, target = pair.partition(":")
        with open(source, "rb") as f:
            data = f.read()
        parts = target.split("/")[:-1]
        for i in range(len(parts)):
            board.run(f"import os\ntry:\n os.mkdir({'/'.join(parts[: i + 1])!r})\nexcept OSError:\n pass")
        board.run(f"f = open({target!r}, 'wb')")
        for i in range(0, len(data), 256):
            board.run(f"f.write({data[i : i + 256]!r})")
        board.run("f.close()")
        size, digest = board.run(
            f"import os, hashlib, binascii\nd = open({target!r}, 'rb').read()\n"
            "print(len(d), binascii.hexlify(hashlib.sha256(d).digest()).decode())"
        ).split()
        import hashlib

        if (int(size), digest) != (len(data), hashlib.sha256(data).hexdigest()):
            raise RuntimeError(f"{target}: the copy differs")
        print(f"{target}: {size} bytes, checked")
    board.write(b"import machine\nmachine.reset()\x04")  # starts the new program
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
