# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Pico 2 as a 3D Mouse, MicroPython. Commands (see puck.parse) come in on UART0: GP0 TX, GP1 RX, 115200 baud.

After power-on the normal USB console stays for GRACE_MS, so main.py can still be replaced over USB;
then the Pico becomes the 3D Mouse. A station can also start the demo by writing output report 4 with
DEMO_VALUE, which no LED command uses.
"""

import time

import machine
import puck
import usb.device
from machine import UART, Pin
from usb.device.hid import HIDInterface

GRACE_MS = 5000
REPORT_MS = 8
DEMO_VALUE = 0xA5

led = Pin("LED", Pin.OUT)
uart = UART(0, 115200, tx=Pin(0), rx=Pin(1), rxbuf=256)


class Puck(HIDInterface):
    def __init__(self):
        super().__init__(puck.REPORT_DESCRIPTOR, set_report_buf=bytearray(8), interval_ms=8)
        self.axes = [0] * 6
        self.buttons = 0
        self.demo_requested = False
        self.sent = 0
        self._sent_buttons = 0
        self._moving = False
        self._queue = []

    def on_open(self):
        super().on_open()
        self._sent_buttons = 0

    def on_set_report(self, report_data, report_id, report_type):
        if len(report_data) >= 2 and report_data[0] == 4:
            if report_data[1] == DEMO_VALUE:
                self.demo_requested = True
            else:
                led.value(report_data[1] & 1)
        return True

    def tick(self):
        """Queue the reports the state calls for and send one. A puck reports while deflected, then once at rest."""
        if not self.is_open():
            self._queue = []
            return
        if not self._queue:
            moving = any(self.axes)
            if moving or self._moving:
                self._queue += puck.axis_reports(self.axes)
            self._moving = moving
            if self.buttons != self._sent_buttons:
                self._queue.append(puck.button_report(self.buttons))
                self._sent_buttons = self.buttons
        # The host may reset the bus between the checks and the transfer.
        try:
            if self._queue and not self.busy():
                self.submit_xfer(self._int_ep, self._queue[0])
                self._queue.pop(0)
                self.sent += 1
        except (ValueError, KeyError, OSError, RuntimeError):
            pass


def plug(device):
    serial = "".join("%02X" % b for b in machine.unique_id())
    usb.device.get().init(
        device,
        builtin_driver=False,
        id_vendor=puck.VID,
        id_product=puck.PID,
        manufacturer_str=puck.MANUFACTURER,
        product_str=puck.PRODUCT,
        serial_str=serial,
        max_power_ma=100,
    )


def execute(device, verb, args):
    """Run one command, returning the reply."""
    if verb == "plug":
        plug(device)
    elif verb == "unplug":
        usb.device.get().active(False)
        device._open = False
    elif verb == "release":
        device.axes = [0] * 6
        device.buttons = 0
    elif verb == "axes":
        device.axes = list(args)
    elif verb == "axis":
        device.axes[args[0]] = args[1]
    elif verb == "button":
        bit = 1 << args[0]
        device.buttons = device.buttons | bit if args[1] else device.buttons & ~bit
    elif verb == "demo":
        device.demo_requested = True
    return "ok open=%d sent=%d axes=%s buttons=%d" % (
        device.is_open(),
        device.sent,
        ",".join(str(a) for a in device.axes),
        device.buttons,
    )


def run():
    device = Puck()
    plug(device)
    demo = None
    step_end = 0
    line = b""
    while True:
        started = time.ticks_ms()
        while uart.any():
            char = uart.read(1)
            if char not in (b"\n", b"\r"):
                line = (line + char)[-80:]
                continue
            if line:
                try:
                    demo = None
                    reply = execute(device, *puck.parse(line.decode()))
                except (ValueError, UnicodeError) as exc:
                    reply = "error %s" % exc
                uart.write(reply + "\n")
                line = b""
        if device.demo_requested:
            device.demo_requested = False
            demo = puck.demo_steps()
            step_end = started
        if demo is not None and time.ticks_diff(started, step_end) >= 0:
            step = next(demo, None)
            if step is None:
                demo = None
                device.axes, device.buttons = [0] * 6, 0
            else:
                step_end = time.ticks_add(started, step[0])
                device.axes, device.buttons = list(step[1]), step[2]
        device.tick()
        time.sleep_ms(max(0, REPORT_MS - time.ticks_diff(time.ticks_ms(), started)))


for _ in range(GRACE_MS // 250):
    led.toggle()
    time.sleep_ms(250)
led.off()
run()
