# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Human-friendly labels for raw enum tokens shown in the web UI."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from openfollow.configuration import OscDestinationConfig


class FeatureLabel(NamedTuple):
    """A Features table row's title and description, and what stops when the box is switched off."""

    title: str
    description: str
    when_off: str


FEATURE_LABELS: dict[str, FeatureLabel] = {
    "zones": FeatureLabel(
        "Trigger zones",
        "Fires OSC cues when a marker enters or leaves a zone on stage.",
        "zones stop firing and disappear from the Operator Screen.",
    ),
    "midi": FeatureLabel(
        "MIDI",
        "Opens MIDI devices for virtual faders and button bindings.",
        "MIDI devices are closed, so nothing played on them reaches this station.",
    ),
    "psn_input": FeatureLabel(
        "PSN input",
        "Shows the markers other stations send over PSN.",
        "other stations' markers disappear and no longer count for zones.",
    ),
    "otp": FeatureLabel(
        "OTP output",
        "Sends marker positions as OTP, next to PSN.",
        "OTP output stops sending.",
    ),
    "lens_suggestions": FeatureLabel(
        "Lens line suggestions",
        "Suggests straight edges in the Setup Wizard's Lens step, to use or reject.",
        "the Lens step suggests no lines; lines are drawn by hand.",
    ),
    "detection": FeatureLabel(
        "Person detection",
        "Uses a local AI Vision model to detect people on the video stream. "
        "Markers can get magnetically pulled towards these people.",
        "detection stops, and markers are no longer pulled towards people.",
    ),
    "rttrpm": FeatureLabel(
        "RTTrPM output",
        "Sends marker positions as RTTrPM, next to PSN and OTP.",
        "RTTrPM output stops sending.",
    ),
    "paths": FeatureLabel(
        "Paths",
        "Locks a marker to a drawn path, so a stick moves it along the path.",
        "every marker on a path is let go.",
    ),
    "touch_remote": FeatureLabel(
        "Touch remote",
        "Drives a marker from a tablet or phone in the web UI.",
        "every touch remote lets go of its marker, and its launcher disappears.",
    ),
    "zone_heights": FeatureLabel(
        "Zone heights",
        "Draws a zone at a height above the stage, and can raise a marker's Z while it is inside.",
        "zones are drawn on the stage floor again and markers keep their own height.",
    ),
    "output_prediction": FeatureLabel(
        "Output prediction",
        "Sends each marker's position ahead of it by its speed, so slow lights keep up.",
        "every output sends each marker's real position again.",
    ),
    "recording": FeatureLabel(
        "Recording",
        "Records the camera's stream as received, with the marker positions, for download.",
        "a running recording stops; the recordings stay on the station.",
    ),
}

# What a prediction profile does at a reversal, as the Movement form names it.
PREDICTION_REVERSAL_LABELS: dict[str, str] = {
    "glide": "Glide back",
    "marker": "Jump to marker",
    "ahead": "Jump ahead",
}

# Tokens that must keep their canonical casing rather than Title-case.
_ACRONYMS: dict[str, str] = {
    "midi": "MIDI",
    "osc": "OSC",
    "psn": "PSN",
    "cc": "CC",
    "rtsp": "RTSP",
    "ip": "IP",
    "url": "URL",
    "id": "ID",
    "udp": "UDP",
    "tcp": "TCP",
    "slip": "SLIP",
}

# Whole-token rewrites that aren't just a casing change
_WORDS: dict[str, str] = {
    "dpad": "D-Pad",
    "hud": "Operator Screen",  # on-device overlay label
    "lb": "Left Bumper",  # gamepad button
    "rb": "Right Bumper",
    "lt": "Left Trigger",
    "rt": "Right Trigger",
}

# Whole-value overrides, checked before the per-word pass.
_OVERRIDES: dict[str, str] = {
    "": "",
}


def pretty_label(value: object) -> str:
    """Return a human-friendly label for a raw enum token."""
    text = "" if value is None else str(value)
    if text in _OVERRIDES:
        return _OVERRIDES[text]
    words = text.replace("_", " ").replace("-", " ").split()
    out: list[str] = []
    for word in words:
        low = word.lower()
        if low in _ACRONYMS:
            out.append(_ACRONYMS[low])
        elif low in _WORDS:
            out.append(_WORDS[low])
        else:
            out.append(word[:1].upper() + word[1:].lower())
    return " ".join(out)


def video_signal_label(connected: bool, failure: str) -> str:
    """Label the Video panel's signal state by what went wrong.

    An unrecognised token degrades to the plain state rather than raising: a
    stats payload from a newer build must not take the panel down.
    """
    from openfollow.video.failure import VideoFailure, failure_chip

    if connected:
        return "Connected"
    try:
        classified = VideoFailure(failure)
    except ValueError:
        return "Disconnected"
    if classified in (VideoFailure.NONE, VideoFailure.UNKNOWN):
        return "Disconnected"
    return failure_chip(classified)


def video_error_token(failure_text: str, error_message: str, action: str) -> str:
    """Identify the failure box by what it actually displays.

    ``hx-preserve`` keys on this id. Hashing text the box hides (the pipeline's
    own wording, shown only when there is no classification) re-inserts the node
    on changes nobody sees, re-announcing the alert; omitting the action leaves
    stale text when only the advice changes.
    """
    import hashlib

    shown = (failure_text or error_message) + "\x00" + action
    return hashlib.sha256(shown.encode("utf-8")).hexdigest()[:12]


def clock_source_label(kind: str | None, peer: dict[str, str] | None) -> str:
    """Where a clock's time comes from: the station it follows, else NTP or a browser."""
    if peer:
        return peer.get("name") or peer.get("ip") or "Another station"
    return {"ntp": "NTP", "browser": "Browser"}.get(kind or "", "Not synced")


def _duration(seconds: float) -> str:
    for unit, size in (("days", 86400), ("h", 3600), ("min", 60)):
        if seconds >= 2 * size:
            return f"{seconds / size:.0f} {unit}"
    return f"{seconds:.1f} s" if seconds < 10 else f"{seconds:.0f} s"


def clock_chip(clock: dict[str, Any]) -> tuple[str, str, str]:
    """The Clock row: chip class, chip word, and why the clock is off where it could not be set."""
    source = clock.get("source")
    word = clock_source_label(source, clock.get("peer"))
    if clock.get("not_set_because"):
        return "warn", word, f"Off by {_duration(abs(clock.get('difference_s') or 0.0))}. {clock['not_set_because']}"
    return ("ok" if source else ""), word, ""


def destination_option(dest: OscDestinationConfig) -> str:
    """An OSC destination as a choice in a list."""
    return f"{dest.name or '(unnamed)'} – {dest.protocol}://{dest.host}:{dest.port}"


def destination_target(dest: OscDestinationConfig) -> str:
    """An OSC destination in a collapsed row: where it sends to, and how."""
    transport = dest.framing if dest.protocol == "tcp" else dest.protocol
    return f"{dest.protocol}://{dest.host}:{dest.port} ({transport})"
