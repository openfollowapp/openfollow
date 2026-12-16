# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""The axis settings on the Output tab: saving them, and the Sent As line."""

from __future__ import annotations

import pytest

from openfollow.configuration import AppConfig, load_config
from tests.test_web_network_write import _get, _post, net_server  # noqa: F401 - fixture

pytestmark = pytest.mark.integration


def _saved(tmp_path) -> AppConfig:  # noqa: ANN001
    return load_config(str(tmp_path / "config.toml"))


def test_the_psn_form_saves_the_axes_and_an_unticked_switch_turns_off(net_server, tmp_path) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    status, body = _post(base, "/section/psn", {"psn_axes_up": "y_upstage", "psn_axes_flip_x": "on"})
    assert status == 200
    assert _saved(tmp_path).psn_axis_map.code == "-X,Z,Y"
    assert "X = <strong>Stage right</strong>" in body

    _post(base, "/section/psn", {"psn_axes_up": "y_upstage"})
    assert _saved(tmp_path).psn_axis_map.code == "X,Z,Y"


@pytest.mark.parametrize("section", ["otp_output", "rttrpm_output"])
def test_an_output_form_saves_its_own_axes(net_server, tmp_path, section: str) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    status, _body = _post(base, f"/section/{section}", {"axes_up": "y_toward_audience", "axes_swap_xy": "on"})
    assert status == 200
    saved = _saved(tmp_path)
    assert getattr(saved, section).axis_map.code == "Z,X,-Y"
    assert saved.psn_axis_map.is_identity

    _post(base, f"/section/{section}", {"axes_up": "y_toward_audience"})
    assert getattr(_saved(tmp_path), section).axis_map.code == "X,Z,-Y"


def test_a_crafted_up_axis_is_saved_as_z_up(net_server, tmp_path) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    _post(base, "/section/otp_output", {"axes_up": "sideways", "axes_flip_z": "on"})
    assert _saved(tmp_path).otp_output.axis_map.code == "X,Y,-Z"


@pytest.mark.parametrize(
    ("section", "id_prefix", "prefix"),
    [("psn", "psn", "psn_axes_"), ("otp_output", "otp-output", "axes_"), ("rttrpm_output", "rttrpm-output", "axes_")],
)
def test_each_output_shows_its_axes_behind_advanced(net_server, section: str, id_prefix: str, prefix: str) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    _status, body = _get(base, f"/section/{section}")
    advanced = body[body.index(f'id="{id_prefix}-advanced"') :]
    assert f'name="{prefix}up"' in advanced
    assert '<option value="z" selected>Z up (default)</option>' in advanced
    assert f'id="{id_prefix}-axes-sent-as" role="status" aria-live="polite"' in advanced
    assert f'hx-target="#{id_prefix}-axes-sent-as" hx-swap="innerHTML"' in advanced
    assert f'hx-get="/section/{section}/axes-sent-as"' in advanced


def test_sent_as_follows_the_settings_before_they_are_saved(net_server, tmp_path) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    status, body = _get(base, "/section/psn/axes-sent-as?psn_axes_up=y_toward_audience&psn_axes_flip_x=on")
    assert status == 200
    assert [line.strip() for line in body.splitlines() if "<span>" in line] == [
        "<span>X = <strong>Stage right</strong></span>",
        "<span>Y = <strong>Up</strong></span>",
        "<span>Z = <strong>Downstage</strong></span>",
    ]
    # Only the contents: the live region stays in place, so a screen reader announces the change.
    assert "axes-sent-as" not in body
    assert _saved(tmp_path).psn_axis_map.is_identity


def test_sent_as_reads_an_output_section_by_its_own_field_names(net_server) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    _status, body = _get(base, "/section/rttrpm_output/axes-sent-as?axes_swap_xy=on&psn_axes_flip_x=on")
    assert "X = <strong>Upstage</strong>" in body


@pytest.mark.parametrize("section", ["osc", "general", "nonsense"])
def test_sent_as_is_refused_for_a_section_without_axes(net_server, section: str) -> None:  # noqa: ANN001, F811
    _fake, base = net_server
    status, _body = _get(base, f"/section/{section}/axes-sent-as")
    assert status == 404
