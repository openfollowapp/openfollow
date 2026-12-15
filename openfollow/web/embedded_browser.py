# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""How the web server recognises the Operator Screen's embedded browser."""

from __future__ import annotations

# Added to the embedded browser's user agent as ``<name>/<version>``.
APPLICATION_NAME = "OpenFollow-OperatorScreen"

_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def is_embedded_browser(remote_addr: str, user_agent: str) -> bool:
    """True for a loopback connection whose user agent names the embedded browser.

    Loopback alone is not enough: any other browser on the same machine connects through it too.
    """
    if remote_addr.strip() not in _LOOPBACK:
        return False
    return any(token.split("/", 1)[0] == APPLICATION_NAME for token in user_agent.split())
