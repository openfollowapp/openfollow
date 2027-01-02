# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Shared pytest fixtures and collection hooks.

Registers Hypothesis profiles (``dev`` / ``ci``), keeps each test hermetic by
snapshotting ``os.environ`` and pinning the MIDI backend absent, and defaults
any test collected without a suite marker to ``unit`` so it can't silently
vanish from both ``-m unit`` and ``-m "integration or smoke"`` selections.
"""

import contextlib
import importlib.metadata
import os
import socket
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from hypothesis import settings

# Hypothesis profiles. Registered at import time so they exist before any
# ``@given`` test is collected. ``deadline=None`` disables the per-example
# timing check – it flakes on shared CI runners under GC /
# scheduling jitter – and ``max_examples`` bounds wall time instead. The
# default ``dev`` profile stays randomized so local runs keep surfacing new
# cases, and ``print_blob=True`` emits a ``@reproduce_failure(...)`` seed on
# failure so a maintainer can pin it. CI loads the ``ci`` profile (see
# .github/workflows/ci.yml) which adds ``derandomize=True`` for byte-for-byte
# reproducible runs without committing an example database. Select via the
# ``HYPOTHESIS_PROFILE`` env var.
settings.register_profile("dev", max_examples=200, deadline=None, print_blob=True)
settings.register_profile("ci", parent=settings.get_profile("dev"), derandomize=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

# No GDK backend, so importing GTK never opens the host's display. Set here, not in a
# fixture: collection already imports GTK. See test_no_host_display.
os.environ["GDK_BACKEND"] = "none"

# Cap native thread pools to one thread per worker. Each xdist worker's OpenCV
# pool otherwise grows to the full core count on first use, so N workers fan out
# to N x cores threads and freeze an interactive desktop. macOS OpenCV uses GCD
# and ignores the OMP_/BLAS env vars, so setNumThreads is the only lever (the
# Makefile caps BLAS for the OpenBLAS Linux/Pi target). See test_thread_headroom.
try:
    import cv2

    cv2.setNumThreads(1)
except Exception:  # cv2 is an optional extra, absent in minimal envs
    pass
try:
    import torch

    torch.set_num_threads(1)
except Exception:  # torch is an optional extra, absent in minimal envs
    pass

# Suite markers declared in pyproject.toml [tool.pytest.ini_options]. A
# collected test that carries none of these is defaulted to ``unit`` (with a
# warning) by pytest_collection_modifyitems below, so it can't silently vanish.
_SUITE_MARKERS = frozenset({"unit", "integration", "smoke", "smoke_e2e", "hardware"})


class UnmarkedTestWarning(UserWarning):
    """A test was collected without a suite marker and defaulted to ``unit``."""


@pytest.fixture
def every_feature_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configs built in the test start with every feature on, so a test of a gated subsystem runs it."""
    import openfollow.configuration as configuration

    monkeypatch.setattr(configuration, "DEFAULT_SHOWN_FEATURES", configuration.FEATURE_KEYS)


@pytest.fixture
def recordings_end(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every recording a test starts is stopped after it, and its threads end, so none syncs into the next test."""
    from openfollow.recording.service import RecordingService

    made: list[RecordingService] = []
    init = RecordingService.__init__

    def track(self: RecordingService, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(RecordingService, "__init__", track)
    yield
    with contextlib.ExitStack() as stack:
        for service in made:
            stack.callback(service.stop)
    # A stop only asks a recording's threads to finish; they end on their own.
    names = {"RecordingSync", "RecordingClose", "RecordingTrack", "RecordingDiagnostics"}
    end = time.monotonic() + 10.0
    while any(t.name in names for t in threading.enumerate()):
        assert time.monotonic() < end, "a recording's thread outlived its stop"
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def _restore_os_environ() -> Iterator[None]:
    """Snapshot ``os.environ`` and restore it after every test.

    Some production code legitimately mutates the process environment directly
    rather than through ``monkeypatch`` – e.g. ``GamepadHandler.__init__`` does
    ``os.environ.setdefault("SDL_VIDEODRIVER", "dummy")`` so SDL never opens a
    window. ``monkeypatch`` only unwinds the changes it made itself,
    so without this such a write would leak into every later test in the worker
    (a hidden ordering dependency). Restoring the original mapping keeps each
    test hermetic. Cheap: a dict copy plus an equality check, and the restore
    branch only runs when a test actually changed the environment.

    Compare ``dict(os.environ)`` (not ``os.environ``) against the snapshot:
    ``os._Environ`` doesn't guarantee value-wise ``__eq__`` against a plain dict.
    """
    snapshot = dict(os.environ)
    yield
    if dict(os.environ) != snapshot:
        for key in [k for k in os.environ if k not in snapshot]:
            del os.environ[key]
        for key, val in snapshot.items():
            if os.environ.get(key) != val:
                os.environ[key] = val


@pytest.fixture(autouse=True)
def _forget_shared_dns_answers() -> Iterator[None]:
    """The outputs, the pin check, the panel and the bundle share two resolvers
    for the life of the process; an answer one test left must not serve the next."""
    from openfollow.net_utils import HOST_RESOLVER, IPV4_RESOLVER

    HOST_RESOLVER.clear()
    IPV4_RESOLVER.clear()
    yield
    HOST_RESOLVER.clear()
    IPV4_RESOLVER.clear()


@pytest.fixture(autouse=True)
def _no_shared_port_binds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test probes the host's own addresses for a shared web port: every test
    sees a kernel that refuses such a bind itself, as Linux does; a test that
    cares installs macOS's semantics with ``tests._port_sharing``."""
    monkeypatch.setattr("openfollow.net_utils.BINDS_SHARE_PORTS", False)


@pytest.fixture(autouse=True)
def _no_loopback_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test sees a host that does not offer loopback as an interface, as Linux;
    a test about macOS's offer sets ``LOOPBACK_OFFERED`` itself."""
    monkeypatch.setattr("openfollow.net_utils.LOOPBACK_OFFERED", False)


@pytest.fixture(autouse=True)
def _no_host_libndi_lookup(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may search the host's disk for libndi.

    The lookup can run ``ldconfig`` and a linker, and its answer is whatever
    NDI install the runner has. Tests of the lookup itself opt out with
    ``host_ndi_lookup``.
    """
    if request.node.get_closest_marker("host_ndi_lookup"):
        return
    from openfollow.video.inputs import ndi

    monkeypatch.setattr(ndi, "find_ndi_library", lambda: None)


@pytest.fixture(autouse=True)
def _no_host_adapters(tmp_path: Path) -> Iterator[None]:
    """No test may describe the host's own network adapters.

    The card, the pickers, the Operator Screen and the bundle say which
    physical adapter each interface is, read from sysfs or macOS's
    ``networksetup``. On a test host that reads whatever hardware the runner
    has, so the default reader knows of no adapter at all; a test that cares
    installs its own with a fake sysfs tree.
    """
    from openfollow import net_adapters

    def _no_subprocess(*_args: object, **_kwargs: object) -> object:
        raise OSError("no subprocess in tests")

    empty = tmp_path / "no-sysfs"
    previous = net_adapters.set_reader(
        net_adapters.AdapterReader(sysfs_root=empty, platform="linux", run=_no_subprocess)  # type: ignore[arg-type]
    )
    yield
    net_adapters.set_reader(previous)


@pytest.fixture(autouse=True)
def _no_host_keyboard(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No test may read the host's xkb data, keyboard file or kiosk session; one that cares installs its own."""
    from openfollow import keyboard_layout
    from tests._xkb import SESSION_ENV

    for name in SESSION_ENV:
        monkeypatch.delenv(name, raising=False)
    absent = tmp_path_factory.getbasetemp() / "no-xkb"
    monkeypatch.setattr(keyboard_layout, "XKB_ROOT", absent)
    monkeypatch.setattr(keyboard_layout, "EVDEV_LST", absent / "rules" / "evdev.lst")
    monkeypatch.setattr(keyboard_layout, "SYSTEM_KEYBOARD", absent / "keyboard")


@pytest.fixture(autouse=True)
def _no_host_input_devices(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No test may open the host's evdev devices, read its sysfs or compile its xkb keymap; one that cares
    installs fakes."""
    from openfollow.input import keyboard

    monkeypatch.setitem(sys.modules, "evdev", None)
    monkeypatch.setitem(sys.modules, "xkbcommon", None)
    monkeypatch.setattr(keyboard, "_SYSFS_INPUT_DIR", str(tmp_path_factory.getbasetemp() / "no-sysfs"))


@pytest.fixture(autouse=True)
def _no_host_multicast_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may ask the host's routing table for a multicast group; one that cares installs its own."""
    monkeypatch.setattr("openfollow.osc.service.unpinned_multicast_iface", lambda group: ("", 0))
    monkeypatch.setattr("openfollow.services.unpinned_multicast_iface", lambda group: ("", 0))


@pytest.fixture(autouse=True)
def _no_host_camera_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may read the mode list of a camera on the host; one that cares installs its own."""
    monkeypatch.setattr("openfollow.video.inputs.v4l2._read_capture_modes", lambda device: None)


@pytest.fixture(autouse=True)
def _no_host_displays(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No test may read the host's GPUs or its Wayland session; one that cares installs its own."""
    from openfollow.web import diagnostics_display

    monkeypatch.setattr(diagnostics_display, "_DRM_ROOT", tmp_path_factory.getbasetemp() / "no-drm")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)


@pytest.fixture(autouse=True)
def _host_has_every_optional_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may read the host's installed packages: every optional one reads as present; one that cares
    installs its own."""
    from openfollow import optional_packages

    monkeypatch.setattr(optional_packages, "_has_command", lambda _name: True)
    monkeypatch.setattr(optional_packages, "_webkit_available", lambda: True)


@pytest.fixture(autouse=True)
def _supported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may depend on the host's platform; one that cares sets ``platform_support.current`` itself."""
    from openfollow import platform_support

    monkeypatch.setattr(platform_support, "current", lambda: platform_support.PlatformSupport(True, "Raspberry Pi 5"))


@pytest.fixture(autouse=True)
def memory_given_back(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """No test may start the thread that returns free memory; one entry per call, for a test that cares."""
    from openfollow.runtime import free_memory

    calls: list[str] = []
    monkeypatch.setattr(free_memory, "give_back_soon", lambda: calls.append("soon"))
    return calls


@pytest.fixture(autouse=True)
def _normal_kiosk_display(monkeypatch):
    """No test may depend on the session it runs in; one that cares sets ``kiosk_display.current`` itself."""
    from openfollow import kiosk_display

    monkeypatch.setattr(kiosk_display, "current", lambda: None)


@pytest.fixture(autouse=True)
def _sudo_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """No page may depend on the host's sudo; a test that cares sets ``readiness.sudo_installed`` itself."""
    from openfollow.privilege import readiness

    monkeypatch.setattr(readiness, "sudo_installed", lambda: True)


@pytest.fixture(autouse=True)
def _no_host_cgroup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may resolve the unit the test process itself runs under.

    ``autostart.own_unit_name`` reads ``/proc/self/cgroup`` to find the unit
    OpenFollow runs as, which is what keeps the boot switch off a name an
    operator can type. A test host that is itself inside a systemd service
    answers with *that* unit, so a test asserting on the switch's target
    passes on a laptop with no ``/proc`` and on a shell session's scope, then
    fails on a CI runner that has one. Point it at an absent file, so a test
    that cares supplies its own and the rest get the documented fallback.
    """
    monkeypatch.setattr("openfollow.privilege.autostart._CGROUP_PATH", tmp_path / "absent-cgroup")


@pytest.fixture(autouse=True)
def _no_real_midi_backend(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Force the MIDI backend absent by default in every test.

    ``mido`` / ``python-rtmidi`` are base deps, so
    ``openfollow.input.midi`` imports a real ``mido`` / ``python-rtmidi`` at
    module load. Calling into it – e.g. ``mido.get_input_names()`` inside
    ``MidiSubsystem.discover()`` – enumerates ALSA on the headless Linux CI
    runner, where rtmidi can **segfault the test worker**: an uncatchable
    native crash, not a Python exception the ``discover()`` try/except can
    swallow. Tests must never touch the real backend, so pin module-level
    ``_mido`` to ``None`` (the "no backend wired" path the discovery tests
    already assume) as the default. Tests that exercise real MIDI behaviour
    override it with the in-process ``_FakeMido`` via their ``fake_mido``
    fixture, which is set up after this autouse default and therefore wins.
    """
    monkeypatch.setattr("openfollow.input.midi._mido", None, raising=False)
    # Pin the paired import-error string too. ``import mido`` succeeds in CI,
    # The real module value is ``None``; a fixed sentinel allows tests to verify error messages.
    monkeypatch.setattr(
        "openfollow.input.midi._MIDO_IMPORT_ERROR",
        "ImportError: no MIDI backend (test default)",
        raising=False,
    )
    # Nor read the serial number of a sound card on the host.
    monkeypatch.setattr("openfollow.input.midi._SYSFS", tmp_path_factory.getbasetemp() / "no-sysfs", raising=False)


@pytest.fixture
def temp_config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.toml"


_REPO_ROOT = Path(__file__).resolve().parent.parent
_LOCK_PATH = _REPO_ROOT / "poetry.lock"


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse to test another checkout's code, or versions ``poetry.lock`` does not list.

    See tests/_lock_check.py.
    """
    # A copy of the suite without the lock has nothing to compare.
    if hasattr(session.config, "workerinput") or not _LOCK_PATH.exists():
        return
    # By name from this directory, never through another checkout's ``tests`` package.
    import _lock_check as lock_check

    import openfollow

    report = lock_check.foreign_code_report(Path(openfollow.__file__), _REPO_ROOT)
    if report is None and os.environ.get(lock_check.SKIP_ENV) != "1":
        mismatches = lock_check.lock_mismatches(
            _LOCK_PATH.read_text(encoding="utf-8"), importlib.metadata.distributions(), Path(sys.prefix)
        )
        report = lock_check.mismatch_report(mismatches, _LOCK_PATH) if mismatches else None
    if report:
        pytest.exit(report, returncode=pytest.ExitCode.USAGE_ERROR)


def pytest_configure(config: pytest.Config) -> None:
    """Stop pytest-xdist retitling each worker per test (see test_xdist_worker_title).

    xdist exec's its worker module, so its namespace is reached through the plugin.
    """
    if not hasattr(config, "workerinput"):
        return
    for plugin in config.pluginmanager.get_plugins():
        run_one_test = getattr(type(plugin), "run_one_test", None)
        if type(plugin).__name__ == "WorkerInteractor" and run_one_test is not None:
            if "setproctitle" in run_one_test.__globals__:
                run_one_test.__globals__["setproctitle"] = _no_title


def _no_title(_title: str) -> None:
    pass


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Default any unmarked test to ``unit`` so it can never silently vanish.

    ``make test`` runs two disjoint selections – ``test-unit`` (``-m unit``)
    and ``test-integration`` (``-m "integration or smoke"``) – and there is no
    path-based auto-marking. A test carrying none of ``unit`` / ``integration``
    / ``smoke`` / ``hardware`` matches *neither* selection: it is silently
    deselected by both, never runs in CI, and drops from coverage – surfacing
    as confusing sub-100% failure blamed on unrelated module.

    ``tryfirst`` so this runs before pytest's own ``-m``/``-k`` deselection:
    the ``unit`` marker we add here makes the test survive ``-m unit`` and run
    + count for coverage. A warning names the offenders so the author can pick
    the right lane (a slow live-server test belongs in ``integration``, not
    ``unit``). Auto-marking rather than ``raise``-ing because raising from this
    hook is reported as an ``INTERNALERROR`` under ``pytest-xdist`` (CI runs
    ``-n logical``); auto-mark keeps the run clean while still preventing the
    silent-coverage-loss this guards against.
    """
    unmarked = [item for item in items if not _SUITE_MARKERS.intersection(m.name for m in item.iter_markers())]
    for item in unmarked:
        item.add_marker(pytest.mark.unit)
    if unmarked:
        listing = "\n  ".join(item.nodeid for item in unmarked)
        warnings.warn(
            "Defaulted to `unit` – these tests carry no suite marker "
            "(unit / integration / smoke / hardware):\n  "
            f"{listing}\n"
            "Add e.g. `pytestmark = pytest.mark.unit` near the top of the file "
            "to silence this and pick the right lane.",
            UnmarkedTestWarning,
            stacklevel=1,
        )


class PsnStepClock:
    """Deterministic stand-in for the monotonic PSN clock (microseconds).

    Shared by the PSN marker / timestamp suites so the marker-stamp contract
    is expressed in one place.
    """

    def __init__(self, now: int = 0) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


def psn_packet_clock(first: float, rest: float) -> Callable[[], float]:
    """Fake ``time.monotonic`` for a two-packet PsnReceiver test.

    ``_on_packet`` reads the clock once for the packet's arrival time, so the
    first read is packet one and every later read is packet two. It cannot
    exhaust: marker writes on the same thread read the clock too, and starving
    them would fail the test for the wrong reason.
    """
    seq = iter([first])
    return lambda: next(seq, rest)


@pytest.fixture
def psn_loopback_sockets(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[socket.socket]]:
    """Open every unpinned PSN receive socket on loopback unicast, not the multicast group.

    A real socket a real receive thread parks on, without depending on the
    host's multicast routing. A read timeout is stretched from pypsn's 2 s to
    a minute, so a stop that waits for the read is as slow as its join allows.
    Stretched rather than removed: a timed read polls, and closing the socket
    from another thread does not wake a poll, while on macOS it does wake a
    plain blocking read. Yields the sockets in the order they were opened.
    """
    import pypsn

    made: list[socket.socket] = []

    class _ParkedRead(socket.socket):
        def settimeout(self, value: float | None) -> None:
            super().settimeout(60.0 if value else value)

    def _socket(_ip: str, _port: int) -> socket.socket:
        sock = _ParkedRead(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        made.append(sock)
        return sock

    monkeypatch.setattr(pypsn, "get_socket", _socket)
    yield made
    for sock in made:
        sock.close()


def send_psn_tracker(dest: tuple[str, int], tracker_id: int) -> None:
    """Send one PSN data packet carrying *tracker_id* to *dest*."""
    import pypsn

    info = pypsn.PsnInfo(timestamp=0, version_high=2, version_low=0, frame_id=0, packet_count=1)
    zero = pypsn.PsnVector3(0.0, 0.0, 0.0)
    tracker = pypsn.PsnTracker(
        tracker_id=tracker_id,
        pos=pypsn.PsnVector3(1.0, 2.0, 3.0),
        speed=zero,
        ori=zero,
        accel=zero,
        trgtpos=zero,
        status=1,
    )
    data = pypsn.prepare_psn_data_packet_bytes(pypsn.PsnDataPacket(info=info, trackers=[tracker]))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        tx.sendto(data, dest)
