# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""Which subscriptions a received OSC address reaches, wildcards included."""

from __future__ import annotations

import random

import pytest
from pythonosc.dispatcher import Dispatcher

from openfollow.osc.address_match import MAX_ADDRESS_LEN, reaches
from openfollow.osc.service import OscService

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "received, subscribed, expected",
    [
        ("/surface/lock", "/surface/lock", True),
        ("/surface/lock", "/surface/unlock", False),
        ("/surface/lock/", "/surface/lock", False),
        ("", "/surface/lock", False),
        # A * in the subscription, literal address received.
        ("/marker/12", "/marker/*", True),
        ("/marker/12/x", "/marker/*", True),
        ("/marker/12/x", "/marker/*/x", True),
        ("/marker/12/y", "/marker/*/x", False),
        ("/path/Front [left] (1+2)/active", "/path/*/active", True),
        ("/markerx12", "/marker/*", False),
        ("/marker/12/x/", "/marker/*/x", False),
        ("/marker/x", "/marker/*/x", False),
        ("/marker/1/a/2/b", "/marker/*/a/*/b", True),
        ("/marker/1/b/2/a", "/marker/*/a/*/b", False),
        ("/marker/a/a/b", "/marker/*/a/*/a/*", False),
        # OSC 1.0 wildcards in the received address.
        ("/surface/*", "/surface/lock", True),
        ("/surface/*", "/surface/unlock", True),
        ("/surface/*lock", "/surface/unlock", True),
        ("/surface/un*", "/surface/lock", False),
        ("/*/start", "/recording/start", True),
        ("/*", "/recording/start", False),
        ("/recording/st?p", "/recording/stop", True),
        ("/recording/st??p", "/recording/stop", False),
        ("/recording?start", "/recording/start", False),
        ("/recording/st[oa]p", "/recording/stop", True),
        ("/recording/st[a-p]p", "/recording/stop", True),
        ("/recording/st[a-n]p", "/recording/stop", False),
        ("/recording/st[!a-n]p", "/recording/stop", True),
        ("/recording/st[!o]p", "/recording/stop", False),
        ("/recording[!x]start", "/recording/start", False),
        ("/recording/{start,stop}", "/recording/stop", True),
        ("/recording/{start,pause}", "/recording/stop", False),
        ("/recording/st{,o}{o,}p", "/recording/stop", True),
        ("/recording/*{rt,xx}", "/recording/start", True),
        ("/marker/{1,2}/x", "/marker/*/x", True),
        # Malformed patterns reach nobody.
        ("/recording/st[op", "/recording/stop", False),
        ("/recording/{stop", "/recording/stop", False),
        ("/recording/st[]p", "/recording/stop", False),
        ("/recording/st[!]p", "/recording/stop", False),
    ],
)
def test_reaches(received: str, subscribed: str, expected: bool) -> None:
    assert reaches(received, subscribed) is expected


def test_a_subscription_of_many_wildcards_is_matched_at_once() -> None:
    received = ("/marker/" + "/x" * MAX_ADDRESS_LEN)[:MAX_ADDRESS_LEN]
    assert not reaches(received, "/marker/" + "*/x/" * 12 + "*/y")


def test_an_address_over_the_limit_reaches_nobody() -> None:
    fits = "/marker/" + "1" * (MAX_ADDRESS_LEN - len("/marker/"))
    assert reaches(fits, "/marker/*")
    assert not reaches(fits + "1", "/marker/*")


def test_well_formed_patterns_match_as_python_osc_does() -> None:
    """``//`` is left out: python-osc reads it as the wildcard of OSC 1.1, OpenFollow as plain text."""
    rng = random.Random(7)
    subscribed = ["/marker/*", "/marker/*/x", "/message", "/message/clear", "/surface/lock", "/recording/stop"]
    parts = ["*", "?", "[a-m]", "[st]", "{lock,stop}", "{r,c}", "/", "/", "m", "s", "o", "marker", "message", "1", "x"]
    for _ in range(4000):
        received = "/" + "".join(rng.choices(parts, k=rng.randint(1, 5)))
        if "//" in received:
            continue
        for address in subscribed:
            theirs = Dispatcher()
            theirs.map(address, print)
            assert reaches(received, address) is bool(list(theirs.handlers_for_address(received))), (received, address)


@pytest.mark.parametrize("received", ["//x", "//message", "//"])
def test_a_double_slash_is_no_wildcard(received: str) -> None:
    for subscribed in ("/marker/*/x", "/message", "/message/clear"):
        assert not reaches(received, subscribed)


@pytest.mark.parametrize("unit", ["*", "*?", "*{,}", "*{a,}", "*[a-z]", "{,a}", "*o"])
def test_a_pathological_address_is_matched_at_once(unit: str) -> None:
    """With backtracking none of these would end within the life of the test run."""
    svc = OscService()
    for address in ("/marker/*", "/marker/*/x", "/recording/start", "/message/clear"):
        svc.subscribe(address, print)
    received = "/" + unit * ((MAX_ADDRESS_LEN - 2) // len(unit)) + "x"
    assert len(received) <= MAX_ADDRESS_LEN
    assert list(svc._dispatcher.handlers_for_address(received)) == []
