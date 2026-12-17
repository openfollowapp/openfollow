# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The storage devices Status & Diagnostics lists: the system disk, an NVMe and every USB storage device.

Every stat runs under the diagnostics bundle's bounded probe, so a stale USB mount reads as
"could not be read" instead of holding the request.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePath

from openfollow.runtime.removable_media import Media, MediaError
from openfollow.web.diagnostics import _STAT_PROBE_TIMEOUT_S, _bounded_probe

NVME_MOUNTPOINT = "/mnt/nvme"
# A recording stops below this.
FULL_BELOW_BYTES = 2 * 10**9
LOW_BELOW_FRACTION = 0.10

SYSTEM, NVME, USB = "system", "nvme", "usb"

_MMC_TYPES = {"SD": "SD card", "MMC": "eMMC"}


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
        percent = 100 * self.free / self.total if self.total else 0
        return f"{_gb(self.free)} free of {_gb(self.total)} ({percent:.0f} %)"

    @property
    def subject(self) -> str:
        """The device as a sentence's subject."""
        if self.kind == SYSTEM:
            return "The " + self.name.replace("System", "system", 1)
        return "The NVMe" if self.kind == NVME else self.name


@dataclass(frozen=True)
class StorageReport:
    devices: tuple[StorageDevice, ...]
    usb_error: str = ""

    @property
    def alerts(self) -> list[tuple[str, str]]:
        """An error box per device below the full mark: what was seen, and one next step."""
        return [
            (f"{d.subject} has {_gb(d.free or 0)} free.", _free_step(d.stores))
            for d in self.devices
            if d.level == "error"
        ]


def _gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB"


def _free_step(stores: tuple[str, ...]) -> str:
    if not stores:
        return "Delete files you no longer need from it."
    items = [f"{s} files" if s == "Media Gallery" else s for s in stores]
    return f"Delete {' or '.join(items)} you no longer need."


def _usage(path: str) -> tuple[int, int] | None:
    import psutil  # noqa: PLC0415

    try:
        u = psutil.disk_usage(path)
    except OSError:
        return None
    return int(u.total), int(u.free)


def bounded_usage(path: str) -> tuple[int, int] | None:
    """Total and free bytes of the filesystem at *path*, or ``None`` when it errs or hangs."""
    return _bounded_probe(partial(_usage, path), _STAT_PROBE_TIMEOUT_S, None)


def bounded_ismount(path: str) -> bool:
    return _bounded_probe(partial(os.path.ismount, path), _STAT_PROBE_TIMEOUT_S, False)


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
    """Where the Media Gallery and the detection models are kept; resolving them stats ``/mnt/nvme``."""
    from openfollow.video.detection import resolve_detection_storage_path  # noqa: PLC0415
    from openfollow.video.media_store import resolve_media_storage_path  # noqa: PLC0415

    def resolve() -> list[tuple[str, str]]:
        return [
            ("Media Gallery", str(resolve_media_storage_path())),
            ("detection models", resolve_detection_storage_path(detection_storage_path)),
        ]

    return _bounded_probe(resolve, _STAT_PROBE_TIMEOUT_S, [])


def _holder(path: str, devices: Sequence[StorageDevice]) -> int | None:
    """Index of the device mounted deepest above *path*."""
    target = PurePath(os.path.abspath(path))
    above = [
        (len(PurePath(d.mountpoint).parts), i)
        for i, d in enumerate(devices)
        if d.mountpoint is not None and target.is_relative_to(d.mountpoint)
    ]
    return max(above)[1] if above else None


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
    is_mount = is_mount or bounded_ismount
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
    usb_error = ""
    try:
        media = scan() if scan is not None else []
    except MediaError as exc:
        media, usb_error = [], str(exc)
    for m in media:
        if m.mountpoint is None:
            devices.append(StorageDevice(USB, m.name, m.size, None, "not mounted"))
            continue
        device = mounted(USB, m.name, m.mountpoint)
        # An unreadable mount still has the size lsblk gave it.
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
        usb_error,
    )
