# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The storage devices Status & Diagnostics lists, their figures and their fill level."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from openfollow.runtime.removable_media import Media, MediaError
from openfollow.web import storage_devices as sd
from openfollow.web.storage_devices import NVME, SYSTEM, USB, StorageDevice, read_storage, system_disk_kind

pytestmark = pytest.mark.unit

GB = 10**9


def _settle(key: str) -> None:
    """Wait for a released probe to finish, so the next read of *key* starts its own."""
    for _ in range(500):
        if key not in sd._inflight:
            return
        threading.Event().wait(0.01)
    raise AssertionError(f"probe {key} still running")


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
            (StorageDevice(SYSTEM, "System disk", 32 * GB, 18_400_000_000), "18.4 GB free of 32.0 GB (57 %)"),
            (StorageDevice(NVME, "NVMe", int(500.1 * GB), 31 * GB), "31.0 GB free of 500.1 GB (6 %)"),
            (StorageDevice(USB, "Stick", 32 * GB, None, "not mounted"), "32.0 GB, not mounted"),
            (StorageDevice(SYSTEM, "System disk", 0, None, "could not be read"), "could not be read"),
            (StorageDevice(USB, "Odd", 0, 0, mountpoint="/media/odd"), "0.0 GB free of 0.0 GB (0 %)"),
        ],
        ids=["system", "nvme", "unmounted", "unread", "empty-filesystem"],
    )
    def test_reads_free_of_total_in_gb_and_percent(self, device: StorageDevice, text: str) -> None:
        assert device.figures == text

    @pytest.mark.parametrize(
        ("free", "total", "text", "level"),
        [
            (1_960_000_000, 32 * GB, "1.9 GB free of 32.0 GB (6 %)", "error"),
            (99_700_000_000, 1000 * GB, "99.7 GB free of 1000.0 GB (9 %)", "caution"),
        ],
        ids=["under-2gb", "under-10pc"],
    )
    def test_free_space_rounds_down_so_it_never_reads_clear_of_its_mark(
        self, free: int, total: int, text: str, level: str
    ) -> None:
        device = StorageDevice(SYSTEM, "System disk", total, free)
        assert (device.figures, device.level) == (text, level)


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
            ("SanDisk Ultra", "60.0 GB free of 64.0 GB (93 %)"),
            ("Kingston DataTraveler", "32.0 GB, not mounted"),
        ]
        assert report.alerts == []
        assert report.usb_unlisted is False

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
            (
                "SD card",
                [
                    ("recordings", "/var/lib/openfollow/recordings"),
                    ("Media Gallery", "/var/lib/openfollow/media"),
                    ("detection models", "/var/lib/openfollow/yolo"),
                ],
                (
                    "The system disk (SD card) has 1.4 GB free.",
                    "Delete recordings, Media Gallery files or detection models you no longer need.",
                ),
            ),
            ("", [], ("The system disk has 1.4 GB free.", "Delete files you no longer need from it.")),
        ],
        ids=["stores-data", "stores-everything", "stores-nothing"],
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

    def test_an_nvme_that_cannot_be_read_keeps_its_row(self) -> None:
        report = _read(usage={"/": (32 * GB, 18 * GB), "/mnt/nvme": None}, nvme=True)
        assert [(d.name, d.figures) for d in report.devices] == [
            ("System disk (SD card)", "18.0 GB free of 32.0 GB (56 %)"),
            ("NVMe", "could not be read"),
        ]

    def test_an_almost_full_unnamed_usb_storage_device_takes_an_article(self) -> None:
        report = _read(
            usage={"/": (32 * GB, 18 * GB), "/media/stick": (32 * GB, GB)},
            media=[_media("sda1", "USB storage device", 32 * GB, "/media/stick")],
            stores=[("detection models", "/media/stick/yolo")],
        )
        assert report.alerts[0][0] == "The USB storage device has 1.0 GB free."

    def test_the_announcer_names_the_device_and_the_step_not_the_figure(self) -> None:
        report = _read(usage={"/": (32 * GB, int(1.4 * GB))})
        assert report.spoken == ["The system disk (SD card) is almost full. Delete files you no longer need from it."]

    def test_the_spoken_key_changes_when_a_device_fills_or_clears_not_as_its_figure_moves(self) -> None:
        def key(free: int, stick_free: int) -> str:
            return _read(
                usage={"/": (32 * GB, free), "/media/stick": (64 * GB, stick_free)},
                media=[_media("sda1", "Stick", 64 * GB, "/media/stick")],
                stores=[("detection models", "/media/stick/yolo")],
            ).spoken_key()

        assert key(18 * GB, 60 * GB) == key(17 * GB, 50 * GB)
        assert key(int(1.4 * GB), 60 * GB) == key(int(1.2 * GB), 50 * GB)
        assert len({key(18 * GB, 60 * GB), key(int(1.4 * GB), 60 * GB), key(int(1.4 * GB), GB)}) == 3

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
        assert report.usb_unlisted is True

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
            _settle("usage:/")

    def test_the_mount_table_answers_whether_something_is_mounted(self, tmp_path: Path) -> None:
        assert (sd.mount_listed("/"), sd.mount_listed(str(tmp_path))) == (True, False)

    def test_a_mount_table_that_cannot_be_read_lists_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        def fail(all: bool = False) -> list:  # noqa: A002
            raise OSError("no mount table")

        monkeypatch.setattr(psutil, "disk_partitions", fail)
        assert sd.mount_listed("/") is False

    def test_a_hung_path_holds_one_probe_however_often_it_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        release = threading.Event()
        calls: list[str] = []

        def hang(path: str) -> tuple[int, int]:
            calls.append(path)
            release.wait(5)
            return (GB, GB)

        monkeypatch.setattr(sd, "_usage", hang)
        monkeypatch.setattr(sd, "_STAT_PROBE_TIMEOUT_S", 0.05)
        try:
            assert [sd.bounded_usage("/stale") for _ in range(3)] == [None, None, None]
        finally:
            release.set()
        _settle("usage:/stale")
        assert calls == ["/stale"]
        monkeypatch.setattr(sd, "_usage", lambda _path: (2 * GB, GB))
        assert sd.bounded_usage("/stale") == (2 * GB, GB)

    def test_a_reader_joining_a_hung_probe_waits_only_until_its_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        release = threading.Event()
        monkeypatch.setattr(sd, "_usage", lambda _path: (release.wait(10), (GB, GB))[1])
        monkeypatch.setattr(sd, "_STAT_PROBE_TIMEOUT_S", 0.05)
        try:
            assert sd.bounded_usage("/stale") is None
            monkeypatch.setattr(sd, "_STAT_PROBE_TIMEOUT_S", 10.0)
            started = time.monotonic()
            assert sd.bounded_usage("/stale") is None
            assert time.monotonic() - started < 5
        finally:
            release.set()
            _settle("usage:/stale")

    def test_a_full_pool_reads_nothing_and_leaves_the_path_free(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = threading.BoundedSemaphore(1)
        monkeypatch.setattr(sd, "_pool", pool)
        monkeypatch.setattr(sd, "_usage", lambda _path: (2 * GB, GB))
        pool.acquire()
        try:
            assert sd.bounded_usage("/") is None
        finally:
            pool.release()
        assert sd.bounded_usage("/") == (2 * GB, GB)

    def test_a_usb_listing_that_hangs_reads_as_not_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        release = threading.Event()
        monkeypatch.setattr(sd, "_SCAN_TIMEOUT_S", 0.05)

        def scan() -> list[Media]:
            release.wait(5)
            return []

        try:
            report = read_storage([], scan, usage=lambda _p: (GB, GB), is_mount=lambda _p: False, system_kind=str)
        finally:
            release.set()
            _settle("usb")
        assert report.usb_unlisted is True

    def test_requests_reading_one_path_at_once_share_its_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        release = threading.Event()
        calls: list[str] = []

        def slow(path: str) -> tuple[int, int]:
            calls.append(path)
            release.wait(5)
            return (2 * GB, GB)

        waiting = threading.Semaphore(0)

        class Counted(threading.Event):
            def wait(self, timeout: float | None = None) -> bool:
                waiting.release()
                return super().wait(timeout)

        real = sd._Probe
        monkeypatch.setattr(sd, "_Probe", lambda deadline, _done: real(deadline, Counted()))
        monkeypatch.setattr(sd, "_usage", slow)
        results: list[tuple[int, int] | None] = []
        readers = [threading.Thread(target=lambda: results.append(sd.bounded_usage("/shared"))) for _ in range(2)]
        for reader in readers:
            reader.start()
        # Both readers wait on one probe before it may finish.
        assert waiting.acquire(timeout=5) and waiting.acquire(timeout=5)
        release.set()
        for reader in readers:
            reader.join(5)
        assert (calls, results) == (["/shared"], [(2 * GB, GB), (2 * GB, GB)])

    def test_a_probe_that_raises_reads_as_nothing_and_frees_its_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(_path: str) -> tuple[int, int]:
            raise RuntimeError("boom")

        monkeypatch.setattr(sd, "_usage", boom)
        assert sd.bounded_usage("/") is None
        monkeypatch.setattr(sd, "_usage", lambda _path: (2 * GB, GB))
        assert sd.bounded_usage("/") == (2 * GB, GB)

    def test_a_thread_that_cannot_start_frees_its_path_and_its_permit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = threading.BoundedSemaphore(1)
        monkeypatch.setattr(sd, "_pool", pool)
        monkeypatch.setattr(sd, "_usage", lambda _path: (2 * GB, GB))

        def refuse(self: threading.Thread) -> None:
            raise RuntimeError("can't start new thread")

        with monkeypatch.context() as m:
            m.setattr(threading.Thread, "start", refuse)
            assert sd.bounded_usage("/") is None
        assert sd.bounded_usage("/") == (2 * GB, GB)


class TestOpenfollowStores:
    def test_blank_storage_lands_on_a_mounted_nvme(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(os.path, "ismount", lambda path: path == "/mnt/nvme")
        assert sd.openfollow_stores("") == [
            ("recordings", "/mnt/nvme/openfollow/recordings"),
            ("Media Gallery", "/mnt/nvme/openfollow/media"),
            ("detection models", "/mnt/nvme/openfollow/yolo"),
        ]

    def test_a_resolver_that_hangs_names_no_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import openfollow.video.media_store as media_store

        release = threading.Event()

        def hang() -> Path:
            release.wait(5)
            return Path("/x")

        monkeypatch.setattr(media_store, "resolve_media_storage_path", hang)
        monkeypatch.setattr(sd, "_STAT_PROBE_TIMEOUT_S", 0.05)
        try:
            assert sd.openfollow_stores("") == []
        finally:
            release.set()
            _settle("stores:")

    def test_names_where_everything_openfollow_keeps_is(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import openfollow.recording.store as recording_store
        import openfollow.video.media_store as media_store

        monkeypatch.setattr(recording_store, "resolve_recordings_path", lambda: tmp_path / "recordings")
        monkeypatch.setattr(media_store, "resolve_media_storage_path", lambda: tmp_path / "media")
        assert sd.openfollow_stores("/data/models") == [
            ("recordings", str(tmp_path / "recordings")),
            ("Media Gallery", str(tmp_path / "media")),
            ("detection models", "/data/models"),
        ]
