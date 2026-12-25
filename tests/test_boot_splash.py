# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The boot splash drives the KMS card with a connected display, whatever its driver."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_SPLASH = Path(__file__).resolve().parent.parent / "packaging" / "debian" / "splash.sh"


@pytest.fixture(scope="module")
def splash() -> dict[str, Any]:
    """The launcher's Python, loaded without starting it."""
    match = re.search(r"<<'PYEOF'\n(.*?)\nPYEOF\n", _SPLASH.read_text(encoding="utf-8"), re.DOTALL)
    assert match is not None
    namespace: dict[str, Any] = {"__name__": "splash"}
    exec(compile(match.group(1), str(_SPLASH), "exec"), namespace)  # noqa: S102 - our own packaged script
    return namespace


def _drm(tmp_path: Path, connectors: Mapping[str, tuple[str, str | None]], cards: tuple[str, ...] = ()) -> str:
    """A ``/sys/class/drm`` holding *connectors* (``name -> (status, connector_id)``) and bare *cards*."""
    for card in cards:
        (tmp_path / card).mkdir()
    for name, (status, cid) in connectors.items():
        node = tmp_path / name
        node.mkdir()
        (node / "status").write_text(status + "\n", encoding="ascii")
        if cid is not None:
            (node / "connector_id").write_text(cid + "\n", encoding="ascii")
    (tmp_path / "version").write_text("drm 1.1.0 20060810\n", encoding="ascii")
    return str(tmp_path)


_PI_5 = {
    "card1-HDMI-A-1": ("connected", "35"),
    "card1-HDMI-A-2": ("connected", "44"),
    "card1-Writeback-1": ("unknown", "61"),
}


def test_a_pi_mirrors_to_both_hdmi_ports(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, _PI_5, cards=("card0", "card1", "renderD128"))
    assert splash["pick_outputs"](drm) == ("/dev/dri/card1", ["35", "44"])


def test_only_connected_connectors_get_a_sink(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, {**_PI_5, "card1-HDMI-A-1": ("disconnected", "35")})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card1", ["44"])


def test_a_pc_display_is_found_whatever_its_driver(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, {"card0-eDP-1": ("disconnected", "77"), "card0-DP-2": ("connected", "103")})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card0", ["103"])


def test_the_first_card_with_a_connected_display_wins(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(
        tmp_path,
        {
            "card0-HDMI-A-1": ("disconnected", "1"),
            "card2-DP-1": ("connected", "9"),
            "card10-DP-1": ("connected", "5"),
        },
    )
    assert splash["pick_outputs"](drm) == ("/dev/dri/card2", ["9"])


def test_ids_order_by_number_not_by_name(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, {"card0-DP-1": ("connected", "103"), "card0-HDMI-A-1": ("connected", "97")})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card0", ["97", "103"])


def test_nothing_connected_leaves_the_first_card_to_kmssink(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, {"card10-HDMI-A-1": ("disconnected", "35"), "card2-HDMI-A-1": ("disconnected", "61")})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card2", [])


@pytest.mark.parametrize("status", ["connected", "unknown"])
@pytest.mark.parametrize(
    ("hdmi", "picked"),
    [("connected", ("/dev/dri/card1", ["35", "44"])), ("disconnected", ("/dev/dri/card1", []))],
)
def test_writeback_is_never_a_display(
    splash: dict[str, Any], tmp_path: Path, status: str, hdmi: str, picked: tuple[str, list[str]]
) -> None:
    """vc4's writeback connector reads connected once something has probed it."""
    ports = {"card1-HDMI-A-1": (hdmi, "35"), "card1-HDMI-A-2": (hdmi, "44"), "card1-Writeback-1": (status, "61")}
    assert splash["pick_outputs"](_drm(tmp_path, ports)) == picked


def test_a_card_with_only_writeback_is_no_card(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, {"card10-HDMI-A-1": ("disconnected", "35"), "card2-Writeback-1": ("connected", "61")})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card10", [])


def test_an_unprobed_display_outranks_a_card_reported_empty(splash: dict[str, Any], tmp_path: Path) -> None:
    """A connector nothing has probed yet reads ``unknown``; its card is likelier to drive the screen than one
    whose displays all read disconnected. Writeback is never a display."""
    drm = _drm(
        tmp_path,
        {
            "card0-HDMI-A-1": ("disconnected", "35"),
            "card0-Writeback-1": ("unknown", "61"),
            "card10-DP-1": ("unknown", "90"),
        },
    )
    assert splash["pick_outputs"](drm) == ("/dev/dri/card10", [])


def test_a_connected_display_outranks_an_unprobed_one(splash: dict[str, Any], tmp_path: Path) -> None:
    drm = _drm(tmp_path, {"card0-DP-1": ("unknown", "90"), "card1-HDMI-A-1": ("connected", "35")})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card1", ["35"])


@pytest.mark.parametrize("cid", [None, "", "x"])
def test_a_connector_without_its_id_leaves_the_card_unpinned(
    splash: dict[str, Any], tmp_path: Path, cid: str | None
) -> None:
    """A kernel that does not publish ``connector_id`` still gets a splash on the right card."""
    drm = _drm(tmp_path, {"card0-HDMI-A-1": ("connected", "35"), "card0-HDMI-A-2": ("connected", cid)})
    assert splash["pick_outputs"](drm) == ("/dev/dri/card0", [])


@pytest.mark.parametrize("drm", ["missing", "empty"])
def test_no_kms_connector_drives_no_card(splash: dict[str, Any], tmp_path: Path, drm: str) -> None:
    path = tmp_path / "drm"
    if drm == "empty":
        (path / "card0").mkdir(parents=True)
    assert splash["pick_outputs"](str(path)) == (None, [])


def test_one_sink_per_connector_shares_the_fd(splash: dict[str, Any]) -> None:
    desc = splash["pipeline_desc"]("/s.png", 7, ["35", "44"])
    assert desc == (
        "filesrc location=/s.png ! pngdec ! imagefreeze ! videoconvert ! tee name=t "
        "t. ! queue ! kmssink force-modesetting=true sync=false fd=7 connector-id=35 "
        "t. ! queue ! kmssink force-modesetting=true sync=false fd=7 connector-id=44"
    )


def test_a_card_without_ids_gets_one_sink_on_it(splash: dict[str, Any]) -> None:
    desc = splash["pipeline_desc"]("/s.png", 7, [])
    assert desc.endswith("videoconvert ! kmssink force-modesetting=true sync=false fd=7")


def test_no_card_leaves_the_choice_to_kmssink(splash: dict[str, Any]) -> None:
    desc = splash["pipeline_desc"]("/s.png", None, [])
    assert desc.endswith("videoconvert ! kmssink force-modesetting=true sync=false")


def _fake_gi(monkeypatch: pytest.MonkeyPatch, events: list[tuple[Any, ...]]) -> None:
    """A GStreamer and GLib that record what the launcher asks of them."""

    class _Pipe:
        def set_state(self, state: str) -> None:
            events.append(("state", state))

    def _launch(desc: str) -> _Pipe:
        events.append(("launch", desc))
        return _Pipe()

    repository = ModuleType("gi.repository")
    repository.Gst = SimpleNamespace(  # type: ignore[attr-defined]
        init=lambda _argv: events.append(("init",)), parse_launch=_launch, State=SimpleNamespace(PLAYING="playing")
    )
    loop = SimpleNamespace(run=lambda: events.append(("run",)))
    repository.GLib = SimpleNamespace(MainLoop=lambda: loop)  # type: ignore[attr-defined]
    gi = ModuleType("gi")
    gi.require_version = lambda *_a: None  # type: ignore[attr-defined]
    gi.repository = repository  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)


def _launcher(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch, outputs: tuple[str | None, list[str]]
) -> list[tuple[Any, ...]]:
    """Run ``main`` choosing *outputs*, with every system call recorded; returns the record."""
    events: list[tuple[Any, ...]] = []
    _fake_gi(monkeypatch, events)

    def _open(path: str, flags: int) -> int:
        events.append(("open", path, flags & os.O_RDWR))
        return 7

    libc = SimpleNamespace(ioctl=lambda fd, request, _arg: events.append(("ioctl", fd, request)))
    fake_os = SimpleNamespace(open=_open, O_RDWR=os.O_RDWR, O_CLOEXEC=os.O_CLOEXEC, _exit=os._exit)
    monkeypatch.setitem(splash, "os", fake_os)
    monkeypatch.setitem(splash, "ctypes", SimpleNamespace(CDLL=lambda *_a, **_k: libc))
    monkeypatch.setitem(splash, "signal", SimpleNamespace(signal=lambda *_a: None, SIGTERM=15))
    monkeypatch.setitem(splash, "sys", SimpleNamespace(argv=["-", "/s.png"]))
    monkeypatch.setitem(splash, "pick_outputs", lambda: outputs)
    monkeypatch.setitem(splash, "pick_picture", lambda png: png)
    monkeypatch.setitem(splash, "read_ahead", lambda png: events.append(("read", png)))
    monkeypatch.setitem(splash, "glob", SimpleNamespace(glob=lambda _pattern: []))
    splash["main"]()
    return events


def test_the_chosen_card_is_opened_once_as_master_and_feeds_every_sink(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one fd the sinks share is the chosen card's, made DRM master before the pipeline starts."""
    assert _launcher(splash, monkeypatch, ("/dev/dri/card1", ["35", "44"])) == [
        ("read", "/s.png"),
        ("open", "/dev/dri/card1", os.O_RDWR),
        ("ioctl", 7, splash["DRM_IOCTL_SET_MASTER"]),
        ("init",),
        ("launch", splash["pipeline_desc"]("/s.png", 7, ["35", "44"])),
        ("state", "playing"),
        ("run",),
    ]


def test_no_card_opens_nothing(splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    assert _launcher(splash, monkeypatch, (None, [])) == [
        ("read", "/s.png"),
        ("init",),
        ("launch", splash["pipeline_desc"]("/s.png", None, [])),
        ("state", "playing"),
        ("run",),
    ]


def _first_start(tmp_path: Path, *, marker: bool, pictures: bool) -> tuple[str, str]:
    """The plain splash's path and the marker's, with the first start's *pictures* and *marker* there or not."""
    if pictures:
        (tmp_path / "splash-first-start-00.png").write_bytes(b"")
    path = tmp_path / "first-start"
    if marker:
        path.touch()
    return str(tmp_path / "splash.png"), str(path)


def test_the_first_start_of_an_image_shows_its_own_pictures(splash: dict[str, Any], tmp_path: Path) -> None:
    png, marker = _first_start(tmp_path, marker=True, pictures=True)
    assert splash["pick_picture"](png, marker) == str(tmp_path / "splash-first-start-%02d.png")


@pytest.mark.parametrize(("marker", "pictures"), [(False, True), (True, False), (False, False)])
def test_any_other_start_shows_the_plain_splash(
    splash: dict[str, Any], tmp_path: Path, marker: bool, pictures: bool
) -> None:
    png, path = _first_start(tmp_path, marker=marker, pictures=pictures)
    assert splash["pick_picture"](png, path) == png


def test_the_first_starts_pictures_play_in_a_loop_at_their_rate(splash: dict[str, Any]) -> None:
    desc = splash["pipeline_desc"]("/s-%02d.png", 7, ["35", "44"])
    assert desc.startswith('multifilesrc location="/s-%02d.png" loop=true caps=image/png,framerate=12/1 ! pngdec ! ')
    assert desc.count("kmssink force-modesetting=true fd=7") == 2
    assert "sync=false" not in desc


@pytest.mark.parametrize(
    ("png", "read"),
    [("splash-first-start-%02d.png", ["splash-first-start-00.png", "splash-first-start-01.png"]), ("a.png", ["a.png"])],
)
def test_the_kernel_reads_every_picture_ahead(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, png: str, read: list[str]
) -> None:
    """Read one after another as they are shown, the spinner stands still while the card is busy."""
    for name in ("splash-first-start-01.png", "splash-first-start-00.png", "a.png"):
        (tmp_path / name).write_bytes(b"x")
    asked: list[str] = []
    opened: dict[int, str] = {}

    def _open(path: str, mode: str) -> Any:
        f = open(path, mode)  # noqa: SIM115 - handed to the launcher's own with block
        opened[f.fileno()] = Path(path).name
        return f

    monkeypatch.setitem(splash, "open", _open)
    fake_os = SimpleNamespace(
        posix_fadvise=lambda fd, _offset, _length, _advice: asked.append(opened[fd]), POSIX_FADV_WILLNEED=3
    )
    monkeypatch.setitem(splash, "os", fake_os)
    splash["read_ahead"](str(tmp_path / png))
    assert asked == read


def test_a_picture_that_cannot_be_read_ahead_stops_nothing(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "a.png").write_bytes(b"x")

    def _refused(*_args: int) -> None:
        raise OSError(22, "Invalid argument")

    monkeypatch.setitem(splash, "os", SimpleNamespace(posix_fadvise=_refused, POSIX_FADV_WILLNEED=3))
    splash["read_ahead"](str(tmp_path / "a.png"))


def _start_gstreamer(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch, folder: Path
) -> tuple[list[str], dict[str, str]]:
    """The plugin files loaded one by one after GStreamer's start, and what the environment held at that start."""
    loaded: list[str] = []
    at_start: dict[str, str] = {}
    gst = SimpleNamespace(
        init=lambda _argv: (loaded.clear(), at_start.update(os.environ)),
        Plugin=SimpleNamespace(load_file=lambda path: loaded.append(Path(path).name)),
    )
    repository = ModuleType("gi.repository")
    repository.Gst = gst  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gi", ModuleType("gi"))
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    for name in ("GST_PLUGIN_SYSTEM_PATH_1_0", "GST_REGISTRY"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    assert splash["start_gstreamer"](str(folder)) is gst
    return loaded, at_start


def test_the_splash_loads_its_own_plugins_without_looking_through_the_others(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """GStreamer lists every installed plugin on a system's first start, minutes from a slow card."""
    for name in (*splash["PIPELINE_PLUGINS"], "libav"):
        (tmp_path / f"libgst{name}.so").touch()
    loaded, env = _start_gstreamer(splash, monkeypatch, tmp_path)
    assert loaded == [f"libgst{name}.so" for name in splash["PIPELINE_PLUGINS"]]
    assert env["GST_PLUGIN_SYSTEM_PATH_1_0"] == ""
    assert env["GST_REGISTRY"].startswith("/run/")


def test_a_missing_plugin_leaves_the_search_to_gstreamer(
    splash: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in splash["PIPELINE_PLUGINS"][1:]:
        (tmp_path / f"libgst{name}.so").touch()
    loaded, env = _start_gstreamer(splash, monkeypatch, tmp_path)
    assert loaded == []
    assert "GST_PLUGIN_SYSTEM_PATH_1_0" not in env and "GST_REGISTRY" not in env


_PLUGIN_OF = {
    "filesrc": "coreelements",
    "imagefreeze": "imagefreeze",
    "kmssink": "kms",
    "multifilesrc": "multifile",
    "pngdec": "png",
    "queue": "coreelements",
    "tee": "coreelements",
    "videoconvert": "videoconvertscale",
}


@pytest.mark.parametrize("png", ["/s.png", "/s-%02d.png"])
def test_every_element_of_the_pipelines_comes_from_a_loaded_plugin(splash: dict[str, Any], png: str) -> None:
    desc = splash["pipeline_desc"](png, 7, ["35", "44"])
    elements = {part.split()[0] for part in re.split(r"!|\bt\. ", desc) if part.strip()}
    assert {_PLUGIN_OF[element] for element in elements} <= set(splash["PIPELINE_PLUGINS"])


def test_the_splash_waits_for_the_display_driver_only() -> None:
    """After ``sysinit.target`` it would come minutes into the first start of an image on a slow card."""
    unit = (_SPLASH.parent / "openfollow-splash.service").read_text(encoding="utf-8")
    settings = dict(line.split("=", 1) for line in unit.splitlines() if re.match(r"[A-Z]\w+=", line))
    assert settings["DefaultDependencies"] == "no"
    assert settings["After"].split() == ["local-fs.target", "systemd-udev-settle.service"]
    assert settings["Wants"] == "systemd-udev-settle.service"
    assert "shutdown.target" in settings["Before"].split() and settings["Conflicts"] == "shutdown.target"
