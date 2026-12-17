# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The storage devices Status & Diagnostics lists, their figures and their fill level."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from openfollow.runtime.removable_media import Media, MediaError
from openfollow.web import storage_devices as sd
from openfollow.web.storage_devices import NVME, SYSTEM, USB, StorageDevice, read_storage, system_disk_kind

pytestmark = pytest.mark.unit

GB = 10**9


def _media(ident: str, name: str, size: int, mountpoint: str | None) -> Media:
    return Media(ident, f"/dev/{ident}", name, name, mountpoint, True, size=size)


def _read(
    *,
    usage: dict[str, tuple[int, int] | None],
    media: list[Media] | None = None,
    nvme: bool = False,
    kind: str = "SD card",
    stores: list[tuple[str, str]] | None = None,
    scan_error: str = "",
):  # noqa: ANN202
    def scan() -> list[Media]:
        if scan_error:
            raise MediaError(scan_error)
        return media or []

    return read_storage(
        stores or [],
        scan,
        usage=usage.__getitem__,
        is_mount=lambda path: nvme and path == "/mnt/nvme",
        system_kind=lambda: kind,
    )


class TestLevel:
    @pytest.mark.parametrize(
        ("free", "total", "level", "chip"),
        [
            (int(1.99 * GB), 32 * GB, "error", ("off", "Almost full")),
            (2 * GB, 32 * GB, "caution", ("warn", "Low space")),
            (int(3.19 * GB), 32 * GB, "caution", ("warn", "Low space")),
            (int(3.2 * GB), 32 * GB, None, None),
            (99 * GB, 1000 * GB, "caution", ("warn", "Low space")),
            (100 * GB, 1000 * GB, None, None),
            (GB, 1000 * GB, "error", ("off", "Almost full")),
        ],
        ids=[
            "under-2gb",
            "at-2gb-under-10pc",
            "just-under-10pc",
            "at-10pc",
            "large-under-10pc",
            "large-at-10pc",
            "1gb",
        ],
    )
    def test_the_system_disk_turns_orange_under_ten_percent_and_red_under_two_gb(
        self, free: int, total: int, level: str | None, chip: tuple[str, str] | None
    ) -> None:
        device = StorageDevice(SYSTEM, "System disk", total, free, mountpoint="/")
        assert (device.level, device.chip) == (level, chip)

    def test_a_usb_storage_device_nothing_is_kept_on_has_no_level(self) -> None:
        assert StorageDevice(USB, "Stick", 64 * GB, 0, mountpoint="/media/stick").level is None

    def test_a_usb_storage_device_openfollow_stores_on_has_one(self) -> None:
        stick = StorageDevice(USB, "Stick", 64 * GB, GB, mountpoint="/media/stick", stores=("detection models",))
        assert stick.level == "error"

    def test_a_device_not_read_has_no_level(self) -> None:
        assert StorageDevice(SYSTEM, "System disk", 0, None, "could not be read").level is None


class TestFigures:
    @pytest.mark.parametrize(
        ("device", "text"),
        [
            (StorageDevice(SYSTEM, "System disk", 32 * GB, int(18.4 * GB)), "18.4 GB free of 32.0 GB (58 %)"),
            (StorageDevice(NVME, "NVMe", int(500.1 * GB), 31 * GB), "31.0 GB free of 500.1 GB (6 %)"),
            (StorageDevice(USB, "Stick", 32 * GB, None, "not mounted"), "32.0 GB, not mounted"),
            (StorageDevice(SYSTEM, "System disk", 0, None, "could not be read"), "could not be read"),
            (StorageDevice(USB, "Odd", 0, 0, mountpoint="/media/odd"), "0.0 GB free of 0.0 GB (0 %)"),
        ],
        ids=["system", "nvme", "unmounted", "unread", "empty-filesystem"],
    )
    def test_reads_free_of_total_in_gb_and_percent(self, device: StorageDevice, text: str) -> None:
        assert device.figures == text


class TestReadStorage:
    def test_lists_the_system_disk_the_nvme_and_every_usb_storage_device(self) -> None:
        report = _read(
            usage={"/": (32 * GB, 18 * GB), "/mnt/nvme": (500 * GB, 300 * GB), "/media/stick": (64 * GB, 60 * GB)},
            media=[
                _media("sda1", "SanDisk Ultra", 64 * GB, "/media/stick"),
                _media("sdb1", "Kingston DataTraveler", 32 * GB, None),
            ],
            nvme=True,
        )
        assert [(d.name, d.figures) for d in report.devices] == [
            ("System disk (SD card)", "18.0 GB free of 32.0 GB (56 %)"),
            ("NVMe", "300.0 GB free of 500.0 GB (60 %)"),
            ("SanDisk Ultra", "60.0 GB free of 64.0 GB (94 %)"),
            ("Kingston DataTraveler", "32.0 GB, not mounted"),
        ]
        assert report.alerts == []
        assert report.usb_error == ""

    def test_no_nvme_row_without_the_nvme_mounted(self) -> None:
        report = _read(usage={"/": (32 * GB, 18 * GB)})
        assert [d.kind for d in report.devices] == [SYSTEM]

    @pytest.mark.parametrize(("kind", "name"), [("eMMC", "System disk (eMMC)"), ("", "System disk")])
    def test_names_the_system_disk_by_its_kind(self, kind: str, name: str) -> None:
        assert _read(usage={"/": (GB, GB)}, kind=kind).devices[0].name == name

    def test_marks_the_device_each_store_is_on_the_deepest_mount_winning(self) -> None:
        report = _read(
            usage={"/": (32 * GB, 18 * GB), "/mnt/nvme": (500 * GB, 300 * GB), "/media/stick": (64 * GB, 60 * GB)},
            media=[_media("sda1", "Stick", 64 * GB, "/media/stick")],
            nvme=True,
            stores=[
                ("Media Gallery", "/mnt/nvme/openfollow/media"),
                ("detection models", "/mnt/nvme/openfollow/yolo"),
                ("Media Gallery", "/mnt/nvme/elsewhere"),
            ],
        )
        assert [d.stores for d in report.devices] == [(), ("Media Gallery", "detection models"), ()]

    def test_a_store_on_a_usb_storage_device_marks_it_and_gives_it_a_level(self) -> None:
        report = _read(
            usage={"/": (32 * GB, 18 * GB), "/media/stick": (64 * GB, GB)},
            media=[_media("sda1", "Stick", 64 * GB, "/media/stick")],
            stores=[("Media Gallery", "/var/lib/openfollow/media"), ("detection models", "/media/stick/yolo")],
        )
        system, stick = report.devices
        assert (system.stores, stick.stores, stick.level) == (("Media Gallery",), ("detection models",), "error")
        assert report.alerts == [("Stick has 1.0 GB free.", "Delete detection models you no longer need.")]

    def test_a_mount_named_like_a_prefix_does_not_hold_a_store(self) -> None:
        report = _read(
            usage={"/": (32 * GB, 18 * GB), "/media/stick": (64 * GB, 60 * GB)},
            media=[_media("sda1", "Stick", 64 * GB, "/media/stick")],
            stores=[("Media Gallery", "/media/stick2/media")],
        )
        assert [d.stores for d in report.devices] == [("Media Gallery",), ()]

    @pytest.mark.parametrize(
        ("kind", "stores", "alert"),
        [
            (
                "eMMC",
                [("Media Gallery", "/var/lib/openfollow/media"), ("detection models", "/var/lib/openfollow/yolo")],
                (
                    "The system disk (eMMC) has 1.4 GB free.",
                    "Delete Media Gallery files or detection models you no longer need.",
                ),
            ),
            ("", [], ("The system disk has 1.4 GB free.", "Delete files you no longer need from it.")),
        ],
        ids=["stores-data", "stores-nothing"],
    )
    def test_an_almost_full_system_disk_says_so_with_one_next_step(
        self, kind: str, stores: list[tuple[str, str]], alert: tuple[str, str]
    ) -> None:
        report = _read(usage={"/": (32 * GB, int(1.4 * GB))}, kind=kind, stores=stores)
        assert report.alerts == [alert]

    def test_an_almost_full_nvme_is_named_as_the_nvme(self) -> None:
        report = _read(
            usage={"/": (32 * GB, 18 * GB), "/mnt/nvme": (500 * GB, GB)},
            nvme=True,
            stores=[("Media Gallery", "/mnt/nvme/openfollow/media")],
        )
        assert report.alerts == [("The NVMe has 1.0 GB free.", "Delete Media Gallery files you no longer need.")]

    def test_a_mount_that_cannot_be_read_says_so_and_keeps_its_listed_size(self) -> None:
        report = _read(
            usage={"/": None, "/media/stick": None},
            media=[_media("sda1", "Stick", 64 * GB, "/media/stick")],
            stores=[("detection models", "/media/stick/yolo")],
        )
        system, stick = report.devices
        assert (system.figures, stick.figures) == ("could not be read", "64.0 GB, could not be read")
        assert stick.stores == ("detection models",)
        assert report.alerts == []

    def test_a_failed_usb_listing_is_reported_not_read_as_none_attached(self) -> None:
        report = _read(usage={"/": (32 * GB, 18 * GB)}, scan_error="USB storage devices could not be listed: boom")
        assert [d.kind for d in report.devices] == [SYSTEM]
        assert report.usb_error == "USB storage devices could not be listed: boom"

    def test_without_a_usb_listing_only_the_stations_own_disks_show(self) -> None:
        report = read_storage([], None, usage=lambda _p: (GB, GB), is_mount=lambda _p: False, system_kind=str)
        assert [d.name for d in report.devices] == ["System disk"]


def _sysfs(tmp_path: Path, disk: str, part: str | None, mmc_type: str | None = None) -> Path:
    sys_root = tmp_path / "sys"
    disk_dir = sys_root / "devices" / "platform" / "block" / disk
    node = disk_dir / part if part else disk_dir
    node.mkdir(parents=True)
    if part:
        (node / "partition").write_text("2\n")
    if mmc_type is not None:
        (disk_dir / "device").mkdir()
        (disk_dir / "device" / "type").write_text(f"{mmc_type}\n")
    (sys_root / "dev" / "block").mkdir(parents=True)
    (sys_root / "dev" / "block" / "179:2").symlink_to(node)
    return sys_root


class TestSystemDiskKind:
    @pytest.mark.parametrize(
        ("disk", "part", "mmc_type", "kind"),
        [
            ("mmcblk0", "mmcblk0p2", "SD", "SD card"),
            ("mmcblk0", "mmcblk0p2", "MMC", "eMMC"),
            ("mmcblk0", "mmcblk0p2", "SDIO", ""),
            ("nvme0n1", "nvme0n1p2", None, "NVMe"),
            ("sda", "sda2", None, ""),
            ("sda", None, None, ""),
        ],
        ids=["sd-card", "emmc", "unknown-mmc", "nvme", "usb-disk", "whole-disk"],
    )
    def test_reads_the_root_disks_kind_from_sysfs(
        self, tmp_path: Path, disk: str, part: str | None, mmc_type: str | None, kind: str
    ) -> None:
        sys_root = _sysfs(tmp_path, disk, part, mmc_type)
        assert system_disk_kind(sys_root, lambda: os.makedev(179, 2)) == kind

    def test_an_mmc_disk_without_its_type_says_nothing(self, tmp_path: Path) -> None:
        assert system_disk_kind(_sysfs(tmp_path, "mmcblk0", "mmcblk0p2"), lambda: os.makedev(179, 2)) == ""

    def test_a_device_sysfs_does_not_list_says_nothing(self, tmp_path: Path) -> None:
        assert system_disk_kind(tmp_path, lambda: os.makedev(0, 42)) == ""


class TestBoundedReads:
    def test_reads_a_real_filesystem(self, tmp_path: Path) -> None:
        total, free = sd.bounded_usage(str(tmp_path)) or (0, -1)
        assert total > 0
        assert 0 <= free <= total

    def test_a_path_that_does_not_exist_reads_as_nothing(self, tmp_path: Path) -> None:
        assert sd.bounded_usage(str(tmp_path / "missing")) is None

    def test_a_stat_that_hangs_reads_as_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        release = threading.Event()

        def hang(_path: str) -> tuple[int, int]:
            release.wait(5)
            return (GB, GB)

        monkeypatch.setattr(sd, "_usage", hang)
        monkeypatch.setattr(sd, "_STAT_PROBE_TIMEOUT_S", 0.05)
        try:
            assert sd.bounded_usage("/") is None
        finally:
            release.set()

    def test_ismount(self, tmp_path: Path) -> None:
        assert (sd.bounded_ismount("/"), sd.bounded_ismount(str(tmp_path))) == (True, False)


class TestOpenfollowStores:
    def test_names_where_the_media_gallery_and_the_models_are_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import openfollow.video.media_store as media_store

        monkeypatch.setattr(media_store, "resolve_media_storage_path", lambda: tmp_path / "media")
        assert sd.openfollow_stores("/data/models") == [
            ("Media Gallery", str(tmp_path / "media")),
            ("detection models", "/data/models"),
        ]
