# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""On-blur input validation registry and helpers for web forms."""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openfollow.axes import AXES_UP_CHOICES
from openfollow.button_names import BUTTON_NAME_STYLES
from openfollow.configuration import (
    _DEFAULT_PSN_MCAST_IP,
    _DEFAULT_PSN_SYSTEM_NAME,
    CONTROL_FRAMES,
    MENU_RESERVED_BUTTONS,
    MOUSE3D_AXES,
    MOUSE3D_AXIS_TARGETS,
    MOUSE3D_BUTTON_FIELDS,
    NETWORK_MODES,
    OFFERED_FEATURES,
    OUTPUT_SMOOTHING_MAX_MS,
    PREDICTION_HORIZON_MAX_MS,
    PREDICTION_RETURN_MAX_MS,
    PREDICTION_REVERSALS,
    RESERVED_MOVEMENT_KEYS,
    SUGGESTED_PREDICTION_PROFILES,
    VALID_BUTTON_NAMES,
    VALID_CURVES,
    VALID_KEY_NAMES,
    VALID_MARKER_FADER_STICKS,
    VALID_MOVE_LAYOUTS,
    VALID_OPERATOR_MESSAGE_SCALES,
    VALID_OSC_FRAMINGS,
    VALID_OSC_TRANSMITTER_PROTOCOLS,
    VALID_OSC_TRANSMITTER_RATES,
    VALID_STICKS,
    VALID_TRIGGER_EDGES,
    VALID_TRIGGER_KINDS,
    VALID_ZONE_EVAL_FPS,
    ZONE_HEIGHT_TRANSITION_MAX_S,
    ZONE_Z_OFFSET_MAX,
    ZONE_Z_OFFSET_MIN,
    AppConfig,
    _canonical_marker_token,
)
from openfollow.keyboard_layout import LAYOUT_RE, VARIANT_RE
from openfollow.lens_model import C_BOUND, lens_warp_is_valid
from openfollow.marker_limits import MAX_REACH_M
from openfollow.net_adapters import LABEL_MAX_LEN
from openfollow.station_fqdn import FQDN_INPUT_MAX_LEN, fqdn_problem
from openfollow.text_hygiene import CONTROL_CHARS_RE
from openfollow.web.keyboard_layout_view import station_catalog
from openfollow.web.routes import (
    _as_bool,
    _as_button_index,
    _as_float,
    _as_float_or_zero,
    _as_heading,
    _as_int,
    _as_int_list,
    _as_ip_list,
    _as_network_mode,
    _as_number,
    _as_optional_int,
    _as_positive_int,
    _as_str,
    _is_valid_service_name,
)

_FieldParser = Callable[[Any, Any], Any]
_CustomValidator = Callable[[str, "AppConfig | None"], "str | None"]
_SiblingValidator = Callable[[str, Mapping[str, Any]], "str | None"]


# --- Sanitiser --------------------------------------------------------------
_CONTROL_CHARS_RE = CONTROL_CHARS_RE

# Subset of the above used to REJECT (not silently clean) input at validate
# time: NUL + non-whitespace C0 controls + DEL + C1 controls + bidi
# marks/overrides/isolates. Excludes \t\n\v\f\r (0x09-0x0d) which
# ``.strip()`` legitimately handles.
_DANGEROUS_TEXT_RE = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f\u061c\u200e-\u200f\u202a-\u202e\u2066-\u2069]")


def _default_sanitiser(s: str) -> str:
    return _CONTROL_CHARS_RE.sub("", s)


# --- Type-error copy --------------------------------------------------------
# One line per parser kind. Falls through to a generic message if a future
# parser lands without an entry here – the parser-identity test catches
# the registry/parser drift before this fallback would matter at runtime.
_TYPE_ERRORS: dict[_FieldParser, str] = {
    _as_int: "Must be a whole number.",
    _as_button_index: "Must be a button number (0 or higher), or blank for none.",
    _as_optional_int: "Must be a whole number (or empty).",
    _as_positive_int: "Must be a whole number (1 or greater).",
    _as_float: "Must be a number.",
    _as_bool: "Must be one of: true, false, yes, no, on, off.",
    _as_int_list: "Must be a comma-separated list of whole numbers.",
    _as_ip_list: "Each entry must be a valid IPv4 address.",
}


def _default_type_error(parser: _FieldParser) -> str:
    return _TYPE_ERRORS.get(parser, "Invalid value.")


# --- FieldRule --------------------------------------------------------------
@dataclass(frozen=True)
class FieldRule:
    """Validation rule for a single web-form field.

    The contract: ``parser`` MUST be the same callable used at save-time
    (see ``routes._SECTION_FIELD_PARSERS``). ``lo`` / ``hi`` / ``choices``
    / ``pattern`` mirror the bounds enforced by the dataclass
    ``__post_init__``. ``max_len`` and the default sanitiser cover the
    string-hygiene cases that aren't in ``__post_init__`` today
    (control-char stripping, length caps).
    """

    parser: _FieldParser
    lo: float | int | None = None
    hi: float | int | None = None
    choices: tuple[str, ...] | None = None
    pattern: str | None = None  # regex applied to the raw (post-sanitise) string
    max_len: int | None = None
    sanitiser: Callable[[str], str] | None = None  # None → _default_sanitiser
    strip_whitespace: bool = True
    type_error: str | None = None  # None → derived from parser
    human_error: str = "Invalid value."
    custom: _CustomValidator | None = None  # extra validator after default checks
    sibling_check: _SiblingValidator | None = None  # reads the rest of the form, after ``custom``


def _resolved_type_error(rule: FieldRule) -> str:
    return rule.type_error if rule.type_error is not None else _default_type_error(rule.parser)


# --- Validators -------------------------------------------------------------
_UNCOERCIBLE: Any = object()


def _normalize_input(rule: FieldRule, raw: Any) -> str:
    """Apply strip + sanitiser to produce the canonical input string."""
    if raw is None:
        return ""
    text = raw if isinstance(raw, str) else str(raw)
    if rule.strip_whitespace:
        text = text.strip()
    sanitiser = rule.sanitiser if rule.sanitiser is not None else _default_sanitiser
    return sanitiser(text)


def _check_path_traversal(value: str, root: Path | None) -> str | None:
    """Reject ``..`` segments and absolute paths that escape ``root``.

    ``root=None`` only enforces the no-traversal rule; with a root, also
    refuse absolute paths whose resolved form leaves the root tree.
    """
    p = Path(value)
    parts = p.parts
    if any(seg == ".." for seg in parts):
        return "Path may not contain '..' segments."
    if root is not None and p.is_absolute():
        try:
            p.resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            return f"Absolute path must stay inside {root}."
    return None


def _validate_service_name(value: str, _cfg: AppConfig | None) -> str | None:
    if not value:
        return None
    if not _is_valid_service_name(value):
        # ``_is_valid_service_name`` also rejects a leading ``-`` (the
        # option-injection guard against ``systemctl restart --foo``);
        # mention that explicitly so the rejection isn't a mystery.
        return "Service name may contain only letters, digits, '_', '.', '@', '-'; must not start with '-'."
    return None


def _validate_ip_list(value: str, _cfg: AppConfig | None) -> str | None:
    """Per-entry IPv4 validation. Surfaces the first offending entry."""
    if not value:
        return None
    entries = [e.strip() for e in value.split(",") if e.strip()]
    for idx, entry in enumerate(entries, start=1):
        try:
            addr = ipaddress.ip_address(entry)
        except ValueError:
            return f"Entry {idx} ({entry!r}) is not a valid IPv4 address."
        if not isinstance(addr, ipaddress.IPv4Address):
            return f"Entry {idx} ({entry!r}) is an IPv6 address; OSC input is IPv4 only."
    return None


def _validate_multicast_ip(value: str, _cfg: AppConfig | None) -> str | None:
    """IPv4 address inside the multicast range (224.0.0.0–239.255.255.255).

    ``ip_address("236.10.10.10").is_multicast`` is the canonical check.
    Empty is allowed because ``OtpOutputConfig`` treats it as a fallback
    sentinel (unicast / loopback branch); callers that want to forbid
    empty values should layer an additional check on top.

    PSN / OTP sockets are created with ``socket.AF_INET`` so an IPv6
    multicast address would pass blur but fail at ``socket.bind``.
    Reject non-IPv4 here so the typo surfaces in the form, not at runtime.
    """
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return "Must be a valid multicast IPv4 address (224.0.0.0–239.255.255.255)."
    if not isinstance(addr, ipaddress.IPv4Address) or not addr.is_multicast:
        return "Must be a multicast IPv4 address (224.0.0.0–239.255.255.255)."
    return None


# RFC 1123 hostname (relaxed): labels of 1–63 chars, alnum + hyphen,
# label cannot start or end with hyphen. Matches ``host.example.com``,
# ``localhost``, ``my-server-1``. Used as a permissive fallback when a
# field accepts either a hostname or an IP.
_HOSTNAME_RE = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)


def _validate_host(value: str, _cfg: AppConfig | None) -> str | None:
    """IPv4 / IPv6 address OR a syntactically valid hostname.

    Used for fields like ``rttrpm_output.host`` and
    ``osc_destination.host`` where the receiver socket can
    resolve a hostname. Rejects values with internal whitespace,
    schemes, or paths so the operator notices the typo before the
    UDP send silently goes nowhere.
    """
    if not value:
        return None
    try:
        ipaddress.ip_address(value)
        return None
    except ValueError:
        pass
    if len(value) > 253 or not _HOSTNAME_RE.match(value):
        return "Must be a valid hostname or IPv4 / IPv6 address."
    return None


def _validate_station_fqdn(value: str, _cfg: AppConfig | None) -> str | None:
    return fqdn_problem(value)


def _validate_int_list(value: str, _cfg: AppConfig | None) -> str | None:
    if not value:
        return None
    entries = [e.strip() for e in value.split(",") if e.strip()]
    for idx, entry in enumerate(entries, start=1):
        try:
            int(entry)
        except ValueError:
            return f"Entry {idx} ({entry!r}) is not a whole number."
    return None


def _validate_markers(value: str, _cfg: AppConfig | None) -> str | None:
    """Per-entry syntax check for the OSC transmitter ``markers`` field.

    Each entry must be a non-negative marker id, a controller alias
    (``c1``, ``c2``, …), or ``all``. A syntactically-valid id this station
    doesn't currently control is NOT flagged – it's silently ignored at
    send time (the station may gain control of it later, and OSC routing
    never crosses machines). Only malformed tokens block Save."""
    if not value:
        return None
    entries = [e.strip() for e in value.split(",") if e.strip()]
    for idx, entry in enumerate(entries, start=1):
        if _canonical_marker_token(entry) is None:
            return f"Entry {idx} ({entry!r}) must be a marker id, a controller alias (c1, c2, …), or 'all'."
    return None


def _validate_model(value: str, _cfg: AppConfig | None) -> str | None:
    """Model field: free-form filename, but reject traversal."""
    if not value:
        return None
    return _check_path_traversal(value, root=None)


def _validate_keybinding(value: str, _cfg: AppConfig | None) -> str | None:
    """Keyboard binding: must be in VALID_KEY_NAMES and not collide with movement."""
    if not value:
        return None  # empty means unbound
    if value not in VALID_KEY_NAMES:
        return "Not a recognised key (use a single letter or one of Shift/Control/Alt/Space/Tab)."
    if value in RESERVED_MOVEMENT_KEYS:
        reserved = "/".join(sorted(k.upper() for k in RESERVED_MOVEMENT_KEYS))
        return f"Key {value!r} collides with movement layout ({reserved})."
    return None


def _validate_keyboard_layout(value: str, _cfg: AppConfig | None) -> str | None:
    """A layout this station's xkb catalog lists; any well-formed name when it has none."""
    catalog = station_catalog()
    if catalog.layouts and value not in catalog.layouts:
        return f"This station has no keyboard layout {value!r}."
    return None


def _validate_keyboard_variant(value: str, form: Mapping[str, Any]) -> str | None:
    """A variant of the layout chosen beside it; System takes none. Any well-formed name without a catalog."""
    layout = str(form.get("keyboard_layout", "")).strip()
    if not layout:
        return "System takes the system's own variant: choose Standard."
    catalog = station_catalog()
    if catalog.layouts and not catalog.has_variant(layout, value):
        return f"Layout {layout!r} has no variant {value!r} on this station."
    return None


def _validate_osc_message(value: str, _cfg: AppConfig | None) -> str | None:
    """Combined ``osc_message`` field validator (quote-aware).

    The wire format is one freeform string parsed by
    :func:`openfollow.osc.parser.tokenize_osc_message`: the first
    token is the OSC address; the rest are args, with quoted strings
    (``"foo bar"``, ``'foo bar'``) preserved as single args. Args
    are not validated here; the renderer ignores unknown placeholder
    text and treats it as a literal, matching QLab's permissive
    behaviour.

    Two failure modes surface inline:

    - Unclosed quote (``/cue "unclosed``) → ``shlex.split`` raises
      ``ValueError``. Surface a clear inline error so the operator
      fixes it before Save.
    - Address doesn't start with ``/`` – same OSC 1.0 §2.1 rule.

    Empty / whitespace-only input is valid (no-op row).
    """
    if not value or not value.strip():
        return None
    from openfollow.osc.parser import tokenize_osc_message

    try:
        address, _args = tokenize_osc_message(value)
    except ValueError:
        # ``shlex.split``'s message is "No closing quotation". Reword
        # for an operator who's never heard of shlex. Suggest closing
        # the quote or switching styles so the advice works for both
        # quote shapes (double and single quotes).
        return (
            "Unclosed quote in OSC message. Close the string with the "
            "matching quote, or switch to the other quote style if the "
            "text contains the original quote character."
        )
    if not address.startswith("/"):
        return "OSC address must start with '/'."
    return None


# --- Helpers for common rules ----------------------------------------------
def _hex_color_rule(human_error: str = "Must be a #rrggbb hex colour like #ff8800.") -> FieldRule:
    return FieldRule(
        parser=_as_str,
        pattern=r"^#[0-9a-fA-F]{6}$",
        max_len=7,
        human_error=human_error,
    )


def _button_rule() -> FieldRule:
    """Controller button binding: VALID_BUTTON_NAMES (includes empty)."""
    return FieldRule(
        parser=_as_str,
        choices=tuple(sorted(VALID_BUTTON_NAMES)),
        max_len=16,
        human_error="Must be a controller button name (A, B, X, Y, BACK, START, LB, RB, LT, RT, DPAD_*, or empty).",
    )


def _menu_button_rule() -> FieldRule:
    """Menu confirm / cancel: any button but the two that move the menu highlight."""
    return FieldRule(
        parser=_as_str,
        choices=tuple(sorted(VALID_BUTTON_NAMES - MENU_RESERVED_BUTTONS)),
        max_len=16,
        human_error="D-Pad Up and Down move the menu highlight; pick another button.",
    )


def _key_rule() -> FieldRule:
    return FieldRule(
        parser=_as_str,
        max_len=16,
        custom=_validate_keybinding,
        human_error="Not a recognised key.",
    )


def _prediction_profile_rules() -> dict[str, FieldRule]:
    """The Movement form's prediction profile table: three times and a reversal per editable profile."""
    rules: dict[str, FieldRule] = {}
    for profile in SUGGESTED_PREDICTION_PROFILES:
        title = profile.capitalize()
        for key, label, hi in (
            ("prediction_ms", "Prediction", PREDICTION_HORIZON_MAX_MS),
            ("return_ms", "Return time", PREDICTION_RETURN_MAX_MS),
            ("smoothing_ms", "Output smoothing", OUTPUT_SMOOTHING_MAX_MS),
        ):
            error = f"{title} {label.lower()} must be a whole number of ms from 0 to {hi}."
            rules[f"{profile}_{key}"] = FieldRule(_as_int, lo=0, hi=hi, human_error=error)
        rules[f"{profile}_reversal"] = FieldRule(
            _as_str,
            choices=PREDICTION_REVERSALS,
            human_error="On reversal must be 'Glide back', 'Jump to marker' or 'Jump ahead'.",
        )
    return rules


def _axes_rules(prefix: str) -> dict[str, FieldRule]:
    """An output's axis settings: the up-axis choice and four switches."""
    return {
        f"{prefix}up": FieldRule(_as_str, choices=AXES_UP_CHOICES, human_error="Choose an up axis from the list."),
        **{f"{prefix}{name}": FieldRule(_as_bool) for name in ("swap_xy", "flip_x", "flip_y", "flip_z")},
    }


# --- Registry ---------------------------------------------------------------
# Order mirrors ``routes._SECTION_FIELD_PARSERS`` plus the special-section
# fields validated inline at routes.apply_section_data. Every entry MUST
# share its parser with the save-time path; the parser-identity test in
# tests/test_validation.py asserts ``rule.parser is _SECTION_FIELD_PARSERS[s][f]``
# for every overlapping (s, f).

# Marker movement-related max for grid offsets: the legacy partial used
# step="any" with no bound, so we leave lo/hi unset. Boolean fields are
# registered (for parser-identity) even though their type_error is the
# only failure mode they ever hit.

FIELD_RULES: dict[str, dict[str, FieldRule]] = {
    "camera": {
        "pos_x": FieldRule(_as_float, human_error="Must be a number."),
        "pos_y": FieldRule(_as_float, human_error="Must be a number."),
        "pos_z": FieldRule(_as_float, human_error="Must be a number."),
        "pitch": FieldRule(_as_float, lo=-180.0, hi=180.0, human_error="Pitch must be between -180° and 180°."),
        "yaw": FieldRule(_as_float, lo=-180.0, hi=180.0, human_error="Yaw must be between -180° and 180°."),
        "roll": FieldRule(_as_float, lo=-180.0, hi=180.0, human_error="Roll must be between -180° and 180°."),
        "fov": FieldRule(_as_float, lo=1.0, hi=179.0, human_error="FOV must be between 1° and 179°."),
        # The lens's one rule, that the overlay reaches every corner, is cross-field: ``validate``
        # reads the siblings from the form context, or from the saved config when one is empty.
        "lens_k1": FieldRule(_as_float, human_error="Must be a number."),
        "lens_k2": FieldRule(_as_float, human_error="Must be a number."),
        "lens_cx": FieldRule(
            _as_float, lo=-C_BOUND, hi=C_BOUND, human_error=f"Must be a number from {-C_BOUND:g} to {C_BOUND:g}."
        ),
        "lens_cy": FieldRule(
            _as_float, lo=-C_BOUND, hi=C_BOUND, human_error=f"Must be a number from {-C_BOUND:g} to {C_BOUND:g}."
        ),
    },
    "grid": {
        "visible": FieldRule(_as_bool),
        "width": FieldRule(_as_float, lo=0.1, human_error="Width must be at least 0.1 m."),
        "depth": FieldRule(_as_float, lo=0.1, human_error="Depth must be at least 0.1 m."),
        "spacing": FieldRule(_as_float, lo=0.1, human_error="Spacing must be at least 0.1 m."),
        "x_offset": FieldRule(_as_float, human_error="Must be a number."),
        "y_offset": FieldRule(_as_float, human_error="Must be a number."),
        "z_offset": FieldRule(_as_float, human_error="Must be a number."),
        # Vertical extent of the volume above the grid plane. No bounds
        # enforced (anything can happen in art). ``GridConfig.__post_init__``
        # collapses negative inputs to ``0`` (= unset, which is also the
        # default). Blur uses the same ``_as_float_or_zero`` parser as the
        # save path so a non-finite (``1e5000`` → ``inf``) or malformed
        # (``"tall"``) value surfaces a type error instead of slipping
        # through and being silently zeroed on save.
        "max_height": FieldRule(
            _as_float_or_zero,
            type_error="Must be a finite number.",
            human_error="Must be a finite number.",
        ),
        "color": _hex_color_rule(),
        "thickness": FieldRule(_as_positive_int, lo=1, hi=20, human_error="Thickness must be between 1 and 20 px."),
        "transparency": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Opacity must be between 0 and 1."),
        "origin_visible": FieldRule(_as_bool),
        "origin_length": FieldRule(_as_float, lo=0.1, human_error="Origin length must be at least 0.1 m."),
        "origin_thickness": FieldRule(
            _as_int, lo=1, hi=20, human_error="Origin thickness must be between 1 and 20 px."
        ),
    },
    "movement": {
        "min_speed": FieldRule(_as_float, lo=0.0, human_error="Min speed must be ≥ 0."),
        "max_speed": FieldRule(_as_float, lo=0.0, human_error="Max speed must be ≥ 0."),
        "move_speed": FieldRule(_as_float, lo=0.0, human_error="Move speed must be ≥ 0."),
        "default_pos_x": FieldRule(
            _as_float, lo=-MAX_REACH_M, hi=MAX_REACH_M, human_error=f"Must be within ±{MAX_REACH_M:,.0f} m."
        ),
        "default_pos_y": FieldRule(
            _as_float, lo=-MAX_REACH_M, hi=MAX_REACH_M, human_error=f"Must be within ±{MAX_REACH_M:,.0f} m."
        ),
        "default_pos_z": FieldRule(
            _as_float, lo=-MAX_REACH_M, hi=MAX_REACH_M, human_error=f"Must be within ±{MAX_REACH_M:,.0f} m."
        ),
        "control_frame": FieldRule(
            _as_str,
            choices=CONTROL_FRAMES,
            human_error="Control frame must be 'stage', 'heading', 'camera' or 'screen'.",
        ),
        "control_heading": FieldRule(_as_heading, human_error="Heading must be a number of degrees."),
        **_prediction_profile_rules(),
    },
    "marker": {
        "marker_style": FieldRule(
            _as_str, choices=("crosshair", "cone"), human_error="Style must be 'crosshair' or 'cone'."
        ),
        "cone_base_diameter": FieldRule(_as_float, lo=0.0, human_error="Base diameter must be ≥ 0."),
        "cone_top_diameter": FieldRule(_as_float, lo=0.0, human_error="Top diameter must be ≥ 0."),
        "cone_thickness": FieldRule(_as_int, lo=1, hi=10, human_error="Cone thickness must be between 1 and 10 px."),
        "cone_filled": FieldRule(_as_bool),
        "cone_shaded": FieldRule(_as_bool),
        "cone_opacity": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Fill opacity must be between 0 and 1."),
        "ball_visible": FieldRule(_as_bool),
        "ball_size": FieldRule(_as_float, lo=0.0, human_error="Ball size must be ≥ 0."),
        "transparency": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Opacity must be between 0 and 1."),
        "crosshair_visible": FieldRule(_as_bool),
        "crosshair_size": FieldRule(_as_float, lo=0.0, human_error="Crosshair size must be ≥ 0."),
        "crosshair_color": _hex_color_rule(),
        "crosshair_thickness": FieldRule(
            _as_int, lo=1, hi=10, human_error="Crosshair thickness must be between 1 and 10 px."
        ),
        "z_line": FieldRule(_as_bool),
        "z_line_thickness": FieldRule(
            _as_int, lo=1, hi=20, human_error="Z-line thickness must be between 1 and 20 px."
        ),
        "ground_circle": FieldRule(_as_bool),
        "ground_circle_size": FieldRule(_as_float, lo=0.0, human_error="Ground circle size must be ≥ 0."),
        "ground_circle_filled": FieldRule(_as_bool),
        "z_display_from_stage": FieldRule(_as_bool),
        "predicted_position_visible": FieldRule(_as_bool),
        "remote_input_visible": FieldRule(_as_bool),
        "remote_output_visible": FieldRule(_as_bool),
    },
    "controller": {
        "enabled": FieldRule(_as_bool),
        "keyboard_enabled": FieldRule(_as_bool),
        "mouse_enabled": FieldRule(_as_bool),
        "mouse_hysteresis_px": FieldRule(
            _as_int, lo=0, hi=200, human_error="Mouse hysteresis must be a whole number of pixels between 0 and 200."
        ),
        "mouse_smoothing": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Mouse smoothing must be between 0 and 1."),
        "mouse_max_y": FieldRule(
            _as_float, lo=0.0, hi=10000.0, human_error="Maximum Y+ must be between 0 and 10000 m."
        ),
        "mouse_wheel_z_enabled": FieldRule(_as_bool),
        "mouse_wheel_invert": FieldRule(_as_bool),
        "mouse_wheel_z_step": FieldRule(
            _as_float, lo=0.0, hi=10.0, human_error="Wheel Z step must be between 0 and 10 m."
        ),
        "mouse_double_click_reset": FieldRule(_as_bool),
        "deadzone": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Deadzone must be between 0 and 1."),
        "invert_y": FieldRule(_as_bool),
        "curve": FieldRule(
            _as_str, choices=VALID_CURVES, human_error=f"Curve must be one of: {', '.join(VALID_CURVES)}."
        ),
        "button_name_style": FieldRule(
            _as_str,
            choices=BUTTON_NAME_STYLES,
            human_error="Button names must be Standard, Xbox, PlayStation or Nintendo.",
        ),
        "btn_reset": _button_rule(),
        "btn_toggle_help": _button_rule(),
        "btn_speed_down": _button_rule(),
        "btn_speed_up": _button_rule(),
        "btn_move_z_down": _button_rule(),
        "btn_move_z_up": _button_rule(),
        "btn_toggle_zones": _button_rule(),
        "btn_next_marker": _button_rule(),
        "btn_prev_marker": _button_rule(),
        "btn_settings": _button_rule(),
        "btn_menu_confirm": _menu_button_rule(),
        "btn_menu_cancel": _menu_button_rule(),
        "btn_clear_messages": _button_rule(),
        "btn_pathfinder": _button_rule(),
        "btn_toggle_paths": _button_rule(),
        "btn_prediction_up": _button_rule(),
        "btn_prediction_down": _button_rule(),
        "move_xy_stick": FieldRule(
            _as_str, choices=VALID_STICKS, human_error=f"Stick must be one of: {', '.join(VALID_STICKS)}."
        ),
        # Marker-fader integrator (gamepad stick → the controlled
        # marker's fader). Empty string is the dropdown's "(unused)"
        # option; the two non-empty choices match the typed enum on
        # ``ControllerConfig.marker_fader_stick``.
        "marker_fader_stick": FieldRule(
            _as_str,
            choices=VALID_MARKER_FADER_STICKS,
            human_error=("Marker fader stick must be empty (unused), 'left_y', or 'right_y'."),
        ),
        "marker_fader_max_speed_s": FieldRule(
            _as_float,
            lo=0.05,
            hi=60.0,
            human_error=("Marker fader max speed must be between 0.05 and 60 seconds."),
        ),
        "map_a": _button_rule(),
        "map_b": _button_rule(),
        "map_x": _button_rule(),
        "map_y": _button_rule(),
        "map_back": _button_rule(),
        "map_start": _button_rule(),
        "map_lb": _button_rule(),
        "map_rb": _button_rule(),
        "map_dpad_up": _button_rule(),
        "map_dpad_down": _button_rule(),
        "map_dpad_left": _button_rule(),
        "map_dpad_right": _button_rule(),
        "key_move_layout": FieldRule(
            _as_str, choices=VALID_MOVE_LAYOUTS, human_error=f"Layout must be one of: {', '.join(VALID_MOVE_LAYOUTS)}."
        ),
        "key_move_z_up": _key_rule(),
        "key_move_z_down": _key_rule(),
        "key_reset": _key_rule(),
        "key_toggle_help": _key_rule(),
        "key_toggle_zones": _key_rule(),
        "key_speed_down": _key_rule(),
        "key_speed_up": _key_rule(),
        "key_next_marker": _key_rule(),
        "key_prev_marker": _key_rule(),
        "key_settings": _key_rule(),
        "key_clear_messages": _key_rule(),
        "key_pathfinder": _key_rule(),
        "key_toggle_paths": _key_rule(),
        "key_prediction_up": _key_rule(),
        "key_prediction_down": _key_rule(),
        "keyboard_layout": FieldRule(
            _as_str,
            max_len=32,
            pattern=LAYOUT_RE.pattern,
            custom=_validate_keyboard_layout,
            human_error="A layout name is lower-case letters, digits, '_' and '-'.",
        ),
        "keyboard_variant": FieldRule(
            _as_str,
            max_len=64,
            pattern=VARIANT_RE.pattern,
            sibling_check=_validate_keyboard_variant,
            human_error="A variant name is letters, digits, '_' and '-'.",
        ),
    },
    "osc": {
        "enabled": FieldRule(_as_bool),
        "port": FieldRule(_as_int, lo=1, hi=65535, human_error="Port must be between 1 and 65535."),
        "allowed_sender_ips": FieldRule(
            _as_ip_list, custom=_validate_ip_list, human_error="Comma-separated IPv4 addresses."
        ),
        # Empty = off (unicast/broadcast only); else a multicast group to join.
        "multicast_group": FieldRule(
            _as_str,
            max_len=64,
            custom=_validate_multicast_ip,
            human_error="Multicast IPv4 address (224.0.0.0–239.255.255.255) or blank.",
        ),
    },
    # The Features list: one checkbox per offered feature.
    "features": {key: FieldRule(_as_bool) for key in OFFERED_FEATURES},
    # Touch remote: only ``enabled`` has a form input; the tuning fields come from config.toml or the JSON API.
    "touch_remote": {
        "enabled": FieldRule(_as_bool),
        "stick_curve": FieldRule(_as_float, lo=1.0, hi=3.0, human_error="Stick curve must be between 1 and 3."),
        "stick_dead_zone": FieldRule(_as_float, lo=0.0, hi=0.5, human_error="Dead zone must be between 0 and 0.5."),
        "z_step_m": FieldRule(_as_float, lo=0.001, hi=1.0, human_error="Z step must be between 0.001 and 1 m."),
        "z_notch_px": FieldRule(_as_int, lo=8, hi=80, human_error="Notch spacing must be between 8 and 80 px."),
    },
    # OSC operator / next-cue overlay.
    "operator_messages": {
        "enabled": FieldRule(_as_bool),
        "position": FieldRule(_as_str, choices=("bottom", "top"), human_error="Position must be 'bottom' or 'top'."),
        "max_visible": FieldRule(_as_int, lo=1, hi=20, human_error="Max visible must be between 1 and 20."),
        "route_by_marker": FieldRule(_as_bool),
        "scale": FieldRule(
            _as_float,
            choices=tuple(str(v) for v in VALID_OPERATOR_MESSAGE_SCALES),
            human_error=(f"Scale must be one of: {', '.join(str(v) for v in VALID_OPERATOR_MESSAGE_SCALES)}."),
        ),
    },
    "otp_output": {
        "enabled": FieldRule(_as_bool),
        # Multicast addresses are derived from system_number per E1.59
        # Table 15-19 – there's no `mcast_ip` field to validate. The web UI
        # displays the computed addresses read-only.
        "port": FieldRule(_as_int, lo=1, hi=65535, human_error="Port must be between 1 and 65535."),
        # ``source_iface`` is an interface picker (a closed dropdown of valid
        # NICs), like ``psn_source_iface`` – no free-text FieldRule needed.
        "system_number": FieldRule(_as_int, lo=1, hi=200, human_error="System number must be between 1 and 200."),
        "priority": FieldRule(_as_int, lo=0, hi=200, human_error="Priority must be between 0 and 200."),
        **_axes_rules("axes_"),
    },
    "rttrpm_output": {
        "enabled": FieldRule(_as_bool),
        "host": FieldRule(_as_str, max_len=255, custom=_validate_host, human_error="Host must be a hostname or IP."),
        "port": FieldRule(_as_int, lo=1, hi=65535, human_error="Port must be between 1 and 65535."),
        "fps": FieldRule(_as_positive_int, lo=1, hi=240, human_error="FPS must be between 1 and 240."),
        "context": FieldRule(_as_int, lo=0, hi=4294967295, human_error="Context must be between 0 and 4294967295."),
        **_axes_rules("axes_"),
    },
    "detection": {
        "enabled": FieldRule(_as_bool),
        "model": FieldRule(_as_str, max_len=255, custom=_validate_model, human_error="Model filename."),
        # ``inference_size`` is processed inline at save-time (max(160, ...))
        # and snapped to multiples of 32 by ``DetectionConfig.__post_init__``.
        # Surface the snap as an advisory note (``note()``), not an error.
        "inference_size": FieldRule(
            _as_int, lo=160, hi=1280, human_error="Inference size must be between 160 and 1280."
        ),
        "pin_point": FieldRule(_as_str, choices=("top", "bottom"), human_error="Pin point must be 'top' or 'bottom'."),
        "confidence": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Confidence must be between 0 and 1."),
        "interval_ms": FieldRule(_as_int, lo=1, hi=10000, human_error="Interval must be between 1 and 10000 ms."),
        "show_boxes": FieldRule(_as_bool),
        "show_labels": FieldRule(_as_bool),
        "box_color": _hex_color_rule(),
        "box_thickness": FieldRule(_as_int, lo=1, hi=10, human_error="Box thickness must be between 1 and 10 px."),
        "max_persons": FieldRule(_as_int, lo=1, hi=50, human_error="Max persons must be between 1 and 50."),
        "pin_marker_id": FieldRule(_as_int, lo=-1, human_error="Marker ID must be -1 (selected) or ≥ 0."),
        "smoothing": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Smoothing must be between 0 and 1."),
        "prediction": FieldRule(_as_float, lo=0.0, hi=20.0, human_error="Prediction must be between 0 and 20."),
        "grace_period_ms": FieldRule(
            _as_int, lo=0, hi=10000, human_error="Grace period must be between 0 and 10000 ms."
        ),
        "pin_mode": FieldRule(
            _as_str,
            choices=("replace", "assist"),
            human_error="Pin mode must be 'replace' or 'assist'.",
        ),
        "assist_radius_m": FieldRule(
            _as_float, lo=0.1, hi=50.0, human_error="Assist radius must be between 0.1 and 50 m."
        ),
        "assist_strength": FieldRule(_as_float, lo=0.0, hi=1.0, human_error="Assist strength must be between 0 and 1."),
    },
    "video_source": {
        # ``video_source_type`` is the only field common to every plugin.
        # Per-plugin fields (e.g. ``ndi_source_name``, ``srt_host``) are
        # not registered here – they're plugin-owned and free-form. The
        # consistency test skips inputs whose name isn't in this map, so
        # plugin templates aren't forced to add validation markup until
        # a future change widens the registry.
        "video_source_type": FieldRule(_as_str, max_len=32, human_error="Pick an installed video input plugin."),
    },
    "trigger_zones": {
        "enabled": FieldRule(_as_bool),
        "show_overlay": FieldRule(_as_bool),
        "highlight_occupied": FieldRule(_as_bool),
        "eval_fps": FieldRule(
            _as_int,
            choices=tuple(str(v) for v in VALID_ZONE_EVAL_FPS),
            human_error=(f"Eval FPS must be one of: {', '.join(str(v) for v in VALID_ZONE_EVAL_FPS)}."),
        ),
        "debounce_ms": FieldRule(_as_int, lo=0, hi=60000, human_error="Debounce must be between 0 and 60000 ms."),
        "hysteresis": FieldRule(_as_float, lo=0.0, hi=10.0, human_error="Hysteresis must be between 0 and 10 m."),
    },
    "paths": {
        "show_paths": FieldRule(_as_bool),
        "slide_time": FieldRule(_as_float, lo=0.0, hi=10.0, human_error="Slide time must be between 0 and 10 s."),
    },
    # Shared OSC destination profiles (name + connection).
    "osc_destination": {
        "name": FieldRule(_as_str, max_len=64, human_error="Name must be 0–64 characters."),
        "host": FieldRule(_as_str, max_len=255, custom=_validate_host, human_error="Host must be a hostname or IP."),
        "port": FieldRule(_as_int, lo=1, hi=65535, human_error="Port must be between 1 and 65535."),
        "protocol": FieldRule(
            _as_str,
            choices=VALID_OSC_TRANSMITTER_PROTOCOLS,
            human_error=(f"Protocol must be one of: {', '.join(VALID_OSC_TRANSMITTER_PROTOCOLS)}."),
        ),
        "framing": FieldRule(
            _as_str,
            choices=VALID_OSC_FRAMINGS,
            human_error=(f"Framing must be one of: {', '.join(VALID_OSC_FRAMINGS)}."),
        ),
    },
    # Per-row OSC binding fields; flat section to avoid routing complexity.
    "osc_binding": {
        "enabled": FieldRule(_as_bool),
        "name": FieldRule(_as_str, max_len=64, human_error="Name must be 0–64 characters."),
        # Connection chosen via a shared OSC destination; empty allowed –
        # an unselected enabled row is a soft "no send", not a blur error.
        "destination_id": FieldRule(_as_str, max_len=64),
        # ``markers``: comma-separated marker ids / controller aliases (cN) /
        # ``all``; empty = no default marker. Malformed tokens block; a valid
        # but non-controlled id is ignored at send time, not flagged here.
        "markers": FieldRule(
            _as_str,
            max_len=256,
            custom=_validate_markers,
            human_error="Comma-separated marker ids, controller aliases (c1, c2, …), or 'all'.",
        ),
        # address + args input; template picker handles choice at row creation time.
        "osc_message": FieldRule(
            _as_str,
            max_len=2048,
            custom=_validate_osc_message,
            human_error=("OSC message must start with '/' and be ≤ 2048 characters."),
        ),
        # Accepts all trigger kinds to preserve config round-trip.
        "trigger.type": FieldRule(
            _as_str,
            choices=VALID_TRIGGER_KINDS,
            human_error=(f"Trigger type must be one of: {', '.join(VALID_TRIGGER_KINDS)}."),
        ),
        # Stream trigger.
        "trigger.rate_hz": FieldRule(
            _as_int,
            choices=tuple(str(v) for v in VALID_OSC_TRANSMITTER_RATES),
            human_error=(f"Rate must be one of: {', '.join(str(v) for v in VALID_OSC_TRANSMITTER_RATES)} Hz."),
        ),
        # Hotkey trigger. ``trigger.modifiers`` is a checkbox group;
        # we don't validate the multi-value here – the dataclass
        # post_init filters against ``VALID_TRIGGER_MODIFIERS``.
        "trigger.key": FieldRule(
            _as_str,
            choices=tuple(sorted(VALID_KEY_NAMES)),
            max_len=16,
            human_error="Pick a key from the list.",
        ),
        # Controller-button trigger.
        "trigger.button": FieldRule(
            _as_str,
            choices=tuple(sorted(VALID_BUTTON_NAMES)),
            max_len=16,
            human_error="Pick a controller button from the list.",
        ),
        # Edge applies to both Hotkey and ControllerButton.
        "trigger.edge": FieldRule(
            _as_str,
            choices=VALID_TRIGGER_EDGES,
            human_error=(f"Edge must be one of: {', '.join(VALID_TRIGGER_EDGES)}."),
        ),
    },
    # Per-zone OSC address fields; section name is zone (singular), routes through /api/zones.
    "zone": {
        # Per-marker filter; empty=any marker; uses same parser as general.controlled_marker_ids.
        "triggered_by": FieldRule(
            _as_int_list,
            max_len=512,
            custom=_validate_int_list,
            human_error="Comma-separated marker IDs (e.g. 0, 1, 5).",
        ),
        "osc_address_first_entry": FieldRule(
            _as_str,
            max_len=2048,
            custom=_validate_osc_message,
            human_error=("OSC message must start with '/' and be ≤ 2048 characters."),
        ),
        "osc_address_additional_entry": FieldRule(
            _as_str,
            max_len=2048,
            custom=_validate_osc_message,
            human_error=("OSC message must start with '/' and be ≤ 2048 characters."),
        ),
        "osc_address_partial_exit": FieldRule(
            _as_str,
            max_len=2048,
            custom=_validate_osc_message,
            human_error=("OSC message must start with '/' and be ≤ 2048 characters."),
        ),
        "osc_address_final_exit": FieldRule(
            _as_str,
            max_len=2048,
            custom=_validate_osc_message,
            human_error=("OSC message must start with '/' and be ≤ 2048 characters."),
        ),
        "z_offset": FieldRule(
            _as_number,
            lo=ZONE_Z_OFFSET_MIN,
            hi=ZONE_Z_OFFSET_MAX,
            human_error=f"Z offset must be between {ZONE_Z_OFFSET_MIN:g} and {ZONE_Z_OFFSET_MAX:g} m.",
        ),
        "send_osc": FieldRule(_as_bool),
        "raise_markers": FieldRule(_as_bool),
        "height_transition_s": FieldRule(
            _as_number,
            lo=0.0,
            hi=ZONE_HEIGHT_TRANSITION_MAX_S,
            human_error=f"Height transition time must be between 0 and {ZONE_HEIGHT_TRANSITION_MAX_S:g} s.",
        ),
    },
    # Special sections handled inline in apply_section_data.
    "psn": {
        "psn_system_name": FieldRule(_as_str, max_len=64, human_error="System name must be 1–64 characters."),
        "psn_mcast_ip": FieldRule(_as_str, max_len=64, custom=_validate_multicast_ip, human_error="PSN multicast IP."),
        **_axes_rules("psn_axes_"),
    },
    "general": {
        "psn_system_name": FieldRule(_as_str, max_len=64, human_error="System name must be 1–64 characters."),
        "psn_mcast_ip": FieldRule(_as_str, max_len=64, custom=_validate_multicast_ip, human_error="PSN multicast IP."),
        "web_port": FieldRule(_as_int, lo=1, hi=65535, human_error="Port must be between 1 and 65535."),
        "web_pin": FieldRule(
            _as_str, pattern=r"^[0-9]{1,32}$", max_len=32, human_error="PIN must be 1–32 digits (or empty)."
        ),
        "station_fqdn": FieldRule(
            _as_str, max_len=FQDN_INPUT_MAX_LEN, custom=_validate_station_fqdn, human_error="Station FQDN."
        ),
        "update_service_name": FieldRule(
            _as_str, max_len=128, custom=_validate_service_name, human_error="Service name."
        ),
        "controlled_marker_ids": FieldRule(
            _as_int_list, custom=_validate_int_list, human_error="Comma-separated marker IDs."
        ),
        "viewer_marker_ids": FieldRule(
            _as_int_list, custom=_validate_int_list, human_error="Comma-separated marker IDs."
        ),
        "parked_marker_ids": FieldRule(
            _as_int_list, custom=_validate_int_list, human_error="Comma-separated marker IDs."
        ),
    },
}

# Gamepad / keyboard / mouse share the controller rule map (a slice of the
# full ControllerConfig fields). Aliasing matches _SECTION_FIELD_PARSERS.
FIELD_RULES["gamepad"] = FIELD_RULES["controller"]
FIELD_RULES["keyboard"] = FIELD_RULES["controller"]
FIELD_RULES["mouse"] = FIELD_RULES["controller"]

# 3D Mouse: built from the same axis / button constants as
# routes._SECTION_FIELD_PARSERS, with the identical imported parser callables,
# so the parser-identity and template-consistency tests both hold.
_mouse3d_rules: dict[str, FieldRule] = {
    "enabled": FieldRule(_as_bool),
    "curve": FieldRule(_as_str, choices=VALID_CURVES, human_error=f"Curve must be one of: {', '.join(VALID_CURVES)}."),
}
for _axis in MOUSE3D_AXES:
    _mouse3d_rules[f"map_{_axis}"] = FieldRule(
        _as_str,
        choices=MOUSE3D_AXIS_TARGETS,
        human_error=f"Axis target must be one of: {', '.join(MOUSE3D_AXIS_TARGETS)}.",
    )
    _mouse3d_rules[f"sens_{_axis}"] = FieldRule(
        _as_float, lo=0.0, hi=10.0, human_error="Sensitivity must be between 0 and 10."
    )
    _mouse3d_rules[f"deadzone_{_axis}"] = FieldRule(
        _as_float, lo=0.0, hi=1.0, human_error="Deadzone must be between 0 and 1."
    )
    _mouse3d_rules[f"invert_{_axis}"] = FieldRule(_as_bool)
for _btn in MOUSE3D_BUTTON_FIELDS:
    # lo=-1 matches __post_init__ (the unbound sentinel); the form submits blank
    # for unbound and a 0+ index when bound, so the operator never types -1.
    _mouse3d_rules[_btn] = FieldRule(
        _as_button_index, lo=-1, human_error="Button number (0 or higher), or blank for none."
    )
FIELD_RULES["mouse3d"] = _mouse3d_rules

# An interface's label, edited on its Network Interface row. Uniqueness needs the
# other labels and the row's interface, so the validate route checks it.
FIELD_RULES["network"] = {
    "label": FieldRule(_as_str, max_len=LABEL_MAX_LEN, human_error=f"A label is at most {LABEL_MAX_LEN} characters."),
    "network_mode": FieldRule(
        _as_network_mode, choices=NETWORK_MODES, human_error="Network mode must be 'simple' or 'advanced'."
    ),
}


# --- Public API -------------------------------------------------------------
_LENS_FIELDS = ("lens_k1", "lens_k2", "lens_cx", "lens_cy")
_LENS_LIMIT_ERROR = "This pair cannot follow the picture out to its corners. Bring either value closer to 0."
_LENS_CENTRE_ERROR = "This lens centre stops the overlay short of the picture's corners. Bring it closer to 0."


def _lens_limit_error(field: str, value: float, context: Mapping[str, Any] | None, cfg: AppConfig | None) -> str | None:
    """The lens rule on all four values, with the siblings as the save will read them.

    An empty sibling keeps its saved value (0 without a config) and a centre past its
    bound is clamped, as the save does; one that is not a finite number carries its own
    error, so the lens is not judged on it. The pair's error comes first: the centre's
    names it only when the pair alone would reach the corners.
    """
    lens = []
    for name in _LENS_FIELDS:
        raw = value if name == field else (context.get(name) if context is not None else None)
        if isinstance(raw, str):
            raw = raw.strip()
        if raw in (None, ""):
            number = float(getattr(cfg.camera, name)) if cfg is not None else 0.0
        else:
            number = _as_float(raw, math.nan)
            if not math.isfinite(number):
                return None
        lens.append(number if name in ("lens_k1", "lens_k2") else min(max(number, -C_BOUND), C_BOUND))
    if not lens_warp_is_valid(lens[0], lens[1], 0.0, 0.0):
        return _LENS_LIMIT_ERROR
    return None if lens_warp_is_valid(*lens) else _LENS_CENTRE_ERROR


def validate(
    section: str,
    field: str,
    raw: Any,
    *,
    cfg: AppConfig | None = None,
    context: Mapping[str, Any] | None = None,
) -> str | None:
    """Return an error string if ``raw`` is invalid for the given field, else None.

    Empty input returns ``None`` so an operator who clears a field doesn't
    see a stale "required" complaint on every keystroke. Use ``note()`` to
    surface advisory text for empty-with-fallback fields. ``context`` carries
    the rest of the form for the few rules that read a sibling field.
    """
    rule = FIELD_RULES.get(section, {}).get(field)
    if rule is None:
        return None  # unknown field – endpoint converts this to 404.
    value = _normalize_input(rule, raw)
    # Reject control / bidi-override codepoints rather than silently cleaning
    # them: the save path doesn't sanitise, so cleaning here would report
    # "valid" while the raw value (with the dangerous codepoints) is stored.
    if isinstance(raw, str) and _DANGEROUS_TEXT_RE.search(raw):
        return "Remove control or text-direction characters."
    if not value:
        return None
    parsed = rule.parser(value, _UNCOERCIBLE)
    if parsed is _UNCOERCIBLE:
        # List parsers (``_as_int_list`` etc.) collapse a single bad entry
        # to the sentinel default; in that case the custom validator's
        # per-entry message ("Entry 2 ('abc') is not a whole number.")
        # is more useful than the generic type error. The False-arm
        # (``custom is None`` when sentinel triggered) is reachable for
        # parser-only fields without a custom validator.
        if rule.custom is not None:
            custom_err = rule.custom(value, cfg)
            # pragma: no branch – every list parser registered here
            # surfaces a per-entry error when its parser would return
            # the sentinel; the False arm of ``custom_err is not None``
            # would only execute if a future custom validator failed
            # to detect the same syntactic mismatch the parser tripped
            # on (defensive fallthrough).
            if custom_err is not None:  # pragma: no branch
                return custom_err
        return _resolved_type_error(rule)
    if rule.max_len is not None and len(value) > rule.max_len:
        return f"Must be at most {rule.max_len} characters."
    if rule.pattern is not None and not re.fullmatch(rule.pattern, value):
        return rule.human_error
    if rule.choices is not None:
        # Compare the parsed value against ``choices`` – save-time runs the
        # parser too, so e.g. ``"010"`` (parsed → 10) must match ``"10"``, and
        # a case-blind parser's ``"Simple"`` match ``"simple"``, to keep blur
        # and save in lockstep.
        canonical = str(parsed) if isinstance(parsed, (int, float, str)) and not isinstance(parsed, bool) else value
        if canonical not in rule.choices:
            return rule.human_error
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        # NaN / inf parse fine but ``__post_init__``'s _coerce_float rejects
        # them to the field default; surface that here so blur matches save
        # instead of reporting a non-finite value as "valid".
        if isinstance(parsed, float) and not math.isfinite(parsed):
            return _resolved_type_error(rule)
        # ``_as_positive_int`` silently clamps inputs < 1 to 1 to match
        # save-time behaviour. Without re-parsing through the unclamped
        # ``_as_int``, a typed ``0`` would pass the blur check (1 >= lo=1)
        # but visibly jump to ``1`` on the next render – confusing for
        # an operator who expected the form to flag the typo. Compare
        # bounds against the unclamped value so blur surfaces the same
        # error the save-time clamp silently corrects.
        bound_value: float = parsed
        if rule.parser is _as_positive_int:
            unclamped = _as_int(value, _UNCOERCIBLE)
            # pragma: no branch – ``_as_positive_int`` and ``_as_int``
            # share the same int coercion path. If ``parsed`` made it
            # past the earlier ``parsed is _UNCOERCIBLE`` guard, the
            # value is int-coercible and ``_as_int`` cannot return the
            # sentinel here. The False arm is defensive only.
            if unclamped is not _UNCOERCIBLE:  # pragma: no branch
                bound_value = unclamped
        if rule.lo is not None and bound_value < rule.lo:
            return rule.human_error
        if rule.hi is not None and bound_value > rule.hi:
            return rule.human_error
    if section == "camera" and field in _LENS_FIELDS:
        limit_err = _lens_limit_error(field, parsed, context, cfg)
        if limit_err is not None:
            return limit_err
    if rule.custom is not None:
        custom_err = rule.custom(value, cfg)
        if custom_err is not None:
            return custom_err
    if rule.sibling_check is not None:
        return rule.sibling_check(value, context or {})
    return None


def note(
    section: str,
    field: str,
    raw: Any,
    *,
    context: Mapping[str, Any] | None = None,
) -> str | None:
    """Return advisory text for cross-field auto-corrections, or None.

    Notes are advisory: they DO NOT set ``aria-invalid`` or gate Save.
    The server-side ``__post_init__`` chain still repairs the value on
    save. The web UI renders notes in a sibling ``<span class="field-note">``.
    """
    rule = FIELD_RULES.get(section, {}).get(field)
    if rule is None:
        return None
    value = _normalize_input(rule, raw)

    # Empty-with-fallback: psn identity defaults snap back if the operator
    # clears them. Surface as advisory so they understand what will save.
    if not value:
        if section in ("psn", "general") and field == "psn_system_name":
            return f"Empty value will be replaced with {_DEFAULT_PSN_SYSTEM_NAME!r}."
        if section in ("psn", "general") and field == "psn_mcast_ip":
            return f"Empty value will be replaced with {_DEFAULT_PSN_MCAST_IP!r}."
        return None

    if section == "movement" and field == "max_speed" and context is not None:
        max_val = _as_float(value, _UNCOERCIBLE)
        if max_val is _UNCOERCIBLE:
            return None
        min_raw = context.get("min_speed")
        if min_raw is None:
            return None
        min_val = _as_float(min_raw, _UNCOERCIBLE)
        if min_val is _UNCOERCIBLE:
            return None
        if max_val < min_val:
            return f"Will be raised to match Min Speed ({min_val})."
        return None

    if section == "detection" and field == "inference_size":
        size = _as_int(value, _UNCOERCIBLE)
        if size is _UNCOERCIBLE:
            return None
        if size < 160:
            return "Will be raised to 160 (minimum)."
        if size % 32 != 0:
            rounded = max(160, (size // 32) * 32)
            return f"Will be rounded down to {rounded} (multiple of 32)."
        return None

    return None


# Custom validators that read from ``AppConfig`` (e.g. allow-list checks).
# The ``/api/validate`` endpoint uses this set to decide whether to load
# the TOML config for a given blur – most validators ignore ``cfg``, and
# loading it on every keystroke (with ``hx-trigger="blur changed delay:200ms"``)
# turned the endpoint into per-keystroke disk I/O. Currently empty (no
# validator consults ``cfg``); kept as the seam for future cfg-aware rules.
_CFG_USING_VALIDATORS: frozenset[_CustomValidator] = frozenset()


# Fields whose check reads the saved config outside their rule: the lens reads a
# sibling left empty as the value the save keeps.
_CFG_USING_FIELDS: frozenset[tuple[str, str]] = frozenset(("camera", name) for name in _LENS_FIELDS)


def needs_cfg(section: str, field: str) -> bool:
    """True iff ``validate`` would actually consult ``cfg`` for this field."""
    rule = FIELD_RULES.get(section, {}).get(field)
    return rule is not None and (rule.custom in _CFG_USING_VALIDATORS or (section, field) in _CFG_USING_FIELDS)


__all__ = [
    "FIELD_RULES",
    "FieldRule",
    "needs_cfg",
    "note",
    "validate",
]
