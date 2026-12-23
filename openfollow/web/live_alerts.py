# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The alert boxes Status & Diagnostics shows, for the section and its announcer.

The boxes are swapped every second, so a ``role="alert"`` inside it would be
inserted, and announced, every second. The boxes carry no role; one announcer
outside the swap speaks their text, and its poll answers 204 while that text
is unchanged. Both read this module, so they cannot say different things.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from openfollow.axes import psn_axes_alert
from openfollow.platform_support import STEP as PLATFORM_STEP
from openfollow.platform_support import PlatformSupport

__all__ = ["DiagnosticsAlerts", "StationAlert", "diagnostics_alerts"]

DETECTION_MISSING_STEP = "Install them from the Person Detection section, then restart."


def _read_out(text: str, action: str) -> str:
    """*text* and its next step as two sentences: a row may be written without a closing stop."""
    if not action:
        return text
    stop = "" if text.endswith((".", "!", "?", "…")) else "."
    return f"{text}{stop} {action}"


@dataclass(frozen=True)
class StationAlert:
    # "error" while it lasts, "caution" once only the since-boot flag is left.
    level: str
    text: str
    step: str = ""


UNDER_VOLTAGE_NOW = StationAlert(
    "error", "Power supply under voltage now.", "Use a 5 V 5 A supply or unplug bus-powered USB devices."
)
THROTTLED_NOW = StationAlert("error", "CPU throttled now: the Pi is too hot.", "Check the fan and airflow.")
UNDER_VOLTAGE_SINCE_BOOT = StationAlert("caution", "Under voltage reported since the station last started.")
THROTTLED_SINCE_BOOT = StationAlert("caution", "CPU throttling reported since the station last started.")


@dataclass(frozen=True)
class DiagnosticsAlerts:
    # The failure sentence (or the element's own wording) and its action.
    video: tuple[str, str] | None
    # One (sentence, action) per output not sending, as the HUD's network rows.
    network: tuple[tuple[str, str], ...]
    # One line per missing controller.
    controllers: tuple[str, ...]
    # The missing-packages line.
    detection: str | None
    # Supply and throttling, errors first.
    power: tuple[StationAlert, ...] = ()
    # A source over the station's limits, and its step.
    video_limits: tuple[str, str] | None = None
    # The unsupported platform's title and its step.
    platform: tuple[str, str] | None = None
    # The kiosk session's fallback: its level, title and step.
    kiosk: StationAlert | None = None
    # Stations on other PSN axes, and the step.
    psn_axes: tuple[str, str] | None = None

    def spoken(self) -> list[str]:
        """Every box's text in page order, as the announcer reads it."""
        out = [_read_out(*self.video)] if self.video is not None else []
        if self.video_limits is not None:
            out.append(" ".join(part for part in self.video_limits if part))
        if self.kiosk is not None:
            out.append(_read_out(self.kiosk.text, self.kiosk.step))
        if self.platform is not None:
            out.append("{}. {}".format(*self.platform))
        out.extend(_read_out(*row) for row in self.network)
        out.extend(self.controllers)
        out.extend(" ".join(part for part in (alert.text, alert.step) if part) for alert in self.power)
        if self.psn_axes is not None:
            out.append(_read_out(*self.psn_axes))
        if self.detection is not None:
            out.append(f"{self.detection} {DETECTION_MISSING_STEP}")
        return out

    def key(self) -> str:
        return hashlib.sha256("\x00".join(self.spoken()).encode("utf-8")).hexdigest()[:12]


def diagnostics_alerts(stats: Mapping[str, Any]) -> DiagnosticsAlerts:
    video = stats.get("video") or {}
    failure = str(video.get("failure") or "none")
    # "unknown" contributes no sentence: it would contradict the element's own wording.
    failure_text = str(video.get("failure_text") or "") if failure not in ("none", "unknown") else ""
    shown = failure_text or str(video.get("error_message") or "")
    video_alert = None
    if shown and not video.get("connected"):
        video_alert = (shown, str(video.get("failure_action") or ""))
    limits = video.get("limits") or {}
    limits_text = str(limits.get("text") or "")
    limits_alert = (limits_text, str(limits.get("action") or "")) if limits_text else None

    network = tuple(
        (str(row.get("text") or ""), str(row.get("action") or ""))
        for row in (stats.get("network") or {}).get("alerts") or []
        if row.get("text")
    )

    controllers = []
    for c in (stats.get("controllers") or {}).get("items") or []:
        if c.get("state") != "missing":
            continue
        line = f"C{int(c.get('controller_index', 0)) + 1} missing"
        if c.get("marker_id") is not None:
            line += f" · marker {c['marker_id']}"
        if c.get("name"):
            line += f" · {c['name']}"
        if c.get("port_label"):
            line += f" ({c['port_label']})"
        controllers.append(line)

    tracking = stats.get("tracking") or {}
    missing = tracking.get("missing_deps") or []
    # ``enabled`` is already off while the Person Detection feature is, so nothing speaks for its box.
    detection = f"Missing packages: {', '.join(missing)}." if missing and tracking.get("enabled") else None
    system = stats.get("system") or {}
    power = system.get("power") or {}
    platform = system.get("platform") or {}
    return DiagnosticsAlerts(
        video=video_alert,
        network=network,
        controllers=tuple(controllers),
        detection=detection,
        power=_power_alerts(power),
        video_limits=limits_alert,
        platform=_platform_alert(platform),
        kiosk=_kiosk_alert(system.get("kiosk_display") or {}),
        psn_axes=psn_axes_alert((stats.get("psn_axes") or {}).get("differing_peers") or []),
    )


def _kiosk_alert(kiosk: Mapping[str, Any]) -> StationAlert | None:
    if not kiosk.get("title"):
        return None
    return StationAlert(str(kiosk.get("level") or "error"), str(kiosk["title"]), str(kiosk.get("step") or ""))


def _platform_alert(platform: Mapping[str, Any]) -> tuple[str, str] | None:
    if not platform.get("warning"):
        return None
    title = PlatformSupport(False, str(platform.get("name") or "")).title
    return title, str(platform.get("step") or PLATFORM_STEP)


def _power_alerts(power: Mapping[str, Any]) -> tuple[StationAlert, ...]:
    under_voltage = bool(power.get("under_voltage"))
    errors: list[StationAlert] = []
    cautions: list[StationAlert] = []
    if under_voltage:
        errors.append(UNDER_VOLTAGE_NOW)
    elif power.get("under_voltage_since_boot"):
        cautions.append(UNDER_VOLTAGE_SINCE_BOOT)
    # An under-voltage caps the CPU too; heat is named only without one.
    if power.get("throttled"):
        if not under_voltage:
            errors.append(THROTTLED_NOW)
    elif power.get("throttled_since_boot"):
        cautions.append(THROTTLED_SINCE_BOOT)
    return (*errors, *cautions)
