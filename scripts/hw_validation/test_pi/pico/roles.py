# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The devices a Pico can be: identity, reports and commands. No hardware access, runs under CPython too.

Axis values are in thousandths of full deflection, positive right / up / as the device counts.
"""

FULL = 1000

# Output report 4 of the 3D Mouse with DEMO_CODE + i plays role i's demo, then returns to the 3D Mouse.
# RESTART_CODE restarts the Pico into its USB console. No LED command uses these values, so a station
# can test every role and replace the program without the UART.
DEMO_CODE = 0xA0
RESTART_CODE = 0xAF


def _scaled(value, full):
    size = abs(value) * full // FULL
    return size if value >= 0 else -size


def _le16(value):
    return (value & 0xFFFF).to_bytes(2, "little")


class Role:
    NAME = ""
    VID = None  # None keeps the Pico's own
    PID = None
    BCD = None
    MANUFACTURER = "OpenFollow"
    PRODUCT = ""
    AXES = ()
    ONE_SIDED = ()  # axes without a negative half
    BUTTONS = ()

    def __init__(self):
        self.reopened()
        self.release()

    def release(self):
        self.axes = [0] * len(self.AXES)
        self.pressed = 0

    def reopened(self):
        """Forget what the host was told: it enumerated the device anew."""
        self._last = None

    def set_axis(self, name, value):
        if name not in self.AXES:
            raise ValueError("no such axis")
        value = int(value)
        if not (0 if name in self.ONE_SIDED else -FULL) <= value <= FULL:
            raise ValueError("value out of range")
        self.axes[self.AXES.index(name)] = value

    def set_button(self, name, down):
        if name not in self.BUTTONS:
            raise ValueError("no such button")
        if down not in ("0", "1"):
            raise ValueError("a button is 0 or 1")
        bit = 1 << self.BUTTONS.index(name)
        self.pressed = self.pressed | bit if down == "1" else self.pressed & ~bit

    def axis(self, name):
        return self.axes[self.AXES.index(name)]

    def down(self, name):
        return bool(self.pressed >> self.BUTTONS.index(name) & 1)

    def due(self):
        """The reports to send now."""
        report = self.report()
        if report == self._last:
            return []
        self._last = report
        return [report]

    def report(self):
        raise NotImplementedError

    def command(self, words):
        """Apply one command; raises ``ValueError`` with what is wrong.

        axis <name> <value> [<name> <value> ...]
        button <name> <0|1>
        release
        """
        verb, args = words[0], words[1:]
        if verb == "axis" and args and len(args) % 2 == 0:
            before = list(self.axes)
            try:
                for i in range(0, len(args), 2):
                    self.set_axis(args[i], args[i + 1])
            except ValueError:
                self.axes = before
                raise
        elif verb == "button" and len(args) == 2:
            self.set_button(args[0], args[1])
        elif verb == "release" and not args:
            self.release()
        else:
            raise ValueError("unknown command")

    def demo(self):
        """``(ms, commands)`` steps: each axis to half deflection both ways, then each button.

        ``back`` opens a menu on the station, so it comes last and ``b`` closes it before ``a`` could confirm.
        """
        for name in self.AXES:
            for value in (FULL // 2,) if name in self.ONE_SIDED else (FULL // 2, -FULL // 2):
                yield 700, (("axis", name, str(value)),)
                yield 300, (("axis", name, "0"),)
        last = tuple(name for name in ("back", "b") if name in self.BUTTONS)
        for name in tuple(name for name in self.BUTTONS if name not in last) + last:
            yield 300, (("button", name, "1"),)
            yield 300, (("button", name, "0"),)


class Mouse3D(Role):
    """SpaceNavigator: the station's udev rule and device profile match on the IDs."""

    NAME = "mouse3d"
    VID = 0x046D
    PID = 0xC626
    MANUFACTURER = "3Dconnexion"
    PRODUCT = "SpaceNavigator"
    AXES = ("x", "y", "z", "pitch", "roll", "yaw")
    BUTTONS = ("left", "right")
    RAW_FULL = 350

    # Report 1: translation, 2: rotation, 3: two buttons, 4 (output): LED.
    REPORT_DESCRIPTOR = bytes(
        (
            0x05, 0x01, 0x09, 0x08, 0xA1, 0x01,  # Generic Desktop, Multi-axis Controller, Application
            0xA1, 0x00, 0x85, 0x01,  # Physical, report 1
            0x16, 0xA2, 0xFE, 0x26, 0x5E, 0x01,  # logical -350..350
            0x36, 0x88, 0xFA, 0x46, 0x78, 0x05, 0x55, 0x0C, 0x65, 0x11,  # physical -1400..1400
            0x09, 0x30, 0x09, 0x31, 0x09, 0x32, 0x75, 0x10, 0x95, 0x03, 0x81, 0x02, 0xC0,  # X, Y, Z
            0xA1, 0x00, 0x85, 0x02,  # Physical, report 2
            0x09, 0x33, 0x09, 0x34, 0x09, 0x35, 0x75, 0x10, 0x95, 0x03, 0x81, 0x02, 0xC0,  # Rx, Ry, Rz
            0xA1, 0x02, 0x85, 0x03, 0x05, 0x09, 0x19, 0x01, 0x29, 0x02,  # Logical, report 3, buttons 1-2
            0x15, 0x00, 0x25, 0x01, 0x35, 0x00, 0x45, 0x01, 0x55, 0x00, 0x65, 0x00,
            0x75, 0x01, 0x95, 0x02, 0x81, 0x02, 0x95, 0x0E, 0x81, 0x03, 0xC0,
            0xA1, 0x02, 0x85, 0x04, 0x05, 0x08, 0x09, 0x4B,  # Logical, report 4, generic indicator
            0x75, 0x01, 0x95, 0x01, 0x91, 0x02, 0x95, 0x07, 0x91, 0x03, 0xC0,
            0xC0,
        )
    )  # fmt: skip

    def reopened(self):
        self._moving = False
        self._last = 0

    def due(self):
        """A puck repeats its axes while deflected, then reports rest once."""
        out = []
        moving = any(self.axes)
        if moving or self._moving:
            for report_id, values in ((1, self.axes[:3]), (2, self.axes[3:])):
                out.append(bytes((report_id,)) + b"".join(_le16(_scaled(v, self.RAW_FULL)) for v in values))
        self._moving = moving
        if self.pressed != self._last:
            self._last = self.pressed
            out.append(bytes((3, self.pressed, 0)))
        return out


class Gamepad(Role):
    """Logitech F310 in DirectInput mode: a plain HID pad with a hat and digital triggers."""

    NAME = "gamepad"
    VID = 0x046D
    PID = 0xC216
    BCD = 0x0414
    MANUFACTURER = "Logitech"
    PRODUCT = "Logitech Dual Action"
    AXES = ("lx", "ly", "rx", "ry")
    BUTTONS = ("x", "a", "b", "y", "lb", "rb", "lt", "rt", "back", "start", "ls", "rs", "up", "down", "left", "right")
    # Hat value by (right - left, up - down), clockwise from up; 8 is centred.
    HAT = {(0, 1): 0, (1, 1): 1, (1, 0): 2, (1, -1): 3, (0, -1): 4, (-1, -1): 5, (-1, 0): 6, (-1, 1): 7}

    REPORT_DESCRIPTOR = bytes(
        (
            0x05, 0x01, 0x09, 0x04, 0xA1, 0x01,  # Generic Desktop, Joystick, Application
            0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x04,  # 0..255, four bytes
            0x09, 0x30, 0x09, 0x31, 0x09, 0x32, 0x09, 0x35, 0x81, 0x02,  # X, Y, Z, Rz
            0x25, 0x07, 0x35, 0x00, 0x46, 0x3B, 0x01, 0x65, 0x14,  # 0..7, 0..315 degrees
            0x75, 0x04, 0x95, 0x01, 0x09, 0x39, 0x81, 0x42, 0x65, 0x00,  # hat with a null state
            0x25, 0x01, 0x45, 0x01, 0x75, 0x01, 0x95, 0x0C,
            0x05, 0x09, 0x19, 0x01, 0x29, 0x0C, 0x81, 0x02,  # buttons 1-12
            0x75, 0x08, 0x95, 0x02, 0x81, 0x03,  # padding
            0xC0,
        )
    )  # fmt: skip

    def due(self):
        """Repeats at rest too: Linux reads a silent pad's sticks as fully deflected until its first report."""
        return [self.report()]

    def report(self):
        # The wire counts up as smaller, the commands as positive.
        lx, ly, rx, ry = self.axes
        sticks = [128 + _scaled(v, 127) for v in (lx, -ly, rx, -ry)]
        hat = self.HAT.get((self.down("right") - self.down("left"), self.down("up") - self.down("down")), 8)
        buttons = self.pressed & 0xFFF
        return bytes(sticks) + bytes((hat | (buttons & 0xF) << 4, buttons >> 4, 0, 0))


class Xbox(Role):
    """Wired Xbox 360 pad, a vendor protocol Linux' xpad driver speaks. It has analogue triggers and rumble."""

    NAME = "xbox"
    VID = 0x045E
    PID = 0x028E
    BCD = 0x0114
    MANUFACTURER = "Microsoft"
    PRODUCT = "Controller"
    AXES = ("lx", "ly", "rx", "ry", "lt", "rt")
    ONE_SIDED = ("lt", "rt")
    BUTTONS = ("up", "down", "left", "right", "start", "back", "ls", "rs", "lb", "rb", "guide", "a", "b", "x", "y")

    def report(self):
        # Bit 11 is unused on the wire: a, b, x and y sit one higher.
        bits = (self.pressed & 0x7FF) | (self.pressed & ~0x7FF) << 1
        triggers = bytes((_scaled(self.axis("lt"), 255), _scaled(self.axis("rt"), 255)))
        sticks = b"".join(_le16(_scaled(v, 32767)) for v in self.axes[:4])
        return b"\x00\x14" + _le16(bits) + triggers + sticks + bytes(6)


class Midi(Role):
    """USB MIDI controller; ``due`` returns USB-MIDI events as ``(cin, status, data1, data2)``."""

    NAME = "midi"
    PRODUCT = "OpenFollow Test MIDI"

    def release(self):
        super().release()
        self._events = [(0x8, 0x80 | channel, number, 0) for channel, number in sorted(self._sounding)]
        self._sounding = set()

    def reopened(self):
        self._events = []
        self._sounding = set()

    def due(self):
        events, self._events = self._events, []
        return events

    def command(self, words):
        """note <channel 1-16> <number> <velocity> (0 is off) / cc <channel 1-16> <number> <value>"""
        if words[0] not in ("note", "cc"):
            return super().command(words)
        if len(words) != 4:
            raise ValueError(words[0] + " takes a channel, a number and a value")
        channel, number, value = (int(w) for w in words[1:])
        if not (1 <= channel <= 16 and 0 <= number <= 127 and 0 <= value <= 127):
            raise ValueError("value out of range")
        if len(self._events) >= 64:
            raise ValueError("too many events waiting")
        kind = 0xB if words[0] == "cc" else 0x9 if value else 0x8
        self._events.append((kind, kind << 4 | channel - 1, number, value))
        if kind == 0x9:
            self._sounding.add((channel - 1, number))
        elif kind == 0x8:
            self._sounding.discard((channel - 1, number))

    def demo(self):
        for value in range(0, 128, 8):
            yield 50, (("cc", "1", "1", str(value)),)
        yield 300, (("cc", "1", "1", "0"),)
        for number in (60, 62, 64):
            yield 300, (("note", "1", str(number), "100"),)
            yield 300, (("note", "1", str(number), "0"),)


class Keyboard(Role):
    """Plain USB keyboard, six keys at once besides the modifiers. Keys are named by their US position."""

    NAME = "keyboard"
    PRODUCT = "OpenFollow Test Keyboard"
    # In the order of the HID usages, from FIRST_KEY on.
    KEYS = tuple("abcdefghijklmnopqrstuvwxyz1234567890") + (
        "enter", "esc", "backspace", "tab", "space", "minus", "equal", "leftbrace", "rightbrace", "backslash", "hash",
        "semicolon", "apostrophe", "grave", "comma", "dot", "slash", "capslock",
        "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12", "print", "scrolllock", "pause",
        "insert", "home", "pageup", "delete", "end", "pagedown", "right", "left", "down", "up",
    )  # fmt: skip
    MODIFIERS = ("leftctrl", "leftshift", "leftalt", "leftmeta", "rightctrl", "rightshift", "rightalt", "rightmeta")
    BUTTONS = KEYS + MODIFIERS
    FIRST_KEY = 0x04
    ROLLOVER = 6

    REPORT_DESCRIPTOR = bytes(
        (
            0x05, 0x01, 0x09, 0x06, 0xA1, 0x01,  # Generic Desktop, Keyboard, Application
            0x05, 0x07, 0x19, 0xE0, 0x29, 0xE7, 0x15, 0x00, 0x25, 0x01,
            0x75, 0x01, 0x95, 0x08, 0x81, 0x02,  # modifiers
            0x75, 0x08, 0x95, 0x01, 0x81, 0x03,  # reserved
            0x05, 0x08, 0x19, 0x01, 0x29, 0x05, 0x75, 0x01, 0x95, 0x05, 0x91, 0x02,  # LEDs (output)
            0x75, 0x03, 0x95, 0x01, 0x91, 0x03,
            0x05, 0x07, 0x19, 0x00, 0x29, 0x65, 0x15, 0x00, 0x25, 0x65,
            0x75, 0x08, 0x95, 0x06, 0x81, 0x00,  # six held keys
            0xC0,
        )
    )  # fmt: skip

    def _held(self):
        return [self.FIRST_KEY + i for i, name in enumerate(self.KEYS) if self.pressed >> i & 1]

    def set_button(self, name, down):
        before = self.pressed
        super().set_button(name, down)
        if len(self._held()) > self.ROLLOVER:
            self.pressed = before
            raise ValueError("six keys at most")

    def report(self):
        held = bytes(self._held())
        return bytes((self.pressed >> len(self.KEYS), 0)) + held + bytes(self.ROLLOVER - len(held))

    def demo(self):
        """The keys that move a marker by default; the others open menus or switch things."""
        for name in ("w", "s", "a", "d", "q", "e"):
            yield 700, (("button", name, "1"),)
            yield 300, (("button", name, "0"),)


class Mouse(Role):
    """Plain USB mouse. The station accelerates its movement, so it does not land on a known pixel."""

    NAME = "mouse"
    PRODUCT = "OpenFollow Test Mouse"
    BUTTONS = ("left", "right", "middle")
    MAX_WAITING = 64

    HEAD = (
        0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x09, 0x01, 0xA1, 0x00,  # Generic Desktop, Mouse, Application, Physical
        0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00, 0x25, 0x01,
        0x75, 0x01, 0x95, 0x03, 0x81, 0x02, 0x75, 0x05, 0x95, 0x01, 0x81, 0x03,  # three buttons
        0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x75, 0x10, 0x95, 0x02,  # X, Y
    )  # fmt: skip
    TAIL = (0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, 0xC0, 0xC0)  # wheel
    REPORT_DESCRIPTOR = bytes(HEAD + (0x16, 0x01, 0x80, 0x26, 0xFF, 0x7F, 0x81, 0x06) + TAIL)  # -32767..32767, relative

    def reopened(self):
        self._events = []
        self._last = 0

    def _add(self, x=0, y=0, wheel=0):
        self._events.append(bytes((self.pressed,)) + _le16(x) + _le16(y) + bytes((wheel & 0xFF,)))
        self._last = self.pressed

    def _check_room(self, count):
        if len(self._events) + count > self.MAX_WAITING:
            raise ValueError("too many events waiting")

    def release(self):
        super().release()
        if self._last:
            self._add()

    def set_button(self, name, down):
        self._check_room(1)
        super().set_button(name, down)
        self._add()

    def due(self):
        if self.pressed != self._last:
            self._add()
        events, self._events = self._events, []
        return events

    def command(self, words):
        """move <right> <down>, in counts / wheel <steps>, up is positive"""
        values = words[1:]
        if words[0] == "move" and len(values) == 2:
            x, y = (int(v) for v in values)
            if not (-32767 <= x <= 32767 and -32767 <= y <= 32767):
                raise ValueError("value out of range")
            self._check_room(1)
            self._add(x, y)
        elif words[0] == "wheel" and len(values) == 1:
            steps = int(values[0])
            if not -20 <= steps <= 20:
                raise ValueError("value out of range")
            self._check_room(abs(steps))
            for _ in range(abs(steps)):
                self._add(wheel=1 if steps > 0 else -1)
        else:
            super().command(words)

    def demo(self):
        for x, y in ((20, 0), (0, 20), (-20, 0), (0, -20)):
            for _ in range(10):
                yield 50, (("move", str(x), str(y)),)


class Pointer(Mouse):
    """A mouse that names the place on the screen, like a touch panel: a click lands where it is meant to."""

    NAME = "pointer"
    PRODUCT = "OpenFollow Test Pointer"
    RANGE = 32767
    REPORT_DESCRIPTOR = bytes(Mouse.HEAD + (0x15, 0x00, 0x26, 0xFF, 0x7F, 0x81, 0x02) + Mouse.TAIL)  # absolute

    def __init__(self):
        self._at = (0, 0)
        super().__init__()

    def _add(self, x=0, y=0, wheel=0):
        super()._add(self._at[0], self._at[1], wheel)

    def command(self, words):
        """at <x> <y>, 0 to 32767 from the left and the top edge / wheel <steps>"""
        if words[0] == "move":
            raise ValueError("unknown command")
        if words[0] != "at":
            return super().command(words)
        if len(words) != 3:
            raise ValueError("at takes x and y")
        x, y = int(words[1]), int(words[2])
        if not (0 <= x <= self.RANGE and 0 <= y <= self.RANGE):
            raise ValueError("value out of range")
        self._check_room(1)
        self._at = (x, y)
        self._add()

    def demo(self):
        for i in range(21):
            place = str(8000 + 800 * i)
            yield 50, (("at", place, place),)


ROLES = (Mouse3D, Gamepad, Xbox, Midi, Keyboard, Mouse, Pointer)


def role_named(name):
    for role in ROLES:
        if name == role.NAME:
            return role
    raise ValueError("no such device")


def parse_plug(args):
    """``(role class or None, serial or None)`` for ``plug [<device> [<serial>]]``; None keeps the current one."""
    if len(args) > 2:
        raise ValueError("plug takes a device and a serial number")
    role = role_named(args[0]) if args else None
    serial = args[1] if len(args) == 2 else None
    if serial is not None and not (len(serial) <= 32 and all(c.isdigit() or c.isalpha() for c in serial)):
        raise ValueError("a serial number is up to 32 letters and digits")
    return role, serial
