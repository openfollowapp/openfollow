# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Render help Markdown (``openfollow/web/help/*.md``) to HTML fragments.

``escape=True`` escapes any raw inline/block HTML in the source, keeping the
rendered fragment inert (no live ``<script>``). The ``table`` plugin enables
the only non-core Markdown construct the help docs use. An image whose URL is
``button:<symbol>`` is a gamepad button symbol, drawn inline in the text colour.

A ``### Heading`` opens a section the drawer shows closed, up to the next
heading of level 1–3: the heading is its title and a first paragraph, if the
section starts with one, its summary line.

Lines between ``::: linux`` and ``:::`` (or ``::: macos``) are that platform's
text. :func:`render_help_doc` renders a doc that has any into one variant per
platform, each holding the shared text plus its own blocks.
"""

from __future__ import annotations

import html
import re
import sys
from typing import cast

import mistune

from openfollow.button_names import SYMBOL_SHAPES
from openfollow.web.button_icons import symbol_html


class _Renderer(mistune.HTMLRenderer):
    def link(self, text: str, url: str, title: str | None = None) -> str:
        html = super().link(text, url, title)
        # Followed in place, an external link would take the station's own page away.
        if url.startswith(("https://", "http://")):
            return html.replace("<a ", '<a target="_blank" rel="noopener noreferrer" ', 1)
        return html

    def image(self, text: str, url: str, title: str | None = None) -> str:
        symbol = url.removeprefix("button:")
        if url.startswith("button:") and symbol in SYMBOL_SHAPES:
            # mistune hands the alt text over escaped; symbol_html escapes it itself.
            return symbol_html(symbol, html.unescape(text))
        return super().image(text, url, title)


# Stateless renderer; reused across requests.
_render = mistune.create_markdown(renderer=_Renderer(escape=True), plugins=["table"])


_HEADING = re.compile(r"#{1,3} ")
_FENCE = re.compile(r"\s*(```|~~~)")
_ONE_PARAGRAPH = re.compile(r"<p>((?:(?!<p>|</p>).)*)</p>", re.S)


def _md(text: str) -> str:
    # mistune's ``__call__`` is typed ``str | list`` (it can emit an AST), but
    # the default HTML renderer always returns a string.
    return cast(str, _render(text))


def _paragraph(text: str) -> str | None:
    """``text`` rendered inline when it is exactly one paragraph, else ``None``."""
    match = _ONE_PARAGRAPH.fullmatch(_md(text).strip())
    return match.group(1) if match else None


def _section(title: str, lines: list[str]) -> str:
    body = "\n".join(lines).strip("\n")
    first, _, rest = body.partition("\n\n")
    summary = ""
    if first and (line := _paragraph(first)) is not None:
        summary, body = f"<span>{line}</span>", rest
    heading = _paragraph(title)
    if heading is None:
        heading = html.escape(title)
    return (
        f'<details class="help-more"><summary><b>{heading}</b>{summary}</summary>'
        f'<div class="help-more-content">{_md(body)}</div></details>\n'
    )


PLATFORMS = ("linux", "macos")
# The drawer's Linux / macOS switch, off until macOS is supported: each drawer shows the station's text only.
PLATFORM_SWITCH = False

# Any line opening with ":::" is a block line, so a misspelt one fails rather than showing as text.
_BLOCK = re.compile(r":::(.*)$")


def station_platform() -> str:
    return "macos" if sys.platform == "darwin" else "linux"


def platform_variants(text: str) -> dict[str, str] | None:
    """Each platform's text, or ``None`` when ``text`` has no platform block.

    Raises ``ValueError`` for an unknown platform, a block left open, an
    empty or nested one, and a ``:::`` that closes nothing.
    """
    variants: dict[str, list[str]] = {p: [] for p in PLATFORMS}
    current: str | None = None
    found = False
    opened_at = 0
    block: list[str] = []
    in_fence = False
    for number, line in enumerate((text or "").splitlines(), 1):
        if _FENCE.match(line):
            in_fence = not in_fence
        match = None if in_fence else _BLOCK.match(line)
        if match is None:
            for platform in PLATFORMS if current is None else (current,):
                variants[platform].append(line)
            block.append(line)
            continue
        name = match.group(1).strip()
        if current is None:
            if not name:
                raise ValueError(f"line {number}: ':::' closes no platform block")
            if name not in PLATFORMS:
                raise ValueError(f"line {number}: unknown platform {name!r}, expected one of {', '.join(PLATFORMS)}")
            current, opened_at, block, found = name, number, [], True
        elif name:
            raise ValueError(f"line {number}: '::: {name}' opens inside the block opened on line {opened_at}")
        else:
            if not "".join(block).strip():
                raise ValueError(f"line {opened_at}: the '::: {current}' block is empty")
            current = None
    if current is not None:
        raise ValueError(f"line {opened_at}: the '::: {current}' block is never closed")
    return {p: "\n".join(lines) for p, lines in variants.items()} if found else None


def render_help_doc(text: str, platform: str) -> str:
    """A help doc's fragment, showing ``platform``'s variant and holding the other ``hidden``."""
    variants = platform_variants(text)
    if variants is None:
        return render_help_markdown(text)
    parts = "".join(
        f'<div class="help-variant" data-platform="{name}"{"" if name == platform else " hidden"}>'
        f"{render_help_markdown(body)}</div>"
        for name, body in variants.items()
    )
    switch = " data-platform-switch" if PLATFORM_SWITCH else ""
    return f'<div class="help-variants"{switch}>{parts}</div>'


def render_help_markdown(text: str) -> str:
    out: list[str] = []
    plain: list[str] = []
    title: str | None = None
    section: list[str] = []
    in_fence = False
    for line in (text or "").splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        if not in_fence and _HEADING.match(line):
            if title is not None:
                out.append(_section(title, section))
                title = None
            elif plain:
                out.append(_md("\n".join(plain)))
                plain = []
            if line.startswith("### "):
                title, section = line[4:].strip(), []
                continue
        (section if title is not None else plain).append(line)
    if title is not None:
        out.append(_section(title, section))
    else:
        out.append(_md("\n".join(plain)))
    return "".join(out)
