# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station's side of a run. ``station.py`` sends this file over ssh, so nothing is installed there.

One JSON request per line on stdin, ``{"id": <number>, "op": <name>, ...}``, and one answer per line on stdout, the
``id`` with ``ok`` or ``error``. The web interface is called over the loopback and its PIN read from the station's own
settings, so the PIN never leaves the station.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import fcntl
import hashlib
import hmac
import http.cookiejar
import importlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import tomli_w

BACKUP = "station-check-backup"
RECORDINGS = "recordings"  # in it
# Looks at the camera without OpenFollow and says how bright its picture is, 0 to 255.
LIGHT = """
import json, sys, gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)
line = Gst.parse_launch(
    "rtspsrc name=camera ! application/x-rtp,media=video ! decodebin ! videoconvert ! videoscale"
    " ! video/x-raw,format=GRAY8,width=64,height=36 ! identity eos-after=30"
    " ! fakesink name=end signal-handoffs=true sync=false"
)
for name, value in json.load(sys.stdin).items():
    line.get_by_name("camera").set_property(name, value)
seen = [b""]
def picture(_sink, buffer, _pad):
    seen[0] = buffer.extract_dup(0, buffer.get_size())
line.get_by_name("end").connect("handoff", picture)
line.set_state(Gst.State.PLAYING)
line.get_bus().timed_pop_filtered(20 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
line.set_state(Gst.State.NULL)
print(sum(seen[0]) / len(seen[0]) if seen[0] else "")
"""
CGROUPS = Path("/sys/fs/cgroup")
PROC = Path("/proc")
MACHINE_ID = Path("/etc/machine-id")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
UPDATE_UNIT = "openfollow-self-update"
NVME_RECORDINGS = Path("/mnt/nvme/openfollow/recordings")
# Decodes a whole video and says how many pictures it holds and when the last one is.
PLAY = """
import sys, gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)
line = Gst.parse_launch("filesrc name=file ! decodebin ! fakesink name=end signal-handoffs=true sync=false")
line.get_by_name("file").set_property("location", sys.argv[1])
seen = [0, 0]
def picture(_sink, buffer, _pad):
    seen[0] += 1
    seen[1] = max(seen[1], buffer.pts)
line.get_by_name("end").connect("handoff", picture)
line.set_state(Gst.State.PLAYING)
line.get_bus().timed_pop_filtered(Gst.CLOCK_TIME_NONE, Gst.MessageType.EOS | Gst.MessageType.ERROR)
line.set_state(Gst.State.NULL)
print(seen[0], seen[1] / Gst.SECOND)
"""
MANIFEST = "manifest.json"
HTTP_TIMEOUT_S = 5
SYSFS = Path("/sys")
SLOW_ANSWER_S = 0.05  # a few milliseconds are usual


def merged(own: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    """``own`` with the entries of ``profile`` laid over it, table by table."""
    result = dict(own)
    for key, value in profile.items():
        current = result.get(key)
        result[key] = (
            merged(current, value) if isinstance(value, dict) and value and isinstance(current, dict) else value
        )
    return result


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> None:
    """Replace ``path`` so that a power cut leaves the old or the new file, never half of one."""
    part = path.with_name(path.name + ".part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    os.replace(part, path)


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# The axes of a 3D Mouse as OpenFollow names them, as the Pico does, and whether both count the same way.
MOUSE3D_AXES = {
    "pan_x": ("x", 1), "pan_y": ("y", -1), "lift": ("z", -1),
    "pitch": ("pitch", -1), "yaw": ("yaw", 1), "roll": ("roll", -1),
}  # fmt: skip


# Axes of a 3D Mouse that OpenFollow shapes together when one moves a marker along X and the other along Y.
MOUSE3D_PAIRS = ({"pan_x", "pan_y"}, {"pitch", "roll"})


def _openfollow(module: str) -> Any:
    """A module of the OpenFollow this station runs: it knows its own defaults, names and curves best."""
    os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
    with contextlib.redirect_stdout(sys.stderr):  # the output carries the answers
        return importlib.import_module(f"openfollow.{module}")


def _section(name: str, table: dict[str, Any]) -> Any:
    """A section of the settings as OpenFollow reads it."""
    section = getattr(_openfollow("configuration"), name)
    known = {field.name for field in dataclasses.fields(section)}
    return section(**{key: value for key, value in table.items() if key in known})


class Agent:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.config = data_dir / "config.toml"
        self.files = (self.config, data_dir / "config.toml.bak")
        self.backup = data_dir / BACKUP
        self._web: urllib.request.OpenerDirector | None = None
        self._saves = 0
        self._saving: threading.Thread | None = None
        self._playing: tuple[threading.Thread, threading.Event] | None = None
        self._tracking: tuple[threading.Thread, threading.Event, list[Any]] | None = None

    # -- the web interface ---------------------------------------------------

    def _base(self) -> tuple[str, str]:
        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        return f"http://127.0.0.1:{settings.get('web_port', 80)}", settings.get("web_pin", "")

    def _log_in(self) -> urllib.request.OpenerDirector:
        base, pin = self._base()
        web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        if pin:
            form = urllib.parse.urlencode({"pin": pin}).encode()
            web.open(urllib.request.Request(f"{base}/login", form, {"Origin": base}), timeout=HTTP_TIMEOUT_S).read()
        self._web = web
        return web

    def _answer(self, request: urllib.request.Request) -> bytes:
        try:
            answer = (self._web or self._log_in()).open(request, timeout=HTTP_TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            answer = self._log_in().open(request, timeout=HTTP_TIMEOUT_S)
        data: bytes = answer.read()
        return data

    def op_http(self, path: str, body: Any = None, form: dict[str, str] | None = None) -> Any:
        """GET ``path``, or POST to it ``body`` as JSON or ``form`` as a form; a page comes back as its text."""
        base, _ = self._base()
        request = urllib.request.Request(base + path)
        if form is not None:
            request = urllib.request.Request(base + path, urllib.parse.urlencode(form).encode(), {"Origin": base})
        elif body is not None:
            headers = {"Origin": base, "Content-Type": "application/json"}
            request = urllib.request.Request(base + path, json.dumps(body).encode(), headers)
        text = self._answer(request).decode()
        return text if text.lstrip().startswith("<") else json.loads(text)

    def op_snapshot_size(self) -> list[int]:
        """Width and height of the full snapshot, which the Setup Wizard and the mask editor show."""
        base, _ = self._base()
        data = self._answer(urllib.request.Request(f"{base}/api/video/snapshot/full"))
        at = 2
        while data[at] == 0xFF:
            kind, length = data[at + 1], int.from_bytes(data[at + 2 : at + 4], "big")
            if 0xC0 <= kind <= 0xC3:  # the header of the picture itself
                return [int.from_bytes(data[at + 7 : at + 9], "big"), int.from_bytes(data[at + 5 : at + 7], "big")]
            at += 2 + length
        raise ValueError("the snapshot is no JPEG picture")

    def op_osc(self, messages: list[list[Any]]) -> None:
        """Send OSC messages, each an address and its floats, to OpenFollow."""

        def padded(text: str) -> bytes:
            data = text.encode()
            return data + bytes(4 - len(data) % 4)

        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for address, *values in messages:
                data = padded(address) + padded("," + "f" * len(values)) + struct.pack(f">{len(values)}f", *values)
                sender.sendto(data, ("127.0.0.1", settings["osc"].get("port", 8765)))

    def op_udp_drops(self, port: int) -> int:
        """How many packets to ``port`` the system dropped as the program behind it was too slow."""
        sockets = [line.split() for line in Path("/proc/net/udp").read_text(encoding="ascii").splitlines()[1:]]
        return sum(int(fields[-1]) for fields in sockets if int(fields[1].rpartition(":")[2], 16) == port)

    def op_play(self, rows: str) -> None:
        """Move markers 1 and 2 as the ``rows`` say, over and over: a time in seconds and two places each."""
        self.op_play_stop()
        stop = threading.Event()
        moves = list(struct.iter_unpack("<7f", zlib.decompress(base64.b64decode(rows))))

        def play() -> None:
            while True:
                begun = time.monotonic()
                for at, *places in moves:
                    if stop.wait(max(0.0, begun + at - time.monotonic())):
                        return
                    self.op_osc([["/marker/1", *places[:3]], ["/marker/2", *places[3:]]])

        thread = threading.Thread(target=play, daemon=True)
        self._playing = thread, stop
        thread.start()

    def op_play_stop(self) -> bool:
        """End the movement; ``False`` when it had ended by itself."""
        if self._playing is None:
            return False
        (thread, stop), self._playing = self._playing, None
        played = thread.is_alive()
        stop.set()
        thread.join()
        return played

    # -- where the markers are ------------------------------------------------

    def op_track(self, markers: list[int], every: float = 0.02) -> None:
        """Record the markers' positions until ``track_stop``, in seconds from now."""
        if self._tracking is not None:
            self.op_track_stop()
        samples: list[Any] = []
        stop = threading.Event()
        begun = time.monotonic()

        def record() -> None:
            while not stop.is_set():
                for marker in markers:
                    try:
                        asked = time.monotonic()
                        place = self.op_http(f"/api/paths/marker/{marker}")
                        took = time.monotonic() - asked
                        if took <= SLOW_ANSWER_S:  # one that took longer does not say when the marker was there
                            samples.append([marker, asked + took / 2 - begun, place["x"], place["y"], place["z"]])
                    except (OSError, ValueError, KeyError, TypeError):
                        pass  # a gap in the samples, which the check sees
                stop.wait(every)

        thread = threading.Thread(target=record, daemon=True)
        self._tracking = thread, stop, samples
        thread.start()

    def op_track_stop(self) -> list[Any]:
        if self._tracking is None:
            raise RuntimeError("nothing is recorded")
        thread, stop, samples = self._tracking
        self._tracking = None
        stop.set()
        thread.join()
        return samples

    # -- the station ----------------------------------------------------------

    def op_about(self) -> dict[str, str]:
        def ask(*command: str) -> str:
            try:
                return subprocess.run(command, capture_output=True, text=True, timeout=10).stdout.strip()
            except OSError:
                return ""

        overlay = [
            path.read_text(encoding="utf-8").strip() for path in Path(sys.prefix).rglob("openfollow/.overlay-ref")
        ]
        return {
            "openfollow": ask("dpkg-query", "-W", "-f", "${Version}", "openfollow"),
            "overlay": " ".join(overlay),
            "kernel": ask("uname", "-r"),
        }

    def op_network(self) -> dict[str, str]:
        """The addresses of this connection's two ends, and the group and the interface the station sends PSN to."""
        test_pi, _, station, _ = os.environ["SSH_CONNECTION"].split()
        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        elsewhere = settings.get("psn_source_iface", "")
        if elsewhere:
            shown = subprocess.run(
                ["ip", "-o", "addr", "show", "dev", elsewhere], capture_output=True, text=True, timeout=10
            )
            if f" {station}/" in shown.stdout:
                elsewhere = ""
        group = settings.get("psn_mcast_ip", "236.10.10.10")
        return {"test_pi": test_pi, "station": station, "psn_group": group, "elsewhere": elsewhere}

    def op_screenshot(self) -> str:
        """The Operator Screen as OpenFollow hands it to the display: a PPM picture, compressed, as text."""
        runtime = Path(f"/run/user/{os.getuid()}")
        display = next(iter(sorted(runtime.glob("wayland-*[0-9]"))), None)
        if display is None:
            raise RuntimeError("no Operator Screen is running")
        environment = {**os.environ, "XDG_RUNTIME_DIR": str(runtime), "WAYLAND_DISPLAY": display.name}
        done = subprocess.run(["grim", "-t", "ppm", "-"], env=environment, capture_output=True, timeout=20, check=True)
        return base64.b64encode(zlib.compress(done.stdout, 1)).decode()

    def op_camera_light(self) -> float | None:
        """How bright the picture of the station's camera is, 0 to 255; ``None`` when that cannot be told."""
        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        if settings.get("video_source_type") != "rtsp":
            return None
        names = {"location": "rtsp_url", "user-id": "rtsp_user", "user-pw": "rtsp_password"}
        camera = {name: settings[key] for name, key in names.items() if settings.get(key)}
        environment = {**os.environ, "GST_PLUGIN_FEATURE_RANK": "v4l2slh265dec:NONE"}  # it can take the station down
        done = subprocess.run(
            [sys.executable, "-c", LIGHT],
            input=json.dumps(camera),  # not an argument, which everybody on the station could read
            capture_output=True, text=True, timeout=40, env=environment,
        )  # fmt: skip
        return float(done.stdout) if done.returncode == 0 and done.stdout.strip() else None

    def op_failed_services(self) -> list[str]:
        listed = subprocess.run(
            ["systemctl", "--failed", "--no-legend", "--plain"], capture_output=True, text=True, timeout=10, check=True
        )
        return [line.split()[0] for line in listed.stdout.splitlines() if line.strip()]

    def op_log(self, since: float) -> str:
        """What OpenFollow logged from the time ``since`` on, in the station's clock."""
        command = ["journalctl", "-u", "openfollow", "--since", f"@{int(since)}", "--no-pager", "-o", "short-iso"]
        return subprocess.run(command, capture_output=True, text=True, timeout=30).stdout

    def op_log_errors(self, since: float) -> list[str]:
        """The lines of ``op_log`` that report an error."""
        marks = ("[ERROR]", "[CRITICAL]", "Traceback")
        return [line for line in self.op_log(since).splitlines() if any(mark in line for mark in marks)]

    def op_memory(self) -> float:
        """What OpenFollow holds in memory, in MB."""
        shown = subprocess.run(
            ["systemctl", "show", "openfollow", "-p", "ControlGroup", "--value"],
            capture_output=True, text=True, timeout=10, check=True,
        )  # fmt: skip
        processes = (CGROUPS / shown.stdout.strip().lstrip("/") / "cgroup.procs").read_text(encoding="utf-8").split()
        held = 0
        for process in processes:
            with contextlib.suppress(OSError):
                status = (PROC / process / "status").read_text(encoding="utf-8")
                held += sum(int(line.split()[1]) for line in status.splitlines() if line.startswith("RssAnon:"))
        return held / 1024

    def op_video_source(self) -> list[str]:
        """The kind of video source in the settings, and what it takes from the Media Gallery."""
        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        return [str(settings.get(name, "")) for name in ("video_source_type", "testpattern_selected_media")]

    def op_time(self) -> float:
        return time.time()

    def op_boot_id(self) -> str:
        """Another one after every start of the station's computer."""
        return BOOT_ID.read_text(encoding="utf-8").strip()

    def op_in_use(self, own_recording: str = "") -> str:
        """What losing the power would cut off besides this run and its recording; empty with nothing.

        Unlike ``op_occupied`` it fails when OpenFollow does not say whether it records.
        """
        if self._gate():
            return "a gate"
        if self._updating():
            return "an update"
        listed = subprocess.run(
            ["loginctl", "list-sessions", "--no-legend"], capture_output=True, text=True, timeout=10, check=True
        )
        for session in (line.split()[0] for line in listed.stdout.splitlines() if line.strip()):
            asked = subprocess.run(
                ["loginctl", "show-session", session, "-p", "Remote", "-p", "State"],
                capture_output=True, text=True, timeout=10,
            )  # fmt: skip
            about = asked.stdout.split()
            if session != os.environ.get("XDG_SESSION_ID") and "Remote=yes" in about and "State=closing" not in about:
                return "someone logged in"
        # Last, since OpenFollow does not answer during an update or a repair.
        recording = self.op_http("/api/recording")
        return "a recording" if recording["state"] != "idle" and recording["name"] != own_recording else ""

    def _updating(self) -> bool:
        return subprocess.run(["systemctl", "is-active", "--quiet", UPDATE_UNIT], timeout=10).returncode == 0

    def op_restartable(self) -> str:
        """What a restart of OpenFollow would disturb; empty with nothing."""
        return "an update" if self._updating() else self.op_occupied()

    def _gate(self) -> bool:
        try:
            group = int((Path.home() / "openfollow/.git/ci-remote.pid").read_text(encoding="utf-8"))
            if group > 1:
                os.killpg(group, 0)
                return True
        except (OSError, ValueError):
            pass
        return False

    def op_occupied(self) -> str:
        """What a run would disturb: a recording, or a gate that set no busy entry; empty with neither."""
        if self._gate():
            return "a gate"
        try:
            recording = self.op_http("/api/recording")
            ours = recording["state"] == "idle" or recording["name"] in self.op_own_recordings()
        except (OSError, ValueError, KeyError, TypeError):
            return ""  # OpenFollow is not running or has no recorder
        return "" if ours else "a recording"

    def op_own_recording(self, name: str) -> None:
        """Remember a recording of the checks beside the saved settings, for the case that the run dies."""
        if self.op_pending():
            with (self.backup / RECORDINGS).open("a", encoding="utf-8") as file:
                file.write(name + "\n")
                file.flush()
                os.fsync(file.fileno())

    def op_own_recordings(self) -> list[str]:
        try:
            return (self.backup / RECORDINGS).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []

    # -- the settings ----------------------------------------------------------

    def op_feel(self, device: str) -> dict[str, Any]:
        """How a simulated device moves a marker with the settings the station has, and the first marker with its speed.

        ``steer`` names for X, Y and Z the axis of the Pico, its sign, its deadzone and its sensitivity; they are right,
        forwards and up as the operator steers, whichever way the stage lies from there. ``curve`` is the share of
        ``speed`` that 0 to 100 percent of the travel past the deadzone give. With ``together`` it applies to the length
        of a push along X and Y, otherwise to each of them. ``plane`` is the height of the stage.
        """
        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        marker = (settings.get("controlled_marker_ids") or [1])[0]
        speed = settings.get("marker_move_speeds", {}).get(str(marker), settings.get("marker", {}).get("move_speed", 2))
        plane = float(settings.get("grid", {}).get("z_offset", 0.0))
        steer: dict[str, tuple[str, int, float, float]] = {}
        feel = {"marker": marker, "speed": float(speed), "steer": steer, "plane": plane}
        if device == "mouse3d":
            own, used = _section("Mouse3DConfig", settings.get("mouse3d", {})), {}
            for name, (axis, sign) in MOUSE3D_AXES.items():
                target = getattr(own, f"map_{name}")
                if target in ("x", "y", "z") and target not in steer:
                    sign = -sign if getattr(own, f"invert_{name}") else sign
                    steer[target] = axis, sign, getattr(own, f"deadzone_{name}"), getattr(own, f"sens_{name}")
                    used[target] = name
            paired = {used.get("x"), used.get("y")} in MOUSE3D_PAIRS
        elif device in ("gamepad", "xbox"):
            own, paired = _section("ControllerConfig", settings.get("controller", {})), True
            stick = "r" if own.move_xy_stick == "right" else "l"
            steer["x"] = f"{stick}x", 1, own.deadzone, 1.0
            steer["y"] = f"{stick}y", -1 if own.invert_y else 1, own.deadzone, 1.0
        else:
            return feel
        shaping = _openfollow("input.shaping")
        curve = [shaping.shape_axis(share / 100, 0.0, own.curve) for share in range(101)]
        return feel | {"curve": curve, "together": paired and hasattr(shaping, "shape_pair")}

    def _service(self, action: str) -> None:
        done = subprocess.run(
            ["sudo", "-n", "systemctl", action, "openfollow"], capture_output=True, text=True, timeout=90
        )
        if done.returncode:
            raise RuntimeError(f"systemctl {action} openfollow failed: {done.stderr.strip()}")

    def op_restart(self) -> None:
        self._service("restart")

    @contextlib.contextmanager
    def _alone(self) -> Iterator[None]:
        """Wait for an agent whose connection ended while it was still changing the settings."""
        with (self.data_dir / ".station-check.lock").open("a") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield

    def op_pending(self) -> bool:
        """Whether the settings of an earlier run still wait to be restored."""
        return self.backup.is_dir()

    def op_sockets(self) -> dict[str, str]:
        """Per serial number of a USB device, the socket it sits in as OpenFollow names it (``slot_pins``)."""
        sockets = {}
        for file in SYSFS.glob("bus/usb/devices/*/serial"):
            device = file.parent.resolve()
            hub = next((parent for parent in device.parents if re.fullmatch(r"usb\d+", parent.name)), None)
            if hub is not None:
                host = hub.parent.relative_to((SYSFS / "devices").resolve()).as_posix()
                sockets[file.read_text().strip()] = f"usb:{host}:{(device / 'devpath').read_text().strip()}"
        return sockets

    def _catalog(self) -> Path:
        own = tomllib.loads(self.config.read_text(encoding="utf-8"))
        return self.data_dir / (own.get("markers_catalog_path") or "markers.toml")

    def op_digests(self) -> dict[str, str]:
        """A sum of each setting and of the marker catalog, which tells changes without saying what is set."""
        secret = MACHINE_ID.read_bytes()  # without it a short PIN could be found by trying

        def sums(table: dict[str, Any], prefix: str) -> Iterator[tuple[str, str]]:
            for key, value in table.items():
                if isinstance(value, dict):
                    yield from sums(value, f"{prefix}{key}.")
                else:
                    yield prefix + key, hmac.new(secret, repr(value).encode(), "sha256").hexdigest()

        settings = tomllib.loads(self.config.read_text(encoding="utf-8"))
        return {**dict(sums(settings, "")), "marker catalog": _digest(self._catalog().read_bytes())}

    def op_keep_saving(self, path: str, bodies: list[Any]) -> None:
        """Post the ``bodies`` to ``path`` in turn, one after the other, until the power goes."""

        def save() -> None:
            with contextlib.suppress(OSError):  # op_saves tells
                while True:
                    for body in bodies:
                        self.op_http(path, body)
                        self._saves += 1

        self._saving = threading.Thread(target=save, daemon=True)
        self._saving.start()

    def op_saves(self) -> int:
        if self._saving is None or not self._saving.is_alive():
            raise RuntimeError(f"OpenFollow refused to save after {self._saves} times")
        return self._saves

    # -- recordings ------------------------------------------------------------

    def op_recording(self, name: str) -> dict[str, Any]:
        """What the recording ``name`` says of itself, and what plays of its videos: pictures and seconds."""
        roots = (NVME_RECORDINGS, self.data_dir / "recordings")
        folder = next(root / name for root in roots if (root / name / "recording.json").is_file())
        environment = {**os.environ, "GST_PLUGIN_FEATURE_RANK": "v4l2slh265dec:NONE"}  # it can take the station down
        videos = []
        for video in sorted(folder.glob("*.mkv")):
            command = [sys.executable, "-c", PLAY, str(video)]
            played = subprocess.run(command, capture_output=True, text=True, timeout=100, env=environment, check=True)
            pictures, seconds = played.stdout.split()
            videos.append([int(pictures), float(seconds)])
        return {"about": json.loads((folder / "recording.json").read_text(encoding="utf-8")), "videos": videos}

    def op_missing_markers(self, markers: list[int]) -> list[int]:
        """Which ids the marker catalog lacks. OpenFollow would add them, and the catalog reaches every station."""
        path = self._catalog()
        entries = tomllib.loads(path.read_text(encoding="utf-8")).get("marker", []) if path.exists() else []
        return sorted(set(markers) - {entry["id"] for entry in entries if not entry.get("tombstone")})

    def op_load(self, profile: dict[str, Any]) -> None:
        """Start OpenFollow with ``profile`` laid over the station's settings, saved here first if they are not yet."""
        with self._alone():
            try:
                self._service("stop")
                if not self.op_pending():
                    self._save()
                own = tomllib.loads((self.backup / self.config.name).read_text(encoding="utf-8"))
                _write(self.config, tomli_w.dumps(merged(own, profile)).encode())
            finally:
                self._service("start")

    def _save(self) -> None:
        part = self.backup.with_name(BACKUP + ".part")
        shutil.rmtree(part, ignore_errors=True)
        part.mkdir(mode=0o700)
        digests = {}
        for path in self.files:
            if path.exists():
                data = path.read_bytes()
                _write(part / path.name, data)
                digests[path.name] = _digest(data)
        _write(part / MANIFEST, json.dumps(digests).encode())
        _sync_dir(part)
        os.rename(part, self.backup)
        _sync_dir(self.data_dir)

    def op_restore(self, earlier: bool = False) -> bool:
        """Put the saved settings back and compare them; ``False`` when none are saved. ``earlier``: by another run."""
        with self._alone():
            if self.op_pending():
                self._restore(earlier)
                return True
            self._service("start")  # an attempt before this one may have failed at just that
            return False

    def _restore(self, earlier: bool) -> None:
        digests = json.loads((self.backup / MANIFEST).read_text(encoding="utf-8"))
        saved = {name: (self.backup / name).read_bytes() for name in digests}
        damaged = [name for name, data in saved.items() if _digest(data) != digests[name]]
        if damaged:
            raise RuntimeError(f"the saved {', '.join(damaged)} is damaged, nothing was restored; see {self.backup}")
        try:
            self._service("stop")
            # An earlier run may have ended long ago: what was set since stays beside the settings, under its own name.
            since = time.strftime("-%Y%m%d-%H%M%S") if earlier else ""
            _write(self.data_dir / f"config.toml.station-check-replaced{since}", self.config.read_bytes())
            for path in self.files:
                if path.name in saved:
                    _write(path, saved[path.name])
                else:
                    path.unlink(missing_ok=True)
            _sync_dir(self.data_dir)
            if any(_digest(path.read_bytes()) != digests[path.name] for path in self.files if path.name in saved):
                raise RuntimeError(f"the restored settings differ from the saved ones in {self.backup}")
            done = self.backup.with_name(BACKUP + ".part")
            shutil.rmtree(done, ignore_errors=True)
            os.rename(self.backup, done)
            shutil.rmtree(done)
        finally:
            self._service("start")


def serve(agent: Agent) -> None:
    for line in sys.stdin:
        request = json.loads(line)
        answer = {"id": request.pop("id")}
        try:
            answer["ok"] = getattr(agent, f"op_{request.pop('op')}")(**request)
        except Exception as exc:
            answer["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    serve(Agent(Path(sys.argv[1])))
