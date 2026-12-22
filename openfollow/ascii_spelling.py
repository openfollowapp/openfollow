# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The ASCII spelling of an operator-typed name, the one rule for every script."""

from __future__ import annotations

import unicodedata

from anyascii import anyascii


def ascii_spelling(text: str) -> str:
    """``text`` with each character in its nearest ASCII spelling: ``Straße`` → ``Strasse``.

    A character with no ASCII spelling stays as it is, for the caller's own
    character set to turn into its separator, so a non-empty name never
    spells to nothing. NFC first, so a decomposed ``u`` + diaeresis is ``u``.
    """
    return "".join(anyascii(char) or char for char in unicodedata.normalize("NFC", text))
