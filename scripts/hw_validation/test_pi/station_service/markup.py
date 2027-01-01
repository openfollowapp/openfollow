# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""HTML in which every text is shown as it is, unless a tag was made for it here."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from html import escape
from typing import Any

VOID = {"br", "hr", "img", "input", "link", "meta"}


class Markup(str):
    """Text that is HTML already; only this module makes it."""

    __slots__ = ()


def text(content: Any) -> Markup:
    """``content`` for the inside of a tag: a text, a number, tags, or a list of them; ``None`` is nothing."""
    if isinstance(content, Markup):
        return content
    if content is None or content is False:
        return Markup("")
    if isinstance(content, Iterable) and not isinstance(content, str):
        return Markup("".join(map(text, content)))
    return Markup(escape(str(content)))


def _attributes(given: dict[str, Any]) -> str:
    """``cls`` is ``class``, ``hx_get`` is ``hx-get``; one that is ``True`` has no value, ``None`` leaves it out."""
    words = ""
    for name, value in given.items():
        if value is None or value is False:
            continue
        name = "class" if name == "cls" else name.strip("_").replace("_", "-")
        words += f" {name}" if value is True else f' {name}="{escape(str(value))}"'
    return words


def tag(name: str, *content: Any, **attributes: Any) -> Markup:
    begin = f"<{name}{_attributes(attributes)}>"
    return Markup(begin if name in VOID else f"{begin}{text(content)}</{name}>")


class _Tags:
    """``tags.div("text", cls="p-4")``"""

    def __getattr__(self, name: str) -> Callable[..., Markup]:
        return lambda *content, **attributes: tag(name, *content, **attributes)


tags = _Tags()
