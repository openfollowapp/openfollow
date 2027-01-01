# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""Which subscriptions a received OSC address reaches.

A received address is never used as a regular expression: one full of wildcards
can backtrack for minutes while the interpreter lock is held. Here a pattern is
walked once against a set of positions, so the work is bounded by the product
of the two lengths. The wildcards are those of OSC 1.0; the ``//`` of OSC 1.1,
which python-osc's own matching knows, is plain text here.
"""

from __future__ import annotations

import re

# Far above every address OpenFollow listens to; a longer one reaches nobody.
MAX_ADDRESS_LEN = 256

_SPECIAL = re.compile(r"[*?\[{]")


def reaches(received: str, subscribed: str) -> bool:
    """Whether a message to *received* goes to the handler of *subscribed*.

    *received* may hold OSC 1.0 wildcards (``/surface/*``). A ``*`` in
    *subscribed* stands for any text, slashes included (``/marker/*``).
    """
    if len(received) > MAX_ADDRESS_LEN:
        return False
    if received == subscribed:
        return True
    if "*" in subscribed and _subscription_matches(subscribed, received):
        return True
    return _SPECIAL.search(received) is not None and _pattern_matches(received, subscribed)


def _subscription_matches(subscribed: str, address: str) -> bool:
    """Whether the texts between the ``*`` of *subscribed* appear in *address* in order, the outer two at its ends."""
    first, *between, last = subscribed.split("*")
    if not address.startswith(first):
        return False
    at = len(first)
    for part in between:
        at = address.find(part, at)
        if at < 0:
            return False
        at += len(part)
    return len(address) - len(last) >= at and address.endswith(last)


def _pattern_matches(pattern: str, address: str) -> bool:
    """Match the OSC 1.0 address *pattern* against *address*; a malformed pattern matches nothing."""
    # Every index in *address* the pattern read so far can have got to.
    positions = {0}
    i = 0
    while i < len(pattern) and positions:
        char = pattern[i]
        i += 1
        if char == "*":
            # A run of them says no more than one.
            if pattern[i - 2 : i - 1] != "*":
                positions = _skip_any(address, positions)
        elif char in "[{":
            end = pattern.find("]" if char == "[" else "}", i)
            if end < 0:
                return False
            body = pattern[i:end]
            i = end + 1
            if char == "[":
                positions = {p + 1 for p in positions if p < len(address) and _in_class(address[p], body)}
            else:
                alternatives = set(body.split(","))
                positions = {p + len(alt) for alt in alternatives for p in positions if address.startswith(alt, p)}
        elif char == "?":
            positions = {p + 1 for p in positions if p < len(address) and address[p] != "/"}
        else:
            positions = {p + 1 for p in positions if p < len(address) and address[p] == char}
    return len(address) in positions


def _skip_any(address: str, positions: set[int]) -> set[int]:
    """Every index a ``*`` can lead to: on from each position, up to the next slash."""
    reached: set[int] = set()
    for start in positions:
        end = start
        while end not in reached:
            reached.add(end)
            if end == len(address) or address[end] == "/":
                break
            end += 1
    return reached


def _in_class(char: str, body: str) -> bool:
    """Whether *char* is in the ``[body]`` of an OSC pattern: single characters, ``a-z`` ranges, ``!`` to negate."""
    negated = body.startswith("!")
    if negated:
        body = body[1:]
    if not body or char == "/":
        return False
    found = False
    i = 0
    while i < len(body):
        if i + 2 < len(body) and body[i + 1] == "-":
            found = found or body[i] <= char <= body[i + 2]
            i += 3
        else:
            found = found or body[i] == char
            i += 1
    return found != negated
