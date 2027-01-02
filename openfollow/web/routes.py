# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Bottle routes for configuration web UI: HTML pages, JSON API, config helpers."""

from __future__ import annotations

import base64
import binascii
import collections
import contextlib
import copy
import functools
import hashlib
import hmac
import html as html_mod
import importlib.util
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableSequence, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import quote, urlsplit

from bottle import Bottle, HTTPResponse, abort, request, response, static_file, template

import openfollow

# Bottle 0.13.4 decodes URL-form bodies as Latin-1; browsers POST UTF-8.
# Side-effect import rebinds ``bottle.urlunquote`` to UTF-8 so non-ASCII
# form values round-trip. Bottle resolves ``urlunquote`` lazily per call,
# so the rebind only needs to land at module-load time.
import openfollow.web._bottle_charset_fix  # noqa: F401

if TYPE_CHECKING:
    from openfollow.osc.template import UnresolvedPlaceholder, UnresolvedReason
    from openfollow.video.inputs._base import VideoInputBase
    from openfollow.web.discovery import PeerInfo
    from openfollow.web.server import ConfigWebServer

from openfollow import config_restore, kiosk_display, optional_packages, platform_support, restore_hold
from openfollow.ascii_spelling import ascii_spelling
from openfollow.axes import AxisMap
from openfollow.button_names import ButtonNameStyle, name_style
from openfollow.configuration import (
    _DEFAULT_PSN_MCAST_IP,
    CALIBRATION_CORNERS,
    CALIBRATION_MODES,
    CONTROLLER_BINDING_FIELDS,
    DEFAULT_UPDATE_SERVICE_NAME,
    FEATURE_KEYS,
    MARK_KINDS,
    MARK_REACH_M,
    MARKER_TOKEN_ALL,
    MAX_CALIBRATION_MARKS,
    MAX_PATH_POINTS,
    MAX_PATHS,
    MOUSE3D_AXES,
    MOUSE3D_BUTTON_FIELDS,
    NETWORK_MODE_SIMPLE,
    NETWORK_MODES,
    OFFERED_FEATURES,
    ORIENTATION_FIELDS,
    OUTPUT_AXES_FIELDS,
    OUTPUT_SMOOTHING_MAX_MS,
    PLANE_PIN_FIELDS,
    PREDICTION_HORIZON_MAX_MS,
    PREDICTION_RETURN_MAX_MS,
    PREDICTION_REVERSALS,
    PSN_AXES_FIELDS,
    SUGGESTED_PREDICTION_PROFILES,
    VALID_BUTTON_NAMES,
    AppConfig,
    CalibrationMarkConfig,
    CameraConfig,
    ConfigFileEmptyError,
    ConfigFileUnreadableError,
    DetectionMaskConfig,
    OscDestinationConfig,
    OscTransmitterConfig,
    PathConfig,
    TriggerZoneConfig,
    _coerce_axes,
    _coerce_marker_tokens,
    _new_uuid_hex,
    apply_renamed_marker_keys,
    calibration_mark_drops,
    coerce_marker_prediction_profiles,
    coerce_orientations,
    config_file_health,
    config_problem_kind,
    config_problem_words,
    config_write_lock,
    effective_lens,
    enforce_network_mode,
    feature_gated,
    feature_on,
    is_ipv4_literal,
    load_config_for_save,
    marker_id_list,
    migrate_speed_defaults,
    migrate_suggested_profiles,
    migrate_ui_keys,
    migrate_zone_keys,
    park_changes_applied,
    parked_within,
    parse_prediction_profile,
    path_name_from,
    plane_pin_key,
    plane_pins,
    profiles_applied,
    reconcile_simple_corners,
    save_config,
    stage_config,
    viewed_with_controlled,
    with_former_zone_keys,
)
from openfollow.diagnostics_archive import build_zip
from openfollow.input.midi import bound_identifiers, keep_units
from openfollow.input.mouse3d_status import status_key
from openfollow.lens_model import pull_back_to_valid

# Module-level so handler closures resolve ``save_catalog`` from this
# namespace at call time (tests monkeypatch it for persist-failure paths).
from openfollow.marker_catalog import derive_station_name, save_catalog
from openfollow.marker_limits import MAX_MARKER_ID, MAX_REACH_M
from openfollow.net_egress import LOOPBACK_ONLY
from openfollow.net_utils import (
    HOST_RESOLVER,
    IPV4_RESOLVER,
    BoundedResolver,
    get_local_ipv4_addresses,
    is_private_peer_ip,
    multicast_ipv4,
    serves_every_interface,
)
from openfollow.network.adapter import (
    LOOPBACK_NAMES,
    VLAN_UNSUPPORTED_MESSAGE,
    ApplyResult,
    Ipv4Config,
    Ipv4Method,
)
from openfollow.network.validate import (
    VLAN_ID_RANGE_MESSAGE,
    describe_applied,
    describe_renewed,
    parse_prefix,
    parse_vlan_id,
    validate_apply,
    validate_vlan_create,
    vlan_interface_name,
)
from openfollow.palette import AUTO_PICK_ORDER
from openfollow.picture_orientation import (
    DEFAULT_ORIENTATION,
    ORIENTATION_VALUES,
    PICTURE_ORIENTATIONS,
    flips_between,
)
from openfollow.privilege import settings_backup
from openfollow.privilege.camera_config import AUTOMATIC
from openfollow.recording import store as recording_store
from openfollow.recording.service import RecordingRefused
from openfollow.runtime import free_memory, station_power
from openfollow.runtime.diagnostics_export import WEB, ExportStatus, status_lines
from openfollow.runtime.latency_probe import MEDIA_GALLERY, LatencyFailure
from openfollow.runtime.time_sync import is_plausible_epoch
from openfollow.scene.edge_snap import LumaBand, NearEdge
from openfollow.station_fqdn import canonical_host, fqdn_problem
from openfollow.surface_lock import SOURCE_API, SOURCE_WEB, SurfaceLock
from openfollow.templates import (
    TEMPLATE_FILE_SUFFIX,
    TEMPLATE_LEGACY_SUFFIX,
    TEMPLATE_READ_SUFFIXES,
    TemplateValidationError,
)
from openfollow.templates import (
    VALID_TYPES as TEMPLATE_VALID_TYPES,
)
from openfollow.templates.bootstrap import seed_system_templates
from openfollow.templates.loader import (
    LoadedTemplate,
    find_template,
    list_templates,
    list_templates_by_type,
    parse_envelope,
)
from openfollow.templates.writer import (
    TemplateWriteError,
    delete_user_template,
    write_user_template,
)
from openfollow.units import UnitSystem, format_length, format_speed, parse_length, parse_speed
from openfollow.web import diagnostics, lens_calibrations, peer_auth, storage_devices
from openfollow.web._md import PLATFORMS, render_help_doc, render_help_markdown, station_platform
from openfollow.web.bindings import CONTROLLER_SECTIONS, check_binding, osc_row_overlap, osc_trigger_overlap
from openfollow.web.button_icons import button_html
from openfollow.web.config_cache import ParsedConfigCache
from openfollow.web.discovery import clean_peer_name
from openfollow.web.embedded_browser import is_embedded_browser
from openfollow.web.keyboard_layout_view import build_keyboard_layout_view, station_catalog, variant_options
from openfollow.web.latency_view import latency_dialog_view, latency_row_view, latency_unavailable
from openfollow.web.live_alerts import diagnostics_alerts
from openfollow.web.login_throttle import LoginThrottle
from openfollow.web.peer_reachability import PeerReachability, PeerRow
from openfollow.web.recording_view import (
    RECORDING_OFF,
    RecordingControl,
    recorder_state,
    recorder_view,
    recordings_view,
    rows_key,
)
from openfollow.web.whats_new import load_backup_note, load_whats_new
from openfollow.zones.faults import zone_faults, zone_in_use, zone_usage

logger = logging.getLogger(__name__)


@dataclass
class _UserTemplateView:
    """Per-row shape for the user-templates dropdown in the OSC bindings partial.

    ``select_value`` is the stable key the dropdown emits. For user
    templates it's ``file:<filename>``: file-based templates don't enforce
    id uniqueness across files (copying/syncing can duplicate ids), so
    ``file:<filename>`` (filesystem-unique within ``user/``) identifies one
    row regardless of envelope id."""

    id: str
    name: str
    address: str
    args: list[str]
    select_value: str = ""


def _templates_root(server: ConfigWebServer) -> Path:
    """Resolve the on-disk templates folder.

    Lives next to ``config.toml`` so the operator's templates travel
    with their config when they back up / clone an install. The folder
    is created lazily by the writer and the bootstrap; the loader
    tolerates a missing folder (returns an empty list).
    """
    return Path(server.config_path).parent / "templates"


def _is_safe_template_filename(filename: str) -> bool:
    """Reject unsafe basenames; require a recognised template suffix.

    A basename safety guard, not a shape validator: it rejects path
    separators, control chars, dotfiles, and ``..`` traversal, and
    requires the canonical ``.oftemplate`` suffix. The legacy
    ``.openfollowtemplate`` suffix is still accepted so a file written by
    an earlier build stays applyable / deletable / exportable. It does
    **not** enforce the ``<type>.<slug>`` convention – a caller relying on
    that shape must check it itself. Defends against path traversal in
    route-facing inputs independent of Bottle's single-segment routing.
    """
    if not filename or "/" in filename or "\\" in filename:
        return False
    # Reject NUL and any control char (< 0x20): a future caller that passes the
    # name straight to open() would otherwise hit an uncaught ValueError on NUL.
    if any(ord(c) < 0x20 for c in filename):
        return False
    if filename in (".", "..") or filename.startswith("."):
        return False
    if not filename.endswith(TEMPLATE_READ_SUFFIXES):
        return False
    # Reject ``..`` substring; the legal single-dot separators
    # (``osc_output.my-cue.oftemplate``) still pass.
    return ".." not in filename


def _safe_content_disposition_name(name: str, *, allow_dot: bool = False) -> str:
    """Sanitise a name for the quoted ``Content-Disposition`` filename value.

    Spells the name in ASCII, then maps anything outside ``[A-Za-z0-9_-]`` (plus ``.`` when ``allow_dot`` so a
    file extension survives) to ``-``, so a stray quote / CR-LF can't break out
    of the header. Shared by the template and config export routes.
    """
    pattern = r"[^A-Za-z0-9._-]" if allow_dot else r"[^A-Za-z0-9_-]"
    return re.sub(pattern, "-", ascii_spelling(name))


# Serializes read-modify-write transactions against the on-disk config.
# Process-wide lock; threaded WSGI handlers and the marker-catalog sync
# receiver's selection prune mutually exclude. On-screen-menu writers do
# NOT take this lock. Each mutating handler wraps its load→save in it.
_config_write_lock = config_write_lock


# ---------------------------------------------------------------------------
# Config Section Helpers
# ---------------------------------------------------------------------------

VALID_SECTIONS = {
    "general",
    "psn",
    "video_source",
    "camera",
    "grid",
    "movement",
    "marker",
    "controller",
    "gamepad",
    "keyboard",
    "mouse",
    "mouse3d",
    "osc",
    "operator_messages",
    "touch_remote",
    "detection",
    "otp_output",
    "rttrpm_output",
    "trigger_zones",
    "paths",
    "osc_bindings",
    "osc_destinations",
    "interface_assignment",
}
_WEB_STATIC_DIR = Path(__file__).with_name("static")


def _compute_asset_version() -> str:
    """Content fingerprint of the bundled static dir.

    A short hash over every static file's path + bytes, so the token changes
    whenever any asset changes (a dev edit picked up on the next server
    start, a release that ships new bytes) and stays put otherwise. Falls
    back to the build identity when the dir holds no files (a non-standard
    install), so the token is never empty.
    """
    digest = hashlib.sha256()
    files = sorted(p for p in _WEB_STATIC_DIR.rglob("*") if p.is_file())
    for path in files:
        digest.update(path.relative_to(_WEB_STATIC_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    if files:
        return digest.hexdigest()[:12]
    return openfollow.__commit__ or openfollow.__version__


@lru_cache(maxsize=1)
def asset_version() -> str:
    """Cache-bust token for bundled static assets, computed once per process.

    Referenced by ``base.tpl`` as ``?v=<token>`` on every asset URL; paired
    with the ``immutable`` cache headers on the ``/assets`` route so a new
    build always refetches while an unchanged one stays cached.
    """
    return _compute_asset_version()


def _script_safe_json(obj: Any) -> str:
    """``json.dumps`` escaped for embedding as raw JS inside a ``<script>``.

    ``json.dumps`` does not escape ``<``, ``>`` or ``&``, so a user-controlled
    string (e.g. an OSC destination name containing ``</script>``) embedded via
    ``{{!...}}`` could close the script element and inject markup. Escaping
    those to ``\\uXXXX`` keeps the value a valid JS string while making the
    breakout impossible; the U+2028/U+2029 line separators are escaped too
    since they terminate JS string literals on older engines.
    """
    return (
        json.dumps(obj, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def osc_destinations_client_list(config: AppConfig) -> list[dict[str, Any]]:
    """Client-facing OSC destination list (id + label + endpoint).

    The single source of truth for the zone editor's destination dropdown,
    served both at initial render (``osc_destinations_script_json``) and on the
    ``/api/zones`` poll so the dropdown follows add/rename/delete without a full
    page reload.
    """
    return [
        {
            "id": d.id,
            "name": d.name,
            "host": d.host,
            "port": d.port,
            "protocol": d.protocol,
            "framing": d.framing,
        }
        for d in config.osc_destinations.destinations
    ]


def osc_destinations_script_json(config: AppConfig) -> str:
    """OSC destinations as ``<script>``-safe JSON for the zone editor's initial render."""
    return _script_safe_json(osc_destinations_client_list(config))


# Help docs served as rendered HTML by ``/help/<id>.html``. A help id is a
# lowercase slug (no dots/slashes/``..``) so it can't escape ``_WEB_HELP_DIR``.
_WEB_HELP_DIR = Path(__file__).with_name("help")
_PUBLIC_HELP_PATHS = frozenset({"/help/desktop.html", "/help/kiosk-display.html", "/help/system-permissions.html"})
_HELP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.@-]+$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Wording for the empty option in an interface picker, keyed by ``?blank=``.
# Allow-listed rather than interpolated: the label is rendered into HTML.
# "auto" = nothing to fall back to (the station picker itself); "station" =
# an empty pin follows ``psn_source_iface`` (every per-plane picker).
# Longest interface name the kernel hands out (IFNAMSIZ - 1). A POST is not
# bound by it, and a rejected name is echoed back to the operator.
_IFNAME_MAX = 15

_BLANK_IFACE_LABELS = {kind: f"-- {label} --" for kind, label in diagnostics.BLANK_PIN_LABELS.items()}

_SECTION_CONFIG_ATTRS = {
    "camera": "camera",
    "paths": "paths",
    "grid": "grid",
    "movement": "marker",
    "marker": "marker",
    "controller": "controller",
    "gamepad": "controller",
    "keyboard": "controller",
    "mouse": "controller",
    "mouse3d": "mouse3d",
    "osc": "osc",
    "operator_messages": "operator_messages",
    "touch_remote": "touch_remote",
    "detection": "detection",
    "otp_output": "otp_output",
    "rttrpm_output": "rttrpm_output",
    "trigger_zones": "trigger_zones",
}
_BINDING_FIELDS_BY_ATTR = {"controller": CONTROLLER_BINDING_FIELDS, "mouse3d": MOUSE3D_BUTTON_FIELDS}


# Cap on an uploaded .deb (the bundled-venv package is ~100s of MB).
_MAX_UPLOAD_BYTES = 512 * 1024 * 1024

# Cap on an uploaded .oftemplate. Templates are a few KB of JSON; 1 MiB is a
# generous ceiling that still refuses a junk payload before it's read.
_MAX_TEMPLATE_UPLOAD_BYTES = 1024 * 1024


def _stream_to_file(src: Any, dest_path: str, total: int, *, chunk: int = 1024 * 1024) -> None:
    """Stream exactly ``total`` bytes from ``src`` (the WSGI input) to ``dest_path``.

    Reading the raw body directly avoids Bottle's multipart ``disk_limit``.
    Bounded by ``total`` so a read never runs past the request body.
    """
    remaining = total
    # Owner-only perms (0600), matching the hardened GitHub-download path –
    # the staged .deb must not be world-readable in shared /tmp.
    fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        while remaining > 0:
            data = src.read(min(chunk, remaining))
            if not data:
                break
            out.write(data)
            remaining -= len(data)
    if remaining > 0:
        raise RuntimeError("Upload truncated – the connection closed before all data arrived.")


def _discard_staged(staged_path: str | None) -> None:
    """Best-effort removal of a staged upload bundle + its extract dir after a failure."""
    if not staged_path:
        return
    # Reuse the downloader's cleanup so the two paths can't drift (it also drops a
    # stray ``.part``, a harmless no-op for the upload path).
    from openfollow.runtime.deb_update import _remove_staged

    _remove_staged(staged_path)


def _get_local_ips() -> list[str]:
    """Return sorted list of non-loopback local IPv4 addresses."""
    return sorted(ip for ip in get_local_ipv4_addresses() if ip and not ip.startswith("127.") and ip != "localhost")


def _client_address() -> str:
    """The connection's peer address; ``request.remote_addr`` would trust a client-set X-Forwarded-For."""
    return str(request.environ.get("REMOTE_ADDR") or "").strip()


# A clock report is one short number; anything longer is not one.
_CLOCK_REPORT_MAX_BYTES = 256


def _is_on_device_request() -> bool:
    """True when the request came from the Operator Screen's embedded browser."""
    return is_embedded_browser(_client_address(), str(request.environ.get("HTTP_USER_AGENT") or ""))


# CSRF / DNS-rebind defence. State-changing methods only –
# safe methods carry no side effects.
_SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})


def _allowed_request_hosts(fqdn: str = "") -> set[str]:
    """Host names this device legitimately answers to: loopback, its own LAN
    IPs, its (mDNS) hostname and the FQDN configured for it. A state-changing
    request whose ``Origin`` names anything else is a cross-origin / DNS-rebound forgery."""
    hosts = {"127.0.0.1", "::1", "localhost"}
    hosts.update(_get_local_ips())
    host = socket.gethostname().strip().lower()
    if host:
        hosts.add(host)
        hosts.add(f"{host}.local")
    if fqdn:
        hosts.add(canonical_host(fqdn))
    return hosts


# Named in the refusal; as a host it matches none. Browsers send ``Origin: null`` for a sandboxed
# frame or a local file, never for this station's own pages.
_OPAQUE_ORIGIN = "a page without an address"


def _request_origin_host() -> str | None:
    """Lower-cased hostname from the request's ``Origin`` (preferred) or
    ``Referer`` header, or ``None`` when neither is present/parseable. Port
    and IPv6 brackets are stripped by ``urlsplit().hostname``. ``Origin: null``
    is an origin like any other foreign one, not a missing header."""
    raw = (request.headers.get("Origin") or request.headers.get("Referer") or "").strip()
    if not raw:
        return None
    if raw.lower() == "null":
        return _OPAQUE_ORIGIN
    try:
        return urlsplit(raw).hostname
    except ValueError:
        return None


@dataclass(frozen=True)
class HostRefusal:
    """A name this station refuses changes through, and the address to use instead."""

    host: str
    address: str | None
    href: str | None

    @property
    def message(self) -> str:
        return f"This station does not accept changes made through {self.host}."

    @property
    def action(self) -> str:
        return f"Open it by its IP address: {self.address}" if self.address else "Open it by its IP address."


def _connection_address() -> str | None:
    """The station address this request's connection arrived on; ``None`` for loopback."""
    try:
        addr = ipaddress.ip_address(str(request.environ.get("SERVER_ADDR") or ""))
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    # Loopback means a proxy on this box; its address is no use to the browser.
    if addr.is_loopback or addr.is_unspecified:
        return None
    return str(addr)


def _host_refusal(host: str | None, fqdn: str = "") -> HostRefusal | None:
    """Why a change through ``host`` would be refused, or ``None`` when it is accepted."""
    if host is None or canonical_host(host) in _allowed_request_hosts(fqdn):
        return None
    address = _connection_address()
    href = _station_url(address) if address is not None else None
    return HostRefusal(host=host, address=address, href=href)


def _station_url(address: str) -> str:
    """This station's UI at ``address``, on the scheme and port this connection reached."""
    port = str(request.environ.get("SERVER_PORT") or "80")
    netloc = f"[{address}]" if ":" in address else address
    return f"http://{netloc}{'' if port == '80' else ':' + port}/"


def _redirect(location: str) -> NoReturn:
    """A 303 to ``location`` as given. Bottle's ``redirect`` resolves it against
    ``request.url``, which takes the host and scheme from client-set X-Forwarded-* headers."""
    raise HTTPResponse(status=303, headers={"Location": location})


def _platform_context(cfg: AppConfig, server: ConfigWebServer | None = None) -> dict[str, Any]:
    """The boxes every page shows between its navigation and its panels: display, platform, system permissions."""
    return {
        "kiosk_warning": kiosk_display.current(),
        "platform_warning": platform_support.current() if platform_support.warning_shown(cfg) else None,
        "privilege_warning": server.get_privilege_warning() if server is not None else None,
    }


def _page_host_context(cfg: AppConfig, server: ConfigWebServer | None = None) -> dict[str, Any]:
    """base.tpl's boxes: a page opened through a name its saves will be refused on, an unsupported platform."""
    raw = (request.get_header("Host") or "").strip()
    try:
        host = urlsplit(f"//{raw}").hostname if raw else None
    except ValueError:
        host = None
    return {"host_refusal": _host_refusal(host, cfg.station_fqdn), **_platform_context(cfg, server)}


def _is_navigation() -> bool:
    """A plain form post the browser will show as a page, not a script's request."""
    if request.get_header("HX-Request"):
        return False
    mode = request.get_header("Sec-Fetch-Mode")
    if mode is not None:
        return str(mode) == "navigate"
    return "text/html" in str(request.get_header("Accept") or "")


def _cancel_button_label(cfg: AppConfig) -> str:
    """Return the gamepad button bound to cancel, as HTML for the footer hint.

    Names ``controller.btn_menu_cancel`` (default ``"B"``) in the station's
    button names; falls back to ``"Cancel"`` when the binding is cleared so the
    hint stays non-empty.
    """
    button = (cfg.controller.btn_menu_cancel or "").strip()
    return button_html(button, name_style(cfg.controller.button_name_style), short=True) if button else "Cancel"


def _get_detection_missing_deps(config: AppConfig | None = None) -> list[str]:
    """Return missing pip packages for person detection (empty if all present).

    Reports ``opencv-python`` and ``onnxruntime`` when absent. ``config`` is
    accepted but not required.
    """
    try:
        from openfollow.video.detection import check_detection_dependencies

        detection_cfg = config.detection if config is not None else None
        return check_detection_dependencies(detection_cfg)
    except ModuleNotFoundError as exc:
        # Map known module to pip name (cv2 → opencv-python); else surface
        # the actual module name so the banner names the right package.
        logger.info(
            "Detection dependency probe failed (missing module %s)",
            exc.name,
            exc_info=True,
        )
        if exc.name == "cv2":
            return ["opencv-python"]
        return [exc.name or "detection dependencies unavailable"]
    except Exception:
        # Unexpected failure – don't misattribute to opencv-python; log
        # and surface a generic message.
        logger.warning(
            "Detection dependency probe failed unexpectedly",
            exc_info=True,
        )
        return ["detection dependencies unavailable"]


# Each detection extra's presence indicator: the package whose import signals
# the extra is installed. ``onnxruntime`` defines the (only) detection backend;
# ``opencv-python`` is a shared dependency, not a reliable gate. ``ultralytics``
# is the optional model-export toolchain (pulls torch; workstation-only). Both
# are installed via ``install-detection.sh``; these gate model select + export.
_DETECTION_EXTRA_INDICATOR: dict[str, str] = {
    "detection": "onnxruntime",
    "export": "ultralytics",
}


def _get_detection_extras_status() -> dict[str, bool]:
    """Map each detection extra to whether its primary backend is installed.

    Gates the model dropdown (``detection``) and the Download action
    (``export``). ``find_spec`` is cheap (no import) so it runs uncached.
    """
    return {extra: importlib.util.find_spec(pkg) is not None for extra, pkg in _DETECTION_EXTRA_INDICATOR.items()}


# Friendly ``(value, label)`` names for the well-known YOLO lineup. All
# models are ONNX. The catalogue only supplies labels and ordering – whether
# an entry is *selectable* is decided per-render by what's actually on disk
# (see ``_available_models``).
_DETECTION_MODEL_CATALOGUE: tuple[tuple[str, str], ...] = (
    ("yolov8n.onnx", "YOLOv8 Nano ONNX"),
    ("yolov8s.onnx", "YOLOv8 Small ONNX"),
    ("yolov8m.onnx", "YOLOv8 Medium ONNX"),
    ("yolov8l.onnx", "YOLOv8 Large ONNX"),
    ("yolov8x.onnx", "YOLOv8 XLarge ONNX"),
    ("yolo11n.onnx", "YOLO11 Nano ONNX"),
    ("yolo11s.onnx", "YOLO11 Small ONNX"),
    ("yolo11m.onnx", "YOLO11 Medium ONNX"),
    ("yolo11l.onnx", "YOLO11 Large ONNX"),
    ("yolo11x.onnx", "YOLO11 XLarge ONNX"),
    ("yolo12n.onnx", "YOLO12 Nano ONNX"),
    ("yolo12s.onnx", "YOLO12 Small ONNX"),
    ("yolo12m.onnx", "YOLO12 Medium ONNX"),
    ("yolo12l.onnx", "YOLO12 Large ONNX"),
    ("yolo12x.onnx", "YOLO12 XLarge ONNX"),
    ("yolo26n.onnx", "YOLO26 Nano ONNX"),
    ("yolo26s.onnx", "YOLO26 Small ONNX"),
    ("yolo26m.onnx", "YOLO26 Medium ONNX"),
    ("yolo26l.onnx", "YOLO26 Large ONNX"),
    ("yolo26x.onnx", "YOLO26 XLarge ONNX"),
)

# The quality tiers shown as the primary model picker. Each is a YOLO26 size,
# pre-shipped with the app, abstracted to a plain speed↔accuracy label so a
# non-technical operator picks a quality level rather than a model filename.
# Ordered fastest→most-accurate.
_DETECTION_TIERS: tuple[tuple[str, str, str], ...] = (
    ("yolo26n.onnx", "Fastest", "Lowest compute, best for a Pi"),
    ("yolo26s.onnx", "Fast", "Light, quick on modest hardware"),
    ("yolo26m.onnx", "Balanced", "Good accuracy and speed"),
    ("yolo26l.onnx", "Accurate", "Sharper, needs a workstation"),
    ("yolo26x.onnx", "Most Accurate", "Best accuracy, heaviest compute"),
)


def _detection_tiers(extras: dict[str, bool], *, storage_path: str = "") -> list[dict[str, Any]]:
    """Return the quality tiers for the picker: name, model, blurb, availability.

    A tier is ``available`` only when the ``detection`` (onnxruntime) extra is
    installed AND its ``.onnx`` is on disk – tiers not pre-shipped on this
    platform (Large / XLarge on a Pi) render disabled with a download hint.
    """
    onnx_installed = extras.get("detection", False)
    on_disk = _discover_storage_models(storage_path)
    return [
        {
            "model": model,
            "label": label,
            "blurb": blurb,
            "available": onnx_installed and model in on_disk,
        }
        for model, label, blurb in _DETECTION_TIERS
    ]


def _resolved_models_dir(storage_path: str) -> Path:
    """The ``<storage>/models`` directory the runtime loads from.

    Storage always resolves to an absolute path (NVMe when mounted, else a
    ``yolo`` folder under the working dir – see ``resolve_detection_storage_path``),
    so this is always a concrete path even on a unit without an NVMe.
    """
    from openfollow.video.detection import resolve_detection_storage_path

    return Path(resolve_detection_storage_path(storage_path)).expanduser() / "models"


def _discover_storage_models(storage_path: str) -> set[str]:
    """Return ``.onnx`` filenames present in ``<storage>/models``.

    An absent / empty / unreadable directory yields an empty set, so every
    catalogue entry renders unavailable (nothing on disk to load).
    """
    models_dir = _resolved_models_dir(storage_path)
    try:
        return {p.name for p in models_dir.iterdir() if p.is_file() and p.suffix.lower() == ".onnx"}
    except OSError:
        return set()


def _detection_installed_models(storage_path: str) -> list[dict[str, Any]]:
    """``{name, size_bytes, size_h}`` for each ``.onnx`` in ``<storage>/models``.

    Drives the deletable "Installed models" list, sorted by filename. A missing
    or unreadable directory yields an empty list.
    """
    models_dir = _resolved_models_dir(storage_path)
    out: list[dict[str, Any]] = []
    try:
        entries = sorted(models_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return out
    for p in entries:
        if p.is_file() and p.suffix.lower() == ".onnx":
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            out.append({"name": p.name, "size_bytes": size, "size_h": f"{size / (1024**2):.1f} MiB"})
    return out


def _format_gib(num_bytes: int | None) -> str:
    """Human GiB string for a byte count, or ``"?"`` when unknown."""
    if num_bytes is None:
        return "?"
    return f"{num_bytes / (1024**3):.1f} GiB"


def _detection_storage_info(storage_path: str) -> dict[str, Any]:
    """Resolved models path + free / total space on its filesystem.

    Walks to the nearest existing ancestor so a not-yet-created storage dir
    still reports its filesystem's space (no directory is created here – render
    stays side-effect-free). ``free_bytes`` / ``total_bytes`` are ``None`` when
    the filesystem can't be stat'd; ``free_h`` / ``total_h`` are the matching
    human strings for the template.
    """
    import shutil

    models_dir = _resolved_models_dir(storage_path)
    probe = models_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free_bytes: int | None = None
    total_bytes: int | None = None
    try:
        usage = shutil.disk_usage(str(probe))
        free_bytes, total_bytes = usage.free, usage.total
    except OSError:
        pass
    return {
        "path": str(models_dir),
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "free_h": _format_gib(free_bytes),
        "total_h": _format_gib(total_bytes),
    }


def _available_models(
    extras: dict[str, bool],
    saved_value: str,
    *,
    storage_path: str = "",
) -> list[tuple[str, str, bool]]:
    """Return ``(value, label, available)`` for every selectable model.

    The catalogue supplies friendly labels for the known YOLO lineup; any
    other ``.onnx`` file present in ``<storage_path>/models`` is surfaced by
    filename. ``available`` is True only when the ``detection`` (onnxruntime)
    extra is installed AND the file is on disk – a model that isn't present
    can't be loaded, so it renders disabled with an "(unavailable)" suffix.
    A ``saved_value`` that is neither catalogued nor on disk is preserved as a
    leading entry so saving the form doesn't overwrite a hand-edited value.
    """
    onnx_installed = extras.get("detection", False)
    on_disk = _discover_storage_models(storage_path)

    def available(value: str) -> bool:
        return onnx_installed and value in on_disk

    results: list[tuple[str, str, bool]] = []
    seen: set[str] = set()

    catalogue_values = {value for value, _ in _DETECTION_MODEL_CATALOGUE}
    if saved_value and saved_value not in catalogue_values and saved_value not in on_disk:
        results.append((saved_value, saved_value, available(saved_value)))
        seen.add(saved_value)

    for value, label in _DETECTION_MODEL_CATALOGUE:
        results.append((value, label, available(value)))
        seen.add(value)

    if on_disk:
        for value in sorted(on_disk):
            if value not in seen:
                results.append((value, value, available(value)))
                seen.add(value)

    return results


# Export subprocess stdout/stderr drains through a bounded deque so a long
# run can't OOM the web process and the OS pipe buffer can't fill and deadlock
# the child. Full log remains in journalctl.
_SUBPROCESS_TAIL_LINES = 40

# Trailing lines in the condensed warning log on non-zero exit. Kept small to
# fit one ``logger.warning`` line; the full tail is attached to the status slot
# for the UI's ``<pre>`` block.
_INSTALL_TAIL_VISIBLE_LINES = 4

# Model export downloads the YOLO weights then runs the torch→ONNX export, so
# it gets generous headroom.
_EXPORT_JOB_TIMEOUT_S = 1800

# Opset bounds for the model-export action. 7 is the floor the YOLO exporters
# accept; the upper bound tracks onnxruntime's supported range with headroom.
_EXPORT_OPSET_MIN = 7
_EXPORT_OPSET_MAX = 22
_EXPORT_OPSET_DEFAULT = 17


def _catalogue_model_values() -> frozenset[str]:
    """The ``.onnx`` filenames the export action will accept (allowlist)."""
    return frozenset(value for value, _label in _DETECTION_MODEL_CATALOGUE)


def _export_tools_available() -> bool:
    """True when the optional ``export`` extra (ultralytics) is importable."""
    return importlib.util.find_spec("ultralytics") is not None


# The model-export script shipped in the .deb / image (build-deb.sh installs it).
# Lets export work on a built appliance, not only a source checkout.
_PACKAGED_EXPORT_SCRIPT = Path("/usr/share/openfollow/scripts/export_onnx.py")


def _detection_export_script() -> Path | None:
    """Path to ``export_onnx.py``, or ``None`` if it isn't reachable.

    Resolves from a source checkout (``<repo>/scripts/export_onnx.py``, found via
    a ``pyproject.toml`` ancestor walk) or the packaged appliance location
    (``/usr/share/openfollow/scripts/export_onnx.py``).
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            candidate = parent / "scripts" / "export_onnx.py"
            if candidate.is_file():
                return candidate
            break
    if _PACKAGED_EXPORT_SCRIPT.is_file():
        return _PACKAGED_EXPORT_SCRIPT
    return None


def _build_export_argv(pt_model: str, imgsz: int, opset: int, models_dir: Path) -> list[str] | None:
    """Build the model-export subprocess argv, or ``None`` if export can't run.

    In a frozen bundle ``sys.executable`` is the app itself (not a Python
    interpreter) and ``export_onnx.py`` isn't on disk, so re-exec the app in
    export mode: the bundle launcher routes a leading ``--export`` to
    ``export_onnx``. From a source checkout / appliance, run the script with the
    venv interpreter. Returns ``None`` only in the non-frozen case where the
    script can't be located.
    """
    export_args = [pt_model, "--imgsz", str(imgsz), "--opset", str(opset), "--output-dir", str(models_dir)]
    if getattr(sys, "frozen", False):
        return [sys.executable, "--export", *export_args]
    export_script = _detection_export_script()
    if export_script is None:
        return None
    return [sys.executable, str(export_script), *export_args]


def _coerce_export_imgsz(raw: str, default: int) -> int:
    """Coerce + snap the export image size to a multiple of 32 in [160, 1280].

    Mirrors ``DetectionConfig.inference_size`` so an exported model's input size
    matches what the detector will feed it.
    """
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        value = default
    value = max(160, min(1280, value))
    return max(160, (value // 32) * 32)


def _coerce_export_opset(raw: str) -> int:
    """Coerce + clamp the ONNX opset to the supported export range."""
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return _EXPORT_OPSET_DEFAULT
    return max(_EXPORT_OPSET_MIN, min(_EXPORT_OPSET_MAX, value))


def _run_package_command(
    argv: list[str],
    *,
    timeout: int,
) -> tuple[int, str]:
    """Run ``argv`` with combined stdout/stderr drained into a bounded tail.

    Returns ``(returncode, tail_text)``. Raises ``subprocess.TimeoutExpired``
    on timeout (the child is killed first). Raises ``OSError`` if the
    executable can't be launched.
    """
    tail: collections.deque[str] = collections.deque(maxlen=_SUBPROCESS_TAIL_LINES)
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    def _drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            tail.append(line.rstrip("\n"))

    drainer = threading.Thread(target=_drain, daemon=True, name="pkg-cmd-drain")
    drainer.start()
    child_wedged = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        # pragma: no cover – wedged-child cleanup: SIGKILL-ignored
        # subprocess is a kernel-level pathology that doesn't reproduce
        # under pytest's process control.
        except subprocess.TimeoutExpired:  # pragma: no cover
            child_wedged = True
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            raise
        raise
    finally:
        if child_wedged:
            # Best-effort cleanup: the child is unreachable, so we cap the
            # join rather than block a request thread indefinitely. The
            # re-raised TimeoutExpired propagates regardless of drain state.
            drainer.join(timeout=1)
        else:
            # Join unbounded: the drainer only lives as long as
            # ``proc.stdout`` is open, which closes when the child exits
            # (via normal wait or the successful kill path). Joining with a
            # timeout here could race the deque read below and surface
            # "deque mutated during iteration".
            drainer.join()
    return rc, "\n".join(tail)


def _build_input_template_data(cfg: AppConfig, video_stats: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build template variables for plugin-driven video source UI.

    Hides plugins whose ``is_available()`` returns False so picker dropdowns
    only show inputs that can actually run on the current host (e.g. the V4L2
    "USB Camera" plugin is hidden on macOS, where AVFoundation is offered
    instead).

    Every render of the Video Source partial goes through here, so the live
    failure travels with it rather than depending on each call site to
    remember. ``video_stats`` is ``/api/stats``'s ``video`` section.
    """
    from openfollow.video.inputs import get_available_registry

    registry = get_available_registry()
    available_inputs = [(k, v.display_name) for k, v in sorted(registry.items())]
    input_html_fragments: dict[str, str] = {}
    for iid, cls in sorted(registry.items()):
        values = cls.get_config_field_values(cfg)
        input_html_fragments[iid] = cls.web_ui_html(values) + _orientation_row(cls, values)
    return {
        "available_inputs": available_inputs,
        "input_html_fragments": input_html_fragments,
        **_video_box_data(video_stats),
    }


def _orientation_row(cls: type[VideoInputBase], values: Mapping[str, Any]) -> str:
    """The input's Picture orientation dropdown, or nothing for an input without one."""
    name = cls.orientation_field_name()
    if name is None:
        return ""
    field_id = f"video-{cls.input_id}-orientation"
    current = values.get(name, DEFAULT_ORIENTATION)
    options = "".join(
        f'<option value="{value}"{" selected" if value == current else ""}>{html_mod.escape(label)}</option>'
        for value, label, _method in PICTURE_ORIENTATIONS
    )
    return (
        '<div class="row"><div class="field">'
        f'<label for="{field_id}">Picture orientation</label>'
        f'<select id="{field_id}" name="{name}">{options}</select>'
        "</div></div>"
    )


def _video_box_data(video_stats: Mapping[str, Any] | None) -> dict[str, str]:
    """What the Video Source boxes show, from ``/api/stats``'s ``video`` section."""
    video = dict(video_stats or {})
    limits = video.get("limits") or {}
    return {
        "video_failure": video.get("failure") or "none",
        "video_failure_text": video.get("failure_text") or "",
        "video_error_message": video.get("error_message") or "",
        "video_failure_action": video.get("failure_action") or "",
        "video_limits_text": str(limits.get("text") or ""),
        "video_limits_action": str(limits.get("action") or ""),
    }


def _deb_update_supported() -> bool:
    """Whether the in-app signed-.deb updater can run on this host.

    The updater installs via dpkg/systemd, which only exist on the Linux (Pi)
    target, so the Software Update section, its box, and the footer flag are hidden
    everywhere else. Single source of truth for the index and section-reload
    render paths so their platform gate can't drift.
    """
    return sys.platform.startswith("linux")


def _startup_settings_supported() -> bool:
    """Whether this host has a boot-enablement to switch at all.

    systemd is Linux-only, so the Startup box is hidden everywhere else. On a
    Linux host without the unit installed the box stays and says so - that is
    an answer an operator can act on, where a hidden box is not.
    """
    return sys.platform.startswith("linux")


def _page_update_context(server: ConfigWebServer) -> dict[str, Any]:
    """base.tpl update context: the footer "Update available" flag and the
    What's new step an in-app update ends in.

    Spread into every authenticated full-page render so neither is limited to
    the config landing page – an update is most often discovered by the
    online-sync worker while the operator is still in the Setup Wizard.
    Pre-auth pages (login / about) deliberately omit it: they expose no state.
    """
    latest = server.get_update_available()
    return {
        "update_supported": _deb_update_supported(),
        "update_available": bool(latest),
        "latest_version": latest,
        "whats_new_pending": server.whats_new_pending(),
        "surface_locked": _surface_locked(server),
    }


def _surface_locked(server: ConfigWebServer) -> bool:
    """The lock as last asked for, so a page rendered right after a change already shows it."""
    lock = server.surface_lock
    return bool(lock is not None and lock.wanted)


def _build_general_template_data(
    server: ConfigWebServer,
    cfg: AppConfig,
    *,
    saved: bool = False,
) -> dict[str, Any]:
    """Build shared template context for the General/Network section."""
    data: dict[str, Any] = {
        "config": cfg,
        "saved": saved,
        "surface_locked": _surface_locked(server),
        "local_ips": _get_local_ips(),
        "update_status": server.get_update_status(),
        "fqdn_problems": server.get_station_fqdn_problems(),
        "current_version": openfollow.__version__,
        "update_supported": _deb_update_supported(),
        "startup_supported": _startup_settings_supported(),
    }
    latest = server.get_update_available()
    data["update_available"] = bool(latest)
    data["latest_version"] = latest
    return data


def get_section_data(cfg: AppConfig, section: str) -> dict[str, Any] | None:
    """Return a serializable section view of config, or None if unknown."""
    if section == "video_source":
        result: dict[str, Any] = {
            "video_source_type": cfg.video_source_type,
            "stall_timeout": cfg.stall_timeout,
            "heal_interval": cfg.heal_interval,
        }
        from openfollow.video.inputs import get_registry

        for _iid, cls in get_registry().items():
            result.update(cls.get_config_field_values(cfg))
        return result
    if section == "psn":
        return {
            "psn_system_name": cfg.psn_system_name,
            "psn_mcast_ip": cfg.psn_mcast_ip,
            # Pin the source interface by name (eth0/wlan0).
            "psn_source_iface": cfg.psn_source_iface,
            **{name: getattr(cfg, name) for name in PSN_AXES_FIELDS},
        }
    if section == "general":
        return {
            "psn_system_name": cfg.psn_system_name,
            "psn_mcast_ip": cfg.psn_mcast_ip,
            "psn_source_iface": cfg.psn_source_iface,
            "web_port": cfg.web_port,
            "web_pin": cfg.web_pin,
            "station_fqdn": cfg.station_fqdn,
            "update_service_name": cfg.update_service_name,
        }
    if section == "interface_assignment":
        # Mirrors what the panel POSTs, so GET and POST agree on the section's
        # shape instead of GET 404ing while POST silently writes.
        payload = {
            form_key: getattr(cfg if attr is None else getattr(cfg, attr), field_name)
            for form_key, (attr, field_name) in _INTERFACE_ASSIGNMENT_TARGETS.items()
        }
        payload.update({plane_pin_key(dest.id): dest.source_iface for dest in cfg.osc_destinations.destinations})
        return payload
    section_attr = _SECTION_CONFIG_ATTRS.get(section)
    if section_attr is None:
        return None
    payload = asdict(getattr(cfg, section_attr))
    # Per-marker control/view selection is owned by the inline catalog UI
    # (POSTs to ``/api/markers/selection``); this payload carries visuals only.
    return payload


# Device-specific fields that must NEVER cross machines via peer-broadcast
# or full-config-import. ``psn_source_iface`` pins the local NIC and only
# makes sense for this device. Stripped at both ends (broadcaster-forward
# and peer-receive) so an out-of-date peer can't poison this device.
# Network Interface Assignment form key -> (sub-config attr or None for top-level, field).
_INTERFACE_ASSIGNMENT_TARGETS: dict[str, tuple[str | None, str]] = {
    "psn_source_iface": (None, "psn_source_iface"),
    **{key: (owner, name) for key, owner, name, _label in PLANE_PIN_FIELDS},
}

# One more row per OSC destination, keyed ``osc_destinations.<id>.source_iface``.
_DEST_PIN_PREFIX, _DEST_PIN_SUFFIX = plane_pin_key("\0").split("\0")


_KEYBOARD_LAYOUT_FIELDS = frozenset({"keyboard_layout", "keyboard_variant"})
# Marker Visuals fields that say how this station looks at markers, not what the rig sends.
_MARKER_VIEW_FIELDS = ("predicted_position_visible", "remote_input_visible", "remote_output_visible")

_DEVICE_LOCAL_FIELDS_BY_SECTION: dict[str, frozenset[str]] = {
    "psn": frozenset({"psn_source_iface"}),
    # ``web_pin`` (login credential) and ``web_port`` (local bind) are
    # device-local: a peer push / import must never rewrite this station's PIN
    # or listen port, nor make it claim another station's FQDN. Stripped at both
    # broadcaster-forward and peer-receive.
    "general": frozenset({"psn_source_iface", "web_pin", "web_port", "station_fqdn", "surface_locked"}),
    # The OTP source interface pins THIS device's NIC by name – like
    # ``psn_source_iface``, it must not cross machines via broadcast/import.
    "otp_output": frozenset({"source_iface"}),
    # ``listen_iface`` names the NIC this station's OSC receiver binds. A pin
    # from another machine would either dangle or, worse, resolve to a
    # different network here and take the receiver off the one it was on.
    "osc": frozenset({"listen_iface"}),
    # ``storage_path`` is an absolute filesystem path on THIS device (NVMe
    # mount or a local working dir). A path from another machine is invalid
    # here – it must never cross via broadcast/import. Blank means auto-resolve.
    "detection": frozenset({"storage_path"}),
    # ``testpattern_selected_media`` is a device-local gallery item id; the media
    # files live only on this host, so a foreign id would dangle on a peer and
    # silently revert its Media Gallery to the Stage default. The video-source
    # form save path applies this field, so the section broadcast/receive must
    # strip it (matching the full export/import redaction).
    "video_source": frozenset({"testpattern_selected_media", "video_input_iface"}),
    "rttrpm_output": frozenset({"source_iface"}),
    # Whether this station draws paths; toggled on its own keyboard or pad.
    "paths": frozenset({"show_paths"}),
    # Whether this station takes remote driving from a browser at all.
    "touch_remote": frozenset({"enabled"}),
    # The keyboard, pads, USB sockets and slot picks of this station, in every section that writes the
    # controller config. Button names describe its pads, like the pad map: a file import restores them.
    **{
        section: _KEYBOARD_LAYOUT_FIELDS | {"button_name_style", "slot_pins", "slot_markers"}
        for section, attr in _SECTION_CONFIG_ATTRS.items()
        if attr == "controller"
    },
    # How this station draws sent positions and remote markers; the profiles' values are the rig's and travel.
    **{section: frozenset(_MARKER_VIEW_FIELDS) for section, attr in _SECTION_CONFIG_ATTRS.items() if attr == "marker"},
}

# Sections that are device-local as a whole. Every row of the Network Interface
# Assignment panel names a NIC on THIS box, and its per-destination keys are not
# known in advance, so nothing of it is applied from another station. The
# section is also refused outright by ``_BROADCAST_EXCLUDED_SECTIONS``; this is
# the peer-receive half, covering a direct POST from an out-of-date sender.
_DEVICE_LOCAL_SECTIONS = frozenset({"interface_assignment"})


def strip_device_local_fields(
    section: str,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a copy of ``data`` with device-local fields removed.

    Idempotent: when ``section`` has no device-local fields registered
    (or none of them are present in ``data``) the result is a shallow
    copy of ``data`` so callers can always assume a fresh dict.
    """
    if section in _DEVICE_LOCAL_SECTIONS:
        return {}
    drop = _DEVICE_LOCAL_FIELDS_BY_SECTION.get(section, frozenset())
    return {k: v for k, v in data.items() if k not in drop}


# Editable rows of the Network Interface Assignment panel, in render order. Each maps
# the form field name to the config attribute that owns it: ``None`` for a
# top-level ``AppConfig`` field, otherwise the sub-config attribute. Storage
# stays per-section (so the existing save / hot-reload / device-local
# machinery applies unchanged); only the editing surface is central.
def _apply_interface_assignment(cfg: AppConfig, data: Mapping[str, Any]) -> None:
    """Write the Network Interface Assignment panel's pins onto their owning configs.

    Each pin is stripped to mirror its ``__post_init__``, then every touched
    dataclass has ``__post_init__`` re-run so a crafted POST can't bypass
    validation a hand-edited TOML would trip.
    """
    touched: set[str | None] = set()
    for form_key, (attr, field_name) in _INTERFACE_ASSIGNMENT_TARGETS.items():
        if form_key not in data:
            continue
        target = cfg if attr is None else getattr(cfg, attr)
        setattr(
            target,
            field_name,
            _as_str(data[form_key], getattr(target, field_name)).strip(),
        )
        touched.add(attr)
    for attr in touched:
        # ``AppConfig.__post_init__`` is expensive and re-normalises unrelated
        # fields, but it is also the only thing that validates a top-level pin
        # – run it only when a top-level row actually changed.
        (cfg if attr is None else getattr(cfg, attr)).__post_init__()

    destinations = {dest.id: dest for dest in cfg.osc_destinations.destinations}
    for form_key, value in data.items():
        if not (form_key.startswith(_DEST_PIN_PREFIX) and form_key.endswith(_DEST_PIN_SUFFIX)):
            continue
        # A destination deleted in another tab has no row to update.
        dest = destinations.get(form_key[len(_DEST_PIN_PREFIX) : -len(_DEST_PIN_SUFFIX)])
        if dest is None:
            continue
        dest.source_iface = _as_str(value, dest.source_iface)
        dest.__post_init__()


def request_local_addr(environ: Mapping[str, Any]) -> str:
    """Station address this request was answered on, or "" when unknown.

    Reads the accepted connection's local address (put in the environ by the
    WSGI handler) rather than the Host header: with the default wildcard bind
    the operator usually arrives via ``<slug>.local``, so the header holds a
    name, not the address avahi resolved it to.
    """
    local_addr = str(environ.get("SERVER_ADDR") or "").strip()
    return "" if local_addr.startswith("127.") else local_addr


def request_local_iface(environ: Mapping[str, Any]) -> str:
    """Interface owning the address this request was answered on, or "".

    Drives the "this session" marker in the Network Interface Settings list,
    so an operator can see which adapter's addressing their own session
    depends on before editing it.

    This is the interface that *owns the address*, which is not always the
    interface the packets rode in on: Linux answers for any of its addresses
    on any interface, so a station reached at a VLAN's address over the
    untagged LAN resolves to the VLAN. Editing that VLAN would still drop the
    session, so the marker is the useful one – but it is why the copy names
    the address rather than claiming the operator is on that network.

    Returns "" rather than guessing when the address is loopback, absent, or
    not one of this host's addresses. A missing marker is a missed warning; a
    wrong one would point at the wrong adapter, which is worse.
    """
    local_addr = request_local_addr(environ)
    if not local_addr:
        return ""
    from openfollow.net_utils import get_iface_for_ip

    return get_iface_for_ip(local_addr)


def resolve_web_bind_for(cfg: AppConfig) -> tuple[str, str]:
    """``(host, status)`` the web UI binds for this config.

    Resolved once per render and passed down: each call walks every NIC, and
    three independent lookups could also disagree if an address changes
    mid-render.
    """
    from openfollow.net_utils import resolve_web_bind

    host, status = resolve_web_bind(cfg.web_bind, cfg.web_bind_iface)
    return host, str(status)


def _web_bind_address(cfg: AppConfig, resolved: tuple[str, str]) -> str:
    """Address column for the Web UI row: where the config UI will answer.

    A pin whose interface has no address reads as the wildcard fallback the
    runtime actually substitutes, not as an error – unlike every other plane
    the web UI stays up rather than failing closed.
    """
    from openfollow.net_adapters import display_name

    host, status = resolved
    if status == "down":
        return f"{display_name(cfg.web_bind_iface, cfg.interface_labels)} is down - all interfaces"
    if status == "none":
        return "All interfaces"
    return host


def build_web_bind_notice(cfg: AppConfig, resolved: tuple[str, str], display_port: int) -> str:
    """Lockout warning for a pinned web UI, naming the URL that will reach it.

    Rendered whenever the pin is set, not only when it is unresolvable: the
    address that stops working is the one the operator is reading this in, so
    the warning has to arrive before the restart, not after it.

    The port is the one actually bound, not the configured one - a station
    that could not take :80 is serving on the fallback, and a URL naming the
    wrong port is the same failure as naming the wrong address.
    """
    if cfg.web_bind or not cfg.web_bind_iface:
        return ""
    address, status = resolved
    if status != "iface":
        # This plane fails open, so a pin naming an interface with no address
        # is served everywhere rather than nowhere. Warning about a lockout
        # that is not going to happen sends the operator to undo a pin that is
        # currently costing them nothing.
        from openfollow.net_adapters import display_name

        shown = display_name(cfg.web_bind_iface, cfg.interface_labels)
        return (
            f"{shown} has no address, so a restart serves the web UI on every "
            f"interface instead. It answers only on {shown} once that interface "
            "has an address."
        )
    port = "" if display_port == 80 else f":{display_port}"
    return (
        f"After a restart the web UI answers only on http://{address}{port}. "
        "If that address is unreachable, use the Network screen on the station "
        "display to serve on all interfaces again."
    )


def _osc_membership_address(
    cfg: AppConfig,
    *,
    station_ip: str,
    plane_address: Callable[[str], str],
) -> str:
    """Address column for the OSC input row: where the group is subscribed.

    Unpinned there is no interface to name - the routing table picks one per
    membership - so the row says that rather than an address the socket is not
    restricted to. Unicast and broadcast arrive on every interface whatever
    this row says, which is why it names the membership and not the listener.

    Takes the station address the caller already resolved rather than walking
    every adapter again: an inheriting row must agree with the Station default
    row above it, and a second walk could disagree if an address moves
    mid-render.
    """
    pin = cfg.osc.listen_iface
    if not cfg.osc.multicast_group:
        return "No multicast group"
    if not pin:
        return station_ip if cfg.psn_source_iface else "Default interface"
    return plane_address(pin)


# What the Address column says for a plane that cannot send; the panel shows it as
# an error chip, since the picker beside it already names the interface.
ADDRESS_NOT_CONNECTED = "Not connected"
ADDRESS_INTERFACE_DOWN = "Interface down"
_OUTAGE_ADDRESSES = frozenset({ADDRESS_NOT_CONNECTED, ADDRESS_INTERFACE_DOWN, LOOPBACK_ONLY})


@dataclass(frozen=True)
class _PanelNames:
    """Read once per panel render: the operator's labels and the interfaces that exist."""

    labels: Mapping[str, str]
    present: frozenset[str]
    # This machine's own addresses, for the loopback check.
    station_addresses: frozenset[str] = frozenset()


def _iface_who(name: str, labels: Mapping[str, str]) -> str:
    """How a picker names an interface: its label, else the name and which adapter it is."""
    from openfollow.net_adapters import describe, display_name
    from openfollow.net_utils import offered_loopback

    if name in labels or offered_loopback(name):
        return display_name(name, labels)
    where = describe(name).where(labels)
    return f"{name} · {where}" if where else name


def _iface_options_fingerprint(labels: Mapping[str, str]) -> str:
    """Changes whenever an interface picker's option list would read differently."""
    from openfollow.net_utils import list_iface_ipv4, present_interfaces

    listed = [(name, ip, _iface_who(name, labels)) for name, ip in list_iface_ipv4()]
    state = repr((listed, sorted(present_interfaces()), sorted(labels.items())))
    return hashlib.sha256(state.encode()).hexdigest()[:16]


def _dom_id_part(raw: str) -> str:
    """``raw`` as an HTML id fragment, one to one: any other character becomes ``-<hex>-``."""
    return re.sub(r"[^A-Za-z0-9_]", lambda match: f"-{ord(match.group()):x}-", raw)


def _address_slot(row: Mapping[str, Any]) -> str:
    """The id the panel's poll replaces a row's Address cell by."""
    return "ia-addr-" + _dom_id_part(str(row["key"] or row["label"]))


def _plane_address(pin: str, station_iface: str, names: _PanelNames) -> str:
    """Where a plane binds: the resolved address, or why its interface has none."""
    from openfollow.net_utils import plane_source_iface, resolve_plane_source_ip

    resolved, status = resolve_plane_source_ip(pin, station_iface)
    if status == "down":
        present = plane_source_iface(pin, station_iface) in names.present
        return ADDRESS_INTERFACE_DOWN if present else ADDRESS_NOT_CONNECTED
    return resolved


# One render waits at most this long for every name in the Address column.
_ROUTE_PICK_WAIT_S = 0.2


def _route_pick(host: str, resolver: BoundedResolver, wait_s: float | None, labels: Mapping[str, str]) -> str:
    """The interface and address the Pi would use for *host* right now; with no
    *wait_s*, only start its lookup."""
    from openfollow.net_adapters import display_name
    from openfollow.net_utils import get_iface_for_ip, route_source

    if wait_s is None:
        resolver.prefetch(host)
        return ""
    found = resolver.lookup(host, wait_s)
    if not found.addresses:
        return {
            "pending": "Resolving name",
            "literal": "Not an IPv4 address",
            "skipped": "Name not looked up",
        }.get(found.outcome, "Name not resolved")
    source = route_source(found.addresses[0])
    if source is None:
        return "No route"
    iface = get_iface_for_ip(source)
    return f"{display_name(iface, labels)} – {source}" if iface else source


def _egress_address(
    pin: str,
    host: str,
    station_iface: str,
    *,
    resolver: BoundedResolver,
    wait_s: float | None,
    names: _PanelNames,
    unrouted: str = "Per routing table",
    sends: bool = True,
) -> str:
    """The address cell for a row that sends to *host*, looked up by the resolver its output uses;
    *unrouted* when there is no host and no pin."""
    from openfollow.net_egress import is_loopback_host, strands
    from openfollow.net_utils import plane_source_iface

    if host and is_loopback_host(host):
        return "Loopback"
    if iface := plane_source_iface(pin, station_iface):
        if sends and strands(iface, host, names.station_addresses) is not None:
            return LOOPBACK_ONLY
        return _plane_address(pin, station_iface, names)
    # Nothing pinned anywhere: show where the Pi sends it now, not that it chooses.
    return _route_pick(host, resolver, wait_s, names.labels) if host else unrouted


def _video_input_row(cfg: AppConfig, wait_s: float | None, names: _PanelNames) -> dict[str, Any]:
    """The active video input's row; read-only with a reason when it cannot be pinned."""
    from openfollow.video.failure import SourceKind
    from openfollow.video.inputs import get_input_class

    input_cls = get_input_class(cfg.video_source_type)
    name = input_cls.display_name if input_cls is not None else cfg.video_source_type
    row: dict[str, Any] = {"label": f"Video input ({name})", "value": cfg.video_input_iface, "blank": "station"}
    if input_cls is None or not input_cls.pins_interface:
        named = input_cls is not None and input_cls.source_kind is SourceKind.NAMED
        return {
            **row,
            "key": "",
            "address": "",
            "editable": False,
            "note": f"Not supported – {name} chooses its own interface" if named else "Not a network input",
        }
    from openfollow.net_egress import is_loopback_host
    from openfollow.video.inputs._pin import config_pin, is_local_destination

    config = input_cls.runtime_config(cfg)
    target = input_cls.route_target(config)
    if not is_loopback_host(target) and is_local_destination(target):
        # Never checked against the pin nor stopped with it: nothing leaves the box.
        return {**row, "key": "video_input_iface", "address": "This station", "editable": True}
    pin = config_pin(config)
    if input_cls.receives_on_every_interface(config):
        # A wildcard listener receives on every interface unless pinned itself.
        address = _egress_address(
            pin, "", "", resolver=HOST_RESOLVER, wait_s=wait_s, names=names, unrouted="All interfaces"
        )
        return {**row, "key": "video_input_iface", "address": address, "editable": True, "blank": "all"}
    address = _egress_address(pin, target, "", resolver=HOST_RESOLVER, wait_s=wait_s, names=names)
    return {**row, "key": "video_input_iface", "address": address, "editable": True}


def _prefetch_video_source(cfg: AppConfig) -> None:
    """Start the lookup the saved video source's pin check reads, before the file watcher applies the save."""
    from openfollow.video.inputs import get_input_class

    input_cls = get_input_class(cfg.video_source_type)
    if input_cls is not None:
        input_cls.prefetch(input_cls.runtime_config(cfg))


_PLANE_PIN_LABELS = {key: label for key, _owner, _name, label in PLANE_PIN_FIELDS}


def _plane_pin_label(cfg: AppConfig, key: str) -> str:
    """The Assignment panel's name for a ``plane_pins`` key."""
    if key in _PLANE_PIN_LABELS:
        return _PLANE_PIN_LABELS[key]
    dest = next((d for d in cfg.osc_destinations.destinations if plane_pin_key(d.id) == key), None)
    return f"OSC Destination {(dest.name or f'{dest.host}:{dest.port}') if dest else key}"


def _as_network_mode(raw: Any, fallback: str) -> str:
    """A posted network mode, read case- and space-blind like the config reads it."""
    return _as_str(raw, fallback).strip().lower()


def simple_mode_changes(
    cfg: AppConfig, vlans: Mapping[str, Any], station_iface: str, session_iface: str
) -> dict[str, Any]:
    """What switching ``cfg`` to Simple clears and removes.

    ``pins``: ``(key, function, interface)`` per per-plane pin and the web UI pin.
    ``vlans``: VLAN interfaces to remove, every one listed but the station
    interface (``station_iface``, already resolved from Automatic) and the one
    this session arrives on. ``kept``: ``(vlan, reason)`` for the session's.
    """
    pins = [(key, _plane_pin_label(cfg, key), iface) for key, iface in plane_pins(cfg)]
    names = [str(v.get("name", "")) for v in vlans.get("vlans", [])] if vlans.get("supported") else []
    others = [name for name in names if name and name != station_iface]
    return {
        "pins": pins,
        "vlans": [name for name in others if name != session_iface],
        "kept": [(name, "this session is connected over it") for name in others if name == session_iface],
    }


def build_interface_assignment_rows(cfg: AppConfig, web_bind: tuple[str, str] | None = None) -> list[dict[str, Any]]:
    """Rows for the Network Interface Assignment panel, in render order.

    Every row carries the address the plane will actually bind, resolved
    through the same chain the runtime uses – so a row left on "Follow station
    default interface" visibly shows where it points rather than an empty cell.

    A configured interface with no address renders as an explicit error rather
    than as some other interface's address: the plane will not send there, and a
    row showing a working address for a plane that is down would be a lie.

    Planes with no pin of their own (PSN, discovery, marker sync) render
    read-only: they follow ``psn_source_iface``, which the Station default row
    owns, so giving them their own dropdown would imply an independence they
    don't have.
    """
    from openfollow.net_adapters import display_name
    from openfollow.net_utils import present_interfaces

    names = _PanelNames(cfg.interface_labels, present_interfaces(), frozenset(get_local_ipv4_addresses()))
    # Built once to start every lookup, then for real: each lookup waits from
    # when it started, so the render waits once for all of them.
    _interface_assignment_rows(cfg, web_bind, None, names)
    rows = _interface_assignment_rows(cfg, web_bind, _ROUTE_PICK_WAIT_S, names)
    for row in rows:
        row["outage"] = row["address"] in _OUTAGE_ADDRESSES
        row["value_display"] = display_name(str(row.get("value") or ""), cfg.interface_labels)
        row["slot"] = _address_slot(row)
    return rows


def _interface_assignment_rows(
    cfg: AppConfig, web_bind: tuple[str, str] | None, wait_s: float | None, names: _PanelNames
) -> list[dict[str, Any]]:
    resolved = web_bind if web_bind is not None else resolve_web_bind_for(cfg)
    station = cfg.psn_source_iface
    station_ip = _plane_address(station, "", names)

    def _addr(pin: str) -> str:
        return _plane_address(pin, station, names)

    def _sender(pin: str, host: str, *, tcp: bool = False, sends: bool = True) -> str:
        # Each looked up the way its socket is: UDP from IPv4 sockets, TCP over both families.
        resolver = HOST_RESOLVER if tcp else IPV4_RESOLVER
        return _egress_address(pin, host, station, resolver=resolver, wait_s=wait_s, names=names, sends=sends)

    def _osc_sender(dest: OscDestinationConfig) -> str:
        from openfollow.net_egress import is_loopback_host
        from openfollow.osc.egress import reaches_station

        # Never pinned, as the sender decides it: the kernel delivers it on this station.
        if not is_loopback_host(dest.host) and reaches_station(dest.host, names.station_addresses):
            return "This station"
        return _sender(dest.source_iface, dest.host, tcp=dest.protocol == "tcp")

    rows: list[dict[str, Any]] = [
        {
            "key": "psn_source_iface",
            "label": "Station default",
            "value": station,
            "address": station_ip,
            "editable": True,
            "blank": "auto",
        },
        # Rows that always follow Station default sit directly under it.
        {
            "key": "",
            "label": "PSN in / out",
            "value": "",
            "address": station_ip,
            "editable": False,
            "blank": "",
            "note": diagnostics.FOLLOWS_STATION_DEFAULT,
        },
        {
            "key": "",
            "label": "Discovery / marker sync",
            "value": "",
            "address": station_ip,
            "editable": False,
            "blank": "",
            "note": diagnostics.FOLLOWS_STATION_DEFAULT,
        },
        {
            "key": "otp_output.source_iface",
            "label": "OTP output",
            "value": cfg.otp_output.source_iface,
            "address": _addr(cfg.otp_output.source_iface),
            "editable": True,
            "blank": "station",
            "feature": "otp",
        },
        {
            "key": "rttrpm_output.source_iface",
            "label": "RTTrPM output",
            "value": cfg.rttrpm_output.source_iface,
            # A switched-off output sends nowhere, so its host cannot strand it.
            "address": _sender(cfg.rttrpm_output.source_iface, cfg.rttrpm_output.host, sends=cfg.rttrpm_output.enabled),
            "editable": True,
            "blank": "station",
            "feature": "rttrpm",
        },
        {
            # The pin moves the multicast membership only. The socket binds
            # every interface either way: bound to one address it would receive
            # no multicast and no broadcast at all, since the kernel matches a
            # datagram's destination against the bound address and a group
            # address is neither.
            "key": "osc.listen_iface",
            "label": "OSC input",
            "value": cfg.osc.listen_iface,
            "address": _osc_membership_address(cfg, station_ip=station_ip, plane_address=_addr),
            "editable": True,
            "blank": "station",
        },
        *(
            {
                "key": plane_pin_key(dest.id),
                "label": f"OSC Destination {dest.name or f'{dest.host}:{dest.port}'}",
                "value": dest.source_iface,
                "address": _osc_sender(dest),
                "editable": True,
                "blank": "station",
            }
            for dest in cfg.osc_destinations.destinations
        ),
        _video_input_row(cfg, wait_s, names),
        {
            # The web UI does not inherit the station pin: a station pinned to
            # a lighting VLAN would take its own config UI off the office LAN
            # as a side effect. Blank here means every interface.
            #
            # A literal ``web_bind`` address outranks this picker, so while one
            # is set the row is read-only: an editable control that cannot take
            # effect is worse than none, and this one would also report "All
            # interfaces" for a UI answering at exactly one.
            "key": "" if cfg.web_bind else "web_bind_iface",
            "label": "Web UI",
            "value": cfg.web_bind_iface,
            "address": resolved[0] if cfg.web_bind else _web_bind_address(cfg, resolved),
            "editable": not cfg.web_bind,
            "blank": "all",
            "no_loopback": True,
            "note": f"Fixed to {cfg.web_bind} by web_bind in config.toml" if cfg.web_bind else "",
        },
    ]
    return rows


# What the Setup Wizard's calibration solves; its marks describe these values only.
_SOLVED_CAMERA_FIELDS = ("pos_x", "pos_y", "pos_z", "pitch", "yaw", "roll", "fov")
# What describes one calibration's marks: never kept for marks it did not come with.
_CALIBRATION_RECORD = ("calibration_lens_rating", "calibration_time", "calibration_source")
_CALIBRATION_FIELDS = ("calibration_mode", "calibration_marks", "calibration_height", *_CALIBRATION_RECORD)


def _solved_camera(cfg: AppConfig) -> tuple[float, ...]:
    return tuple(getattr(cfg.camera, name) for name in _SOLVED_CAMERA_FIELDS)


def _orientation_field(cfg: AppConfig) -> str | None:
    """The config field holding the picture orientation of the video input in use, when it has one."""
    from openfollow.video.inputs import get_input_class

    input_cls = get_input_class(cfg.video_source_type)
    return input_cls.orientation_field_name() if input_cls is not None else None


def _active_orientation(cfg: AppConfig) -> str:
    """The picture orientation of the video input in use."""
    name = _orientation_field(cfg)
    return str(getattr(cfg, name, DEFAULT_ORIENTATION)) if name else DEFAULT_ORIENTATION


def _turn_with_the_picture(cfg: AppConfig, old: str, new: str) -> None:
    """Move what is stored in picture coordinates (detection masks, the lens centre) with a new orientation.

    The pose stays as it is: whoever turns the picture turned the camera, so only a calibration can tell the new one.
    """
    flip_h, flip_v = flips_between(old, new)
    _turn_lens_centre(cfg.camera, flip_h, flip_v)
    for mask in cfg.detection.masks:
        mask.vertices = [[1.0 - x if flip_h else x, 1.0 - y if flip_v else y] for x, y in mask.vertices]


def _fit_camera_to_orientation(cfg: AppConfig, stored: object) -> None:
    """Drop a template camera's calibration, and turn its lens centre, when this station's picture is turned otherwise.

    A template that names no orientation was saved from an unturned picture.
    """
    calibrated_on = stored if isinstance(stored, str) and stored in ORIENTATION_VALUES else DEFAULT_ORIENTATION
    if calibrated_on == _active_orientation(cfg):
        return
    _turn_lens_centre(cfg.camera, *flips_between(calibrated_on, _active_orientation(cfg)))
    _clear_camera_fields(cfg.camera, _CALIBRATION_FIELDS)


def _turn_lens_centre(cam: CameraConfig, flip_h: bool, flip_v: bool) -> None:
    cam.lens_cx, cam.lens_cy = (-cam.lens_cx if flip_h else cam.lens_cx), (-cam.lens_cy if flip_v else cam.lens_cy)


def _clear_camera_fields(cam: CameraConfig, names: Iterable[str]) -> None:
    blank = CameraConfig()
    for name in names:
        setattr(cam, name, getattr(blank, name))


def _keep_held_orientations(cfg: AppConfig, data: Mapping[str, Any], held: Mapping[str, str]) -> None:
    """A written orientation that is none of the four keeps the one held, rather than reading as Normal."""
    for name, value in held.items():
        posted = data.get(name)
        if name in data and not (isinstance(posted, str) and posted.strip() in ORIENTATION_VALUES):
            setattr(cfg, name, value)


def _sensor_lens_centre(cfg: AppConfig, cx: float, cy: float) -> tuple[float, float]:
    """A lens centre between the picture in use and the uncorrected one; the same flip both ways."""
    flip_h, flip_v = flips_between(DEFAULT_ORIENTATION, _active_orientation(cfg))
    return (-cx if flip_h else cx), (-cy if flip_v else cy)


def apply_section_data(cfg: AppConfig, section: str, data: Mapping[str, Any]) -> bool:
    """Apply section updates in-place. Returns False for unknown sections.

    A station in Simple keeps no per-plane pin, whichever section a POST names. Simple's corner marks
    follow the grid, and one the grid moved loses its pin, so a write that brings pins for the new grid
    applies the grid first. A camera write that changes the pose or FOV without bringing calibration
    marks clears the calibration, so the next Setup Wizard run cannot solve the old pose back. One that
    brings marks clears what describes a calibration and it does not bring; a lens changed without its
    rating clears the rating. A write that changes the stored picture orientation of the input in use
    after it (switching to that input or not) clears the calibration, and the detection masks and lens
    centre turn with the picture.
    """
    solved, lens = _solved_camera(cfg), effective_lens(cfg)
    orientations = {name: getattr(cfg, name) for name in ORIENTATION_FIELDS}
    applied = _apply_section(cfg, section, data)
    _keep_held_orientations(cfg, data, orientations)
    field = _orientation_field(cfg)
    was = orientations.get(field, DEFAULT_ORIENTATION) if field else DEFAULT_ORIENTATION
    if was != _active_orientation(cfg):
        _turn_with_the_picture(cfg, was, _active_orientation(cfg))
        stale: Sequence[str] = _CALIBRATION_FIELDS
    elif isinstance(data.get("calibration_marks"), list):
        stale = [name for name in _CALIBRATION_RECORD if not isinstance(data.get(name), str)]
    elif _solved_camera(cfg) != solved:
        stale = _CALIBRATION_FIELDS
    elif effective_lens(cfg) != lens and not isinstance(data.get("calibration_lens_rating"), str):
        stale = ("calibration_lens_rating",)
    else:
        stale = ()
    _clear_camera_fields(cfg.camera, stale)
    enforce_network_mode(cfg)
    reconcile_simple_corners(cfg)
    return applied


def _apply_section(cfg: AppConfig, section: str, data: Mapping[str, Any]) -> bool:
    if section == "interface_assignment":
        _apply_interface_assignment(cfg, data)
        return True

    if section == "video_source":
        if "video_source_type" in data:
            from openfollow.video.inputs import get_available_input_ids

            v = _as_str(
                data["video_source_type"],
                cfg.video_source_type,
            )
            if v in get_available_input_ids():
                cfg.video_source_type = v
        # Match AppConfig.__post_init__'s coercion (finite, >= 0) here so the
        # web-save path follows the same rules as a TOML load – apply_section_data
        # mutates cfg in place and never re-runs __post_init__, and _as_float
        # alone would let a crafted inf/nan through and break int(timeout*1000).
        if "stall_timeout" in data:
            cfg.stall_timeout = _coerce_timer(data["stall_timeout"], cfg.stall_timeout)
        if "heal_interval" in data:
            cfg.heal_interval = _coerce_timer(data["heal_interval"], cfg.heal_interval)
        from openfollow.video.inputs import get_input_class

        input_cls = get_input_class(cfg.video_source_type)
        if input_cls is not None:
            input_cls.apply_config_fields(cfg, dict(data))
        coerce_orientations(cfg)
        return True

    if section == "psn":
        if "psn_system_name" in data:
            cfg.psn_system_name = _named_station(_as_str(data["psn_system_name"], cfg.psn_system_name), cfg)
        if "psn_mcast_ip" in data:
            cfg.psn_mcast_ip = _psn_group(data["psn_mcast_ip"], cfg.psn_mcast_ip)
        # Strip mirrors ``AppConfig.__post_init__`` so a saved ``" eth0 "``
        # doesn't desync the stored config from the runtime.
        if "psn_source_iface" in data:
            cfg.psn_source_iface = _as_str(
                data["psn_source_iface"],
                cfg.psn_source_iface,
            ).strip()
        up, *switches = PSN_AXES_FIELDS
        if up in data:
            cfg.psn_axes_up = _as_str(data[up], cfg.psn_axes_up)
        for name in switches:
            if name in data:
                setattr(cfg, name, _as_bool(data[name], getattr(cfg, name)))
        _coerce_axes(cfg, "psn_axes_")
        return True

    if section == "general":
        if "psn_system_name" in data:
            cfg.psn_system_name = _named_station(_as_str(data["psn_system_name"], cfg.psn_system_name), cfg)
        if "psn_mcast_ip" in data:
            cfg.psn_mcast_ip = _psn_group(data["psn_mcast_ip"], cfg.psn_mcast_ip)
        if "psn_source_iface" in data:
            cfg.psn_source_iface = _as_str(
                data["psn_source_iface"],
                cfg.psn_source_iface,
            ).strip()
        # Enforce the declared bounds server-side: the FieldRules for these
        # are client-side only, so a crafted POST (or JS-off form) would
        # otherwise persist a non-digit PIN or an out-of-range port that the
        # next load silently clamps/keeps. Reject out-of-contract values.
        if "web_port" in data:
            port = _as_int(data["web_port"], cfg.web_port)
            if 1 <= port <= 65535:
                cfg.web_port = port
        if "web_pin" in data:
            pin = _as_str(data["web_pin"], cfg.web_pin).strip()
            if _is_valid_web_pin(pin):
                cfg.web_pin = pin
        if "station_fqdn" in data:
            fqdn = _as_str(data["station_fqdn"], cfg.station_fqdn)
            if fqdn_problem(fqdn) is None:
                cfg.station_fqdn = canonical_host(fqdn)
        if "update_github_repo" in data:
            repo = _as_str(data["update_github_repo"], cfg.update_github_repo).strip()
            if _is_valid_github_repo(repo):
                cfg.update_github_repo = repo
        if "update_service_name" in data:
            service_name = _as_str(data["update_service_name"], cfg.update_service_name).strip()
            if service_name and _is_valid_service_name(service_name):
                cfg.update_service_name = service_name
        # ``controlled_marker_ids`` + ``viewer_marker_ids`` are handled by
        # the ``marker`` section; the web UI no longer POSTs them here.
        return True

    if section == "features":
        # One bool per offered feature; a key left out, or config-only, keeps its state.
        shown = set(cfg.ui.shown_features)
        for key in OFFERED_FEATURES:
            if key in data:
                if _as_bool(data[key], key in shown):
                    shown.add(key)
                else:
                    shown.discard(key)
        cfg.ui.shown_features = list(shown)
        cfg.ui.__post_init__()
        return True

    section_attr = _SECTION_CONFIG_ATTRS.get(section)
    if section_attr is None:
        return False

    if section == "detection":
        _apply_parsed_updates(cfg.detection, data, _DETECTION_FIELD_PARSERS)
        if "inference_size" in data:
            cfg.detection.inference_size = max(
                160,
                _as_int(data["inference_size"], cfg.detection.inference_size),
            )
        if "pin_point" in data:
            val = _as_str(data["pin_point"], cfg.detection.pin_point)
            if val in ("top", "bottom"):
                cfg.detection.pin_point = val
        cfg.detection.__post_init__()
        return True

    if section == "paths":
        _apply_parsed_updates(cfg.paths, data, _PATHS_FIELD_PARSERS)
        # Anything but a list leaves the paths alone rather than deleting them all.
        if isinstance(data.get("paths"), list):
            cfg.paths.replace_paths(data["paths"])
        else:
            cfg.paths.__post_init__()
        return True

    if section == "trigger_zones":
        # Global settings only – zones list CRUD happens via /api/zones
        tz = cfg.trigger_zones
        _apply_parsed_updates(tz, data, _TRIGGER_ZONES_FIELD_PARSERS)
        tz.__post_init__()
        return True

    if section in ("marker", "movement"):
        marker_data = dict(data)
        apply_renamed_marker_keys(marker_data)
        data = marker_data

    parser_map = _SECTION_FIELD_PARSERS.get(section)
    # pragma: no cover – defensively unreachable: every section in
    # ``_SECTION_CONFIG_ATTRS`` either returns early above (zones) or has
    # a corresponding entry in ``_SECTION_FIELD_PARSERS``.
    if parser_map is None:  # pragma: no cover
        return False
    target = getattr(cfg, section_attr)
    before = {name: getattr(target, name) for name in _BINDING_FIELDS_BY_ATTR.get(section_attr, ())}
    _apply_parsed_updates(target, data, parser_map)
    if before:
        # A binding this write changed takes its input from one it left alone.
        changed = [name for name, value in before.items() if getattr(target, name) != value]
        for move in target.settle_bindings(prefer=changed):
            logger.info("%r moved from %s to %s", move.value, move.field, move.kept_by)
    # Re-run the dataclass ``__post_init__`` after a web-form save so the
    # same coercion/clamping rules that protect hand-edited config.toml also
    # protect crafted POSTs. See "Validation contract" in docs/architecture/config.md.
    if section in ("controller", "gamepad", "keyboard", "mouse"):
        cfg.controller.__post_init__()
    elif section == "mouse3d":
        cfg.mouse3d.__post_init__()
    elif section == "grid":
        cfg.grid.__post_init__()
    elif section == "camera":
        cfg.camera.__post_init__()
    elif section in ("marker", "movement"):
        cfg.marker.__post_init__()
    elif section == "osc":
        cfg.osc.__post_init__()
    elif section == "operator_messages":
        cfg.operator_messages.__post_init__()
    elif section == "touch_remote":
        cfg.touch_remote.__post_init__()
    elif section == "otp_output":
        cfg.otp_output.__post_init__()
    # pragma: no branch – exhaustive elif chain over the section keys;
    # the False-arm falls through to ``return True`` below.
    elif section == "rttrpm_output":  # pragma: no branch
        cfg.rttrpm_output.__post_init__()
    return True


def _psn_group(posted: Any, current: str) -> str:
    """The PSN group to store: the standard one when emptied, *current* when it is not IPv4 multicast."""
    text = _as_str(posted, current).strip()
    return multicast_ipv4(text) or (current if text else _DEFAULT_PSN_MCAST_IP)


def _as_str(value: Any, default: str) -> str:
    if value is None:
        return default
    return str(value)


def _as_float(value: Any, default: float) -> float:
    # OverflowError: ``float(10**5000)`` (huge JSON int reaching a float field
    # via /api/config/<section>) raises. Without this catch the request 500s
    # before ``__post_init__`` gets a chance to normalise.
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_number(value: Any, default: float) -> float:
    """``_as_float`` refusing a bool: ``true`` in a JSON body is no length or time."""
    return default if isinstance(value, bool) else _as_float(value, default)


def _coerce_timer(value: Any, default: float) -> float:
    """Coerce a recovery-timer field to a finite, non-negative float.

    Mirrors ``AppConfig.__post_init__``'s ``_coerce_float(..., lo=0.0)`` so the
    web-save path enforces the same contract as a TOML load (``apply_section_data``
    mutates cfg in place and never re-runs ``__post_init__``). Rejects non-finite
    inputs (``inf``/``nan``) to ``default`` – they'd otherwise pass ``float()``
    and later crash ``int(timeout * 1000)`` in the watchdog/heal timers.
    """
    out = _as_float(value, default)
    if not math.isfinite(out):
        return default
    return max(0.0, out)


def _as_heading(value: Any, default: float) -> float:
    # A bool passes through so MarkerConfig reads it as config.toml does, not as float(True).
    return value if isinstance(value, bool) else _as_float(value, default)


def _as_float_or_zero(value: Any, default: float) -> float:
    """Variant of ``_as_float`` where **empty** input means "unset/disable"
    (collapse to ``0.0``) rather than "preserve current".

    Used by ``grid.max_height``, whose ``0.0`` sentinel disables ``[fz]`` /
    ``[ifz]`` rendering. Disambiguation:

    - ``None`` / empty / whitespace-only string → ``0.0`` (intentional clear).
    - Valid finite number → that number.
    - Anything else (non-numeric, ``inf`` / ``nan``, oversized) → ``default``,
      matching the "bad input → preserve current" contract so a crafted
      payload can't disable every binding by collapsing to ``0.0``.
    """
    if value is None:
        return 0.0
    if isinstance(value, str) and not value.strip():
        return 0.0
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(out):
        return default
    return out


def _as_json_list(value: Any, current: Any) -> Any:
    """A JSON list as sent; anything else keeps the current value. The dataclass coerces each entry."""
    return list(value) if isinstance(value, list) else current


def _as_optional_measured(value: Any, current: float | None) -> float | None:
    """A JSON number or None as sent, else *current*; the dataclass drops one out of reach."""
    if value is None or (isinstance(value, int | float) and not isinstance(value, bool)):
        return value
    return current


# Per-section form fields carrying a physical length/speed (need
# imperial→metric parsing in imperial mode). Enumerated, NOT "every float
# field": px thicknesses, transparencies, FOV, framerates stay unitless.
_SECTION_LENGTH_FIELDS: dict[str, frozenset[str]] = {
    "camera": frozenset({"pos_x", "pos_y", "pos_z"}),
    "grid": frozenset(
        {
            "width",
            "depth",
            "spacing",
            "x_offset",
            "y_offset",
            "z_offset",
            "origin_length",
            "max_height",
        }
    ),
    "marker": frozenset(
        {"ball_size", "crosshair_size", "ground_circle_size", "cone_base_diameter", "cone_top_diameter"}
    ),
    "movement": frozenset({"default_pos_x", "default_pos_y", "default_pos_z"}),
    "trigger_zones": frozenset({"hysteresis"}),
    "zone": frozenset({"z_offset"}),
}
_SECTION_SPEED_FIELDS: dict[str, frozenset[str]] = {
    "movement": frozenset({"min_speed", "max_speed", "move_speed"}),
}


def _unit_field_kind(section: str, field_name: str) -> str | None:
    """Return ``"length"`` / ``"speed"`` if *field_name* in *section* is a
    physical measurement (so it needs unit parsing), else ``None``."""
    if field_name in _SECTION_LENGTH_FIELDS.get(section, frozenset()):
        return "length"
    if field_name in _SECTION_SPEED_FIELDS.get(section, frozenset()):
        return "speed"
    return None


def _coerce_unit_input(
    section: str,
    field_name: str,
    raw: Any,
    unit_system: UnitSystem,
) -> tuple[Any, str | None]:
    """Convert an operator-typed length/speed value to a canonical metric
    numeric string so the existing metric parsers (``_as_float`` etc.)
    and validation bounds work unchanged.

    Returns ``(value, error)``. In metric mode, for non-unit fields, or
    for empty input, returns ``(raw, None)`` untouched. In imperial mode
    a parse failure returns ``(raw, <human error>)`` so the caller can
    surface it inline.
    """
    kind = _unit_field_kind(section, field_name)
    if kind is None or unit_system is UnitSystem.METRIC:
        return raw, None
    if not isinstance(raw, str) or not raw.strip():
        return raw, None
    try:
        meters = parse_length(raw, unit_system) if kind == "length" else parse_speed(raw, unit_system)
    except ValueError:
        if kind == "length":
            return raw, "Enter a length, e.g. 5 ft 6 in, 5'6\", or 1.5 m."
        return raw, "Enter a speed, e.g. 4.92 ft/s or 1.5 m/s."
    return repr(meters), None


# Bool checkboxes the mouse form submits; an unticked one is absent from the POST.
_MOUSE_BOOL_FIELDS = ("mouse_enabled", "mouse_double_click_reset", "mouse_wheel_z_enabled")


# The names a page sends of the fields still showing what it was loaded with (static/js/unchanged-fields.js).
_UNCHANGED_KEY = "_unchanged"


def _unchanged_fields(form: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(name for name in _as_str(form.get(_UNCHANGED_KEY), "").split(",") if name)


def _changed_fields(form: Mapping[str, Any], bool_fields: Iterable[str] = ()) -> dict[str, Any]:
    """The posted fields a save applies: none that still shows what the page was loaded with.

    Another browser, the Operator Screen or a push may have changed those since. A box of *bool_fields*
    sends nothing when it is not ticked, so one that is missing is off unless it is named as unchanged.
    """
    unchanged = _unchanged_fields(form)
    changed = {name: value for name, value in form.items() if name not in unchanged and name != _UNCHANGED_KEY}
    changed.update({name: name in form for name in bool_fields if name not in unchanged})
    return changed


def _drawn_units(form_data: Mapping[str, Any], cfg: AppConfig) -> UnitSystem:
    """The units a form was drawn in, which its hidden ``_units`` names; another tab may have changed the station's."""
    try:
        return UnitSystem(form_data.get("_units", ""))
    except ValueError:
        return UnitSystem(cfg.ui.unit_system)


def _normalize_unit_fields(section: str, form_data: dict[str, Any], cfg: AppConfig) -> None:
    """For a form drawn in imperial units, rewrite length/speed string fields of
    *form_data* in place to their metric numeric-string form. A field still
    showing what *cfg* holds keeps that value: the text on the page is rounded.
    Unparseable values are left as-is; the section-POST path then silently
    preserves the field's current value (``_as_float`` / dataclass coercion
    falls back on a bad parse). The inline parse error is surfaced separately by the blur
    validator, not by the save."""
    unit_system = _drawn_units(form_data, cfg)
    form_data.pop("_units", None)
    if unit_system is UnitSystem.METRIC:
        return
    lengths = _SECTION_LENGTH_FIELDS.get(section, frozenset())
    fields = lengths | _SECTION_SPEED_FIELDS.get(section, frozenset())
    saved = getattr(cfg, "marker" if section == "movement" else section, None)
    for field_name in fields:
        if field_name not in form_data:
            continue
        current = getattr(saved, field_name)
        shown = (format_length if field_name in lengths else format_speed)(current, unit_system)
        if form_data[field_name] == shown:
            form_data[field_name] = repr(current)
            continue
        value, error = _coerce_unit_input(
            section,
            field_name,
            form_data[field_name],
            unit_system,
        )
        if error is None:
            form_data[field_name] = value


def _as_int(value: Any, default: int) -> int:
    # OverflowError: JSON ``1e400`` decodes to ``float('inf')`` and
    # ``int(float('inf'))`` raises. Fall back to default rather than 500.
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_positive_int(value: Any, default: int) -> int:
    """Like ``_as_int`` but clamps to ``>= 1``. For fields that divide by the value."""
    result = _as_int(value, default)
    # The validator's default is an object that marks a value as no whole number.
    return max(result, 1) if isinstance(result, int) else result


def _as_button_index(value: Any, default: int) -> int:
    """Parse a device button index where blank means "unbound" (-1).

    A cleared field (``None`` / empty / whitespace) maps to the ``-1`` unbound
    sentinel regardless of the prior value, so clearing a binding actually
    unbinds it. Non-numeric junk falls back to ``default`` (the validate path
    passes a sentinel here to surface a type error). For 3D Mouse button binds.
    """
    # Guard ``bool`` before ``int`` (``bool`` is an ``int`` subclass, so a JSON
    # ``true`` would otherwise become index 1). Mirrors ``_coerce_int`` so the
    # JSON/peer path and a hand-edited TOML agree on rejecting it.
    if isinstance(value, bool):
        return default
    if value is None:
        return -1
    if isinstance(value, str) and not value.strip():
        return -1
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_optional_int(value: Any, default: int | None) -> int | None:
    """Like :func:`_as_int` but treats empty / whitespace-only / ``None``
    input as the unset state.

    For :class:`int | None` fields (today only ``OscTransmitterConfig.
    marker_id``). Distinguishing "cleared" (``None``) from "typed 0"
    (``0``) is load-bearing: the runtime and editor treat them differently.

    ``bool`` is an ``int`` subclass, so a crafted ``marker_id=true`` would
    otherwise save marker ``1``; ``True`` / ``False`` collapse to ``None``
    to match ``OscTransmitterConfig.__post_init__``.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    """Accept real bools or recognised string forms; anything else → ``default``.

    Mirror of ``configuration._coerce_bool`` so the JSON-API parser path
    follows the same "wrong-type input → default" contract that
    ``GridConfig.__post_init__`` (and every other ``_coerce_*`` helper)
    enforces. A loose ``bool(value)`` fallback would let a payload like
    ``{"origin_visible": 42}`` coerce to ``True`` and then pass through
    ``__post_init__`` unchallenged – the dataclass can't fall back to
    the declared default once the parser has already converted the
    type error away.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _as_int_list(value: Any, default: list[int]) -> list[int]:
    if value is None:
        return default
    if isinstance(value, str):
        if not value.strip():
            return default
        try:
            return [int(x.strip()) for x in value.split(",") if x.strip()]
        except ValueError:
            return default
    if isinstance(value, (list, tuple)):
        try:
            return [int(x) for x in value]
        except (TypeError, ValueError):
            return default
    return default


def _as_ip_list(value: Any, default: list[str]) -> list[str]:
    """Parse a list of IPv4 addresses, the OSC listener's only family.

    Accepts either a comma-separated form-field string or a JSON list.
    Semantics are careful around the allow-all sentinel because empty
    list means "allow all" in ``OscInputHandler`` – the parser must not
    fail open on a user typo:

    - Explicit empty (``""`` or ``[]``) → return ``[]`` (caller intends
      to clear the allowlist).
    - Submitted value is non-empty but no entry is an IPv4 address →
      return the caller-supplied ``default`` unchanged. Returning ``[]``
      here would silently disable the filter, turning a single typo
      (``192.168.1.999``) or an IPv6 entry into "accept from any host".
    - Submitted value has at least one IPv4 entry → return that subset
      (every other entry, IPv6 included, is dropped silently).
    - Non-string, non-list input → return ``default``.
    """
    raw: list[str]
    if isinstance(value, str):
        if not value.strip():
            return []
        raw = [x.strip() for x in value.split(",") if x.strip()]
    elif isinstance(value, (list, tuple)):
        if not value:
            return []
        raw = [str(x).strip() for x in value if str(x).strip()]
    else:
        return default

    # ``raw`` may still be empty here (e.g., value was a whitespace-only
    # CSV like "   ,  ,"). Treat that as "explicit empty" – the user
    # clearly tried to type something but it all whitespaced out.
    if not raw:
        return []

    cleaned = [entry for entry in raw if is_ipv4_literal(entry)]
    # Fail closed: a non-empty submission that yields zero valid IPs
    # looks like a typo, not "clear the filter". Preserving ``default``
    # keeps whatever the operator had configured.
    if not cleaned:
        return default
    return cleaned


_FieldParser = Callable[[Any, Any], Any]


# The sections with axis settings.
_AXES_SECTIONS = frozenset({"psn", "otp_output", "rttrpm_output"})

_OUTPUT_AXES_PARSERS: dict[str, _FieldParser] = {
    OUTPUT_AXES_FIELDS[0]: _as_str,
    **dict.fromkeys(OUTPUT_AXES_FIELDS[1:], _as_bool),
}

_SECTION_FIELD_PARSERS: dict[str, dict[str, _FieldParser]] = {
    "camera": {
        "pos_x": _as_float,
        "pos_y": _as_float,
        "pos_z": _as_float,
        "pitch": _as_float,
        "yaw": _as_float,
        "roll": _as_float,
        "fov": _as_float,
        "lens_k1": _as_float,
        "lens_k2": _as_float,
        "lens_cx": _as_float,
        "lens_cy": _as_float,
        "calibration_mode": _as_str,
        "calibration_marks": _as_json_list,
        "calibration_height": _as_optional_measured,
        "calibration_lens_rating": _as_str,
        "calibration_time": _as_str,
        "calibration_source": _as_str,
        "calibration_point_accuracy_mm": _as_number,
    },
    "grid": {
        "visible": _as_bool,
        "width": _as_float,
        "depth": _as_float,
        "spacing": _as_float,
        "x_offset": _as_float,
        "y_offset": _as_float,
        "z_offset": _as_float,
        # Empty ``max_height`` clears to 0 (unset), not preserve-current;
        # see ``_as_float_or_zero``.
        "max_height": _as_float_or_zero,
        "color": _as_str,
        "thickness": _as_positive_int,
        "transparency": _as_float,
        "origin_visible": _as_bool,
        "origin_length": _as_float,
        "origin_thickness": _as_int,
    },
    "movement": {
        "min_speed": _as_float,
        "max_speed": _as_float,
        "move_speed": _as_float,
        "default_pos_x": _as_float,
        "default_pos_y": _as_float,
        "default_pos_z": _as_float,
        "control_frame": _as_str,
        "control_heading": _as_heading,
        **{
            f"{profile}_{key}": _as_int
            for profile in SUGGESTED_PREDICTION_PROFILES
            for key in ("prediction_ms", "return_ms", "smoothing_ms")
        },
        **{f"{profile}_reversal": _as_str for profile in SUGGESTED_PREDICTION_PROFILES},
    },
    "marker": {
        "marker_style": _as_str,
        "cone_base_diameter": _as_float,
        "cone_top_diameter": _as_float,
        "cone_thickness": _as_int,
        "cone_filled": _as_bool,
        "cone_opacity": _as_float,
        "cone_shaded": _as_bool,
        "ball_visible": _as_bool,
        "ball_size": _as_float,
        "transparency": _as_float,
        "crosshair_visible": _as_bool,
        "crosshair_size": _as_float,
        "crosshair_color": _as_str,
        "crosshair_thickness": _as_int,
        "z_line": _as_bool,
        "z_line_thickness": _as_int,
        "ground_circle": _as_bool,
        "ground_circle_size": _as_float,
        "ground_circle_filled": _as_bool,
        "z_display_from_stage": _as_bool,
        "predicted_position_visible": _as_bool,
        "remote_input_visible": _as_bool,
        "remote_output_visible": _as_bool,
    },
    "controller": {
        "enabled": _as_bool,
        "keyboard_enabled": _as_bool,
        "mouse_enabled": _as_bool,
        "mouse_hysteresis_px": _as_int,
        "mouse_smoothing": _as_float,
        "mouse_max_y": _as_float,
        "mouse_wheel_z_enabled": _as_bool,
        "mouse_wheel_invert": _as_bool,
        "mouse_wheel_z_step": _as_float,
        "mouse_double_click_reset": _as_bool,
        "deadzone": _as_float,
        "invert_y": _as_bool,
        "curve": _as_str,
        "button_name_style": _as_str,
        "btn_reset": _as_str,
        "btn_toggle_help": _as_str,
        "btn_speed_down": _as_str,
        "btn_speed_up": _as_str,
        "btn_move_z_down": _as_str,
        "btn_move_z_up": _as_str,
        "btn_toggle_zones": _as_str,
        "btn_next_marker": _as_str,
        "btn_prev_marker": _as_str,
        "btn_settings": _as_str,
        "btn_menu_confirm": _as_str,
        "btn_menu_cancel": _as_str,
        "btn_clear_messages": _as_str,
        "btn_pathfinder": _as_str,
        "btn_toggle_paths": _as_str,
        "btn_prediction_up": _as_str,
        "btn_prediction_down": _as_str,
        "move_xy_stick": _as_str,
        "marker_fader_stick": _as_str,
        "marker_fader_max_speed_s": _as_float,
        "map_a": _as_str,
        "map_b": _as_str,
        "map_x": _as_str,
        "map_y": _as_str,
        "map_back": _as_str,
        "map_start": _as_str,
        "map_lb": _as_str,
        "map_rb": _as_str,
        "map_dpad_up": _as_str,
        "map_dpad_down": _as_str,
        "map_dpad_left": _as_str,
        "map_dpad_right": _as_str,
        "key_move_layout": _as_str,
        "key_move_z_up": _as_str,
        "key_move_z_down": _as_str,
        "key_reset": _as_str,
        "key_toggle_help": _as_str,
        "key_toggle_zones": _as_str,
        "key_speed_down": _as_str,
        "key_speed_up": _as_str,
        "key_next_marker": _as_str,
        "key_prev_marker": _as_str,
        "key_settings": _as_str,
        "key_clear_messages": _as_str,
        "key_pathfinder": _as_str,
        "key_toggle_paths": _as_str,
        "key_prediction_up": _as_str,
        "key_prediction_down": _as_str,
        "keyboard_layout": _as_str,
        "keyboard_variant": _as_str,
    },
    "osc": {
        "enabled": _as_bool,
        "port": _as_int,
        "allowed_sender_ips": _as_ip_list,
        "multicast_group": _as_str,
        "listen_iface": _as_str,
    },
    "operator_messages": {
        "enabled": _as_bool,
        "position": _as_str,
        "max_visible": _as_int,
        "route_by_marker": _as_bool,
        "scale": _as_float,
    },
    "touch_remote": {
        "enabled": _as_bool,
        "stick_curve": _as_float,
        "stick_dead_zone": _as_float,
        "z_step_m": _as_float,
        "z_notch_px": _as_int,
    },
    "otp_output": {
        "enabled": _as_bool,
        "port": _as_int,
        "source_iface": _as_str,
        "system_number": _as_int,
        "priority": _as_int,
        **_OUTPUT_AXES_PARSERS,
    },
    "rttrpm_output": {
        "enabled": _as_bool,
        "host": _as_str,
        "port": _as_int,
        "fps": _as_positive_int,
        "context": _as_int,
        **_OUTPUT_AXES_PARSERS,
    },
}

# Gamepad / keyboard / mouse are slices of the same ControllerConfig; they
# share the "controller" parser map and rely on _apply_parsed_updates
# ignoring fields that aren't present in the submitted form.
_SECTION_FIELD_PARSERS["gamepad"] = _SECTION_FIELD_PARSERS["controller"]
_SECTION_FIELD_PARSERS["keyboard"] = _SECTION_FIELD_PARSERS["controller"]
_SECTION_FIELD_PARSERS["mouse"] = _SECTION_FIELD_PARSERS["controller"]

# 3D Mouse: built from the shared axis / button constants so the parser map
# can't drift from the dataclass fields. Mirrored by FIELD_RULES["mouse3d"].
_mouse3d_parsers: dict[str, _FieldParser] = {
    "enabled": _as_bool,
    "curve": _as_str,
}
for _axis in MOUSE3D_AXES:
    _mouse3d_parsers[f"map_{_axis}"] = _as_str
    _mouse3d_parsers[f"sens_{_axis}"] = _as_float
    _mouse3d_parsers[f"deadzone_{_axis}"] = _as_float
    _mouse3d_parsers[f"invert_{_axis}"] = _as_bool
for _btn in MOUSE3D_BUTTON_FIELDS:
    _mouse3d_parsers[_btn] = _as_button_index
_SECTION_FIELD_PARSERS["mouse3d"] = _mouse3d_parsers


_TRIGGER_ZONES_FIELD_PARSERS: dict[str, _FieldParser] = {
    "enabled": _as_bool,
    "show_overlay": _as_bool,
    "highlight_occupied": _as_bool,
    "eval_fps": _as_int,
    "debounce_ms": _as_int,
    "hysteresis": _as_float,
}


_PATHS_FIELD_PARSERS: dict[str, _FieldParser] = {
    "show_paths": _as_bool,
    "slide_time": _as_float,
}


_ZONE_FIELD_PARSERS: dict[str, _FieldParser] = {
    "name": _as_str,
    "color": _as_str,
    "trigger_source": _as_str,
    "osc_address_first_entry": _as_str,
    "osc_address_additional_entry": _as_str,
    "osc_address_partial_exit": _as_str,
    "osc_address_final_exit": _as_str,
    "destination_id": _as_str,
    "send_osc": _as_bool,
    "z_offset": _as_number,
    "raise_markers": _as_bool,
    "height_transition_s": _as_number,
}


def _parse_vertices(value: Any, current: list[list[float]]) -> list[list[float]]:
    """Accept a list of [x, y] pairs and return cleaned float pairs.

    Falls back to ``current`` when ``value`` is not a list. This mirrors the
    other zone field parsers (they keep the existing value on a type mismatch
    rather than destructively blanking it) and prevents a malformed client
    payload – e.g. ``{"vertices": null}`` – from silently wiping a polygon.
    """
    if not isinstance(value, list):
        return current
    cleaned: list[list[float]] = []
    for v in value:
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            try:
                cleaned.append([float(v[0]), float(v[1])])
            except (TypeError, ValueError):
                continue
    return cleaned


def _parse_triggered_by(value: Any, current: list[int]) -> list[int]:
    """Per-zone marker filter. Coerce a JSON list of int-like values to
    ``list[int]``; fall back to ``current`` on a non-list shape.

    Accepts ``[0, 1, 5]`` or string ints ``["0", "1"]``. Empty list means
    "clear the filter"; ``null``/scalar/dict means "leave it alone".
    """
    if not isinstance(value, list):
        return current
    cleaned: list[int] = []
    for entry in value:
        try:
            cleaned.append(int(entry))
        except (TypeError, ValueError):
            continue
    return cleaned


def _apply_zone_fields(zone: TriggerZoneConfig, data: Mapping[str, Any], *, partial: bool = False) -> None:
    """Apply a subset of fields from ``data`` to ``zone`` (no validation beyond types); *partial* for an update."""
    data = migrate_zone_keys(data, partial=partial)
    for field_name, parser in _ZONE_FIELD_PARSERS.items():
        if field_name in data:
            current = getattr(zone, field_name)
            setattr(zone, field_name, parser(data[field_name], current))
    if "vertices" in data:
        zone.vertices = _parse_vertices(data["vertices"], zone.vertices)
    # ``triggered_by`` is outside ``_ZONE_FIELD_PARSERS`` (its parser takes
    # a list, not a scalar). Absent key means "leave as is" so a partial
    # PUT can toggle ``send_osc`` without clearing the filter.
    if "triggered_by" in data:
        zone.triggered_by = _parse_triggered_by(data["triggered_by"], zone.triggered_by)
    zone.__post_init__()


def _entry_position(entries: Sequence[DetectionMaskConfig | TriggerZoneConfig], index: int) -> int | None:
    """Where the zone or mask a request means is in ``entries``; None when it is gone.

    A request naming its ``id`` means that one: a page drawn before another browser deleted one
    shows it at another position.
    """
    entry_id = request.query.get("id", "")
    if entry_id:
        found = _find_by_id(entries, entry_id)
        return found[0] if found else None
    return index if 0 <= index < len(entries) else None


def _entry_gone(kind: str) -> str:
    response.status = 404
    if request.query.get("id"):
        return json.dumps({"error": f"This {kind} was deleted somewhere else."})
    return json.dumps({"error": f"{kind.capitalize()} index out of range"})


def _apply_mask_fields(mask: DetectionMaskConfig, data: Mapping[str, Any]) -> None:
    """Apply a subset of fields from ``data`` to a detection mask.

    Mirrors :func:`_apply_zone_fields`: absent keys are left untouched so a
    partial PUT can toggle ``enabled`` without wiping the polygon. ``vertices``
    reuses the shared parser (normalised 0-1 frame coords).
    """
    if "name" in data:
        mask.name = _as_str(data["name"], mask.name)
    if "enabled" in data:
        mask.enabled = _as_bool(data["enabled"], mask.enabled)
    if "vertices" in data:
        mask.vertices = _parse_vertices(data["vertices"], mask.vertices)
    mask.__post_init__()


# Per-row OSC binding form parsers, top-level fields only. The trigger
# sub-table is parsed by :func:`_parse_trigger_subtable`; address + args
# arrive in a combined ``osc_message`` field (first whitespace token is
# the address, the rest are args).
_OSC_BINDING_FIELD_PARSERS: dict[str, _FieldParser] = {
    "enabled": _as_bool,
    "name": _as_str,
    # Connection is chosen via a shared OSC destination; empty = no
    # destination selected (the row skips sending).
    "destination_id": _as_str,
    # ``markers`` is a comma-separated list of marker ids / ``cN`` aliases /
    # ``all``; empty means "no default marker". ``_coerce_marker_tokens``
    # vets + canonicalises (``__post_init__`` re-runs it on save).
    "markers": lambda value, _default: _coerce_marker_tokens(value),
    # Default virtual fader: empty → ``None``, 1..8 preserved, junk collapses
    # to ``None`` in ``__post_init__``.
    "default_fader": _as_optional_int,
}


# Per-destination form parsers, mirroring the dataclass coercion.
_OSC_DESTINATION_FIELD_PARSERS: dict[str, _FieldParser] = {
    "name": _as_str,
    "host": _as_str,
    "port": _as_int,
    "protocol": _as_str,
    "framing": _as_str,
}


def _parse_osc_message(
    data: Mapping[str, Any],
    current_address: str,
    current_args: list[str],
) -> tuple[str, list[str]] | None:
    """Pull the combined ``osc_message`` form field into address + args.

    Web-form wrapper around :func:`openfollow.osc.parser.tokenize_osc_message`
    so OSC Output and Trigger Zones share one quote-aware tokeniser.

    Returns ``None`` when the form lacks an ``osc_message`` key, signalling
    "leave address + args alone" so a partial save (e.g. toggling
    ``enabled``) doesn't blank the message. Otherwise returns
    ``(address, args)`` (first token is the address; quoted strings stay
    single args: ``/cue/go "My Cue" 1.5`` → ``("/cue/go", ["My Cue", "1.5"])``).

    On unclosed-quote (``ValueError``), preserve ``current_address`` /
    ``current_args`` rather than corrupt the row. The blur validator gates
    Save, so reaching this at save-time means a POST bypassed validation.
    """
    if "osc_message" not in data:
        return None
    raw = _as_str(data["osc_message"], "").strip()
    if not raw:
        return ("", [])
    from openfollow.osc.parser import tokenize_osc_message

    try:
        return tokenize_osc_message(raw)
    except ValueError:
        return (current_address, list(current_args))


def _parse_trigger_subtable(
    data: Mapping[str, Any],
    current_kind: str,
) -> dict[str, Any]:
    """Pull the flat ``trigger.*`` form keys into the dict-shape that
    :func:`openfollow.configuration._trigger_from_dict` accepts.

    Strips the ``trigger.`` prefix into a sub-dict. The wire discriminator
    is ``trigger.type``; the dataclass field is ``kind``, so this emits
    ``"kind": <value>`` regardless of wire spelling. ``modifiers`` is a
    checkbox group (repeat-key in Bottle's ``MultiDict``), so callers pass
    a ``getall``-style accumulator. Falls back to ``current_kind`` when the
    form omits the discriminator (partial save). ``trigger.kind`` is read
    as a backwards-compatible alias for ``trigger.type``.
    """
    raw_kind = data.get("trigger.type", data.get("trigger.kind", current_kind))
    kind = _as_str(raw_kind, current_kind)
    out: dict[str, Any] = {"kind": kind}
    if kind == "stream":
        if "trigger.rate_hz" in data:
            out["rate_hz"] = _as_int(data["trigger.rate_hz"], 30)
        # send-always vs send-on-change mode + per-axis minimum-change
        # threshold (m). Both optional; omitting keeps the existing value.
        if "trigger.mode" in data:
            out["mode"] = _as_str(data["trigger.mode"], "always")
        if "trigger.min_change_m" in data:
            out["min_change_m"] = _as_float(
                data["trigger.min_change_m"],
                0.05,
            )
    elif kind == "hotkey":
        if "trigger.key" in data:
            out["key"] = _as_str(data["trigger.key"], "")
        # ``modifiers`` may be passed as a list (Bottle MultiDict
        # ``getall``) or a single-string fallback for tests using a
        # plain dict. Both shapes are accepted by the configuration
        # layer's ``HotkeyTrigger.__post_init__``.
        if "trigger.modifiers" in data:
            mods = data["trigger.modifiers"]
            if isinstance(mods, list):
                out["modifiers"] = mods
            else:
                out["modifiers"] = [mods] if mods else []
        if "trigger.edge" in data:
            out["edge"] = _as_str(data["trigger.edge"], "press")
    elif kind == "controller_button":
        if "trigger.button" in data:
            out["button"] = _as_str(data["trigger.button"], "")
        if "trigger.edge" in data:
            out["edge"] = _as_str(data["trigger.edge"], "press")
    elif kind == "midi_message":
        # The MIDI message type is ``trigger.midi_type`` (NOT ``trigger.type``,
        # which is the kind discriminator). Channel/number/value use the
        # "empty means Any" convention via ``_as_optional_int`` (``int | None``);
        # patch id is an int where ``0`` means "any patch".
        if "trigger.midi_type" in data:
            out["type"] = _as_str(data["trigger.midi_type"], "note_on")
        if "trigger.patch_id" in data:
            out["patch_id"] = _as_int(data["trigger.patch_id"], 0)
        if "trigger.midi_channel" in data:
            out["channel"] = _as_optional_int(
                data["trigger.midi_channel"],
                default=None,
            )
        if "trigger.midi_number" in data:
            out["number"] = _as_optional_int(
                data["trigger.midi_number"],
                default=None,
            )
        if "trigger.midi_value" in data:
            out["value"] = _as_optional_int(
                data["trigger.midi_value"],
                default=None,
            )
    elif kind == "fader_on_change":
        # ``rate_hz`` reuses the Stream wire key; ``_snap_to_valid_rate``
        # handles junk values.
        #
        # The change source is one combined dropdown,
        # ``trigger.fader_source``, whose option values are prefixed:
        # ``index:<n>`` (indexed virtual fader) or ``marker:<id>`` (a
        # per-controlled-marker gamepad fader). Pack ONLY the chosen
        # discriminator; the apply path rebuilds via ``_trigger_from_dict``,
        # so the other field falls back to its default (``marker_id`` → 0,
        # ``fader`` → 1). The bare ``trigger.fader`` key is read as a
        # back-compat fallback.
        source = data.get("trigger.fader_source")
        if isinstance(source, str) and source.startswith("marker:"):
            out["marker_id"] = _as_int(source[len("marker:") :], 0)
        elif isinstance(source, str) and source.startswith("index:"):
            out["fader"] = _as_int(source[len("index:") :], 1)
        elif "trigger.fader" in data:
            out["fader"] = _as_int(data["trigger.fader"], 1)
        if "trigger.rate_hz" in data:
            out["rate_hz"] = _as_int(data["trigger.rate_hz"], 30)
    return out


def _effective_default_marker_id(
    markers: list[str],
    registered: frozenset[int],
) -> int | None:
    """Pick a representative default-marker id for the unresolved-pill
    heuristic from a row's ``markers`` tokens.

    A bare ``[x]`` resolves at runtime when the row names *any* usable
    default marker. ``all`` / ``cN`` are dynamic – treated as resolvable
    whenever the station controls at least one marker (the controller
    drives a controlled marker; ``all`` enumerates them). Numeric tokens
    count only when controlled. Returns the lowest candidate id, or
    ``None`` when nothing usable is named (so ``[x]`` shows unresolved)."""
    candidates: set[int] = set()
    has_dynamic = False
    for token in markers:
        if token == MARKER_TOKEN_ALL or token.startswith("c"):
            has_dynamic = True
            continue
        mid = int(token)
        if mid in registered:
            candidates.add(mid)
    if has_dynamic and registered:
        candidates.update(registered)
    return min(candidates) if candidates else None


def _catalog_marker_label(mid: int, catalog: Any) -> str:
    """``"<catalog name> (<id>)"``, falling back to ``Marker <id>``; a name that already carries
    the id as a number (``Marker 5``, ``Truss 5 SL``) is not repeated as ``(5)``."""
    entry = catalog.get(mid) if catalog is not None else None
    name = (entry.name.strip() if entry is not None and entry.name else "") or f"Marker {mid}"
    return name if re.search(rf"(?<!\d){mid}(?!\d)", name) else f"{name} ({mid})"


def _osc_binding_marker_label(token: str, catalog: Any) -> str:
    """Human label for one resolved ``markers`` token, shown in the row
    summary badge + the nested secondary chips: the catalog label for a
    numeric id, ``"Controller cN"`` for a controller alias."""
    if token.startswith("c"):
        return f"Controller {token}"
    return _catalog_marker_label(int(token), catalog)


def _camera_video_size(server: ConfigWebServer) -> tuple[int, int] | None:
    """The live video's size, which the Camera form's lens centre fields count in; ``None`` before any video."""
    size = (server.get_runtime_stats().get("video") or {}).get("resolution") or {}
    width, height = size.get("width"), size.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return width, height
    return None


def _shown_source_text(server: ConfigWebServer) -> str:
    """The video source the station shows, by input name and its credential-free label; "" before any."""
    from openfollow.video.inputs import get_input_class

    video = server.get_runtime_stats().get("video") or {}
    label = str(video.get("source_label") or "")
    input_cls = get_input_class(str(video.get("source_type") or ""))
    if input_cls is None or not label:
        return label
    name = input_cls.display_name
    return label if label.startswith(name) else f"{name}: {label}"


def _mouse3d_status_view(server: ConfigWebServer) -> dict[str, Any]:
    """The 3D Mouse status block from the main loop's latest stats snapshot."""
    return dict(server.get_runtime_stats().get("mouse3d") or {})


def _controller_slots_view(server: ConfigWebServer) -> dict[str, Any]:
    """The Controller Slots snapshot with each slot's marker named and coloured as its HUD card is:
    the catalog entry, or ``Marker <id>`` in the palette colour while the catalog has none."""
    controllers = dict(server.get_runtime_stats().get("controllers") or {})
    catalog = server.get_marker_catalog()
    items = []
    for item in controllers.get("items") or []:
        item = dict(item)
        if item.get("marker_id") is not None:
            mid = int(item["marker_id"])
            entry = catalog.get(mid) if catalog is not None else None
            item["marker_label"] = _catalog_marker_label(mid, catalog)
            item["marker_color"] = (
                entry.color if entry is not None else AUTO_PICK_ORDER[mid % len(AUTO_PICK_ORDER)].lower()
            )
        items.append(item)
    controllers["items"] = items
    controllers["marker_choices"] = [
        {"id": int(mid), "label": _catalog_marker_label(int(mid), catalog)}
        for mid in controllers.get("marker_choices") or []
    ]
    return controllers


def _osc_binding_marker_entry(
    token: str,
    catalog: Any,
    controlled_set: set[int],
) -> dict[str, Any]:
    """One marker chip: its label plus whether this station controls it.

    Controller aliases (``cN``) resolve to a controlled marker at runtime, so
    they're always reported controlled; only an explicit numeric id can be
    uncontrolled (its send is dropped at runtime → the chip is marked)."""
    controlled = True if token.startswith("c") else int(token) in controlled_set
    return {"label": _osc_binding_marker_label(token, catalog), "controlled": controlled}


def _osc_binding_marker_display(
    cfg: AppConfig,
    catalog: Any,
) -> dict[str, dict[str, Any]]:
    """Per-row marker display data for the bindings partial.

    Each entry is ``{"header": <str|None>, "nested": [<chip>, …],
    "markers_unusable": <bool>}`` where a chip is ``{"label",
    "controlled"}``:

    - **0 markers** → no header, no nested.
    - **1 marker** → shown inline in the header badge (no nested list);
      there's no "primary vs secondary" to confuse.
    - **>1 markers** → *every* marker (primary included) renders as a nested
      chip so they read uniformly; no header badge.

    ``all`` expands to one chip per controlled marker. ``markers_unusable``
    is ``True`` when the row names markers but this station controls none of
    them (it can't send any) – the template reddens the row's status dot
    from it, and each nested chip carries its own flag."""
    controlled = sorted(cfg.controlled_marker_ids)
    controlled_set = set(controlled)
    out: dict[str, dict[str, Any]] = {}
    for row in cfg.osc_transmitters.transmitters:
        markers = row.markers
        if markers == [MARKER_TOKEN_ALL]:
            chips = [{"label": _osc_binding_marker_label(str(mid), catalog), "controlled": True} for mid in controlled]
        else:
            chips = [_osc_binding_marker_entry(t, catalog, controlled_set) for t in markers]
        out[row.id] = {
            "header": chips[0]["label"] if len(chips) == 1 else None,
            "nested": chips if len(chips) > 1 else [],
            "markers_unusable": bool(chips) and not any(c["controlled"] for c in chips),
        }
    return out


# Causes the ``markers`` field can actually fix.
_MARKER_BLUR_REASONS: frozenset[str] = frozenset({"default_marker", "explicit_marker"})


def _osc_binding_unresolved_blur_error(
    query: Mapping[str, Any],
    cfg: AppConfig,
    *,
    field_name: str = "osc_message",
) -> str | None:
    """Surface inline blur errors for unresolved placeholders on the
    ``osc_binding`` form.

    A default-marker placeholder needs ``marker_id`` set AND registered;
    an explicit ``[x:markerN]`` needs ``N`` registered. Reads message +
    marker_id from the form's ``hx-vals`` payload (``query``) and the
    registry from ``cfg.controlled_marker_ids``. ``None`` means no inline
    error to surface.
    """
    # Reuse ``_parse_osc_message`` so blur tokenisation tracks the Save
    # path 1:1. It returns ``None`` only when ``osc_message`` is missing;
    # treat that as an empty message (no inline error).
    parsed = _parse_osc_message(query, "", [])
    if parsed is None:
        return None
    address, args = parsed
    if not address and not args:
        return None
    registered = frozenset(cfg.controlled_marker_ids)
    markers = _coerce_marker_tokens(query.get("markers", ""))
    marker_id = _effective_default_marker_id(markers, registered)
    from openfollow.osc.template import (
        compile_template,
        unresolved_placeholder_reasons,
    )

    seen: set[str] = set()
    by_reason: dict[UnresolvedReason, list[str]] = {}
    for tpl in (address, *args):
        for entry in unresolved_placeholder_reasons(
            compile_template(tpl),
            default_marker_id=marker_id,
            registered_marker_ids=registered,
            grid_max_height=cfg.grid.max_height,
        ):
            if entry.token not in seen:
                by_reason.setdefault(entry.reason, []).append(entry.token)
                seen.add(entry.token)
    # One sentence per cause, each naming the control that fixes it.
    # Order is fixed rather than first-seen so the message reads the same
    # however the operator ordered the arguments.
    templates: dict[UnresolvedReason, str] = {
        "default_marker": (
            "{tokens} needs a default marker. Set 'Default markers' to a controlled id, "
            "a controller alias (c1, c2, …), or 'all'."
        ),
        "explicit_marker": "{tokens} references a marker that isn't registered.",
        "grid_height": "{tokens} needs Grid → Maximum Height set to a non-zero value.",
    }
    # The markers field can only act on the marker causes; a grid-height
    # sentence there would describe a control it has no bearing on.
    actionable = _MARKER_BLUR_REASONS if field_name == "markers" else None
    parts: list[str] = [
        templates[reason].format(tokens=", ".join(by_reason[reason]))
        for reason in _UNRESOLVED_CAUSE_ORDER
        if reason in by_reason and (actionable is None or reason in actionable)
    ]
    # Guard the join, not the token set: a reason with no entry above
    # would otherwise render an empty warning span.
    if not parts:
        return None
    return " ".join(parts)


def _virtual_fader_names_for_form(cfg: AppConfig) -> list[tuple[int, str]]:
    """List of ``(index, display_name)`` pairs for the OSC binding form's
    fader dropdowns.

    Display name falls back to ``"Fader N"`` when unset.
    ``VirtualFadersConfig.__post_init__`` pads/trims to
    :data:`VIRTUAL_FADER_COUNT`, so a plain ``enumerate`` yields exactly
    that many rows without a bounds check.
    """
    return [(idx, fader.name.strip() or f"Fader {idx}") for idx, fader in enumerate(cfg.virtual_faders.faders, start=1)]


def _marker_fader_names_for_form(
    server: ConfigWebServer,
) -> list[tuple[int, str]]:
    """List of ``(marker_id, display_name)`` pairs for the OSC binding
    form's Fader-on-Change dropdown – the per-controlled-marker gamepad
    faders, shown beside the eight indexed faders.

    Uses ``server.marker_fader_values()`` so labels match the MIDI page.
    Name falls back to ``"Marker N"`` with no catalog entry. Empty when no
    markers are controlled or no substrate is wired.
    """
    return [
        (entry["marker_id"], entry["name"] or f"Marker {entry['marker_id']}") for entry in server.marker_fader_values()
    ]


def _midi_patches_for_form(cfg: AppConfig) -> list[dict[str, Any]]:
    """MIDI patches for the source/trigger dropdowns.

    Returns ``[{"id": <int>, "label": "<id> – <alias or port name>"}]`` in the
    operator's MIDI page order, so a patch is selectable by id even before
    it's named. The dropdown's value is the patch id; ``0`` is "any patch".
    """
    return [{"id": patch.id, "label": patch.label} for patch in cfg.midi.patches if patch.id >= 1]


def _midi_device_context(cfg: AppConfig, devices: list[dict[str, Any]]) -> dict[str, Any]:
    """The connected devices and, per patch id, the one its Device dropdown selects."""
    return {"discovered_devices": devices, "bound_devices": bound_identifiers(cfg.midi.patches, devices)}


def _osc_binding_form_sources(cfg: AppConfig) -> dict[str, Any]:
    """Bundled fader / device-alias lists for the OSC binding trigger forms.

    Hoisted out of ``index.tpl`` so the template doesn't import private
    helpers. The same dict feeds the section refresh path so initial render
    and HTMX re-renders see identical data.
    """
    return {
        "virtual_fader_names": _virtual_fader_names_for_form(cfg),
        "midi_patches": _midi_patches_for_form(cfg),
    }


def _render_midi_capture_status(
    cfg: AppConfig,
    row_id: str,
    poll: dict[str, Any],
) -> Any:
    """Render the MIDI Learn capture status partial for the given row.

    The captured branch needs the full ``valid_midi_types`` list and
    device aliases so the OOB-swap fragments re-render the trigger form's
    selects with the matched option pre-selected; a flat
    ``<option value="X" selected>`` would clobber the rest of the dropdown.
    """
    from openfollow.configuration import VALID_MIDI_MESSAGE_TYPES

    return template(
        "partials/osc_midi_capture_status",
        row_id=row_id,
        poll=poll,
        valid_midi_types=VALID_MIDI_MESSAGE_TYPES,
        midi_patches=_midi_patches_for_form(cfg),
    )


def _render_midi_fader_capture_status(
    cfg: AppConfig,
    fader_index: int,
    poll: dict[str, Any],
) -> Any:
    """Render the Fader Learn capture status partial.

    Sibling to :func:`_render_midi_capture_status` for the fader detail
    form's Learn button. The captured branch needs ``midi_patches`` and
    ``valid_fader_midi_types`` so the OOB-swap fragments can re-render the
    fader's Patch / Type selects with the matched option pre-selected.
    """
    from openfollow.configuration import VALID_FADER_MIDI_TYPES

    return template(
        "partials/midi_fader_capture_status",
        fader_index=fader_index,
        poll=poll,
        valid_fader_midi_types=VALID_FADER_MIDI_TYPES,
        midi_patches=_midi_patches_for_form(cfg),
    )


# The order an operator works through placeholder causes. The badge and
# the blur message both follow it, so they never lead with different
# problems.
_UNRESOLVED_CAUSE_ORDER: tuple[UnresolvedReason, ...] = (
    "default_marker",
    "explicit_marker",
    "grid_height",
)

# Faults shown on a collapsed row before the rest are counted.
_MAX_VISIBLE_FAULTS = 3


def _row_fault_labels(
    row: OscTransmitterConfig,
    *,
    entries: Sequence[UnresolvedPlaceholder],
    destination_ids: frozenset[str],
    markers_unusable: bool,
) -> tuple[str, ...]:
    """Every reason this row can never fire, worded for the operator.

    Empty when the row is fine. ``entries`` is the row's already-scanned
    unresolved set, so the caller pays for one scan. Callers render the
    first :data:`_MAX_VISIBLE_FAULTS` and count the rest, so the order is
    the fix order rather than the order the faults were found.
    """
    faults: list[str] = []
    if not row.destination_id or row.destination_id not in destination_ids:
        faults.append("No destination")
    if markers_unusable:
        faults.append("No controlled marker")

    causes = {e.reason for e in entries}
    for cause in _UNRESOLVED_CAUSE_ORDER:
        if cause not in causes:
            continue
        if cause == "default_marker":
            # An unusable marker list is why the default won't resolve;
            # naming both spends a slot on one fix.
            if not markers_unusable:
                faults.append("No default marker")
        elif cause == "explicit_marker":
            missing = sorted({e.marker_id for e in entries if e.reason == cause and e.marker_id is not None})
            # Every cause must yield a label, or the row reads as healthy
            # while it can never fire. An entry without its id still says so.
            if missing:
                ids = ", ".join(str(m) for m in missing)
                faults.append(f"Marker{'s' if len(missing) > 1 else ''} {ids} not registered")
            else:
                faults.append("Marker not registered")
        else:
            faults.append("Grid Maximum Height not set")
    return tuple(faults)


def _row_fault_summary(faults: Sequence[str]) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    """``(visible, overflow_phrase, all)`` for one row.

    The phrase is empty when everything fits. ``all`` rides along for the
    assistive-tech list, which is never truncated.
    """
    full = tuple(faults)
    visible = full[:_MAX_VISIBLE_FAULTS]
    hidden = len(full) - len(visible)
    if hidden <= 0:
        return visible, "", full
    return visible, f"+{hidden} more error{'s' if hidden > 1 else ''}", full


def _row_unresolved_entries(
    row: OscTransmitterConfig,
    registered_marker_ids: frozenset[int],
    *,
    grid_max_height: float = 0.0,
) -> tuple[UnresolvedPlaceholder, ...]:
    """Every unresolved placeholder in ``row``'s address + args, in
    address-then-args appearance order, first occurrence of each token.

    The one scan behind the pill list, the tooltip's cause map, and the
    row's fault labels.
    """
    from openfollow.osc.template import (
        compile_template,
        unresolved_placeholder_reasons,
    )

    effective_marker_id = _effective_default_marker_id(row.markers, registered_marker_ids)
    out: list[UnresolvedPlaceholder] = []
    seen: set[str] = set()
    for tpl in (row.address, *row.args):
        for entry in unresolved_placeholder_reasons(
            compile_template(tpl),
            default_marker_id=effective_marker_id,
            registered_marker_ids=registered_marker_ids,
            grid_max_height=grid_max_height,
        ):
            if entry.token not in seen:
                out.append(entry)
                seen.add(entry.token)
    return tuple(out)


def _row_unresolved_placeholders(
    row: OscTransmitterConfig,
    registered_marker_ids: frozenset[int],
    *,
    grid_max_height: float = 0.0,
) -> tuple[str, ...]:
    """Bracketed placeholder tokens in ``row``'s address + args that can't
    resolve given the row's ``markers`` and the registered-marker registry.

    The web bindings partial uses this to:

    - Render unresolved pills with ``data-unresolved="true"``.
    - Mark the ``Enabled`` checkbox ``data-osc-unresolved="true"`` so the
      POST handler coerces ``enabled=False`` until the operator resolves
      the dependency. A custom attribute (not ``aria-invalid``) is used so
      the shared ``refreshFormGate`` doesn't disable Save on first render
      (it keys off ``aria-invalid``), keeping the "Save with enabled=False"
      workflow available.

    The token half of :func:`_row_unresolved_entries`.
    """
    return tuple(e.token for e in _row_unresolved_entries(row, registered_marker_ids, grid_max_height=grid_max_height))


def _apply_osc_binding_fields(
    row: OscTransmitterConfig,
    data: Mapping[str, Any],
    *,
    registered_marker_ids: frozenset[int] | None = None,
    grid_max_height: float = 0.0,
) -> None:
    """Apply a posted form to one OSC binding row. Mirrors
    :func:`_apply_zone_fields` – type-coerces top-level fields, parses the
    trigger sub-table separately, then re-runs ``__post_init__``.

    When ``registered_marker_ids`` is supplied, coerces ``row.enabled =
    False`` if the row's templates reference any unresolved placeholder,
    so the row stays inert at the transport layer until the dependency
    resolves. Callers without the registry pass ``None`` to skip the gate.
    """
    for field_name, parser in _OSC_BINDING_FIELD_PARSERS.items():
        if field_name in data:
            current = getattr(row, field_name)
            setattr(row, field_name, parser(data[field_name], current))
    parsed_message = _parse_osc_message(data, row.address, row.args)
    if parsed_message is not None:
        row.address, row.args = parsed_message
    # ``trigger.*`` keys present → re-parse the whole trigger sub-table.
    if any(k.startswith("trigger.") for k in data):
        current_kind = getattr(row.trigger, "kind", "stream")
        row.trigger = _parse_trigger_subtable(data, current_kind)
    row.__post_init__()
    if registered_marker_ids is not None and row.enabled:
        if _row_unresolved_placeholders(
            row,
            registered_marker_ids,
            grid_max_height=grid_max_height,
        ):
            row.enabled = False


def _apply_osc_destination_fields(
    dest: OscDestinationConfig,
    data: Mapping[str, Any],
) -> None:
    """Type-coerce posted fields onto a destination, then re-run
    ``__post_init__`` so bounds / choices match a TOML load."""
    for field_name, parser in _OSC_DESTINATION_FIELD_PARSERS.items():
        if field_name in data:
            current = getattr(dest, field_name)
            setattr(dest, field_name, parser(data[field_name], current))
    dest.__post_init__()


_DETECTION_FIELD_PARSERS: dict[str, _FieldParser] = {
    "enabled": _as_bool,
    "model": _as_str,
    "storage_path": lambda value, default: _as_str(value, default).strip(),
    "confidence": _as_float,
    "interval_ms": _as_int,
    "show_boxes": _as_bool,
    "show_labels": _as_bool,
    "box_color": _as_str,
    "box_thickness": _as_int,
    "max_persons": _as_int,
    "pin_marker_id": _as_int,
    "smoothing": _as_float,
    "prediction": _as_float,
    "grace_period_ms": _as_int,
    "pin_mode": _as_str,
    "assist_radius_m": _as_float,
    "assist_strength": _as_float,
}


def _apply_parsed_updates(
    target: Any,
    data: Mapping[str, Any],
    parser_map: Mapping[str, _FieldParser],
) -> None:
    for field_name, parser in parser_map.items():
        if field_name not in data:
            continue
        current = getattr(target, field_name)
        setattr(target, field_name, parser(data[field_name], current))


def _is_valid_github_repo(value: str) -> bool:
    """Accept an ``owner/repo`` GitHub repository slug."""
    return bool(value and _GITHUB_REPO_RE.fullmatch(value.strip()))


def _is_valid_service_name(value: str) -> bool:
    candidate = value.strip()
    # Reject a leading ``-``: the value is appended to ``systemctl restart``
    # and a leading-dash token would otherwise be parsed as an option.
    if not candidate or candidate.startswith("-"):
        return False
    return bool(_SERVICE_NAME_RE.fullmatch(candidate))


def _service_unit_name(cfg: AppConfig) -> str:
    """The unit the updater restarts, falling back to the default when the
    configured name is unusable as an argv token."""
    name = cfg.update_service_name
    return name if _is_valid_service_name(name) else DEFAULT_UPDATE_SERVICE_NAME


def _autostart_unit_name() -> str:
    """The unit the boot switch acts on: the one this process runs under.

    Deliberately not ``update_service_name``. That field is writable over the
    web and ``service.enable`` is granted as ``systemctl enable *``, so reading
    the switch's target from config would make any syntactically valid unit
    enablable at boot by whoever can reach the page.
    """
    from openfollow.privilege.autostart import own_unit_name

    return own_unit_name(default=DEFAULT_UPDATE_SERVICE_NAME)


def _is_valid_web_pin(value: str) -> bool:
    """Empty (auth disabled) or 1-32 ASCII digits – mirrors the ``web_pin``
    FieldRule so a crafted POST can't persist a non-digit / over-length PIN."""
    return value == "" or (value.isascii() and value.isdigit() and len(value) <= 32)


def _config_dict_redacted(cfg: AppConfig) -> dict[str, Any]:
    """``asdict(cfg)`` with device-local fields removed, so they never leave the
    device via export / ``/api/config`` / peer broadcast.

    ``web_pin`` is the login credential – stripped so it never travels in
    cleartext. ``detection.storage_path`` is an absolute path that only makes
    sense on this host (a path from another machine would be unwritable here),
    so it is stripped too. ``marker_move_speeds`` is device-local and
    runtime-authoritative, so it is dropped as well. On import an absent value
    keeps the current one (``_apply_import_data`` restores them), so the
    round-trip can't clear them.
    """
    d = asdict(cfg)
    with_former_zone_keys(d["trigger_zones"])
    d.pop("web_pin", None)
    # Device-local, runtime-authoritative per-marker speeds never leave this box.
    d.pop("marker_move_speeds", None)
    # ``detection`` is always present (asdict of a dataclass field); drop the
    # host-local storage path so it never travels to another machine.
    d["detection"].pop("storage_path", None)
    # ``testpattern_selected_media`` is a device-local gallery item id; media
    # files never travel, so a foreign id would just dangle on another host.
    d.pop("testpattern_selected_media", None)
    d.pop("video_input_iface", None)
    # Names this box's adapters; on another station the same name is other hardware.
    d.pop("interface_labels", None)
    # Two stations must never claim one name through a copied config.
    d.pop("station_fqdn", None)
    # Locking is per station: a copied config must not lock or unlock another.
    d.pop("surface_locked", None)
    # Each station's own choice: a Simple station would clear an Advanced one's pins.
    d.pop("network_mode", None)
    # A NIC name on this box: on a peer it would repin OTP to whatever shares it.
    d["otp_output"].pop("source_iface", None)
    # ``osc.listen_iface`` names a NIC on this box. Carried to a station that
    # has no such adapter it reads as a pin that is down, which drops the OSC
    # multicast membership there until somebody finds the setting.
    d["osc"].pop("listen_iface", None)
    # This box's USB sockets and slots: on a peer they would rearrange its controllers.
    d["controller"].pop("slot_pins", None)
    d["controller"].pop("slot_markers", None)
    d["rttrpm_output"].pop("source_iface", None)
    d["touch_remote"].pop("enabled", None)
    # Set for this station's GPU and driver: on another station it would hide a working GL display.
    d["display"].pop("operator_screen", None)
    for name in _KEYBOARD_LAYOUT_FIELDS:
        d["controller"].pop(name, None)
    for dest in d["osc_destinations"]["destinations"]:
        dest.pop("source_iface", None)
    return d


# Sections that travel through the config export/import file (so a
# ``destination_id`` and its target move together) but are NEVER real-time
# shared between stations: each station keeps its own OSC routing + zones.
_BROADCAST_EXCLUDED_SECTIONS = frozenset(
    # ``interface_assignment`` names NICs on this box; copying it to a peer
    # would repin that peer's PSN and OTP to an interface it may not have.
    # ``features`` is set on each station by its own Save, never by a section broadcast.
    {"osc_destinations", "osc_transmitters", "trigger_zones", "interface_assignment", "features"},
)


def _strip_broadcast_excluded(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a full-config dict without the sections that must
    not be real-time-shared to peers (they still export/import via file)."""
    return {k: v for k, v in data.items() if k not in _BROADCAST_EXCLUDED_SECTIONS}


def _find_by_id[T](items: Sequence[T], item_id: str) -> tuple[int, T] | None:
    """Index-and-item lookup by ``.id`` for the id-keyed config lists (OSC
    transmitters, OSC destinations). ``None`` when nothing matches, so a route
    can 404 on stale UI state (a row deleted in another tab) without crashing.
    """
    for idx, item in enumerate(items):
        if getattr(item, "id", None) == item_id:
            return idx, item
    return None


def _swap_for_direction(items: MutableSequence[Any], idx: int, direction: str) -> bool:
    """Swap ``items[idx]`` one step ``"up"`` / ``"down"`` in place. No-op at
    the list edge or for an unknown direction. Returns ``True`` only when a
    swap actually happened, so the caller persists + flags ``saved`` on a real
    move rather than on a button-mash against the boundary."""
    target = idx
    if direction == "up" and idx > 0:
        target = idx - 1
    elif direction == "down" and idx < len(items) - 1:
        target = idx + 1
    if target == idx:
        return False
    items[idx], items[target] = items[target], items[idx]
    return True


# Fields that identify or connect THIS box rather than describe the show.
# A whole-config write (import, restore-defaults) carries them over from the
# running config: a foreign or default value locks the operator out of the web
# UI, moves the station off its interface, re-mints its identity, or points a
# path at a directory that does not exist here. One dot addresses a sub-config.
_DEVICE_IDENTITY_FIELDS: tuple[str, ...] = (
    "psn_source_iface",
    "web_pin",
    "web_port",
    "web_bind",
    "web_bind_iface",
    "station_fqdn",
    "network_mode",
    "station_id",
    "markers_catalog_path",
    "testpattern_selected_media",
    "detection.storage_path",
    "controller.slot_pins",
    "controller.slot_markers",
    # Set for this station's GPU and driver.
    "display.operator_screen",
)


def _device_field_owner(cfg: AppConfig, path: str) -> tuple[Any, str]:
    """Resolve a ``_DEVICE_IDENTITY_FIELDS`` path to ``(owner, attribute)``."""
    parent, _, name = path.rpartition(".")
    return (getattr(cfg, parent) if parent else cfg), name


def capture_device_identity(cfg: AppConfig) -> dict[str, Any]:
    """Snapshot the device-identity fields of *cfg*, as copies the snapshot owns."""
    out: dict[str, Any] = {}
    for path in _DEVICE_IDENTITY_FIELDS:
        owner, name = _device_field_owner(cfg, path)
        out[path] = copy.deepcopy(getattr(owner, name))
    return out


def restore_device_identity(cfg: AppConfig, snapshot: Mapping[str, Any]) -> None:
    """Write a :func:`capture_device_identity` snapshot back onto *cfg*."""
    for path, value in snapshot.items():
        owner, name = _device_field_owner(cfg, path)
        setattr(owner, name, value)


def restored_from_backup(restored: AppConfig, current: AppConfig) -> AppConfig:
    """*restored* with this station's identity, name and network access kept from *current*."""
    restore_device_identity(restored, capture_device_identity(current))
    restored.psn_system_name = current.psn_system_name
    restored.surface_locked = current.surface_locked
    # The kept mode decides: a Simple station never takes a pin back from its past.
    enforce_network_mode(restored)
    return restored


def _named_station(name: str, cfg: AppConfig) -> str:
    """*name*, or the station's original one for a cleared field, as the next start would have it."""
    return derive_station_name(cfg.station_id) if name.strip() in ("", "OpenFollow") else name


def _renamed(before: str, after: str) -> dict[str, str]:
    """What a restart under another station name changes: the name, and the web address that goes with it."""
    from openfollow.marker_catalog.station_name import station_name_to_hostname
    from openfollow.privilege.device_repair import current_hostname

    if before == after:
        return {}
    host = station_name_to_hostname(after)
    # The address follows the name only where the host already carries it.
    moves = bool(host) and station_name_to_hostname(before) == current_hostname() != host
    return {"station_name": after, **({"address": _station_url(f"{host}.local")} if moves else {})}


def reset_config_to_defaults(current_cfg: AppConfig) -> AppConfig:
    """Return a fresh ``AppConfig()`` carrying this device's identity over.

    The station name follows the preserved ``station_id`` the way a first run
    seeds it, so a reset leaves the name a fresh install would have shown
    instead of ``OpenFollow`` until the next restart re-derives it.
    """
    fresh = AppConfig()
    restore_device_identity(fresh, capture_device_identity(current_cfg))
    fresh.psn_system_name = derive_station_name(fresh.station_id)
    return fresh


# The query parameter marking a request as settings another station pushed.
PUSHED_FROM_PARAM = "from"
# Stations on 0.5.0-rc1 and earlier push every setting to the import with this query, and no name.
UNNAMED_PUSH_PARAM = "skip_restart"


def _pushed_by() -> str | None:
    """The pushing station's name, cleaned like a beacon's; ``None`` when this is no push."""
    if PUSHED_FROM_PARAM in request.query:
        return clean_peer_name(request.query.get(PUSHED_FROM_PARAM, "")).strip()
    if UNNAMED_PUSH_PARAM in request.query:
        return ""
    return None


# A push never names the station it lands on: each station keeps its own.
_PUSH_EXCLUDED_FIELDS = frozenset({"psn_system_name"})


def _without_station_name(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` without the fields that name a station, for a push."""
    return {key: value for key, value in data.items() if key not in _PUSH_EXCLUDED_FIELDS}


_SECTION_LABELS = {
    "mouse3d": "3D mouse",
    "osc": "OSC",
    "otp_output": "OTP output",
    "psn": "PSN",
    "rttrpm_output": "RTTrPM output",
}


def _section_label(section: str) -> str:
    return _SECTION_LABELS.get(section) or section.replace("_", " ").capitalize()


def _backup_before(config_path: str, kind: str, named_by: AppConfig | None = None) -> dict[str, str]:
    """Archive the settings ``kind`` is about to replace; the response fields reporting it.

    *named_by* names the archive and finds the catalog when the file does not read.
    A failed backup never blocks the change: the operator is told, and it is logged.
    Call it before taking ``_config_write_lock``: the main loop takes that lock too,
    and writing an archive to an SD card can take a while.
    """
    settings: dict[str, object] | None = None
    if named_by is not None:
        settings = {"psn_system_name": named_by.psn_system_name, "markers_catalog_path": named_by.markers_catalog_path}
    result = settings_backup.run_web_backup(Path(config_path), openfollow.__version__, kind, settings=settings)
    if result.error:
        logger.warning("Settings backup before %s failed, continuing: %s", kind, result.error)
        return {"backup_error": result.error}
    return {"backup": result.archive}


# Sub-config fields only a file import restores, normalised by the sub-config's ``__post_init__``
# as a config.toml load does: no section form the import goes through applies them.
_FILE_IMPORT_FIELDS: dict[str, tuple[str, ...]] = {
    "detection": ("masks", "masks_enabled"),
    "controller": (
        "button_raw_indices",
        "swap_triggers",
        "mapped_controller_name",
        "mapped_controller_guid",
        "button_name_style",
    ),
    "midi": ("patches",),
    "virtual_faders": ("faders",),
    "ui": ("developer_mode",),
    "paths": ("show_paths",),
    "network": ("backend",),
    "marker": _MARKER_VIEW_FIELDS,
}
# Read once at startup: the reload never applies them, so an import takes effect at the next start.
_STARTUP_ONLY_FIELDS = ("update_include_prereleases", "auto_update_check", "time_sync_server")


def _apply_file_import_data(cfg: AppConfig, data: dict[str, Any]) -> None:
    """Apply what a file import restores and a push leaves as it is.

    That is this station's own setup: its marker selection and prediction profiles, detection masks, the
    fields of every video input rather than only the running one's, its 3D Mouse,
    operator messages, MIDI patches, virtual faders, gamepad mapping, whether it
    draws paths and the predicted position, and the settings read at startup
    (network backend, update and time sync).
    """
    for name in ("controlled_marker_ids", "viewer_marker_ids", "parked_marker_ids"):
        if name in data:
            setattr(cfg, name, marker_id_list(data[name], path="imported settings", field_name=name))
    cfg.viewer_marker_ids = viewed_with_controlled(cfg.controlled_marker_ids, cfg.viewer_marker_ids)
    cfg.parked_marker_ids = parked_within(cfg.controlled_marker_ids, cfg.parked_marker_ids)
    if "marker_prediction_profiles" in data:
        cfg.marker_prediction_profiles = coerce_marker_prediction_profiles(data["marker_prediction_profiles"])

    from openfollow.video.inputs import get_registry

    video_fields = strip_device_local_fields("video_source", data)
    orientations = {name: getattr(cfg, name) for name in ORIENTATION_FIELDS}
    for input_cls in get_registry().values():
        input_cls.apply_config_fields(cfg, video_fields)
    coerce_orientations(cfg)
    _keep_held_orientations(cfg, video_fields, orientations)

    for section in ("mouse3d", "operator_messages"):
        if isinstance(data.get(section), dict):
            apply_section_data(cfg, section, data[section])

    for section, names in _FILE_IMPORT_FIELDS.items():
        raw = data.get(section)
        if not isinstance(raw, dict) or not any(name in raw for name in names):
            continue
        target = getattr(cfg, section)
        for name in names:
            if name in raw:
                setattr(target, name, raw[name])
        target.__post_init__()

    for name in _STARTUP_ONLY_FIELDS:
        if name in data:
            setattr(cfg, name, data[name])
    cfg.normalise_startup_settings()


def _apply_import_data(current_cfg: AppConfig, data: dict[str, Any], *, pushed: bool = False) -> AppConfig:
    """Build a new config from import data, preserving this device's identity.

    Each section is applied without its ``_DEVICE_LOCAL_FIELDS_BY_SECTION``,
    and the ``_DEVICE_IDENTITY_FIELDS`` are snapshotted before the section
    applies and written back after – a config from another box must not
    rewrite this station's interface, login or host paths. A file import
    (not *pushed*) also restores what ``_apply_file_import_data`` applies.
    """
    cfg = copy.deepcopy(current_cfg)
    device_identity = capture_device_identity(cfg)
    if not pushed and "video_source_type" in data and not any(name in data for name in ORIENTATION_FIELDS):
        # Exported before pictures could be turned, so its pose, pins and masks belong to an unturned one.
        data = {**data, **dict.fromkeys(ORIENTATION_FIELDS, DEFAULT_ORIENTATION)}

    # General section (top-level scalar fields)
    apply_section_data(cfg, "general", strip_device_local_fields("general", data))
    apply_section_data(cfg, "psn", strip_device_local_fields("psn", {k: data[k] for k in PSN_AXES_FIELDS if k in data}))

    # Before the camera and detection: a new picture orientation clears the calibration and turns the masks,
    # and the file's own then land on top.
    apply_section_data(cfg, "video_source", strip_device_local_fields("video_source", data))
    # Sections that are always live-reloadable. The grid goes before the camera, whose Simple pins it drops.
    for section in (
        "grid",
        "camera",
        "controller",
        "osc",
        "otp_output",
        "rttrpm_output",
        "detection",
        "touch_remote",
    ):
        if section in data and isinstance(data[section], dict):
            apply_section_data(cfg, section, strip_device_local_fields(section, data[section]))

    # OSC transmitters + destinations: rebuild the lists wholesale so the
    # references (a transmitter/zone ``destination_id``) and their targets
    # travel together through the config file. (They are excluded from
    # real-time peer broadcast – see ``_strip_broadcast_excluded``.)
    from openfollow.configuration import (
        OscDestinationsConfig,
        OscTransmittersConfig,
    )

    if "osc_transmitters" in data and isinstance(data["osc_transmitters"], dict):
        rows = data["osc_transmitters"].get("transmitters")
        if isinstance(rows, list):
            cfg.osc_transmitters = OscTransmittersConfig(transmitters=rows)
    if "osc_destinations" in data and isinstance(data["osc_destinations"], dict):
        dests = data["osc_destinations"].get("destinations")
        if isinstance(dests, list):
            # A pin names this station's NIC: keep ours by destination id and
            # never take the file's. A destination new to this station starts blank.
            pins = {dest.id: dest.source_iface for dest in cfg.osc_destinations.destinations}
            cfg.osc_destinations = OscDestinationsConfig(destinations=dests)
            for dest in cfg.osc_destinations.destinations:
                dest.source_iface = pins.get(dest.id, "")

    # Trigger zones: import global settings + zones list atomically
    if "trigger_zones" in data and isinstance(data["trigger_zones"], dict):
        tz_data = dict(data["trigger_zones"])
        raw_zones = tz_data.pop("zones", None)
        apply_section_data(cfg, "trigger_zones", tz_data)
        if isinstance(raw_zones, list):
            new_zones: list[TriggerZoneConfig] = []
            for item in raw_zones:
                if not isinstance(item, dict):
                    continue
                zone = TriggerZoneConfig(id=item.get("id", ""))
                _apply_zone_fields(zone, item)
                new_zones.append(zone)
            cfg.trigger_zones.zones = new_zones
            cfg.trigger_zones.__post_init__()

    if "paths" in data and isinstance(data["paths"], dict):
        apply_section_data(cfg, "paths", strip_device_local_fields("paths", data["paths"]))

    # Marker config feeds both "marker" and "movement" parser maps
    if "marker" in data and isinstance(data["marker"], dict):
        marker_data = dict(data["marker"])
        if "video_source_type" in data:
            # A whole export; a body naming single settings means the speeds it names.
            migrate_speed_defaults(marker_data)
        migrate_suggested_profiles(marker_data)
        apply_section_data(cfg, "marker", strip_device_local_fields("marker", marker_data))
        apply_section_data(cfg, "movement", strip_device_local_fields("movement", marker_data))

    # UI preferences (unit system + the Features list). Not device-local, so
    # they round-trip on import. ``ui`` is not a routable /section/<name> form,
    # so it is applied inline here, then __post_init__ coerces a crafted or
    # older station's payload like a TOML load.
    if "ui" in data and isinstance(data["ui"], dict):
        ui_data = dict(data["ui"])
        migrate_ui_keys(ui_data)
        # Assign the raw imported values and let __post_init__ coerce, so a
        # present-but-invalid field falls back to the *declared* default
        # exactly like a TOML load – not to this device's current value.
        # Absent fields are skipped, preserving the current.
        if "unit_system" in ui_data:
            cfg.ui.unit_system = ui_data["unit_system"]
        if "shown_features" in ui_data:
            cfg.ui.shown_features = ui_data["shown_features"]
        # What the list knew of says nothing about this station's own list.
        if "shown_features" in ui_data:
            cfg.ui.known_features = ui_data.get("known_features", FEATURE_KEYS)
        cfg.ui.__post_init__()

    # Fields not covered by any section
    if "window_width" in data:
        cfg.window_width = _as_int(data["window_width"], cfg.window_width)
    if "window_height" in data:
        cfg.window_height = _as_int(data["window_height"], cfg.window_height)

    if not pushed:
        _apply_file_import_data(cfg, data)

    restore_device_identity(cfg, device_identity)
    return cfg


def _load_json_body() -> Any:
    """Parse the request body as JSON.

    Returns the parsed value (dict, list, str, number, bool) or ``None`` on
    malformed/empty input. Callers are responsible for checking the type of
    the returned value – most routes expect a JSON object and must also
    reject non-dict inputs with HTTP 400.
    """
    try:
        data = json.loads(request.body.read().decode("utf-8"))
    except (ValueError, RecursionError):
        # Non-UTF-8 bytes, an integer literal past Python's digit limit and nesting
        # past the recursion limit are malformed bodies (400), not an uncaught 500.
        response.status = 400
        return None
    # JSON literal `null` parses to Python None without raising; treat it as
    # an invalid body and let callers' existing ``if data is None`` branches
    # surface the error with the correct 400 status.
    if data is None:
        response.status = 400
    return data


_WIZARD_LENS_KEYS = ("lens_k1", "lens_k2", "lens_cx", "lens_cy")


def _wizard_lens_coeffs(cam: Any) -> tuple[float, float, float, float]:
    """The lens ``(k1, k2, cx, cy)`` a wizard request names; absent reads as pinhole, a value that is no number raises.

    The centre is clamped and a pair that cannot follow the picture out to its corners is
    pulled back, as ``CameraConfig.__post_init__`` does.
    """
    if cam is None:
        return 0.0, 0.0, 0.0, 0.0
    if not isinstance(cam, dict):
        raise TypeError("camera must be an object")
    k1, k2, cx, cy = (_json_number(cam[key], key) if key in cam else 0.0 for key in _WIZARD_LENS_KEYS)
    return pull_back_to_valid(k1, k2, cx, cy)


# A band column per chord pixel at most, on a snapshot no wider than the wizard accepts.
_LENS_BAND_MAX_COLUMNS = 8192


def _json_luma(pixels: Any, rows: int, cols: int, name: str) -> Any:
    """A base64 string of ``rows * cols`` luma bytes as a float image; raises for a 400."""
    import numpy as np

    if not isinstance(pixels, str):
        raise TypeError(f"{name} must be a base64 string")
    try:
        buf = base64.b64decode(pixels, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{name} is not valid base64") from exc
    if len(buf) != rows * cols:
        raise ValueError(f"{name} does not match its size")
    return np.frombuffer(buf, dtype=np.uint8).reshape(rows, cols).astype(np.float64)


def _parse_lens_snap_body(
    data: Any,
) -> tuple[float, float, list[float], list[float], LumaBand, NearEdge | None]:
    """Validate a ``/api/wizard/lens/snap`` body; raises for the endpoint's 400."""
    from openfollow.scene.edge_snap import LINE_SAMPLE_FRACTIONS, MAX_BAND_HALF, MAX_BAND_STEP, MIN_BAND_HALF

    if not isinstance(data, dict):
        raise TypeError("body must be an object")
    img_w, img_h = _json_canvas(data)
    ends = [_json_point(data[key], key) for key in ("p0", "p1")]
    band = data["band"]
    if not isinstance(band, dict):
        raise TypeError("band must be an object")
    step, half, cols, rows = (_json_int(band[k], f"band {k}") for k in ("step", "half", "cols", "rows"))
    if not 1 <= step <= MAX_BAND_STEP:
        raise ValueError(f"band step must be within 1..{MAX_BAND_STEP}")
    if not MIN_BAND_HALF <= half <= MAX_BAND_HALF:
        raise ValueError(f"band half must be within {MIN_BAND_HALF}..{MAX_BAND_HALF}")
    if rows != 2 * half + 1:
        raise ValueError("band rows must be 2 * half + 1")
    if not 2 <= cols <= _LENS_BAND_MAX_COLUMNS:
        raise ValueError(f"band columns must be within 2..{_LENS_BAND_MAX_COLUMNS}")
    luma = _json_luma(band["data"], rows, cols, "band data")
    # A used suggestion names its own edge: its samples and its contrast side.
    near = None
    if data.get("near") is not None:
        raw = data["near"]
        if not isinstance(raw, dict):
            raise TypeError("near must be an object")
        samples = raw["points"]
        if not isinstance(samples, list) or len(samples) != len(LINE_SAMPLE_FRACTIONS):
            raise ValueError(f"near points must be a list of {len(LINE_SAMPLE_FRACTIONS)} points")
        polarity = _json_int(raw.get("polarity", 0), "near polarity")
        near = NearEdge(tuple((p[0], p[1]) for p in (_json_point(q, "near point") for q in samples)), polarity)
    return img_w, img_h, ends[0], ends[1], LumaBand(step, half, luma), near


# The scaled luma the edge suggestions are found in, at most (a snapshot scaled to the map width).
_LENS_EDGE_MAX_PIXELS = 2 * 1024 * 1024


def _parse_lens_edges_body(data: Any) -> tuple[float, float, int, Any, bool]:
    """Validate a ``/api/wizard/lens/edges`` body; raises for the endpoint's 400."""
    from openfollow.scene.edge_chains import edge_map_scale, edge_map_size

    if not isinstance(data, dict):
        raise TypeError("body must be an object")
    img_w, img_h = _json_canvas(data)
    scale, width, height = (_json_int(data[k], k) for k in ("scale", "width", "height"))
    if scale != edge_map_scale(img_w):
        raise ValueError(f"scale must be {edge_map_scale(img_w)} for this snapshot")
    if (width, height) != edge_map_size(img_w, img_h, scale):
        raise ValueError("width and height must be the snapshot scaled by scale")
    if width * height > _LENS_EDGE_MAX_PIXELS:
        raise ValueError("the scaled luma is too large")
    luma = _json_luma(data["data"], height, width, "data")
    return img_w, img_h, scale, luma, data.get("with_map") is True


_WIZARD_MAX_CANVAS = float(lens_calibrations.MAX_SIDE)


def _require_wizard_canvas(img_w: float, img_h: float) -> None:
    """Reject a degenerate or absurd canvas before the solver divides by it.

    Raises ``ValueError`` so the wizard endpoints surface a 400 instead of a
    500 from ``canvas_w / canvas_h`` (or the focal-length divide), and before
    a canvas of 1e170 overflows the Lens step's maths into a solve that never
    returns.
    """
    # math.isfinite rejects NaN/Inf, which a bare ``<= 0`` lets through
    # (``NaN <= 0`` is False) – json.loads accepts NaN/Infinity, so a crafted
    # body could otherwise feed non-finite dims into the solver and emit a
    # non-standard-JSON "NaN" response instead of a clean 400.
    if not all(math.isfinite(v) and 0.0 < v <= _WIZARD_MAX_CANVAS for v in (img_w, img_h)):
        raise ValueError(
            f"image_width and image_height must be within (0, {_WIZARD_MAX_CANVAS:g}], got {img_w}x{img_h}"
        )


def _json_number(value: Any, name: str) -> float:
    """A finite JSON number; a boolean, a string or an out-of-range integer raises."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is out of range") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _json_int(value: Any, name: str) -> int:
    number = _json_number(value, name)
    if not number.is_integer():
        raise ValueError(f"{name} must be a whole number")
    return int(number)


def _json_point(value: Any, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{name} must be [x, y]")
    return [_json_number(value[0], name), _json_number(value[1], name)]


def _parse_lens_opencv_body(data: Any) -> tuple[str, float, float, tuple[int, int] | None]:
    """Validate a ``/api/wizard/lens/opencv`` body; raises for the endpoint's 400."""
    from openfollow.scene.opencv_lens import MAX_SIDE

    if not isinstance(data, dict):
        raise TypeError("body must be an object")
    text = data["xml"]
    if not isinstance(text, str):
        raise TypeError("xml must be text")
    img_w, img_h = _json_canvas(data)
    if "calibration_width" not in data and "calibration_height" not in data:
        return text, img_w, img_h, None
    sides = [_json_int(data[key], key) for key in ("calibration_width", "calibration_height")]
    if not all(0 < side <= MAX_SIDE for side in sides):
        raise ValueError(f"The calibrated picture size must be two whole numbers from 1 to {MAX_SIDE}.")
    return text, img_w, img_h, (sides[0], sides[1])


def _json_canvas(data: dict[str, Any]) -> tuple[float, float]:
    img_w = _json_number(data["image_width"], "image_width")
    img_h = _json_number(data["image_height"], "image_height")
    _require_wizard_canvas(img_w, img_h)
    return img_w, img_h


def _wizard_marks(
    raw: Any, img_w: float, img_h: float, mode: str
) -> list[tuple[CalibrationMarkConfig, list[float] | None]]:
    """The posted marks with their pins in snapshot pixels (None when not pinned); malformed raises.

    The rules are the config's own, so a mark the Setup Wizard can solve with is one it can save.
    """
    if not isinstance(raw, list) or len(raw) > MAX_CALIBRATION_MARKS:
        raise ValueError(f"marks must be a list of at most {MAX_CALIBRATION_MARKS}")
    marks: list[tuple[CalibrationMarkConfig, list[float] | None]] = []
    for n, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"mark {n} must be an object")
        kind = entry.get("kind")
        if kind not in MARK_KINDS:
            raise ValueError(f"mark {n} needs a kind of known or triangulated")
        pin = None if entry.get("pin") is None else _json_point(entry.get("pin"), f"mark {n} pin")
        fields: dict[str, Any] = {
            "id": _json_int(entry.get("id"), f"mark {n} id"),
            "kind": kind,
            "z": _json_number(entry.get("z"), f"mark {n} z"),
            "pin": [] if pin is None else [pin[0] / img_w, pin[1] / img_h],
        }
        if kind == "known":
            fields["x"] = _json_number(entry.get("x"), f"mark {n} x")
            fields["y"] = _json_number(entry.get("y"), f"mark {n} y")
        else:
            for key in ("from_a", "from_b"):
                fields[key] = _json_int(entry.get(key), f"mark {n} {key}")
            for key in ("distance_a", "distance_b"):
                fields[key] = _json_number(entry.get(key), f"mark {n} {key}")
        mark = CalibrationMarkConfig(**fields)
        problem = mark.problem() or ("repeats an id" if any(m.id == mark.id for m, _ in marks) else "")
        if not problem and mode == "simple" and (mark.kind != "known" or mark.id > len(CALIBRATION_CORNERS)):
            problem = "is not one of Simple's four corners"
        if problem:
            raise ValueError(f"mark {n} {problem}")
        marks.append((mark, pin))
    kept, dropped = calibration_mark_drops([m for m, _ in marks])
    if dropped:
        raise ValueError(dropped[0])
    return marks


_SUPERSEDED = json.dumps({"error": "A newer calculation was requested."})


class _WizardSolveTurns:
    """The newest solve each Setup Wizard page asked for, so a fit the page has stopped waiting on stops early."""

    _PAGES_KEPT = 64

    def __init__(self) -> None:
        self._seqs: collections.OrderedDict[str, int] = collections.OrderedDict()
        self._lock = threading.Lock()

    def turn(self, data: dict[str, Any]) -> Callable[[], bool] | None:
        """Record this solve as its page's newest; the answer is whether a newer one has been asked for.

        None when the body names no page. A body naming only one of the two is malformed and raises.
        """
        page, seq = data.get("solve_page"), data.get("solve_seq")
        if page is None and seq is None:
            return None
        if not isinstance(page, str) or not 0 < len(page) <= 64:
            raise ValueError("solve_page must be a name of 1 to 64 characters")
        number = _json_int(seq, "solve_seq")
        with self._lock:
            self._seqs[page] = max(number, self._seqs.pop(page, number))
            while len(self._seqs) > self._PAGES_KEPT:
                self._seqs.popitem(last=False)

        def stale() -> bool:
            with self._lock:
                return self._seqs.get(page, number) != number

        return stale


def _repo_root_for_diagnostics() -> Path | None:
    """Return the OpenFollow repo root if this process is running from
    a git checkout, else ``None``. Used by the diagnostics bundle's
    runtime-versions section to surface the HEAD sha + branch +
    dirty flag – empty when the operator is running an installed
    package with no .git nearby."""
    candidate = Path(__file__).resolve().parent.parent.parent
    return candidate if (candidate / ".git").exists() else None


# Repo-root in a checkout; copied to /usr/share/openfollow by the .deb so the
# on-device browser reads these offline.
_SHARE_DOC_DIR = Path("/usr/share/openfollow")


def _bundled_doc_path(name: str) -> Path | None:
    """Path to a bundled repo-root doc (LICENSE / THIRD_PARTY_NOTICES.md), or None."""
    for candidate in (Path(__file__).resolve().parents[2] / name, _SHARE_DOC_DIR / name):
        if candidate.is_file():
            return candidate
    return None


def _license_file_path() -> Path | None:
    """Path to the bundled full-text ``LICENSE`` if present, else ``None``."""
    return _bundled_doc_path("LICENSE")


def _read_license_text() -> str | None:
    """Verbatim ``LICENSE`` text for inline /about display, or ``None``."""
    path = _license_file_path()
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _rendered_doc_html(name: str) -> str | None:
    """Rendered HTML of a bundled markdown doc, or ``None``."""
    path = _bundled_doc_path(name)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return render_help_markdown(text)


def _third_party_notices_html() -> str | None:
    return _rendered_doc_html("THIRD_PARTY_NOTICES.md")


def _written_offer_html() -> str | None:
    return _rendered_doc_html("WRITTEN_OFFER.md")


def _active_source_endpoint(cfg: AppConfig) -> dict[str, Any] | None:
    """The remote host the configured video input dials, for the bundle.

    Resolved through the plugin registry so a new input answers for itself.
    A plugin that dials nothing - a local camera, a listener, discovery by
    name - returns ``None`` and the section says so rather than inventing an
    address to test.
    """
    from openfollow.video.inputs import get_registry  # noqa: PLC0415 - import cost stays off module load

    plugin = get_registry().get(cfg.video_source_type)
    if plugin is None:
        # Not the same as "this input dials nothing": the configured source
        # type does not exist here, which is itself the fault to report.
        return {
            "host": "",
            "port": 0,
            "connection_oriented": False,
            "source_type": cfg.video_source_type,
            "problem": f"{cfg.video_source_type!r} is not a registered video input on this station",
        }
    # A plugin parser that raises is a failure, not an absence. It propagates
    # to the collector's ``_safely_value``, which reports it as unavailable
    # and keeps the bundle's never-raise contract - swallowing it here made
    # the section say the input dials no remote host, which is a lie.
    endpoint = plugin.source_endpoint(plugin.get_config_field_values(cfg))
    if endpoint is None:
        return None
    return {
        "host": endpoint.host,
        "port": endpoint.port,
        "connection_oriented": endpoint.connection_oriented,
        "source_type": cfg.video_source_type,
        "problem": endpoint.problem,
    }


def _config_file_paths(server: ConfigWebServer, cfg: AppConfig) -> list[str]:
    """The files this station's configuration is read from, absolute.

    The catalog path goes through the same resolver the rest of the web layer
    uses. Restating the rule here would leave the bundle reporting the mtime
    of a file the app does not read the day that rule changes.
    """
    return [
        str(Path(server.config_path)),
        _resolve_marker_catalog_path(server.config_path, cfg.markers_catalog_path),
    ]


def _detection_models_dir(cfg: AppConfig) -> dict[str, str]:
    """Where detection loads models from, and which one it is configured for."""
    from openfollow.video.detection import resolve_detection_storage_path  # noqa: PLC0415 - import cost off module load

    directory = Path(resolve_detection_storage_path(cfg.detection.storage_path)).expanduser() / "models"
    return {"dir": str(directory), "configured": str(cfg.detection.model or "")}


_DRIVE_SAVE_UNWIRED = "Saving to a USB storage device is not available on this station."


def _export_status(status: ExportStatus) -> dict[str, Any]:
    """The export's status for the web dialog, in the Operator Screen's words."""
    headline, next_step, ok = status_lines(status)
    return {
        "phase": status.phase,
        "origin": status.origin,
        "generation": status.generation,
        "ok": ok,
        "headline": headline,
        "next_step": next_step,
    }


_UPDATE_RUNNING = "An update is running."
_BACKUPS_UNREADABLE = "The backups on this station could not be read."
_RESTORED_PART_WORDS = {
    config_restore.CATALOG: "the marker catalog",
    config_restore.TEMPLATES: "the saved templates",
    config_restore.LENSES: "the lens calibrations",
}


_ANOTHER_RESTORE = ("Another restore is running.", "Restore again once the station is back.")
# Serialises restores from their recovery to their commit.
_RESTORE_LOCK = threading.Lock()


@contextlib.contextmanager
def _one_restore() -> Iterator[bool]:
    """Whether this request is the only restore under way; held for its ``with`` block."""
    if not _RESTORE_LOCK.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        _RESTORE_LOCK.release()


def _sentence(words: str) -> str:
    return words[:1].upper() + words[1:]


def _and(words: Iterable[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    listed = list(words)
    return ", ".join(listed[:-1]) + (" and " if len(listed) > 1 else "") + listed[-1]


_RESTART_AFTER_UPDATE = "Restart once it has finished."


def _update_refused(server: Any) -> str:
    """Why an update was not queued: a restart or shutdown under way, or another update."""
    power = server.station_power_action()
    if power is not None:
        return station_power.STARTED[power].error
    if server.is_restart_pending():
        return "OpenFollow is restarting. Start the update once it is back."
    return "An update is already running. Please wait for it to finish."


# A latency warning session's token, as ``secrets.token_urlsafe(16)`` makes it.
_LATENCY_WARNING_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _save_failed(status: int, error: str, action: str = "", **detail: Any) -> HTTPResponse:
    """A refused or failed save, in the ``{error, action}`` shape the save-feedback line reads."""
    body = json.dumps({"error": error, "action": action, **detail})
    return HTTPResponse(body=body, status=status, headers={"Content-Type": "application/json"})


def _restore_not_written(name: str, error: OSError) -> HTTPResponse:
    logger.warning("Settings backup %s not restored: %s", name, error)
    return _save_failed(500, "The settings could not be written.", "Details in Logs.")


def build_diagnostics_bundle(server: ConfigWebServer, cfg: AppConfig | None = None) -> tuple[str, bytes]:
    """The diagnostics ZIP as ``(filename, data)``: the bundle, and what the station kept across restarts.

    The download, a save to a drive and the HUD all go through here, so every
    copy carries the same content and name. The archive keeps the text too.
    """
    text = build_diagnostics_text(server, cfg)
    archive = server.diagnostics_archive
    kept = archive.save_bundle(text, "manual") if archive is not None else None
    # One clock reading, so the ZIP and the text in it carry one name.
    made_at = datetime.now(UTC)
    data = build_zip(
        diagnostics.bundle_filename(server.system_name, made_at),
        text,
        archive,
        made_at,
        skip=kept,
    )
    # Once more: packing can take most of the wait that began with the text.
    free_memory.give_back_soon()
    return diagnostics.bundle_filename(server.system_name, made_at, "zip"), data


def build_diagnostics_text(
    server: ConfigWebServer,
    cfg: AppConfig | None = None,
    *,
    reason: str = "",
    on_live_read: Callable[[], None] | None = None,
) -> str:
    """The diagnostics bundle as text. Off a request the config is read from disk.

    ``reason`` and ``on_live_read`` are those of :func:`diagnostics.collect_bundle`.
    """
    cfg = cfg or _last_whole_config(server)
    # Size the operator's configured detection model store alongside
    # the SD card so the storage breakdown shows where models live
    # (NVMe vs. an SD-card fallback). Expand ``~`` first – the
    # detection runtime resolves storage_path with ``expanduser()``
    # and requires it absolute *after* expansion, so a ``~/...`` value
    # is valid and must be included. A still-relative value resolves
    # against the checkout, already covered by repo_root.
    from openfollow.video.detection import resolve_detection_storage_path

    extra_storage: list[Path] = []
    # Resolve the same effective path the runtime uses, so a blank field on
    # an NVMe unit reports the SSD store rather than mislabelling models as
    # living on the SD card.
    storage_path = resolve_detection_storage_path(cfg.detection.storage_path)
    expanded = Path(storage_path).expanduser()
    if expanded.is_absolute():
        extra_storage.append(expanded)
    try:
        bundle = diagnostics.collect_bundle(
            providers=_build_diagnostics_providers(server, cfg),
            log_ring=server.log_ring,
            update_service_name=cfg.update_service_name or None,
            repo_root=_repo_root_for_diagnostics(),
            extra_storage_paths=extra_storage or None,
            config_path=Path(server.config_path),
            reason=reason,
            on_live_read=on_live_read,
        )
        return diagnostics.format_bundle(bundle)
    finally:
        free_memory.give_back_soon()


def _build_diagnostics_providers(
    server: ConfigWebServer,
    cfg: AppConfig,
) -> diagnostics.DiagnosticsProviders:
    """Wire ``ConfigWebServer`` accessors into ``DiagnosticsProviders``
    callables. Each closes over ``server`` / ``cfg`` so providers read
    fresh state even if config is hot-reloaded between bundle generations.

    ``worker_thread_tracebacks`` stays ``None`` and degrades to a
    "[not applicable]" sentinel.
    """
    return diagnostics.DiagnosticsProviders(
        web_port_configured=lambda: cfg.web_port,
        web_port_display=lambda: server.display_port,
        process_uptime_s=lambda: _format_uptime(server.process_uptime_s),
        process_pid=os.getpid,
        restart_count=server.crash_restarts_provider,
        beacon_sender_health=lambda: {
            "alive": server.beacon_sender.is_alive,
            "consecutive_errors": server.beacon_sender.consecutive_errors,
            "send_count": server.beacon_sender.send_count,
            "last_send_age_s": _monotonic_age(
                server.beacon_sender.last_send_ts,
            ),
        },
        beacon_receiver_health=lambda: {
            "alive": server.beacon_receiver.is_alive,
            "packets_received": server.beacon_receiver.packets_received,
            "last_recv_age_s": _monotonic_age(
                server.beacon_receiver.last_recv_ts,
            ),
        },
        known_peers=lambda: [
            {
                "name": p.name,
                "ip": p.ip,
                "web_port": p.web_port,
                "last_seen_age_s": f"{max(0.0, time.monotonic() - p.last_seen):.1f}",
                "psn_axes": p.psn_axes,
                "psn_group": p.psn_group,
            }
            for p in server.get_peers()
        ],
        # Annotated rather than bare: the address keeps its last known good
        # value through an outage, and the bundle carries no alert list to
        # contradict it, so offline support would read a stale address as
        # current with nothing on the page saying otherwise.
        iface_ip=lambda: (
            f"{server.local_ip} (Station default interface down)" if server.station_interface_down else server.local_ip
        ),
        interface_labels=lambda: dict(cfg.interface_labels),
        network_mode=lambda: cfg.network_mode,
        config_redacted_toml=lambda: diagnostics.redact_config_secrets(
            _config_to_toml(cfg),
        ),
        runtime_stats=server.get_runtime_stats,
        online_sync_status=server.online_sync_status_provider,
        source_endpoint=lambda: _active_source_endpoint(cfg),
        config_file_paths=lambda: _config_file_paths(server, cfg),
        config_file_health=lambda: config_file_health(server.config_path),
        detection_models_dir=lambda: _detection_models_dir(cfg),
        config_diff_from_defaults=lambda: _config_diff_from_defaults(cfg),
        request_semaphore_rejections=(lambda: server.request_semaphore_rejections),
        detection_install_state=server.get_detection_install_status,
        # Per-capability privilege state in the bundle.
        privilege_states=server.get_privilege_capability_states,
        # Live SDL gamepad snapshot (backend / GUID / calibration-match).
        # ``None`` when input isn't wired → bundle renders "[not applicable]".
        gamepad_runtime=server.gamepad_runtime_provider,
        # Recent I/O. ``None`` when unwired → bundle renders the
        # "(no events recorded)" / "[not applicable]" sentinels.
        recent_osc_sends=server.recent_osc_sends_provider,
        osc_multicast_status=server.osc_listener_status_provider,
        interface_assignment_rows=lambda: build_interface_assignment_rows(cfg, resolve_web_bind_for(cfg)),
        network_planes=server.network_planes_provider,
        address_sources=server.read_address_sources,
        network_writable=lambda: (server.get_network_config() or {}).get("writable"),
        web_listener=lambda: server.listener,
        recent_midi_events=server.recent_midi_events_provider,
        # USB-visibility cross-reference indices.
        midi_port_names=server.midi_port_names_provider,
        camera_names=server.camera_names_provider,
        removable_media=server.media_scan_provider,
        saved_diagnostics=server.diagnostics_archive.summary if server.diagnostics_archive is not None else None,
    )


def _monotonic_age(ts: float) -> str:
    """Render the age of a monotonic timestamp as ``"N.Ns"`` or
    ``"never"`` for the 0.0 sentinel that the beacon-health
    properties use before the first event."""
    if ts <= 0.0:
        return "never"
    return f"{max(0.0, time.monotonic() - ts):.1f}s"


# A differing container (zone list, fader bank, destination table) can be
# arbitrarily long, and the diff exists to be skimmed - past this it is
# summarised rather than printed, so one edited list cannot swamp the section
# the way the full dump it sits under already does.
_CONFIG_DIFF_VALUE_MAX = 100


def _render_config_value(value: Any) -> str:
    """Render one config value for the defaults diff, bounded in length."""
    rendered = json.dumps(value) if isinstance(value, str) else repr(value)
    if len(rendered) > _CONFIG_DIFF_VALUE_MAX:
        return f"{rendered[:_CONFIG_DIFF_VALUE_MAX]}... (+{len(rendered) - _CONFIG_DIFF_VALUE_MAX} chars)"
    return rendered


def _walk_config_diff(current: Any, default: Any, path: str) -> list[str]:
    """Recurse two ``asdict`` trees, yielding one line per differing leaf."""
    if isinstance(current, dict) and isinstance(default, dict):
        lines: list[str] = []
        for key in current:
            child = f"{path}.{key}" if path else str(key)
            # A key absent from the defaults tree is a leaf either way: there
            # is nothing to recurse against, so compare the whole subtree.
            lines.extend(_walk_config_diff(current[key], default.get(key), child))
        return lines
    if current == default:
        return []
    leaf = path.rsplit(".", 1)[-1]
    # Redacted before it is cut to length: a cut login is no longer recognised as one.
    shown, was = (
        diagnostics.redact_config_value(leaf, _render_config_value(diagnostics.redact_config_dict(value)))
        for value in (current, default)
    )
    return [f"{path} = {shown}  (default {was})"]


def _config_diff_from_defaults(cfg: AppConfig) -> list[str]:
    """Every field of ``cfg`` that differs from a freshly constructed one.

    Section C prints ~300 lines of effective config; what triage needs from it
    is the handful of values this operator actually changed. Credentials go
    through the same redaction as the dump - a diff that printed them would
    reopen the leak the dump closed.
    """
    return _walk_config_diff(asdict(cfg), asdict(AppConfig()), "")


_WIZARD_SNAPSHOT_SECTIONS = ("camera", "grid")


def _wizard_snapshot_settings(cfg: AppConfig) -> str:
    """The ``[camera]`` and ``[grid]`` a Setup Wizard gallery entry keeps, in ``config.toml`` form."""
    import tomli_w

    from openfollow.configuration import config_to_toml_dict

    whole = config_to_toml_dict(cfg)
    body = tomli_w.dumps({name: whole[name] for name in _WIZARD_SNAPSHOT_SECTIONS})
    return f"# The camera and grid the Setup Wizard saved with the picture of the same name.\n\n{body}"


def _config_to_toml(cfg: AppConfig) -> str:
    """Serialise ``cfg`` to TOML for the bundle's "effective config" section.

    Shares ``save_config``'s serialisation via ``config_to_toml_dict`` so
    the output is paste-back-compatible with ``config.toml`` and int-keyed
    dicts like ``marker_move_speeds`` are stringified rather than crashing
    the dump."""
    import tomli_w

    from openfollow.configuration import config_to_toml_dict

    return tomli_w.dumps(config_to_toml_dict(cfg))


def _build_diagnostics_cards(server: ConfigWebServer) -> dict[str, Any]:
    """The web port, uptime and discovery figures for the live boxes. Separate from the
    bundle collector because the boxes poll every second and don't need the
    heavyweight sections (USB enumeration, full TOML render)."""
    sender = server.beacon_sender
    receiver = server.beacon_receiver
    peers = server.get_peers()

    cards: dict[str, Any] = {
        # Against the port this process tried first: a saved change waits for a restart, not a fallback.
        "web_port_configured": server.port,
        "web_port_display": server.display_port,
        "web_port_match": server.port == server.display_port,
        "uptime_human": _format_uptime(server.process_uptime_s),
        "network_chip": _network_chip(sender.is_alive, receiver.is_alive, sender.consecutive_errors),
        "sender_last_send": _monotonic_age(sender.last_send_ts),
        "sender_errors": sender.consecutive_errors,
        "sender_send_count": sender.send_count,
        "receiver_last_recv": _monotonic_age(receiver.last_recv_ts),
        "receiver_packet_count": receiver.packets_received,
        "peer_count": len(peers),
    }
    return cards


def _network_chip(sender_alive: bool, receiver_alive: bool, send_errors: int) -> tuple[str, str]:
    """Station network discovery's chip class and word: the worse of the beacon sender and receiver."""
    if not sender_alive and not receiver_alive:
        return "off", "Stopped"
    if not sender_alive:
        return "off", "Sender stopped"
    if not receiver_alive:
        return "off", "Receiver stopped"
    return ("warn", "Send errors") if send_errors > 0 else ("ok", "Running")


def _format_uptime(seconds: float) -> str:
    """Render ``time.monotonic()`` deltas as ``Hh Mm`` / ``Mm`` /
    ``Ns`` so the card stays readable from boot through multi-day
    uptime."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = int(seconds // 60)
    hours, mins = divmod(minutes, 60)
    if hours == 0:
        return f"{mins}m"
    return f"{hours}h {mins}m"


# Outbound peer connections may only target a plausible OpenFollow web port.
# A homogeneous fleet serves on the same configured ``web_port``; port 80 and
# the fallback ports a station serves when its own is taken (``server.
# _FALLBACK_PORTS``) cover mixed defaults. The beacon-advertised port is
# otherwise attacker-controlled (any 1..65535) – a port-only SSRF that would
# steer the probe/broadcast helpers (and any signed config body) at an
# arbitrary service on the beaconing private host.
_DEFAULT_PEER_PORTS: frozenset[int] = frozenset({80, 8080, 2010})


def _is_allowed_peer_port(port: int, expected_port: int) -> bool:
    """True iff ``port`` is one a real OpenFollow peer plausibly serves on:
    this device's configured ``web_port`` or a conventional default."""
    return port == expected_port or port in _DEFAULT_PEER_PORTS


def _peer_probe_refusal(ip: str, port: int, expected_port: int) -> str:
    """Why the Station Network row may not check a station's web UI, or ``""``: the broadcast's own gates."""
    if not is_private_peer_ip(ip):
        return "Not a private address"
    if not _is_allowed_peer_port(port, expected_port):
        return f"Serves on port {port}"
    return ""


def _peer_auth_headers(
    pin: str,
    method: str,
    path: str,
    body: bytes,
) -> dict[str, str]:
    """Return HMAC auth headers for a peer request.

    Empty when ``pin`` is empty so unsecured deployments still work.
    """
    if not pin:
        return {}
    timestamp, signature = peer_auth.sign(pin, method, path, body)
    return {
        peer_auth.TIMESTAMP_HEADER: str(timestamp),
        peer_auth.SIGNATURE_HEADER: signature,
    }


def _push_path(path: str, sender: str) -> str:
    """``path`` marked as a push from ``sender``; the mark is signed with the rest of the path."""
    return f"{path}?{PUSHED_FROM_PARAM}={quote(sender, safe='')}"


# A peer's own words about its settings file are in the first person; the sender names the peer.
_PEER_SETTINGS_FILE: dict[object, str] = {
    "empty-restorable": "its settings file is empty; restart it to restore the settings from its latest backup copy",
    "empty": "its settings file is empty; restart it to start again with default settings",
    "unreadable": "its settings file could not be read; import a settings file or restore a backup there to replace it",
}


class _PeerRefused(Exception):
    """A peer answered with the reason it did not apply what was sent."""


def _peer_refusal(error: urllib.error.HTTPError) -> _PeerRefused | None:
    """The reason in a peer's ``{error, action}`` answer, or ``None`` when it gave none."""
    try:
        answer = json.loads(error.read(4096).decode("utf-8"))
    except (OSError, ValueError):
        return None
    said = answer.get("error") if isinstance(answer, dict) else None
    if not isinstance(said, str) or not said.strip():
        return None
    about_its_file = _PEER_SETTINGS_FILE.get(answer.get("settings_file"))
    if about_its_file is not None:
        return _PeerRefused(about_its_file)
    action = answer.get("action")
    reason = said.strip().rstrip(".") + "."
    if isinstance(action, str) and action.strip():
        reason += " " + action.strip()
    return _PeerRefused(reason[:300])


def _send_config_to_peer(
    ip: str, port: int, section: str, data: dict[str, Any], pin: str = "", *, expected_port: int, sender: str
) -> bool:
    """Send config update to a remote peer, marked as a push from ``sender``."""
    if not is_private_peer_ip(ip):
        logger.warning("Refusing peer broadcast to non-private IP: %s", ip)
        return False
    if not _is_allowed_peer_port(port, expected_port):
        logger.warning("Refusing peer broadcast to unexpected port: %s:%d", ip, port)
        return False
    path = _push_path(f"/api/config/{section}", sender)
    body = json.dumps(data).encode("utf-8")
    url = f"http://{ip}:{port}{path}"
    try:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        headers.update(_peer_auth_headers(pin, "POST", path, body))
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310
            return bool(resp.status == 200)
    except urllib.error.HTTPError as error:
        refusal = _peer_refusal(error)
        if refusal is not None:
            raise refusal from error
        return False
    except (urllib.error.URLError, TimeoutError):
        return False


def _send_config_import_to_peer(
    ip: str, port: int, data: dict[str, Any], pin: str = "", *, expected_port: int, sender: str
) -> bool:
    """Send full config to a remote peer via the import endpoint, marked as a push from ``sender``."""
    if not is_private_peer_ip(ip):
        logger.warning("Refusing peer broadcast to non-private IP: %s", ip)
        return False
    if not _is_allowed_peer_port(port, expected_port):
        logger.warning("Refusing peer broadcast to unexpected port: %s:%d", ip, port)
        return False
    path = _push_path("/api/config/import", sender)
    body = json.dumps(data).encode("utf-8")
    url = f"http://{ip}:{port}{path}"
    try:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        headers.update(_peer_auth_headers(pin, "POST", path, body))
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310
            return bool(resp.status == 200)
    except urllib.error.HTTPError as error:
        refusal = _peer_refusal(error)
        if refusal is not None:
            raise refusal from error
        return False
    except (urllib.error.URLError, TimeoutError):
        return False


# Per-peer HTTP timeouts inside _send_config_to_peer (5 s) and
# _send_config_import_to_peer (10 s) already cap each send. We add a small
# safety margin for pool/wait overhead and cap the overall broadcast so the
# request thread is never held open indefinitely.
_BROADCAST_SECTION_TIMEOUT_S = 7.0
_BROADCAST_IMPORT_TIMEOUT_S = 12.0

# Peer list is populated from unauthenticated multicast beacons; cap concurrent
# sends so a flood of beaconed peers can't spawn an unbounded number of
# threads. LAN fleets are realistically <10 devices; 16 is ample.
_BROADCAST_MAX_WORKERS = 16

# Hard cap on peers scheduled per broadcast. Peers come from unauthenticated
# multicast beacons and BeaconReceiver._peers is unbounded – without this cap
# a crafted beacon flood could force each broadcast to allocate an arbitrarily
# large number of worker threads and pending sends (memory/CPU DoS). Any
# peers beyond the cap are reported as failed without a send attempt.
_BROADCAST_MAX_PEERS = 64

# Global worker-slot gate across all in-flight broadcasts. We acquire
# a slot BEFORE spawning each worker thread, so the total number of
# live broadcast threads across the process is bounded by
# ``_BROADCAST_MAX_WORKERS`` regardless of how many broadcasts are in
# flight concurrently. Per-broadcast spawn-then-block would still
# accumulate hundreds of daemon threads under rapid repeated
# broadcasts; this arrangement does not.
_broadcast_semaphore = threading.BoundedSemaphore(_BROADCAST_MAX_WORKERS)


def _broadcast_to_peers(
    peers: list[PeerInfo],
    send: Callable[[PeerInfo], bool],
    overall_timeout: float,
) -> list[dict[str, Any]]:
    """Fan out ``send`` across ``peers`` in parallel, collect results.

    A module-level bounded semaphore (``_broadcast_semaphore``) is
    acquired BEFORE spawning each daemon worker thread, so the total
    live thread count across all concurrent broadcasts is capped at
    ``_BROADCAST_MAX_WORKERS`` – rapid repeated broadcasts cannot
    accumulate hundreds of blocked threads.

    Peers that don't complete within ``overall_timeout`` are reported
    ``success=False`` and the request thread returns immediately – any
    still-running worker keeps going in the background until the inner
    per-peer HTTP timeout fires (see ``_send_config_to_peer`` /
    ``_send_config_import_to_peer``), but daemon threads never delay
    interpreter shutdown.

    Peer lists longer than ``_BROADCAST_MAX_PEERS`` are truncated; the
    excess peers are reported ``success=False`` without a send attempt.
    Peers whose worker slot could not be acquired before
    ``overall_timeout`` expired are likewise reported ``success=False``
    without a send attempt.

    Order of the returned list matches the input ``peers`` list so the
    UI rendering is stable.
    """
    if not peers:
        return []

    if len(peers) > _BROADCAST_MAX_PEERS:
        scheduled = peers[:_BROADCAST_MAX_PEERS]
        skipped = peers[_BROADCAST_MAX_PEERS:]
        logger.warning(
            "Peer broadcast: %d peers exceeded the %d-per-broadcast cap; "
            "extra peers reported as failed without a send attempt.",
            len(skipped),
            _BROADCAST_MAX_PEERS,
        )
    else:
        scheduled = peers
        skipped = []

    results_by_key: dict[str, dict[str, Any]] = {}
    results_lock = threading.Lock()
    pending = threading.Semaphore(0)

    def _record(peer: PeerInfo, ok: bool, reason: str = "") -> None:
        result: dict[str, Any] = {"name": peer.name, "ip": peer.ip, "success": ok}
        if reason:
            result["reason"] = reason
        with results_lock:
            results_by_key[f"{peer.ip}:{peer.web_port}"] = result

    def _run(peer: PeerInfo) -> None:
        try:
            reason = ""
            try:
                ok = bool(send(peer))
            except _PeerRefused as refusal:
                logger.warning("Peer %s did not apply the broadcast: %s", peer.ip, refusal)
                ok, reason = False, str(refusal)
            except Exception:
                logger.exception("Peer broadcast to %s raised", peer.ip)
                ok = False
            _record(peer, ok, reason)
        finally:
            _broadcast_semaphore.release()
            pending.release()

    deadline = time.monotonic() + overall_timeout
    spawned = 0
    capacity_exhausted = False
    for peer in scheduled:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not _broadcast_semaphore.acquire(timeout=remaining):
            # Either the overall timeout expired or no worker slot came
            # free in time. Fall through to the missing-result fill-in
            # below, which records these as failures.
            capacity_exhausted = True
            break
        # If Thread() or start() raises (e.g. RuntimeError: can't start
        # new thread under resource pressure), _run never executes and
        # would leak the semaphore slot permanently – shrinking the
        # global worker pool on each failure. Release on any spawn
        # failure and record the peer as failed.
        try:
            t = threading.Thread(
                target=_run,
                args=(peer,),
                name=f"peer-broadcast-{peer.ip}",
                daemon=True,
            )
            t.start()
        except Exception:
            _broadcast_semaphore.release()
            logger.exception(
                "Peer broadcast: failed to spawn worker for %s; peer marked failed",
                peer.ip,
            )
            _record(peer, False)
            continue
        spawned += 1

    if capacity_exhausted:
        logger.warning(
            "Peer broadcast: worker capacity exhausted or %.1fs overall "
            "timeout hit before all peers could be dispatched; remaining "
            "peers marked failed.",
            overall_timeout,
        )

    for _ in range(spawned):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not pending.acquire(timeout=remaining):
            logger.warning(
                "Peer broadcast exceeded %.1fs overall timeout; slow peers marked failed.",
                overall_timeout,
            )
            break

    with results_lock:
        for peer in scheduled:
            key = f"{peer.ip}:{peer.web_port}"
            if key not in results_by_key:
                results_by_key[key] = {
                    "name": peer.name,
                    "ip": peer.ip,
                    "success": False,
                }
    for peer in skipped:
        _record(peer, False)

    return [results_by_key[f"{p.ip}:{p.web_port}"] for p in peers]


# ---------------------------------------------------------------------------
# Route Setup
# ---------------------------------------------------------------------------


# How long a poll sent before the web access PIN changed may still arrive with the old login.
_PIN_CHANGE_GRACE_S = 5.0
_AUTH_COOKIE = "_openfollow_auth"


_marker_catalog_lock = threading.Lock()


_PROFILE_TIME_LIMITS = {
    "prediction_ms": PREDICTION_HORIZON_MAX_MS,
    "return_ms": PREDICTION_RETURN_MAX_MS,
    "smoothing_ms": OUTPUT_SMOOTHING_MAX_MS,
}


def _prediction_profile_updates(data: object) -> tuple[dict[str, Any], str]:
    """``MarkerConfig`` fields from a ``{profile: {value: ...}}`` body, or the reason it is refused."""
    if not isinstance(data, dict) or not data:
        return {}, "Send an object of profiles: slow, medium or fast."
    updates: dict[str, Any] = {}
    for profile, values in data.items():
        if profile not in SUGGESTED_PREDICTION_PROFILES:
            return {}, f"{profile!r} is no profile whose values can be set; use slow, medium or fast."
        if not isinstance(values, dict):
            return {}, f"The values of {profile} must be an object."
        for key, value in values.items():
            if key == "reversal":
                if value not in PREDICTION_REVERSALS:
                    return {}, "reversal must be glide, marker or ahead."
            elif key in _PROFILE_TIME_LIMITS:
                hi = _PROFILE_TIME_LIMITS[key]
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= hi:
                    return {}, f"{key} must be a whole number from 0 to {hi}."
            else:
                return {}, f"{key!r} is no profile value; use prediction_ms, return_ms, smoothing_ms or reversal."
            updates[f"{profile}_{key}"] = value
    return updates, ""


def _catalog_entry_json(entry: Any) -> dict[str, Any]:
    return {
        "id": entry.id,
        "name": entry.name,
        "color": entry.color,
        "updated_at": entry.updated_at,
    }


def _resolve_marker_catalog_path(config_path: str, cfg_path_field: str) -> str:
    raw = cfg_path_field or "markers.toml"
    p = Path(raw)
    if p.is_absolute():
        return str(p)
    return str(Path(config_path).parent / p)


# Request-scoped config cache key. The ``before_request`` hook in
# ``setup_routes`` takes one copy of the config per request and stashes it
# here on ``request.environ``. Lifting the key + accessor to module scope lets
# route groups registered *outside* ``setup_routes`` – such as
# ``_register_marker_catalog_routes`` below – reuse that same copy.
_ENV_CONFIG_KEY = "openfollow.loaded_config"
# The file is parsed again only when it changed; each request gets its own copy.
_CONFIG_CACHE = ParsedConfigCache()


def _last_whole_config(server: ConfigWebServer) -> AppConfig:
    """The config as the file last read whole, read again once it changes.

    For a read that only shows the config. Unlike the request's copy it sees a
    save the same request made, and it works off a request too.
    """
    return _CONFIG_CACHE.load(server.config_path)


def _config_for_save(server: ConfigWebServer) -> AppConfig:
    """The config file, read whole for a write; a missing one starts from its last whole read."""
    return load_config_for_save(server.config_path, missing=lambda: _last_whole_config(server))


def _request_config(server: ConfigWebServer) -> AppConfig:
    """Return this request's copy of the config.

    Reads the ``before_request``-populated ``request.environ`` cache and
    falls back to a fresh copy (caching it on the environ) when the hook
    hasn't run – e.g. a handler exercised directly in a unit test.
    """
    cached = request.environ.get(_ENV_CONFIG_KEY)
    if cached is not None:
        return cached  # type: ignore[no-any-return]
    cfg = _CONFIG_CACHE.load(server.config_path)
    request.environ[_ENV_CONFIG_KEY] = cfg
    return cfg


def _register_marker_catalog_routes(
    app: Bottle,
    server: ConfigWebServer,
) -> None:
    """Register the shared catalog + per-station selection endpoints."""

    @app.get("/api/markers/catalog")
    def api_get_marker_catalog() -> Any:
        """JSON snapshot of the catalog + each peer's broadcast selection."""
        response.content_type = "application/json"
        catalog = server.get_marker_catalog()
        # Reuse the request's copy the ``before_request`` hook already took.
        cfg = _request_config(server)
        if catalog is None:
            return json.dumps(
                {
                    "entries": [],
                    "peer_selections": [],
                    "marker_conflicts": [],
                    "this_station": {
                        "station_id": cfg.station_id,
                        "station_name": cfg.psn_system_name,
                        "controlled_ids": list(cfg.controlled_marker_ids),
                        "viewer_ids": list(cfg.viewer_marker_ids),
                        "parked_ids": list(cfg.parked_marker_ids),
                        "prediction_profiles": {str(mid): p for mid, p in cfg.marker_prediction_profiles.items()},
                    },
                }
            )
        entries = [_catalog_entry_json(e) for e in catalog.live_entries()]
        sync = server.get_marker_catalog_sync()
        peer_selections: list[dict[str, Any]] = []
        if sync is not None:
            for peer in sync.get_peer_selections():
                peer_selections.append(
                    {
                        "station_id": peer.station_id,
                        "station_name": peer.station_name,
                        "controlled_ids": list(peer.controlled_ids),
                        "viewer_ids": list(peer.viewer_ids),
                    }
                )
        return json.dumps(
            {
                "entries": entries,
                "peer_selections": peer_selections,
                # The runtime's decision, not one of this page's own, so the table and the Operator Screen agree.
                "marker_conflicts": server.get_runtime_stats().get("marker_conflicts") or [],
                "this_station": {
                    "station_id": cfg.station_id,
                    "station_name": cfg.psn_system_name,
                    "controlled_ids": list(cfg.controlled_marker_ids),
                    "viewer_ids": list(cfg.viewer_marker_ids),
                    "parked_ids": list(cfg.parked_marker_ids),
                    "prediction_profiles": {str(mid): p for mid, p in cfg.marker_prediction_profiles.items()},
                },
                "next_free_id": catalog.next_free_id(),
            }
        )

    @app.put("/api/markers/catalog/<marker_id:int>")
    def api_put_marker_catalog_entry(marker_id: int) -> Any:
        """Create or update a catalog entry."""
        response.content_type = "application/json"
        if not 1 <= marker_id <= MAX_MARKER_ID:
            response.status = 400
            return json.dumps({"error": f"marker id must be 1 to {MAX_MARKER_ID}"})
        data = _load_json_body()
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Invalid JSON body"})
        name = data.get("name", "")
        color = data.get("color", "#ffffff")
        if not isinstance(name, str):
            name = ""
        if not isinstance(color, str):
            color = "#ffffff"
        catalog = server.get_marker_catalog()
        if catalog is None:
            response.status = 503
            return json.dumps({"error": "catalog unavailable"})
        cfg = _last_whole_config(server)
        with _marker_catalog_lock:
            # Snapshot the prior entry (tombstones included) so we can
            # roll back the in-memory upsert if persistence fails –
            # otherwise a 500 leaves the catalog showing the change in
            # the UI / poll responses even though the operator was
            # told the write failed, and the value never gets
            # ``request_delta``'d to peers.
            prev = catalog.get_any(marker_id)
            entry = catalog.upsert(marker_id, name, color, origin=cfg.station_id)
            try:
                save_catalog(
                    catalog,
                    _resolve_marker_catalog_path(
                        server.config_path,
                        cfg.markers_catalog_path,
                    ),
                )
            except OSError as exc:
                # LWW-aware rollback: only restore the prior entry if
                # our local upsert is still the current in-memory
                # state. The sync receiver thread can call
                # ``catalog.merge_entry`` while ``save_catalog`` is
                # blocked on the (failing) disk write; if a peer's
                # newer LWW write landed in between, that newer state
                # has to win – restoring ``prev`` would clobber it.
                # ``catalog.upsert`` returns the freshly-constructed
                # entry object; ``merge_entry`` replaces the dict
                # value (rather than mutating in place), so identity
                # equality is the exact check we want.
                if catalog.get_any(marker_id) is entry:
                    catalog.restore_entry(marker_id, prev)
                if isinstance(exc, restore_hold.HeldForRestartError):
                    raise  # a restore's restart: the route plugin answers it
                logger.exception("Failed to persist catalog: %s", exc)
                response.status = 500
                return json.dumps({"error": "could not persist catalog"})
        sync = server.get_marker_catalog_sync()
        if sync is not None:
            sync.request_delta([marker_id])
        # The rename is saved and sent to peers whatever the running outputs make of it.
        try:
            server.apply_marker_renames([marker_id])
        except Exception:
            logger.exception("Marker %d renamed, but the running outputs did not take the new name", marker_id)
        return json.dumps({"success": True, "entry": _catalog_entry_json(entry)})

    @app.delete("/api/markers/catalog/<marker_id:int>")
    def api_delete_marker_catalog_entry(marker_id: int) -> Any:
        """Tombstone a catalog entry and drop it from this station's
        control/view selection.

        Pruning the selection (not just tombstoning the catalog) is what
        makes the live marker vanish immediately: writing ``config.toml``
        bumps its mtime, and the animate loop's config hot-reload then
        runs ``apply_runtime_config_changes``, which removes the PSN
        marker and unregisters it from the receiver / OTP / RTTrPM. Skip
        the prune and the marker keeps broadcasting until the next
        restart.
        """
        response.content_type = "application/json"
        if marker_id < 1:
            response.status = 400
            return json.dumps({"error": "marker id must be >= 1"})
        catalog = server.get_marker_catalog()
        if catalog is None:
            response.status = 503
            return json.dumps({"error": "catalog unavailable"})
        cfg = _last_whole_config(server)
        with _marker_catalog_lock:
            # Snapshot the pre-tombstone entry so we can restore it
            # if persistence fails – without the rollback the UI / poll
            # responses would show the entry deleted even though the
            # operator was told the delete failed, and the tombstone
            # never reaches peers via ``request_delta``.
            prev = catalog.get_any(marker_id)
            tomb = catalog.delete(marker_id, origin=cfg.station_id)
            if tomb is None:
                response.status = 404
                return json.dumps({"error": "unknown marker id"})
            try:
                save_catalog(
                    catalog,
                    _resolve_marker_catalog_path(
                        server.config_path,
                        cfg.markers_catalog_path,
                    ),
                )
            except OSError as exc:
                # LWW-aware rollback – see the matching comment in the
                # PUT handler above. A peer's newer ``merge_entry`` can
                # land while ``save_catalog`` is blocked on the failing
                # disk write; restoring ``prev`` unconditionally would
                # clobber that peer's newer state.
                if catalog.get_any(marker_id) is tomb:
                    catalog.restore_entry(marker_id, prev)
                if isinstance(exc, restore_hold.HeldForRestartError):
                    raise  # a restore's restart: the route plugin answers it
                logger.exception("Failed to persist catalog: %s", exc)
                response.status = 500
                return json.dumps({"error": "could not persist catalog"})
        # Drop the deleted id from this station's selection and persist.
        # The config mtime bump drives the animate loop's hot-reload,
        # which tears down the live PSN marker via
        # ``apply_runtime_config_changes``. Best-effort: the tombstone
        # above is the authoritative delete, so a failed config write
        # still leaves the marker gone from the catalog UI, and the
        # startup selection-prune reconciles it on the next restart.
        with _config_write_lock:
            try:
                fresh = _config_for_save(server)
                new_controlled = [t for t in fresh.controlled_marker_ids if t != marker_id]
                new_viewer = [t for t in fresh.viewer_marker_ids if t != marker_id]
                if new_controlled != fresh.controlled_marker_ids or new_viewer != fresh.viewer_marker_ids:
                    fresh.controlled_marker_ids = new_controlled
                    fresh.viewer_marker_ids = new_viewer
                    fresh.parked_marker_ids = parked_within(new_controlled, fresh.parked_marker_ids)
                    save_config(fresh, server.config_path)
            except OSError:
                logger.exception(
                    "Marker %s tombstoned but failed to prune it from "
                    "the selection in %s; live marker will persist "
                    "until the next restart reconciles it",
                    marker_id,
                    server.config_path,
                )
        sync = server.get_marker_catalog_sync()
        if sync is not None:
            sync.request_delta([marker_id])
        return json.dumps({"success": True})

    @app.put("/api/markers/prediction/<marker_id:int>")
    def api_put_marker_prediction(marker_id: int) -> Any:
        """Set one controlled marker's prediction profile."""
        response.content_type = "application/json"
        data = _load_json_body()
        profile = parse_prediction_profile(data.get("profile")) if isinstance(data, dict) else None
        if profile is None:
            response.status = 400
            return json.dumps({"error": "Profile must be off, slow, medium or fast."})
        with _config_write_lock:
            cfg = _config_for_save(server)
            if marker_id not in cfg.controlled_marker_ids:
                response.status = 409
                return json.dumps({"error": "This station does not control that marker."})
            cfg.marker_prediction_profiles = profiles_applied(cfg.marker_prediction_profiles, {marker_id: profile})
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    @app.put("/api/markers/prediction-profiles")
    def api_put_prediction_profiles() -> Any:
        """Set the values of the Slow, Medium and Fast profiles; a profile or value left out is kept."""
        response.content_type = "application/json"
        data = _load_json_body()
        updates, error = _prediction_profile_updates(data)
        if error:
            response.status = 400
            return json.dumps({"error": error})
        with _config_write_lock:
            cfg = _config_for_save(server)
            for name, value in updates.items():
                setattr(cfg.marker, name, value)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    @app.post("/api/markers/selection")
    def api_post_marker_selection() -> Any:
        """Persist this station's per-marker control/view selection.

        ``changes`` (``{"<id>": "control" | "view" | "hide"}``) and ``park`` name only the markers
        they change; without ``changes``, ``controlled_ids`` and ``viewer_ids`` are the whole selection.
        """
        response.content_type = "application/json"
        data = _load_json_body()
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Invalid JSON body"})
        catalog = server.get_marker_catalog()
        if catalog is None:
            response.status = 503
            return json.dumps({"error": "catalog unavailable"})

        def _coerce(name: str) -> list[int] | None:
            raw = data.get(name, [])
            if not isinstance(raw, list):
                return None
            # De-duplicate while preserving input order. The downstream
            # HUD state builder iterates ``app._viewer_ids`` /
            # ``app._controlled_ids`` directly (see
            # ``services_marker_visuals.build_marker_visual_state``), so
            # a duplicate id in the persisted list would render two
            # marker cards for the same id – confusing the operator and
            # doubling the PSN/RTTrPM register-marker calls on hot
            # reload. The catalog UI's checkbox model can't produce
            # duplicates today, but a hand-crafted JSON POST can, so
            # we normalise at the persistence boundary.
            seen: set[int] = set()
            out: list[int] = []
            for v in raw:
                if isinstance(v, bool) or not isinstance(v, int):
                    return None
                if v < 1:
                    return None
                if catalog.get(v) is None:
                    return None
                if v in seen:
                    continue
                seen.add(v)
                out.append(v)
            return out

        def _row_changes[T](name: str, allowed: tuple[T, ...]) -> dict[int, T] | None:
            # Only the rows clicked: what was set elsewhere (OSC, another browser) since the page read it must survive.
            raw = data.get(name, {})
            if not isinstance(raw, dict):
                return None
            changes: dict[int, T] = {}
            for key, value in raw.items():
                if not key.isdecimal() or not isinstance(value, type(allowed[0])) or value not in allowed:
                    return None
                mid = int(key)
                if mid < 1 or catalog.get(mid) is None:
                    return None
                changes[mid] = value
            return changes

        controlled = _coerce("controlled_ids")
        viewer = _coerce("viewer_ids")
        park = _row_changes("park", (True, False))
        changes = _row_changes("changes", ("control", "view", "hide"))
        if controlled is None or viewer is None or park is None or changes is None:
            response.status = 400
            return json.dumps({"error": "invalid id list"})

        def _keep_order(current: list[int], posted: list[int]) -> list[int]:
            # Controller slots follow ``controlled_marker_ids`` (C1 = first) and HUD cards
            # ``viewer_marker_ids``, so ids already listed keep their place and new ones append.
            kept = [mid for mid in current if mid in posted]
            return kept + [mid for mid in posted if mid not in kept]

        with _config_write_lock:
            cfg = _config_for_save(server)
            if "changes" in data:
                controlled = [mid for mid in cfg.controlled_marker_ids if mid not in changes]
                viewer = [mid for mid in cfg.viewer_marker_ids if mid not in changes]
                controlled += [mid for mid, state in changes.items() if state == "control"]
                viewer += [mid for mid, state in changes.items() if state != "hide"]
            cfg.controlled_marker_ids = _keep_order(cfg.controlled_marker_ids, controlled)
            cfg.viewer_marker_ids = viewed_with_controlled(
                cfg.controlled_marker_ids, _keep_order(cfg.viewer_marker_ids, viewer)
            )
            # Only a controlled marker can be parked: leaving View & Control clears it.
            cfg.parked_marker_ids = parked_within(
                cfg.controlled_marker_ids, park_changes_applied(cfg.parked_marker_ids, park)
            )
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})


def _register_input_plugin_routes(
    app: Bottle,
    server: ConfigWebServer,
) -> None:
    """Register HTTP routes declared by video input plugins."""
    from openfollow.video.inputs import get_registry

    for _iid, cls in get_registry().items():
        routes = cls.web_routes()
        if not routes:
            continue
        instance = cls()
        for route in routes:
            handler = instance.get_web_route_handler(
                route.handler_name,
            )
            # pragma: no cover – every plugin-declared route's
            # ``handler_name`` resolves to a real method; the None arm
            # only fires for a malformed third-party plugin.
            if handler is None:  # pragma: no cover
                continue

            def _make_handler(
                h: Callable[..., Any],
                input_cls: type[VideoInputBase],
            ) -> Callable[[], Any]:
                def _handler() -> Any:
                    cfg = _last_whole_config(server)
                    config = input_cls.get_config_field_values(
                        cfg,
                    )
                    return h(config)

                return _handler

            app.route(
                route.path,
                method=route.method,
                callback=_make_handler(handler, cls),
            )


# Media Gallery: the management surface for the ``testpattern`` input's
# device-local image / clip library. These are top-level routes (not plugin
# ``web_routes``) because they need ``server`` for the snapshot provider and
# config writes. The whole library is web-only and device-local.
_GALLERY_PREFIX = "/video-input/testpattern"


def _render_gallery_grid(server: ConfigWebServer, *, error: str = "") -> str:
    """Render the thumbnail grid for the Media Gallery as an HTMX partial.

    The selected tile gets the ``selected`` class (amber border in CSS); each
    user tile carries download + delete overlay actions, defaults do not. An
    optional error banner lives *inside* the grid container so the next render
    clears it.
    """
    from openfollow.video import media_store

    # Highlight the *effective* selection: an unresolvable / deleted id plays the
    # Stage default at runtime, so the grid must mark Stage too rather than leave
    # no tile selected (which would disagree with the active source).
    raw_selected = _last_whole_config(server).testpattern_selected_media
    selected = raw_selected if media_store.resolve(raw_selected) is not None else media_store.DEFAULT_STAGE_ID
    tiles: list[str] = []
    for item in media_store.list_media():
        eid = html_mod.escape(item.media_id, quote=True)
        label = html_mod.escape(item.label)
        sel = " selected" if item.media_id == selected else ""
        if item.media_id == media_store.DEFAULT_GREY_ID:
            thumb = '<span class="gallery-thumb gallery-grey"></span>'
        else:
            thumb = f'<img class="gallery-thumb" src="{_GALLERY_PREFIX}/thumb/{eid}" alt="{label}" loading="lazy">'
        actions = ""
        if not item.read_only:
            actions = (
                '<div class="gallery-actions">'
                f'<a class="gallery-dl" href="{_GALLERY_PREFIX}/download/{eid}" title="Download" download>&#8681;</a>'
                f'<button class="gallery-del" type="button" title="Delete" hx-post="{_GALLERY_PREFIX}/delete/{eid}" '
                'hx-target="#gallery-grid" hx-swap="outerHTML" hx-confirm="Delete this media?" '
                'data-confirm-title="Delete media?" data-confirm-label="Delete" data-confirm-danger>&#215;</button>'
                "</div>"
            )
        tiles.append(
            f'<div class="gallery-tile{sel}">'
            f'<button class="gallery-select" type="button" title="{label}" aria-label="{label}" '
            f'hx-post="{_GALLERY_PREFIX}/select" '
            f'hx-vals=\'{{"media_id": "{eid}"}}\' hx-target="#gallery-grid" hx-swap="outerHTML">'
            f"{thumb}"
            "</button>"
            f"{actions}"
            "</div>"
        )
    banner = f'<div class="gallery-error" role="alert">{html_mod.escape(error)}</div>' if error else ""
    return f'<div id="gallery-grid" class="gallery-grid">{banner}{"".join(tiles)}</div>'


def _register_gallery_routes(app: Bottle, server: ConfigWebServer) -> None:
    """Register the Media Gallery management routes."""
    from openfollow.video import media_store
    from openfollow.video.media_store import MediaStoreError

    @app.get(_GALLERY_PREFIX + "/list")
    def gallery_list() -> Any:
        return _render_gallery_grid(server)

    @app.get(_GALLERY_PREFIX + "/thumb/<media_id>")
    def gallery_thumb(media_id: str) -> Any:
        if media_store.is_default(media_id):
            item = media_store.resolve(media_id)
            path = item.path if item is not None else None
        elif media_store.is_valid_id(media_id) and not media_store.is_default(media_id):
            path = media_store.thumb_path(media_id)
        else:
            path = None
        if path is None or not path.is_file():
            return abort(404, "No thumbnail")
        # Thumbnails are immutable per id (ids are unique per upload), so they
        # are safe to cache.
        return static_file(path.name, root=str(path.parent))

    @app.post(_GALLERY_PREFIX + "/select")
    def gallery_select() -> Any:
        media_id = (request.forms.get("media_id") or "").strip()
        # Checked under the lock a wizard save deletes the entries it replaces under.
        with _config_write_lock:
            known = media_store.is_valid_id(media_id) and media_store.resolve(media_id) is not None
            if known:
                cfg = _config_for_save(server)
                cfg.testpattern_selected_media = media_id
                save_config(cfg, server.config_path)
        if not known:
            response.status = 400
            return _render_gallery_grid(server, error="Unknown media.")
        return _render_gallery_grid(server)

    @app.post(_GALLERY_PREFIX + "/upload")
    def gallery_upload() -> Any:
        total = request.content_length or 0
        if total <= 0:
            return _render_gallery_grid(server, error="Empty upload.")
        if total > media_store.MAX_VIDEO_UPLOAD_BYTES:
            mb = media_store.MAX_VIDEO_UPLOAD_BYTES // media_store.BYTES_PER_MB
            return _render_gallery_grid(server, error=f"File too large (max {mb} MB).")
        staged = f"/tmp/openfollow-media-{secrets.token_hex(8)}"  # nosec B108 - device-local staging
        try:
            _stream_to_file(request.environ["wsgi.input"], staged, total)
            media_store.save_upload(Path(staged))
        except MediaStoreError as exc:
            return _render_gallery_grid(server, error=exc.message)
        except HTTPResponse:  # the station's own answer, e.g. 408 for a body that stopped arriving
            raise
        except Exception:
            logger.exception("Media upload failed")
            return _render_gallery_grid(server, error="Upload failed.")
        finally:
            _discard_staged(staged)
        return _render_gallery_grid(server)

    @app.post(_GALLERY_PREFIX + "/capture")
    def gallery_capture() -> Any:
        response.content_type = "application/json"
        jpeg = server.get_full_snapshot()
        if jpeg is None:
            response.status = 503
            return json.dumps({"ok": False, "error": "No video frame available to capture."})
        try:
            item = media_store.save_captured_frame(jpeg)
        except MediaStoreError as exc:
            return json.dumps({"ok": False, "error": exc.message})
        return json.dumps({"ok": True, "media_id": item.media_id})

    @app.get(_GALLERY_PREFIX + "/download/<media_id>")
    def gallery_download(media_id: str) -> Any:
        path = media_store.download_path(media_id)
        if path is None:
            return abort(404, "Not found")
        return static_file(path.name, root=str(path.parent), download=path.name)

    @app.post(_GALLERY_PREFIX + "/delete/<media_id>")
    def gallery_delete(media_id: str) -> Any:
        try:
            media_store.delete(media_id)
        except MediaStoreError as exc:
            response.status = 400
            return _render_gallery_grid(server, error=exc.message)
        return _render_gallery_grid(server)


_PATHS_API = "/api/paths"


def _json_error(status: int, message: str) -> str:
    response.status = status
    return json.dumps({"error": message})


def _camera_view(cfg: AppConfig) -> tuple[Any, tuple[float, float, float, float]]:
    """The saved camera as the solver's parameter vector, with the lens it is drawn with."""
    from openfollow.scene.solver import camera_params

    return camera_params(cfg.camera), effective_lens(cfg)


def _camera_for_client(cfg: AppConfig) -> dict[str, float]:
    """The saved camera and its lens for a page that projects in the browser (``static/js/camera-model.js``)."""
    c = cfg.camera
    k1, k2, cx, cy = effective_lens(cfg)
    pose = {"pos_x": c.pos_x, "pos_y": c.pos_y, "pos_z": c.pos_z, "pitch": c.pitch, "yaw": c.yaw, "roll": c.roll}
    return {**pose, "fov": c.fov, "k1": k1, "k2": k2, "cx": cx, "cy": cy}


# Chords per straight world segment when the lens bows it, as on the Operator Screen.
_PICTURE_SUBDIVISIONS = 24
# Upper bound on the world points one picture request projects once subdivided: 1666 points a request.
_PICTURE_MAX_POINTS = 40000


def _picture_points(
    params: Any, lens: tuple[float, float, float, float], w: float, h: float, points: Sequence[Sequence[float]]
) -> list[list[float] | None]:
    """World points as seen by the camera in a ``w`` x ``h`` picture, lens included; null behind it."""
    import numpy as np

    from openfollow.scene.solver import apply_overlay_distortion, project_points

    if not len(points):
        return []
    screen = apply_overlay_distortion(project_points(params, np.asarray(points, dtype=np.float64), w, h), w, h, *lens)
    return [[float(x), float(y)] if np.isfinite(x) and np.isfinite(y) else None for x, y in screen]


def _subdivided(polyline: Sequence[Sequence[float]], n: int) -> list[list[float]]:
    """*polyline* with each segment split into *n* chords, so a lens can bow it."""
    if n <= 1 or len(polyline) < 2:
        return [list(p) for p in polyline]
    out = [list(polyline[0])]
    for a, b in zip(polyline, polyline[1:], strict=False):
        for k in range(1, n + 1):
            t = k / n
            out.append([a[i] + (b[i] - a[i]) * t for i in range(3)])
    return out


def _picture_polylines(cfg: AppConfig, w: float, h: float, polylines: Sequence[Sequence[Sequence[float]]]) -> list[Any]:
    """World polylines as picture polylines in the saved camera, bowed like the Operator Screen draws them."""
    params, lens = _camera_view(cfg)
    n = _PICTURE_SUBDIVISIONS if (lens[0] or lens[1]) else 1
    return [_picture_points(params, lens, w, h, _subdivided(line, n)) for line in polylines]


def _picture_size(data: Mapping[str, Any]) -> tuple[float, float]:
    """The picture's ``w`` x ``h`` from a request body; ValueError when unusable."""
    try:
        if isinstance(data["w"], bool) or isinstance(data["h"], bool):
            raise TypeError("bool")
        w, h = float(data["w"]), float(data["h"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("w and h must be the picture's size in pixels") from exc
    _require_wizard_canvas(w, h)
    return w, h


def _world_polylines(raw: Any) -> list[list[list[float]]]:
    """A list of polylines of finite ``[x, y, z]`` points; ValueError otherwise."""
    if not isinstance(raw, list):
        raise ValueError("polylines must be a list")
    out: list[list[list[float]]] = []
    total = 0
    for line in raw:
        if not isinstance(line, list):
            raise ValueError("each polyline must be a list of points")
        pts: list[list[float]] = []
        for pt in line:
            if not isinstance(pt, list) or len(pt) != 3 or any(isinstance(v, bool) for v in pt):
                raise ValueError("each point must be 3 numbers")
            try:
                vals = [float(v) for v in pt]
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("each point must be 3 numbers") from exc
            if not all(math.isfinite(v) for v in vals):
                raise ValueError("points must be finite")
            pts.append(vals)
        total += len(pts)
        out.append(pts)
    if total * _PICTURE_SUBDIVISIONS > _PICTURE_MAX_POINTS:
        raise ValueError("too many points")
    return out


def _register_scene_routes(app: Bottle, server: ConfigWebServer) -> None:
    """Register the camera-picture routes the plan editors share: world to picture and back."""
    import numpy as np

    from openfollow.scene.solver import invert_overlay_distortion, unproject_to_plane

    def _body() -> dict[str, Any] | str:
        data = _load_json_body()
        if not isinstance(data, dict):
            return _json_error(400, "Expected a JSON object")
        return data

    @app.post("/api/scene/project")
    def scene_project() -> Any:
        """World ``polylines`` (bowed by the lens) and single ``points``, each ``[x, y, z]``, as the saved
        camera sees them in a ``w`` x ``h`` picture; null behind it."""
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        try:
            w, h = _picture_size(data)
            lines = _world_polylines(data.get("polylines", []))
            (points,) = _world_polylines([data.get("points", [])])
        except ValueError as exc:
            return _json_error(400, str(exc))
        cfg = _last_whole_config(server)
        return json.dumps(
            {
                "polylines": _picture_polylines(cfg, w, h, lines),
                "points": _picture_points(*_camera_view(cfg), w, h, points),
            }
        )

    @app.post("/api/scene/unproject")
    def scene_unproject() -> Any:
        """The stage position under a picture point, on the horizontal plane at height ``z``."""
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        try:
            w, h = _picture_size(data)
            if any(isinstance(data[k], bool) for k in ("x", "y", "z")):
                raise ValueError("bool")
            x, y, z = float(data["x"]), float(data["y"]), float(data["z"])
            if not all(np.isfinite(v) for v in (x, y, z)):
                raise ValueError("not finite")
        except (KeyError, TypeError, ValueError, OverflowError):
            return _json_error(400, "x, y, z, w and h must be numbers")
        cfg = _last_whole_config(server)
        params, lens = _camera_view(cfg)
        pinhole = invert_overlay_distortion(np.array([[x, y]], dtype=np.float64), w, h, *lens)
        world = unproject_to_plane(params, pinhole, w, h, z)[0]
        if not (np.isfinite(world[0]) and np.isfinite(world[1])):
            return _json_error(422, "That point of the picture does not reach the stage.")
        return json.dumps({"x": float(world[0]), "y": float(world[1]), "z": z})


_REMOTE_API = "/api/remote"
# Z notches one drive message may carry; a finger cannot turn more between two messages.
_REMOTE_MAX_NOTCHES = 1000


# How long an answer to Stop waits for the files of the recording to close.
_RECORDING_LISTED_S = 2.0


def _recording_context(server: ConfigWebServer, cfg: AppConfig) -> dict[str, Any]:
    """What the Recording section's templates read."""
    recorder = recorder_view(server.recording, cfg)
    return {
        "recorder": recorder,
        "recordings": recordings_view(server.recording) if feature_on(cfg, "recording") else (),
        "rows_key": rows_key,
        "list_polls": recorder.polls,
    }


def _register_recording_routes(app: Bottle, server: ConfigWebServer) -> None:
    """Register the Recording section's routes: start, stop, the polled parts, download and delete."""

    def _gate() -> tuple[RecordingControl, AppConfig] | HTTPResponse:
        cfg = _request_config(server)
        control = server.recording
        if control is None or control.recording is None or not feature_on(cfg, "recording"):
            return _save_failed(403, RECORDING_OFF, "Switch it on under General.")
        return control, cfg

    def _body(cfg: AppConfig) -> str:
        return str(template("partials/recording_body", **_recording_context(server, cfg)))

    @app.post("/section/recording/start")
    def recording_start() -> Any:
        gate = _gate()
        if isinstance(gate, HTTPResponse):
            return gate
        control, cfg = gate
        try:
            control.start_recording(str(request.forms.get("started_at") or ""), by=SOURCE_WEB)
        except RecordingRefused as exc:
            return _save_failed(409, str(exc))
        return _body(cfg)

    @app.post("/section/recording/stop")
    def recording_stop() -> Any:
        gate = _gate()
        if isinstance(gate, HTTPResponse):
            return gate
        control, cfg = gate
        try:
            control.stop_recording(by=SOURCE_WEB)
        except RecordingRefused as exc:
            return _save_failed(409, str(exc))
        # So that the answer lists the recording that just ended.
        assert control.recording is not None
        control.recording.wait_closed(_RECORDING_LISTED_S)
        return _body(cfg)

    def _json_control() -> RecordingControl | None:
        """What an API start or stop acts on; ``None`` while recording is off."""
        response.content_type = "application/json"
        control = server.recording
        on = control is not None and control.recording is not None and feature_on(_request_config(server), "recording")
        return control if on else None

    def _state() -> str:
        response.content_type = "application/json"
        response.set_header("Cache-Control", "no-store")
        return json.dumps(recorder_state(server.recording, _request_config(server)))

    @app.get("/api/recording")
    def api_recording() -> Any:
        return _state()

    @app.post("/api/recording/start")
    def api_recording_start() -> Any:
        """Start a recording, named after ``{"started_at": "<ISO time>"}`` or, without it, the station's clock."""
        control = _json_control()
        if control is None:
            return _json_error(403, RECORDING_OFF)
        started_at: str | None = None
        if request.body.read().strip():
            data = _load_json_body()
            if not isinstance(data, dict):
                return _json_error(400, "Send a JSON object, or no body.")
            if "started_at" in data:
                started_at = data["started_at"]
                try:
                    recording_store.parse_start_time(started_at)
                except ValueError:
                    return _json_error(400, "started_at must be an ISO 8601 time.")
        try:
            control.start_recording(started_at, by=SOURCE_API)
        except RecordingRefused as exc:
            return _json_error(409, str(exc))
        return _state()

    @app.post("/api/recording/stop")
    def api_recording_stop() -> Any:
        control = _json_control()
        if control is None:
            return _json_error(403, RECORDING_OFF)
        try:
            stopped = control.stop_recording(by=SOURCE_API)
        except RecordingRefused as exc:
            return _json_error(409, str(exc))
        return _state() if stopped else _json_error(409, "No recording is running.")

    @app.post("/section/recording/delete")
    def recording_delete() -> Any:
        gate = _gate()
        if isinstance(gate, HTTPResponse):
            return gate
        control, cfg = gate
        service = control.recording
        assert service is not None
        name = str(request.forms.get("name") or "")
        try:
            if not service.delete(name):
                return _save_failed(404, "This recording is no longer on the station.")
        except RecordingRefused as exc:
            return _save_failed(409, str(exc))
        except OSError as exc:
            logger.warning("Recording %s not deleted: %s", name, exc)
            return _save_failed(500, "The recording could not be deleted.", "Details in Logs.")
        logger.info("Recording %s deleted from the web UI", name)
        return _body(cfg)

    @app.get("/section/recording/recorder")
    def recording_recorder() -> Any:
        gate = _gate()
        if isinstance(gate, HTTPResponse):
            return gate
        view = recorder_view(gate[0], gate[1])
        if request.query.get("key") == view.key:
            return HTTPResponse(status=204)
        # The Start / Stop row and the notices are swapped only when they change: swapped each second,
        # the row would lose a press in progress and a failed save's line, and an alert would be read again.
        actions = "oob" if request.query.get("act") != view.actions_key else "none"
        notes = "oob" if request.query.get("notes") != view.notices_key else "none"
        return template("partials/recording_recorder", recorder=view, actions=actions, notes=notes)

    @app.get("/section/recording/list")
    def recording_list() -> Any:
        gate = _gate()
        if isinstance(gate, HTTPResponse):
            return gate
        rows = recordings_view(gate[0])
        if request.query.get("key") == rows_key(rows):
            return HTTPResponse(status=204)
        return template("partials/recording_list", recordings=rows, rows_key=rows_key, list_polls=True)

    @app.get("/recordings/<name>.zip")
    def recording_download(name: str) -> Any:
        gate = _gate()
        if isinstance(gate, HTTPResponse):
            return gate
        service = gate[0].recording
        assert service is not None
        try:
            chunks = service.download(name)
        except RecordingRefused as exc:
            return HTTPResponse(status=409, body=str(exc))
        if chunks is None:
            return HTTPResponse(status=404, body="This recording is not on the station.")
        response.content_type = "application/zip"
        response.set_header("Content-Disposition", f'attachment; filename="{name}.zip"')
        return chunks


def _register_touch_remote_routes(app: Bottle, server: ConfigWebServer) -> None:
    """Register the touch remote's routes: sessions, holds, driving and the card's state."""
    from openfollow.input.touch_remote import ACTIONS, GLIDE, KEPT, LOST, OK, RemoteAction

    def _gate() -> tuple[Any, AppConfig] | str:
        response.content_type = "application/json"
        cfg = _request_config(server)
        remote = server.touch_remote
        if remote is None or not feature_gated(cfg.touch_remote, cfg, "touch_remote").enabled:
            return _json_error(403, "The touch remote is switched off on this station.")
        return remote, cfg

    def _session_body() -> tuple[Any, AppConfig, dict[str, Any], str] | str:
        gate = _gate()
        if isinstance(gate, str):
            return gate
        data = _load_json_body()
        if not isinstance(data, dict):
            return _json_error(400, "Expected a JSON object")
        token = data.get("token")
        if not isinstance(token, str) or not token:
            return _json_error(400, "token must be a string")
        return gate[0], gate[1], data, token

    def _answer(outcome: str) -> str:
        if outcome == OK:
            return json.dumps({"success": True})
        if outcome == LOST:
            return _json_error(409, "Another remote took this marker.")
        return _json_error(404, "This remote session has ended.")

    @app.post(_REMOTE_API + "/open")
    def remote_open() -> Any:
        gate = _gate()
        if isinstance(gate, str):
            return gate
        return json.dumps({"token": gate[0].open()})

    @app.post(_REMOTE_API + "/close")
    def remote_close() -> Any:
        body = _session_body()
        if isinstance(body, str):
            return body
        remote, _cfg, _data, token = body
        remote.close(token)
        return json.dumps({"success": True})

    @app.post(_REMOTE_API + "/hold")
    def remote_hold() -> Any:
        """Take a controlled marker for this remote, from any other remote holding it."""
        body = _session_body()
        if isinstance(body, str):
            return body
        remote, cfg, data, token = body
        try:
            marker_id = _json_int(data.get("marker"), "marker")
        except (TypeError, ValueError):
            return _json_error(400, "marker must be a whole number")
        if marker_id not in cfg.controlled_marker_ids:
            return _json_error(409, f"This station does not control marker {marker_id}.")
        outcome = remote.hold(token, marker_id)
        if outcome not in (OK, KEPT):
            return _answer(outcome)
        # The frame loop switches detection off for a new hold only; the card says so.
        detection_on = cfg.detection.enabled and cfg.ui.feature_on("detection")
        return json.dumps({"success": True, "detection_off": outcome == OK and detection_on})

    @app.post(_REMOTE_API + "/drive")
    def remote_drive() -> Any:
        """The stick and the Z notches turned since the last message; also the remote's heartbeat."""
        body = _session_body()
        if isinstance(body, str):
            return body
        remote, _cfg, data, token = body
        try:
            marker_id = _json_int(data.get("marker"), "marker")
            stick = (_json_number(data.get("sx", 0), "sx"), _json_number(data.get("sy", 0), "sy"))
            notches = _json_int(data.get("z_notches", 0), "z_notches")
        except (TypeError, ValueError):
            return _json_error(400, "marker and z_notches must be whole numbers, sx and sy numbers")
        if abs(notches) > _REMOTE_MAX_NOTCHES:
            return _json_error(400, f"z_notches must be within ±{_REMOTE_MAX_NOTCHES}")
        return _answer(remote.drive(token, marker_id, stick, notches))

    @app.post(_REMOTE_API + "/action")
    def remote_action() -> Any:
        """Reset, Pathfinder, or a glide to ``x`` / ``y`` / ``z`` in metres."""
        body = _session_body()
        if isinstance(body, str):
            return body
        remote, _cfg, data, token = body
        kind = data.get("action")
        if kind not in ACTIONS:
            return _json_error(400, f"action must be one of: {', '.join(ACTIONS)}")
        try:
            marker_id = _json_int(data.get("marker"), "marker")
            target = (
                (_json_number(data.get("x"), "x"), _json_number(data.get("y"), "y"), _json_number(data.get("z"), "z"))
                if kind == GLIDE
                else None
            )
        except (TypeError, ValueError):
            return _json_error(400, "marker must be a whole number, x, y and z finite numbers")
        if target is not None and any(abs(v) > MAX_REACH_M for v in target):
            return _json_error(400, f"x, y and z must be within ±{MAX_REACH_M:,.0f} m")
        return _answer(remote.act(token, marker_id, RemoteAction(kind, target)))

    @app.get(_REMOTE_API + "/state")
    def remote_state() -> Any:
        """What the card shows: the controlled markers, this remote's hold, the settings it works with."""
        gate = _gate()
        if isinstance(gate, str):
            return gate
        remote, cfg = gate
        status = remote.status(request.query.get("token", ""))
        if status is None:
            return _json_error(404, "This remote session has ended.")
        catalog = server.get_marker_catalog()
        entries = {e.id: e for e in catalog.live_entries()} if catalog is not None else {}
        markers = []
        for marker_id in cfg.controlled_marker_ids:
            entry = entries.get(marker_id)
            markers.append(
                {
                    "id": marker_id,
                    "name": entry.name if entry is not None else "",
                    "color": entry.color if entry is not None else "",
                    "pos": server.get_marker_position(marker_id),
                }
            )
        paths = server.get_path_state()
        return json.dumps(
            {
                **status,
                "markers": markers,
                "z_step_m": cfg.touch_remote.z_step_m,
                "z_notch_px": cfg.touch_remote.z_notch_px,
                "paths_on": cfg.ui.feature_on("paths"),
                "recording": paths.get("recording") is not None,
                "locked": sorted(int(m) for m in paths.get("locks", {})),
            }
        )


def _register_path_routes(app: Bottle, server: ConfigWebServer) -> None:
    """Register the path editor's routes: the paths, recording, and the view over the video frame."""
    from openfollow.paths.engine import path_ends
    from openfollow.paths.geometry import PathPoint, build_curve
    from openfollow.paths.network import extend_to_corners

    def _snapshot() -> dict[str, Any]:
        cfg = _last_whole_config(server)
        state = server.get_path_state()
        return {
            "show_paths": cfg.paths.show_paths,
            "slide_time": cfg.paths.slide_time,
            "paths": [asdict(path) for path in cfg.paths.paths],
            "recording": state.get("recording"),
            "locks": {str(marker_id): name for marker_id, name in state.get("locks", {}).items()},
            "floor_z": cfg.grid.z_offset,
            "max_paths": MAX_PATHS,
            "max_points": MAX_PATH_POINTS,
            "markers": [marker_id for marker_id, _x, _y in server.get_marker_positions()],
        }

    def _body() -> dict[str, Any] | str:
        data = _load_json_body()
        if not isinstance(data, dict):
            return _json_error(400, "Expected a JSON object")
        return data

    def _name_error(cfg: AppConfig, name: str, current: PathConfig | None) -> str | None:
        if not name:
            return "Use letters, digits, '.', '-' or '_' in a path name, and not dots alone."
        clash = cfg.paths.find(name)
        if clash is not None and clash is not current:
            return f"A path called {clash.name} already exists."
        return None

    @app.get(_PATHS_API)
    def paths_list() -> Any:
        response.content_type = "application/json"
        return json.dumps(_snapshot())

    @app.post(_PATHS_API)
    def paths_create() -> Any:
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        with _config_write_lock:
            cfg = _config_for_save(server)
            if len(cfg.paths.paths) >= MAX_PATHS:
                return _json_error(409, f"Paths are limited to {MAX_PATHS}.")
            name = path_name_from(data.get("name", "")) if data.get("name") else ""
            if data.get("name") and (problem := _name_error(cfg, name, None)) is not None:
                return _json_error(400, problem)
            cfg.paths.paths.append(PathConfig(name=name))
            cfg.paths.__post_init__()
            created = cfg.paths.paths[-1].name
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "name": created})

    @app.put(_PATHS_API + "/<name>")
    def paths_update(name: str) -> Any:
        """Change a path's name, closed and release options, or its whole list of points."""
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        with _config_write_lock:
            cfg = _config_for_save(server)
            path = cfg.paths.find(name)
            if path is None:
                return _json_error(404, f"No path called {name}.")
            was = path.name
            if "name" in data:
                new_name = path_name_from(data["name"])
                if (problem := _name_error(cfg, new_name, path)) is not None:
                    return _json_error(400, problem)
                path.name = new_name
            for flag in ("closed", "release_at_start", "release_at_end"):
                if flag in data:
                    setattr(path, flag, _as_bool(data[flag], getattr(path, flag)))
            if "points" in data:
                if not isinstance(data["points"], list):
                    return _json_error(400, "points must be a list")
                path.points = data["points"]
            path.__post_init__()
            if path.name != was:
                server.path_renaming(was, path.name)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "path": asdict(path)})

    @app.post(_PATHS_API + "/<name>/active")
    def paths_set_active(name: str) -> Any:
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        with _config_write_lock:
            cfg = _config_for_save(server)
            path = cfg.paths.find(name)
            if path is None:
                return _json_error(404, f"No path called {name}.")
            path.active = _as_bool(data.get("active"), path.active)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "active": path.active})

    @app.delete(_PATHS_API + "/<name>")
    def paths_delete(name: str) -> Any:
        response.content_type = "application/json"
        with _config_write_lock:
            cfg = _config_for_save(server)
            path = cfg.paths.find(name)
            if path is None:
                return _json_error(404, f"No path called {name}.")
            cfg.paths.paths.remove(path)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    @app.post(_PATHS_API + "/<name>/record")
    def paths_record(name: str) -> Any:
        """Start recording into a path (``{"on": true}``) or stop (``{"on": false}``)."""
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        on = _as_bool(data.get("on"), False)
        if _last_whole_config(server).paths.find(name) is None:
            return _json_error(404, f"No path called {name}.")
        if not server.record_path(name if on else None):
            return _json_error(409, "Paths are switched off.")
        return json.dumps({"success": True, "recording": name if on else None})

    @app.get(_PATHS_API + "/marker/<marker_id:int>")
    def paths_marker_position(marker_id: int) -> Any:
        """Where a marker is, without a zone's lift, for "Point from marker"."""
        response.content_type = "application/json"
        position = server.get_marker_position(marker_id)
        if position is None:
            return _json_error(404, f"Marker {marker_id} has no position on this station.")
        x, y, z = position
        return json.dumps({"x": x, "y": y, "z": z})

    @app.post(_PATHS_API + "/view")
    def paths_view() -> Any:
        """Every path and its points as seen by the saved camera in a ``w`` x ``h`` picture; null behind it."""
        response.content_type = "application/json"
        data = _body()
        if isinstance(data, str):
            return data
        try:
            w, h = float(data["w"]), float(data["h"])
            _require_wizard_canvas(w, h)
        except (KeyError, TypeError, ValueError):
            return _json_error(400, "w and h must be the picture's size in pixels")
        cfg = _last_whole_config(server)
        params, lens = _camera_view(cfg)

        def seen(points: list[tuple[float, float, float]]) -> list[list[float] | None]:
            return _picture_points(params, lens, w, h, points)

        curves = [
            build_curve([PathPoint(p.x, p.y, p.z, p.radius) for p in path.points], path.closed)
            for path in cfg.paths.paths
        ]
        # Active paths as the station walks them: an end on another's corner point runs on to its arc.
        active = {
            i: c
            for i, (path, c) in enumerate(zip(cfg.paths.paths, curves, strict=True))
            if path.active and c is not None
        }
        for i, carried in zip(active, extend_to_corners(list(active.values())), strict=True):
            curves[i] = carried
        views = []
        for path, curve in zip(cfg.paths.paths, curves, strict=True):
            corners = [(p.x, p.y, p.z) for p in path.points]
            ends = path_ends(path, curve)
            tips, backs = seen([e.at for e in ends]), seen([e.inside for e in ends])
            views.append(
                {
                    "name": path.name,
                    "line": seen(curve.drawn() if curve is not None else corners),
                    "points": seen(corners),
                    "ends": [
                        {"at": at, "inside": inside, "releases": end.releases}
                        for end, at, inside in zip(ends, tips, backs, strict=True)
                    ],
                }
            )
        markers = []
        for marker_id, _x, _y in server.get_marker_positions():
            position = server.get_marker_position(marker_id)
            if position is not None:
                markers.append({"id": marker_id, "at": seen([position])[0]})
        return json.dumps({"paths": views, "markers": markers})


def _refuse_over_unreadable_config(callback: Callable[..., Any]) -> Callable[..., Any]:
    """A route plugin answering a write that found the config file empty or unreadable, for the save-feedback line."""

    @functools.wraps(callback)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return callback(*args, **kwargs)
        except ConfigFileUnreadableError as error:
            logger.warning("%s: %s", "Not exported" if request.method == "GET" else "Not saved", error)
            said, step = config_problem_words(error)
            return _save_failed(
                409, f"The settings file on this station {said}", f"{step}.", settings_file=config_problem_kind(error)
            )
        except restore_hold.HeldForRestartError as error:
            logger.warning("Not saved: %s", error)
            return _save_failed(409, "OpenFollow is restarting.", "Save again once it is back.")

    return wrapper


def setup_routes(app: Bottle, server: ConfigWebServer) -> None:
    """Register all routes on the Bottle app."""
    app.install(_refuse_over_unreadable_config)
    # A file that breaks before the first request is then served as it read here, not as its backup.
    _CONFIG_CACHE.load(server.config_path)

    # Mirror bundled system templates into the operator's templates folder
    # on every start. Idempotent overwrite enforces the "system templates
    # are immutable" contract against direct filesystem tampering; the
    # bootstrap creates the destination folder on demand.
    try:
        seed_system_templates(_templates_root(server))
    except OSError as exc:  # pragma: no cover – defensive fallback for read-only mounts / perm errors
        # Filesystem-level failure (read-only mount, permission
        # error). Log and continue – the loader can still surface
        # operator-saved templates from ``user/`` if that subfolder
        # is writable, and a missing ``system/`` is a valid state
        # (the UI will show only user templates instead).
        logger.warning(
            "Could not seed system templates into %s: %s",
            _templates_root(server),
            exc,
        )

    # -- PIN authentication ---------------------------------------------------

    # One throttle per server: shared by ``/login`` (form) and the peer-auth
    # signature path so an attacker can't sidestep the lockout by alternating
    # vectors. Per-IP keyed.
    login_throttle = LoginThrottle()
    peer_reachability = PeerReachability(lambda ip, port: _peer_probe_refusal(ip, port, server.display_port))

    def _station_rows(local_version: str) -> list[PeerRow]:
        peers, departed = server.get_peers_and_departed()
        return peer_reachability.rows(peers, departed, local_version)

    # Rejects a captured signed peer request replayed within the timestamp
    # window (the signature alone is valid + recent but single-use here).
    peer_replay_cache = peer_auth.ReplayCache()

    def _abort_if_locked(remote: str) -> None:
        """Raise 429 + ``Retry-After`` when ``remote`` is currently locked out.

        ``bottle.abort`` builds a fresh ``HTTPError`` and discards anything
        previously set on the thread-local ``response`` object, so the
        ``Retry-After`` header has to ride on the raised response itself.
        """
        remaining = login_throttle.remaining_lockout(remote)
        if remaining > 0.0:
            # ``ceil`` so a partial-second remainder rounds up to the next
            # whole second (HTTP Retry-After is integer-valued), and
            # ``max(1, …)`` so we never advertise "retry now" when we're
            # actually still locked. ``int(remaining) + 1`` would overshoot
            # by a whole second on integer remainders (e.g. cap == 30.0).
            retry_after = max(1, math.ceil(remaining))
            raise HTTPResponse(
                body="Too many failed authentication attempts",
                status=429,
                headers={"Retry-After": str(retry_after)},
            )

    def _begin_or_abort(remote: str) -> None:
        """Atomically reserve a single credential guess for ``remote`` or raise
        429. Serializes concurrent guesses for one IP so a burst of parallel
        requests can't each slip a guess through the window between the lockout
        check and the failure record. Must be followed by exactly one
        ``record_success`` / ``record_failure``.
        """
        wait = login_throttle.begin_attempt(remote)
        if wait > 0.0:
            retry_after = max(1, math.ceil(wait))
            raise HTTPResponse(
                body="Too many authentication attempts",
                status=429,
                headers={"Retry-After": str(retry_after)},
            )

    # Request-scoped config: ``_check_auth`` and the handler share one copy per request.
    # Thin wrapper over module-level ``_request_config``.
    def _request_scoped_config() -> AppConfig:
        return _request_config(server)

    def _refused(refusal: HostRefusal) -> HTTPResponse:
        """The 403 for a change made through a refused name, in the shape its caller reads."""
        if not _is_navigation():
            body = json.dumps({"error": refusal.message, "action": refusal.action, "href": refusal.href})
            return HTTPResponse(body=body, status=403, headers={"Content-Type": "application/json"})
        cfg = _request_scoped_config()
        page_context = {
            "host_refusal": refusal,
            "on_device": _is_on_device_request(),
            "cancel_button": _cancel_button_label(cfg),
            **_platform_context(cfg, server),
        }
        if request.path == "/login":
            page = template("login", error=f"Not logged in. {refusal.message}", **page_context)
        else:
            page = template("refused", **page_context)
        return HTTPResponse(body=page, status=403)

    pin_before, pin_before_until = "", 0.0

    def _crossed_the_pin_change() -> bool:
        """A poll that left the page before the answer with the new login reached it."""
        if request.method != "GET" or time.monotonic() >= pin_before_until:
            return False
        return not pin_before or request.get_cookie(_AUTH_COOKIE, secret=pin_before) == "ok"

    @app.hook("before_request")
    def _check_auth() -> Any:
        cfg = _request_scoped_config()
        pin = cfg.web_pin

        # CSRF / DNS-rebind defence, applied whether or not a PIN is set. A
        # station with no PIN still must not let an attacker page drive it:
        # a cross-origin form POST needs no preflight and no response access,
        # which is enough to wipe the config or restart the unit. Browsers
        # always send the header on a state-changing request; its absence
        # means a non-browser client, which this threat model does not cover.
        if request.method not in _SAFE_HTTP_METHODS:
            refusal = _host_refusal(_request_origin_host(), cfg.station_fqdn)
            if refusal is not None:
                raise _refused(refusal)

        if not pin:
            return

        path = request.path
        if (
            path == "/login"
            or path.startswith("/assets/")
            # About / license pages are AGPLv3 §5(d) "Appropriate Legal
            # Notices" reachable pre-auth; they expose no privileged state.
            or path == "/about"
            or path == "/about/license.txt"
            # The help the platform and permission boxes open, shown on the login page too.
            or path in _PUBLIC_HELP_PATHS
        ):
            return
        # The global HTMX modal poll in ``base.tpl`` fires every 3 s,
        # including from ``/login``. Without this exemption the
        # unauthenticated branch below would ``HX-Redirect: /login`` the
        # poll, looping reload→poll→reload. The route gates on the auth
        # cookie and returns an empty partial when unauthenticated.
        if path == "/system/privilege/password/modal":
            return

        # Peer-to-peer (HMAC-signed) request; the PIN itself never travels.
        signature = request.headers.get(peer_auth.SIGNATURE_HEADER, "")
        timestamp = request.headers.get(peer_auth.TIMESTAMP_HEADER, "")
        if signature and timestamp:
            remote = _client_address()
            # Reject locked-out IPs *before* the body read + HMAC compute,
            # so a flood of bogus signatures can't keep us hashing.
            _abort_if_locked(remote)
            # Guard the pre-auth body read: ``peer_auth.verify`` must
            # hash the full body before the signature proves the sender,
            # so an unauthenticated client could otherwise force an
            # unbounded spool. Reject anything that either (a) does not
            # declare a Content-Length at all – bottle would read into a
            # tempfile of unpredictable size – or (b) declares more
            # than ``MAX_SIGNED_BODY_SIZE``.
            content_length = request.content_length
            if content_length is None or content_length > peer_auth.MAX_SIGNED_BODY_SIZE:
                abort(413, "Signed request body too large or unspecified")
            # Read one extra byte so a client that lies about its
            # Content-Length is also caught. Bottle will only have
            # buffered up to the declared Content-Length, so this read
            # is naturally bounded.
            body = request.body.read(peer_auth.MAX_SIGNED_BODY_SIZE + 1)
            # pragma: no cover – defence against a peer lying about
            # Content-Length (body longer than declared). Bottle only
            # buffers up to Content-Length so this read is naturally bounded;
            # reproducing the lie needs a hand-crafted WSGI test client.
            if len(body) > peer_auth.MAX_SIGNED_BODY_SIZE:  # pragma: no cover
                abort(413, "Signed request body exceeded declared Content-Length")
            # Rewind so downstream handlers (json.loads, request.forms,
            # etc.) still see the full body.
            request.body.seek(0)
            qs = request.environ.get("QUERY_STRING", "")
            signed_path = path + (f"?{qs}" if qs else "")
            # Reserve the guess atomically so concurrent signature checks for
            # this IP serialize to one per window (the early lockout check
            # above is a cheap pre-filter; this is the race-free gate).
            _begin_or_abort(remote)
            if peer_auth.verify(
                pin,
                request.method,
                signed_path,
                body,
                timestamp,
                signature,
            ):
                # Valid + recent, but reject a replay of the same signature
                # within the window (counts as a failure to escalate the
                # throttle against a replay flood).
                if not peer_replay_cache.check_and_record(signature):
                    login_throttle.record_failure(remote)
                    abort(401, "Replayed peer request")
                login_throttle.record_success(remote)
                return
            # Signature present but invalid: fail closed rather than
            # falling through to cookie auth so a broken peer can't
            # accidentally rely on stale cookies.
            login_throttle.record_failure(remote)
            abort(401, "Invalid peer signature")

        # ``SameSite=Strict`` cookies are keyed on *site*, so a hostname an
        # attacker rebinds to the device IP reads as same-site and the browser
        # still attaches the auth cookie. The origin check above runs before
        # this, so a valid cookie riding a rebind is already rejected.
        if request.get_cookie(_AUTH_COOKIE, secret=pin) == "ok":
            return

        if path.startswith("/api/"):
            abort(401, "Authentication required")
        elif request.headers.get("HX-Request"):
            if _crossed_the_pin_change():
                raise HTTPResponse(status=204)
            raise HTTPResponse(body="", headers={"HX-Redirect": "/login"})
        else:
            _redirect("/login")

    def _log_in(resp: Any, pin: str) -> None:
        # ``SameSite=Strict`` blocks the browser from attaching this
        # cookie to any cross-site request, including top-level
        # navigations. That alone defeats most CSRF vectors against
        # the state-changing endpoints without needing a separate
        # token layer. OpenFollow is LAN-only so the reduced
        # cross-site ergonomics (e.g., following a link into the
        # admin UI from a different origin) don't matter.
        resp.set_cookie(_AUTH_COOKIE, "ok", secret=pin, httponly=True, path="/", samesite="strict")

    def _stay_logged_in(pin: str, pin_was: str) -> None:
        """The cookie is signed with the PIN: the browser that changed it gets the one for the new PIN."""
        nonlocal pin_before, pin_before_until
        if pin and pin != pin_was:
            pin_before, pin_before_until = pin_was, time.monotonic() + _PIN_CHANGE_GRACE_S
            _log_in(response, pin)

    @app.get("/login")
    def login_page() -> Any:
        cfg = _request_scoped_config()
        if not cfg.web_pin:
            _redirect("/")
        return template(
            "login",
            error="",
            on_device=_is_on_device_request(),
            cancel_button=_cancel_button_label(cfg),
            **_page_host_context(cfg, server),
        )

    @app.post("/login")
    def login_submit() -> Any:
        cfg = _request_scoped_config()
        pin = cfg.web_pin
        if not pin:
            _redirect("/")

        remote = _client_address()
        # Reserve a single guess atomically: refuse while locked out (short-
        # circuits any timing leak from compare_digest) AND serialize
        # concurrent submissions for this IP to one guess per window.
        _begin_or_abort(remote)

        entered = request.forms.get("pin", "")
        if hmac.compare_digest(entered, pin):
            login_throttle.record_success(remote)
            resp = HTTPResponse(status=303, headers={"Location": "/"})
            _log_in(resp, pin)
            raise resp

        login_throttle.record_failure(remote)
        return template(
            "login",
            error="Incorrect PIN",
            on_device=_is_on_device_request(),
            cancel_button=_cancel_button_label(cfg),
            **_page_host_context(cfg, server),
        )

    @app.post("/logout")
    def logout() -> Any:
        resp = HTTPResponse(status=303, headers={"Location": "/login"})
        resp.delete_cookie(_AUTH_COOKIE, path="/")
        raise resp

    # -- Helpers --------------------------------------------------------------

    def _render_general(cfg: AppConfig, *, saved: bool = False) -> Any:
        """Render the General section with shared context."""
        return template("partials/general", **_build_general_template_data(server, cfg, saved=saved))

    def _render_video_source(
        cfg: AppConfig,
        *,
        saved: bool = False,
    ) -> Any:
        """Render the Video Source section.

        The save response carries no failure: the swap is asynchronous, so the
        live verdict at this instant still describes the source the operator
        just replaced. The section does not poll, so naming the old URL would
        leave it on screen until a page reload - reading as if the fix failed.
        """
        video = None if saved else server.get_runtime_stats().get("video")
        data: dict[str, Any] = {
            "config": cfg,
            "saved": saved,
            "latency": _latency_view(cfg),
        }
        data.update(_build_input_template_data(cfg, video))
        return template("partials/video_source", **data)

    def _latency_view(cfg: AppConfig) -> dict[str, Any]:
        """The Camera Latency row; hidden while the saved source is the Media Gallery."""
        return latency_row_view(
            server.get_runtime_stats(), gallery=cfg.video_source_type == MEDIA_GALLERY, now=time.time()
        )

    def _latency_dialog(*, before_start: bool) -> Any:
        dialog = latency_dialog_view(server.get_latency_status(), before_start=before_start)
        # The warnings renew the Operator Screen's card under this token while they show.
        warning = server.latency_warning.token() if dialog["state"] == "intro" else ""
        return template("partials/video_source_latency_dialog", dialog=dialog, warning=warning)

    def _load_config_for_edit() -> AppConfig:
        """Fresh disk load with the live per-marker move speeds overlaid.

        The disk copy doesn't know the runtime R/T + gamepad-bumper speeds, so an
        operator-local section save would otherwise write stale speeds. Overlaying
        the live values makes the write faithful and the subsequent hot-reload a
        no-op for that (device-local, runtime-authoritative) field.
        """
        cfg = _config_for_save(server)
        speeds = server.get_marker_move_speeds()
        if speeds:
            cfg.marker_move_speeds = dict(speeds)
        return cfg

    def _save_section_from_form(
        section: str,
        *,
        bool_fields: tuple[str, ...] = (),
        extra_fields: dict[str, Any] | None = None,
    ) -> AppConfig:
        form_data = _changed_fields(request.forms, bool_fields)
        if extra_fields:
            form_data.update(extra_fields)
        with _config_write_lock:
            cfg = _load_config_for_edit()
            # In imperial mode, length/speed fields arrive as imperial
            # strings ("5 ft 6 in"). Rewrite to canonical metric before the
            # metric-only section parsers run, so storage stays metric.
            _normalize_unit_fields(section, form_data, cfg)
            apply_section_data(cfg, section, form_data)
            save_config(cfg, server.config_path)
        return cfg

    @app.get("/assets/<filename:path>")
    def get_asset(filename: str) -> Any:
        """Serve bundled static web assets.

        Assets referenced from ``base.tpl`` carry a ``?v=<build>`` cache-bust
        token, so a versioned request is safe to cache hard ("immutable") –
        a new build changes the URL. A request without the token (a direct
        hit or an unversioned reference) must revalidate so it can never
        pin a stale copy.
        """
        result = static_file(filename, root=str(_WEB_STATIC_DIR))
        # Only cache successful bodies; never pin a 404/403 (an HTTPError),
        # which would otherwise let a transient miss stick for a year.
        if isinstance(result, HTTPResponse) and result.status_code in (200, 206, 304):
            if request.query.get("v"):
                result.set_header("Cache-Control", "public, max-age=31536000, immutable")
            else:
                result.set_header("Cache-Control", "no-cache")
        return result

    @app.get("/help/<doc_id>.html")
    def get_help_doc(doc_id: str) -> Any:
        """Render a bundled help Markdown doc to an HTML fragment.

        ``doc_id`` maps 1:1 to ``openfollow/web/help/<doc_id>.md`` and is
        the ``data-help`` value the section "?" button carries. Guarded by
        a slug allow-list and a resolved-path containment check so a regex
        slip can't read a file outside the help directory. It shows the
        station's platform's text unless ``?platform=`` names another.
        """
        if not _HELP_ID_RE.fullmatch(doc_id):
            abort(404)
        md_path = (_WEB_HELP_DIR / f"{doc_id}.md").resolve()
        if _WEB_HELP_DIR.resolve() not in md_path.parents or not md_path.is_file():
            abort(404)
        platform = request.query.get("platform", station_platform())
        if platform not in PLATFORMS:
            abort(400, f"platform must be one of {', '.join(PLATFORMS)}")
        response.content_type = "text/html; charset=utf-8"
        return render_help_doc(md_path.read_text(encoding="utf-8"), platform)

    @app.get("/about")
    def about_page() -> Any:
        """About / license page (AGPLv3 §5(d) "Appropriate Legal Notices").

        Public (pre-auth), so it must expose no config state. ``config`` is
        deliberately NOT passed: ``base.tpl`` guards every ``config`` use with
        ``defined('config')``, so the page degrades cleanly and no config can
        leak as templates evolve. Only the derived cancel-button label is
        passed (for the on-device close-browser hint)."""
        cfg = _request_scoped_config()
        return template(
            "about",
            license_text=_read_license_text(),
            third_party_html=_third_party_notices_html(),
            written_offer_html=_written_offer_html(),
            on_device=_is_on_device_request(),
            cancel_button=_cancel_button_label(cfg),
            **_page_host_context(cfg, server),
        )

    @app.get("/about/license.txt")
    def about_license_txt() -> Any:
        """Serve the bundled AGPLv3 text as plain text (the License tab's
        "Open as plain text" link), or redirect to gnu.org when unbundled."""
        license_path = _license_file_path()
        if license_path is not None:
            return static_file(
                license_path.name,
                root=str(license_path.parent),
                mimetype="text/plain",
            )
        _redirect("https://www.gnu.org/licenses/agpl-3.0.txt")

    # --- HTML Page Routes ---

    def _osc_dropdown_templates() -> tuple[
        list[_UserTemplateView],
        list[_UserTemplateView],
    ]:
        """Scan the OSC-output templates once and partition into
        ``(user, system)`` dropdown views.

        Both the initial page render and the section partial render need both
        lists; one scan does a single glob + JSON parse instead of two. The
        initial page load must feed the partial both lists, or the partial's
        ``defined()`` fallback collapses to empty until an HTMX refresh.
        """
        # ``list_templates_by_type`` already drops failed loads (entries whose
        # envelope didn't decode), so every entry here has a non-None template.
        entries = list_templates_by_type(
            _templates_root(server),
            "osc_output",
        )
        user: list[_UserTemplateView] = []
        system: list[_UserTemplateView] = []
        for entry in entries:
            tmpl = entry.template
            # ``list_templates_by_type`` drops failed loads, so ``tmpl`` is
            # always present here; the assert just narrows it for mypy.
            assert tmpl is not None  # pragma: no branch
            view = _UserTemplateView(
                id=tmpl.id,
                name=tmpl.name,
                address=tmpl.payload.get("address", ""),
                args=list(tmpl.payload.get("args", [])),
                # ``file:<filename>`` is the stable lookup key – see
                # the dataclass docstring for why id alone isn't safe.
                select_value=f"file:{entry.filename}",
            )
            (system if entry.is_system else user).append(view)
        # By display name, not the loader's filename order: a slug suffix
        # sorts a variant above the entry it varies ("etc-eos-user-99"
        # before "etc-eos"), which reads as the wrong default in the picker.
        user.sort(key=lambda v: v.name.casefold())
        system.sort(key=lambda v: v.name.casefold())
        return user, system

    @app.get("/")
    def index() -> Any:
        """Main configuration page."""
        config = _request_scoped_config()
        local = server.get_local_peer_info()
        # ``index.tpl`` includes the detection partial directly (no HTMX
        # kick), so the initial render must supply the same context as
        # ``/section/detection`` or the dropdowns collapse to "(unavailable)"
        # fallbacks even when extras are installed.
        extras = _get_detection_extras_status()
        # The live boxes' figures for the initial render (what the poll returns),
        # so the section reads filled-in values immediately.
        diag_cards = _build_diagnostics_cards(server)
        osc_user_templates, osc_system_templates = _osc_dropdown_templates()
        return template(
            "index",
            config=config,
            peer_rows=_station_rows(local.version),
            local=local,
            station_down=server.station_interface_down,
            stats=server.get_runtime_stats(),
            camera_video_size=_camera_video_size(server),
            **_recording_context(server, config),
            controller_slots=_controller_slots_view(server),
            local_ips=_get_local_ips(),
            update_status=server.get_update_status(),
            fqdn_problems=server.get_station_fqdn_problems(),
            # index.tpl includes the General partial directly, so the initial
            # render must supply the Software Update section's version label.
            current_version=openfollow.__version__,
            # Update-available box (General section) + footer flag (base.tpl);
            # read once so the flag and version label can't disagree mid-render.
            **_page_update_context(server),
            **_page_host_context(config, server),
            # index.tpl includes the General partial directly, so the platform
            # gate for the Startup box has to be supplied here too.
            startup_supported=_startup_settings_supported(),
            # Overview's Restart and shut down group.
            station_power=server.station_power_offered(),
            button_names=sorted(VALID_BUTTON_NAMES),
            keyboard_layout=build_keyboard_layout_view(config),
            detection_missing=_get_detection_missing_deps(config),
            detection_extras_installed=extras,
            detection_install=server.get_detection_install_status(),
            detection_tiers=_detection_tiers(extras, storage_path=config.detection.storage_path),
            detection_available_models=_available_models(
                extras,
                config.detection.model,
                storage_path=config.detection.storage_path,
            ),
            detection_installed_models=_detection_installed_models(config.detection.storage_path),
            detection_storage_info=_detection_storage_info(config.detection.storage_path),
            osc_user_templates=osc_user_templates,
            osc_system_templates=osc_system_templates,
            # Marker chips / unresolved pills / status dots must render at
            # first paint, not only after a save – same context the section
            # render builds.
            **_osc_bindings_marker_context(config),
            # MIDI Devices table needs the live discovered-devices list so
            # it renders connected ports at first paint, not after the first
            # HTMX refresh.
            midi_devices=_midi_device_context(config, server.midi_discovered_devices()),
            # Per-controlled-marker fader snapshot so the MIDI page's
            # read-only Marker Faders strips render populated at first paint.
            marker_fader_values=server.marker_fader_values(),
            fader_values=server.midi_fader_values(),
            # Fader / device-alias names so the OSC bindings partial pre-fills
            # its dropdowns at first render.
            **_osc_binding_form_sources(config),
            # Per-controlled-marker faders for the unified Fader-on-Change
            # source dropdown (names from the live marker catalog, not config).
            marker_fader_names=_marker_fader_names_for_form(server),
            diagnostics_cards=diag_cards,
            on_device=_is_on_device_request(),
            cancel_button=_cancel_button_label(config),
            psn_source_advisory=server.get_psn_source_advisory(),
            latency=_latency_view(config),
            **_build_input_template_data(config, server.get_runtime_stats().get("video")),
        )

    @app.get("/section/overview")
    def get_overview() -> Any:
        """The Station Network rows: every station heard, and whether its web UI answers this one."""
        local = server.get_local_peer_info()
        # Poll returns only the peer rows – the box around them is rendered once
        # at page load (partials/diagnostics) and never re-swapped, so it can't
        # flicker.
        return template(
            "partials/overview_peers",
            rows=_station_rows(local.version),
            local=local,
            station_down=server.station_interface_down,
            surface_locked=_surface_locked(server),
        )

    @app.get("/section/controller_slots")
    def get_controller_slots() -> Any:
        """The Controller Slots table, from the main loop's latest stats snapshot."""
        return template("partials/controller_slots_table", controllers=_controller_slots_view(server))

    @app.post("/section/controller_slots/<action:re:identify|forget|pin|unpin|cancel-pin>/<index:int>")
    def controller_slot_action(action: str, index: int) -> Any:
        """Queue an action for one slot; the main loop, which owns the slots, runs it."""
        server.request_slot_action(action, index, request.forms.get("ref", ""))
        return template("partials/controller_slots_table", controllers=_controller_slots_view(server))

    @app.post("/section/controller_slots/marker/<index:int>")
    def controller_slot_marker(index: int) -> Any:
        """Queue the marker picked for one slot; the main loop checks it is one this station controls."""
        raw = request.forms.get("marker_id", "")
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 32):
            return _save_failed(400, "The station received no marker.", "Pick one of the controlled markers.")
        server.request_slot_marker(index, request.forms.get("ref", ""), int(raw))
        return template("partials/controller_slots_table", controllers=_controller_slots_view(server))

    @app.get("/section/video_source/failure")
    def get_video_source_failure() -> Any:
        """Just the video failure box, for the Camera & Grid tab and the Setup Wizard to poll.

        Only the box: re-swapping the Video Source form would discard whatever
        the operator is part-way through typing into the URL or password
        fields, which is precisely what they are there to do when it fails.
        The Camera & Grid tab sends the Measure latency row's key too; between
        runs a changed row rides along out of band.
        """
        return _video_source_boxes() + _latency_row_if_changed(request.query.get("latency"))

    def _video_source_boxes() -> str:
        data = _video_box_data(server.get_runtime_stats().get("video"))
        if not (data["video_failure_text"] or data["video_error_message"] or data["video_limits_text"]):
            return ""
        return str(
            template(
                "partials/video_source_boxes",
                failure_text=data["video_failure_text"],
                error_message=data["video_error_message"],
                failure_action=data["video_failure_action"],
                limits_text=data["video_limits_text"],
                limits_action=data["video_limits_action"],
            )
        )

    def _latency_row_if_changed(seen: str | None) -> str:
        """The Camera Latency row to swap in out of band, when its key differs from ``seen``."""
        if seen is None:
            return ""
        view = _latency_view(_request_scoped_config())
        if view["key"] == seen:
            return ""
        return str(template("partials/video_source_latency", latency=view, oob=True))

    @app.get("/section/video_source/latency")
    def get_video_source_latency() -> Any:
        """The Camera Latency row, fetched again when the Measure dialog closes."""
        return template("partials/video_source_latency", latency=_latency_view(_request_scoped_config()))

    @app.get("/section/video_source/latency/dialog")
    def get_video_source_latency_dialog() -> Any:
        """The Measure dialog: its warnings, or a run going on; ``poll`` is a run's progress box asking again.

        While the run lasts the progress box answers alone. Once it ended, the whole dialog in its
        outcome replaces the dialog's body.
        """
        if request.query.get("poll") is None:
            return _latency_dialog(before_start=True)
        dialog = latency_dialog_view(server.get_latency_status(), before_start=False)
        if dialog["state"] == "running":
            return template("partials/video_source_latency_dialog", dialog=dialog, progress_only=True)
        response.set_header("HX-Retarget", "#latency-dialog")
        response.set_header("HX-Reswap", "outerHTML")
        return _latency_dialog(before_start=False)

    def _latency_warning_token(value: Any) -> str | None:
        token = _as_str(value, "")
        return token if _LATENCY_WARNING_TOKEN.fullmatch(token) else None

    @app.post("/section/video_source/latency/warning")
    def renew_latency_warning() -> Any:
        """The Measure dialog shows its warnings: put the Operator Screen's card up, or keep it up."""
        token = _latency_warning_token(request.forms.get("token"))
        if token is None:
            return HTTPResponse(status=400)
        server.latency_warning.renew(token)
        return HTTPResponse(status=204)

    @app.post("/section/video_source/latency/warning/close")
    def close_latency_warning() -> Any:
        """The Measure dialog closed on its warnings: the card goes at once (a beacon, so no answer is read)."""
        token = _latency_warning_token(request.query.get("token"))
        if token is None:
            return HTTPResponse(status=400)
        server.latency_warning.close(token)
        return HTTPResponse(status=204)

    @app.post("/section/video_source/latency")
    def start_video_source_latency() -> Any:
        """Start a camera latency run and answer with the dialog measuring; 409 with the reason while one cannot run."""
        refusal = latency_unavailable(server.get_runtime_stats())
        if refusal is not None:
            failure = LatencyFailure(refusal)
            return _save_failed(409, failure.text, failure.action)
        token = _latency_warning_token(request.forms.get("token"))
        if token is not None:
            server.latency_warning.close(token)
        server.request_latency()
        return _latency_dialog(before_start=False)

    @app.get("/section/general/network_state")
    def get_general_network_state() -> Any:
        """Render JUST the read-only Network Interface block.

        Polled every 5s from inside the Network sub-section of the
        General tab so the surrounding form fields (Web PIN etc.) are
        not refreshed mid-typing – refreshing the full General section
        would clobber any half-entered PIN input.
        """
        return template(
            "partials/network_state",
            network_state=server.get_network_state(),
        )

    # ----------------------------------------------------------------------
    # Web write path for Pi network settings. Mirrors the on-screen flow
    # (``runtime/app_modes_network.py``): same ``validate_apply`` + adapter
    # ``apply_ipv4`` / ``renew_lease`` backend, surfaced as an editable form.
    # Gated by ``web_pin`` session auth like every other config section.
    # ----------------------------------------------------------------------

    _NETWORK_METHODS = ("dhcp", "dhcp_manual", "static")
    _DHCP_MANUAL_ABSENT = (
        "DHCP with manual address takes its subnet from a lease, and this interface has none yet. Use Static."
    )
    _NETWORK_METHOD_LABELS = {
        "dhcp": "DHCP",
        "dhcp_manual": "DHCP + manual",
        "static": "Static",
    }

    def _network_method_value(raw: str) -> str:
        return raw if raw in _NETWORK_METHODS else "dhcp"

    def _vlan_devices(rows: list[dict[str, Any]]) -> set[str]:
        """Interfaces whose device is a VLAN. A removed VLAN's profile goes
        before its device does, so the profile list alone briefly calls it an
        ordinary interface."""
        return {str(row.get("name", "")) for row in rows if row.get("kind") == "vlan"}

    def _build_network_form_context(
        *,
        iface: str | None = None,
        overrides: dict[str, Any] | None = None,
        banner: dict[str, str] | None = None,
        editable: bool = False,
        vlan_form: dict[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
        label_result: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Assemble the ``partials/network`` context from the adapter's raw
        snapshot.

        ``iface`` names the row to expand, and with ``editable`` the one row
        that is writable. ``overrides`` carries submitted input back onto it so
        a validation error keeps what the operator typed; ``vlan_form`` does
        the same for the Add VLAN block, which is otherwise closed.
        ``labels`` replaces the saved labels when the caller has just written
        them; ``label_result`` reports a label save on its row (``iface``, and
        ``error`` with the ``entered`` text, or ``saved``).
        """
        if request.query.get("scan"):
            server.rescan_network()
        cfg = server.get_network_config(iface)
        if not cfg or not cfg.get("interfaces"):
            mode_cfg = _request_scoped_config()
            unavailable: dict[str, Any] = {
                "available": False,
                "writable": bool(cfg.get("writable")) if cfg else False,
                "editable": editable,
                "banner": banner,
                "vlan_form": {},
                "mode": mode_cfg.network_mode,
            }
            if mode_cfg.network_mode == NETWORK_MODE_SIMPLE:
                # The picker is the only way to move a Simple station: offered from the kernel's list.
                from openfollow.net_utils import list_iface_ipv4, present_interfaces

                addresses = dict(list_iface_ipv4())
                _station_picker(
                    unavailable,
                    mode_cfg.psn_source_iface,
                    [(name, addresses.get(name, "")) for name in sorted(present_interfaces())],
                    mode_cfg.interface_labels,
                )
            return unavailable
        net: dict[str, Any] = {
            "available": True,
            "editable": editable,
            "writable": cfg.get("writable", False),
            "nm_missing": optional_packages.network_manager_missing(writable=bool(cfg.get("writable"))),
            "backend": cfg.get("backend"),
            "interfaces": cfg.get("interfaces", []),
            "active_interface": cfg.get("active_interface", ""),
            "method": _network_method_value(cfg.get("method", "dhcp")),
            "address": cfg.get("address", ""),
            "prefix": cfg.get("prefix"),
            "subnet_mask": cfg.get("subnet_mask", ""),
            "router": cfg.get("router", ""),
            "dns": list(cfg.get("dns", [])),
            "lease_display": cfg.get("lease_display"),
            "banner": banner,
        }
        rows = server.get_network_interfaces()
        if not rows:
            # No richer provider wired (or it failed): synthesise the list from
            # the single-interface snapshot so the card still renders every
            # adapter. Only the open interface has address / method detail,
            # which is exactly what the card showed before the list existed.
            rows = [
                {
                    "name": name,
                    "address": net["address"] if name == net["active_interface"] else "",
                    "prefix": net["prefix"] if name == net["active_interface"] else None,
                    "method": net["method"] if name == net["active_interface"] else "",
                    "subnet_mask": net["subnet_mask"] if name == net["active_interface"] else "",
                    "router": net["router"] if name == net["active_interface"] else "",
                    "dns": list(net["dns"]) if name == net["active_interface"] else [],
                    "lease_display": net["lease_display"] if name == net["active_interface"] else None,
                }
                for name in net["interfaces"]
            ]
        present = {str(row.get("name", "")) for row in rows}
        saved = [row for row in server.get_network_saved() if str(row.get("name", "")) not in present]
        opened = next((row for row in saved if iface and row.get("name") == iface), None)
        if opened is not None:
            net.update(
                active_interface=iface,
                method=_network_method_value(str(opened.get("method", "dhcp"))),
                **{key: opened.get(key) for key in ("address", "prefix", "subnet_mask", "router", "lease_display")},
                dns=list(opened.get("dns", [])),
            )
        # A VLAN row carries its tag so the operator can tell eth0.10 apart
        # from a physical NIC that happens to be named with a dot, and so the
        # delete control renders only where deleting is meaningful.
        vlan_info = server.get_network_vlans()
        vlan_ids = {str(v.get("name", "")): v.get("vlan_id") for v in vlan_info.get("vlans", [])}
        net["supports_vlans"] = bool(vlan_info.get("supported"))
        net["iface_rows"] = [
            {
                **row,
                "method_label": _NETWORK_METHOD_LABELS.get(row.get("method", ""), row.get("method", "")),
                "vlan_id": vlan_ids.get(str(row.get("name", ""))),
            }
            for row in rows
        ]
        # A VLAN cannot parent another VLAN (no QinQ) and loopback carries no
        # tags, so neither is offered as a parent.
        vlan_names = set(vlan_ids) | _vlan_devices(rows)
        net["vlan_parents"] = [
            name
            for name in (str(row.get("name", "")) for row in rows)
            if name and name not in vlan_names and name not in LOOPBACK_NAMES
        ]
        net["session_iface"] = request_local_iface(request.environ)
        net["session_address"] = request_local_addr(request.environ)
        # Editing is per row, so this names the one row that is editable –
        # and the one forced open, since a row being edited (or carrying an
        # apply's banner) is a row the operator has to be able to see. A view
        # render names none, which is what lets the 5s poll refresh addresses
        # without reopening a row the operator closed.
        net["editing_iface"] = net["active_interface"] if (iface or editable) else ""
        net["vlan_form"] = dict(vlan_form) if vlan_form else {}
        mode_cfg = _request_scoped_config()
        net["mode"] = mode_cfg.network_mode
        simple = mode_cfg.network_mode == NETWORK_MODE_SIMPLE
        labels = mode_cfg.interface_labels if labels is None else labels
        if simple:
            advisory = server.get_web_bind_advisory()
            # A pin Simple cleared still holds the listener until OpenFollow restarts.
            net["web_restart_pending"] = (
                bool(advisory.get("iface_at_start")) and advisory.get("status") == "iface" and not mode_cfg.web_bind
            )
            # What the listener holds now, not the config: a pin waiting on a restart still holds it.
            net["web_everywhere"] = serves_every_interface(server.bind_host)
            # Only what the backend lists as a VLAN: that is what Advanced can remove.
            vlan_names = set(vlan_ids) if net["supports_vlans"] else set()
            _narrow_to_station(net, mode_cfg.psn_source_iface, vlan_names, labels)
        else:
            net["iface_rows"] += _saved_rows(saved, labels)
        _add_adapter_fields(net, labels, label_result)
        if simple:
            # The card lists the station interface alone, so every other labelled adapter is absent from it.
            net["absent_rows"] = []
        # The single-interface snapshot belongs to the row being configured.
        # Captured before the operator's submitted input is layered on, because
        # the row's summary line reports what the adapter holds - a rejected
        # address must not appear there as a live one, with the previous prefix
        # and an up status dot beside it.
        live = {
            "method": net["method"],
            "address": net["address"],
            "prefix": net["prefix"],
            "subnet_mask": net["subnet_mask"],
            "router": net["router"],
            "dns": list(net["dns"]),
            "lease_display": net["lease_display"],
        }
        if overrides:
            net.update(overrides)
        for row in net["iface_rows"]:
            if str(row.get("name", "")) == net["active_interface"]:
                row.update(
                    **live,
                    method_label=_NETWORK_METHOD_LABELS.get(live["method"], live["method"]),
                )
                if overrides:
                    # Only the editable fields carry it back, so the operator
                    # can correct what they typed without it being reported as
                    # the interface's state.
                    row["entered"] = {key: net[key] for key in ("method", "address", "subnet_mask", "router", "dns")}
                break
        return net

    def _station_picker(
        net: dict[str, Any], station: str, options: list[tuple[str, str]], labels: Mapping[str, str]
    ) -> str:
        """Simple's Interface picker: ``options`` as ``(name, address)``, plus a pinned one that is gone.

        Returns the interface the station resolves to. ``station_names`` names each as the UI shows it.
        """
        from openfollow.net_adapters import display_name
        from openfollow.net_utils import auto_station_iface, offered_loopback_ifaces

        auto = auto_station_iface()
        net["station_iface"] = station
        net["station_auto"] = auto
        net["station_options"] = [(name, addr) for name, addr in options if name and name not in LOOPBACK_NAMES]
        # The network backend never lists loopback; where the host offers it, it is offered here too.
        net["station_options"] += offered_loopback_ifaces()
        if station and station not in [name for name, _addr in net["station_options"]]:
            net["station_options"].append((station, ""))
        named = {station, auto, *(name for name, _addr in net["station_options"])}
        net["station_names"] = {name: display_name(name, labels) for name in named if name}
        return station or auto

    def _narrow_to_station(net: dict[str, Any], station: str, vlan_names: set[str], labels: Mapping[str, str]) -> None:
        """Simple: the card shows the station interface alone, and offers the picker that moves it."""
        from openfollow.net_adapters import display_name
        from openfollow.net_utils import offered_loopback

        rows = net["iface_rows"]
        options = [(str(row.get("name", "")), str(row.get("address", ""))) for row in rows]
        resolved = _station_picker(net, station, options, labels)
        # Automatic with no address anywhere shows the first interface, as the Operator Screen edits it.
        resolved = resolved or next((name for name, _addr in net["station_options"] if not offered_loopback(name)), "")
        if resolved and resolved not in [name for name, _addr in options]:
            from openfollow.net_utils import get_iface_ipv4

            # Up but not the backend's: it carries the traffic, it is just not edited here.
            net["station_unmanaged"] = bool(get_iface_ipv4(resolved))
        net["leftover_vlans"] = sorted(display_name(name, labels) for name in vlan_names if name and name != resolved)
        net["iface_rows"] = [row for row in rows if str(row.get("name", "")) == resolved]
        net["vlan_parents"] = []

    def _saved_rows(saved: list[dict[str, Any]], labels: Mapping[str, str]) -> list[dict[str, Any]]:
        """The adapters that are not plugged in but have saved settings, each VLAN under its parent."""
        from openfollow.net_adapters import display_name

        rows = []
        for row in sorted(
            saved, key=lambda r: (str(r.get("vlan_parent") or r.get("name", "")), r.get("vlan_id") or -1)
        ):
            name = str(row.get("name", ""))
            rows.append(
                {
                    **row,
                    "absent": True,
                    "method_label": _NETWORK_METHOD_LABELS.get(str(row.get("method", "")), ""),
                    "forget_vlans": [
                        display_name(str(r.get("name", "")), labels) for r in saved if r.get("vlan_parent") == name
                    ],
                }
            )
        return rows

    def _add_adapter_fields(
        net: dict[str, Any], labels: Mapping[str, str], label_result: dict[str, str] | None
    ) -> None:
        """Which adapter each row is, its label, and the labelled adapters that are not plugged in."""
        from openfollow.net_adapters import adapter_fields, display_name

        result = label_result or {}
        names = [str(row.get("name", "")) for row in net["iface_rows"]]
        for row, name in zip(net["iface_rows"], names, strict=True):
            row.update(adapter_fields(name, labels))
            if row.get("absent") and row.get("vlan_parent"):
                row["vlan_on"] = display_name(str(row["vlan_parent"]), labels)
            if name and name == result.get("iface"):
                row["label_error"] = result.get("error", "")
                row["label_entered"] = result.get("entered", row["label"])
                row["label_saved"] = bool(result.get("saved"))
        net["label_iface"] = result.get("iface", "")
        net["absent_rows"] = [
            {"name": name, "label": label} for name, label in sorted(labels.items()) if name not in names
        ]
        net["display_names"] = {name: display_name(name, labels) for name in names}

    def _resolve_network_iface(iface: str, *, saved_ok: bool = False) -> tuple[str | None, str]:
        """Validate the posted interface against the interfaces the backend reports.

        A privileged adapter write must never receive a raw/forged POST value.
        Blank means "whichever interface the form defaulted to" and resolves to
        the active one. A *named* interface the host does not have is an error,
        never a substitution: applying it to whichever NIC happens to be active
        would rewrite and bounce the one the operator is connected over, and the
        page that posted it had simply gone stale behind an unplugged adapter.

        With ``saved_ok`` an interface that is not present but has saved
        settings resolves to itself: an apply only saves to it.

        Returns ``(iface, "")``, or ``(None, message)`` naming what to do.
        """
        if saved_ok and iface and iface in _saved_names():
            return (iface, "")
        cfg = server.get_network_config(iface or None)
        if not cfg or not cfg.get("interfaces"):
            return (None, "Network interface not available on this host.")
        if iface and iface not in cfg["interfaces"]:
            # Truncated because a POST is free to carry more than a kernel
            # interface name can hold, and the banner echoes this back.
            return (None, f"{iface[:_IFNAME_MAX]} is not present. Check the adapter, then Scan.")
        resolved = cfg.get("active_interface") or None
        if resolved is None:
            return (None, "Network interface not available on this host.")
        return (resolved, "")

    def _saved_names() -> set[str]:
        return {str(row.get("name", "")) for row in server.get_network_saved()} - {""}

    def _network_vlan_response(
        *,
        iface: str | None = None,
        banner: dict[str, str] | None = None,
        vlan_form: dict[str, str] | None = None,
    ) -> Any:
        """Re-render the card after a VLAN create / delete.

        Read-only: a VLAN write is not an edit of some other interface, and
        ``iface`` expands the new row rather than making it writable. A refused
        create passes ``vlan_form`` so the operator's entry survives the swap.
        """
        return template(
            "partials/network",
            net=_build_network_form_context(iface=iface, banner=banner, vlan_form=vlan_form),
        )

    def _parse_network_form() -> tuple[str, str, dict[str, Any]]:
        """Pull (iface, method_value, fields) off the posted form. ``fields``
        carries the raw operator input – re-rendered verbatim on error."""
        forms = request.forms
        iface = (forms.get("iface") or "").strip()
        method = _network_method_value((forms.get("method") or "").strip())
        address = (forms.get("address") or "").strip()
        subnet_mask = (forms.get("subnet_mask") or "").strip()
        router = (forms.get("router") or "").strip()
        dns: list[str] = []
        for key in ("dns1", "dns2", "dns3"):
            value = (forms.get(key) or "").strip()
            if value:
                dns.append(value)
        return (
            iface,
            method,
            {
                "address": address,
                "subnet_mask": subnet_mask,
                "router": router,
                "dns": dns,
            },
        )

    @app.get("/section/network/status")
    def get_network_status() -> Any:
        """The card with every row read-only. The default; also where Cancel
        and a successful apply / renew return to.

        No interface in the path: which rows are expanded is the browser's to
        remember, so naming one here would reopen a row the operator closed on
        every poll tick.
        """
        return template(
            "partials/network",
            net=_build_network_form_context(editable=False),
        )

    @app.get("/section/network/edit/<iface>")
    def get_network_edit_iface(iface: str) -> Any:
        """Open one interface's editor, leaving every other row read-only.

        The interface is named in the path rather than carried in a picker, so
        which adapter is being edited is never ambiguous, and only one is ever
        writable at a time. ``_build_network_form_context`` sanitises it
        against the interfaces the backend reports, falling back to the active interface
        if it's unknown.
        """
        return template(
            "partials/network",
            net=_build_network_form_context(iface=iface, editable=True),
        )

    def _label_targets() -> set[str]:
        """Interfaces a label may be saved on: the ones the card lists."""
        rows = server.get_network_interfaces() or []
        snapshot = server.get_network_config(None) or {}
        names = {str(row.get("name", "")) for row in rows} | {str(n) for n in snapshot.get("interfaces", [])}
        return {name for name in names if name} | _saved_names()

    def _card_in_progress() -> dict[str, Any]:
        """The unsaved edit row and Add VLAN form a label request carried, for its re-render."""
        forms = request.forms
        kept: dict[str, Any] = {}
        editing = (forms.get("editing_iface") or "").strip()
        if editing and _resolve_network_iface(editing, saved_ok=True)[0] == editing:
            _label_iface, method, fields = _parse_network_form()
            kept.update(
                iface=editing, editable=True, overrides={"active_interface": editing, "method": method, **fields}
            )
        if "vlan_parent" in forms or "vlan_id" in forms:
            kept["vlan_form"] = {
                "parent": (forms.get("vlan_parent") or "").strip(),
                "vlan_id": (forms.get("vlan_id") or "").strip(),
            }
        return kept

    def _label_card(labels: Mapping[str, str] | None, result: dict[str, str]) -> Any:
        net = _build_network_form_context(labels=labels, label_result=result, **_card_in_progress())
        return template("partials/network", net=net)

    @app.post("/section/network/label")
    def network_label() -> Any:
        """Label one interface, or clear its label. OpenFollow's own setting: nothing on the network changes."""
        from openfollow.net_adapters import label_conflict, normalize_labels
        from openfollow.web.validation import validate

        iface = (request.forms.get("iface") or "").strip()
        entered = request.forms.get("label") or ""
        if iface not in _label_targets():
            abort(400, "Unknown interface")
        error = validate("network", "label", entered)
        with _config_write_lock:
            cfg = _load_config_for_edit()
            error = error or label_conflict(cfg.interface_labels, iface, entered)
            if error:
                return _label_card(None, {"iface": iface, "error": error, "entered": entered})
            cfg.interface_labels = normalize_labels({**cfg.interface_labels, iface: entered})
            save_config(cfg, server.config_path)
        return _label_card(cfg.interface_labels, {"iface": iface, "saved": "1"})

    @app.post("/section/network/label/forget")
    def network_label_forget() -> Any:
        """Drop the label of an adapter that is not plugged in, which frees the label."""
        iface = (request.forms.get("iface") or "").strip()
        with _config_write_lock:
            cfg = _load_config_for_edit()
            if iface not in cfg.interface_labels:
                abort(404, "No label on that interface")
            cfg.interface_labels = {name: label for name, label in cfg.interface_labels.items() if name != iface}
            save_config(cfg, server.config_path)
        return _label_card(cfg.interface_labels, {})

    @app.post("/section/network/forget")
    def network_forget() -> Any:
        """Delete the saved settings of an adapter that is not plugged in, with the VLANs on it, and their labels."""
        iface = (request.forms.get("iface") or "").strip()
        # Read first: a settings file that does not read refuses the Forget before any profile is deleted.
        _load_config_for_edit()
        before = {str(row.get("name", "")): row for row in server.get_network_saved()}
        if iface not in before:
            # A stale row: plugged in again, or forgotten from another browser. Truncated as it is echoed.
            result = ApplyResult(ok=False, message=f"{iface[:_IFNAME_MAX]} has no saved settings.")
        else:
            result = server.forget_network_interface(iface)
        labels: dict[str, str] | None = None
        if result.ok:
            # What is still saved stays labelled: a VLAN profile the delete could not reach keeps its row.
            left = _saved_names()
            gone = {name for name, row in before.items() if iface in (name, row.get("vlan_parent"))} - left
            with _config_write_lock:
                cfg = _load_config_for_edit()
                if gone & set(cfg.interface_labels):
                    cfg.interface_labels = {n: label for n, label in cfg.interface_labels.items() if n not in gone}
                    save_config(cfg, server.config_path)
                labels = cfg.interface_labels
        banner = {"kind": "ok" if result.ok else "error", "text": result.message}
        net = _build_network_form_context(labels=labels, banner=banner, **_card_in_progress())
        return template("partials/network", net=net)

    @app.post("/section/network/apply")
    def network_apply() -> Any:
        iface, method_value, fields = _parse_network_form()
        resolved, resolve_error = _resolve_network_iface(iface, saved_ok=True)
        if resolved is None:
            return template(
                "partials/network",
                net=_build_network_form_context(
                    editable=True,
                    banner={"kind": "error", "text": resolve_error},
                ),
            )
        iface = resolved
        method = Ipv4Method(method_value)
        if method == Ipv4Method.DHCP_WITH_MANUAL_ADDRESS and iface in _saved_names():
            # The subnet and router come from the lease, and an adapter that is not plugged in has none.
            return template(
                "partials/network",
                net=_build_network_form_context(
                    iface=iface,
                    overrides={"active_interface": iface, "method": method_value, **fields},
                    editable=True,
                    banner={"kind": "error", "text": _DHCP_MANUAL_ABSENT},
                ),
            )
        address = fields["address"] or None
        # Router + prefix are operator-controlled (and validated) ONLY for a
        # static config. For dhcp_manual they come from the DHCP lease, and
        # validate_apply intentionally doesn't check them for that method – so
        # accepting them off the static path would let a forged POST inject an
        # out-of-subnet gateway / wrong prefix that nm_adapter honours over the
        # lease. Drop them unless the method is static. (The subnet field is a
        # dotted mask in the UI; parse_prefix takes a mask or bare CIDR → 0..32.)
        if method == Ipv4Method.STATIC:
            router = fields["router"] or None
            prefix = parse_prefix(fields["subnet_mask"])
        else:
            router = None
            prefix = None
        overrides = {
            "active_interface": iface,
            "method": method_value,
            "address": fields["address"],
            "subnet_mask": fields["subnet_mask"],
            "router": fields["router"],
            "dns": fields["dns"],
        }
        # A static config needs a valid mask; surface it in mask wording rather
        # than letting validate_apply report a missing/out-of-range "prefix".
        if method == Ipv4Method.STATIC and prefix is None:
            _mask_err = "Subnet must be a valid IPv4 netmask (255.255.255.0) or prefix length (e.g. /24)."
            return template(
                "partials/network",
                net=_build_network_form_context(
                    iface=iface,
                    overrides=overrides,
                    editable=True,
                    banner={"kind": "error", "text": _mask_err},
                ),
            )
        errors = validate_apply(method, address, prefix, router, fields["dns"])
        if errors:
            return template(
                "partials/network",
                net=_build_network_form_context(
                    iface=iface,
                    overrides=overrides,
                    editable=True,
                    banner={"kind": "error", "text": errors[0]},
                ),
            )
        config = Ipv4Config(
            method=method,
            address=address,
            prefix=prefix,
            router=router,
            dns=tuple(fields["dns"]),
        )
        # Read before the write: the lookup resolves this connection's local
        # address through the host's *live* address list, and applying a new
        # address to the session's own interface is exactly what removes the
        # old one. Asked afterwards it answers "unknown" precisely in the
        # single-NIC case the redirect below exists for.
        session_iface = request_local_iface(request.environ)
        result = server.apply_network(iface, config)
        if not result.ok:
            return template(
                "partials/network",
                net=_build_network_form_context(
                    iface=iface,
                    overrides=overrides,
                    editable=True,
                    banner={"kind": "error", "text": f"Apply failed: {result.message}"},
                ),
            )
        # An operator-set address (static / manual) is reachable at the new
        # IP, so reload the UI there – but only on a clean apply. On partial
        # failures, fall through to the banner view so the warnings aren't
        # lost behind the redirect's empty body. DHCP has no known address
        # and likewise falls through to the read-only view.
        #
        # Only for the interface answering this session: that is the one whose
        # old address just went away. Sending the browser to a secondary
        # adapter's new address strands the operator on a network they may not
        # be on at all – and Linux answers for it on whatever interface they
        # are on, so the move succeeds and hides the mistake.
        if (
            method in (Ipv4Method.STATIC, Ipv4Method.DHCP_WITH_MANUAL_ADDRESS)
            and address
            and iface == session_iface
            and not result.partial_failures
            # Nothing is serving that address yet, so a redirect lands on a
            # dead page and the explanation is lost with the response body.
            and not result.pending
        ):
            response.set_header("HX-Redirect", _station_url(address))
            return ""
        if result.pending:
            # Deliberately not "applied", and no reconnect advice: the
            # interface never came up, so telling the operator to browse to the
            # new address would send them nowhere.
            pending_text = result.message
            if result.partial_failures:
                # This is the one path that keeps the operator on the page in
                # order to explain itself, so dropping the caveats here loses
                # them entirely - there is no redirect to read them after.
                pending_text += " Warnings: " + "; ".join(result.partial_failures)
            return template(
                "partials/network",
                net=_build_network_form_context(
                    iface=iface,
                    editable=False,
                    banner={"kind": "info", "text": pending_text},
                ),
            )
        text = describe_applied(iface, config)
        if result.partial_failures:
            text += " Warnings: " + "; ".join(result.partial_failures)
            # A static / manual apply changed the address but we're keeping the
            # operator on this (now possibly stale-IP) page to show the warning;
            # point them at the new address to reconnect.
            if method in (Ipv4Method.STATIC, Ipv4Method.DHCP_WITH_MANUAL_ADDRESS) and address:
                text += f" Reconnect at {address} if this page stops responding."
        return template(
            "partials/network",
            net=_build_network_form_context(
                iface=iface,
                editable=False,
                banner={"kind": "ok", "text": text},
            ),
        )

    @app.post("/section/network/vlan/create")
    def network_vlan_create() -> Any:
        parent = (request.forms.get("vlan_parent") or "").strip()
        raw_id = (request.forms.get("vlan_id") or "").strip()
        entered = {"parent": parent, "vlan_id": raw_id}
        vlans = server.get_network_vlans()
        if not vlans.get("supported"):
            return _network_vlan_response(
                banner={"kind": "error", "text": VLAN_UNSUPPORTED_MESSAGE},
            )
        vlan_id = parse_vlan_id(raw_id)
        if vlan_id is None:
            return _network_vlan_response(
                banner={"kind": "error", "text": VLAN_ID_RANGE_MESSAGE},
                vlan_form=entered,
            )
        rows = server.get_network_interfaces()
        names = [str(row.get("name", "")) for row in rows]
        vlan_names = [str(v.get("name", "")) for v in vlans.get("vlans", [])] + sorted(_vlan_devices(rows))
        errors = validate_vlan_create(parent, vlan_id, interfaces=names, vlan_names=vlan_names)
        if errors:
            return _network_vlan_response(banner={"kind": "error", "text": errors[0]}, vlan_form=entered)
        result = server.create_network_vlan(parent, vlan_id)
        if not result.ok:
            return _network_vlan_response(banner={"kind": "error", "text": result.message}, vlan_form=entered)
        return _network_vlan_response(
            iface=vlan_interface_name(parent, vlan_id),
            banner={"kind": "ok", "text": result.message},
        )

    @app.post("/section/network/vlan/delete")
    def network_vlan_delete() -> Any:
        name = (request.forms.get("iface") or "").strip()
        vlans = server.get_network_vlans()
        if not vlans.get("supported"):
            return _network_vlan_response(
                banner={"kind": "error", "text": VLAN_UNSUPPORTED_MESSAGE},
            )
        if name not in [str(v.get("name", "")) for v in vlans.get("vlans", [])]:
            return _network_vlan_response(
                banner={"kind": "error", "text": f"{name or 'That interface'} is not a VLAN and cannot be removed."},
            )
        # Deleting the interface the browser arrived on cuts the operator's own
        # session mid-request, and the page they would need to undo it is the
        # one that just became unreachable.
        if name and name == request_local_iface(request.environ):
            return _network_vlan_response(
                iface=name,
                banner={
                    "kind": "error",
                    "text": f"This session is connected over {name}. Reconnect on another interface to remove it.",
                },
            )
        result = server.delete_network_vlan(name)
        banner_kind = "ok" if result.ok else "error"
        return _network_vlan_response(banner={"kind": banner_kind, "text": result.message})

    @app.post("/section/network/renew")
    def network_renew() -> Any:
        iface, resolve_error = _resolve_network_iface((request.forms.get("iface") or "").strip())
        if iface is None:
            return template(
                "partials/network",
                net=_build_network_form_context(
                    editable=False,
                    banner={"kind": "error", "text": resolve_error},
                ),
            )
        result = server.renew_network(iface)
        if result.ok:
            text = describe_renewed(iface)
            if result.partial_failures:
                text += " Warnings: " + "; ".join(result.partial_failures)
            banner = {"kind": "ok", "text": text}
        else:
            banner = {"kind": "error", "text": f"Renew failed: {result.message}"}
        return template(
            "partials/network",
            net=_build_network_form_context(
                iface=iface,
                editable=False,
                banner=banner,
            ),
        )

    def _simple_changes(cfg: AppConfig) -> dict[str, Any]:
        from openfollow.net_utils import auto_station_iface

        station = cfg.psn_source_iface or auto_station_iface()
        changes = simple_mode_changes(cfg, server.get_network_vlans(), station, request_local_iface(request.environ))
        changes["station"] = station
        return changes

    def _simple_switch_restarts(cfg: AppConfig) -> bool:
        """Whether switching ``cfg`` to Simple restarts OpenFollow: a web UI pin holds the listener.

        It holds it when the server started on it, saved or not, unless ``web_bind``
        outranks it or it was down and the server already serves everywhere.
        Without a runtime to say, it is the saved pin.
        """
        if cfg.web_bind:
            return False
        advisory = server.get_web_bind_advisory()
        if "iface_at_start" in advisory:
            return bool(advisory["iface_at_start"]) and advisory.get("status") == "iface"
        return bool(cfg.web_bind_iface)

    @app.get("/section/network/mode/preview")
    def network_mode_preview() -> Any:
        """What switching to Simple would clear and remove, read when the switch is clicked."""
        from openfollow.net_adapters import display_name

        cfg = _request_scoped_config()
        changes = _simple_changes(cfg)
        labels = cfg.interface_labels
        station = display_name(changes["station"], labels) if changes["station"] else ""
        response.content_type = "application/json"
        return json.dumps(
            {
                "station": f"Automatic ({station})" if station and not cfg.psn_source_iface else station or "Automatic",
                "pins": [f"{label}: {display_name(iface, labels)}" for _key, label, iface in changes["pins"]],
                "vlans": [display_name(name, labels) for name in changes["vlans"]],
                # The interface names the switch posts back, matching ``vlans``.
                "remove": list(changes["vlans"]),
                "kept": [f"{display_name(name, labels)} – {reason}" for name, reason in changes["kept"]],
                "restart": _simple_switch_restarts(cfg),
            }
        )

    @app.post("/section/network/mode")
    def network_mode_switch() -> Any:
        """Switch the network mode. Simple clears every pin and removes the VLANs the card lists.

        A VLAN that fails to go does not stop the switch: the Simple card names
        what is left. A web UI pin in force restarts OpenFollow.
        """
        mode = _as_network_mode(request.forms.get("network_mode"), "")
        if mode not in NETWORK_MODES:
            abort(400, "Network mode must be Simple or Advanced.")
        simple = mode == NETWORK_MODE_SIMPLE
        # Read before the config lock (a backend read can be slow), and only
        # the VLANs the confirm dialog listed: one added since was never shown.
        confirmed = set(request.forms.getall("vlans"))
        vlans = (
            [name for name in _simple_changes(_request_scoped_config())["vlans"] if name in confirmed] if simple else []
        )
        with _config_write_lock:
            cfg = _load_config_for_edit()
            was = cfg.network_mode
            # Only on a switch: re-posting Simple is not the way to a pending restart.
            restart = simple and was != NETWORK_MODE_SIMPLE and _simple_switch_restarts(cfg)
            cleared = plane_pins(cfg) if simple else []
            cfg.network_mode = mode
            enforce_network_mode(cfg)
            save_config(cfg, server.config_path)
            request.environ[_ENV_CONFIG_KEY] = cfg
        # Outside the config lock: each removal is a privileged backend call the frame loop must not wait on.
        removed: list[str] = []
        for name in vlans:
            result = server.delete_network_vlan(name)
            if result.ok:
                removed.append(name)
            else:
                logger.warning("Switching to Simple left VLAN %s: %s", name, result.message)
        if removed:
            # A removed VLAN's label would list it in Advanced as an adapter not plugged in.
            with _config_write_lock:
                cfg = _load_config_for_edit()
                if any(name in cfg.interface_labels for name in removed):
                    cfg.interface_labels = {n: label for n, label in cfg.interface_labels.items() if n not in removed}
                    save_config(cfg, server.config_path)
                    request.environ[_ENV_CONFIG_KEY] = cfg
        logger.info(
            "Network mode %s -> %s; pins cleared: %s; VLANs removed: %s",
            was.capitalize(),
            mode.capitalize(),
            ", ".join(f"{key} ({iface})" for key, iface in cleared) or "none",
            ", ".join(removed) or "none",
        )
        if restart:
            if server.request_restart_unless_updating():
                # The process being restarted, so the browser waits for a new one.
                response.set_header("X-OpenFollow-Restarting", server.instance_id)
            else:
                response.set_header("X-OpenFollow-Restart-Refused", f"{_UPDATE_RUNNING} {_RESTART_AFTER_UPDATE}")
        # Without a restart the browser reloads: the mode decides which sections the page shows.
        return ""

    @app.post("/section/network/station")
    def network_station_iface() -> Any:
        """Simple's Interface picker: the station interface, which every plane follows."""
        from openfollow.net_utils import present_interfaces

        iface = (request.forms.get("psn_source_iface") or "").strip()
        with _config_write_lock:
            cfg = _load_config_for_edit()
            if iface and iface != cfg.psn_source_iface and iface not in present_interfaces():
                abort(400, f"{iface[:_IFNAME_MAX]} is not present. Check the adapter, then Scan.")
            apply_section_data(cfg, "interface_assignment", {"psn_source_iface": iface})
            save_config(cfg, server.config_path)
            request.environ[_ENV_CONFIG_KEY] = cfg
        return template("partials/network", net=_build_network_form_context())

    # ----------------------------------------------------------------------
    # Status & Diagnostics routes, all PIN-gated through ``_check_auth``.
    # ``/section/diagnostics`` is the live boxes and ``/section/diagnostics/alerts``
    # their announcer; the ``/api/diagnostics/...`` endpoints serve the
    # on-demand bundle / peer probe. Provider wiring lives in
    # ``_build_diagnostics_providers`` so the closure captures the
    # request-scoped config without coupling the server class to the
    # diagnostics import surface.
    # ----------------------------------------------------------------------

    @app.get("/section/diagnostics")
    def get_diagnostics() -> Any:
        """The live boxes only: the section shell and its tools render once (partials/diagnostics)."""
        return template(
            "partials/diagnostics_cards",
            stats=server.get_runtime_stats(),
            cards=_build_diagnostics_cards(server),
        )

    @app.get("/section/diagnostics/storage")
    def get_diagnostics_storage() -> Any:
        """The Storage box, apart from the 1 s boxes: a USB listing or a stale mount can take seconds."""
        stores = storage_devices.openfollow_stores(_request_scoped_config().detection.storage_path)
        report = storage_devices.read_storage(stores, server.media_scan_provider)
        body = template("partials/diagnostics_storage", report=report)
        key = report.spoken_key()
        if request.query.get("key") != key:
            body += template("partials/diagnostics_storage_alerts", alerts=report.spoken, key=key, oob=True)
        return body

    @app.get("/section/diagnostics/alerts")
    def get_diagnostics_alerts() -> Any:
        """The Status & Diagnostics announcer; 204 while its text is unchanged."""
        stats = server.get_runtime_stats()
        if request.query.get("key") == diagnostics_alerts(stats).key():
            return HTTPResponse(status=204)
        return template("partials/diagnostics_alerts", stats=stats)

    @app.get("/api/diagnostics/bundle")
    def api_diagnostics_bundle() -> Any:
        """Build the full bundle and return it as a ZIP download, ``ofdiag-<system>-<ts>.zip``."""
        fname, data = build_diagnostics_bundle(server, _request_scoped_config())
        response.content_type = "application/zip"
        response.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
        return data

    @app.get("/api/diagnostics/drives")
    def api_diagnostics_drives() -> Any:
        """The USB storage devices for the Save dialog, listed afresh; one that can't be written says why."""
        provider = server.media_list_provider
        if provider is None:
            return _save_failed(503, _DRIVE_SAVE_UNWIRED)
        return {
            "media": [{"id": m.id, "label": m.label, "writable": m.writable, "reason": m.reason} for m in provider()]
        }

    @app.get("/api/diagnostics/export")
    def api_diagnostics_export_status() -> Any:
        """Where the save to a USB storage device is, worded as the Operator Screen words it.

        ``?generation=N`` asks for the dialog's own web export, which a newer one may already have replaced.
        """
        export = server.diagnostics_export
        if export is None:
            return _save_failed(503, _DRIVE_SAVE_UNWIRED)
        mine = export.last_done(WEB)
        if mine is not None and request.query.get("generation") == str(mine.generation):
            return _export_status(mine)
        return _export_status(export.status())

    @app.post("/api/diagnostics/export")
    def api_diagnostics_export_start() -> Any:
        """Start saving the bundle to the picked device, on the export's worker; only a freshly listed id is taken."""
        export, provider = server.diagnostics_export, server.media_list_provider
        if export is None or provider is None:
            return _save_failed(503, _DRIVE_SAVE_UNWIRED)
        media_id = request.forms.getunicode("media_id") or ""
        listed = provider()
        if not media_id:
            # Nothing is picked when no row can be.
            if not listed:
                return _save_failed(400, "No USB storage device is attached.", "Plug one in, then save again.")
            if not any(m.writable for m in listed):
                return _save_failed(
                    400, "None of the attached USB storage devices can be written.", "The list says why for each one."
                )
            return _save_failed(400, "No USB storage device is picked.", "Pick one, then save again.")
        media = next((m for m in listed if m.id == media_id), None)
        if media is None:
            return _save_failed(
                400, "That USB storage device is no longer attached.", "Pick a USB storage device, then save again."
            )
        if not media.writable:
            return _save_failed(
                400, f"{media.name} can't be written: {media.reason}.", "Pick another USB storage device."
            )
        if not export.start(media.id, media.name, WEB):
            return _save_failed(
                409, "Another diagnostics export is still running.", "Wait for it to finish, then save again."
            )
        response.status = 202
        return _export_status(export.status())

    @app.get("/section/<name>")
    def get_section(name: str) -> Any:
        """Get a single section partial."""
        if name not in VALID_SECTIONS:
            abort(404, "Unknown section")
        config = _request_scoped_config()
        extra: dict[str, Any] = {}
        if name == "general":
            # Same context as the form-POST render path.
            return _render_general(config)
        elif name == "psn":
            extra["local_ips"] = _get_local_ips()
            extra["psn_source_advisory"] = server.get_psn_source_advisory()
        elif name == "video_source":
            extra.update(_build_input_template_data(config, server.get_runtime_stats().get("video")))
            extra["latency"] = _latency_view(config)
        elif name == "mouse3d":
            extra["mouse3d_status"] = _mouse3d_status_view(server)
        elif name in ("controller", "gamepad"):
            extra["button_names"] = sorted(VALID_BUTTON_NAMES)
            extra["detection_started"] = server.is_button_detection_active()
        elif name == "keyboard":
            extra["keyboard_layout"] = build_keyboard_layout_view(config)
        elif name == "camera":
            extra["video_size"] = _camera_video_size(server)
        # ``detection`` is intentionally NOT handled here – it has a
        # dedicated ``@app.get("/section/detection")`` route that
        # builds the extras-status / install-job state needed by the
        # template. Bottle dispatches the explicit route before this
        # wildcard, so a ``name == "detection"`` request never reaches
        # this code path.
        template_name = "partials/gamepad" if name == "controller" else f"partials/{name}"
        return template(template_name, config=config, **extra)

    def _web_bind_restart_pending(cfg: AppConfig, resolved: tuple[str, str]) -> bool:
        """True when the saved web-UI pin isn't the one the server started on.

        Compares the *configured* pin against what was in force at bind time,
        not the two resolved addresses. A pin naming an interface that is
        currently down resolves to the same wildcard the server is already
        serving on, so an address comparison would report nothing pending and
        the operator would never be told the pin has not taken effect.

        Self-clearing either way: after the restart the recorded pin equals
        the saved one and the button goes away on its own.
        """
        advisory = server.get_web_bind_advisory()
        if "iface_at_start" in advisory:
            at_start = (advisory.get("bind_at_start", ""), advisory.get("iface_at_start", ""))
            return (cfg.web_bind, cfg.web_bind_iface) != at_start
        # No runtime behind the server (boot, unit contexts): fall back to
        # comparing where it would bind against where it did.
        return resolved[0] != server.bind_host

    def _render_interface_assignment(cfg: AppConfig, *, saved: bool = False) -> Any:
        resolved = resolve_web_bind_for(cfg)
        return template(
            "partials/interface_assignment",
            config=cfg,
            saved=saved,
            assignment_rows=build_interface_assignment_rows(cfg, resolved),
            options_fingerprint=_iface_options_fingerprint(cfg.interface_labels),
            web_bind_notice=build_web_bind_notice(cfg, resolved, server.display_port),
            web_bind_advisory=server.get_web_bind_advisory(),
            web_bind_restart=_web_bind_restart_pending(cfg, resolved),
        )

    @app.get("/section/interface_assignment")
    def get_interface_assignment() -> Any:
        """Render the panel. Also the ``Scan`` path: addresses are re-resolved
        here and each picker re-reads the live interface list on load, so a
        plain re-fetch refreshes both. Re-rendering (rather than refreshing the
        pickers in place) is what keeps Scan from reverting an unsaved
        selection to the value on disk."""
        return _render_interface_assignment(_request_scoped_config())

    @app.get("/section/interface_assignment/status")
    def interface_assignment_status() -> Any:
        """The panel's poll: every row's Address cell, swapped in out of band.

        The pickers are left alone, so an unsaved choice survives. When their
        option list would now read differently than at ``?seen=``, the response
        triggers ``iface-options-changed`` and each picker reloads its options."""
        cfg = _request_scoped_config()
        fingerprint = _iface_options_fingerprint(cfg.interface_labels)
        if "seen" in request.query and request.query.seen != fingerprint:
            response.set_header("HX-Trigger", "iface-options-changed")
        return template(
            "partials/interface_assignment_status",
            assignment_rows=build_interface_assignment_rows(cfg, resolve_web_bind_for(cfg)),
            options_fingerprint=fingerprint,
        )

    @app.post("/section/interface_assignment")
    def update_interface_assignment() -> Any:
        """Save every pin, then let the config file-watcher live-apply them.

        Each protocol row's field lives on the sub-config that owns it, so the
        existing per-section hot-reload orchestrators pick those changes up.
        The web UI row is the exception: its listening socket can't be moved
        under the request that is being served on it, so once saved that pin
        offers Restart OpenFollow.
        """
        cfg = _save_section_from_form("interface_assignment")
        _prefetch_video_source(cfg)
        return _render_interface_assignment(cfg, saved=True)

    @app.post("/section/video_source")
    def update_video_source() -> Any:
        """Update video source settings."""
        from openfollow.video.inputs import get_input_class

        form_data = _changed_fields(request.forms)
        with _config_write_lock:
            cfg = _load_config_for_edit()
            held = {name: getattr(cfg, name) for name in ORIENTATION_FIELDS}
            shown_type = request.forms.get("video_source_type", cfg.video_source_type)
            shown = get_input_class(shown_type)
            if shown is not None and "video_source_type" not in form_data and shown_type != cfg.video_source_type:
                # The station moved to another type meanwhile: what was edited belongs to the one the page showed.
                shown.apply_config_fields(cfg, form_data)
            apply_section_data(cfg, "video_source", form_data)
            save_config(cfg, server.config_path)

        field = _orientation_field(cfg)
        if field in held and held[field] != getattr(cfg, field):
            # The save turned the stored masks: the mask editor on this page holds the old ones.
            response.set_header("HX-Trigger", json.dumps({"picture-orientation-changed": getattr(cfg, field)}))
        _prefetch_video_source(cfg)
        return _render_video_source(cfg, saved=True)

    @app.post("/section/general")
    def update_general() -> Any:
        """Update general settings."""
        form_data = _changed_fields(request.forms, OFFERED_FEATURES if "features_submitted" in request.forms else ())
        # A value the form would refuse fails the whole save rather than quietly keeping
        # the stored one: the operator sees why, and the field keeps what they typed.
        fqdn_refusal = fqdn_problem(_as_str(form_data["station_fqdn"], "")) if "station_fqdn" in form_data else None
        if fqdn_refusal is not None:
            return _save_failed(422, f"Custom domain name: {fqdn_refusal}")
        typed_pin = _as_str(form_data.get("web_pin"), "")
        with _config_write_lock:
            cfg = _load_config_for_edit()
            # The stored one passes whatever it is: a PIN written into config.toml by hand works too.
            # Blanks are refused, as the masked field shows them like a PIN.
            pin = typed_pin.strip()
            if typed_pin not in ("", cfg.web_pin) and not (pin and _is_valid_web_pin(pin)):
                return _save_failed(422, "Web access PIN: use 1 to 32 digits, or leave it empty for no PIN.")
            launcher_was = feature_gated(cfg.touch_remote, cfg, "touch_remote").enabled
            pin_was = cfg.web_pin
            apply_section_data(cfg, "general", form_data)
            # The Features boxes save with this form; unticked boxes send nothing, so the
            # marker says the list was on the page.
            if "features_submitted" in form_data:
                apply_section_data(cfg, "features", form_data)
            units_were = cfg.ui.unit_system
            if "unit_system" in form_data:
                cfg.ui.unit_system = _as_str(form_data["unit_system"], units_were)
                cfg.ui.__post_init__()
            save_config(cfg, server.config_path)
            _stay_logged_in(cfg.web_pin, pin_was)

        launcher_is = feature_gated(cfg.touch_remote, cfg, "touch_remote").enabled
        if launcher_is != launcher_was or cfg.ui.unit_system != units_were:
            # The launcher and the units are part of every page: reload so they change everywhere.
            response.set_header("HX-Refresh", "true")
        return _render_general(cfg, saved=True)

    def _persist_ui_change(mutate: Callable[[AppConfig], None]) -> AppConfig:
        """Load, mutate, coerce, and save the config under the write lock,
        returning the saved config. Loads fresh inside the lock; ``mutate``
        sets the [ui] fields the route owns; ``UiConfig.__post_init__``
        coerces raw form values."""
        with _config_write_lock:
            cfg = _config_for_save(server)
            mutate(cfg)
            cfg.ui.__post_init__()  # coerce raw [ui] form values
            save_config(cfg, server.config_path)
        return cfg

    @app.post("/settings/unit-system")
    def update_unit_system() -> Any:
        """Flip the installation-wide display unit system, for the Setup Wizard.

        Persists ``[ui] unit_system``. The model stays metric. An unrecognised value is coerced to
        ``"metric"`` by ``UiConfig.__post_init__``."""
        choice = _as_str(request.forms.get("unit_system", ""), "").strip().lower()
        cfg = _persist_ui_change(lambda c: setattr(c.ui, "unit_system", choice))
        return _render_general(cfg, saved=True)

    def _render_startup(startup: dict[str, Any]) -> Any:
        return template("partials/startup", startup=startup)

    def _render_camera_setup(setup: dict[str, Any], *, mode: str = "view", banner: dict[str, str] | None = None) -> Any:
        camera_name = str(_last_whole_config(server).picam_camera_name)
        return template("partials/camera_setup", setup=setup, mode=mode, banner=banner, camera_name=camera_name)

    @app.get("/section/video_source/camera-setup")
    def get_camera_setup() -> Any:
        """Which Pi camera the station uses, loaded lazily into the Pi Camera settings."""
        mode = "edit" if request.query.get("edit") == "1" else "view"
        return _render_camera_setup(server.get_camera_setup(), mode=mode)

    @app.post("/section/video_source/camera-setup")
    def post_camera_setup() -> Any:
        """Name the camera in config.txt, starting it now where the kernel allows."""
        sensor = str(request.forms.get("camera_sensor") or "")
        connector = str(request.forms.get("camera_connector") or "")
        token = AUTOMATIC if sensor == AUTOMATIC else f"{sensor},{connector}"
        result = server.apply_camera_setup(token)
        if not result.get("ok"):
            return _render_camera_setup(
                result, mode="edit", banner={"kind": "error", "text": str(result.get("error", ""))}
            )
        # A live change is checked again once the camera has had time to start.
        return _render_camera_setup(result, mode="view" if result.get("pending") else "checking")

    @app.post("/section/video_source/camera-setup/restart")
    def post_camera_setup_restart() -> Any:
        """Reboot so a camera change that waits for a restart takes effect."""
        result = server.restart_for_camera()
        if not result.get("ok"):
            return _render_camera_setup(
                server.get_camera_setup(), banner={"kind": "error", "text": str(result.get("error", ""))}
            )
        return _render_camera_setup({}, mode="restarting", banner={"kind": "ok", "text": "Restarting the station."})

    def _surface_lock_or_503() -> SurfaceLock:
        lock = server.surface_lock
        if lock is None:
            raise HTTPResponse(status=503, body="The Surface Lock is not available yet.")
        return lock

    @app.post("/section/surface-lock")
    def post_surface_lock() -> Any:
        """Lock or unlock from the switch or the banner: the banner out of band, and the switch fetches itself."""
        locked = _as_bool(request.forms.get("surface_locked"), False)
        _surface_lock_or_503().request(locked, SOURCE_WEB)
        response.set_header("HX-Trigger", "surface-lock-changed")
        return template("partials/surface_lock_banner", surface_locked=locked, oob=True)

    @app.get("/section/surface-lock/banner")
    def get_surface_lock_banner() -> Any:
        return template("partials/surface_lock_banner", surface_locked=_surface_locked(server))

    @app.get("/section/surface-lock/switch")
    def get_surface_lock_switch() -> Any:
        return template("partials/surface_lock_switch", surface_locked=_surface_locked(server))

    @app.get("/api/surface-lock")
    def get_api_surface_lock() -> Any:
        response.content_type = "application/json"
        return json.dumps({"locked": _surface_lock_or_503().wanted})

    @app.post("/api/surface-lock")
    def post_api_surface_lock() -> Any:
        """``{"locked": true}`` locks, ``{"locked": false}`` unlocks; anything else is refused."""
        response.content_type = "application/json"
        lock = _surface_lock_or_503()
        data = _load_json_body()
        if not isinstance(data, dict) or not isinstance(data.get("locked"), bool):
            return _json_error(400, 'Send {"locked": true} or {"locked": false}.')
        lock.request(data["locked"], SOURCE_API)
        return json.dumps({"locked": data["locked"]})

    @app.get("/section/general/startup")
    def get_startup_section() -> Any:
        """The start-at-boot switch, lazily loaded so the ``systemctl`` read
        stays off the General render path."""
        return _render_startup(server.get_autostart(_autostart_unit_name()))

    @app.post("/section/general/startup")
    def post_startup_section() -> Any:
        """Switch start-at-boot on or off, re-rendering from what systemd
        reports afterwards - including when the change was refused, so the
        switch never shows a state the host doesn't hold."""
        enabled = _as_bool(request.forms.get("autostart"), False)
        result = server.apply_autostart(_autostart_unit_name(), enabled)
        startup: dict[str, Any] = {
            "available": bool(result.get("available", False)),
            "enabled": bool(result.get("enabled", False)),
            "reason": str(result.get("reason", "")),
        }
        if result.get("ok"):
            startup["banner"] = {
                "kind": "ok",
                "text": (
                    "OpenFollow will start automatically at boot."
                    if startup["enabled"]
                    else "OpenFollow will not start at boot."
                ),
            }
        else:
            startup["banner"] = {
                "kind": "error",
                "text": str(result.get("error", "")) or "The setting could not be changed.",
            }
        return _render_startup(startup)

    @app.post("/section/general/deb-update")
    def deb_update_general() -> Any:
        """Check GitHub Releases for a newer .deb and install it.

        Returns JSON so the General-tab script knows whether the install was
        actually queued – a rejected request (another update in flight) must
        not leave the operator polling a locked progress modal.
        """
        cfg = _last_whole_config(server)
        response.content_type = "application/json"
        service_name = _service_unit_name(cfg)
        if not server.request_deb_update(service_name=service_name):
            return json.dumps({"ok": False, "error": _update_refused(server)})
        return json.dumps({"ok": True})

    @app.get("/section/general/deb-update/check")
    def deb_update_check() -> Any:
        """Check GitHub for a newer release (synchronous, read-only).

        Returns JSON the General-tab modal uses to decide whether to
        offer the install. Does NOT download or install – that's the
        POST route above, triggered only after the operator confirms.
        """
        from openfollow.runtime.deb_update import check_for_update

        cfg = _last_whole_config(server)
        repo, include_prereleases = server.update_source(cfg.update_github_repo, cfg.update_include_prereleases)
        response.content_type = "application/json"
        try:
            info = check_for_update(repo, openfollow.__version__, include_prereleases=include_prereleases)
            return json.dumps({"ok": True, **info})
        except Exception as exc:  # surface any network/API error as feedback
            return json.dumps({"ok": False, "error": str(exc)})

    @app.post("/section/general/deb-upload")
    def deb_upload_general() -> Any:
        """Install an operator-uploaded update bundle (no internet).

        Streams the ``.ofupdate`` bundle to ``/tmp/openfollow-update-*`` so the
        existing privilege-broker sudoers rule applies, verifies its signature +
        checksum and that the inner package is an ``openfollow`` build for this
        architecture, then queues the detached installer. No GitHub version gate
        – the operator chose the file, so downgrades are allowed. The worker
        re-verifies before installing.
        """
        from openfollow.privilege.capabilities import DEB_UPDATE_TMP_PREFIX
        from openfollow.runtime.deb_update import (
            _deb_arch,
            _is_newer,
            validate_uploaded_deb,
            verify_and_extract_bundle,
        )

        response.content_type = "application/json"

        # The file is the raw request body (not multipart, to dodge Bottle's
        # multipart size limit); the filename rides along as a query param.
        filename = (request.query.get("filename") or "").strip()
        if not filename:
            return json.dumps({"ok": False, "error": "No file selected."})
        if not filename.lower().endswith(".ofupdate"):
            return json.dumps({"ok": False, "error": "Unsupported file type. Upload an .ofupdate release bundle."})

        total = request.content_length or 0
        if total <= 0:
            return json.dumps({"ok": False, "error": "Empty upload."})
        if total > _MAX_UPLOAD_BYTES:
            return json.dumps({"ok": False, "error": f"File too large (max {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB)."})

        cfg = _last_whole_config(server)
        service_name = _service_unit_name(cfg)

        staged_path = f"/tmp/{DEB_UPDATE_TMP_PREFIX}{secrets.token_hex(8)}.ofupdate"  # nosec B108
        try:
            _stream_to_file(request.environ["wsgi.input"], staged_path, total)
            deb_path = verify_and_extract_bundle(staged_path, staged_path + ".d")
            fields = validate_uploaded_deb(deb_path, _deb_arch())
            if not server.request_local_update(service_name, deb_path=staged_path):
                _discard_staged(staged_path)
                return json.dumps({"ok": False, "error": _update_refused(server)})
            version = fields.get("Version", "?")
            # The control Version is the Debian form (e.g. ``0.2.5~rc8``); drop
            # the pre-release tilde so packaging.Version can parse it for the
            # upgrade/downgrade comparison.
            return json.dumps(
                {
                    "ok": True,
                    "version": version,
                    "current": openfollow.__version__,
                    "downgrade": not _is_newer(version.replace("~", ""), openfollow.__version__),
                }
            )
        except HTTPResponse:  # the station's own answer, e.g. 408 for a body that stopped arriving
            _discard_staged(staged_path)
            raise
        except Exception as exc:  # validation / stream failure
            _discard_staged(staged_path)
            return json.dumps({"ok": False, "error": str(exc)})

    @app.post("/section/psn")
    def update_psn() -> Any:
        """Update PSN output settings."""
        form_data = _changed_fields(request.forms, PSN_AXES_FIELDS[1:])
        with _config_write_lock:
            cfg = _load_config_for_edit()
            apply_section_data(cfg, "psn", form_data)
            save_config(cfg, server.config_path)

        return template(
            "partials/psn",
            config=cfg,
            saved=True,
            local_ips=_get_local_ips(),
            psn_source_advisory=server.get_psn_source_advisory(),
        )

    @app.post("/section/camera")
    def update_camera() -> Any:
        """Update camera settings."""
        cfg = _save_section_from_form("camera")
        return template("partials/camera", config=cfg, saved=True, video_size=_camera_video_size(server))

    @app.post("/section/grid")
    def update_grid() -> Any:
        """Update grid settings."""
        cfg = _save_section_from_form("grid", bool_fields=("visible", "origin_visible"))
        return template("partials/grid", config=cfg, saved=True)

    @app.post("/section/movement")
    def update_movement() -> Any:
        """Update movement speed settings."""
        cfg = _save_section_from_form("movement")
        return template("partials/movement", config=cfg, saved=True)

    @app.post("/section/marker")
    def update_marker() -> Any:
        """Update marker visual settings."""
        cfg = _save_section_from_form(
            "marker",
            bool_fields=(
                "cone_filled",
                "cone_shaded",
                "ball_visible",
                "crosshair_visible",
                "z_line",
                "ground_circle",
                "ground_circle_filled",
                *_MARKER_VIEW_FIELDS,
            ),
        )
        return template("partials/marker", config=cfg, saved=True)

    @app.post("/section/gamepad")
    def update_gamepad() -> Any:
        """Update gamepad (controller) settings."""
        cfg = _save_section_from_form(
            "gamepad",
            bool_fields=("enabled", "swap_triggers"),
        )
        response.set_header("HX-Trigger", "controllerBindingsSaved")
        return template(
            "partials/gamepad",
            config=cfg,
            saved=True,
            button_names=sorted(VALID_BUTTON_NAMES),
        )

    @app.post("/section/keyboard")
    def update_keyboard() -> Any:
        """Update keyboard settings."""
        cfg = _save_section_from_form(
            "keyboard",
            bool_fields=("keyboard_enabled",),
        )
        response.set_header("HX-Trigger", "controllerBindingsSaved")
        return template("partials/keyboard", config=cfg, saved=True, keyboard_layout=build_keyboard_layout_view(cfg))

    @app.get("/section/keyboard/variants")
    def keyboard_variants() -> Any:
        """The Variant picker's options for the layout just picked; only Standard for System."""
        return template(
            "partials/keyboard_variant_options",
            variants=variant_options(station_catalog(), request.query.get("keyboard_layout", "")),
            selected="",
        )

    @app.post("/section/mouse")
    def update_mouse() -> Any:
        """Update mouse settings."""
        cfg = _save_section_from_form("mouse", bool_fields=_MOUSE_BOOL_FIELDS)
        return template("partials/mouse", config=cfg, saved=True)

    @app.post("/section/mouse3d")
    def update_mouse3d() -> Any:
        """Update 3D Mouse settings."""
        cfg = _save_section_from_form("mouse3d", bool_fields=("enabled",))
        return template("partials/mouse3d", config=cfg, saved=True, mouse3d_status=_mouse3d_status_view(server))

    @app.get("/section/mouse3d/status")
    def get_mouse3d_status() -> Any:
        """The 3D Mouse status block; 204 while what it shows is unchanged."""
        block = _mouse3d_status_view(server)
        if request.query.get("key") == status_key(block):
            return HTTPResponse(status=204)
        return template("partials/mouse3d_status", mouse3d_status=block)

    @app.get("/section/mouse3d/detect")
    def detect_mouse3d_button() -> Any:
        """Watch for a 3D Mouse button press, for the inline Detect bind widget.

        The operator clicks a field's Detect button, then presses the device
        button to bind; the handler polls briefly (working whether or not the
        feature is enabled). Returns JSON ``{"button": <int|null>}`` which the
        ``detect-input.js`` widget writes into the field.
        """
        response.content_type = "application/json"
        response.set_header("Cache-Control", "no-store")
        return json.dumps({"button": server.latest_mouse3d_button()})

    @app.post("/section/gamepad/detect-buttons")
    def start_button_detection() -> Any:
        """Trigger the in-app button detection wizard."""
        server.request_button_detection()
        cfg = _last_whole_config(server)
        return template(
            "partials/gamepad",
            config=cfg,
            saved=False,
            button_names=sorted(VALID_BUTTON_NAMES),
            detection_started=True,
        )

    @app.post("/section/gamepad/cancel-button-detection")
    def cancel_button_detection() -> Any:
        """Cancel an in-progress button detection wizard.

        Queues the cancel for the main loop, which calls
        ``exit_button_detection``. The cancel is async (drained on the next
        main-loop tick), so ``detection_started`` may still read "running"
        for one poll until the flag clears."""
        server.cancel_button_detection()
        cfg = _last_whole_config(server)
        return template(
            "partials/gamepad",
            config=cfg,
            saved=False,
            button_names=sorted(VALID_BUTTON_NAMES),
            detection_started=server.is_button_detection_active(),
        )

    @app.post("/section/osc")
    def update_osc() -> Any:
        """Update OSC settings."""
        cfg = _save_section_from_form("osc", bool_fields=("enabled",))
        return template("partials/osc", config=cfg, saved=True)

    @app.post("/section/touch_remote")
    def update_touch_remote() -> Any:
        """Save the Touch Remote section."""
        was = _request_config(server).touch_remote.enabled
        cfg = _save_section_from_form("touch_remote", bool_fields=("enabled",))
        if cfg.touch_remote.enabled != was:
            # The launcher is part of every page: reload so it appears or goes.
            response.set_header("HX-Refresh", "true")
        return template("partials/touch_remote", config=cfg, saved=True)

    @app.post("/section/operator_messages")
    def update_operator_messages() -> Any:
        """Update the OSC operator-message overlay settings."""
        cfg = _save_section_from_form("operator_messages", bool_fields=("enabled",))
        return template("partials/operator_messages", config=cfg, saved=True)

    # ------------------------------------------------------------------
    # MIDI page (Devices / Virtual Faders) inside the Input tab. Each
    # sub-section is its own form so saves are independent; the helper
    # below renders the whole page partial with both forms populated from
    # the current config + live substrate state.
    # ------------------------------------------------------------------

    def _render_midi_section(
        cfg: AppConfig,
        *,
        saved: bool = False,
        selected_fader: int = 1,
    ) -> Any:
        """Render the MIDI page partial. Hoisted so save handlers can
        return the same shape as the initial-page render – the
        Devices table needs the live ``discover()`` result to label
        which configured aliases match a connected port.

        ``selected_fader`` controls which strip is pre-selected on render.
        The per-fader save handler passes the just-saved fader so a save
        doesn't snap selection back to fader 1.
        """
        from openfollow.configuration import VALID_FADER_MIDI_TYPES

        return template(
            "partials/midi",
            config=cfg,
            saved=saved,
            selected_fader=selected_fader,
            **_midi_device_context(cfg, server.midi_discovered_devices()),
            midi_patches=_midi_patches_for_form(cfg),
            valid_fader_midi_types=VALID_FADER_MIDI_TYPES,
            marker_fader_values=server.marker_fader_values(),
            fader_values=server.midi_fader_values(),
        )

    @app.get("/section/midi")
    def get_midi_section() -> Any:
        """Render the full MIDI page partial. Used by the initial
        page load (via ``index.tpl``) and by direct HTMX refreshes."""
        cfg = _request_scoped_config()
        return _render_midi_section(cfg)

    def _midi_patch_device_fields(identifier: str) -> dict[str, str]:
        """Resolve a chosen device ``identifier`` (from the patch row's
        Device dropdown) to its port_name / product / serial / usb_socket. Empty /
        unknown identifier → an unassigned patch (no device)."""
        if identifier:
            for dev in server.midi_discovered_devices():
                if dev.get("identifier") == identifier:
                    return {
                        "port_name": _as_str(dev.get("port_name"), ""),
                        "product": _as_str(dev.get("product"), ""),
                        "serial": _as_str(dev.get("serial"), ""),
                        "usb_socket": _as_str(dev.get("usb_socket"), ""),
                    }
        return {"port_name": "", "product": "", "serial": "", "usb_socket": ""}

    @app.post("/section/midi/patches/add")
    def add_midi_patch() -> Any:
        """Append a fresh, device-less MIDI patch with the next free id.
        The operator then assigns an alias + device on its row."""
        from openfollow.configuration import MidiPatch

        with _config_write_lock:
            cfg = _config_for_save(server)
            cfg.midi.patches.append(MidiPatch(id=cfg.midi.next_patch_id()))
            save_config(cfg, server.config_path)
        return _render_midi_section(cfg, saved=True)

    @app.post("/section/midi/patches/<patch_id:int>")
    def save_midi_patch(patch_id: int) -> Any:
        """Save one patch's alias + device assignment. The substrate's
        ``apply_config`` opens / closes the listener port on the next
        hot-reload tick. No-op when the id is unknown (concurrent delete)."""
        unchanged = _unchanged_fields(request.forms)
        with _config_write_lock:
            cfg = _config_for_save(server)
            patch = cfg.midi.patch_by_id(patch_id)
            if patch is not None:
                if "alias" not in unchanged:
                    patch.alias = _as_str(request.forms.get("alias", ""), "").strip()
                chosen = _as_str(request.forms.get("device", ""), "")
                # Preserve a binding whose device is currently disconnected:
                # its dropdown option re-submits the patch's own identifier,
                # which won't be among the connected devices. Only re-resolve
                # (or clear) when the operator picked a *different* option.
                if "device" in unchanged or (chosen and chosen == patch.identifier):
                    pass
                else:
                    dev = _midi_patch_device_fields(chosen)
                    devices = server.midi_discovered_devices()
                    before = bound_identifiers(cfg.midi.patches, devices)
                    patch.port_name = dev["port_name"]
                    patch.product = dev["product"]
                    patch.serial = dev["serial"]
                    patch.usb_socket = dev["usb_socket"]
                    keep_units(cfg.midi.patches, devices, before, patch)
                cfg.midi.__post_init__()
                save_config(cfg, server.config_path)
        return _render_midi_section(cfg, saved=True)

    @app.post("/section/midi/patches/<patch_id:int>/delete")
    def delete_midi_patch(patch_id: int) -> Any:
        """Remove a patch by id. Bindings/faders that referenced it fall
        back to their "(missing)" dropdown option until re-pointed."""
        with _config_write_lock:
            cfg = _config_for_save(server)
            cfg.midi.patches = [p for p in cfg.midi.patches if p.id != patch_id]
            save_config(cfg, server.config_path)
        return _render_midi_section(cfg, saved=True)

    @app.post("/section/midi/faders")
    def save_midi_faders() -> Any:
        """Save virtual fader configurations. The form posts eight
        parallel-array rows in fader order; the loop builds a fresh
        :class:`VirtualFaderConfig` per row and replaces the list.

        All eight faders are uniform (MIDI / unmapped) – the former
        "fader 1 = gamepad" allocation rule is gone (the gamepad drives
        per-marker faders, not a fixed index). ``source_kind`` is coerced
        to a valid choice by ``VirtualFaderConfig.__post_init__``, so a
        crafted POST can't persist an out-of-band kind.
        """
        from openfollow.configuration import (
            VIRTUAL_FADER_COUNT,
            VirtualFaderConfig,
            VirtualFadersConfig,
        )

        names = request.forms.getall("fader_name")
        defaults = request.forms.getall("fader_default")
        kinds = request.forms.getall("fader_source_kind")
        patches = request.forms.getall("fader_source_patch")
        midi_types = request.forms.getall("fader_source_midi_type")
        midi_channels = request.forms.getall("fader_source_midi_channel")
        midi_numbers = request.forms.getall("fader_source_midi_number")
        # Operator-assigned strip colour (parallel array, same as the
        # per-fader route). Threaded through so a batch save doesn't reset
        # every fader's colour to the default; ``__post_init__`` coerces a
        # bad hex back to the default so a crafted POST can't persist garbage.
        colors = request.forms.getall("fader_color")
        # Show flag is a checkbox group – the form field is named
        # ``fader_show`` with the fader's index as the value, so
        # ``getall`` returns only the indices the operator ticked.
        shown_indices = {_as_int(v, 0) for v in request.forms.getall("fader_show")}
        new_faders: list[VirtualFaderConfig] = []
        for i in range(VIRTUAL_FADER_COUNT):
            # Defensive: pad missing array entries with empty
            # strings so a hand-edited POST (some rows missing) still
            # produces a well-formed list. The dataclass
            # ``__post_init__`` clamps every field.
            posted_kind = _as_str(kinds[i], "") if i < len(kinds) else ""
            new_faders.append(
                VirtualFaderConfig(
                    name=names[i] if i < len(names) else "",
                    default_value=_as_float(
                        defaults[i] if i < len(defaults) else "0",
                        0.0,
                    ),
                    show_on_display=(i + 1) in shown_indices,
                    source_kind=posted_kind,
                    source_patch=(_as_int(patches[i], 0) if i < len(patches) else 0),
                    source_midi_type=(
                        _as_str(midi_types[i], "control_change") if i < len(midi_types) else "control_change"
                    ),
                    source_midi_channel=_as_int(
                        midi_channels[i] if i < len(midi_channels) else "0",
                        0,
                    ),
                    source_midi_number=_as_int(
                        midi_numbers[i] if i < len(midi_numbers) else "0",
                        0,
                    ),
                    color=_as_str(colors[i], "#000000") if i < len(colors) else "#000000",
                )
            )
        with _config_write_lock:
            cfg = _config_for_save(server)
            cfg.virtual_faders = VirtualFadersConfig(faders=new_faders)
            save_config(cfg, server.config_path)
        return _render_midi_section(cfg, saved=True)

    @app.get("/section/midi/faders/<idx:int>/detail")
    def get_midi_fader_detail(idx: int) -> Any:
        """Render the editable detail panel for one virtual fader.

        Swapped into the detail slot when the operator clicks a strip.
        Index out of range falls back to fader 1 so a stale link can't
        404 the page."""
        from openfollow.configuration import (
            VALID_FADER_MIDI_TYPES,
            VIRTUAL_FADER_COUNT,
        )

        if not 1 <= idx <= VIRTUAL_FADER_COUNT:
            idx = 1
        cfg = _request_scoped_config()
        fader = cfg.virtual_faders.faders[idx - 1]
        return template(
            "partials/midi_fader_detail",
            config=cfg,
            fader_index=idx,
            fader=fader,
            midi_patches=_midi_patches_for_form(cfg),
            valid_fader_midi_types=VALID_FADER_MIDI_TYPES,
        )

    @app.post("/section/midi/faders/<idx:int>")
    def save_midi_fader_one(idx: int) -> Any:
        """Save a single fader. Other faders are untouched – this is
        the per-fader analogue of the legacy
        ``POST /section/midi/faders`` batch endpoint that the
        old wide-table UI used. The mixer-style UI saves one fader
        at a time so the round-trip is small even with all eight
        configured."""
        from openfollow.configuration import (
            VIRTUAL_FADER_COUNT,
            VirtualFaderConfig,
            VirtualFadersConfig,
        )

        if not 1 <= idx <= VIRTUAL_FADER_COUNT:
            return _render_midi_section(
                _request_scoped_config(),
                saved=False,
            )
        # All faders are uniform (MIDI / unmapped). ``__post_init__`` coerces the kind and a bad
        # colour, so a crafted POST can't persist garbage.
        form = request.forms
        posted: dict[str, Any] = {
            "name": _as_str(form.get("name"), ""),
            "default_value": _as_float(form.get("default_value"), 0.0),
            "show_on_display": "show_on_display" in form,
            "source_kind": _as_str(form.get("source_kind"), ""),
            "source_patch": _as_int(form.get("source_patch"), 0),
            "source_midi_type": _as_str(form.get("source_midi_type"), "control_change"),
            "source_midi_channel": _as_int(form.get("source_midi_channel"), 0),
            "source_midi_number": _as_int(form.get("source_midi_number"), 0),
            "color": _as_str(form.get("color"), "#000000"),
        }
        unchanged = _unchanged_fields(form)
        with _config_write_lock:
            cfg = _config_for_save(server)
            existing = list(cfg.virtual_faders.faders)
            stored = existing[idx - 1]
            existing[idx - 1] = VirtualFaderConfig(
                **{name: getattr(stored, name) if name in unchanged else value for name, value in posted.items()}
            )
            cfg.virtual_faders = VirtualFadersConfig(faders=existing)
            save_config(cfg, server.config_path)
        # Pass the just-saved fader so the strip stays selected after the
        # section re-renders (the partial otherwise defaults to fader 1).
        return _render_midi_section(cfg, saved=True, selected_fader=idx)

    def _fader_learn_row_id(idx: int) -> str:
        """Capture-broker row id for a fader's Learn flow. Namespaced
        ``fader:<idx>`` so it shares the single-slot broker with the OSC
        trigger Capture flow without colliding with an OSC row's UUID –
        arming one cancels the other, same single-slot contract."""
        return f"fader:{idx}"

    @app.post("/section/midi/faders/<idx:int>/learn/arm")
    def arm_midi_fader_learn(idx: int) -> Any:
        """Arm a MIDI Learn capture for fader ``idx``.

        Learn applies to 1..VIRTUAL_FADER_COUNT; an out-of-range index 404s
        rather than silently arming an unusable capture."""
        from openfollow.configuration import VIRTUAL_FADER_COUNT

        if not 1 <= idx <= VIRTUAL_FADER_COUNT:
            abort(404, "No MIDI Learn for this fader")
            return ""  # pragma: no cover - abort() raises first
        poll = server.midi_capture_arm(_fader_learn_row_id(idx))
        # Arms off the 250 ms poll loop – reuse the request's copy.
        return _render_midi_fader_capture_status(
            _request_scoped_config(),
            idx,
            poll,
        )

    @app.get("/section/midi/faders/<idx:int>/learn/poll")
    def poll_midi_fader_learn(idx: int) -> Any:
        """Poll the Fader Learn capture state for fader ``idx``. The
        arm response kicked off the 250 ms poll loop; on ``captured``
        the partial emits OOB fragments that fill the fader's source
        fields and the loop stops (terminal state omits the driver)."""
        from openfollow.configuration import VIRTUAL_FADER_COUNT

        if not 1 <= idx <= VIRTUAL_FADER_COUNT:
            abort(404, "No MIDI Learn for this fader")
            return ""  # pragma: no cover - abort() raises first
        poll = server.midi_capture_poll(_fader_learn_row_id(idx))
        # Fires every 250 ms while listening – reuse the request's copy.
        return _render_midi_fader_capture_status(
            _request_scoped_config(),
            idx,
            poll,
        )

    @app.get("/section/midi/faders/values")
    def get_midi_fader_values() -> Any:
        """Live-value poll endpoint. Returns a flat list of
        ``hx-swap-oob`` ``<span>`` snippets – HTMX replaces each
        per-row live cell from one round-trip. ``midi_fader_values``
        is empty when no substrate is wired (test contexts), in
        which case the response is an empty body and the browser's
        existing values stay unchanged."""
        return template(
            "partials/midi_fader_values",
            fader_values=server.midi_fader_values(),
        )

    @app.get("/section/midi/marker-faders/values")
    def get_marker_fader_values() -> Any:
        """Live-value poll endpoint for the read-only Marker Faders viz.
        Returns a flat list of ``hx-swap-oob`` snippets (one per
        controlled marker) so HTMX refreshes each gamepad-driven strip's
        bar + value from one round-trip. ``marker_fader_values`` is empty
        when no substrate is wired (test contexts) → empty body, leaving
        the browser's existing values unchanged."""
        return template(
            "partials/midi_marker_fader_values",
            marker_fader_values=server.marker_fader_values(),
        )

    @app.post("/section/detection/models")
    def update_detection_models() -> Any:
        """Save the Models & Dependencies box (active model + storage path)."""
        cfg = _save_section_from_form("detection")
        return _render_detection(cfg, saved_section="models")

    @app.post("/section/detection/inference")
    def update_detection_inference() -> Any:
        """Save the Detection & Display box (inference + overlay settings)."""
        cfg = _save_section_from_form(
            "detection",
            bool_fields=("show_boxes", "show_labels"),
        )
        return _render_detection(cfg, saved_section="inference")

    @app.post("/section/detection/tracking")
    def update_detection_tracking() -> Any:
        """Save the Tracking box: the mode radio is detection's only on/off.

        ``tracking_state`` (off / assist / replace) maps to ``enabled`` +
        ``pin_mode``: choosing a tracking mode auto-enables detection. ``off``
        leaves ``pin_mode`` untouched so re-enabling restores the last mode.
        """
        state = request.forms.get("tracking_state", "off")
        if "tracking_state" in _unchanged_fields(request.forms):
            extra: dict[str, Any] = {}
        elif state == "assist":
            extra = {"enabled": True, "pin_mode": "assist"}
        elif state == "replace":
            extra = {"enabled": True, "pin_mode": "replace"}
        else:
            extra = {"enabled": False}
        cfg = _save_section_from_form("detection", extra_fields=extra)
        return _render_detection(cfg, saved_section="tracking")

    @app.get("/section/detection")
    def get_detection_partial() -> Any:
        """Re-render the detection partial.

        Used by the HTMX polling loop while a background install or
        uninstall is in progress (detection_install.state ==
        'running') and by any client-side flow that wants to refresh
        the section without saving.

        Auto-clears the install-status slot after rendering a
        terminal (success / error) state – the polling div has done
        its job once the operator sees the final banner, and we
        don't want it lingering on the next re-render.
        """
        cfg = _request_scoped_config()
        return _render_detection(cfg, dismiss_terminal_install_status=True)

    def _render_detection(
        cfg: AppConfig,
        *,
        saved_section: str = "",
        install_feedback: str = "",
        install_error: bool = False,
        dismiss_terminal_install_status: bool = False,
    ) -> Any:
        # Snapshot the install-job status under the queue lock.
        # ``dismiss_terminal_install_status`` is set ONLY by the
        # polling endpoint – the kickoff handlers ``_kickoff_install``
        # / form save must not auto-clear because the worker may have
        # raced to terminal between the kickoff's
        # ``try_claim_detection_install`` and this snapshot, and
        # clearing would wipe the success/error banner before the
        # polling div ever shows it.
        install_status = server.get_detection_install_status()
        if dismiss_terminal_install_status and install_status.get("state") in {"success", "error"}:
            server.set_detection_install_status(
                state="idle",
                message="",
                tail="",
            )
        extras = _get_detection_extras_status()
        return template(
            "partials/detection",
            config=cfg,
            saved_section=saved_section,
            detection_missing=_get_detection_missing_deps(cfg),
            detection_extras_installed=extras,
            detection_install=install_status,
            detection_tiers=_detection_tiers(extras, storage_path=cfg.detection.storage_path),
            detection_available_models=_available_models(
                extras, cfg.detection.model, storage_path=cfg.detection.storage_path
            ),
            detection_installed_models=_detection_installed_models(cfg.detection.storage_path),
            detection_storage_info=_detection_storage_info(cfg.detection.storage_path),
            install_feedback=install_feedback,
            install_error=install_error,
        )

    def _run_detection_export_job(*, model: str, argv: list[str], timeout: int) -> None:
        """Worker body for the background YOLO→ONNX export.

        Runs ``argv`` via ``_run_package_command``, captures its tail, and
        publishes a terminal ``state="success"`` / ``"error"`` to the status
        slot the polling UI reads. Every code path leaves a renderable state so
        an exception can't strand the slot in ``running`` and block the lock.
        """
        try:
            rc, tail_text = _run_package_command(argv, timeout=timeout)
        except subprocess.TimeoutExpired:
            server.set_detection_install_status(
                state="error",
                message=f"Exporting `{model}` timed out. Retry from a terminal to see progress.",
            )
            return
        except OSError as exc:
            server.set_detection_install_status(state="error", message=f"Failed to launch the export: {exc}")
            return
        except Exception:
            logger.error("Unexpected error while exporting detection model %s", model, exc_info=True)
            server.set_detection_install_status(
                state="error",
                message=f"Exporting `{model}` failed due to an unexpected error. Check logs for details.",
            )
            return
        if rc != 0:
            tail = tail_text.strip().splitlines()[-_INSTALL_TAIL_VISIBLE_LINES:]
            detail = " / ".join(tail) if tail else "no output"
            logger.warning("model export %s failed (rc=%s): %s", model, rc, detail)
            server.set_detection_install_status(
                state="error",
                message=f"Exporting `{model}` failed (exit {rc}).",
                tail=tail_text,
            )
            return
        logger.info("Detection model export %s succeeded", model)
        server.set_detection_install_status(state="success", message=f"Exported `{model}`.", tail=tail_text)

    def _delete_detection_model() -> Any:
        """Delete a downloaded ``.onnx`` from ``<storage>/models``.

        The filename must be a bare basename present in the on-disk set, so a
        crafted ``../`` traversal or unknown name can't reach outside the
        models directory.
        """
        cfg = _last_whole_config(server)
        name = (request.forms.get("model", "") or "").strip()
        on_disk = _discover_storage_models(cfg.detection.storage_path)
        if not name or name != Path(name).name or name not in on_disk:
            return _render_detection(
                cfg,
                install_feedback=f"Cannot delete unknown model: {name or '(empty)'}.",
                install_error=True,
            )
        target = _resolved_models_dir(cfg.detection.storage_path) / name
        try:
            target.unlink()
        except OSError as exc:
            return _render_detection(cfg, install_feedback=f"Could not delete `{name}`: {exc}.", install_error=True)
        logger.info("Deleted detection model %s", name)
        return _render_detection(cfg, install_feedback=f"Deleted `{name}`.")

    @app.post("/section/detection/models/delete")
    def delete_detection_model() -> Any:
        """Delete a downloaded model file from the storage models folder."""
        return _delete_detection_model()

    def _kickoff_detection_export() -> Any:
        """Validate + start a background YOLO→ONNX export, using the status slot
        so it can't race another export.

        Export is an explicit, operator-initiated action that needs an uplink
        and the model-export tools (ultralytics + onnx, installed by
        ``install-detection.sh``). It writes ``<storage>/models/<model>``.
        """
        cfg = _last_whole_config(server)
        # ``export_model`` (not ``model``) so the export dropdown can't clobber
        # the active-model selector when the whole form is saved.
        model = (request.forms.get("export_model", "") or "").strip()
        if model not in _catalogue_model_values():
            return _render_detection(cfg, install_feedback=f"Unknown model: {model or '(empty)'}.", install_error=True)
        if not _export_tools_available():
            return _render_detection(
                cfg,
                install_feedback="Install the model export tools first: run install-detection.sh --with-export.",
                install_error=True,
            )
        models_dir = _resolved_models_dir(cfg.detection.storage_path)
        imgsz = _coerce_export_imgsz(request.forms.get("imgsz", ""), cfg.detection.inference_size)
        opset = _coerce_export_opset(request.forms.get("opset", ""))
        pt_model = model[: -len(".onnx")] + ".pt" if model.endswith(".onnx") else model + ".pt"

        argv = _build_export_argv(pt_model, imgsz, opset, models_dir)
        if argv is None:
            return _render_detection(
                cfg,
                install_feedback="Export script not found. Reinstall the package or run from a source checkout.",
                install_error=True,
            )

        if not server.try_claim_detection_install(
            action="export",
            extra=model,
            message=f"Exporting `{model}` (imgsz {imgsz}, opset {opset})...",
        ):
            return _render_detection(cfg, install_feedback="An export is already in progress.", install_error=True)

        worker = threading.Thread(
            target=_run_detection_export_job,
            kwargs={"model": model, "argv": argv, "timeout": _EXPORT_JOB_TIMEOUT_S},
            daemon=True,
            name=f"detection-export-{model}",
        )
        try:
            worker.start()
        except Exception:
            logger.exception("Failed to spawn detection export worker for %s", model)
            server.set_detection_install_status(
                state="error",
                message=f"Exporting `{model}` failed: could not start worker thread.",
            )
            return _render_detection(
                cfg,
                install_feedback="Could not start the export worker. Try again or export from a terminal.",
                install_error=True,
            )
        return _render_detection(cfg)

    @app.post("/section/detection/export")
    def export_detection_model() -> Any:
        """Download + export a catalogued YOLO model to ONNX on a worker thread.

        Writes ``<storage>/models/<model>`` and reports progress through the
        status slot the section polls. Gated on the export tools being installed
        and the export script being present.
        """
        return _kickoff_detection_export()

    @app.post("/section/otp_output")
    def update_otp_output() -> Any:
        """Update OTP output settings."""
        cfg = _save_section_from_form("otp_output", bool_fields=("enabled", *OUTPUT_AXES_FIELDS[1:]))
        return template("partials/otp_output", config=cfg, saved=True)

    @app.post("/section/rttrpm_output")
    def update_rttrpm_output() -> Any:
        """Update RTTrPM output settings."""
        cfg = _save_section_from_form("rttrpm_output", bool_fields=("enabled", *OUTPUT_AXES_FIELDS[1:]))
        return template("partials/rttrpm_output", config=cfg, saved=True)

    @app.get("/section/<name>/axes-sent-as")
    def axes_sent_as(name: str) -> Any:
        """The Sent As line for the axis settings in the query, before they are saved."""
        if name not in _AXES_SECTIONS:
            abort(404, "Unknown section")
        prefix = "psn_axes_" if name == "psn" else "axes_"
        switches = (prefix + switch in request.query for switch in ("swap_xy", "flip_x", "flip_y", "flip_z"))
        axis_map = AxisMap.from_settings(request.query.get(prefix + "up", ""), *switches)
        return template("partials/axes_sent_as", axis_map=axis_map)

    @app.post("/section/paths")
    def update_paths_settings() -> Any:
        """Save whether paths are drawn and the slide time (the paths themselves have their own routes)."""
        cfg = _save_section_from_form("paths", bool_fields=("show_paths",))
        return template("partials/paths", config=cfg, saved=True)

    @app.post("/section/trigger_zones")
    def update_trigger_zones() -> Any:
        """Update global trigger-zone settings (zones CRUD handled separately)."""
        cfg = _save_section_from_form(
            "trigger_zones",
            bool_fields=("enabled", "show_overlay", "highlight_occupied"),
        )
        return template("partials/trigger_zones", config=cfg, saved=True)

    # -- OSC bindings CRUD ---------------------------------------------
    #
    # Each binding is a row in ``cfg.osc_transmitters.transmitters`` keyed
    # on the row's stable ``id``. Mutating routes share one shape: load →
    # mutate → save under ``_config_write_lock``, then re-render the partial.
    # The full bindings list is re-rendered on every change so row order
    # (the move route depends on it) stays consistent and a stale form on a
    # different row can't ship an out-of-date trigger sub-form.

    def _osc_bindings_marker_context(cfg: AppConfig) -> dict[str, Any]:
        """Marker-aware template vars for the OSC bindings partial: the
        registered-id list, each row's unresolved-placeholder tokens, and the
        per-row marker display (header / nested chips / dot state).

        Shared by the section render and the index render so the nested
        chips, unresolved pills, and status dots appear at first paint, not
        only after the operator saves a row."""
        registered = frozenset(cfg.controlled_marker_ids)
        marker_display = _osc_binding_marker_display(cfg, server.get_marker_catalog())
        destination_ids = frozenset(d.id for d in cfg.osc_destinations.destinations)
        # One scan per row feeds the pills, the tooltip's cause map and
        # the fault labels.
        entries_by_row = {
            row.id: _row_unresolved_entries(row, registered, grid_max_height=cfg.grid.max_height)
            for row in cfg.osc_transmitters.transmitters
        }
        return {
            "registered_marker_ids": sorted(registered),
            "unresolved_by_row": {
                row_id: tuple(e.token for e in entries) for row_id, entries in entries_by_row.items()
            },
            "unresolved_reasons_by_row": {
                row_id: {e.token: e.reason for e in entries} for row_id, entries in entries_by_row.items()
            },
            "marker_display_by_row": marker_display,
            "overlap_by_row": {
                row.id: osc_row_overlap(cfg.controller, row.trigger) for row in cfg.osc_transmitters.transmitters
            },
            "binding_overlap": functools.partial(osc_trigger_overlap, cfg.controller),
            "fault_summary_by_row": {
                row.id: _row_fault_summary(
                    _row_fault_labels(
                        row,
                        entries=entries_by_row[row.id],
                        destination_ids=destination_ids,
                        markers_unusable=marker_display.get(row.id, {}).get("markers_unusable", False),
                    )
                )
                for row in cfg.osc_transmitters.transmitters
            },
        }

    def _render_osc_bindings_section(
        cfg: AppConfig,
        *,
        saved: bool = False,
        focus_id: str = "",
    ) -> Any:
        """Helper used by every CRUD branch: pick up the latest config,
        attach the read-only choice tuples that drive the dropdowns, and
        render the bindings partial. ``focus_id`` carries through so the
        client can re-open the row that just changed.

        Each row carries a precomputed ``unresolved_by_row[row.id]`` tuple
        of bracketed placeholder tokens whose dependencies aren't satisfied.
        The partial renders unresolved pills as ``data-unresolved="true"``
        and marks the row's Enabled checkbox ``data-osc-unresolved="true"``
        (a custom attribute, not ``aria-invalid``, so the shared Save-gate
        doesn't disable Save on a row intentionally Saveable with ``enabled``
        coerced to ``False``). The full registered marker id list rides
        through so the client-side pill JS can re-evaluate dependencies
        without a round-trip.
        """
        from openfollow.configuration import (
            VALID_KEY_NAMES,
            VALID_MIDI_MESSAGE_TYPES,
            VALID_OSC_TRANSMITTER_RATES,
            VALID_TRIGGER_EDGES,
            VALID_TRIGGER_KINDS,
            VALID_TRIGGER_MODIFIERS,
        )
        from openfollow.osc.template import PLACEHOLDERS

        # Form-source data for the trigger forms + ``default_fader`` field.
        # Computed here (config already loaded) so the per-row partial
        # render and the trigger-swap render see identical lists.
        virtual_fader_names = _virtual_fader_names_for_form(cfg)
        midi_patches = _midi_patches_for_form(cfg)
        # User templates live as ``.oftemplate`` files under
        # ``<config-dir>/templates/user/``; system templates ship under
        # ``templates/system/``. Both dropdown lists come from one scan so
        # the partial's ``defined()`` fallback never collapses on first render.
        user_templates, system_templates = _osc_dropdown_templates()
        return template(
            "partials/osc_bindings",
            config=cfg,
            saved=saved,
            focus_id=focus_id,
            valid_rates=VALID_OSC_TRANSMITTER_RATES,
            valid_kinds=VALID_TRIGGER_KINDS,
            valid_edges=VALID_TRIGGER_EDGES,
            valid_modifiers=VALID_TRIGGER_MODIFIERS,
            valid_keys=sorted(VALID_KEY_NAMES),
            valid_buttons=sorted(VALID_BUTTON_NAMES),
            builtin_templates=system_templates,
            user_templates=user_templates,
            placeholders=sorted(PLACEHOLDERS),
            **_osc_bindings_marker_context(cfg),
            valid_midi_types=VALID_MIDI_MESSAGE_TYPES,
            virtual_fader_names=virtual_fader_names,
            marker_fader_names=_marker_fader_names_for_form(server),
            midi_patches=midi_patches,
        )

    def _find_osc_binding(
        cfg: AppConfig,
        row_id: str,
    ) -> tuple[int, OscTransmitterConfig] | None:
        """Locate a row + its index by id; ``None`` when missing. Used
        to short-circuit a 404 on stale UI state (operator deletes a row
        in tab A while tab B still has it open) without crashing the
        request."""
        return _find_by_id(cfg.osc_transmitters.transmitters, row_id)

    @app.get("/section/osc_bindings")
    def get_osc_bindings_section() -> Any:
        """Render the OSC-bindings partial (list + collapsed-row editor).

        ``?focus=<row_id>`` re-opens the named row by adding the ``open``
        attribute on the matching ``<details>``. Used by the per-row Discard
        button to keep the operator's place after a revert re-render.
        """
        cfg = _request_scoped_config()
        # ``.strip()`` so a ``focus`` value with trailing whitespace still
        # matches a row id (otherwise the Discard re-render skips the row).
        focus_id = _as_str(request.query.get("focus", ""), "").strip()
        return _render_osc_bindings_section(cfg, focus_id=focus_id)

    @app.post("/section/osc_bindings/add")
    def add_osc_binding() -> Any:
        """Append a fresh binding. The new row defaults to ``enabled=False``
        and a Stream trigger at 30 Hz.

        Templates are picked at the section level, so the form may carry a
        ``template_id``. When set, the new row's address + args + name are
        populated from the chosen template; empty/unknown yields a blank row.
        """
        template_id = _as_str(request.forms.get("template_id", ""), "").strip()
        with _config_write_lock:
            cfg = _config_for_save(server)
            row = OscTransmitterConfig(name="New transmitter")
            if template_id:
                # Both system and user templates flow through one
                # ``file:<filename>`` lookup. Dropdown values for user
                # templates are ``file:<filename>`` (filesystem-unique), not
                # the envelope id – ids aren't unique across files, so a
                # duplicate-id template would otherwise be unselectable.
                #
                # Copy every persistable field the template carries (host /
                # port / protocol / rate_hz / trigger), not just name /
                # address / args, so applying restores full row state.
                # ``enabled`` and ``markers`` are NOT copied (apply lands
                # rows inert; default markers are per-binding).
                entry = None
                if template_id.startswith("file:"):
                    bare = template_id[len("file:") :]
                    if _is_safe_template_filename(bare):
                        entry = find_template(_templates_root(server), bare)
                if entry is not None and entry.template is not None:
                    payload = entry.template.payload
                    # Payload ``name`` (the row's own name at save time) takes
                    # precedence over the envelope name (the operator-typed
                    # save name); they can differ, and row identity is wanted
                    # here. Falls back to the envelope name when the payload
                    # carries none.
                    row.name = payload.get("name", entry.template.name)
                    row.address = payload.get("address", "")
                    row.args = list(payload.get("args", []))
                    for opt_field in ("destination_id", "rate_hz"):
                        if opt_field in payload:
                            setattr(row, opt_field, payload[opt_field])
                    if "trigger" in payload:
                        # Pass a copy so a later mutation on
                        # the row can't bleed back into the
                        # cached template payload.
                        row.trigger = dict(payload["trigger"])
            row.__post_init__()
            cfg.osc_transmitters.transmitters.append(row)
            save_config(cfg, server.config_path)
        return _render_osc_bindings_section(cfg, saved=True, focus_id=row.id)

    @app.post("/section/osc_binding/<row_id>")
    def save_osc_binding(row_id: str) -> Any:
        """Apply a posted form to one binding. The row's ``id`` is the
        URL key, not a form field – that prevents a forged form from
        re-targeting another row's slot."""
        # ``request.forms`` is a Bottle ``MultiDict``; ``trigger.modifiers``
        # may have multiple entries (one per checked box). Build a plain
        # dict first, then promote the multi-value field by hand so
        # parsers downstream see a list rather than the last value only.
        form_data = _changed_fields(request.forms, ("enabled",))
        if "trigger.modifiers" in form_data:
            form_data["trigger.modifiers"] = request.forms.getall("trigger.modifiers")
        # Re-run the message validator server-side: the leading-slash and
        # unclosed-quote checks are a client-side blur gate only, so a
        # programmatic POST (or a browser that skipped the gate) could otherwise
        # persist a non-conformant address, or silently keep the old message
        # while saving every other field. Mirrors the osc-templates save route.
        osc_message = _as_str(form_data.get("osc_message", ""), "").strip()
        if osc_message:
            from openfollow.web.validation import validate

            message_error = validate("osc_binding", "osc_message", osc_message)
            if message_error:
                response.status = 400
                return message_error
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_binding(cfg, row_id)
            if found is None:
                abort(404, "Unknown binding")
                return ""  # pragma: no cover – abort() raises before we reach here
            _, row = found
            # Pass the registered-marker registry so
            # ``_apply_osc_binding_fields`` can coerce ``enabled=False`` when
            # the row's templates reference an unresolved placeholder; the
            # next render's red-pill surfaces why. Save isn't gated.
            _apply_osc_binding_fields(
                row,
                form_data,
                registered_marker_ids=frozenset(cfg.controlled_marker_ids),
                grid_max_height=cfg.grid.max_height,
            )
            save_config(cfg, server.config_path)
        return _render_osc_bindings_section(cfg, saved=True, focus_id=row_id)

    @app.post("/section/osc_binding/<row_id>/duplicate")
    def duplicate_osc_binding(row_id: str) -> Any:
        """Clone the row immediately after the original. The clone
        keeps ``enabled`` as-is so an operator duplicating a working
        row gets a working row out of the box; only the ``id`` and
        ``name`` are changed (name suffixed with ``" (copy)"`` so the
        list view tells the two apart)."""
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_binding(cfg, row_id)
            if found is None:
                abort(404, "Unknown binding")
                return ""  # pragma: no cover – abort() raises before we reach here
            idx, row = found
            clone = copy.deepcopy(row)
            clone.id = ""  # force a fresh uuid in __post_init__
            clone.name = (row.name or "Binding") + " (copy)"
            clone.__post_init__()
            cfg.osc_transmitters.transmitters.insert(idx + 1, clone)
            save_config(cfg, server.config_path)
        return _render_osc_bindings_section(cfg, saved=True, focus_id=clone.id)

    @app.post("/section/osc_binding/<row_id>/delete")
    def delete_osc_binding(row_id: str) -> Any:
        """Remove a row by id. No-op (with a saved=True render) if the
        row was already gone – keeps the UI stable in the face of
        concurrent edits across tabs."""
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_binding(cfg, row_id)
            if found is not None:
                idx, _ = found
                del cfg.osc_transmitters.transmitters[idx]
                save_config(cfg, server.config_path)
        return _render_osc_bindings_section(cfg, saved=True)

    @app.post("/section/osc_binding/<row_id>/move")
    def move_osc_binding(row_id: str) -> Any:
        """Re-order a row. ``direction`` is ``up`` or ``down``; out-of-
        bounds moves (top row up, bottom row down) are no-ops so the
        operator can mash the button without the server complaining.

        Kept as a stable JSON-API surface (an external client / future
        keyboard-shortcut path can still fire single-step swaps) even
        though the web UI's drag-handle path uses the bulk
        :func:`reorder_osc_bindings` endpoint instead.
        """
        direction = _as_str(request.forms.get("direction", ""), "")
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_binding(cfg, row_id)
            if found is None:
                abort(404, "Unknown binding")
                return ""  # pragma: no cover – abort() raises before we reach here
            idx, _ = found
            moved = _swap_for_direction(cfg.osc_transmitters.transmitters, idx, direction)
            if moved:
                save_config(cfg, server.config_path)
        return _render_osc_bindings_section(cfg, saved=moved, focus_id=row_id)

    @app.post("/section/osc_bindings/reorder")
    def reorder_osc_bindings() -> Any:
        """Apply a complete row ordering produced by the drag-handle UI.

        The form carries an ``order`` field – a comma-separated list of
        row ids in the new desired order. The server reorders
        ``cfg.osc_transmitters.transmitters`` accordingly and re-renders
        the section.

        Defensive contract: any id in ``order`` that doesn't match an
        existing row is dropped (a stale tab might POST a list with a
        deleted-elsewhere id). Any current row whose id is *missing*
        from ``order`` is appended to the end of the new ordering so an
        out-of-sync client can't silently delete rows by omitting
        them. Empty / malformed ``order`` is a no-op so the operator
        doesn't lose work to a buggy drag interaction.
        """
        raw_order = _as_str(request.forms.get("order", ""), "")
        wanted_ids = [s for s in (s.strip() for s in raw_order.split(",")) if s]
        # ``saved`` mirrors the pre-existing behaviour: an empty /
        # malformed ``order`` is a no-op and reports back without the
        # success-flash; a non-empty ``order`` always reports back with
        # the flash, even if the resulting permutation matches what was
        # already on disk.
        saved = bool(wanted_ids)
        with _config_write_lock:
            cfg = _config_for_save(server)
            transmitters = cfg.osc_transmitters.transmitters
            current = {row.id: row for row in transmitters}
            if wanted_ids:
                new_order: list[OscTransmitterConfig] = []
                seen: set[str] = set()
                for rid in wanted_ids:
                    row = current.get(rid)
                    if row is not None and rid not in seen:
                        new_order.append(row)
                        seen.add(rid)
                # Append any rows that were missing from the wanted
                # list so we never lose data to a stale form post.
                for row in transmitters:
                    if row.id not in seen:
                        new_order.append(row)
                if [r.id for r in new_order] != [r.id for r in transmitters]:
                    cfg.osc_transmitters.transmitters = new_order
                    save_config(cfg, server.config_path)
        # Template rendering happens outside the write lock – rendering
        # the bindings section walks every row + its choice tuples and
        # would otherwise block any concurrent CRUD writer for the
        # render duration.
        return _render_osc_bindings_section(cfg, saved=saved)

    # -- OSC destinations CRUD -----------------------------------------
    #
    # Shared connection profiles in ``cfg.osc_destinations.destinations``,
    # keyed on a stable ``id``. Transmitters and zones reference a profile
    # by id; editing one repoints every consumer live. Same load → mutate →
    # save → full-re-render shape as the bindings CRUD above.

    def _render_osc_destinations_section(
        cfg: AppConfig,
        *,
        saved: bool = False,
        focus_id: str = "",
    ) -> Any:
        from openfollow.configuration import (
            VALID_OSC_FRAMINGS,
            VALID_OSC_TRANSMITTER_PROTOCOLS,
        )

        return template(
            "partials/osc_destinations",
            config=cfg,
            saved=saved,
            focus_id=focus_id,
            valid_protocols=VALID_OSC_TRANSMITTER_PROTOCOLS,
            valid_framings=VALID_OSC_FRAMINGS,
        )

    def _find_osc_destination(
        cfg: AppConfig,
        dest_id: str,
    ) -> tuple[int, OscDestinationConfig] | None:
        return _find_by_id(cfg.osc_destinations.destinations, dest_id)

    @app.get("/section/osc_destinations")
    def get_osc_destinations_section() -> Any:
        cfg = _request_scoped_config()
        focus_id = _as_str(request.query.get("focus", ""), "").strip()
        return _render_osc_destinations_section(cfg, focus_id=focus_id)

    @app.post("/section/osc_destinations/add")
    def add_osc_destination() -> Any:
        with _config_write_lock:
            cfg = _config_for_save(server)
            dest = OscDestinationConfig(name="New destination")
            cfg.osc_destinations.destinations.append(dest)
            save_config(cfg, server.config_path)
        return _render_osc_destinations_section(cfg, saved=True, focus_id=dest.id)

    @app.post("/section/osc_destination/<dest_id>")
    def save_osc_destination(dest_id: str) -> Any:
        form_data = _changed_fields(request.forms)
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_destination(cfg, dest_id)
            if found is None:
                abort(404, "Unknown destination")
                return ""  # pragma: no cover – abort() raises first
            _, dest = found
            _apply_osc_destination_fields(dest, form_data)
            save_config(cfg, server.config_path)
        return _render_osc_destinations_section(cfg, saved=True, focus_id=dest_id)

    @app.post("/section/osc_destination/<dest_id>/duplicate")
    def duplicate_osc_destination(dest_id: str) -> Any:
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_destination(cfg, dest_id)
            if found is None:
                abort(404, "Unknown destination")
                return ""  # pragma: no cover – abort() raises first
            idx, dest = found
            clone = copy.deepcopy(dest)
            clone.id = ""  # force a fresh uuid in __post_init__
            clone.name = (dest.name or "Destination") + " (copy)"
            clone.__post_init__()
            cfg.osc_destinations.destinations.insert(idx + 1, clone)
            save_config(cfg, server.config_path)
        return _render_osc_destinations_section(cfg, saved=True, focus_id=clone.id)

    @app.post("/section/osc_destination/<dest_id>/delete")
    def delete_osc_destination(dest_id: str) -> Any:
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_destination(cfg, dest_id)
            if found is not None:
                idx, _ = found
                del cfg.osc_destinations.destinations[idx]
                save_config(cfg, server.config_path)
        return _render_osc_destinations_section(cfg, saved=True)

    @app.post("/section/osc_destination/<dest_id>/move")
    def move_osc_destination(dest_id: str) -> Any:
        direction = _as_str(request.forms.get("direction", ""), "")
        with _config_write_lock:
            cfg = _config_for_save(server)
            found = _find_osc_destination(cfg, dest_id)
            if found is None:
                abort(404, "Unknown destination")
                return ""  # pragma: no cover – abort() raises first
            idx, _ = found
            moved = _swap_for_direction(cfg.osc_destinations.destinations, idx, direction)
            if moved:
                save_config(cfg, server.config_path)
        return _render_osc_destinations_section(cfg, saved=moved, focus_id=dest_id)

    @app.post("/section/osc_destinations/reorder")
    def reorder_osc_destinations() -> Any:
        """Apply a complete destination ordering from the drag-handle UI.

        Mirrors :func:`reorder_osc_bindings`: ``order`` is a comma-separated
        list of destination ids in the new order. Unknown ids are dropped; any
        current destination missing from ``order`` is appended so a stale client
        can't delete by omission. Empty / malformed ``order`` is a no-op (no
        success flash). The per-id ``/move`` route stays as a stable JSON-API
        surface for single-step swaps.
        """
        raw_order = _as_str(request.forms.get("order", ""), "")
        wanted_ids = [s for s in (s.strip() for s in raw_order.split(",")) if s]
        saved = bool(wanted_ids)
        with _config_write_lock:
            cfg = _config_for_save(server)
            dests = cfg.osc_destinations.destinations
            current = {d.id: d for d in dests}
            if wanted_ids:
                new_order: list[OscDestinationConfig] = []
                seen: set[str] = set()
                for did in wanted_ids:
                    dest = current.get(did)
                    if dest is not None and did not in seen:
                        new_order.append(dest)
                        seen.add(did)
                # Append any destinations missing from the wanted list so a
                # stale form post can't silently drop them.
                for dest in dests:
                    if dest.id not in seen:
                        new_order.append(dest)
                if [d.id for d in new_order] != [d.id for d in dests]:
                    cfg.osc_destinations.destinations = new_order
                    save_config(cfg, server.config_path)
        return _render_osc_destinations_section(cfg, saved=saved)

    @app.get("/section/osc_bindings/overlaps")
    def get_osc_binding_overlaps() -> Any:
        """Every row's overlap pill as an out-of-band swap, after a gamepad or keyboard save."""
        cfg = _request_scoped_config()
        return "".join(
            template(
                "partials/osc_binding_overlap",
                row_id=row.id,
                overlap=osc_row_overlap(cfg.controller, row.trigger),
                oob=True,
            )
            for row in cfg.osc_transmitters.transmitters
        )

    @app.get("/section/osc_binding/<row_id>/trigger_form")
    def get_osc_binding_trigger_form(row_id: str) -> Any:
        """Return the trigger-specific input fields for the chosen
        trigger type. The dropdown's ``hx-get`` + ``hx-include="this"``
        sends the selection as ``?trigger.type=<value>``; we accept
        the legacy ``?kind=`` and ``?trigger.kind=`` spellings too so
        existing API clients don't break. Sticks with the row's
        currently-stored values where they apply (so flipping the
        type off-and-on doesn't wipe partial entry); falls back to
        per-kind defaults otherwise."""
        from openfollow.configuration import VALID_TRIGGER_KINDS

        # Accept the new wire name first; fall back to the legacy
        # spellings ``trigger.kind`` and ``kind`` for older callers.
        kind = _as_str(
            request.query.get("trigger.type")
            or request.query.get("trigger.kind")
            or request.query.get("kind", "stream"),
            "stream",
        )
        if kind not in VALID_TRIGGER_KINDS:
            kind = "stream"
        cfg = _request_scoped_config()
        found = _find_osc_binding(cfg, row_id)
        if found is None:
            abort(404, "Unknown binding")
            return ""  # pragma: no cover – abort() raises before we reach here
        _, row = found
        from openfollow.configuration import (
            VALID_KEY_NAMES,
            VALID_MIDI_MESSAGE_TYPES,
            VALID_OSC_TRANSMITTER_RATES,
            VALID_TRIGGER_EDGES,
            VALID_TRIGGER_MODIFIERS,
        )

        return template(
            "partials/osc_binding_trigger_form",
            row=row,
            kind=kind,
            binding_overlap=functools.partial(osc_trigger_overlap, cfg.controller),
            button_name_style=cfg.controller.button_name_style,
            valid_rates=VALID_OSC_TRANSMITTER_RATES,
            valid_edges=VALID_TRIGGER_EDGES,
            valid_modifiers=VALID_TRIGGER_MODIFIERS,
            valid_keys=sorted(VALID_KEY_NAMES),
            valid_buttons=sorted(VALID_BUTTON_NAMES),
            # Trigger forms need the MIDI message types + fader / device
            # aliases; ``defined()`` fallbacks keep older callers safe.
            valid_midi_types=VALID_MIDI_MESSAGE_TYPES,
            virtual_fader_names=_virtual_fader_names_for_form(cfg),
            marker_fader_names=_marker_fader_names_for_form(server),
            midi_patches=_midi_patches_for_form(cfg),
        )

    # -- OSC bindings diagnostics + templates --------------------------
    #
    # All diagnostics endpoints degrade gracefully when no manager is
    # attached (returning ``{"available": False, ...}``) so the section
    # renders cleanly during boot, mid-restart, and in unit tests where
    # only the route layer is exercised.

    @app.get("/api/osc_binding/<row_id>/status")
    def api_osc_binding_status(row_id: str) -> Any:
        """Return per-row health: pps, last_error, healthy, recent
        ring-buffer entries. ``available=False`` signals the manager
        isn't attached yet (boot/restart/test) – the UI shows a
        placeholder rather than fake green."""
        response.content_type = "application/json"
        cfg = _request_scoped_config()
        if _find_osc_binding(cfg, row_id) is None:
            response.status = 404
            return json.dumps({"available": False, "error": "Unknown binding"})
        status = server.get_osc_binding_status(row_id)
        if status is None:
            # Row is in config (checked above), so a missing live status means
            # either the manager hasn't picked it up yet (saved, awaiting the
            # ~1 Hz re-apply) or no manager is attached (boot/restart). ``pending``
            # splits the two so the UI says "saved – not yet serviced" vs "detached".
            return json.dumps({"available": False, "pending": server.is_osc_manager_attached()})
        # Defensive: provider returns a dict, but we guarantee the
        # ``available`` flag is populated so the UI never has to handle
        # a partial shape.
        out = {"available": True}
        out.update(status)
        return json.dumps(out)

    @app.post("/api/osc_binding/<row_id>/test")
    def api_osc_binding_test(row_id: str) -> Any:
        """Force a one-shot send for ``row_id``. Bypasses the row's
        ``enabled`` flag (so a disabled row can still be probed before
        flipping it on) but obeys ``OscService.send`` failure modes,
        which feed back into the ring buffer. Returns the manager's
        report dict (``sent`` / ``error`` / ``address`` / ``args``)."""
        response.content_type = "application/json"
        cfg = _last_whole_config(server)
        if _find_osc_binding(cfg, row_id) is None:
            response.status = 404
            return json.dumps({"available": False, "error": "Unknown binding"})
        result = server.trigger_osc_binding_test(row_id)
        if not result:
            # ``pending`` = manager attached but this row isn't serviced yet.
            return json.dumps({"available": False, "pending": server.is_osc_manager_attached()})
        out = {"available": True}
        out.update(result)
        return json.dumps(out)

    # MIDI Learn capture for the OSC binding form's Capture button. Arm is
    # POST (state-changing); poll is GET (read-only) so HTMX's ``every
    # 250ms`` trigger doesn't double-fire arm. Both return JSON the form's
    # HTMX swap handler reads to populate fields or render waiting/timeout.
    @app.post("/api/osc/midi/learn/arm")
    def api_osc_midi_learn_arm() -> Any:
        """Arm a MIDI Learn capture. Idempotent – a second click
        cancels the previous arm and starts a new one (operator
        wants to re-capture). Returns ``{"status": "armed"}`` on
        success, ``{"status": "unavailable"}`` when no MIDI
        subsystem is wired (test contexts / pre-init boot)."""
        response.content_type = "application/json"
        return json.dumps(server.midi_capture_arm())

    @app.get("/api/osc/midi/learn/poll")
    def api_osc_midi_learn_poll() -> Any:
        """Return the broker's current state. The form polls this
        every 250 ms while the operator is in the Capture flow.
        Possible shapes:

        - ``{"status": "idle"}`` – no arm pending.
        - ``{"status": "waiting", "elapsed_s": <float>}`` – armed,
          no event yet.
        - ``{"status": "captured", "patch_id": ..., "type": ...,
          "channel": <int>, "number": <int|null>, "value": <int>}``
          – first event landed; the broker drops back to idle.
        - ``{"status": "timeout"}`` – armed, no event before the
          window elapsed; the broker drops back to idle.
        - ``{"status": "unavailable"}`` – no MIDI subsystem
          wired (test / pre-init).
        """
        response.content_type = "application/json"
        return json.dumps(server.midi_capture_poll())

    # The trigger form's Capture button drives a pure-HTMX flow against
    # these section routes (the JSON ``/api`` ones above stay for external
    # clients). ``arm`` returns the waiting partial, which includes a 250 ms
    # poll driver fetching ``poll`` until the broker classifies an event.
    #
    # ``row_id`` is a path parameter (not a form field) so the captured
    # partial's OOB-swap fragments target the right form-field ids – two
    # simultaneous Capture flows on different rows can't clobber each other.
    @app.post("/section/osc/midi/learn/arm/<row_id>")
    def section_osc_midi_learn_arm(row_id: str) -> Any:
        cfg = _request_scoped_config()
        if _find_osc_binding(cfg, row_id) is None:
            abort(404, "Unknown binding")
            return ""  # pragma: no cover - abort() raises before we reach here
        poll = server.midi_capture_arm(row_id)
        return _render_midi_capture_status(cfg, row_id, poll)

    @app.get("/section/osc/midi/learn/poll/<row_id>")
    def section_osc_midi_learn_poll(row_id: str) -> Any:
        cfg = _request_scoped_config()
        if _find_osc_binding(cfg, row_id) is None:
            abort(404, "Unknown binding")
            return ""  # pragma: no cover - abort() raises before we reach here
        poll = server.midi_capture_poll(row_id)
        return _render_midi_capture_status(cfg, row_id, poll)

    @app.get("/api/osc_binding/<row_id>/preview")
    def api_osc_binding_preview(row_id: str) -> Any:
        """Return the rendered address + args for ``row_id`` against
        current marker state. Lets the operator see exactly what would
        ship without actually transmitting anything."""
        response.content_type = "application/json"
        cfg = _request_scoped_config()
        if _find_osc_binding(cfg, row_id) is None:
            response.status = 404
            return json.dumps({"available": False, "error": "Unknown binding"})
        preview = server.get_osc_binding_preview(row_id)
        if preview is None:
            # ``pending`` = manager attached but this row isn't serviced yet.
            return json.dumps({"available": False, "pending": server.is_osc_manager_attached()})
        out = {"available": True}
        out.update(preview)
        return json.dumps(out)

    @app.post("/section/osc_templates")
    def save_osc_template() -> Any:
        """Persist a custom template the operator built up in a row.

        Required form fields ``name`` and ``osc_message``; the latter uses
        the same combined-field shape as the per-row save. Writes a
        ``.oftemplate`` file under ``<config-dir>/templates/user/``
        via :func:`write_user_template`.

        Delegates to :func:`openfollow.osc.parser.tokenize_osc_message` so
        the per-row save and this template save share one tokeniser (a plain
        ``split()`` would mangle a quoted arg). Also reuses the per-row
        :class:`FieldRule` validators via
        :func:`openfollow.web.validation.validate` so the same ``max_len``
        caps (``name`` ≤ 64, ``osc_message`` ≤ 2048) and unclosed-quote /
        leading-slash checks gate the persisted file, preventing a
        programmatic POST from writing an oversized name/message.
        """
        from openfollow.osc.parser import tokenize_osc_message
        from openfollow.web.validation import validate

        form_data: dict[str, Any] = dict(request.forms)
        name = _as_str(form_data.get("name", ""), "").strip()
        message = _as_str(form_data.get("osc_message", ""), "").strip()
        if not name or not message:
            response.status = 400
            return template(
                "partials/osc_template_save_result",
                ok=False,
                error="Name and OSC message are required.",
            )
        # Reuse the per-row blur validators. ``validate(...)`` returns
        # the human-error string the FIELD_RULES would surface (for
        # ``name`` → max_len 64; for ``osc_message`` → unclosed quote,
        # max_len 2048, address-starts-with-``/``). Empty inputs short-
        # circuit to ``None`` inside the validator, which is why the
        # explicit-empty check above runs first.
        for field_name, value in (("name", name), ("osc_message", message)):
            err = validate("osc_binding", field_name, value)
            if err:
                response.status = 400
                return template(
                    "partials/osc_template_save_result",
                    ok=False,
                    error=err,
                )
        # ``validate`` already exercised the same ``tokenize_osc_message``
        # via ``_validate_osc_message``, so this re-tokenise can't raise
        # ``ValueError``. Defensive guard for future drift; cheap.
        address, args = tokenize_osc_message(message)
        try:
            write_user_template(
                _templates_root(server),
                "osc_output",
                name,
                {"address": address, "args": args},
            )
        # pragma: no cover branch – defensive; the validator above already
        # caught bad-input shapes, so the writer can't raise in normal flow.
        except (
            TemplateWriteError,
            TemplateValidationError,
        ) as exc:  # pragma: no cover
            response.status = 400
            return template(
                "partials/osc_template_save_result",
                ok=False,
                error=str(exc),
            )
        return template(
            "partials/osc_template_save_result",
            ok=True,
            error="",
        )

    @app.post("/section/osc_binding/<row_id>/save_as_template")
    def save_osc_binding_as_template(row_id: str) -> Any:
        """Capture an OSC binding row's full live form state as a
        ``.oftemplate`` file under ``templates/user/``.

        Mirrors the per-row Save POST shape (same form fields) plus a
        ``template_name`` field, so every form parser the row's Save uses
        runs here too via ``_apply_osc_binding_fields`` (no duplicated
        parsing in JS). Captured payload: name / host / port / protocol /
        address / args / rate_hz / trigger. ``enabled`` and ``marker_id``
        are omitted so applying a template lands the row inert with no
        default marker.

        Returns the bindings-section partial so the dropdown refreshes in
        the same response cycle as the click.
        """
        form_data: dict[str, Any] = dict(request.forms)
        # Bottle's MultiDict drops checkbox-fields entirely when
        # unchecked; the ``trigger.modifiers`` checkbox group needs
        # the same multi-value lift the row's Save handler uses.
        if "trigger.modifiers" in request.forms:
            form_data["trigger.modifiers"] = request.forms.getall(
                "trigger.modifiers",
            )
        template_name = _as_str(
            form_data.get("template_name", ""),
            "",
        ).strip()
        if not template_name:
            response.status = 400
            return template(
                "partials/osc_template_save_result",
                ok=False,
                error="Template name is required.",
            )
        # Validate the message server-side (leading-slash / unclosed-quote) before
        # snapshotting, so a programmatic POST can't capture a non-conformant
        # address into a saved template. The empty-address gate below is a
        # secondary check; the leading-slash rule needs this validator.
        osc_message = _as_str(form_data.get("osc_message", ""), "").strip()
        if osc_message:
            from openfollow.web.validation import validate

            message_error = validate("osc_binding", "osc_message", osc_message)
            if message_error:
                response.status = 400
                return template(
                    "partials/osc_template_save_result",
                    ok=False,
                    error=message_error,
                )
        # Build a transient row from the form so every field gets
        # the same coercion + validation it would on a normal Save.
        # Doesn't touch the live config – the row is discarded after
        # we snapshot its persistable fields into the template.
        transient = OscTransmitterConfig()
        _apply_osc_binding_fields(transient, form_data)
        if not transient.address:
            response.status = 400
            return template(
                "partials/osc_template_save_result",
                ok=False,
                error="OSC address is required.",
            )
        # Build the template payload: every persistable field except
        # ``id`` (per-row uuid), ``enabled`` (apply-time False), and
        # ``markers`` (per-binding operator choice). ``template_id``
        # is also dropped – it's row metadata pointing at the *source*
        # template, not part of the saved-template content.
        trigger_dict = asdict(transient.trigger) if transient.trigger is not None else {"kind": "stream", "rate_hz": 30}
        payload: dict[str, Any] = {
            "name": transient.name,
            "destination_id": transient.destination_id,
            "address": transient.address,
            "args": list(transient.args),
            "rate_hz": transient.rate_hz,
            "trigger": trigger_dict,
        }
        try:
            write_user_template(
                _templates_root(server),
                "osc_output",
                template_name,
                payload,
            )
        # pragma: no cover branch – defensive; ``transient.address`` is
        # non-empty per the gate above and every field is already coerced by
        # ``__post_init__`` to a writer-acceptable shape.
        except (
            TemplateWriteError,
            TemplateValidationError,
        ) as exc:  # pragma: no cover
            response.status = 400
            return template(
                "partials/osc_template_save_result",
                ok=False,
                error=str(exc),
            )
        # Return the bindings partial so the dropdown refreshes with
        # the freshly-saved template entry. Same shape as the row's
        # Save response, so the JS button can reuse the section
        # ``hx-swap`` plumbing without a one-off content-type
        # negotiation.
        cfg = _last_whole_config(server)
        return _render_osc_bindings_section(cfg, saved=True)

    # ---- File-based template system ---------------------------------------
    #
    # Routes for listing, saving, applying, and deleting templates of the
    # four supported types (``osc_output`` / ``camera_grid`` / ``zones`` / ``paths``).
    # The on-disk layer is :mod:`openfollow.templates`; these routes are thin
    # HTTP adapters over its loader / writer / schema functions so the
    # validation rules (envelope shape, payload validation, slug + conflict
    # numbering, path-traversal refusal) live in one place.

    def _filename_or_400(filename: str) -> bool:
        """Reject a filename that fails :func:`_is_safe_template_filename`
        with a 400 response. Returns ``True`` when the filename is safe
        (caller can proceed); ``False`` when the response was already
        set by this helper."""
        if not _is_safe_template_filename(filename):
            response.status = 400
            return False
        return True

    def _resolve_or_respond(filename: str) -> LoadedTemplate | str:
        """Shared preamble for the by-filename template routes.

        Sets ``content_type`` and validates the basename + existence. Returns
        the :class:`LoadedTemplate` when the file resolves, or the JSON error
        body to return (with ``response.status`` already set) otherwise. The
        caller distinguishes the two with ``isinstance(result, str)``.
        """
        response.content_type = "application/json"
        if not _filename_or_400(filename):
            return json.dumps({"error": "invalid filename"})
        entry = find_template(_templates_root(server), filename)
        if entry is None:
            response.status = 404
            return json.dumps({"error": "template not found"})
        return entry

    def _entry_to_dict(entry: LoadedTemplate) -> dict[str, Any]:
        """Serialise a :class:`LoadedTemplate` for the JSON list endpoint.

        Both successful and failed loads are returned in the same
        flat shape – ``error`` is empty on success, populated on
        failure – so the UI can render both kinds of entries from the
        same client-side loop."""
        out: dict[str, Any] = {
            "filename": entry.filename,
            "is_system": entry.is_system,
            "error": entry.error,
        }
        if entry.template is not None:
            out["type"] = entry.template.type
            out["id"] = entry.template.id
            out["name"] = entry.template.name
        else:
            # Failed-load entries don't have a usable type / id /
            # name; surface empty strings so the UI's null-handling
            # is uniform across the list.
            out["type"] = ""
            out["id"] = ""
            out["name"] = ""
        return out

    @app.get("/api/templates")
    def api_list_templates() -> Any:
        """List template files filtered by ``?type=<type>``.

        ``?type`` is required – the dropdowns are per-section and
        always know which type they're showing; surfacing the global
        list to the client would only invite client-side filtering
        bugs. Returns the merged system + user list with stable
        ordering (sort key inside the loader).

        Failed loads (malformed JSON, envelope/payload failure) are
        surfaced with ``error`` populated and ``type`` empty so the dropdown
        can render a disabled "(unreadable: ...)" entry. Successfully loaded
        entries of other types are filtered out so the dropdown stays scoped.
        """
        response.content_type = "application/json"
        template_type = request.query.get("type", "")
        if template_type not in TEMPLATE_VALID_TYPES:
            response.status = 400
            return json.dumps(
                {
                    "error": (f"unknown type {template_type!r} (expected one of {', '.join(TEMPLATE_VALID_TYPES)})"),
                }
            )
        # Filename convention ``<type>.<slug>.oftemplate``. Scope
        # unreadable files to the requested type by prefix so a broken
        # ``osc_output`` file doesn't surface in the zones / camera_grid
        # choosers. Files lacking the prefix (hand-renamed) are dropped from
        # every type's view – the loader can't classify them.
        type_prefix = template_type + "."
        entries = [
            entry
            for entry in list_templates(_templates_root(server))
            if (entry.template is None and entry.filename.startswith(type_prefix))
            or (entry.template is not None and entry.template.type == template_type)
        ]
        return json.dumps(
            {
                "templates": [_entry_to_dict(e) for e in entries],
            }
        )

    @app.post("/api/templates/<template_type>/save")
    def api_save_template(template_type: str) -> Any:
        """Save the operator's current section state as a user template.

        Body shape depends on ``template_type``:

        - ``osc_output``: ``{"name": str, "payload": {"address": str,
          "args": [str]}}`` – the operator's row-level shape, mirrored
          from the HTMX modal so the message they typed becomes the
          saved template verbatim.
        - ``camera_grid``: ``{"name": str}`` – the server reads the
          current ``camera`` + ``grid`` sections from disk so the
          template captures whatever the operator just saved (no body
          payload needed; "what you see in the form" matches what's in
          ``config.toml`` after the section's own POST).
        - ``zones``: ``{"name": str}`` – same pattern; the server
          reads the current ``trigger_zones`` section.
        - ``paths``: ``{"name": str}`` – the current paths and slide time,
          without Active flags, which belong to the station.

        The three implicit-read variants run inside the config-write lock
        so a concurrent ``/section/...`` POST can't tear the captured
        snapshot."""
        response.content_type = "application/json"
        if template_type not in TEMPLATE_VALID_TYPES:
            response.status = 400
            return json.dumps({"error": f"unknown type {template_type!r}"})
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})
        name = _as_str(data.get("name", ""), "").strip()
        if not name:
            response.status = 400
            return json.dumps({"error": "name is required"})
        if template_type == "osc_output":
            payload_raw = data.get("payload", {})
            if not isinstance(payload_raw, dict):
                response.status = 400
                return json.dumps(
                    {
                        "error": "payload must be an object for osc_output",
                    }
                )
            # Pass the request payload through unchanged so the
            # schema validator's "missing address" / "non-str address"
            # checks fire as designed. Filling in defaults here would
            # silently turn a missing-address request into a saved
            # template with ``address=""``.
            payload = dict(payload_raw)
        elif template_type == "camera_grid":
            with _config_write_lock:
                cfg = _config_for_save(server)
                payload = {
                    "camera": asdict(cfg.camera),
                    "grid": asdict(cfg.grid),
                    "picture_orientation": _active_orientation(cfg),
                }
        elif template_type == "paths":
            with _config_write_lock:
                cfg = _config_for_save(server)
                paths = [asdict(path) for path in cfg.paths.paths]
                for path in paths:
                    path.pop("active")
                payload = {"slide_time": cfg.paths.slide_time, "paths": paths}
        else:  # zones – the only remaining option per the early gate
            with _config_write_lock:
                cfg = _config_for_save(server)
                payload = with_former_zone_keys(asdict(cfg.trigger_zones))
        try:
            written_path = write_user_template(
                _templates_root(server),
                template_type,
                name,
                payload,
            )
        except (TemplateValidationError, TemplateWriteError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})
        # Re-read the just-written file via the loader so the response
        # carries the canonical envelope (id, disambiguated name, etc.)
        # rather than re-deriving them from the request input.
        entry = find_template(_templates_root(server), written_path.name)
        if entry is None or entry.template is None:  # pragma: no cover – race
            return json.dumps({"ok": True, "filename": written_path.name})
        return json.dumps(
            {
                "ok": True,
                "filename": entry.filename,
                "id": entry.template.id,
                "name": entry.template.name,
            }
        )

    @app.post("/api/templates/<filename>/apply")
    def api_apply_template(filename: str) -> Any:
        """Apply a named template to the live config.

        - ``osc_output`` creates a new row pre-populated from the
          template; returns ``{"ok": true, "row_id": "..."}`` so the
          caller can scroll to / open the new row.
        - ``camera_grid`` replaces the current ``camera`` + ``grid``
          sections (whichever the payload carries – partial templates
          are honoured; the absent half is left alone).
        - ``zones`` replaces the entire ``trigger_zones`` section.
        - ``paths`` replaces every path and the slide time; each path this
          station already has by name keeps its Active flag.

        ``camera_grid``, ``zones`` and ``paths`` require ``?confirm=1`` because
        they overwrite a whole section. The caller's UI should show a
        confirm dialog before adding the parameter; the server gate
        is defence-in-depth so a forged request can't side-effect
        without intent."""
        entry = _resolve_or_respond(filename)
        if isinstance(entry, str):
            return entry
        if entry.template is None:
            # Loader couldn't decode the file (malformed JSON,
            # envelope failure, payload failure). Surface the
            # operator-facing reason verbatim so the UI can show
            # what's wrong without a second round-trip.
            response.status = 400
            return json.dumps({"error": entry.error})
        tpl = entry.template
        confirm = request.query.get("confirm", "") == "1"
        if tpl.type in ("camera_grid", "zones", "paths") and not confirm:
            response.status = 400
            return json.dumps(
                {
                    "error": (
                        f"applying a {tpl.type} template overwrites the current section; pass ?confirm=1 to proceed"
                    ),
                }
            )
        if tpl.type == "osc_output":
            # Restore every persistable row field the template carries.
            # ``enabled`` and ``markers`` are ignored even if a template
            # carries them – apply always lands the row inert with no default
            # marker. ``name`` falls back to the envelope name so a minimal
            # ``{address, args}`` template still gets a readable label.
            with _config_write_lock:
                cfg = _config_for_save(server)
                kwargs: dict[str, Any] = {
                    "name": tpl.payload.get("name", tpl.name),
                    "address": tpl.payload.get("address", ""),
                    "args": list(tpl.payload.get("args", [])),
                }
                for opt_field in ("destination_id", "rate_hz"):
                    if opt_field in tpl.payload:
                        kwargs[opt_field] = tpl.payload[opt_field]
                if "trigger" in tpl.payload:
                    # ``OscTransmitterConfig.__post_init__`` accepts a
                    # dict for ``trigger`` and runs it through
                    # ``_trigger_from_dict`` so the kind discriminator
                    # picks the right typed trigger. Pass a copy so a
                    # later mutation on the row can't bleed back into
                    # the cached template payload.
                    kwargs["trigger"] = dict(tpl.payload["trigger"])
                row = OscTransmitterConfig(**kwargs)
                # Defence in depth: even if a malformed template
                # bypassed validation and carries enabled/markers
                # fields, we still strip them after construction.
                row.enabled = False
                row.markers = []
                cfg.osc_transmitters.transmitters.append(row)
                save_config(cfg, server.config_path)
            return json.dumps({"ok": True, "row_id": row.id})
        if tpl.type == "camera_grid":
            # The schema requires BOTH halves, so this apply path needs no
            # conditional checks – a partial template is rejected by the
            # loader and would have returned 404 / 400 above.
            from openfollow.configuration import CameraConfig, GridConfig, without_former_camera_keys

            with _config_write_lock:
                cfg = _config_for_save(server)
                cfg.camera = CameraConfig(**without_former_camera_keys(tpl.payload["camera"]))
                cfg.grid = GridConfig(**tpl.payload["grid"])
                _fit_camera_to_orientation(cfg, tpl.payload.get("picture_orientation"))
                reconcile_simple_corners(cfg)
                save_config(cfg, server.config_path)
            return json.dumps({"ok": True})
        if tpl.type == "paths":
            with _config_write_lock:
                cfg = _config_for_save(server)
                apply_section_data(cfg, "paths", strip_device_local_fields("paths", tpl.payload))
                save_config(cfg, server.config_path)
            return json.dumps({"ok": True})
        # tpl.type == "zones" – the only remaining option per the
        # early gate against ``VALID_TYPES``.
        from openfollow.configuration import TriggerZonesConfig

        with _config_write_lock:
            cfg = _config_for_save(server)
            cfg.trigger_zones = TriggerZonesConfig(**tpl.payload)
            save_config(cfg, server.config_path)
        return json.dumps({"ok": True})

    @app.delete("/api/templates/<filename>")
    def api_delete_template(filename: str) -> Any:
        """Delete a user template. Refuses system files with HTTP 403.

        The route layer enforces the system-folder ban; the writer's
        ``delete_user_template`` is also gated against path traversal
        as defence-in-depth, so a future direct caller (e.g. an
        import script) can't bypass the check by sending a crafted
        ``../system/foo`` filename."""
        entry = _resolve_or_respond(filename)
        if isinstance(entry, str):
            return entry
        if entry.is_system:
            response.status = 403
            return json.dumps(
                {
                    "error": "system templates cannot be deleted",
                }
            )
        try:
            removed = delete_user_template(
                _templates_root(server),
                filename,
            )
        # pragma: no cover branch – defensive; ``find_template`` already
        # validated the file lands inside the user folder, so the writer's
        # path-traversal refusal is unreachable here.
        except TemplateWriteError as exc:  # pragma: no cover
            response.status = 400
            return json.dumps({"error": str(exc)})
        if not removed:  # pragma: no cover – caught by find_template above
            response.status = 404
            return json.dumps({"error": "template not found"})
        return json.dumps({"ok": True})

    def _export_filename(filename: str) -> str:
        """Map an on-disk basename to a safe download name.

        A legacy ``.openfollowtemplate`` file is offered under the
        canonical ``.oftemplate`` extension so the shared file carries the
        current name. The result is sanitised to ``[A-Za-z0-9._-]`` before
        it goes into the quoted ``Content-Disposition`` value: app-written
        names are already slug-shaped, but ``_is_safe_template_filename``
        admits a hand-placed file whose name contains e.g. a double quote,
        which would otherwise break the header.
        """
        if filename.endswith(TEMPLATE_LEGACY_SUFFIX):
            filename = filename[: -len(TEMPLATE_LEGACY_SUFFIX)] + TEMPLATE_FILE_SUFFIX
        return _safe_content_disposition_name(filename, allow_dot=True)

    @app.get("/api/templates/<filename>/export")
    def api_export_template(filename: str) -> Any:
        """Download a single template as a ``.oftemplate`` file.

        The body is the canonical envelope JSON, re-serialised from the
        *validated* template so a file the loader can't decode is never
        exported. Only the download filename carries the custom extension
        (content-type stays ``application/json``), mirroring the config
        export. Kind-agnostic: the route never inspects ``type``, so every
        template kind exports through it."""
        entry = _resolve_or_respond(filename)
        if isinstance(entry, str):
            return entry
        if entry.template is None:
            # Refuse to export a file the loader can't decode – the
            # downloaded copy would just fail to import elsewhere.
            response.status = 400
            return json.dumps({"error": entry.error})
        response.set_header(
            "Content-Disposition",
            f'attachment; filename="{_export_filename(entry.filename)}"',
        )
        return json.dumps(entry.template.to_dict(), indent=2)

    def _import_error_with_skew(message: str, data: dict[str, Any]) -> str:
        """Annotate a rejected-import error with a version-skew hint.

        Diagnostics only: the file was already rejected on its merits.
        When it carries an ``app_version`` newer than this build, the
        operator most likely hit a forward-incompatibility (a payload
        field / enum this version predates), so we say so instead of
        leaving a cryptic validation message that reads like corruption.
        """
        authored = data.get("app_version")
        if not (isinstance(authored, str) and authored.strip()):
            return message
        from packaging.version import InvalidVersion, Version

        try:
            running = Version(openfollow.__version__)
            newer = Version(authored.strip()) > running
        except InvalidVersion:
            return message
        # A ``0.0.0`` running version means we don't actually know our own
        # build (the metadata-less fallback), so "newer than us" is
        # meaningless and would fire on nearly every file. Only annotate a
        # genuine forward skew.
        if running.release == (0, 0, 0) or not newer:
            return message
        return (
            f"{message} (this template was created by OpenFollow {authored.strip()}; "
            f"you're running {openfollow.__version__}). It may rely on settings this build "
            f"doesn't support, so update OpenFollow and try again."
        )

    @app.post("/api/templates/import")
    def api_import_template() -> Any:
        """Import an uploaded template file into ``templates/user/``.

        Mirrors the offline ``.deb`` upload shape: the file is the raw
        request body (not multipart, to dodge Bottle's multipart size
        limit) and the original filename rides as ``?filename=``. The
        uploaded JSON is held to the exact loader validation via
        :func:`parse_envelope`, so a malformed envelope / payload – or a
        file whose format ``version`` is newer than this build understands
        – is rejected with the same message a disk read would produce.

        Kind-agnostic: the landing folder + filename derive from the
        envelope's ``type`` through :func:`write_user_template`, so every
        current and future template kind imports through this one route.
        The originating build's ``app_version`` is preserved on disk so
        provenance survives the round-trip."""
        response.content_type = "application/json"
        # Require a named upload with a recognised suffix (the browser always
        # sends ``?filename=``; the ``.deb`` upload sibling requires it too), so
        # the extension gate can't be skipped by omitting the query param.
        filename = (request.query.get("filename") or "").strip()
        if not filename.lower().endswith(TEMPLATE_READ_SUFFIXES):
            response.status = 400
            return json.dumps({"error": "Unsupported file type. Upload a .oftemplate or .openfollowtemplate file."})
        total = request.content_length or 0
        if total <= 0:
            response.status = 400
            return json.dumps({"error": "Empty upload."})
        if total > _MAX_TEMPLATE_UPLOAD_BYTES:
            response.status = 413
            return json.dumps({"error": f"File too large (max {_MAX_TEMPLATE_UPLOAD_BYTES // 1024} KB)."})
        raw = request.environ["wsgi.input"].read(total)
        try:
            # ``utf-8-sig`` strips a leading BOM (editors on Windows add one)
            # so a byte-for-byte valid template isn't rejected over an invisible
            # prefix; a BOM-less file decodes identically.
            data = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            response.status = 400
            return json.dumps({"error": f"Not a valid template file: {exc}"})
        # Deeply-nested JSON exhausts the decoder's recursion instead of
        # raising JSONDecodeError; treat it as bad input (400), not a 500.
        except RecursionError:
            response.status = 400
            return json.dumps({"error": "Not a valid template file: nesting too deep."})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Template file must contain a JSON object."})
        # Imports always land in ``user/``, so the folder (not the file) is the
        # provenance authority - mirror the disk loader and coerce before
        # validating, so a stray non-bool ``is_system`` doesn't reject a file
        # that would load cleanly off disk.
        data["is_system"] = False
        try:
            tpl = parse_envelope(data)
        except TemplateValidationError as exc:
            response.status = 400
            return json.dumps({"error": _import_error_with_skew(str(exc), data)})
        try:
            written_path = write_user_template(
                _templates_root(server),
                tpl.type,
                tpl.name,
                tpl.payload,
                app_version=tpl.app_version,
            )
        # parse_envelope already validated the payload, so a write failure
        # here is an OS-level fault (read-only mount / perms), not bad input.
        except (TemplateValidationError, TemplateWriteError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})
        # ``written_path.name`` is the disambiguated on-disk filename; type and
        # name come straight from the validated envelope. No re-read needed.
        return json.dumps(
            {
                "ok": True,
                "filename": written_path.name,
                "type": tpl.type,
                "name": tpl.name,
            }
        )

    @app.get("/api/validate/<section>/<field_name>")
    def api_validate(section: str, field_name: str) -> Any:
        """On-blur per-field validation.

        HTMX targets a sibling ``<span class="field-error">`` and swaps in
        either an empty body (valid), a ``<span class="field-error-msg">``
        (invalid – flips ``aria-invalid`` and gates Save), or a
        ``<span class="field-note-msg">`` (advisory – does not gate).
        """
        from openfollow.web.validation import FIELD_RULES, needs_cfg, note, validate

        response.content_type = "text/html; charset=utf-8"
        rules = FIELD_RULES.get(section)
        if rules is None or field_name not in rules:
            abort(404, "Unknown field")
            return ""  # pragma: no cover – abort() raises before we reach here
        raw = request.query.get(field_name, "")
        # In imperial mode a length/speed field is typed as an imperial
        # string ("5 ft 6 in"). Convert to canonical metric before the
        # bounds check so valid imperial input isn't flagged "Must be a
        # number" and ``lo``/``hi`` are compared in metres.
        if _unit_field_kind(section, field_name) is not None:
            unit_system = _drawn_units(request.query, _request_scoped_config())
            raw, unit_err = _coerce_unit_input(
                section,
                field_name,
                raw,
                unit_system,
            )
            if unit_err is not None:
                return (
                    f'<span class="field-error-msg" role="alert" '
                    f'aria-live="assertive">'
                    f"{html_mod.escape(unit_err, quote=True)}</span>"
                )
        # Only the lens's limit check reads the TOML config (a sibling left
        # empty keeps its saved value); skip the per-keystroke parse for every
        # other rule (see ``validation.needs_cfg``). The request-scoped cache reuses the
        # parse from ``_check_auth``'s PIN read so blur validation doesn't
        # duplicate disk I/O.
        cfg = _request_scoped_config() if needs_cfg(section, field_name) else None
        # ``request.query`` is a MultiDict; flatten siblings into a plain
        # dict so the cross-field rules (the lens limit check, the ``max_speed``
        # advisory) can read the rest of the form without seeing the field
        # being validated as its own context entry.
        context = {k: request.query.get(k, "") for k in request.query if k != field_name}
        err = validate(section, field_name, raw, cfg=cfg, context=context)
        if err is None and (section, field_name) == ("network", "label"):
            from openfollow.net_adapters import label_conflict

            err = label_conflict(_request_scoped_config().interface_labels, request.query.get("iface", ""), raw)
        if err is not None:
            # Errors get an assertive live region so screen readers
            # interrupt. ``role`` / ``aria-live`` ride on the swapped-in span
            # only – the parent ``span.field-error`` carries no live-region
            # role, so advisory notes (the ``role="status"`` branch below)
            # aren't announced as alerts.
            return (
                f'<span class="field-error-msg" role="alert" aria-live="assertive">'
                f"{html_mod.escape(err, quote=True)}</span>"
            )
        # A binding the edit clashes with: its input moves here (the page's
        # binding-steal.js applies the ``bindingChecked`` event), or, for the
        # marker-fader stick on the Move X/Y stick, an error.
        # The saved Button Names, as the selectors beside the note show them.
        style = ButtonNameStyle.STANDARD
        if section in CONTROLLER_SECTIONS:
            style = name_style((cfg or _request_scoped_config()).controller.button_name_style)
        binding = check_binding(section, field_name, request.query, style)
        if binding is not None:
            if binding.error:
                return (
                    f'<span class="field-error-msg" role="alert" aria-live="assertive">'
                    f"{html_mod.escape(binding.error, quote=True)}</span>"
                )
            response.set_header("HX-Trigger", json.dumps(binding.event(field_name)))
            if binding.note:
                note_html = binding.note_html or html_mod.escape(binding.note, quote=True)
                return f'<span class="field-note-msg" role="status" aria-live="polite">{note_html}</span>'
            return ""
        # An OSC trigger on a claimed input: a movement key is an error, an
        # input a gamepad or keyboard action also uses is a caution. OSC rows
        # never conflict with each other: ``conflicts_for`` excludes the owner.
        # Strip ``raw`` before the guard and lookup: ``validate()`` treats
        # whitespace-only input as empty, and the registry holds no padded
        # ids, so ``trigger.key=   `` would otherwise produce a bogus check.
        stripped = raw.strip() if isinstance(raw, str) else raw
        if (
            section == "osc_binding"
            and stripped
            and field_name
            in (
                "trigger.key",
                "trigger.button",
            )
        ):
            kind = "key" if field_name == "trigger.key" else "controller_button"
            owner = "osc:hotkey" if field_name == "trigger.key" else "osc:controller_button"
            owners = server.get_osc_binding_conflicts(kind, stripped, owner)
            if owners:
                # Hard error: surfaces as ``<span class="field-error-msg">``
                # so the ``aria-invalid`` plumbing and Save-gate kick in.
                msg = (
                    f"Already claimed by {', '.join(owners)}. Pick a different {'key' if kind == 'key' else 'button'}."
                )
                return (
                    f'<span class="field-error-msg" role="alert" aria-live="assertive">'
                    f"{html_mod.escape(msg, quote=True)}</span>"
                )
            caution = osc_trigger_overlap(
                _request_scoped_config().controller,
                "hotkey" if kind == "key" else "controller_button",
                stripped,
            )
            if caution:
                return (
                    f'<span class="field-caution-msg" role="status" aria-live="polite">'
                    f"{html_mod.escape(caution, quote=True)}</span>"
                )
        # Cross-field unresolved-placeholder check for OSC bindings, at blur
        # time on the message field – surfaces the same condition the partial
        # paints as red pills. Reads sibling ``markers`` from the form and
        # the registered-marker registry from the live config.
        if section == "osc_binding" and field_name in ("osc_message", "markers"):
            err_msg = _osc_binding_unresolved_blur_error(
                request.query,
                _request_scoped_config(),
                field_name=field_name,
            )
            if err_msg is not None:
                # Unresolved-placeholder rows are intentionally save-able (the
                # POST handler coerces ``enabled=False`` until deps resolve).
                # Use ``field-warn-msg`` (not ``field-error-msg``) so the
                # shared ``refreshFormGate`` doesn't flip ``aria-invalid`` and
                # disable Save.
                return (
                    f'<span class="field-warn-msg" role="status" aria-live="polite">'
                    f"{html_mod.escape(err_msg, quote=True)}</span>"
                )
        advisory = note(section, field_name, raw, context=context)
        if advisory is not None:
            # Notes are polite: queued behind the user's current reading
            # context rather than interrupting. ``role="status"`` is the
            # WAI-ARIA alias for an ``aria-live="polite"`` region.
            return (
                f'<span class="field-note-msg" role="status" aria-live="polite">'
                f"{html_mod.escape(advisory, quote=True)}</span>"
            )
        return ""

    @app.get("/network/interfaces/by_name")
    def network_interfaces_by_name() -> Any:
        """Return iface-keyed network interface options.

        Option ``value`` is the iface name (the stored value); the label
        reads "who – address or state": ``Lighting (enx…) – 203.0.113.21``,
        or for an unlabelled one ``enx… · USB 1, port 1 – 203.0.113.21``, so
        the operator can tell which adapter and which network each one is.
        A configured iface without an address stays listed as ``– no
        address``, or ``– not connected`` when the adapter is gone, instead
        of silently dropping out of the list.

        Shared by every interface picker (PSN, OTP). ``?current=<iface>``
        selects that iface in the rendered list; without it the route
        defaults to ``psn_source_iface`` so the PSN picker keeps working
        with a plain ``hx-get``.

        ``?blank=station`` labels the empty option "Follow station default interface"
        instead of "Auto-detect". Per-plane pickers use it because an empty
        pin follows ``psn_source_iface``, while the station picker itself has
        nothing to follow and keeps the auto-detect wording. Unknown values
        fall back to auto-detect – the label is allow-listed, never
        interpolated from the query.
        """
        from openfollow.net_utils import interface_present, list_iface_ipv4

        cfg = _request_scoped_config()

        def who(name: str) -> str:
            return _iface_who(name, cfg.interface_labels)

        # ``?current=`` present (even empty) overrides; absent → PSN default. An
        # empty OTP pin must stay empty (auto-detect), not fall back to PSN's.
        current = request.query.current if "current" in request.query else cfg.psn_source_iface
        blank_label = _BLANK_IFACE_LABELS.get(request.query.blank, _BLANK_IFACE_LABELS["auto"])
        ifaces = list_iface_ipv4()
        if request.query.loopback == "0":
            # The web UI's own pin, which never takes loopback (AppConfig drops it).
            ifaces = [(name, ip) for name, ip in ifaces if name not in LOOPBACK_NAMES]
        options = [f'<option value="">{blank_label}</option>']
        names = {name for name, _ in ifaces}
        for name, ip in ifaces:
            selected = "selected" if name == current else ""
            label = html_mod.escape(f"{who(name)} – {ip}", quote=True)
            options.append(f'<option value="{html_mod.escape(name, quote=True)}" {selected}>{label}</option>')
        if current and current not in names:
            state = "no address" if interface_present(current) else "not connected"
            text = html_mod.escape(f"{who(current)} – {state}", quote=True)
            options.append(f'<option value="{html_mod.escape(current, quote=True)}" selected>{text}</option>')
        return "\n".join(options)

    # NDI source discovery is served by the plugin's own
    # ``/video-input/ndi/sources`` route (NdiInput.handle_discover_sources),
    # consistent with every other input plugin. The legacy hardcoded
    # ``/ndi/sources`` route was removed to converge on one implementation.

    # --- JSON API Routes ---

    @app.get("/api/info")
    def api_info() -> Any:
        """Return server info."""
        response.content_type = "application/json"
        return json.dumps(
            {
                "name": server.system_name,
                "ip": server.local_ip,
                "port": server.display_port,
                "version": openfollow.__version__,
                "instance": server.instance_id,
            }
        )

    @app.get("/api/stats")
    def api_stats() -> Any:
        """Return live runtime statistics."""
        response.content_type = "application/json"
        return json.dumps(server.get_runtime_stats())

    @app.get("/api/clock")
    def api_clock() -> Any:
        """This station's time source; a page also times it, to correct the clock it reports."""
        response.content_type = "application/json"
        clock = server.clock_sync
        return json.dumps(clock.status() if clock is not None else {})

    @app.post("/api/clock")
    def api_clock_report() -> Any:
        """A page reports its browser's clock, in ms since 1970."""
        response.content_type = "application/json"
        try:
            data = json.loads(request.body.read(_CLOCK_REPORT_MAX_BYTES + 1))
        except ValueError:
            data = None
        now_ms = data.get("now_ms") if isinstance(data, dict) else None
        if isinstance(now_ms, bool) or not isinstance(now_ms, (int, float)) or not is_plausible_epoch(now_ms / 1000):
            response.status = 400
            return json.dumps({"error": "now_ms must be the current time in ms since 1970."})
        clock = server.clock_sync
        taken = clock is not None and clock.report_browser(now_ms / 1000, _client_address())
        return json.dumps({"taken": taken})

    @app.get("/api/video/snapshot")
    def api_video_snapshot() -> Any:
        """Return latest JPEG video preview snapshot."""
        jpeg = server.get_preview_snapshot()
        if jpeg is None:
            abort(503, "No preview available")
        response.content_type = "image/jpeg"
        response.set_header("Cache-Control", "no-store")
        return jpeg

    @app.get("/api/update-status")
    def api_update_status() -> Any:
        """Return state of the web-triggered update workflow."""
        response.content_type = "application/json"
        return json.dumps(server.get_update_status())

    @app.get("/api/whats-new")
    def api_whats_new() -> Any:
        """The Welcome step and the installed release's What's new; ``html`` is empty when the bundled
        notes describe another release."""
        notes = load_whats_new(openfollow.__version__)
        backup = load_backup_note(openfollow.__version__)
        response.content_type = "application/json"
        return json.dumps(
            {
                "version": notes.version,
                "matches": notes.matches,
                "html": notes.html,
                "welcome_html": template("partials/welcome", backup=backup),
            }
        )

    @app.post("/api/whats-new/dismiss")
    def api_whats_new_dismiss() -> Any:
        """Close the What's new step for this release, on this station."""
        server.dismiss_whats_new(openfollow.__version__)
        response.content_type = "application/json"
        return json.dumps({"ok": True})

    # ----- privilege password prompt --------------------------------
    #
    # The broker parks any subsystem that needs ``sudo`` without a
    # NOPASSWD grant on the WebCommandQueue's privilege-password slot.
    # This web modal is the sole consumer – operators always elevate
    # through the browser.

    @app.get("/system/privilege/password/modal")
    def system_privilege_password_modal() -> Any:
        """HTMX partial: render the privilege-password modal or an
        empty div when no prompt is in flight.

        ``base.tpl`` polls this every 3 s. When ``pending`` is set, the
        modal renders with the operator-facing reason; when not, the
        partial is empty (which removes any stale modal from the DOM).

        Auth: ``_check_auth`` exempts this path from the global PIN
        gate so the unauthenticated ``/login`` page can poll without
        triggering a redirect loop. We re-check auth locally and return
        the empty partial when unauthenticated – pending-prompt state
        is privileged info and shouldn't leak to a logged-out browser.
        """
        cfg = _request_scoped_config()
        if cfg.web_pin and request.get_cookie(_AUTH_COOKIE, secret=cfg.web_pin) != "ok":
            return template("partials/privilege_password", pending=None)
        pending = server.pending_privilege_password_request()
        return template(
            "partials/privilege_password",
            pending=pending,
        )

    @app.post("/system/privilege/password")
    def system_privilege_password_submit() -> Any:
        """Hand the operator-typed device password to the broker.

        Guarded by ``pending_privilege_password_request`` – an
        un-prompted submission is a no-op so a stale password can't
        sit in the queue waiting for the next worker. Empty submit is
        treated as cancel so the worker wakes immediately rather than
        waiting out the timeout.
        """
        pending = server.pending_privilege_password_request()
        if pending is not None:
            password = request.forms.get("password", "")
            if password:
                server.submit_privilege_password(password)
            else:
                server.cancel_privilege_password()
        return template("partials/privilege_password", pending=None)

    @app.post("/system/privilege/password/cancel")
    def system_privilege_password_cancel() -> Any:
        """Operator dismissed the modal. Wake the parked worker so it
        surfaces a clean cancellation."""
        if server.pending_privilege_password_request() is not None:
            server.cancel_privilege_password()
        return template("partials/privilege_password", pending=None)

    @app.post("/api/restart")
    def api_restart() -> Any:
        """Restart the application, unless an update is queued or running."""
        if not server.request_restart_unless_updating():
            return _save_failed(409, _UPDATE_RUNNING, _RESTART_AFTER_UPDATE)
        response.content_type = "application/json"
        return json.dumps({"success": True, "instance": server.instance_id})

    def _power_station(action: str) -> Any:
        refusal = server.power_station(action)
        if refusal is not None:
            return _save_failed(409, refusal.error, refusal.action)
        response.content_type = "application/json"
        return json.dumps({"success": True, "instance": server.instance_id})

    @app.post("/api/station/restart")
    def api_station_restart() -> Any:
        """Restart the station's computer."""
        return _power_station(station_power.RESTART)

    @app.post("/api/station/shutdown")
    def api_station_shutdown() -> Any:
        """Shut down the station's computer."""
        return _power_station(station_power.SHUTDOWN)

    @app.get("/api/peers")
    def api_peers() -> Any:
        """Return list of discovered peers."""
        response.content_type = "application/json"
        peers = server.get_peers()
        local = server.get_local_peer_info()
        return json.dumps(
            {
                "local": {
                    "name": local.name,
                    "ip": local.ip,
                    "port": local.web_port,
                    "version": local.version,
                },
                "peers": [
                    {
                        "name": p.name,
                        "ip": p.ip,
                        "port": p.web_port,
                        "version": p.version,
                        "online": p.is_online,
                    }
                    for p in peers
                ],
            }
        )

    @app.get("/api/config")
    def api_get_config() -> Any:
        """Return full config as JSON."""
        response.content_type = "application/json"
        cfg = _request_scoped_config()
        return json.dumps(_config_dict_redacted(cfg))

    # --- Config Export / Import (before wildcard <section> routes) ---

    @app.get("/api/config/export")
    def api_export_config() -> Any:
        """Export the full config as a downloadable ``.ofsettings`` file.

        The payload is still JSON (content-type ``application/json``); only
        the download filename uses the custom extension so exported settings
        are recognisable and round-trip through the import picker, which
        accepts ``.ofsettings`` and the earlier ``.openfollowsettings``. The
        filename is the sanitised system name plus the extension.
        ``psn_system_name`` is guaranteed non-empty (``AppConfig``
        post-init falls back to the default) and the sanitiser maps each
        disallowed character to ``-`` rather than dropping it, so
        ``safe_name`` is never empty (no bare ``.ofsettings``).
        """
        cfg = _config_for_save(server)
        safe_name = _safe_content_disposition_name(cfg.psn_system_name)
        response.content_type = "application/json"
        response.set_header(
            "Content-Disposition",
            f'attachment; filename="{safe_name}.ofsettings"',
        )
        return json.dumps(_config_dict_redacted(cfg), indent=2)

    def _record_push(station: str, what: str, backup: dict[str, str]) -> None:
        server.pushed_settings.record(station, _client_address(), what, backup.get("backup_error", ""))

    @app.get("/api/pushed-settings")
    def api_pushed_settings() -> Any:
        """Settings other stations pushed here since the warning was last removed, newest first."""
        response.content_type = "application/json"
        pushes, earlier = server.pushed_settings.snapshot()
        return json.dumps(
            {
                "pushes": [
                    {
                        "id": push.id,
                        "time": time.strftime("%H:%M", time.localtime(push.at)),
                        "station": push.station,
                        "address": push.address,
                        "what": push.what,
                        "backup_error": push.backup_error,
                    }
                    for push in pushes
                ],
                "earlier": earlier,
                "run": server.pushed_settings.run,
                # Read after the list, so it never counts fewer pushes than the list holds.
                "received": server.pushed_settings.received,
            }
        )

    @app.post("/api/pushed-settings/remove")
    def api_pushed_settings_remove() -> Any:
        """Remove the warning for every push up to ``upto``, the newest one the page showed.

        ``run`` is the one the page read it from: a removal from before a restart is refused.
        """
        response.content_type = "application/json"
        data = _load_json_body()
        upto = data.get("upto") if isinstance(data, dict) else None
        if isinstance(upto, bool) or not isinstance(upto, int):
            response.status = 400
            return json.dumps({"error": "The request named no push."})
        if data.get("run") != server.pushed_settings.run:
            response.status = 409
            return json.dumps({"error": "OpenFollow restarted since the warning was shown."})
        server.pushed_settings.remove(upto)
        return json.dumps({"success": True})

    def _import_base(*, may_replace: bool) -> tuple[AppConfig, bool]:
        """The config an import builds on, and whether it replaces a file that does not read.

        Only an Import from a file replaces one, keeping the device identity of the file's last
        whole read (else the backup's). An empty file is restored by a restart instead.
        """
        try:
            return _config_for_save(server), False
        except ConfigFileEmptyError:
            raise
        except ConfigFileUnreadableError:
            if not may_replace:
                raise
            return _last_whole_config(server), True

    @app.post("/api/config/import")
    def api_import_config() -> Any:
        """Import a config from JSON, preserving this station's identity.

        Every section in the imported payload applies live via the
        hot-reload path.
        """
        response.content_type = "application/json"

        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})

        pushed_by = _pushed_by()
        # Read before the archive: a refused import leaves none.
        base, replacing = _import_base(may_replace=pushed_by is None)
        backup = _backup_before(
            server.config_path, "import" if pushed_by is None else "push", base if replacing else None
        )
        with _config_write_lock:
            current, replacing = _import_base(may_replace=pushed_by is None)
            # Per-marker move speeds are device-local + runtime-authoritative:
            # preserve THIS station's live speeds and ignore any that rode along in
            # the imported payload. Overlay them onto ``current`` so the deepcopy
            # inside ``_apply_import_data`` carries them through (nothing in the
            # section applies touches ``marker_move_speeds``, so the imported value
            # is dropped either way – this keeps the live value, not the stale disk one).
            speeds = server.get_marker_move_speeds()
            if speeds:
                current.marker_move_speeds = dict(speeds)
            if pushed_by is None:
                full_cfg = _apply_import_data(current, data)
            else:
                full_cfg = _apply_import_data(current, _without_station_name(data), pushed=True)
            save_config(full_cfg, server.config_path, replace_unreadable=replacing)
        if pushed_by is not None:
            _record_push(pushed_by, "every shared setting", backup)
        return json.dumps({"success": True, **backup})

    @app.post("/api/config/reset")
    def api_reset_config() -> Any:
        """Replace the whole config with defaults, keeping device identity,
        then restart.

        Registered before the ``/api/config/<section>`` wildcard so ``reset``
        is not read as a section name.

        **The restart is part of the operation, not a convenience.** A section
        save only ever writes fields the hot-reload dispatcher applies, so it
        can finish live; a whole-config reset also touches fields it does not:
        ``network.backend`` takes effect at startup by design, the
        update / time-sync group is read off ``app._config`` and never
        reassigned, and ``marker_move_speeds`` is deliberately
        runtime-authoritative. Left running, the station keeps acting on their
        pre-reset values, and the next move-speed change writes every old speed
        back over the reset. So the reset would silently, partially undo itself.
        """
        after_update = "Restore defaults once it has finished."
        if server.is_update_busy():
            return _save_failed(409, _UPDATE_RUNNING, after_update)
        _config_for_save(server)  # before the archive: a refused reset leaves none
        backup = _backup_before(server.config_path, "defaults")

        renamed: dict[str, str] = {}

        def write_defaults() -> None:
            with _config_write_lock:
                current = _config_for_save(server)
                fresh = reset_config_to_defaults(current)
                save_config(fresh, server.config_path)
                renamed.update(_renamed(current.psn_system_name, fresh.psn_system_name))

        # Checked again with the write: an update queued during the backup leaves the settings as they are.
        if not server.restart_after(write_defaults):
            return _save_failed(409, _UPDATE_RUNNING, after_update)
        response.content_type = "application/json"
        restart = {"needs_restart": True, "restarting": True, "instance": server.instance_id}
        return json.dumps({"success": True, **restart, **backup, **renamed})

    @app.get("/api/config/backups")
    def api_config_backups() -> Any:
        """This station's settings backups, newest first: names, kinds, versions and times only."""
        try:
            rows = config_restore.list_backups(server.config_path, openfollow.__version__)
        except config_restore.BackupsUnreadableError as exc:
            logger.warning("Settings backups not listed: %s", exc)
            return _save_failed(500, _BACKUPS_UNREADABLE, "Details in Logs.")
        response.content_type = "application/json"
        return json.dumps({"backups": [row.as_json() for row in rows]})

    @app.post("/api/config/backups/restore")
    def api_config_backups_restore() -> Any:
        """Restore one of this station's own settings backups, keeping its identity, then restart.

        The name is matched against the listing, never joined into a path. The
        archive is read whole and checked before the backup of the current
        settings is made, so a refused restore leaves nothing behind.
        """
        data = _load_json_body()
        name = data.get("name") if isinstance(data, dict) else None
        if not isinstance(name, str) or not name:
            return _save_failed(400, "The request named no backup.")
        # One at a time, recovery to commit: another's recovery would take this one's staged copies.
        with _one_restore() as alone:
            if not alone or restore_hold.is_held(server.config_path):
                return _save_failed(409, *_ANOTHER_RESTORE)
            after_update = "Restore the backup once it has finished."
            if server.is_update_busy():
                return _save_failed(409, _UPDATE_RUNNING, after_update)
            base, replacing = _import_base(may_replace=True)
            catalog_path = Path(_resolve_marker_catalog_path(server.config_path, base.markers_catalog_path))
            # A committed one is finished only by a start, never under a running station: this one's failed.
            if (Path(server.config_path).parent / config_restore.JOURNAL).exists():
                return _save_failed(409, "An earlier restore could not be finished.", "Details in Logs.")
            config_restore.recover_interrupted_restore(Path(server.config_path))
            try:
                found = config_restore.find_backup(server.config_path, name, openfollow.__version__)
            except config_restore.BackupsUnreadableError as exc:
                logger.warning("Settings backup not restored: %s", exc)
                return _save_failed(500, _BACKUPS_UNREADABLE, "Details in Logs.")
            if found is None:
                return _save_failed(404, "This backup is no longer on the station.", "Reload the page.")
            if found.newer:
                return _save_failed(
                    409,
                    f"This backup was made by OpenFollow {config_restore.shown_version(found.version)}, which is "
                    f"newer than this station ({config_restore.shown_version(openfollow.__version__)}).",
                    "Update the station first.",
                )
            try:
                contents = config_restore.read_backup(found.path)
                restored = config_restore.load_backup_config(contents)
            except config_restore.BackupDamagedError as exc:
                logger.warning("Settings backup %s not restored: %s", found.name, exc)
                return _save_failed(422, "This backup could not be read.", "Choose another one.")

            backup = _backup_before(server.config_path, "restore", base if replacing else None)
            try:
                staged = config_restore.stage_restore(contents, catalog_path, Path(server.config_path))
            except OSError as exc:
                return _restore_not_written(found.name, exc)

            not_restored: list[str] = []

            def write_backup() -> None:
                with _config_write_lock, restore_hold.GATE:
                    current, replacing_now = _import_base(may_replace=True)
                    stage_config(
                        restored_from_backup(restored, current),
                        server.config_path,
                        staged.config_slot(),
                        replace_unreadable=replacing_now,
                    )
                    # Renames only. Past the config every restored part is held, nothing raises and the
                    # restart follows: a part that fails stays as it is.
                    not_restored.extend(staged.commit())

            try:
                # Checked again with the write: an update queued during the backup leaves the settings as they are.
                restarting = server.restart_after(write_backup)
            except (ConfigFileUnreadableError, restore_hold.HeldForRestartError):
                raise  # answered by the route plugin, as every other write
            except OSError as exc:
                return _restore_not_written(found.name, exc)
            finally:
                staged.discard()
            if not restarting:
                return _save_failed(409, _UPDATE_RUNNING, after_update)
            restart = {"needs_restart": True, "restarting": True, "instance": server.instance_id, **backup}
            if not_restored:
                logger.warning(
                    "Restored settings backup %s without %s; restarting", found.name, ", ".join(not_restored)
                )
                return _save_failed(
                    500,
                    f"{_sentence(_and(_RESTORED_PART_WORDS[part] for part in not_restored))} could not be written.",
                    "OpenFollow is restarting with the rest of the backup.",
                    **restart,
                )
            logger.info("Restored settings backup %s; restarting", found.name)
            response.content_type = "application/json"
            return json.dumps({"success": True, **restart})

    @app.post("/api/config/broadcast-all")
    def api_broadcast_all() -> Any:
        """Broadcast full config to all peers via their import endpoint."""
        response.content_type = "application/json"
        cfg = _config_for_save(server)
        # web_pin/web_port are device-local and stripped on receive; also drop
        # the PIN here so the credential never travels in the broadcast body
        # (peer auth still carries it in the signed header via ``pin=``).
        # OSC destinations / transmitters / zones export via file but are never
        # real-time shared – strip them from the broadcast body. Each peer keeps
        # its own station name.
        cfg_data = _without_station_name(_strip_broadcast_excluded(_config_dict_redacted(cfg)))
        peers = server.get_peers()
        pin = cfg.web_pin
        results = _broadcast_to_peers(
            peers,
            lambda peer: _send_config_import_to_peer(
                peer.ip,
                peer.web_port,
                cfg_data,
                pin=pin,
                expected_port=server.display_port,
                sender=cfg.psn_system_name,
            ),
            overall_timeout=_BROADCAST_IMPORT_TIMEOUT_S,
        )
        return json.dumps(
            {
                "success": True,
                "peer_results": results,
            }
        )

    # --- Per-section JSON API (wildcard routes) ---

    @app.get("/api/config/<section>")
    def api_get_section(section: str) -> Any:
        """Return a config section as JSON."""
        response.content_type = "application/json"
        cfg = _request_scoped_config()
        data = get_section_data(cfg, section)
        if data is None:
            response.status = 404
            return json.dumps({"error": "Unknown section"})
        return json.dumps(data)

    @app.post("/api/config/<section>")
    def api_update_section(section: str) -> Any:
        """Update a config section from JSON.

        Strips device-local fields before apply: this endpoint receives peer
        broadcasts (and any external API client), neither of which should
        overwrite this device's ``psn_source_iface`` pin. The local
        ``/section/psn`` form save uses a different route.
        """
        response.content_type = "application/json"

        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})

        pushed_by = _pushed_by()
        scrubbed = strip_device_local_fields(section, data)
        if section == "camera" and pushed_by is None and "calibration_time" in scrubbed:
            scrubbed.setdefault("calibration_source", _shown_source_text(server))
        backup: dict[str, str] = {}
        if pushed_by is not None:
            scrubbed = _without_station_name(scrubbed)
            # Carrying nothing this station shares (a device-local section, a name alone), it is no push.
            if not scrubbed:
                pushed_by = None
        if pushed_by is not None:
            # A known section before archiving, and the archive before the lock.
            if not apply_section_data(_config_for_save(server), section, scrubbed):
                response.status = 404
                return json.dumps({"error": "Unknown section"})
            backup = _backup_before(server.config_path, "push")

        with _config_write_lock:
            # A peer-broadcast / external-API receive: no live-speed overlay. Section
            # applies never touch top-level ``marker_move_speeds`` (device-local,
            # runtime-authoritative), and Part 0 keeps the ensuing reload from
            # clobbering the live dict, so a plain disk load is correct here.
            cfg = _config_for_save(server)
            if not apply_section_data(cfg, section, scrubbed):
                response.status = 404
                return json.dumps({"error": "Unknown section"})
            save_config(cfg, server.config_path)
        if pushed_by is not None:
            _record_push(pushed_by, _section_label(section), backup)
        return json.dumps({"success": True, **backup})

    @app.post("/api/config/<section>/broadcast")
    def api_broadcast_section(section: str) -> Any:
        """Broadcast a config section to all peers.

        The peer-forward payload is scrubbed of device-local fields
        (``psn_source_iface``) so one box's interface pin is never copied to
        other devices. Local-apply uses the UNSCRUBBED payload (the
        broadcaster IS saving their own PSN form). The peer-receive endpoint
        also filters as defence-in-depth against out-of-date senders.
        """
        response.content_type = "application/json"

        # OSC destinations / transmitters / zones travel via the config file
        # only – never real-time to peers. Refuse a crafted section-broadcast.
        if section in _BROADCAST_EXCLUDED_SECTIONS:
            response.status = 403
            return json.dumps({"error": "Section is not shareable between stations"})

        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})

        with _config_write_lock:
            # Local apply is an operator saving their own form, so overlay the
            # live per-marker speeds like the other section-save flows.
            cfg = _load_config_for_edit()
            pin_was = cfg.web_pin
            if section == "camera":
                # The Camera tab only shows the camera: send the saved one, calibration included, as one copy.
                data = asdict(cfg.camera)
            else:
                data = _changed_fields(data)
                # Typed in the page's units, stored in metres like a form save.
                _normalize_unit_fields(section, data, cfg)
            if not apply_section_data(cfg, section, data):
                response.status = 404
                return json.dumps({"error": "Unknown section"})
            save_config(cfg, server.config_path)
            if section == "grid":
                # The peers get what was saved, not what was typed.
                data = asdict(cfg.grid)

        peers = server.get_peers()
        pin = cfg.web_pin
        _stay_logged_in(pin, pin_was)
        peer_data = _without_station_name(strip_device_local_fields(section, data))
        results = _broadcast_to_peers(
            peers,
            lambda peer: _send_config_to_peer(
                peer.ip,
                peer.web_port,
                section,
                peer_data,
                pin=pin,
                expected_port=server.display_port,
                sender=cfg.psn_system_name,
            ),
            overall_timeout=_BROADCAST_SECTION_TIMEOUT_S,
        )

        return json.dumps(
            {
                "success": True,
                "local_updated": True,
                "peer_results": results,
            }
        )

    # -- Trigger zone CRUD API ----------------------------------------

    @app.get("/api/zones")
    def api_list_zones() -> Any:
        """Return zones + live occupancy + marker positions for the editor."""
        response.content_type = "application/json"
        cfg = _request_scoped_config()
        tz = cfg.trigger_zones
        states = {idx: (occ, count) for idx, occ, count in server.get_zone_states()}
        destination_ids = {dest.id for dest in cfg.osc_destinations.destinations}
        heights_on = cfg.ui.feature_on("zone_heights")
        zones_out = []
        for idx, z in enumerate(tz.zones):
            occ, count = states.get(idx, (False, 0))
            # Per-zone live state. The provider hook is None when the engine
            # isn't running yet (headless tests, startup race) – fall back to
            # a zero-state dict so the panel always has predictable shape.
            diag = (
                server.get_zone_diagnostics(idx)
                if hasattr(
                    server,
                    "get_zone_diagnostics",
                )
                else None
            )
            if diag is None:
                diag = {
                    "is_occupied": occ,
                    "count": count,
                    "occupants": [],
                    "last_event_time": 0.0,
                    "last_event_address": "",
                }
            zones_out.append(
                {
                    "index": idx,
                    "id": z.id,
                    "name": z.name,
                    "color": z.color,
                    "trigger_source": z.trigger_source,
                    "triggered_by": list(z.triggered_by),
                    "vertices": z.vertices,
                    "osc_address_first_entry": z.osc_address_first_entry,
                    "osc_address_additional_entry": z.osc_address_additional_entry,
                    "osc_address_partial_exit": z.osc_address_partial_exit,
                    "osc_address_final_exit": z.osc_address_final_exit,
                    "destination_id": z.destination_id,
                    "send_osc": z.send_osc,
                    "z_offset": z.z_offset,
                    "raise_markers": z.raise_markers,
                    "height_transition_s": z.height_transition_s,
                    "is_occupied": occ,
                    "occupant_count": count,
                    "diagnostics": diag,
                    "faults": [asdict(fault) for fault in zone_faults(z, destination_ids, heights_on=heights_on)],
                    "usage": zone_usage(z, osc_on=tz.enabled, heights_on=heights_on),
                    "in_use": zone_in_use(z, heights_on=heights_on),
                }
            )
        return json.dumps(
            {
                "globals": {
                    "enabled": tz.enabled,
                    "show_overlay": tz.show_overlay,
                    "highlight_occupied": tz.highlight_occupied,
                    "eval_fps": tz.eval_fps,
                    "debounce_ms": tz.debounce_ms,
                    "hysteresis": tz.hysteresis,
                },
                "grid": {
                    "width": cfg.grid.width,
                    "depth": cfg.grid.depth,
                    "spacing": cfg.grid.spacing,
                    "x_offset": cfg.grid.x_offset,
                    "y_offset": cfg.grid.y_offset,
                    "z_offset": cfg.grid.z_offset,
                },
                "camera": _camera_for_client(cfg),
                "zones": zones_out,
                "markers": [{"id": marker_id, "x": x, "y": y} for marker_id, x, y in server.get_marker_positions()],
                # Shared destinations travel with the poll so the editor's
                # dropdown follows add/rename/delete without a full reload.
                "destinations": osc_destinations_client_list(cfg),
            }
        )

    @app.post("/api/zones")
    def api_create_zone() -> Any:
        """Append a new zone from JSON body."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})
        with _config_write_lock:
            cfg = _config_for_save(server)
            zone = TriggerZoneConfig(id=_new_uuid_hex())
            _apply_zone_fields(zone, data)
            cfg.trigger_zones.zones.append(zone)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "index": len(cfg.trigger_zones.zones) - 1, "id": zone.id})

    @app.put("/api/zones/<index:int>")
    def api_update_zone(index: int) -> Any:
        """Replace fields on zone at ``index`` from JSON body."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})
        with _config_write_lock:
            cfg = _config_for_save(server)
            zones = cfg.trigger_zones.zones
            at = _entry_position(zones, index)
            if at is None:
                return _entry_gone("zone")
            _apply_zone_fields(zones[at], data, partial=True)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    # Clone a zone in place: the clone is appended at the end of the list
    # and its ``name`` gets a ``" (copy)"`` suffix.
    @app.post("/api/zones/<index:int>/duplicate")
    def api_duplicate_zone(index: int) -> Any:
        response.content_type = "application/json"
        with _config_write_lock:
            cfg = _config_for_save(server)
            zones = cfg.trigger_zones.zones
            at = _entry_position(zones, index)
            if at is None:
                return _entry_gone("zone")
            src = zones[at]
            clone = copy.deepcopy(src)
            clone.id = _new_uuid_hex()
            clone.name = (src.name + " (copy)") if src.name else "(copy)"
            zones.append(clone)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "index": len(zones) - 1, "id": clone.id})

    # Test send. ``which`` picks one of the four zone OSC fields and
    # forwards it through the shared ``OscService.send`` path the engine
    # uses for real transitions. Empty / unconfigured fields return a
    # ``skipped`` response (mirrors the engine's "no address ⇒ no send").
    _ZONE_TEST_FIELDS = {
        "first": "osc_address_first_entry",
        "additional": "osc_address_additional_entry",
        "partial": "osc_address_partial_exit",
        "final": "osc_address_final_exit",
    }

    @app.post("/api/zones/<index:int>/test_send")
    def api_zone_test_send(index: int) -> Any:
        response.content_type = "application/json"
        which = (request.query.get("which", "") or "").strip()
        if which not in _ZONE_TEST_FIELDS:
            response.status = 400
            return json.dumps(
                {
                    "error": "which must be one of: first, additional, partial, final",
                }
            )
        if request.query.get("id"):
            at = _entry_position(_request_scoped_config().trigger_zones.zones, index)
            if at is None:
                return _entry_gone("zone")
            index = at
        result = server.trigger_zone_test_send(index, which)
        if not result:
            response.status = 503
            return json.dumps(
                {
                    "error": "Zone engine not running – cannot send test message",
                }
            )
        # The provider returns ``{"error": "..."}`` for out-of-range index
        # and unclosed-quote input; both need a 4xx, not 200. Out-of-range
        # index → 404; any other ``error`` is a payload-shape problem → 400.
        # ``success`` and ``skipped`` stay 200.
        if "error" in result:
            err = result["error"]
            if "out of range" in err.lower():
                response.status = 404
            else:
                response.status = 400
        return json.dumps(result)

    @app.delete("/api/zones/<index:int>")
    def api_delete_zone(index: int) -> Any:
        """Remove zone at ``index``."""
        response.content_type = "application/json"
        with _config_write_lock:
            cfg = _config_for_save(server)
            zones = cfg.trigger_zones.zones
            at = _entry_position(zones, index)
            if at is None:
                return _entry_gone("zone")
            del zones[at]
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    # -- Detection mask CRUD API --------------------------------------
    # Registered before the wildcard ``/api/config/<section>`` routes so the
    # specific paths win. Masks live on ``detection.masks``; saving triggers
    # the hot-reload watcher, which stages the new DetectionConfig to the
    # detector worker (no restart – masks are a live on→on detection change).

    @app.get("/api/detection/masks")
    def api_list_detection_masks() -> Any:
        """Return the detection masks for the editor (normalised 0-1 coords)."""
        response.content_type = "application/json"
        cfg = _request_scoped_config()
        masks_out = [
            {"index": idx, "id": m.id, "name": m.name, "vertices": m.vertices, "enabled": m.enabled}
            for idx, m in enumerate(cfg.detection.masks)
        ]
        return json.dumps({"masks": masks_out, "masks_enabled": cfg.detection.masks_enabled})

    @app.post("/api/detection/masks/enabled")
    def api_set_detection_masks_enabled() -> Any:
        """Set the master switch that gates whether masks confine detection."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})
        with _config_write_lock:
            cfg = _config_for_save(server)
            cfg.detection.masks_enabled = _as_bool(data.get("enabled"), cfg.detection.masks_enabled)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "masks_enabled": cfg.detection.masks_enabled})

    @app.post("/api/detection/masks")
    def api_create_detection_mask() -> Any:
        """Append a new detection mask from JSON body."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})
        with _config_write_lock:
            cfg = _config_for_save(server)
            mask = DetectionMaskConfig(id=_new_uuid_hex())
            _apply_mask_fields(mask, data)
            cfg.detection.masks.append(mask)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True, "index": len(cfg.detection.masks) - 1, "id": mask.id})

    @app.put("/api/detection/masks/<index:int>")
    def api_update_detection_mask(index: int) -> Any:
        """Replace fields on the mask at ``index`` from JSON body."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "Expected a JSON object"})
        with _config_write_lock:
            cfg = _config_for_save(server)
            masks = cfg.detection.masks
            at = _entry_position(masks, index)
            if at is None:
                return _entry_gone("mask")
            _apply_mask_fields(masks[at], data)
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    @app.delete("/api/detection/masks/<index:int>")
    def api_delete_detection_mask(index: int) -> Any:
        """Remove the mask at ``index``."""
        response.content_type = "application/json"
        with _config_write_lock:
            cfg = _config_for_save(server)
            masks = cfg.detection.masks
            at = _entry_position(masks, index)
            if at is None:
                return _entry_gone("mask")
            del masks[at]
            save_config(cfg, server.config_path)
        return json.dumps({"success": True})

    # -- Wizard routes -------------------------------------------------

    @app.get("/wizard")
    def wizard_page() -> Any:
        """Setup wizard page."""
        config = _request_scoped_config()
        input_data = _build_input_template_data(config, server.get_runtime_stats().get("video"))
        # Footer "Update available" flag: an update is most often discovered
        # while the operator is still in the Setup Wizard.
        return template(
            "wizard", config=config, **input_data, **_page_update_context(server), **_page_host_context(config, server)
        )

    @app.get("/api/video/snapshot/full")
    def api_video_snapshot_full() -> Any:
        """Return a full-resolution JPEG snapshot for the wizard, with the orientation it was taken in."""
        jpeg, orientation = server.get_oriented_snapshot()
        if jpeg is None:
            abort(503, "No snapshot available")
        if orientation:
            response.set_header("X-Picture-Orientation", orientation)
        response.content_type = "image/jpeg"
        response.set_header("Cache-Control", "no-store")
        return jpeg

    @app.post("/api/wizard/gallery-snapshot")
    def api_wizard_gallery_snapshot() -> Any:
        """Keep the snapshot a finished wizard calibrated on in the Media Gallery, with the camera and grid saved."""
        from openfollow.video import media_store

        response.content_type = "application/json"
        try:
            total = int(request.environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            total = 0
        if request.content_type.split(";")[0].strip().lower() != "image/jpeg":
            response.status = 400
            return json.dumps({"error": "The body must be an image/jpeg snapshot."})
        if not 0 < total <= media_store.MAX_IMAGE_UPLOAD_BYTES:
            response.status = 400
            limit_mb = media_store.MAX_IMAGE_UPLOAD_BYTES // media_store.BYTES_PER_MB
            return json.dumps({"error": f"The snapshot must hold 1 byte to {limit_mb} MB."})
        # The camera's calibration time the wizard saved: settings saved since are not this picture's.
        saved_at = CameraConfig(calibration_time=request.query.get("calibration_time") or "").calibration_time
        if not saved_at:
            response.status = 400
            return json.dumps({"error": "calibration_time must be the time the camera was saved with."})
        staged = f"/tmp/openfollow-wizard-{secrets.token_hex(8)}"  # nosec B108 - device-local staging
        try:
            with _config_write_lock:
                cfg = _config_for_save(server)
            if cfg.video_source_type == MEDIA_GALLERY:
                logger.info("Setup Wizard snapshot not kept: the video source is the Media Gallery")
                return json.dumps({"saved": False, "reason": "gallery_source"})
            if cfg.camera.calibration_time != saved_at:
                logger.info("Setup Wizard snapshot not kept: the camera was saved again since")
                return json.dumps({"saved": False, "reason": "superseded"})
            try:
                _stream_to_file(request.environ["wsgi.input"], staged, total)
            except RuntimeError as exc:  # the page left before the picture arrived
                logger.warning("Setup Wizard snapshot not kept in the Media Gallery: %s", exc)
                return json.dumps({"saved": False, "error": str(exc)})
            if not media_store.is_jpeg(Path(staged)):
                response.status = 400
                return json.dumps({"error": "The snapshot is not a JPEG."})
            settings = _wizard_snapshot_settings(cfg)
            item = media_store.save_wizard_snapshot(
                Path(staged),
                settings,
                keep=lambda: _config_for_save(server).testpattern_selected_media,
                keep_guard=_config_write_lock,
            )
        except media_store.MediaStoreError as exc:
            logger.warning("Setup Wizard snapshot not kept in the Media Gallery: %s", exc.message)
            return json.dumps({"saved": False, "error": exc.message})
        except HTTPResponse:  # the station's own answer, e.g. 408 for a body that stopped arriving
            raise
        except Exception:
            logger.exception("Setup Wizard snapshot not kept in the Media Gallery")
            return json.dumps({"saved": False, "error": "The snapshot could not be stored."})
        finally:
            _discard_staged(staged)
        return json.dumps({"saved": True, "media_id": item.media_id})

    solve_turns = _WizardSolveTurns()

    @app.post("/api/wizard/solve")
    def api_wizard_solve() -> Any:
        """The camera from the Setup Wizard's marks: Simple's four corners or Advanced's points."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})

        try:
            if not isinstance(data, dict):
                raise TypeError("the body must be a JSON object")
            # Recorded before the rest is read: a newer body refused as malformed still supersedes.
            stale = solve_turns.turn(data)
            img_w, img_h = _json_canvas(data)
            mode = data.get("mode")
            if mode not in CALIBRATION_MODES:
                raise ValueError("mode must be simple or advanced")
            hint = data.get("hint")
            if hint is not None:
                if not isinstance(hint, list) or len(hint) != 3:
                    raise ValueError("hint must be [x, y, z]")
                hint = [_json_number(v, "hint") for v in hint]
                if any(abs(v) > MARK_REACH_M for v in hint):
                    raise ValueError(f"hint must be within {MARK_REACH_M:g} m of the origin")
            saved_fov = _json_number(data.get("saved_fov", 60.0), "saved_fov")
            if not 1.0 <= saved_fov <= 179.0:
                raise ValueError("saved_fov must be between 1 and 179")
            height = data.get("camera_height")
            if height is not None:
                height = _json_number(height, "camera_height")
                if abs(height) > MARK_REACH_M:
                    raise ValueError(f"camera_height must be within {MARK_REACH_M:g} m of the origin")
            marks = _wizard_marks(data.get("marks"), img_w, img_h, mode)
            lens = _wizard_lens_coeffs(data.get("camera"))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})
        if stale is not None and stale():
            response.status = 409
            return _SUPERSEDED

        import numpy as np

        from openfollow.scene.calibration_points import (
            Mark,
            SolveSuperseded,
            plausibility,
            solve_marks,
            suggested_floor,
        )
        from openfollow.scene.solver import apply_overlay_distortion, invert_overlay_distortion

        need = []
        if mode == "advanced" and hint is None:
            need.append("the camera position")
        known = sum(1 for m, _ in marks if m.kind == "known")
        if mode == "advanced" and known < 2:
            need.append(f"{2 - known} more known point" + ("" if known == 1 else "s"))
        pinned = sum(1 for _, pin in marks if pin is not None)
        if pinned < 4:
            need.append(f"{4 - pinned} more pinned point" + ("" if pinned == 3 else "s"))
        if need:
            response.status = 422
            return json.dumps({"error": "The camera cannot be calculated yet.", "need": need})

        # The pins were placed on the distorted snapshot; the solve is pinhole.
        raw_pins = {m.id: pin for m, pin in marks if pin is not None}
        ids = list(raw_pins)
        flat = invert_overlay_distortion(np.array([raw_pins[i] for i in ids], dtype=np.float64), img_w, img_h, *lens)
        undistorted = {i: (float(p[0]), float(p[1])) for i, p in zip(ids, flat, strict=True)}
        solve_input = [
            Mark(
                id=m.id,
                kind="known" if m.kind == "known" else "triangulated",
                z=m.z,
                position=(m.x, m.y) if m.kind == "known" else None,
                from_a=m.from_a,
                from_b=m.from_b,
                distance_a=m.distance_a,
                distance_b=m.distance_b,
                pin=undistorted.get(m.id),
            )
            for m, _ in marks
        ]
        try:
            accuracy = _request_scoped_config().camera.calibration_point_accuracy_mm
            solved = solve_marks(
                solve_input, img_w, img_h, hint, saved_fov, stale=stale, height=height, point_accuracy_mm=accuracy
            )
        except SolveSuperseded:
            response.status = 409
            return _SUPERSEDED
        answers = []
        errors: dict[int, float] = {}
        for fit in solved.marks:
            seen = None
            if fit.seen is not None:
                seen = apply_overlay_distortion(np.array([fit.seen]), img_w, img_h, *lens)[0].tolist()
                if fit.id in raw_pins:
                    errors[fit.id] = math.dist(seen, raw_pins[fit.id])
            answers.append(
                {
                    "id": fit.id,
                    "position": fit.position,
                    "reason": fit.reason,
                    "seen": seen,
                    "error": errors.get(fit.id),
                    "distance_error": fit.distance_error,
                }
            )
        if solved.camera is None:
            response.status = 422
            return json.dumps({"error": solved.error, "marks": answers})
        cam = solved.camera
        floor = suggested_floor(solve_input) if mode == "advanced" else None
        return json.dumps(
            {
                "camera": {
                    "pos_x": cam.pos_x,
                    "pos_y": cam.pos_y,
                    "pos_z": cam.pos_z,
                    "pitch": cam.pitch,
                    "yaw": cam.yaw,
                    "roll": cam.roll,
                    "fov": cam.fov,
                },
                "marks": answers,
                "count": len(errors),
                "largest_error": max(errors.values(), default=0.0),
                "steep": solved.steep,
                "floor": None if floor is None else {"z": floor[0], "ids": list(floor[1])},
                "reasons": plausibility(
                    cam,
                    solved.marks,
                    errors,
                    hint,
                    mode == "advanced",
                    floor_off=solved.floor_off,
                    disagree=solved.disagree,
                ),
            }
        )

    @app.get("/api/wizard/lens/calibrations")
    def api_wizard_lens_calibrations() -> Any:
        """The lens calibrations saved on this station, newest first, centred on the picture in use.

        They are kept with the centre of the uncorrected picture, so a new orientation turns them too.
        """
        response.content_type = "application/json"
        cfg = _request_config(server)
        directory = lens_calibrations.calibrations_dir(server.config_path)
        return json.dumps(
            {
                "calibrations": [
                    {**asdict(c), **dict(zip(("cx", "cy"), _sensor_lens_centre(cfg, c.cx, c.cy), strict=True))}
                    for c in lens_calibrations.list_calibrations(directory)
                ]
            }
        )

    @app.post("/api/wizard/lens/calibrations")
    def api_wizard_lens_save() -> Any:
        """Save the lens on this station under a name; a name already saved, ignoring case, is replaced."""
        response.content_type = "application/json"
        data = _load_json_body()
        if not isinstance(data, dict):
            response.status = 400
            return json.dumps({"error": "the body must be a JSON object"})
        # The size is optional (no snapshot yet), but sent as both sides or neither.
        sized = "width" in data or "height" in data
        width, height = data.get("width"), data.get("height")
        problem = (
            lens_calibrations.name_problem(data.get("name"))
            or lens_calibrations.lens_problem(data.get("k1"), data.get("k2"), data.get("cx"), data.get("cy"))
            or (lens_calibrations.size_problem(width, height) if sized else "")
        )
        if problem:
            response.status = 400
            return json.dumps({"error": problem})
        cfg = _request_config(server)
        cx, cy = _sensor_lens_centre(cfg, float(data["cx"]), float(data["cy"]))
        directory = lens_calibrations.calibrations_dir(server.config_path)
        try:
            saved = lens_calibrations.save_calibration(
                directory,
                data["name"],
                data["k1"],
                data["k2"],
                cx,
                cy,
                openfollow.__version__,
                datetime.now().date(),
                width=width,
                height=height,
            )
        except restore_hold.HeldForRestartError:
            raise  # a restore's restart: the route plugin answers it
        except OSError as exc:
            logger.warning("saving lens calibration failed: %s", exc)
            response.status = 500
            return json.dumps({"error": "The station could not write the file."})
        shown = dict(zip(("cx", "cy"), _sensor_lens_centre(cfg, saved.cx, saved.cy), strict=True))
        return json.dumps({"saved": {**asdict(saved), **shown}})

    @app.post("/api/wizard/lens/snap")
    def api_wizard_lens_snap() -> Any:
        """Place a traced line's five points on the brightness edge the operator meant."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        try:
            img_w, img_h, p0, p1, band, near = _parse_lens_snap_body(data)
        except (KeyError, TypeError, ValueError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})

        from openfollow.scene.edge_snap import snap_line_to_edges

        try:
            points = snap_line_to_edges(p0, p1, band, img_w, img_h, near=near)
        except ValueError as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})
        return json.dumps({"points": [{"x": p.x, "y": p.y, "snapped": p.snapped} for p in points]})

    @app.post("/api/wizard/lens/edges")
    def api_wizard_lens_edges() -> Any:
        """Suggest the snapshot's edges a Lens line could be traced along, from its scaled luma."""
        response.content_type = "application/json"
        # Read before refusing: a refusal that leaves the body unread closes the connection mid-upload.
        data = _load_json_body()
        if not _request_config(server).ui.feature_on("lens_suggestions"):
            return _json_error(403, "Lens line suggestions are switched off on this station.")
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        try:
            img_w, img_h, scale, luma, with_map = _parse_lens_edges_body(data)
        except (KeyError, TypeError, ValueError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})

        from openfollow.scene.edge_chains import candidate_sample_points, find_edge_candidates
        from openfollow.scene.edge_snap import LINE_SAMPLE_FRACTIONS

        found = find_edge_candidates(luma, scale, img_w, img_h)
        candidates = [
            {
                "points": [[x, y] for x, y in c.points],
                "samples": [[x, y] for x, y in candidate_sample_points(c.points, LINE_SAMPLE_FRACTIONS)],
                "length": c.length,
                "strength": c.strength,
                "polarity": c.polarity,
            }
            for c in found.candidates
        ]
        edges = None
        if with_map:
            height, width = found.edge_map.shape
            edges = {"width": width, "height": height, "data": base64.b64encode(found.edge_map.tobytes()).decode()}
        return json.dumps({"candidates": candidates, "edges": edges})

    @app.post("/api/wizard/lens/fit")
    def api_wizard_lens_fit() -> Any:
        """Fit k1 and k2 to the traced lines about the lens centre given (0 when absent); returns the rating and
        each line's predicted curve."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        try:
            if not isinstance(data, dict):
                raise TypeError("body must be an object")
            img_w, img_h = _json_canvas(data)
            raw_lines = data["lines"]
            if not isinstance(raw_lines, list) or not raw_lines:
                raise ValueError("lines must be a non-empty list")
            lines = []
            for line in raw_lines:
                pts = line.get("points") if isinstance(line, dict) else line
                if not isinstance(pts, list):
                    raise ValueError("each line needs a points list")
                lines.append([_json_point(p, "point") for p in pts])
            cx, cy = (_json_number(data[key], key) if key in data else 0.0 for key in ("cx", "cy"))
        except (KeyError, TypeError, ValueError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})

        from openfollow.scene.lens_fit import fit_lens_from_lines, fit_result_to_dict

        try:
            result = fit_lens_from_lines(lines, img_w, img_h, cx=cx, cy=cy)
        except ValueError as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})
        return json.dumps(fit_result_to_dict(result))

    @app.post("/api/wizard/lens/opencv")
    def api_wizard_lens_opencv() -> Any:
        """Convert an OpenCV calibration file's lens for the snapshot; 422 says why the file gives none."""
        response.content_type = "application/json"
        data = _load_json_body()
        if data is None:
            return json.dumps({"error": "Invalid JSON"})
        try:
            text, img_w, img_h, size = _parse_lens_opencv_body(data)
        except (KeyError, TypeError, ValueError) as exc:
            response.status = 400
            return json.dumps({"error": str(exc)})

        from openfollow.scene.opencv_lens import (
            OpenCvLensError,
            OpenCvSizeUnknown,
            fit_opencv_lens,
            parse_opencv_calibration,
        )

        try:
            cal = parse_opencv_calibration(text)
            fit = fit_opencv_lens(cal, img_w, img_h, size)
        except OpenCvSizeUnknown as exc:
            response.status = 422
            return json.dumps({"error": str(exc), "needs_size": True})
        except OpenCvLensError as exc:
            return _json_error(422, str(exc))
        # The calibration describes the camera, so its centre is the uncorrected picture's.
        cx, cy = _sensor_lens_centre(_request_config(server), fit.cx, fit.cy)
        return json.dumps({**asdict(fit), "cx": cx, "cy": cy, "fisheye": cal.fisheye})

    # -- Marker catalog (shared id/name/color + per-station selection) ----

    _register_marker_catalog_routes(app, server)

    # -- Video input plugin routes ----------------------------------

    _register_input_plugin_routes(app, server)
    _register_gallery_routes(app, server)
    _register_path_routes(app, server)
    _register_touch_remote_routes(app, server)
    _register_recording_routes(app, server)
    _register_scene_routes(app, server)
