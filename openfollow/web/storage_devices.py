# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The storage devices Status & Diagnostics lists: the system disk, an NVMe and every USB storage device.

Every filesystem stat and the USB listing run on a probe thread with a deadline, one probe per path
at a time shared by every request, so a stale mount reads as "could not be read" and costs one thread.
"""

from __future__ import annotations

import hashlib
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePath
from typing import Any

from openfollow.runtime.removable_media import Media, MediaError
from openfollow.web.diagnostics import _STAT_PROBE_TIMEOUT_S

NVME_MOUNTPOINT = "/mnt/nvme"
FULL_BELOW_BYTES = 2 * 10**9
LOW_BELOW_FRACTION = 0.10

SYSTEM, NVME, USB = "system", "nvme", "usb"

_MMC_TYPES = {"SD": "SD card", "MMC": "eMMC"}

# Apart from the bundle's probe pool, so a stale mount polled here never starves the bundle's probes.
_pool = threading.BoundedSemaphore(8)
_inflight: dict[str, _Probe] = {}
_inflight_lock = threading.Lock()
# lsblk's own cap, plus a writability check per mounted USB partition.
_SCAN_TIMEOUT_S = 6.0


@dataclass
class _Probe:
    deadline: float
    done: threading.Event
    result: Any = None


@dataclass(frozen=True)
class StorageDevice:
    """One row. ``free`` is ``None`` when it was not read; ``note`` then says why."""

    kind: str
    name: str
    total: int
    free: int | None
    note: str = ""
    mountpoint: str | None = None
    stores: tuple[str, ...] = ()

    @property
    def watched(self) -> bool:
        """Whether running low stops something: the system disk, or a device OpenFollow stores on."""
        return self.kind == SYSTEM or bool(self.stores)

    @property
    def level(self) -> str | None:
        if not self.watched or self.free is None:
            return None
        if self.free < FULL_BELOW_BYTES:
            return "error"
        if self.total and self.free < LOW_BELOW_FRACTION * self.total:
            return "caution"
        return None

    @property
    def chip(self) -> tuple[str, str] | None:
        return {"error": ("off", "Almost full"), "caution": ("warn", "Low space")}.get(self.level or "")

    @property
    def figures(self) -> str:
        if self.free is None:
            return f"{_gb(self.total)}, {self.note}" if self.total else self.note
        # Free space rounds down, so a figure never reads as clear of the mark it is under.
        percent = math.floor(100 * self.free / self.total) if self.total else 0
        return f"{_gb(self.free, down=True)} free of {_gb(self.total)} ({percent} %)"

    @property
    def subject(self) -> str:
        """The device as a sentence's subject."""
        if self.kind == SYSTEM:
            return "The " + self.name.replace("System", "system", 1)
        if self.kind == NVME:
            return "The NVMe"
        return "The " + self.name if self.name.startswith("USB storage device") else self.name


@dataclass(frozen=True)
class StorageReport:
    devices: tuple[StorageDevice, ...]
    usb_unlisted: bool = False

    @property
    def alerts(self) -> list[tuple[str, str]]:
        """An error box per device below the full mark: what was seen, and one next step."""
        return [
            (f"{d.subject} has {_gb(d.free or 0, down=True)} free.", _free_step(d.stores))
            for d in self.devices
            if d.level == "error"
        ]

    @property
    def spoken(self) -> list[str]:
        """The error boxes as the announcer reads them, without the figure that moves on every poll."""
        return [f"{d.subject} is almost full. {_free_step(d.stores)}" for d in self.devices if d.level == "error"]

    def spoken_key(self) -> str:
        return hashlib.sha256("\x00".join(self.spoken).encode("utf-8")).hexdigest()[:12]


def _gb(n: int, *, down: bool = False) -> str:
    return f"{(math.floor(n / 1e8) / 10 if down else n / 1e9):.1f} GB"


def _free_step(stores: tuple[str, ...]) -> str:
    if not stores:
        return "Delete files you no longer need from it."
    items = [f"{s} files" if s == "Media Gallery" else s for s in stores]
    return f"Delete {' or '.join(filter(None, [', '.join(items[:-1]), items[-1]]))} you no longer need."


def _usage(path: str) -> tuple[int, int] | None:
    import psutil  # noqa: PLC0415

    try:
        u = psutil.disk_usage(path)
    except OSError:
        return None
    return int(u.total), int(u.free)


def _probe_once[T](key: str, fn: Callable[[], T], timeout_s: float) -> T | None:
    """``fn()`` on a probe thread, or ``None`` when it raises or is not done *timeout_s* after it started.

    A caller that finds a probe for *key* running waits for that one, up to its deadline, rather
    than starting another: a hung path holds one thread, however many requests read it.
    """
    pool = _pool
    with _inflight_lock:
        probe = _inflight.get(key)
        owner = probe is None
        if probe is None:
            if not pool.acquire(blocking=False):
                return None
            probe = _inflight[key] = _Probe(time.monotonic() + timeout_s, threading.Event())

    def finish() -> None:
        with _inflight_lock:
            _inflight.pop(key, None)
        pool.release()
        probe.done.set()

    def run() -> None:
        try:
            probe.result = fn()
        except Exception:  # noqa: BLE001 - an unexpected raise reads as not read
            probe.result = None
        finally:
            finish()

    if owner:
        try:
            threading.Thread(target=run, daemon=True, name="storage-probe").start()
        except RuntimeError:
            finish()
            return None
    if not probe.done.wait(max(0.0, probe.deadline - time.monotonic())):
        return None
    return probe.result  # type: ignore[no-any-return]


def bounded_usage(path: str) -> tuple[int, int] | None:
    """Total and free bytes of the filesystem at *path*, or ``None`` when it errs or hangs."""
    return _probe_once(f"usage:{path}", partial(_usage, path), _STAT_PROBE_TIMEOUT_S)


def mount_listed(path: str) -> bool:
    """Whether the mount table has a filesystem at *path*; reads the table, never the mount."""
    import psutil  # noqa: PLC0415

    try:
        return any(p.mountpoint == path for p in psutil.disk_partitions(all=True))
    except OSError:
        return False


def system_disk_kind(sys_root: Path = Path("/sys"), root_dev: Callable[[], int] = lambda: os.stat("/").st_dev) -> str:
    """``SD card``, ``eMMC`` or ``NVMe`` for the disk ``/`` is on, from sysfs; "" where Linux can't say."""
    try:
        dev = root_dev()
        node = (sys_root / "dev" / "block" / f"{os.major(dev)}:{os.minor(dev)}").resolve(strict=True)
        disk = node.parent if (node / "partition").exists() else node
        if disk.name.startswith("nvme"):
            return "NVMe"
        if disk.name.startswith("mmcblk"):
            return _MMC_TYPES.get((disk / "device" / "type").read_text().strip(), "")
    except OSError:
        pass
    return ""


def openfollow_stores(detection_storage_path: str) -> list[tuple[str, str]]:
    """Where recordings, the Media Gallery and the detection models are kept; resolving them stats ``/mnt/nvme``."""
    from openfollow.recording.store import resolve_recordings_path  # noqa: PLC0415
    from openfollow.video.detection import resolve_detection_storage_path  # noqa: PLC0415
    from openfollow.video.media_store import resolve_media_storage_path  # noqa: PLC0415

    def resolve() -> list[tuple[str, str]]:
        return [
            ("recordings", str(resolve_recordings_path())),
            ("Media Gallery", str(resolve_media_storage_path())),
            ("detection models", resolve_detection_storage_path(detection_storage_path)),
        ]

    return _probe_once(f"stores:{detection_storage_path}", resolve, _STAT_PROBE_TIMEOUT_S) or []


def _holder(path: str, devices: Sequence[StorageDevice]) -> int | None:
    """Index of the device mounted deepest above *path*."""
    target = PurePath(os.path.abspath(path))
    above = [
        (len(PurePath(d.mountpoint).parts), i)
        for i, d in enumerate(devices)
        if d.mountpoint is not None and target.is_relative_to(d.mountpoint)
    ]
    return max(above)[1] if above else None


def _scan_usb(scan: Callable[[], list[Media]] | None) -> tuple[list[Media], bool]:
    """The USB storage devices, and whether they could not be listed."""
    if scan is None:
        return [], False

    def listed() -> list[Media] | MediaError:
        try:
            return scan()
        except MediaError as exc:
            return exc

    result = _probe_once("usb", listed, _SCAN_TIMEOUT_S)
    if result is None or isinstance(result, MediaError):
        return [], True
    return result, False


def read_storage(
    stores: Sequence[tuple[str, str]],
    scan: Callable[[], list[Media]] | None,
    *,
    usage: Callable[[str], tuple[int, int] | None] | None = None,
    is_mount: Callable[[str], bool] | None = None,
    system_kind: Callable[[], str] | None = None,
) -> StorageReport:
    """Every storage device; *stores* names what OpenFollow keeps where, as ``(what, path)``."""
    usage = usage or bounded_usage
    is_mount = is_mount or mount_listed
    system_kind = system_kind or system_disk_kind

    def mounted(kind: str, name: str, mountpoint: str) -> StorageDevice:
        read = usage(mountpoint)
        if read is None:
            return StorageDevice(kind, name, 0, None, "could not be read", mountpoint)
        return StorageDevice(kind, name, read[0], read[1], mountpoint=mountpoint)

    kind = system_kind()
    devices = [mounted(SYSTEM, f"System disk ({kind})" if kind else "System disk", "/")]
    if is_mount(NVME_MOUNTPOINT):
        devices.append(mounted(NVME, "NVMe", NVME_MOUNTPOINT))
    media, usb_unlisted = _scan_usb(scan)
    for m in media:
        if m.mountpoint is None:
            devices.append(StorageDevice(USB, m.name, m.size, None, "not mounted"))
            continue
        device = mounted(USB, m.name, m.mountpoint)
        # An unreadable mount still has the size the listing gave it.
        if device.free is None:
            device = StorageDevice(USB, m.name, m.size, None, device.note, m.mountpoint)
        devices.append(device)
    held: dict[int, list[str]] = {}
    for what, path in stores:
        i = _holder(path, devices)
        if i is not None and what not in held.setdefault(i, []):
            held[i].append(what)
    return StorageReport(
        tuple(
            StorageDevice(d.kind, d.name, d.total, d.free, d.note, d.mountpoint, tuple(held.get(i, ())))
            for i, d in enumerate(devices)
        ),
        usb_unlisted,
    )
