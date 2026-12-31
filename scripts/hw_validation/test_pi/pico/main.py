# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Pico 2 as one of the USB devices in roles.py, MicroPython.

Commands come in on UART0 (GP0 TX, GP1 RX, 115200 baud), one per line, each answered with a line
starting ``ok`` or ``error``:

    plug [<device> [<serial>]]   leave the bus and join it as that device, a NAME in roles.py; answers
                                 once the host has set it up, or with open=0 after OPEN_WAIT_MS
    unplug                       leave the bus
    demo                         show the device at work: axes and buttons, keys, movement or MIDI events
    restart                      back to the USB console for GRACE_MS
    status

and the device's own, listed at its ``command`` in roles.py: axis, button, release, note, cc, move, wheel, at.
A line may begin with a tag, ``#`` and any characters up to a space; its answer then begins with it too.

After power-on the normal USB console stays for GRACE_MS, so the files can still be replaced over USB;
then the Pico becomes the first device in roles.ROLES.
"""

import time

import machine
import roles
import usb.device
from machine import UART, Pin
from usb.device.core import Interface
from usb.device.hid import HIDInterface
from usb.device.midi import MIDIInterface

GRACE_MS = 5000
TICK_MS = 8
OFF_BUS_MS = 2000  # longer than the station's 1.5 s device scan
OPEN_WAIT_MS = 3000
DEMO_WAIT_MS = 6000

led = Pin("LED", Pin.OUT)


class HidPort(HIDInterface):
    def __init__(self, role):
        super().__init__(role.REPORT_DESCRIPTOR, set_report_buf=bytearray(8), interval_ms=8)
        self.request = None
        self.output = b""

    def on_set_report(self, report_data, report_id, report_type):
        self.output = bytes(report_data)
        if len(report_data) >= 2 and report_data[0] == 4:
            if report_data[1] >= roles.DEMO_CODE:
                self.request = report_data[1]
            else:
                led.value(report_data[1] & 1)
        return True

    def send(self, report):
        if self.busy():
            return False
        self.submit_xfer(self._int_ep, report)
        return True


class XboxPort(Interface):
    request = None

    def __init__(self):
        super().__init__()
        self.ep_out = self.ep_in = None
        self.output = b""
        self._rx = bytearray(32)

    def desc_cfg(self, desc, itf_num, ep_num, strs):
        desc.interface(itf_num, 2, 0xFF, 0x5D, 0x01)
        self.ep_out = ep_num
        self.ep_in = ep_num | 0x80
        desc.endpoint(self.ep_in, "interrupt", 32, 4)
        desc.endpoint(self.ep_out, "interrupt", 32, 8)

    def num_eps(self):
        return 1

    def on_open(self):
        super().on_open()
        self.submit_xfer(self.ep_out, self._rx, self._received)

    def _received(self, ep, result, size):
        if result == 0:
            self.output = bytes(self._rx[:size])
            if size >= 5 and self._rx[0] == 0:  # rumble: light the LED while either motor runs
                led.value(1 if self._rx[3] or self._rx[4] else 0)
        if self.is_open():
            self.submit_xfer(self.ep_out, self._rx, self._received)

    def send(self, report):
        if self.xfer_pending(self.ep_in):
            return False
        self.submit_xfer(self.ep_in, report)
        return True


class MidiPort(MIDIInterface):
    request = None
    output = b""

    def send(self, event):
        return self.send_event(*event)


def port_for(role):
    if isinstance(role, roles.Midi):
        return MidiPort()
    return XboxPort() if isinstance(role, roles.Xbox) else HidPort(role)


class Station:
    """The Pico's side of the cable: which device is on the bus and what it sends."""

    def __init__(self):
        self.role = roles.ROLES[0]()
        self.serial = None
        self.port = None
        self.sent = 0
        self.restart = False
        self._queue = []
        self._demo = None
        self._demo_at = 0
        self._return_after_demo = False
        self.plug(self.role, None)

    def plug(self, role, serial):
        self.unplug()
        role.reopened()
        self.role, self.serial = role, serial
        self.port = port_for(role)
        time.sleep_ms(OFF_BUS_MS)
        identity = {} if role.VID is None else {"id_vendor": role.VID, "id_product": role.PID}
        if role.BCD is not None:
            identity["bcd_device"] = role.BCD
        usb.device.get().init(
            self.port,
            builtin_driver=False,
            manufacturer_str=role.MANUFACTURER,
            product_str=role.PRODUCT,
            serial_str=serial or "".join(f"{b:02X}" for b in machine.unique_id()),
            max_power_ma=100,
            **identity,
        )
        # Reports sent before the host has set the device up would be lost.
        for _ in range(OPEN_WAIT_MS // 50):
            if self.is_open():
                break
            time.sleep_ms(50)

    def unplug(self):
        usb.device.get().active(False)
        self.port = None
        self.stop_demo()
        self._queue = []
        led.off()

    def is_open(self):
        return self.port is not None and self.port.is_open()

    def start_demo(self, wait_ms=0):
        self._demo = self.role.demo()
        self._demo_at = time.ticks_add(time.ticks_ms(), wait_ms)

    def stop_demo(self):
        self._demo = None
        self._return_after_demo = False
        self.role.release()

    def execute(self, line):
        """Run one command line, returning the reply."""
        words = line.split()
        if not words:
            raise ValueError("empty")
        verb, args = words[0], words[1:]
        if verb == "plug":
            role, serial = roles.parse_plug(args)
            self.plug(self.role if role is None else role(), serial if args else self.serial)
        elif verb in ("unplug", "demo", "restart", "status"):
            if args:
                raise ValueError(verb + " takes no value")
            if verb == "unplug":
                self.unplug()
            elif verb == "demo":
                self.stop_demo()
                self.start_demo()
            elif verb == "restart":
                self.restart = True  # once the reply is out
        else:
            if self._demo is not None:
                self.stop_demo()
            self.role.command(words)
        axes = ",".join(str(a) for a in self.role.axes)
        output = "" if self.port is None else "".join(f"{b:02x}" for b in self.port.output)
        return (
            f"ok device={self.role.NAME} plugged={int(self.port is not None)} open={int(self.is_open())} "
            f"sent={self.sent} axes={axes} buttons={self.role.pressed} output={output}"
        )

    def tick(self):
        request = None if self.port is None else self.port.request
        if request is not None:
            self.port.request = None
            self._serve(request)
        self._advance_demo()
        if not self.is_open():
            self.role.reopened()
            self._queue = []
            return
        if not self._queue:
            self._queue = self.role.due()
        # The host may reset the bus between the checks and the transfer.
        try:
            while self._queue and self.port.send(self._queue[0]):
                self._queue.pop(0)
                self.sent += 1
        except (ValueError, KeyError, OSError, RuntimeError):
            pass

    def _serve(self, request):
        """Act on a code the station wrote to the 3D Mouse's LED report."""
        index = request - roles.DEMO_CODE
        if request == roles.RESTART_CODE:
            machine.reset()
        elif index == 0:
            self.stop_demo()
            self.start_demo()
        elif 0 < index < len(roles.ROLES):
            self.plug(roles.ROLES[index](), self.serial)
            self.start_demo(DEMO_WAIT_MS)
            self._return_after_demo = True

    def _advance_demo(self):
        if self._demo is None or time.ticks_diff(time.ticks_ms(), self._demo_at) < 0:
            return
        step = next(self._demo, None)
        try:
            for words in step[1] if step else ():
                self.role.command(words)
        except ValueError:  # too many reports wait: nobody reads the device
            step = None
        if step is None:
            back = self._return_after_demo
            self.stop_demo()
            if back:
                self.plug(roles.ROLES[0](), self.serial)
            return
        self._demo_at = time.ticks_add(time.ticks_ms(), step[0])


def run():
    uart = UART(0, 115200, tx=Pin(0), rx=Pin(1), rxbuf=256)
    station = Station()
    line = b""
    while True:
        started = time.ticks_ms()
        while uart.any():
            char = uart.read(1)
            if char not in (b"\n", b"\r"):
                line = (line + char)[-160:]
                continue
            if line:
                tag = line.split(None, 1)[0] + b" " if line.startswith(b"#") else b""
                try:
                    reply = station.execute(line[len(tag) :].decode())
                except (ValueError, UnicodeError) as exc:
                    reply = f"error {exc}"
                uart.write(tag + reply.encode() + b"\n")
                line = b""
                if station.restart:
                    uart.flush()
                    machine.reset()
        station.tick()
        time.sleep_ms(max(0, TICK_MS - time.ticks_diff(time.ticks_ms(), started)))


for _ in range(GRACE_MS // 250):
    led.toggle()
    time.sleep_ms(250)
led.off()
run()
