# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What leaves the test Pi carries no address, no host name and no stream URL."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.IGNORECASE)
MAC = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.IGNORECASE)
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\d)")
IPV6 = re.compile(r"(?<![\w:.])[0-9a-f:]*:[0-9a-f:]*:[0-9a-f:.]*(?:%\w+)?", re.IGNORECASE)
LOCAL_NAME = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:local|lan|home|internal|fritz\.box)\b", re.IGNORECASE)
JOURNAL_HOST = re.compile(r"^(\d{4}-\d\d-\d\dT\S+) \S+ (?=[^\s:]+:)", re.MULTILINE)


def _address(found: re.Match[str]) -> str:
    text = found[0].rstrip(".:") if not found[0].endswith("::") else found[0]
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return found[0]
    return f"[address]{found[0][len(text) :]}"


def clean(value: Any) -> Any:
    """``value`` with every text in it cleaned."""
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [clean(item) for item in value]
    if not isinstance(value, str):
        return value
    text = JOURNAL_HOST.sub(r"\1 station ", value)
    text = URL.sub(lambda found: f"{found[0].partition(':')[0]}://[address]", text)
    text = MAC.sub("[address]", text)
    text = IPV6.sub(_address, IPV4.sub(_address, text))
    return LOCAL_NAME.sub("[name]", text)
