# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Integration tests for the diagnostics routes.

Spins up a real ``ConfigWebServer`` on a free localhost port (with
beacon I/O stubbed) and drives the four diagnostics endpoints over
HTTP. The unit-level collector logic is covered by
``tests/test_web_diagnostics.py``; this file asserts on the wiring
(auth gate, response shapes, headers, redactions reaching the wire,
the private-IP allowlist on the peer probe).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.configuration import load_config, save_config
from openfollow.logging_setup import setup_logging
from openfollow.web.discovery import PeerInfo
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _stub_host_subprocesses(monkeypatch):
    """Stub the module's single subprocess boundary so no diagnostics
    route shells out to the host.

    The bundle spawns nine probes on macOS (``git``, ``system_profiler``,
    ``du`` ...) whose caps sum to 50 s, and more on a Pi where
    ``journalctl`` is real - against the 5 s client budget in ``_get``.
    Collector behaviour is covered by ``tests/test_web_diagnostics.py``;
    this file asserts on the wiring, so real host output buys nothing here
    but a latency flake. A test needing a specific answer patches over
    this one."""
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "_run",
        lambda cmd, **_kw: (-1, f"[unavailable: {cmd[0] if cmd else '(empty)'} not found]"),
    )


# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------


@pytest.fixture()
def live_server(tmp_path, monkeypatch) -> Iterator[tuple[ConfigWebServer, str, str]]:
    """Live ``ConfigWebServer`` with beacon I/O + log ring wired."""
    monkeypatch.setattr(
        discovery_module.BeaconSender,
        "start",
        lambda self: None,
    )
    monkeypatch.setattr(
        discovery_module.BeaconSender,
        "stop",
        lambda self: None,
    )
    monkeypatch.setattr(
        discovery_module.BeaconReceiver,
        "start",
        lambda self: None,
    )
    monkeypatch.setattr(
        discovery_module.BeaconReceiver,
        "stop",
        lambda self: None,
    )

    # Snapshot + restore the root logger so ``setup_logging`` doesn't
    # leak into sibling test files (matches the pattern in
    # ``tests/test_logging_setup.py``).
    import logging

    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level

    ring = setup_logging(ring_capacity=64)
    config_path = tmp_path / "config.toml"
    try:
        with live_on_free_port(
            lambda port: ConfigWebServer(
                config_path=str(config_path),
                host="127.0.0.1",
                port=port,
                system_name="TestSystem",
                log_ring=ring,
            )
        ) as (server, base):
            yield server, base, str(config_path)
    finally:
        root.setLevel(original_level)
        for h in list(root.handlers):
            if h not in original_handlers:
                root.removeHandler(h)
        for h in original_handlers:
            if h not in root.handlers:
                root.addHandler(h)


def _get(
    base: str,
    path: str,
    *,
    follow_redirects: bool = True,
) -> tuple[int, str, dict[str, str]]:
    """``follow_redirects=False`` is the auth-gate testing knob: the
    auth hook 302s an unauthenticated GET to ``/login``; without
    this opt-out urllib follows that redirect and the assertion
    sees the login page's 200 instead of the protected route's 302."""
    if follow_redirects:
        try:
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), {}

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):  # noqa: ARG002
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(f"{base}{path}", timeout=5) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), {}


def _post(base: str, path: str, data: dict | None = None) -> tuple[int, str]:
    body = urllib.parse.urlencode(data or {}).encode()
    req = urllib.request.Request(
        f"{base}{path}",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


# ---------------------------------------------------------------------------
# /section/diagnostics – the live Status & Diagnostics boxes
# ---------------------------------------------------------------------------


def _titles(body: str) -> list[str]:
    return re.findall(r'<h3 class="stat-panel-title">([^<]+)</h3>', body)


def test_section_diagnostics_renders_the_status_boxes(live_server) -> None:
    _, base, _ = live_server
    status, body, _ = _get(base, "/section/diagnostics")
    assert status == 200
    assert _titles(body) == ["Video", "This Station", "Station network discovery", "Person Detection"]
    assert '<div class="stats-columns diag-bento">' in body
    # Where the logs come from is the bundle's business, not the page's.
    assert "Logs" not in body
    # The poll returns ONLY the live boxes, not the section shell (head + bundle /
    # probe tools): rebuilding those every tick is what flashed. The tools are
    # asserted on the full page in ``test_index_page_includes_diagnostics_section``.
    assert "Bundle" not in body
    assert "/api/diagnostics/bundle" not in body


@pytest.mark.parametrize("shown", [True, False], ids=["feature-on", "feature-off"])
def test_the_detection_box_follows_the_page_feature_switch(live_server, shown: bool) -> None:
    _, base, cfg_path = live_server
    cfg = load_config(cfg_path)
    if shown:
        cfg.ui.shown_features = [*cfg.ui.shown_features, "detection"]
    save_config(cfg, cfg_path)
    _, page, _ = _get(base, "/")
    features = re.search(r'<body class="([^"]*)"', page).group(1).split()
    assert ("feature-detection" in features) is shown
    assert 'body:not(.feature-detection) [data-feature="detection"] { display: none !important; }' in page
    box = page[page.index('<section class="stat-panel diag-detection" data-feature="detection">') :]
    # Switched on but not running: the box stays, with its Off chip.
    assert '<span class="stat-chip">Off</span>' in box.split("</section>", 1)[0]


def _row(body: str, label: str) -> str:
    start = body.index(f'<dt class="metric-label">{label}</dt>')
    value = body[start : body.index("</dd>", start)]
    return " ".join(re.sub(r"<dt.*?</dt>|<dd[^>]*>", "", value, flags=re.S).split())


def test_the_web_port_row_shows_the_served_port(live_server) -> None:
    server, base, _ = live_server
    _, body, _ = _get(base, "/section/diagnostics")
    assert _row(body, "Web port") == str(server.display_port)


def test_a_saved_port_waiting_for_its_restart_is_not_a_fallback(live_server) -> None:
    server, base, cfg_path = live_server
    cfg = load_config(cfg_path)
    cfg.web_port = (server.port % 65535) + 1
    save_config(cfg, cfg_path)
    _, body, _ = _get(base, "/section/diagnostics")
    assert _row(body, "Web port") == str(server.port)


def test_the_web_port_row_flags_a_fallback(live_server, monkeypatch) -> None:
    server, base, _ = live_server
    monkeypatch.setattr(ConfigWebServer, "display_port", property(lambda self: 2010))
    _, body, _ = _get(base, "/section/diagnostics")
    assert _row(body, "Web port") == f'<span class="stat-chip warn">Fallback</span> 2010 (configured {server.port})'


@pytest.mark.parametrize(
    ("sender_alive", "receiver_alive", "errors", "chip"),
    [
        (True, True, 0, '<span class="stat-chip ok">Running</span>'),
        (True, True, 3, '<span class="stat-chip warn">Send errors</span>'),
        (True, False, 3, '<span class="stat-chip off">Receiver stopped</span>'),
        # Stopped outranks its error count: nothing is retrying.
        (False, True, 5, '<span class="stat-chip off">Sender stopped</span>'),
        (False, False, 0, '<span class="stat-chip off">Stopped</span>'),
    ],
    ids=["running", "send-errors", "receiver-stopped", "sender-stopped", "both-stopped"],
)
def test_station_network_discovery_shows_the_worse_beacon_state(
    live_server, monkeypatch, sender_alive: bool, receiver_alive: bool, errors: int, chip: str
) -> None:
    _, base, _ = live_server
    monkeypatch.setattr(discovery_module.BeaconSender, "is_alive", property(lambda self: sender_alive))
    monkeypatch.setattr(discovery_module.BeaconSender, "consecutive_errors", property(lambda self: errors))
    monkeypatch.setattr(discovery_module.BeaconReceiver, "is_alive", property(lambda self: receiver_alive))
    _, body, _ = _get(base, "/section/diagnostics")
    box = body[body.index("Station network discovery</h3>") :]
    assert box.split("</div>", 1)[0].strip().endswith(chip)
    assert _row(body, "Send errors") == str(errors)


# ---------------------------------------------------------------------------
# /section/diagnostics/storage – the Storage box
# ---------------------------------------------------------------------------


@pytest.fixture()
def storage_host(live_server, monkeypatch, tmp_path):
    """The Storage box over a fake host: a 32 GB eMMC with 1.4 GB free and a stick nothing mounted."""
    from openfollow.runtime.removable_media import Media
    from openfollow.video import media_store
    from openfollow.web import storage_devices

    server, base, cfg_path = live_server
    usage = {"/": (32 * 10**9, int(1.4 * 10**9))}
    monkeypatch.setattr(storage_devices, "_usage", lambda path: usage.get(path))
    monkeypatch.setattr(storage_devices, "system_disk_kind", lambda: "eMMC")
    monkeypatch.setattr(storage_devices, "mount_listed", lambda path: False)
    monkeypatch.setattr(media_store, "resolve_media_storage_path", lambda: Path("/var/lib/openfollow/media"))
    cfg = load_config(cfg_path)
    cfg.detection.storage_path = "/var/lib/openfollow/yolo"
    save_config(cfg, cfg_path)
    server.media_scan_provider = lambda: [Media("sdb1", "/dev/sdb1", "Kingston", "", None, True, size=32 * 10**9)]
    return server, base


def test_section_storage_lists_each_device_with_its_figures(storage_host) -> None:
    _, base = storage_host
    status, body, _ = _get(base, "/section/diagnostics/storage")
    assert status == 200
    assert _titles(body) == ["Storage"]
    rows = re.findall(r'<div class="metric-row storage-row">(.*?)</dd>', body, re.S)
    assert [" ".join(re.sub(r"<[^>]+>", " ", r).split()) for r in rows] == [
        "System disk (eMMC) Stores Media Gallery, detection models 1.4 GB free of 32.0 GB (4 %) Almost full",
        "Kingston 32.0 GB, not mounted",
    ]
    assert '<span class="stat-chip off">Almost full</span>' in body
    assert '<dd class="metric-value storage-unread">' in body


def test_section_storage_attributes_the_configured_model_folder(storage_host, live_server, monkeypatch) -> None:
    from openfollow.runtime.removable_media import Media
    from openfollow.web import storage_devices

    server, base = storage_host
    cfg = load_config(live_server[2])
    cfg.detection.storage_path = "/media/stick/yolo"
    save_config(cfg, live_server[2])
    usage = {"/": (32 * 10**9, 18 * 10**9), "/media/stick": (64 * 10**9, 10**9)}
    monkeypatch.setattr(storage_devices, "_usage", lambda path: usage.get(path))
    server.media_scan_provider = lambda: [
        Media("sdb1", "/dev/sdb1", "Kingston", "", "/media/stick", True, size=64 * 10**9)
    ]
    _, body, _ = _get(base, "/section/diagnostics/storage")
    rows = re.findall(r'<div class="metric-row storage-row">(.*?)</dd>', body, re.S)
    assert [" ".join(re.sub(r"<[^>]+>", " ", r).split()) for r in rows] == [
        "System disk (eMMC) Stores Media Gallery 18.0 GB free of 32.0 GB (56 %)",
        "Kingston Stores detection models 1.0 GB free of 64.0 GB (1 %) Almost full",
    ]


def _announcer(body: str) -> str | None:
    start = body.find('<div id="diagnostics-storage-alerts"')
    return None if start < 0 else body[start : body.index("</div>", start)]


def test_section_storage_puts_an_almost_full_disk_in_an_error_box_without_a_role(storage_host) -> None:
    _, base = storage_host
    _, body, _ = _get(base, "/section/diagnostics/storage")
    box = body[body.index("<section") : body.index("</section>")]
    error = box[box.index('<div class="notice error">') :].split("</dl>", 1)[0]
    assert "The system disk (eMMC) has 1.4 GB free." in error
    assert "Delete Media Gallery files or detection models you no longer need." in error
    # Swapped in on every poll, so a role would be announced on every poll.
    assert "role=" not in box


def test_section_storage_announces_a_changed_alert_once(storage_host) -> None:
    _, base = storage_host
    _, body, _ = _get(base, "/section/diagnostics/storage?key=")
    announcer = _announcer(body)
    assert announcer is not None
    assert 'role="alert"' in announcer and 'hx-swap-oob="true"' in announcer
    assert (
        "<p>The system disk (eMMC) is almost full. "
        "Delete Media Gallery files or detection models you no longer need.</p>" in announcer
    )
    key = re.search(r'id="diagnostics-storage-key" name="key" value="([0-9a-f]+)"', announcer).group(1)
    # The page now holds that key: the next poll leaves the announcer alone.
    _, again, _ = _get(base, f"/section/diagnostics/storage?key={key}")
    assert _announcer(again) is None
    assert "The system disk (eMMC) has 1.4 GB free." in again


def test_section_storage_announces_when_the_alert_clears(storage_host, monkeypatch) -> None:
    from openfollow.web import storage_devices

    _, base = storage_host
    _, body, _ = _get(base, "/section/diagnostics/storage?key=")
    key = re.search(r'name="key" value="([0-9a-f]+)"', _announcer(body)).group(1)
    monkeypatch.setattr(storage_devices, "_usage", lambda path: (32 * 10**9, 18 * 10**9))
    _, cleared, _ = _get(base, f"/section/diagnostics/storage?key={key}")
    announcer = _announcer(cleared)
    assert announcer is not None and "<p>" not in announcer


def test_section_storage_says_when_usb_storage_devices_could_not_be_listed(storage_host) -> None:
    from openfollow.runtime.removable_media import MediaError

    server, base = storage_host

    def failed() -> list:
        raise MediaError("USB storage devices could not be listed: lsblk timed out")

    server.media_scan_provider = failed
    _, body, _ = _get(base, "/section/diagnostics/storage")
    assert _row(body, "USB storage devices") == "could not be listed"


# ---------------------------------------------------------------------------
# /api/diagnostics/bundle – full text bundle download
# ---------------------------------------------------------------------------


def test_api_diagnostics_bundle_download_and_disk_copy_share_one_name(live_server, monkeypatch, tmp_path) -> None:
    """Read from one clock reading: a clock that moves a second per call would otherwise name the two apart."""
    import openfollow.web.routes as routes_module
    from openfollow.web import diagnostics

    class _TickingClock(datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            cls.calls += 1
            return datetime(2026, 9, 28, 10, 15, cls.calls, tzinfo=tz)

    monkeypatch.setattr(routes_module, "datetime", _TickingClock)
    monkeypatch.setattr(diagnostics, "default_disk_root", lambda: tmp_path / "bundles")
    _, base, _ = live_server
    _, _, headers = _get(base, "/api/diagnostics/bundle")
    (on_disk,) = (tmp_path / "bundles").iterdir()
    assert f'filename="{on_disk.name}"' in headers.get("Content-Disposition", "")


def test_api_diagnostics_bundle_usb_table_names_the_3d_mouse_and_the_stick(live_server, monkeypatch, tmp_path) -> None:
    from openfollow.runtime.removable_media import Media
    from openfollow.web import diagnostics

    server, base, _ = live_server
    monkeypatch.setattr(diagnostics, "default_disk_root", lambda: tmp_path / "bundles")
    monkeypatch.setattr(diagnostics.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        diagnostics,
        "collect_usb_devices_linux",
        lambda: [
            diagnostics.UsbDevice(vid="046d", pid="c626", name="SpaceNavigator"),
            diagnostics.UsbDevice(vid="0781", pid="5581", name="Ultra", disks=("sda",)),
        ],
    )
    puck = {"usb_id": "046d:c626", "product_name": "SpaceNavigator", "state": "open"}
    server._runtime_stats_provider = lambda: {"mouse3d": {"enabled": True, "devices": [puck]}}
    server.media_scan_provider = lambda: [
        Media("sda2", "/dev/sda2", "SanDisk Ultra", "", None, False, "APFS can't be written", "sda")
    ]
    _, body, _ = _get(base, "/api/diagnostics/bundle")
    usb = body[body.index("=== E8. USB devices ===") :]
    assert "3D mouse: SpaceNavigator" in usb
    assert "storage: APFS can't be written" in usb


def test_api_diagnostics_bundle_carries_the_network_bind_map(live_server, monkeypatch, tmp_path) -> None:
    """Both halves reach the downloaded bundle: the panel's rows from this
    station's config, and the planes from the running observer."""
    from openfollow.web import diagnostics

    server, base, _ = live_server
    monkeypatch.setattr(diagnostics, "default_disk_root", lambda: tmp_path / "bundles")
    server.network_planes_provider = lambda: [
        {
            "label": "Video input",
            "iface": "eth9",
            "address": "",
            "bound": None,
            "state": "stopped",
            "detail": "eth9 has no address",
        }
    ]
    _, body, _ = _get(base, "/api/diagnostics/bundle")
    bind_map = body[body.index("=== A6. Network bind map ===") : body.index("=== B.")]
    assert "Station default" in bind_map
    assert "Video input (" in bind_map
    assert "stopped: eth9 has no address" in bind_map


def test_api_diagnostics_bundle_usb_table_says_when_the_listing_failed(live_server, monkeypatch, tmp_path) -> None:
    from openfollow.runtime.removable_media import MediaError
    from openfollow.web import diagnostics

    def failed() -> list:
        raise MediaError("USB storage devices could not be listed.")

    server, base, _ = live_server
    monkeypatch.setattr(diagnostics, "default_disk_root", lambda: tmp_path / "bundles")
    monkeypatch.setattr(diagnostics.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        diagnostics,
        "collect_usb_devices_linux",
        lambda: [diagnostics.UsbDevice(vid="0781", pid="5581", name="Ultra", disks=("sda",))],
    )
    server.media_scan_provider = failed
    _, body, _ = _get(base, "/api/diagnostics/bundle")
    usb = body[body.index("=== E8. USB devices ===") : body.index("=== E9.")]
    assert "storage: not checked" in usb
    assert "storage listing not available" in usb
    assert "USB storage devices could not be listed." in usb


def test_api_diagnostics_bundle_returns_text_attachment(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """The bundle response carries plain text + a Content-Disposition
    attachment header so curl / wget grab the file under the right
    name."""
    _, base, _ = live_server
    # Redirect the on-disk writer to a tmp dir so the test doesn't
    # touch ``/var/log`` or the operator's home dir.
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )
    status, body, headers = _get(base, "/api/diagnostics/bundle")
    assert status == 200
    assert headers.get("Content-Type", "").startswith("text/plain")
    disposition = headers.get("Content-Disposition", "")
    assert "attachment" in disposition
    match = re.search(r'filename="(ofdiag-TestSystem-\d{8}T\d{6}Z\.txt)"', disposition)
    assert match is not None, disposition
    # The station's own copy carries the download's name.
    assert [p.name for p in (tmp_path / "bundles").iterdir()] == [match.group(1)]
    # Version and platform live in the header, not the name.
    import openfollow

    assert f"version: {openfollow.__version__}" in body
    assert f"platform: {diagnostics._platform_label()}" in body
    # Body has every section header from the bundle.
    for header in ("=== A. Service / port ===", "=== E1. Runtime / versions ==="):
        assert header in body
    # On-disk copy was written.
    written = list((tmp_path / "bundles").iterdir())
    assert len(written) == 1


def test_api_diagnostics_bundle_redacts_the_log_tail(live_server, monkeypatch, tmp_path) -> None:
    """The bundle is how the log leaves the station, so signatures and stream
    credentials logged by the running app are stripped on the way out."""
    _, base, _ = live_server
    import logging

    from openfollow.web import diagnostics

    monkeypatch.setattr(diagnostics, "default_disk_root", lambda: tmp_path / "bundles")
    log = logging.getLogger("openfollow.test.redact")
    log.info("outgoing X-Auth-Signature: deadbeefcafebabe handled")
    log.error("GStreamer error: Unauthorized rtsp://operator:hunter2@192.0.2.10:554/video/stream1")
    log.error("srt://198.51.100.5:5000?passphrase=topsecret&latency=125 failed")
    status, body, _ = _get(base, "/api/diagnostics/bundle")
    assert status == 200
    assert "Log source: in-memory ring buffer (journalctl unavailable)" in body
    for secret in ("deadbeefcafebabe", "hunter2", "topsecret"):
        assert secret not in body
    assert "X-Auth-Signature: ***" in body
    assert "192.0.2.10:554/video/stream1" in body
    assert "latency=125" in body


def test_api_diagnostics_bundle_sizes_configured_storage_path(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """An absolute ``detection.storage_path`` is threaded into the
    storage-breakdown section so the model store's footprint shows up
    alongside the SD card."""
    _, base, cfg_path = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )
    # Stub du so the bundle's storage breakdown doesn't size the host's
    # caches – this test only checks that the configured path is threaded in.
    monkeypatch.setattr(diagnostics, "_du_kib", lambda *a, **kw: 4096)
    store = tmp_path / "models"
    store.mkdir()
    cfg = load_config(cfg_path)
    cfg.detection.storage_path = str(store)
    save_config(cfg, cfg_path)
    _, body, _ = _get(base, "/api/diagnostics/bundle")
    assert f"configured storage ({store})" in body


def test_api_diagnostics_bundle_sizes_autodetected_nvme_storage(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """A blank ``storage_path`` on an NVMe unit threads the auto-detected SSD
    store into the breakdown, so models aren't mislabelled as SD-card."""
    _, base, cfg_path = live_server
    from openfollow.video import detection as detection_mod
    from openfollow.web import diagnostics

    monkeypatch.setattr(diagnostics, "default_disk_root", lambda: tmp_path / "bundles")
    monkeypatch.setattr(diagnostics, "_du_kib", lambda *a, **kw: 4096)
    nvme_root = tmp_path / "nvme"
    storage = nvme_root / "openfollow" / "yolo"
    storage.mkdir(parents=True)
    monkeypatch.setattr(detection_mod, "_NVME_MOUNTPOINT", str(nvme_root))
    monkeypatch.setattr(detection_mod, "_NVME_DETECTION_STORAGE", str(storage))
    monkeypatch.setattr(os.path, "ismount", lambda p: p == str(nvme_root))
    cfg = load_config(cfg_path)
    cfg.detection.storage_path = ""  # blank -> runtime auto-detects the NVMe
    save_config(cfg, cfg_path)
    _, body, _ = _get(base, "/api/diagnostics/bundle")
    assert f"configured storage ({storage})" in body


def test_api_diagnostics_bundle_skips_relative_storage_path(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    _, base, cfg_path = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )
    monkeypatch.setattr(diagnostics, "_du_kib", lambda *a, **kw: 4096)
    cfg = load_config(cfg_path)
    cfg.detection.storage_path = "models/yolo"  # relative, not absolute
    save_config(cfg, cfg_path)
    status, body, _ = _get(base, "/api/diagnostics/bundle")
    assert status == 200
    assert "configured storage (models/yolo)" not in body


def test_api_diagnostics_bundle_sanitises_filename_in_disposition(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    server, base, _ = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )
    server._system_name = 'evil"\nname/with spaces'
    _, _, headers = _get(base, "/api/diagnostics/bundle")
    disposition = headers.get("Content-Disposition", "")
    # No raw double-quote or newline / slash escaped through.
    assert '"\n' not in disposition
    assert "/" not in disposition.split('filename="', 1)[1]
    # The fallback sanitised form is what landed.
    assert "evil_" in disposition or "name_with_spaces" in disposition


def test_api_diagnostics_bundle_marks_empty_web_pin(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """A blank PIN renders as ``"(empty)"`` in the bundle so the
    bundle reader can tell the operator never set one. (The
    ``"***"`` redaction path for a *set* PIN is unit-tested in
    ``tests/test_web_diagnostics.py`` – we can't reproduce it in an
    integration test without authenticating to clear the auth
    gate, which would defeat the test setup.)"""
    _, base, _ = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )
    _, body, _ = _get(base, "/api/diagnostics/bundle")
    assert 'web_pin = "(empty)"' in body


def test_api_diagnostics_bundle_writer_failure_does_not_break_download(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """Operator on a read-only fs still gets the bundle through the
    browser even though the on-disk copy fails."""
    _, base, _ = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "write_bundle_to_disk",
        lambda *a, **kw: None,
    )
    status, body, _ = _get(base, "/api/diagnostics/bundle")
    assert status == 200
    assert "openfollow diagnostics bundle" in body


def test_api_diagnostics_bundle_downloads_when_the_budget_is_exhausted(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """A truncated bundle is still a download – the operator gets the
    header, the attachment name, and a named skip line per dropped
    section, rather than a stalled request or a 500."""
    _, base, _ = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )
    monkeypatch.setattr(diagnostics, "_BUNDLE_BUDGET_S", 0.0)
    status, body, headers = _get(base, "/api/diagnostics/bundle")
    assert status == 200
    assert headers.get("Content-Type", "").startswith("text/plain")
    assert "attachment" in headers.get("Content-Disposition", "")
    assert "=== A. Service / port ===" in body
    assert "bundle time budget (0s) exhausted" in body


# ---------------------------------------------------------------------------
# Hermetic contract – no diagnostics route shells out under test
# ---------------------------------------------------------------------------


def test_diagnostics_routes_spawn_no_subprocess(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    """Every host probe in the collector goes through ``diagnostics._run``,
    which the autouse stub replaces. This pins that: a collector added later
    that reaches for ``subprocess`` directly re-couples these tests to host
    latency, which is what made the bundle test flake against its 5 s client
    budget."""
    _, base, _ = live_server
    from openfollow.web import diagnostics

    monkeypatch.setattr(
        diagnostics,
        "default_disk_root",
        lambda: tmp_path / "bundles",
    )

    class _Boom:
        @staticmethod
        def run(*args, **kwargs):
            raise AssertionError(f"diagnostics route spawned a subprocess: {args!r}")

    monkeypatch.setattr(diagnostics, "subprocess", _Boom)
    status, body, _ = _get(base, "/api/diagnostics/bundle")
    assert status == 200
    assert "spawned a subprocess" not in body


# ---------------------------------------------------------------------------
# /api/diagnostics/test-peers
# ---------------------------------------------------------------------------


def test_api_test_peers_renders_empty_state_with_no_peers(live_server) -> None:
    _, base, _ = live_server
    status, body = _post(base, "/api/diagnostics/test-peers", {})
    assert status == 200
    assert "No peers known yet" in body


def test_api_test_peers_refuses_non_private_ip(live_server) -> None:
    """SSRF gate – same allowlist the peer-broadcast helpers use."""
    server, base, _ = live_server
    # Inject a fake peer with a public IP. We stash one PeerInfo
    # directly into the receiver's peer dict to mimic what
    # discovery would have done.
    server.beacon_receiver._peers["8.8.8.8:80"] = PeerInfo(
        name="public",
        ip="8.8.8.8",
        web_port=80,
        version="0.1.0",
        last_seen=time.time(),
    )
    status, body = _post(base, "/api/diagnostics/test-peers", {})
    assert status == 200
    assert "non-private IP refused" in body


def test_api_test_peers_escapes_peer_name_in_html(live_server) -> None:
    server, base, _ = live_server
    server.beacon_receiver._peers["10.1.1.1:80"] = PeerInfo(
        name="<img src=x onerror=alert(1)>",
        ip="10.1.1.1",
        web_port=80,
        version="0.1.0",
        last_seen=time.time(),
    )
    status, body = _post(base, "/api/diagnostics/test-peers", {})
    assert status == 200
    # Raw script payload never reaches the response – escaped form
    # does. The literal ``<img src=x`` substring must not appear.
    assert "<img src=x" not in body
    assert "&lt;img src=x" in body


def test_api_test_peers_renders_status_code_for_5xx(
    live_server,
    monkeypatch,
) -> None:
    """A peer that responds with ``HTTP 503`` is reachable, just erroring.
    The UI must surface the status code rather than misreporting "unreachable"."""
    server, base, _ = live_server
    server.beacon_receiver._peers["10.1.1.50:80"] = PeerInfo(
        name="busy-peer",
        ip="10.1.1.50",
        web_port=80,
        version="0.1.0",
        last_seen=time.time(),
    )
    from openfollow.web import routes

    monkeypatch.setattr(
        routes,
        "_probe_peer",
        lambda ip, port, name, **_kw: {  # noqa: ARG005
            "name": name,
            "ip": ip,
            "port": port,
            "ok": False,
            "status": 503,
            "ms": 12,
            "error": "",
        },
    )
    status, body = _post(base, "/api/diagnostics/test-peers", {})
    assert status == 200
    assert "HTTP 503" in body
    # The misleading "unreachable" fallback isn't used here.
    assert ">unreachable<" not in body


def test_api_test_peers_renders_unreachable_when_neither_error_nor_status(
    live_server,
    monkeypatch,
) -> None:
    """The "unreachable" fallback applies when the probe couldn't talk to the peer at all."""
    server, base, _ = live_server
    server.beacon_receiver._peers["10.1.1.51:80"] = PeerInfo(
        name="silent-peer",
        ip="10.1.1.51",
        web_port=80,
        version="0.1.0",
        last_seen=time.time(),
    )
    from openfollow.web import routes

    monkeypatch.setattr(
        routes,
        "_probe_peer",
        lambda ip, port, name, **_kw: {  # noqa: ARG005
            "name": name,
            "ip": ip,
            "port": port,
            "ok": False,
            "status": 0,
            "ms": 0,
            "error": "",
        },
    )
    status, body = _post(base, "/api/diagnostics/test-peers", {})
    assert status == 200
    assert ">unreachable<" in body


def test_api_test_peers_probes_private_peer(live_server) -> None:
    """A peer at a private IP is probed (we point it at the live
    server's own port, so the HEAD request actually completes)."""
    server, base, _ = live_server
    addr = base.split("://")[1]
    host, port_str = addr.split(":")
    server.beacon_receiver._peers[f"{host}:{port_str}"] = PeerInfo(
        name="self-probe",
        ip="127.0.0.1",
        web_port=int(port_str),
        version="0.1.0",
        last_seen=time.time(),
    )
    status, body = _post(base, "/api/diagnostics/test-peers", {})
    assert status == 200
    assert "self-probe" in body
    # 127.0.0.1 is private → the row got probed (not the SSRF refusal).
    assert "non-private IP refused" not in body


# ---------------------------------------------------------------------------
# Initial render of ``/`` includes the diagnostics partial
# ---------------------------------------------------------------------------


def test_index_page_includes_diagnostics_section(live_server) -> None:
    _, base, _ = live_server
    status, body, _ = _get(base, "/")
    assert status == 200
    assert "<h2>Status &amp; Diagnostics</h2>" in body
    # Only the live boxes poll, so the section shell (head + tools) renders once
    # and never re-swaps. The poll target is the inner ``#diagnostics-live``.
    assert 'id="diagnostics-live"' in body
    assert 'hx-get="/section/diagnostics"' in body
    assert 'id="diagnostics-section-wrap"' not in body
    # The static bundle/probe tools live in the shell, rendered once.
    assert "/api/diagnostics/bundle" in body
    assert "/api/diagnostics/test-peers" in body
    # Logs leave the station through the bundle only.
    assert "/api/diagnostics/log-tail" not in body
    assert 'id="diagnostics-log-tail"' not in body
    assert ">Logs</h3>" not in body
    live = body[body.index('id="diagnostics-live"') :].split(">", 1)[0]
    assert 'hx-trigger="every 1s [pollShown(this)], poll-shown[pollShown(this)] from:body"' in live
    # Storage has its own, slower poll, and shows its head before the first read.
    storage = body[body.index('id="diagnostics-storage"') :]
    assert 'hx-get="/section/diagnostics/storage"' in storage.split(">", 1)[0]
    assert 'hx-trigger="load, every 10s [pollShown(this)], poll-shown[pollShown(this)] from:body"' in storage
    assert '<h3 class="stat-panel-title">Storage</h3>' in storage.split("</section>", 1)[0]
    # Its announcer sits outside the swap, holding the key the poll sends.
    assert 'hx-include="#diagnostics-storage-key"' in storage.split(">", 1)[0]
    announcer = storage[storage.index('<div id="diagnostics-storage-alerts"') :].split("</div>", 1)[0]
    assert 'role="alert"' in announcer and "hx-swap-oob" not in announcer
    assert '<input type="hidden" id="diagnostics-storage-key" name="key" value="">' in announcer


# ---------------------------------------------------------------------------
# PIN auth – every diagnostics route is gated.
# ---------------------------------------------------------------------------


def test_diagnostics_routes_require_pin_when_set(
    live_server,
    tmp_path,
) -> None:
    server, base, cfg_path = live_server
    cfg = load_config(cfg_path)
    cfg.web_pin = "1234"
    save_config(cfg, cfg_path)
    try:
        for path in (
            "/section/diagnostics",
            "/section/diagnostics/alerts",
            "/section/diagnostics/storage",
            "/api/diagnostics/bundle",
            "/api/diagnostics/drives",
            "/api/diagnostics/export",
        ):
            status, _, _ = _get(base, path, follow_redirects=False)
            # The auth hook redirects to ``/login`` (302/303) for HTML
            # GETs without a session, or 401s an API call.
            assert status in (302, 303, 401), f"{path} not pin-gated (got {status})"
        # ``/api/diagnostics/test-peers`` is the POST route that returns
        # operator-visible data and performs outbound HTTP requests.
        for path in ("/api/diagnostics/test-peers", "/api/diagnostics/export"):
            post_status, _ = _post(base, path, {})
            assert post_status in (302, 303, 401), f"{path} not pin-gated (got {post_status})"
    finally:
        # Reset PIN so the fixture's teardown isn't fighting auth.
        cfg.web_pin = ""
        save_config(cfg, cfg_path)


# ---------------------------------------------------------------------------
# Save to USB storage device
# ---------------------------------------------------------------------------


def _drives() -> list:
    from openfollow.runtime.removable_media import Media

    return [
        Media("sda1", "/dev/sda1", "SanDisk Ultra", "SanDisk Ultra · FAT32 · 32 GB", None, True),
        Media(
            "sdc1",
            "/dev/sdc1",
            "WD Passport (MAC)",
            "WD Passport (MAC) · APFS · 2.0 TB",
            None,
            False,
            "APFS can't be written",
        ),
    ]


class _InlineThread:
    """The export's worker, run inside start(): a started save has finished when the POST returns."""

    def __init__(self, target, args, daemon, name) -> None:  # noqa: ANN001
        self._target, self._args = target, args

    def start(self) -> None:
        self._target(*self._args)


def _wire_drives(server, monkeypatch=None, *, write=None, build=None):  # noqa: ANN001, ANN202
    import threading
    from types import SimpleNamespace

    import openfollow.runtime.diagnostics_export as de
    from openfollow.runtime.removable_media import WriteResult

    written: list[tuple[str, str, bytes]] = []

    def _write(media_id: str, filename: str, data: bytes) -> WriteResult:
        written.append((media_id, filename, data))
        if write is not None:
            write()
        return WriteResult(filename, _drives()[0], f"Saved {filename} to SanDisk Ultra.", "It can be removed now.")

    if monkeypatch is not None:
        monkeypatch.setattr(de, "threading", SimpleNamespace(Thread=_InlineThread, Lock=threading.Lock))
    server.media_list_provider = _drives
    server.diagnostics_export = de.DiagnosticsExport(
        build or (lambda: ("ofdiag-TestSystem-20260928T101500Z.txt", "bundle")), _write
    )
    return written


def test_the_drive_list_is_every_device_and_why_one_cannot_be_written(live_server) -> None:
    server, base, _ = live_server
    _wire_drives(server)
    status, body, _ = _get(base, "/api/diagnostics/drives")
    assert (status, json.loads(body)) == (
        200,
        {
            "media": [
                {"id": "sda1", "label": "SanDisk Ultra · FAT32 · 32 GB", "writable": True, "reason": ""},
                {
                    "id": "sdc1",
                    "label": "WD Passport (MAC) · APFS · 2.0 TB",
                    "writable": False,
                    "reason": "APFS can't be written",
                },
            ]
        },
    )


@pytest.mark.parametrize("path", ["/api/diagnostics/drives", "/api/diagnostics/export"])
def test_saving_where_it_is_not_wired(live_server, path: str) -> None:
    _, base, _ = live_server
    status, body, _ = _get(base, path)
    assert (status, json.loads(body)["error"]) == (
        503,
        "Saving to a USB storage device is not available on this station.",
    )
    status, body = _post(base, "/api/diagnostics/export", {"media_id": "sda1"})
    assert (status, json.loads(body)["error"]) == (
        503,
        "Saving to a USB storage device is not available on this station.",
    )


def test_an_idle_export_has_nothing_to_say(live_server) -> None:
    server, base, _ = live_server
    _wire_drives(server)
    _, body, _ = _get(base, "/api/diagnostics/export")
    assert json.loads(body) == {
        "phase": "idle",
        "origin": "",
        "generation": 0,
        "ok": None,
        "headline": "",
        "next_step": "",
    }


def test_a_save_starts_on_the_worker_and_its_status_reads_like_the_operator_screen(live_server, monkeypatch) -> None:  # noqa: ANN001
    server, base, _ = live_server
    written = _wire_drives(server, monkeypatch)
    status, body = _post(base, "/api/diagnostics/export", {"media_id": "sda1"})
    done = {
        "phase": "done",
        "origin": "web",
        "generation": 1,
        "ok": True,
        "headline": "Saved ofdiag-TestSystem-20260928T101500Z.txt to SanDisk Ultra.",
        "next_step": "It can be removed now.",
    }
    assert (status, json.loads(body)) == (202, done)
    assert json.loads(_get(base, "/api/diagnostics/export")[1]) == done
    assert written == [("sda1", "ofdiag-TestSystem-20260928T101500Z.txt", b"bundle")]


def test_a_save_asked_for_by_number_is_found_though_another_export_started(live_server, monkeypatch) -> None:  # noqa: ANN001
    server, base, _ = live_server
    _wire_drives(server, monkeypatch)
    first = json.loads(_post(base, "/api/diagnostics/export", {"media_id": "sda1"})[1])
    server.diagnostics_export._slot.acquire()
    server.diagnostics_export._begin("Other stick", "hud")
    try:
        mine = json.loads(_get(base, f"/api/diagnostics/export?generation={first['generation']}")[1])
        current = json.loads(_get(base, "/api/diagnostics/export")[1])
    finally:
        server.diagnostics_export._finish(True, "Saved.")
    assert (mine["generation"], mine["phase"], mine["ok"]) == (1, "done", True)
    assert (current["generation"], current["phase"]) == (2, "collecting")


def test_a_running_save_says_what_it_is_doing(live_server) -> None:
    import threading

    release = threading.Event()

    def build() -> tuple[str, str]:
        release.wait(5)
        return "b.txt", "bundle"

    server, base, _ = live_server
    _wire_drives(server, build=build)
    try:
        status, body = _post(base, "/api/diagnostics/export", {"media_id": "sda1"})
        running = json.loads(_get(base, "/api/diagnostics/export")[1])
    finally:
        release.set()
        for worker in [t for t in threading.enumerate() if t.name == "DiagnosticsExport"]:
            worker.join(5)
    assert (status, json.loads(body)["phase"]) == (202, "collecting")
    assert (running["headline"], running["next_step"], running["ok"]) == (
        "Collecting diagnostics",
        "The export continues in the background.",
        None,
    )


@pytest.mark.parametrize(
    ("error", "next_step"),
    [
        (("The USB storage device is full.", ""), "Pick a USB storage device to try again."),
        (("b.txt was written, but it could not be unmounted.", "Wait before removing it."), "Wait before removing it."),
    ],
    ids=["retry", "its-own-next-step"],
)
def test_a_failed_save_reads_like_the_operator_screen(live_server, monkeypatch, error, next_step: str) -> None:  # noqa: ANN001
    from openfollow.runtime.removable_media import MediaError

    def _fail() -> None:
        raise MediaError(error[0], action=error[1])

    server, base, _ = live_server
    _wire_drives(server, monkeypatch, write=_fail)
    status, body = _post(base, "/api/diagnostics/export", {"media_id": "sda1"})
    result = json.loads(body)
    assert (status, result["ok"], result["headline"], result["next_step"]) == (202, False, error[0], next_step)


@pytest.mark.parametrize(
    ("media_id", "error"),
    [
        ("sdz9", "That USB storage device is no longer attached."),
        ("/dev/sda1", "That USB storage device is no longer attached."),
        ("sdc1", "WD Passport (MAC) can't be written: APFS can't be written."),
    ],
    ids=["unknown-id", "a-path", "not-writable"],
)
def test_a_save_accepts_only_a_listed_writable_device(live_server, monkeypatch, media_id: str, error: str) -> None:  # noqa: ANN001
    server, base, _ = live_server
    written = _wire_drives(server, monkeypatch)
    got, body = _post(base, "/api/diagnostics/export", {"media_id": media_id})
    assert (got, json.loads(body)["error"], written) == (400, error, [])


@pytest.mark.parametrize(
    ("listed", "error", "action"),
    [
        ([], "No USB storage device is attached.", "Plug one in, then save again."),
        ("unwritable", "None of the attached USB storage devices can be written.", "The list says why for each one."),
        ("all", "No USB storage device is picked.", "Pick one, then save again."),
    ],
    ids=["none-attached", "none-writable", "none-picked"],
)
def test_a_save_with_nothing_picked_says_why(live_server, monkeypatch, listed, error: str, action: str) -> None:  # noqa: ANN001
    server, base, _ = live_server
    written = _wire_drives(server, monkeypatch)
    drives = _drives()
    server.media_list_provider = lambda: (
        [d for d in drives if not d.writable] if listed == "unwritable" else drives if listed == "all" else []
    )
    status, body = _post(base, "/api/diagnostics/export", {"media_id": ""})
    assert (status, json.loads(body), written) == (400, {"error": error, "action": action}, [])


def test_a_save_while_another_export_runs(live_server) -> None:
    server, base, _ = live_server
    _wire_drives(server)
    server.diagnostics_export._slot.acquire()
    try:
        status, body = _post(base, "/api/diagnostics/export", {"media_id": "sda1"})
    finally:
        server.diagnostics_export._slot.release()
    assert (status, json.loads(body)) == (
        409,
        {"error": "Another diagnostics export is still running.", "action": "Wait for it to finish, then save again."},
    )


def test_the_page_offers_save_to_a_usb_storage_device_as_a_dialog(live_server) -> None:
    _, base, _ = live_server
    _, body, _ = _get(base, "/")
    tools = body[body.index("Bundle &amp; tools") :]
    tools = tools[: tools.index("</div>")]
    assert '<button type="button" class="secondary" onclick="openfollowSaveToDrive()">' in tools
    assert "Save to USB storage device" in tools


def _save_dialog_js() -> str:
    base = (Path(__file__).resolve().parent.parent / "openfollow" / "web" / "templates" / "base.tpl").read_text()
    start = base.index("let _driveExportLeft = 0;")
    return base[start : base.index("function _driveExportResult(status)", start) + 800]


def test_the_save_dialog_bounds_every_request_and_reports_refusals_like_any_failed_save() -> None:
    js = _save_dialog_js()
    # One bounded fetch for every request: a station that stops answering never strands the dialog.
    assert "new AbortController()" in js and "ctrl.abort(), 8000" in js
    assert js.count("fetch(") == 1
    # A refusal reads as every other failed save does, on the dialog's card or, before it opens, the section.
    assert "saveError.show(card, saveError.fromText(got.res.status, got.text), 'Not saved.')" in js
    assert "saveError.show(box, saveError.fromText(got.res.status, got.text), 'Not saved.')" in js


def test_the_save_dialog_follows_its_own_export_with_a_polite_progress_line() -> None:
    js = _save_dialog_js()
    assert 'id="drive-export-line" role="status" aria-live="polite" tabindex="-1"' in js
    assert "'/api/diagnostics/export?generation=' + status.generation" in js
    # Closing while it runs remembers the export, so the button reopens it.
    assert "if (polling) _driveExportLeft = status.generation;" in js


def test_the_save_dialog_picks_from_radio_rows_that_say_why_one_is_unavailable() -> None:
    js = _save_dialog_js()
    assert 'class="tier-list" role="radiogroup" aria-label="USB storage device"' in js
    assert "input.disabled = !m.writable;" in js and "why.textContent = m.reason;" in js
