# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The fully qualified domain name an operator gives a station on a venue network.

One rule for every surface that reads or writes it: the config load, the web form, the
web server's accepted hosts and the HUD. Never resolved: the station only compares it.
On macOS the Mac's own settings name it, and the station only reads it.
"""

from __future__ import annotations

import logging
import re
import socket
import sys

from openfollow import quiet_reads
from openfollow.mdns_host import mdns_label

logger = logging.getLogger(__name__)

FQDN_MAX_LEN = 253
# What an operator may type: the name plus the root's trailing dot.
FQDN_INPUT_MAX_LEN = FQDN_MAX_LEN + 1

_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_LABEL_MAX_LEN = 63


def canonical_host(raw: str) -> str:
    """*raw* as compared: trimmed, lower case, without the root's trailing dot."""
    host = raw.strip().lower()
    return host[:-1] if host.endswith(".") else host


def fqdn_problem(raw: str) -> str | None:
    """Why *raw* cannot be a station FQDN, or None when it can. A blank name is allowed."""
    if not raw.strip():
        return None
    # A bare root (``.``) canonicalises to blank, but it was typed: refuse it, never clear.
    name = canonical_host(raw)
    if len(name) > FQDN_MAX_LEN:
        return f"A name is at most {FQDN_MAX_LEN} characters."
    labels = name.split(".")
    if len(labels) < 2:
        return "Enter the full name with its domain, such as of-1.stage.example.com."
    for label in labels:
        if len(label) > _LABEL_MAX_LEN:
            return f"Each part between dots is at most {_LABEL_MAX_LEN} characters."
        if not _LABEL_RE.fullmatch(label):
            return "Use only letters, digits and hyphens between the dots, and no hyphen at the start or end of a part."
    if labels[-1].isdigit():
        return "Enter a name, not an IP address."
    if labels[-1] == "local":
        return "Names under .local are mDNS names, and the station already answers to its own."
    return None


# Every web request loads the config, so a refused value is reported once, not per load.
_reported: set[str] = set()


def normalize_fqdn(raw: object) -> str:
    """*raw* as stored: the canonical name, or blank for anything that is not a valid FQDN."""
    problem = fqdn_problem(raw) if isinstance(raw, str) else "not text"
    if problem is None:
        return canonical_host(str(raw))
    if raw not in (None, "") and not quiet_reads.active() and repr(raw) not in _reported:
        _reported.add(repr(raw))
        logger.warning("Ignoring station_fqdn %r: %s", raw, problem)
    return ""


def mdns_name(wait_s: float = 0.0) -> str:
    """``<hostname>.local``, or "" when the host has no usable name.

    The name mDNS publishes now, never the station slug the config asks for: when the
    rename was skipped, the desired name is an address avahi never answers on. *wait_s*
    bounds the wait for macOS's first read of it (see ``mdns_host``).
    """
    name = mdns_label(wait_s)
    return f"{name}.local" if name and name != "localhost" else ""


def macos_owns_fqdn() -> bool:
    """True where the system names the station and its config does not."""
    return sys.platform == "darwin"


def system_fqdn() -> str:
    """The host's own name when it is a station FQDN, else "".

    On macOS that is the HostName set by ``scutil``, else the name the network gave the Mac,
    else ``<LocalHostName>.local``, which is not one. Read live: it follows the network.
    """
    name = canonical_host(socket.gethostname())
    return name if name and fqdn_problem(name) is None else ""


def fqdn_in_use(configured: str) -> str:
    """The FQDN the station answers to and shows: the system's on macOS, else *configured*."""
    return system_fqdn() if macos_owns_fqdn() else configured


def web_ui_host(fqdn: str) -> str:
    """The name an operator opens the web UI by: *fqdn* when set, else the mDNS name."""
    return fqdn or mdns_name()
