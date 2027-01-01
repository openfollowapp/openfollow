# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The simulated USB devices of the test Pi's Picos (scripts/hw_validation/test_pi/pico)."""

from __future__ import annotations

import importlib.util
import struct
import sys
import types
from itertools import groupby
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

PICO = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi" / "pico"


def _load_roles() -> Any:
    spec = importlib.util.spec_from_file_location("test_pi_pico_roles", PICO / "roles.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


roles = _load_roles()


def _run(role: Any, *lines: str) -> list[bytes]:
    for line in lines:
        role.command(line.split())
    return role.due()


def _report_bits(descriptor: bytes) -> dict[tuple[int, str], int]:
    """Bits per (report id, direction); asserts that the items parse and the collections balance."""
    i = depth = report_id = size = count = 0
    bits: dict[tuple[int, str], int] = {}
    while i < len(descriptor):
        prefix = descriptor[i]
        length = (0, 1, 2, 4)[prefix & 3]
        value = int.from_bytes(descriptor[i + 1 : i + 1 + length], "little")
        i += 1 + length
        item = prefix & 0xFC
        if item == 0xA0:
            depth += 1
        elif item == 0xC0:
            depth -= 1
        elif item == 0x84:
            report_id = value
        elif item == 0x74:
            size = value
        elif item == 0x94:
            count = value
        elif item in (0x80, 0x90):
            key = (report_id, "in" if item == 0x80 else "out")
            bits[key] = bits.get(key, 0) + size * count
    assert i == len(descriptor)
    assert depth == 0
    return bits


def test_descriptors_declare_the_reports_that_are_sent() -> None:
    assert _report_bits(roles.Mouse3D.REPORT_DESCRIPTOR) == {(1, "in"): 48, (2, "in"): 48, (3, "in"): 16, (4, "out"): 8}
    assert _report_bits(roles.Gamepad.REPORT_DESCRIPTOR) == {(0, "in"): 64}
    assert _report_bits(roles.Keyboard.REPORT_DESCRIPTOR) == {(0, "in"): 64, (0, "out"): 8}
    assert _report_bits(roles.Mouse.REPORT_DESCRIPTOR) == {(0, "in"): 48}
    assert _report_bits(roles.Pointer.REPORT_DESCRIPTOR) == {(0, "in"): 48}
    assert len(roles.Keyboard().due()[0]) == 8
    assert len(_run(roles.Mouse(), "move 1 1")[0]) == len(_run(roles.Pointer(), "at 1 1")[0]) == 6
    assert len(roles.Gamepad().due()[0]) == 8


@pytest.mark.parametrize("name", roles.Mouse3D.AXES)
@pytest.mark.parametrize("value", [1000, -1000])
def test_mouse3d_axes_reach_full_deflection_on_the_station(name: str, value: int) -> None:
    from pyspacemouse import get_device_specs

    spec = next(s for s in get_device_specs().values() if (s.vendor_id, s.product_id) == (0x046D, 0xC626))
    reports = {r[0]: r for r in _run(roles.Mouse3D(), f"axis {name} {value}")}
    decoded = {}
    for axis, at in spec.mappings.items():
        raw = struct.unpack("<h", bytes((reports[at.channel][at.byte1], reports[at.channel][at.byte2])))[0]
        decoded[axis] = abs(raw) / spec.axis_scale
    assert decoded == {axis: 1.0 if axis == name else 0.0 for axis in decoded}


def test_the_checks_know_which_way_openfollow_counts_each_axis(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyspacemouse import get_device_specs

    from openfollow.input.mouse3d import _AXIS_SOURCE

    monkeypatch.syspath_prepend(str(PICO.parent))
    named = importlib.import_module("station_check.agent").MOUSE3D_AXES
    spec = next(s for s in get_device_specs().values() if (s.vendor_id, s.product_id) == (0x046D, 0xC626))
    for name, source in _AXIS_SOURCE.items():
        axis, sign = named[name]
        reports = {r[0]: r for r in _run(roles.Mouse3D(), f"axis {axis} 1000")}
        at = spec.mappings[source]
        raw = struct.unpack("<h", bytes((reports[at.channel][at.byte1], reports[at.channel][at.byte2])))[0]
        assert raw * at.scale / spec.axis_scale == sign, name


def test_mouse3d_repeats_while_deflected_and_reports_rest_once() -> None:
    role = roles.Mouse3D()
    assert role.due() == []
    assert [r[0] for r in _run(role, "axis x 500")] == [1, 2]
    assert [r[0] for r in role.due()] == [1, 2]
    assert role.due()[0][1:3] == struct.pack("<h", 175)
    assert _run(role, "release") == [b"\x01" + bytes(6), b"\x02" + bytes(6)]
    assert role.due() == []


def test_mouse3d_reports_a_held_button_again_after_replug() -> None:
    role = roles.Mouse3D()
    assert _run(role, "button right 1") == [b"\x03\x02\x00"]
    assert role.due() == []
    role.reopened()
    assert role.due() == [b"\x03\x02\x00"]


@pytest.mark.parametrize(
    ("lines", "report"),
    [
        ((), "8080808008000000"),
        (("axis lx 1000 ly 1000",), "ff01808008000000"),
        (("axis rx -1000 ry -1000",), "808001ff08000000"),
        (("button a 1",), "8080808028000000"),
        (("button rs 1",), "8080808008800000"),
        (("button up 1", "button right 1"), "8080808001000000"),
        (("button left 1", "button right 1"), "8080808008000000"),
    ],
)
def test_gamepad_reports(lines: tuple[str, ...], report: str) -> None:
    assert _run(roles.Gamepad(), *lines) == [bytes.fromhex(report)]


@pytest.mark.parametrize(
    ("lines", "start"),
    [
        ((), "00140000"),
        (("button up 1",), "00140100"),
        (("button lb 1",), "00140001"),
        (("button guide 1",), "00140004"),
        (("button a 1",), "00140010"),
        (("button y 1",), "00140080"),
        (("axis lt 1000 rt 500",), "00140000ff7f"),
        (("axis lx 1000 ly -1000",), "001400000000ff7f0180"),
    ],
)
def test_xbox_reports(lines: tuple[str, ...], start: str) -> None:
    (report,) = _run(roles.Xbox(), *lines)
    assert report == bytes.fromhex(start).ljust(20, b"\0")


def test_gamepad_repeats_its_report() -> None:
    role = roles.Gamepad()
    assert role.due() == role.due() == [bytes.fromhex("8080808008000000")]


def test_xbox_reports_changes_only() -> None:
    role = roles.Xbox()
    assert len(role.due()) == 1
    assert role.due() == []
    assert len(_run(role, "button b 1")) == 1
    assert role.due() == []


def test_midi_events() -> None:
    role = roles.Midi()
    assert _run(role, "note 1 60 100", "note 16 60 0", "cc 2 7 127") == [
        (0x9, 0x90, 60, 100),
        (0x8, 0x8F, 60, 0),
        (0xB, 0xB1, 7, 127),
    ]
    assert role.due() == []


@pytest.mark.parametrize(
    ("lines", "report"),
    [
        ((), "0000000000000000"),
        (("button a 1",), "0000040000000000"),
        (("button z 1", "button 1 1", "button 0 1"), "00001d1e27000000"),
        (("button enter 1", "button f1 1", "button up 1"), "0000283a52000000"),
        (("button leftshift 1", "button w 1"), "02001a0000000000"),
        (("button rightmeta 1",), "8000000000000000"),
        (("button w 1", "button d 1", "button w 0"), "0000070000000000"),
        (("button w 1", "release"), "0000000000000000"),
    ],
)
def test_keyboard_reports(lines: tuple[str, ...], report: str) -> None:
    assert _run(roles.Keyboard(), *lines) == [bytes.fromhex(report)]


def test_keyboard_holds_six_keys_and_every_modifier() -> None:
    role = roles.Keyboard()
    (report,) = _run(role, *(f"button {key} 1" for key in (*"abcdef", *roles.Keyboard.MODIFIERS)))
    assert report == bytes.fromhex("ff00040506070809")
    with pytest.raises(ValueError, match="six keys"):
        role.command(["button", "g", "1"])
    assert role.due() == []


def test_mouse_keeps_the_order_of_clicks_and_movement() -> None:
    role = roles.Mouse()
    assert _run(role, "button left 1", "move 300 -2", "button left 0", "button right 1") == [
        bytes.fromhex(report) for report in ("010000000000", "012c01feff00", "000000000000", "020000000000")
    ]
    assert role.due() == []
    assert _run(role, "release") == [bytes(6)]


@pytest.mark.parametrize(("steps", "report"), [(3, "000000000001"), (-3, "0000000000ff")])
def test_mouse_wheel_turns_one_step_per_report(steps: int, report: str) -> None:
    assert _run(roles.Mouse(), f"wheel {steps}") == [bytes.fromhex(report)] * 3


def test_mouse_refuses_more_than_it_can_hold() -> None:
    role = roles.Mouse()
    for _ in range(3):
        role.command(["wheel", "20"])
    with pytest.raises(ValueError, match="too many"):
        role.command(["wheel", "20"])
    assert len(role.due()) == 60


@pytest.mark.parametrize("cls", [roles.Mouse, roles.Pointer])
def test_mouse_reports_a_held_button_again_after_replug(cls: Any) -> None:
    role = cls()
    assert _run(role, "button right 1") == [b"\x02" + bytes(5)]
    role.reopened()
    assert role.due() == [b"\x02" + bytes(5)]


def test_mouse_release_between_waiting_reports_is_kept() -> None:
    reports = _run(roles.Mouse(), "button left 1", "wheel 2", "release", "button left 1")
    assert [report[0] for report in reports] == [1, 1, 1, 0, 1]


def test_pointer_stays_where_it_was_sent() -> None:
    assert _run(roles.Pointer(), "at 32767 256", "button left 1", "wheel -1") == [
        bytes.fromhex(report) for report in ("00ff7f000100", "01ff7f000100", "01ff7f0001ff")
    ]


@pytest.mark.parametrize(
    ("cls", "line"),
    [
        (roles.Mouse3D, "axis x 1001"),
        (roles.Mouse3D, "axis x -1001"),
        (roles.Mouse3D, "axis x abc"),
        (roles.Mouse3D, "axis x None"),
        (roles.Mouse3D, "axis lx 1"),
        (roles.Mouse3D, "axis x"),
        (roles.Mouse3D, "axis"),
        (roles.Mouse3D, "axis x 1 y 1001"),
        (roles.Mouse3D, "button left 2"),
        (roles.Mouse3D, "button left True"),
        (roles.Mouse3D, "button a 1"),
        (roles.Mouse3D, "note 1 60 100"),
        (roles.Mouse3D, "release now"),
        (roles.Mouse3D, "jump"),
        (roles.Xbox, "axis lt -1"),
        (roles.Midi, "note 0 60 100"),
        (roles.Midi, "note 17 60 100"),
        (roles.Midi, "note 1 128 100"),
        (roles.Midi, "cc 1 1 abc"),
        (roles.Midi, "cc 1 1"),
        (roles.Midi, "axis x 1"),
        (roles.Keyboard, "button ctrl 1"),
        (roles.Keyboard, "button a True"),
        (roles.Keyboard, "axis x 1"),
        (roles.Mouse, "move 1"),
        (roles.Mouse, "move 1 abc"),
        (roles.Mouse, "move 32768 0"),
        (roles.Mouse, "move 0 -32768"),
        (roles.Mouse, "wheel 21"),
        (roles.Mouse, "wheel None"),
        (roles.Mouse, "at 1 1"),
        (roles.Pointer, "at 1"),
        (roles.Pointer, "at -1 0"),
        (roles.Pointer, "at 0 32768"),
        (roles.Pointer, "at 0 True"),
        (roles.Pointer, "move 1 1"),
    ],
)
def test_a_refused_command_changes_nothing(cls: Any, line: str) -> None:
    role = cls()
    role.due()
    with pytest.raises(ValueError):
        role.command(line.split())
    assert role.due() == []


@pytest.mark.parametrize("args", [["joystick"], ["midi", "a-b"], ["midi", "x" * 33], ["midi", "A", "B"]])
def test_plug_refuses(args: list[str]) -> None:
    with pytest.raises(ValueError):
        roles.parse_plug(args)


def test_plug_names_a_device_and_a_serial() -> None:
    assert roles.parse_plug([]) == (None, None)
    assert roles.parse_plug(["xbox"]) == (roles.Xbox, None)
    assert roles.parse_plug(["midi", "UNIT2"]) == (roles.Midi, "UNIT2")


class _StopRun(Exception):
    pass


class _Bench:
    """MicroPython's modules as far as main.py uses them, on a simulated clock."""

    def __init__(self) -> None:
        self.now = 0
        self.until = 0
        self.script: dict[int, str] = {}
        self.rx = b""
        self.replies: list[str] = []
        self.plugged: list[dict[str, Any]] = []
        self.sent: list[Any] = []
        self.port: Any = None
        self.resets = 0
        self.opens_after = 0  # ms the host takes to set a device up
        self.open_at: int | None = None
        self.transfer_ms = 0  # how long the host takes to fetch a report
        self.busy_until = 0
        self.fail_at: int | None = None  # the next transfer from then on fails, as on a bus reset

    def sleep_ms(self, ms: int) -> None:
        self.now += max(ms, 1)
        if self.open_at is not None and self.now >= self.open_at:
            self.open_at = None
            self.port.on_open()
        for at in [t for t in self.script if t <= self.now]:
            self.rx += self.script.pop(at).encode() + b"\n"
        if self.now > self.until:
            raise _StopRun

    def reset(self) -> None:
        self.resets += 1

    def busy(self) -> bool:
        return self.now < self.busy_until

    def transfer(self, data: Any) -> None:
        if self.fail_at is not None and self.now >= self.fail_at:
            self.fail_at = None
            raise OSError
        if self.busy():
            raise RuntimeError("xfer_pending")
        self.sent.append(data)
        self.busy_until = self.now + self.transfer_ms

    def modules(self) -> dict[str, types.ModuleType]:
        bench = self

        class Interface:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._open = False
                self._int_ep = 0x81

            def on_open(self) -> None:
                self._open = True

            def is_open(self) -> bool:
                return self._open

            def busy(self) -> bool:
                return bench.busy()

            def xfer_pending(self, ep: int) -> bool:
                return bench.busy()

            def submit_xfer(self, ep: int, data: Any, done: Any = None) -> None:
                if ep & 0x80:
                    bench.transfer(bytes(data))

            def send_event(self, *event: int) -> bool:
                if bench.busy():
                    return False
                bench.transfer(event)
                return True

        class Device:
            def init(self, port: Any, **identity: Any) -> None:
                bench.port = port
                bench.plugged.append(identity)
                if hasattr(port, "ep_in"):
                    port.ep_in, port.ep_out = 0x81, 0x01
                bench.open_at = bench.now + bench.opens_after

            def active(self, on: bool) -> None:
                bench.open_at = None
                if bench.port is not None:
                    bench.port._open = False

        class Uart:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def any(self) -> int:
                return len(bench.rx)

            def read(self, count: int) -> bytes:
                out, bench.rx = bench.rx[:count], bench.rx[count:]
                return out

            def write(self, text: bytes) -> None:
                assert not bench.resets
                bench.replies.append(text.decode().strip())

            def flush(self) -> None:
                pass

        class Pin:
            OUT = 1

            def __init__(self, *args: Any) -> None:
                pass

            def value(self, on: int) -> None:
                pass

            def toggle(self) -> None:
                pass

            def off(self) -> None:
                pass

        device = Device()
        contents: dict[str, dict[str, Any]] = {
            "time": {
                "sleep_ms": self.sleep_ms,
                "ticks_ms": lambda: self.now,
                "ticks_add": lambda a, b: a + b,
                "ticks_diff": lambda a, b: a - b,
            },
            "machine": {"UART": Uart, "Pin": Pin, "unique_id": lambda: b"\x01\xab", "reset": self.reset},
            "roles": vars(roles),
            "usb": {},
            "usb.device": {"get": lambda: device},
            "usb.device.core": {"Interface": Interface},
            "usb.device.hid": {"HIDInterface": Interface},
            "usb.device.midi": {"MIDIInterface": Interface},
        }
        modules = {}
        for name, attributes in contents.items():
            modules[name] = types.ModuleType(name)
            vars(modules[name]).update({k: v for k, v in attributes.items() if not k.startswith("__")})
        modules["usb"].device = modules["usb.device"]  # type: ignore[attr-defined]
        return modules

    def run(self, monkeypatch: pytest.MonkeyPatch, until: int) -> None:
        self.until = until
        code = compile((PICO / "main.py").read_text(encoding="utf-8"), "main.py", "exec")
        with monkeypatch.context() as patch:
            for name, module in self.modules().items():
                patch.setitem(sys.modules, name, module)
            with pytest.raises(_StopRun):
                exec(code, {"__name__": "__main__"})  # noqa: S102


def test_pico_starts_as_a_3d_mouse_with_its_own_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.run(monkeypatch, 10_000)
    (identity,) = bench.plugged
    assert (identity["id_vendor"], identity["id_product"], identity["serial_str"]) == (0x046D, 0xC626, "01AB")
    assert bench.sent == []


def test_pico_switches_device_on_command(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {
        8000: "axis x 1000",
        8100: "plug midi UNIT2",
        12000: "cc 1 7 64",
        12100: "axis x 1000",
        12200: "unplug",
        12300: "cc 1 7 65",
        12400: "plug",
        15000: "status",
    }
    bench.run(monkeypatch, 16_000)
    assert [p["product_str"] for p in bench.plugged] == [
        "SpaceNavigator",
        "OpenFollow Test MIDI",
        "OpenFollow Test MIDI",
    ]
    assert [p["serial_str"] for p in bench.plugged] == ["01AB", "UNIT2", "UNIT2"]
    assert [s for s in bench.sent if isinstance(s, tuple)] == [(0xB, 0xB0, 7, 64)]
    assert [r.split()[0] for r in bench.replies] == ["ok", "ok", "ok", "error", "ok", "ok", "ok", "ok"]
    assert bench.replies[5].startswith("ok device=midi plugged=0 open=0")
    assert bench.replies[-1].startswith("ok device=midi plugged=1 open=1")


@pytest.mark.parametrize("index", range(len(roles.ROLES)))
def test_station_starts_a_demo_through_the_led_report(monkeypatch: pytest.MonkeyPatch, index: int) -> None:
    bench = _Bench()
    original = bench.sleep_ms

    def sleep_ms(ms: int) -> None:
        original(ms)
        if bench.now >= 8000 and not asked:
            asked.append(True)
            bench.port.on_set_report(bytes((4, roles.DEMO_CODE + index)), 4, 2)

    asked: list[bool] = []
    monkeypatch.setattr(bench, "sleep_ms", sleep_ms)
    bench.run(monkeypatch, 60_000)
    names = [p["product_str"] for p in bench.plugged]
    demoed = roles.ROLES[index].PRODUCT
    assert names == (["SpaceNavigator"] if index == 0 else ["SpaceNavigator", demoed, "SpaceNavigator"])
    assert len(bench.sent) > 10


@pytest.mark.parametrize("cls", [roles.Gamepad, roles.Xbox])
def test_pad_demo_closes_the_menu_it_opens(cls: Any) -> None:
    pressed = [
        words[1] for _ms, commands in cls().demo() for words in commands if words[0] == "button" and words[2] == "1"
    ]
    assert pressed[-2:] == ["back", "b"]
    assert sorted(pressed) == sorted(cls.BUTTONS)


def test_a_tagged_command_is_answered_with_its_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "#a1 status", 8100: "#b2 bogus 1", 8200: "#c3", 8300: "status"}
    bench.run(monkeypatch, 9000)
    assert [reply.split()[:2] for reply in bench.replies[:3]] == [["#a1", "ok"], ["#b2", "error"], ["#c3", "error"]]
    assert bench.replies[3].startswith("ok ")


@pytest.mark.parametrize("device", ["gamepad", "xbox", "midi", "keyboard", "mouse"])
def test_a_slow_host_gets_every_report_in_order(monkeypatch: pytest.MonkeyPatch, device: str) -> None:
    lines = {
        "midi": [f"cc 1 7 {i}" for i in range(20)],
        "mouse": [f"move {i} 0" for i in range(20)],
    }.get(device, [])
    if not lines:
        button = "a" if device != "keyboard" else "w"
        lines = [f"button {button} 1", *["status"] * 5, f"button {button} 0"]  # held longer than one transfer
    sent = {}
    for transfer_ms in (0, 70):
        bench = _Bench()
        bench.transfer_ms = transfer_ms
        bench.script = {8000: f"plug {device}"} | {12_000 + 50 * i: line for i, line in enumerate(lines)}
        bench.run(monkeypatch, 20_000)
        sent[transfer_ms] = [report for report, _ in groupby(bench.sent)]  # a gamepad repeats its report
    assert len(sent[0]) >= 2
    assert sent[70] == sent[0]


def test_a_failed_transfer_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "plug keyboard", 12_000: "button w 1", 12_500: "button w 0"}
    bench.fail_at = 12_000
    bench.run(monkeypatch, 14_000)
    assert [bool(any(report)) for report in bench.sent] == [False, True, False]


def test_a_held_key_is_reported_again_after_the_bus_was_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "plug keyboard", 12_000: "button w 1"}
    original = bench.sleep_ms

    def sleep_ms(ms: int) -> None:
        original(ms)
        if 13_000 <= bench.now < 13_500:
            bench.port._open = False
        elif bench.now >= 13_500:
            bench.port._open = True

    monkeypatch.setattr(bench, "sleep_ms", sleep_ms)
    bench.run(monkeypatch, 14_000)
    assert [bool(any(report)) for report in bench.sent] == [False, True, True]


def test_a_demo_nobody_reads_ends_and_the_pico_still_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "plug mouse", 12_000: "demo", 16_000: "demo", 20_000: "status"}
    bench.transfer_ms = 10**6
    bench.run(monkeypatch, 21_000)
    assert [reply.split()[0] for reply in bench.replies] == ["ok"] * 4


def test_a_demo_of_the_station_keeps_the_serial_number(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "plug mouse3d UNIT2"}
    original = bench.sleep_ms
    asked: list[bool] = []

    def sleep_ms(ms: int) -> None:
        original(ms)
        if bench.now >= 12_000 and not asked:
            asked.append(True)
            bench.port.on_set_report(bytes((4, roles.DEMO_CODE + 1)), 4, 2)

    monkeypatch.setattr(bench, "sleep_ms", sleep_ms)
    bench.run(monkeypatch, 60_000)
    assert [p["serial_str"] for p in bench.plugged] == ["01AB", "UNIT2", "UNIT2", "UNIT2"]


def test_a_new_connection_gets_no_events_of_the_old_one(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "plug mouse", 12_000: "wheel 20\nplug"}
    bench.run(monkeypatch, 16_000)
    assert len(bench.plugged) == 3
    assert not any(any(report) for report in bench.sent)


def test_midi_release_ends_the_sounding_notes() -> None:
    role = roles.Midi()
    assert len(_run(role, "note 1 60 100", "note 2 61 100", "note 1 62 100", "note 1 62 0")) == 4
    role.release()
    assert role.due() == [(0x8, 0x80, 60, 0), (0x8, 0x81, 61, 0)]
    role.release()
    assert role.due() == []


def test_restart_command(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _Bench()
    bench.script = {8000: "restart"}
    bench.run(monkeypatch, 8010)
    assert bench.resets == 1
    assert [reply.split()[0] for reply in bench.replies] == ["ok"]


@pytest.mark.parametrize(("opens_after", "opened", "sent"), [(1000, "open=1", 3), (60_000, "open=0", 0)])
def test_plug_answers_once_the_host_has_set_the_device_up(
    monkeypatch: pytest.MonkeyPatch, opens_after: int, opened: str, sent: int
) -> None:
    bench = _Bench()
    bench.opens_after = opens_after
    bench.script = {11_000: "plug pointer\nat 100 100\nbutton left 1\nbutton left 0"}
    bench.run(monkeypatch, 20_000)
    assert opened in bench.replies[0]
    assert len(bench.sent) == sent


@pytest.mark.parametrize(("code", "resets"), [(roles.RESTART_CODE, 1), (0xAE, 0), (0x01, 0)])
def test_led_report_codes(monkeypatch: pytest.MonkeyPatch, code: int, resets: int) -> None:
    bench = _Bench()
    original = bench.sleep_ms
    asked: list[bool] = []

    def sleep_ms(ms: int) -> None:
        original(ms)
        if bench.now >= 8000 and not asked:
            asked.append(True)
            bench.port.on_set_report(bytes((4, code)), 4, 2)

    monkeypatch.setattr(bench, "sleep_ms", sleep_ms)
    bench.run(monkeypatch, 20_000)
    assert bench.resets == resets
    assert len(bench.plugged) == 1


@pytest.mark.parametrize("cls", roles.ROLES)
def test_demo_ends_at_rest(cls: Any) -> None:
    role = cls()
    for _ms, commands in role.demo():
        for words in commands:
            role.command(words)
        role.due()
    assert not any(role.axes)
    assert role.pressed == 0
