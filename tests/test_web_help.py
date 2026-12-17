# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the inline help system: ``render_help_markdown`` renderer with
raw-HTML escaping, the per-platform text of ``render_help_doc``, ``data-help``
section markup with a backing-doc packaging guard, and the ``/help/<id>.html``
route (slug allow-list, 404s, content type, platform).
"""

from __future__ import annotations

import re
import sys
import urllib.error
import urllib.request

import pytest
from bottle import template

import openfollow.web.discovery as discovery_module
from openfollow.button_names import STYLE_TITLES, SYMBOL_SHAPES, ButtonNameStyle, button_label, button_symbol
from openfollow.configuration import AppConfig, ControllerConfig
from openfollow.web import _md
from openfollow.web import routes as _routes_module
from openfollow.web import server as _server_module  # noqa: F401 – registers tpl path
from openfollow.web._md import PLATFORMS, platform_variants, render_help_doc, render_help_markdown, station_platform
from openfollow.web.routes import _WEB_HELP_DIR
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port

_TEMPLATES_DIR = _WEB_HELP_DIR.parent / "templates"
_HELP_DOCS = sorted(_WEB_HELP_DIR.glob("*.md"))


def _doc_variants(doc) -> dict[str, str]:
    """What each platform reads of ``doc``: one shared text when it has no platform block."""
    text = doc.read_text(encoding="utf-8")
    return platform_variants(text) or {"all": text}


# ---------------------------------------------------------------------------
# Renderer (unit)
# ---------------------------------------------------------------------------


class TestRenderHelpMarkdown:
    pytestmark = pytest.mark.unit

    def test_a_button_symbols_alt_text_is_escaped_once(self) -> None:
        html = render_help_markdown("![A & B](button:cross)")
        assert '<span class="visually-hidden">A &amp; B</span>' in html
        assert "&amp;amp;" not in html

    def test_renders_heading(self) -> None:
        assert "<h1>" in render_help_markdown("# Camera")

    def test_renders_list(self) -> None:
        html = render_help_markdown("- one\n- two")
        assert "<ul>" in html and "<li>" in html

    def test_renders_bold(self) -> None:
        assert "<strong>" in render_help_markdown("**required**")

    def test_renders_table(self) -> None:
        md = "| A | B |\n| - | - |\n| 1 | 2 |"
        assert "<table>" in render_help_markdown(md)

    def test_escapes_raw_html(self) -> None:
        # Fragment is injected via innerHTML, so raw HTML must be escaped, not
        # passed through as live markup.
        html = render_help_markdown("<script>alert(1)</script>")
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_handles_empty_input(self) -> None:
        assert render_help_markdown("").strip() == ""

    @pytest.mark.parametrize(
        "md",
        [
            "[the docs](https://openfollow.app/docs)",
            "<https://openfollow.app/docs>",
            "[a page](http://example.invalid/page)",
        ],
    )
    def test_an_external_link_opens_in_a_new_tab(self, md: str) -> None:
        # Followed in place it would take the station's own page away.
        [anchor] = re.findall(r"<a [^>]*>", render_help_markdown(md))
        assert 'target="_blank"' in anchor
        assert 'rel="noopener noreferrer"' in anchor

    @pytest.mark.parametrize("md", ["[Diagnostics](#diagnostics-section)", "[General](/section/general)"])
    def test_a_link_within_the_station_stays_in_the_page(self, md: str) -> None:
        [anchor] = re.findall(r"<a [^>]*>", render_help_markdown(md))
        assert "target=" not in anchor


class TestHelpSections:
    """A ``###`` heading opens a section the drawer shows closed."""

    pytestmark = pytest.mark.unit

    def test_the_heading_and_first_paragraph_are_the_row(self) -> None:
        html = render_help_markdown("### RTSP\n\nIP cameras.\n\n- **URL** – the address")
        assert html.startswith(
            '<details class="help-more"><summary><b>RTSP</b><span>IP cameras.</span></summary>'
            '<div class="help-more-content"><ul>'
        )
        assert "<details open" not in html

    @pytest.mark.parametrize(
        "body",
        ["- a list first", "| A |\n| - |\n| 1 |", "A paragraph\n- running into a list", "> a quote"],
        ids=["list", "table", "paragraph-and-list", "quote"],
    )
    def test_a_section_not_opening_with_one_paragraph_has_no_summary(self, body: str) -> None:
        html = render_help_markdown(f"### Title\n\n{body}")
        assert '<summary><b>Title</b></summary><div class="help-more-content">' in html

    @pytest.mark.parametrize("heading", ["# Next", "## Next", "### Next"])
    def test_a_section_ends_at_the_next_heading(self, heading: str) -> None:
        html = render_help_markdown(f"### First\n\nOne.\n\n- inside\n\n{heading}\n\nafter")
        first = html.split("</details>", 1)
        assert "inside" in first[0] and "after" not in first[0]
        assert "after" in first[1]

    def test_a_fourth_level_heading_stays_inside(self) -> None:
        html = render_help_markdown("### First\n\n#### Sub\n\ntext")
        assert html.count("<details") == 1 and "<h4>Sub</h4>" in html.split("</details>")[0]

    def test_a_heading_inside_a_code_block_opens_nothing(self) -> None:
        html = render_help_markdown("```\n### not a section\n```")
        assert "<details" not in html and "### not a section" in html

    def test_text_before_and_after_keeps_its_markup(self) -> None:
        html = render_help_markdown("# Doc\n\nIntro.\n\n### S\n\nx\n\n## After\n\nend")
        assert html.startswith("<h1>Doc</h1>\n<p>Intro.</p>")
        assert html.endswith("<h2>After</h2>\n<p>end</p>\n")

    def test_title_and_summary_are_escaped(self) -> None:
        html = render_help_markdown("### <b>x</b>\n\n<script>alert(1)</script>\n\nbody")
        assert "<script>" not in html and "<b>x</b>" not in html
        assert "&lt;script&gt;" in html and "&lt;b&gt;x&lt;/b&gt;" in html

    def test_a_title_markdown_reads_as_a_list_is_kept_as_written(self) -> None:
        assert "<summary><b>1. &lt;Lens&gt;</b>" in render_help_markdown("### 1. <Lens>\n\n- a")


class TestPlatformBlocks:
    """``::: linux`` / ``::: macos`` blocks: each platform reads the shared text plus its own."""

    pytestmark = pytest.mark.unit

    _DOC = "# Station\n\nShared.\n\n::: linux\nOn a Pi.\n:::\n\n::: macos\nOn a Mac.\n:::\n\nAfter."

    def test_each_platform_reads_the_shared_text_and_its_own(self) -> None:
        variants = platform_variants(self._DOC)
        assert variants is not None
        assert "Shared." in variants["linux"] and "After." in variants["linux"]
        assert "On a Pi." in variants["linux"] and "On a Mac." not in variants["linux"]
        assert "On a Mac." in variants["macos"] and "On a Pi." not in variants["macos"]
        assert ":::" not in variants["linux"] + variants["macos"]

    def test_a_doc_without_blocks_renders_as_before(self) -> None:
        text = "# Grid\n\nOne text for both.\n\n### More\n\nx"
        assert platform_variants(text) is None
        assert render_help_doc(text, "macos") == render_help_markdown(text)

    @pytest.mark.parametrize("platform", PLATFORMS)
    def test_the_named_platform_shows_and_the_other_is_hidden(self, platform) -> None:
        html = render_help_doc(self._DOC, platform)
        for name in PLATFORMS:
            hidden = "" if name == platform else " hidden"
            assert f'<div class="help-variant" data-platform="{name}"{hidden}>' in html
        shown = html.split(f'data-platform="{platform}">', 1)[1].split("</div>", 1)[0]
        assert ("On a Pi." if platform == "linux" else "On a Mac.") in shown

    @pytest.mark.parametrize(("switch", "marked"), [(False, False), (True, True)])
    def test_the_fragment_offers_the_switch_only_while_it_is_on(self, monkeypatch, switch, marked) -> None:
        monkeypatch.setattr(_md, "PLATFORM_SWITCH", switch)
        html = render_help_doc(self._DOC, "linux")
        assert html.startswith('<div class="help-variants" data-platform-switch>') is marked
        assert html.startswith('<div class="help-variants">') is not marked

    def test_a_block_inside_a_section_stays_in_that_section(self) -> None:
        html = render_help_doc("### On the station\n\nSummary.\n\n::: macos\nIts own name.\n:::\n", "macos")
        linux, mac = html.split('data-platform="macos"', 1)
        assert '<div class="help-more-content"><p>Its own name.</p>' in mac
        assert "Its own name." not in linux

    def test_raw_html_in_a_block_stays_inert(self) -> None:
        html = render_help_doc("::: linux\n<script>alert(1)</script>\n:::\n", "linux")
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_a_block_line_inside_a_code_fence_is_text(self) -> None:
        text = "```\n::: windows\n```\n"
        assert platform_variants(text) is None

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("::: windows\nx\n:::\n", "unknown platform 'windows'"),
            ("::: macOS\nx\n:::\n", "unknown platform 'macOS'"),
            ("::: linux extra\nx\n:::\n", "unknown platform 'linux extra'"),
            ("::: linux\nx\n", "never closed"),
            ("::: linux\n::: macos\nx\n:::\n:::\n", "opens inside the block"),
            ("text\n:::\n", "closes no platform block"),
            ("::: macos\n\n:::\n", "is empty"),
        ],
        ids=["unknown", "wrong-case", "trailing-word", "unclosed", "nested", "stray-close", "empty"],
    )
    def test_a_malformed_block_is_refused(self, text, message) -> None:
        with pytest.raises(ValueError, match=re.escape(message)):
            platform_variants(text)

    @pytest.mark.parametrize(("sys_platform", "expected"), [("darwin", "macos"), ("linux", "linux")])
    def test_the_station_platform_follows_the_os(self, monkeypatch, sys_platform, expected) -> None:
        monkeypatch.setattr(sys, "platform", sys_platform)
        assert station_platform() == expected


class TestHelpDocPlatforms:
    """Every drawer parses and gives each platform some text."""

    pytestmark = pytest.mark.unit

    @pytest.mark.parametrize("platform", PLATFORMS)
    @pytest.mark.parametrize("doc", _HELP_DOCS, ids=lambda p: p.stem)
    def test_every_drawer_renders_for_each_platform(self, doc, platform) -> None:
        text = doc.read_text(encoding="utf-8")
        render_help_doc(text, platform)
        shown = (platform_variants(text) or {platform: text})[platform]
        assert re.sub(r"<[^>]+>", "", render_help_markdown(shown)).strip()


class TestHelpDocLength:
    """A drawer is read only while it is short: what each platform sees with every section closed stays under
    3000 characters."""

    pytestmark = pytest.mark.unit

    @pytest.mark.parametrize("doc", _HELP_DOCS, ids=lambda p: p.stem)
    def test_the_closed_drawer_is_under_3000_characters(self, doc) -> None:
        for platform, text in _doc_variants(doc).items():
            html = render_help_markdown(text)
            closed = re.sub(r'<div class="help-more-content">.*?</div></details>', "</details>", html, flags=re.S)
            length = len(re.sub(r"<[^>]+>", "", closed))
            assert length < 3000, (platform, length)


# ---------------------------------------------------------------------------
# Section markup + packaging (unit)
# ---------------------------------------------------------------------------


class TestSectionHelpAttributes:
    pytestmark = pytest.mark.unit

    def test_camera_section_opts_in(self) -> None:
        body = template("partials/camera", config=AppConfig(), saved=False)
        assert 'data-help="camera"' in body

    def test_grid_section_opts_in(self) -> None:
        body = template("partials/grid", config=AppConfig(), saved=False)
        assert 'data-help="grid"' in body

    def test_excluded_section_has_no_marker(self) -> None:
        # send_config.tpl is not rendered (include commented out in index.tpl),
        # so it carries no data-help marker and needs no doc.
        raw = (_TEMPLATES_DIR / "partials" / "send_config.tpl").read_text()
        assert "data-help=" not in raw


class TestHelpDocPackaging:
    """Every ``data-help`` id referenced in a template has a backing doc."""

    pytestmark = pytest.mark.unit

    def test_every_referenced_help_id_has_a_doc(self) -> None:
        referenced: set[str] = set()
        for tpl in _TEMPLATES_DIR.rglob("*.tpl"):
            referenced.update(re.findall(r'data-help(?:-open)?="([a-z0-9_-]+)"', tpl.read_text()))
        assert referenced, "expected at least one data-help reference (camera, grid)"
        missing = {doc_id for doc_id in referenced if not (_WEB_HELP_DIR / f"{doc_id}.md").is_file()}
        assert not missing, f"data-help ids without a help/<id>.md doc: {sorted(missing)}"


class TestHelpDocNoHtmlEntities:
    """Docs rendered with ``escape=True`` must not use HTML character entities.

    ``render_help_markdown`` escapes ``&`` so a named/numeric entity like
    ``&ndash;`` reaches the browser as the literal text ``&ndash;`` instead of
    an en-dash. The fix is to write the Unicode character (``–``) directly.
    """

    pytestmark = pytest.mark.unit

    # ``&name;`` / ``&#123;`` / ``&#x1F;`` – the trailing ``;`` keeps a bare
    # prose ampersand from matching.
    _ENTITY_RE = re.compile(r"&(#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);")

    def _mistune_rendered_docs(self) -> list:
        repo_root = _WEB_HELP_DIR.parents[2]
        return sorted(_WEB_HELP_DIR.glob("*.md")) + [repo_root / "THIRD_PARTY_NOTICES.md"]

    def test_no_entities_in_rendered_docs(self) -> None:
        offenders: dict[str, list[str]] = {}
        for doc in self._mistune_rendered_docs():
            if not doc.is_file():
                continue
            hits = self._ENTITY_RE.findall(doc.read_text(encoding="utf-8"))
            if hits:
                offenders[doc.name] = hits
        assert not offenders, (
            "HTML entities in escape-rendered docs render as literal text; "
            f"use the Unicode character instead: {offenders}"
        )


class TestHelpDocImageAssets:
    """Every image a help doc references is a bundled local asset, served by
    the ``/assets/<path>`` route. Guards the offline contract – no CDN image,
    no broken icon on a show LAN – and catches a renamed/missing SVG.
    """

    pytestmark = pytest.mark.unit

    _IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")

    def test_help_images_are_bundled_local_assets(self) -> None:
        from openfollow.web.routes import _WEB_STATIC_DIR

        offenders: dict[str, list[str]] = {}
        for doc in sorted(_WEB_HELP_DIR.glob("*.md")):
            for src in self._IMG_RE.findall(doc.read_text(encoding="utf-8")):
                if src.startswith("button:"):
                    # A gamepad button symbol, drawn inline: no asset to fetch.
                    if src.removeprefix("button:") not in SYMBOL_SHAPES:
                        offenders.setdefault(doc.name, []).append(f"unknown symbol: {src}")
                elif not src.startswith("/assets/"):
                    offenders.setdefault(doc.name, []).append(f"non-local: {src}")
                elif not (_WEB_STATIC_DIR / src[len("/assets/") :]).is_file():
                    offenders.setdefault(doc.name, []).append(f"missing: {src}")
        assert not offenders, f"help image refs must be bundled under web/static: {offenders}"


class TestGamepadDrawings:
    """The Gamepad drawer's drawings label the default bindings by each family's printed names."""

    pytestmark = pytest.mark.unit

    _ACTIONS = {
        "btn_move_z_down": "Lower the marker (Z−)",
        "btn_move_z_up": "Raise the marker (Z+)",
        "btn_speed_down": "Slower",
        "btn_speed_up": "Faster",
        "btn_settings": "Settings menu",
        "btn_toggle_help": "Show the key list",
        "btn_reset": "Reset the marker",
        "btn_menu_confirm": "Confirm in a menu",
        "btn_menu_cancel": "Cancel in a menu",
    }

    @staticmethod
    def _labels(svg: str) -> dict[str, str]:
        """Each bold button name with the action line drawn under it."""
        texts = re.findall(r'<text [^>]*font-weight="(\d+)"[^>]*>([^<]*)</text>', svg)
        return {
            name: action
            for (weight, name), (next_weight, action) in zip(texts, texts[1:], strict=False)
            if weight == "700" and next_weight == "400"
        }

    @pytest.mark.parametrize(
        ("drawing", "style"),
        [("gamepad-xbox.svg", ButtonNameStyle.XBOX), ("gamepad-playstation.svg", ButtonNameStyle.PLAYSTATION)],
    )
    def test_each_default_binding_is_labelled_with_its_action(self, drawing: str, style: ButtonNameStyle) -> None:
        from openfollow.web.routes import _WEB_STATIC_DIR

        defaults = ControllerConfig()
        labels = self._labels((_WEB_STATIC_DIR / "help" / drawing).read_text(encoding="utf-8"))
        expected = {button_label(getattr(defaults, field), style): action for field, action in self._ACTIONS.items()}
        unused = "left" if defaults.move_xy_stick == "right" else "right"
        expected[f"{defaults.move_xy_stick.capitalize()} stick"] = "Move the marker on stage"
        expected[f"{unused.capitalize()} stick"] = "(not used)"
        assert (defaults.btn_prev_marker, defaults.btn_next_marker) == ("DPAD_LEFT", "DPAD_RIGHT")
        expected["D-pad left / right"] = "Previous / next marker"
        assert labels == expected

    def test_the_gamepad_drawer_shows_both_drawings(self) -> None:
        html = render_help_markdown((_WEB_HELP_DIR / "gamepad.md").read_text(encoding="utf-8"))
        assert '<img src="/assets/help/gamepad-xbox.svg"' in html
        assert '<img src="/assets/help/gamepad-playstation.svg"' in html


# ---------------------------------------------------------------------------
# Route (integration – live server)
# ---------------------------------------------------------------------------


def _get(base: str, path: str) -> tuple[int, str, str]:
    """GET ``path``; return ``(status, body, content_type)``."""
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
            return r.status, r.read().decode(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers.get("Content-Type", "")


@pytest.fixture()
def live_server(tmp_path, monkeypatch):
    """ConfigWebServer on a free localhost port; beacon I/O stubbed out."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(tmp_path / "config.toml"),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
        )
    ) as (_server, base):
        yield base


class TestGamepadButtonNameTable:
    """The drawer's reference table says what each Button Names choice shows."""

    pytestmark = pytest.mark.unit

    _ROWS = ("A", "B", "X", "Y", "LB", "RB", "LT", "RT", "BACK", "START")
    _STYLES = (ButtonNameStyle.STANDARD, ButtonNameStyle.XBOX, ButtonNameStyle.PLAYSTATION, ButtonNameStyle.NINTENDO)

    @staticmethod
    def _cells() -> list[list[str]]:
        text = (_WEB_HELP_DIR / "gamepad.md").read_text(encoding="utf-8")
        section = text.split("## Button Names", 1)[1].split("\n## ", 1)[0]
        rows = [line for line in section.splitlines() if line.startswith("|")]
        return [[c.strip() for c in r.strip("|").split("|")] for r in rows]

    def test_the_columns_are_the_four_choices(self) -> None:
        assert self._cells()[0] == [STYLE_TITLES[style] for style in self._STYLES]

    @pytest.mark.parametrize("row", range(10))
    @pytest.mark.parametrize("column", range(4))
    def test_each_cell_names_the_button_as_that_choice_shows_it(self, row: int, column: int) -> None:
        cell = self._cells()[row + 2][column]
        button, style = self._ROWS[row], self._STYLES[column]
        word = button_label(button, style, short=style is not ButtonNameStyle.STANDARD)
        symbol = button_symbol(button, style)
        if symbol is not None:
            assert cell == f"![](button:{symbol}) {word}"
        elif (
            spelled := button_label(button, style, short=style is not ButtonNameStyle.STANDARD, spelled=True)
        ) != word:
            # Nintendo's marks, spelled as the web shows them.
            assert cell == f"{spelled} ({word})"
        elif style is ButtonNameStyle.STANDARD and button_label(button, style) != word:
            assert cell == f"{word} ({button_label(button, style)})"
        else:
            assert cell == word


class TestHelpRoute:
    pytestmark = pytest.mark.integration

    def test_renders_bundled_doc(self, live_server) -> None:
        status, body, ctype = _get(live_server, "/help/camera.html")
        assert status == 200
        assert "text/html" in ctype
        assert "<h1>Camera &amp; Lens Calibration</h1>" in body

    def test_the_gamepad_doc_draws_button_symbols_inline(self, live_server) -> None:
        status, body, _ = _get(live_server, "/help/gamepad.html")
        assert status == 200
        names = body.split("<h2>Button Names</h2>", 1)[1].split("<h2>", 1)[0]
        assert names.count('<svg class="btn-symbol-icon"') == 6
        assert '<td><span class="btn-symbol"><svg' in names
        assert "</svg></span> Cross</td>" in names
        assert "<img" not in names

    def test_underscore_id_doc(self, live_server) -> None:
        # Slug allow-list permits underscores (e.g. video_source).
        status, body, ctype = _get(live_server, "/help/video_source.html")
        assert status == 200
        assert "text/html" in ctype

    def test_the_video_source_doc_folds_each_source_type(self, live_server) -> None:
        status, body, _ = _get(live_server, "/help/video_source.html")
        assert status == 200
        for name in ("RTSP", "SRT", "RTP", "USB Camera", "Pi Camera", "Media Gallery"):
            assert f'<details class="help-more"><summary><b>{name}</b><span>' in body

    @pytest.mark.parametrize(
        ("query", "shown"), [("", "macos"), ("?platform=linux", "linux"), ("?platform=macos", "macos")]
    )
    def test_a_doc_opens_on_the_station_platform_unless_another_is_asked(
        self, live_server, tmp_path, monkeypatch, query, shown
    ) -> None:
        help_dir = tmp_path / "help"
        help_dir.mkdir()
        (help_dir / "station.md").write_text("Shared.\n\n::: linux\nPi.\n:::\n\n::: macos\nMac.\n:::\n", "utf-8")
        monkeypatch.setattr(_routes_module, "_WEB_HELP_DIR", help_dir)
        monkeypatch.setattr(_routes_module, "station_platform", lambda: "macos")
        status, body, _ = _get(live_server, f"/help/station.html{query}")
        assert status == 200
        for name in PLATFORMS:
            hidden = "" if name == shown else " hidden"
            assert f'<div class="help-variant" data-platform="{name}"{hidden}>' in body

    @pytest.mark.parametrize("value", ["windows", "", "Linux"])
    def test_an_unknown_platform_is_refused(self, live_server, value) -> None:
        status, _, _ = _get(live_server, f"/help/camera.html?platform={value}")
        assert status == 400

    def test_a_missing_doc_is_404_whatever_the_platform(self, live_server) -> None:
        status, _, _ = _get(live_server, "/help/doesnotexist.html?platform=windows")
        assert status == 404

    def test_missing_doc_404(self, live_server) -> None:
        status, _, _ = _get(live_server, "/help/doesnotexist.html")
        assert status == 404

    def test_malformed_id_404(self, live_server) -> None:
        # Uppercase fails the slug allow-list before any filesystem access.
        status, _, _ = _get(live_server, "/help/Bad.html")
        assert status == 404

    def test_dotted_id_404(self, live_server) -> None:
        # Dotted id (path-traversal payload) is rejected by the slug regex.
        status, _, _ = _get(live_server, "/help/a.b.html")
        assert status == 404
