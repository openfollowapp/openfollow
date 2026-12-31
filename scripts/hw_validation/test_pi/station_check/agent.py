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
import fcntl
import hashlib
import http.cookiejar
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


class Agent:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.config = data_dir / "config.toml"
        self.files = (self.config, data_dir / "config.toml.bak")
        self.backup = data_dir / BACKUP
        self._web: urllib.request.OpenerDirector | None = None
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

    def op_http(self, path: str, body: Any = None, form: dict[str, str] | None = None) -> Any:
        """GET ``path``, or POST to it ``body`` as JSON or ``form`` as a form; a page comes back as its text."""
        base, _ = self._base()
        request = urllib.request.Request(base + path)
        if form is not None:
            request = urllib.request.Request(base + path, urllib.parse.urlencode(form).encode(), {"Origin": base})
        elif body is not None:
            headers = {"Origin": base, "Content-Type": "application/json"}
            request = urllib.request.Request(base + path, json.dumps(body).encode(), headers)
        try:
            answer = (self._web or self._log_in()).open(request, timeout=HTTP_TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            answer = self._log_in().open(request, timeout=HTTP_TIMEOUT_S)
        text = answer.read().decode()
        return text if text.lstrip().startswith("<") else json.loads(text)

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

    def op_time(self) -> float:
        return time.time()

    def op_occupied(self) -> str:
        """What a run would disturb: a recording, or a gate that set no busy entry; empty with neither."""
        try:
            group = int((Path.home() / "openfollow/.git/ci-remote.pid").read_text(encoding="utf-8"))
            if group > 1:
                os.killpg(group, 0)
                return "a gate"
        except (OSError, ValueError):
            pass
        try:
            state = self.op_http("/api/recording")["state"]
        except (OSError, ValueError, KeyError, TypeError):
            return ""  # OpenFollow is not running or has no recorder
        return "" if state == "idle" else "a recording"

    # -- the settings ----------------------------------------------------------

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

    def op_missing_markers(self, markers: list[int]) -> list[int]:
        """Which ids the marker catalog lacks. OpenFollow would add them, and the catalog reaches every station."""
        own = tomllib.loads(self.config.read_text(encoding="utf-8"))
        path = self.data_dir / (own.get("markers_catalog_path") or "markers.toml")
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
