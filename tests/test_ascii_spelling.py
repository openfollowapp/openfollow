# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The one ASCII spelling every derived name of the station uses."""

from __future__ import annotations

import pytest

from openfollow.ascii_spelling import ascii_spelling

pytestmark = pytest.mark.unit

# Private-use and unassigned code points: no script, so no ASCII spelling.
_NO_SPELLING = "\ue000\U000f0000\u0378"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ä", "a"),
        ("Ä", "A"),
        ("ö", "o"),
        ("Ö", "O"),
        ("ü", "u"),
        ("Ü", "U"),
        ("ß", "ss"),
        ("é", "e"),
        ("É", "E"),
        ("ñ", "n"),
        ("Ñ", "N"),
        ("å", "a"),
        ("Å", "A"),
        ("Москва", "Moskva"),
        ("МОСКВА", "MOSKVA"),
    ],
)
def test_a_letter_gets_its_nearest_ascii_spelling(text: str, expected: str) -> None:
    assert ascii_spelling(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bühne Links", "Buhne Links"),
        ("Straße 2", "Strasse 2"),
        ("Café Süd", "Cafe Sud"),
    ],
)
def test_a_name_keeps_everything_but_its_spelling(text: str, expected: str) -> None:
    assert ascii_spelling(text) == expected


def test_a_decomposed_letter_is_spelled_like_the_composed_one() -> None:
    assert ascii_spelling("Bu\u0308hne") == "Buhne"


@pytest.mark.parametrize("text", ["", "OpenFollow noble-bear", "Stage / FOH (1)!", "a\tb\x00"])
def test_ascii_stays_as_it_is(text: str) -> None:
    assert ascii_spelling(text) == text


def test_a_character_with_no_spelling_stays_for_the_callers_separator() -> None:
    assert ascii_spelling(f"Bühne{_NO_SPELLING}Links") == f"Buhne{_NO_SPELLING}Links"


def test_a_name_made_only_of_characters_with_no_spelling_is_never_empty() -> None:
    assert ascii_spelling(_NO_SPELLING) == _NO_SPELLING
