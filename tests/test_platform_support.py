# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Which platforms are supported, and when the warning shows."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openfollow import platform_support
from openfollow.configuration import AppConfig
from openfollow.platform_support import PlatformSupport, detect

# Bound before ``conftest`` swaps ``current`` for every test.
_REAL_CURRENT = platform_support.current

pytestmark = pytest.mark.unit

DEBIAN_13 = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nNAME="Debian GNU/Linux"\nVERSION_ID="13"\nID=debian\n'


def _detect(tmp_path: Path, *, model: bytes | None = None, os_release: str | None = None) -> PlatformSupport:
    model_path = tmp_path / "model"
    release_path = tmp_path / "os-release"
    if model is not None:
        model_path.write_bytes(model)
    if os_release is not None:
        release_path.write_text(os_release, encoding="utf-8")
    return detect(
        "linux",
        model_paths=(model_path,),
        os_release_paths=(release_path,),
        display_manager=tmp_path / "no-display-manager",
        bits=64,
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (b"Raspberry Pi 5 Model B Rev 1.0\x00", PlatformSupport(True, "Raspberry Pi 5 Model B")),
        (b"Raspberry Pi Compute Module 5 Rev 1.0\x00", PlatformSupport(True, "Raspberry Pi Compute Module 5")),
        (b"Raspberry Pi 500 Rev 1.0\x00", PlatformSupport(True, "Raspberry Pi 500")),
        (b"Raspberry Pi 6 Model B Rev 1.0\x00", PlatformSupport(True, "Raspberry Pi 6 Model B")),
        (b"Raspberry Pi 4 Model B Rev 1.4\x00", PlatformSupport(False, "Raspberry Pi 4 Model B")),
        (b"Raspberry Pi Compute Module 4 Rev 1.0\x00", PlatformSupport(False, "Raspberry Pi Compute Module 4")),
        (b"Raspberry Pi 400 Rev 1.0\x00", PlatformSupport(False, "Raspberry Pi 400")),
        (b"Raspberry Pi 3 Model B Plus Rev 1.3\x00", PlatformSupport(False, "Raspberry Pi 3 Model B Plus")),
        (b"Raspberry Pi Zero 2 W Rev 1.0\x00", PlatformSupport(False, "Raspberry Pi Zero 2 W")),
        (b"Raspberry Pi Model B Rev 2\x00", PlatformSupport(False, "Raspberry Pi Model B")),
    ],
    ids=["pi5", "cm5", "pi500", "pi6", "pi4", "cm4", "pi400", "pi3", "zero2", "pi1"],
)
def test_a_pi_is_supported_from_generation_5(tmp_path: Path, model: bytes, expected: PlatformSupport) -> None:
    assert _detect(tmp_path, model=model, os_release=DEBIAN_13) == expected


def test_an_older_pi_stays_unsupported_on_debian_13(tmp_path: Path) -> None:
    assert _detect(tmp_path, model=b"Raspberry Pi 4 Model B Rev 1.4\x00", os_release=DEBIAN_13).supported is False


@pytest.mark.parametrize(
    ("os_release", "expected"),
    [
        (DEBIAN_13, PlatformSupport(True, "Debian GNU/Linux 13 (trixie)")),
        (
            'PRETTY_NAME="Debian GNU/Linux 14 (forky)"\nVERSION_ID="14"\nID=debian\n',
            PlatformSupport(True, "Debian GNU/Linux 14 (forky)"),
        ),
        ('PRETTY_NAME="Debian GNU/Linux forky/sid"\nID=debian\n', PlatformSupport(True, "Debian GNU/Linux forky/sid")),
        (
            'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nVERSION_ID="12"\nID=debian\n',
            PlatformSupport(False, "Debian GNU/Linux 12 (bookworm)"),
        ),
        ('PRETTY_NAME="Debian broken"\nVERSION_ID="abc"\nID=debian\n', PlatformSupport(False, "Debian broken")),
        (
            'PRETTY_NAME="Ubuntu 25.04"\nVERSION_ID="25.04"\nID=ubuntu\nID_LIKE=debian\n',
            PlatformSupport(True, "Ubuntu 25.04"),
        ),
        (
            'PRETTY_NAME="Linux Mint 22"\nID=linuxmint\nID_LIKE="ubuntu debian"\n',
            PlatformSupport(True, "Linux Mint 22"),
        ),
        (
            'PRETTY_NAME="Fedora Linux 42 (Workstation Edition)"\nVERSION_ID=42\nID=fedora\n',
            PlatformSupport(False, "Fedora Linux 42 (Workstation Edition)"),
        ),
        ("NAME=Arch Linux\nID=arch\n", PlatformSupport(False, "Arch Linux")),
        ("# a comment\nno separator\nID_LIKE=\n", PlatformSupport(False, "Linux")),
        ("", PlatformSupport(False, "Linux")),
    ],
    ids=[
        "debian13",
        "debian14",
        "sid",
        "debian12",
        "bad-version",
        "ubuntu",
        "mint",
        "fedora",
        "arch",
        "no-id",
        "empty",
    ],
)
def test_other_hardware_is_supported_on_debian_13_and_its_derivatives(
    tmp_path: Path, os_release: str, expected: PlatformSupport
) -> None:
    assert _detect(tmp_path, os_release=os_release) == expected


def test_no_os_release_is_an_unsupported_linux(tmp_path: Path) -> None:
    assert _detect(tmp_path) == PlatformSupport(False, "Linux")


def test_the_second_os_release_is_read_when_the_first_is_missing(tmp_path: Path) -> None:
    fallback = tmp_path / "usr-lib-os-release"
    fallback.write_text(DEBIAN_13, encoding="utf-8")
    support = detect(
        "linux",
        model_paths=(tmp_path / "absent",),
        os_release_paths=(tmp_path / "absent", fallback),
        display_manager=tmp_path / "absent",
        bits=64,
    )
    assert support.supported is True


def test_an_unreadable_model_falls_back_to_the_os(tmp_path: Path) -> None:
    unreadable = tmp_path / "model"
    unreadable.mkdir()
    release = tmp_path / "os-release"
    release.write_text(DEBIAN_13, encoding="utf-8")
    assert (
        detect(
            "linux",
            model_paths=(unreadable,),
            os_release_paths=(release,),
            display_manager=tmp_path / "absent",
            bits=64,
        ).supported
        is True
    )


def test_an_apple_silicon_mac_is_supported() -> None:
    assert detect("darwin", machine="arm64") == PlatformSupport(True, "macOS")


def test_an_x86_64_mac_is_unsupported() -> None:
    assert detect("darwin", machine="x86_64") == PlatformSupport(False, "macOS on x86_64")


@pytest.mark.parametrize(("machine", "supported"), [("arm64", True), ("x86_64", False)])
def test_a_mac_is_judged_by_the_running_build_by_default(
    monkeypatch: pytest.MonkeyPatch, machine: str, supported: bool
) -> None:
    monkeypatch.setattr(platform_support._platform, "machine", lambda: machine)
    assert detect("darwin").supported is supported


@pytest.mark.parametrize(
    ("platform", "name"),
    [("win32", "Windows"), ("freebsd14", "freebsd14")],
)
def test_every_other_os_is_unsupported(platform: str, name: str) -> None:
    assert detect(platform, machine="arm64") == PlatformSupport(False, name)


def test_the_title_names_the_platform() -> None:
    assert PlatformSupport(False, "Windows").title == "Unsupported platform: Windows"


@pytest.mark.parametrize(
    ("support", "developer_mode", "shown"),
    [
        (PlatformSupport(False, "macOS on x86_64"), False, True),
        (PlatformSupport(False, "macOS on x86_64"), True, False),
        (PlatformSupport(True, "Raspberry Pi 5"), False, False),
    ],
    ids=["unsupported", "developer-mode", "supported"],
)
def test_developer_mode_hides_the_warning(
    monkeypatch: pytest.MonkeyPatch, support: PlatformSupport, developer_mode: bool, shown: bool
) -> None:
    monkeypatch.setattr(platform_support, "current", lambda: support)
    cfg = AppConfig()
    cfg.ui.developer_mode = developer_mode
    assert platform_support.warning_shown(cfg) is shown
    assert platform_support.stats_entry(cfg) == {
        "supported": support.supported,
        "name": support.name,
        "step": "" if support.supported else support.step,
        "warning": shown,
    }


def test_an_empty_model_file_falls_through_to_the_next(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.write_bytes(b"\x00")
    pi5 = tmp_path / "model"
    pi5.write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\x00")
    assert detect(
        "linux", model_paths=(empty, pi5), os_release_paths=(), display_manager=tmp_path / "absent", bits=64
    ) == PlatformSupport(True, "Raspberry Pi 5 Model B")


def test_current_detects_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def counted() -> PlatformSupport:
        calls.append(1)
        return PlatformSupport(False, "Windows")

    monkeypatch.setattr(platform_support, "detect", counted)
    _REAL_CURRENT.cache_clear()
    try:
        assert _REAL_CURRENT() == _REAL_CURRENT() == PlatformSupport(False, "Windows")
        assert calls == [1]
    finally:
        _REAL_CURRENT.cache_clear()


PI5 = b"Raspberry Pi 5 Model B Rev 1.0\x00"


def _with(
    tmp_path: Path,
    *,
    model: bytes | None,
    bits: int = 64,
    display_manager: str | None = None,
    target: str | None = None,
    link_to: str | None = None,
    unit_installed: bool = True,
    masked_unit: bool = False,
    default_targets: tuple[Path, ...] | None = None,
) -> PlatformSupport:
    """Detect on a station tree under *tmp_path*: units in ``lib``, the admin's links in ``etc``.

    *display_manager* is the unit the alias links to (installed unless *unit_installed* is off, masked
    in ``etc`` with *masked_unit*), *link_to* overrides the alias's text, and *target* is the admin's
    default.target over the distribution's graphical one.
    """
    etc, lib = tmp_path / "etc", tmp_path / "lib"
    etc.mkdir(exist_ok=True)
    lib.mkdir(exist_ok=True)
    model_path = tmp_path / "model"
    if model is not None:
        model_path.write_bytes(model)
    release_path = tmp_path / "os-release"
    release_path.write_text(DEBIAN_13, encoding="utf-8")
    link = etc / "display-manager.service"
    if display_manager is not None:
        if unit_installed:
            (lib / display_manager).write_text("[Unit]\n", encoding="utf-8")
        if masked_unit:
            (etc / display_manager).symlink_to(os.devnull)
        link.symlink_to(link_to or str(lib / display_manager))
    if default_targets is None:
        (lib / "default.target").symlink_to("graphical.target")
        if target is not None:
            (etc / "default.target").symlink_to(str(lib / target))
        default_targets = (etc / "default.target", lib / "default.target")
    return detect(
        "linux",
        model_paths=(model_path,),
        os_release_paths=(release_path,),
        display_manager=link,
        default_target_paths=default_targets,
        bits=bits,
    )


@pytest.mark.parametrize(
    ("model", "kwargs", "expected"),
    [
        (
            PI5,
            {"display_manager": "lightdm.service"},
            PlatformSupport(False, "Raspberry Pi 5 Model B with a desktop", "LightDM"),
        ),
        (
            None,
            {"display_manager": "gdm3.service"},
            PlatformSupport(False, "Debian GNU/Linux 13 (trixie) with a desktop", "GDM"),
        ),
        (PI5, {"bits": 32}, PlatformSupport(False, "Raspberry Pi 5 Model B with a 32-bit OS")),
        (None, {"bits": 32}, PlatformSupport(False, "Debian GNU/Linux 13 (trixie) with a 32-bit OS")),
        (
            PI5,
            {"bits": 32, "display_manager": "lightdm.service"},
            PlatformSupport(False, "Raspberry Pi 5 Model B with a 32-bit OS"),
        ),
    ],
    ids=["pi-desktop", "debian-desktop", "pi-32-bit", "debian-32-bit", "32-bit-named-first"],
)
def test_a_desktop_or_a_32_bit_os_is_unsupported_on_supported_hardware(
    tmp_path: Path, model: bytes | None, kwargs: dict, expected: PlatformSupport
) -> None:
    assert _with(tmp_path, model=model, **kwargs) == expected


@pytest.mark.parametrize("target", [None, "graphical.target"], ids=["distribution-default", "set-graphical"])
def test_a_display_manager_counts_while_the_station_boots_graphical(tmp_path: Path, target: str | None) -> None:
    assert _with(tmp_path, model=PI5, display_manager="gdm3.service", target=target).supported is False


def test_a_station_set_to_boot_to_the_console_is_supported_with_a_display_manager_installed(tmp_path: Path) -> None:
    """``set-default multi-user.target`` leaves the link, and graphical.target is what starts it."""
    support = _with(tmp_path, model=PI5, display_manager="gdm3.service", target="multi-user.target")
    assert support == PlatformSupport(True, "Raspberry Pi 5 Model B")


def test_an_alias_of_graphical_target_boots_graphical(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "runlevel5.target").symlink_to("graphical.target")
    support = _with(tmp_path, model=PI5, display_manager="gdm3.service", target="runlevel5.target")
    assert support.display_manager == "GDM"


@pytest.mark.parametrize(
    "default_targets",
    [lambda tmp: (), lambda tmp: (tmp / "absent",), lambda tmp: (_regular_file(tmp / "default.target"),)],
    ids=["no-paths", "no-link", "not-a-link"],
)
def test_an_unset_or_unreadable_boot_target_reads_as_graphical(tmp_path: Path, default_targets) -> None:
    support = _with(tmp_path, model=PI5, display_manager="sddm.service", default_targets=default_targets(tmp_path))
    assert support.display_manager == "SDDM"


def _regular_file(path: Path) -> Path:
    path.write_text("[Unit]\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "kwargs",
    [{"link_to": os.devnull}, {"masked_unit": True}, {"unit_installed": False}],
    ids=["alias-masked", "unit-masked", "dangling"],
)
def test_a_display_manager_systemd_would_not_start_is_none(tmp_path: Path, kwargs: dict) -> None:
    """The package's install stays silent on each of these too: the unit does not load."""
    assert _with(tmp_path, model=PI5, display_manager="gdm3.service", **kwargs) == PlatformSupport(
        True, "Raspberry Pi 5 Model B"
    )


def test_a_display_manager_masked_at_the_end_of_its_alias_is_none(tmp_path: Path) -> None:
    """Debian's gdm3.service aliases gdm.service, and ``systemctl mask gdm`` masks that name."""
    etc, lib = tmp_path / "etc", tmp_path / "lib"
    lib.mkdir()
    (lib / "gdm.service").write_text("[Unit]\n", encoding="utf-8")
    (lib / "gdm3.service").symlink_to("gdm.service")
    etc.mkdir()
    (etc / "gdm.service").symlink_to(os.devnull)
    support = _with(tmp_path, model=PI5, display_manager="gdm3.service", unit_installed=False)
    assert support == PlatformSupport(True, "Raspberry Pi 5 Model B")


def test_a_relative_display_manager_link_is_named(tmp_path: Path) -> None:
    support = _with(tmp_path, model=PI5, display_manager="lightdm.service", link_to="../lib/lightdm.service")
    assert support.display_manager == "LightDM"


@pytest.mark.parametrize(
    ("unit", "name"),
    [
        ("gdm3.service", "GDM"),
        ("gdm.service", "GDM"),
        ("lightdm.service", "LightDM"),
        ("sddm.service", "SDDM"),
        ("xdm.service", "xdm"),
    ],
)
def test_the_display_manager_is_named_from_its_unit(tmp_path: Path, unit: str, name: str) -> None:
    assert _with(tmp_path, model=PI5, display_manager=unit).display_manager == name


def test_a_display_manager_file_that_is_no_link_is_unnamed(tmp_path: Path) -> None:
    link = tmp_path / "display-manager.service"
    link.write_text("[Unit]\n", encoding="utf-8")
    release = tmp_path / "os-release"
    release.write_text(DEBIAN_13, encoding="utf-8")
    support = detect(
        "linux",
        model_paths=(),
        os_release_paths=(release,),
        display_manager=link,
        default_target_paths=(),
        bits=64,
    )
    assert support.display_manager == ""
    assert support.step == (
        "A display manager starts a desktop at boot, which can keep the Operator Screen off the display. "
        "Set the station to boot to the console over SSH and restart the station."
    )


def test_a_desktop_names_its_display_manager_in_the_step() -> None:
    support = PlatformSupport(False, "Debian GNU/Linux 13 (trixie) with a desktop", "GDM")
    assert support.step == (
        "GDM starts a desktop at boot, which can keep the Operator Screen off the display. "
        "Set the station to boot to the console over SSH and restart the station."
    )


def test_any_other_unsupported_platform_keeps_the_general_step() -> None:
    assert PlatformSupport(False, "Windows").step == platform_support.STEP


def test_unsupported_hardware_keeps_its_own_name(tmp_path: Path) -> None:
    support = _with(tmp_path, model=b"Raspberry Pi 4 Model B Rev 1.4\x00", bits=32, display_manager="lightdm.service")
    assert support == PlatformSupport(False, "Raspberry Pi 4 Model B")


def test_a_lite_pi_5_with_a_64_bit_os_is_supported(tmp_path: Path) -> None:
    assert _with(tmp_path, model=PI5) == PlatformSupport(True, "Raspberry Pi 5 Model B")
