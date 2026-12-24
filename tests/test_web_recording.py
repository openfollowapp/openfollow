# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The Recording section's routes: the gate, start and stop, the polled parts, download and delete."""

from __future__ import annotations

import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.configuration import load_config, save_config
from openfollow.recording import store
from openfollow.recording.service import RecordingRefused, RecordingService
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("every_feature_on", "recordings_end")]

_GB = 1000**3
_STARTED = "2026-12-17T19:30:05.250+01:00"
_STATION_TIME = "2026-12-18T20:00:00+01:00"


class _Control:
    """The runtime side, without a main loop: each call runs where it is made."""

    def __init__(self, root: Path) -> None:
        self.recording: RecordingService | None = RecordingService(None, root=root, free_bytes=lambda _p: 100 * _GB)
        self.refusal: str | None = None
        self.calls: list[tuple[str, str | None, str]] = []

    def start_recording(self, started_at: str | None, *, by: str) -> str:
        self.calls.append(("start", started_at, by))
        if self.refusal is not None:
            raise RecordingRefused(self.refusal)
        assert self.recording is not None
        return self.recording.start(
            started_at or _STATION_TIME,
            station="Stage",
            source_type="rtsp",
            source="rtsp://198.51.100.7/s",
            config={"rtsp_password": "secret"},
            tap=None,
            recordable=True,
        )

    def stop_recording(self, *, by: str) -> bool:
        self.calls.append(("stop", None, by))
        assert self.recording is not None
        ran = self.recording.active
        self.recording.stop()
        return ran


@pytest.fixture()
def disk(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"kind": store.STORAGE_NVME, "free": 412 * _GB, "total": 476 * _GB}
    monkeypatch.setattr(store, "storage", lambda _p: store.Storage(state["kind"], state["free"], state["total"]))
    return state


@pytest.fixture()
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk: dict[str, Any]):  # noqa: ANN201
    for cls in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
        monkeypatch.setattr(cls, "start", lambda self: None)
        monkeypatch.setattr(cls, "stop", lambda self: None)
    config_path = str(tmp_path / "config.toml")
    cfg = load_config(config_path)
    cfg.video_source_type = "rtsp"
    save_config(cfg, config_path)
    control = _Control(tmp_path / "rec")
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=config_path, host="127.0.0.1", port=port, system_name="T", recording=control
        )
    ) as (_server, base):
        yield base, config_path, control


def _request(
    base: str, method: str, path: str, form: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    data = urllib.parse.urlencode(form).encode() if form is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def _start(base: str) -> str:
    status, _, body = _request(base, "POST", "/section/recording/start", {"started_at": _STARTED})
    assert status == 200, body
    return body.decode()


def _key(html: str, part: str) -> str:
    match = re.search(
        rf"/section/recording/{part}\?key=([0-9a-f]+(?:&amp;act=[01]{{2}}&amp;notes=[0-9a-f]{{8}})?)", html
    )
    assert match is not None
    return match.group(1).replace("&amp;", "&")


def _finished(control: _Control, started_at: str = _STARTED) -> str:
    assert control.recording is not None
    name = control.start_recording(started_at, by="test")
    control.stop_recording(by="test")
    control.recording.wait_closed(5.0)
    return name


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/section/recording/start"),
        ("POST", "/section/recording/stop"),
        ("POST", "/section/recording/delete"),
        ("GET", "/section/recording/recorder"),
        ("GET", "/section/recording/list"),
        ("GET", "/recordings/x.zip"),
    ],
)
@pytest.mark.parametrize("off", ["feature", "service"])
def test_every_route_is_refused_while_recording_is_off(live, method: str, path: str, off: str) -> None:  # noqa: ANN001
    base, config_path, control = live
    if off == "feature":
        cfg = load_config(config_path)
        cfg.ui.shown_features = []
        save_config(cfg, config_path)
    else:
        control.recording = None
    status, _, body = _request(base, method, path)
    assert status == 403
    assert json.loads(body)["error"] == "Recording is switched off on this station."


def test_the_page_offers_a_start_for_a_source_that_can_be_recorded(live) -> None:  # noqa: ANN001
    base, _path, _control = live
    _, _, body = _request(base, "GET", "/")
    page = body.decode()
    section = page[page.index('id="recording-section"') :]
    assert 'data-feature="recording"' in page[page.index('<div id="recording-section"') :][:200]
    assert "Source: RTSP" in section
    assert "Storage: NVMe, 412 GB free of 476 GB" in section
    assert re.search(
        r'hx-post="/section/recording/start"[^>]*data-error-lead="Not started\."[^>]*>Start Recording', section
    )
    assert "No recordings are saved on this station yet." in section


def test_a_start_shows_the_running_recording_and_a_stop_lists_it(live) -> None:  # noqa: ANN001
    base, _path, control = live
    html = _start(base)
    assert ">Recording<" not in html  # no video yet: paused
    assert ">Paused<" in html
    assert "No video is arriving from the camera." in html
    assert "since 17 Dec 2026, 19:30" in html
    assert "No file yet" in html
    assert re.search(r'hx-post="/section/recording/stop"[^>]*data-error-lead="Not stopped\."[^>]*>Stop Recording', html)
    name = control.recording.status().name
    assert (control.recording.root / name / store.META_NAME).is_file()

    status, _, body = _request(base, "POST", "/section/recording/stop")
    assert status == 200
    html = body.decode()
    assert "Start Recording" in html
    assert f'href="/recordings/{name}.zip"' in html
    assert re.search(r'hx-post="/section/recording/delete"[^>]*data-error-lead="Not deleted\."', html)
    # A focused Download link or Delete button holds the list still.
    # Neither its timer nor the tab coming back swaps it away under the focus or a dialog.
    hold = (
        "pollShown(this) &amp;&amp; !this.matches(&#039;:focus-within&#039;)"
        " &amp;&amp; document.getElementById(&#039;modal-root&#039;).hidden"
    )
    assert f"every 5s [{hold}], poll-shown[{hold}] from:body" in html
    assert ">Stopped<" in html


def test_a_refused_start_says_why(live) -> None:  # noqa: ANN001
    base, _path, control = live
    control.refusal = "A recording is already running."
    status, _, body = _request(base, "POST", "/section/recording/start", {"started_at": _STARTED})
    assert status == 409
    assert json.loads(body)["error"] == "A recording is already running."


def test_a_refused_stop_says_why(live, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    base, _path, control = live

    def refuse(*, by: str) -> None:
        raise RecordingRefused("The station did not answer in time.")

    monkeypatch.setattr(control, "stop_recording", refuse)
    status, _, body = _request(base, "POST", "/section/recording/stop")
    assert (status, json.loads(body)["error"]) == (409, "The station did not answer in time.")


def test_the_recorder_poll_answers_only_a_change(live) -> None:  # noqa: ANN001
    base, _path, _control = live
    _, _, page = _request(base, "GET", "/")
    idle = _key(page.decode(), "recorder")
    assert "&act=01&notes=" in idle
    assert _request(base, "GET", f"/section/recording/recorder?key={idle}")[0] == 204
    _start(base)
    status, _, body = _request(base, "GET", f"/section/recording/recorder?key={idle}")
    assert status == 200
    html = body.decode()
    # The Start / Stop row follows the state, swapped beside the recorder rather than with it.
    assert '<div class="actions" id="recording-actions" hx-swap-oob="true">' in html
    assert "Stop Recording" in html
    # So do the notices: no video yet.
    assert '<div id="recording-notices" hx-swap-oob="true">' in html
    assert "No video is arriving from the camera." in html
    running = _key(html, "recorder")
    assert "&act=11&notes=" in running
    assert _request(base, "GET", f"/section/recording/recorder?key={running}")[0] == 204


def test_a_recorder_change_that_leaves_the_button_leaves_its_row(live) -> None:  # noqa: ANN001
    base, _path, _control = live
    _start(base)
    _, _, page = _request(base, "GET", "/")
    stale = _key(page.decode(), "recorder").replace("&", "0&", 1)
    status, _, body = _request(base, "GET", f"/section/recording/recorder?key={stale}")
    assert status == 200
    assert 'id="recording-actions"' not in body.decode()
    assert 'id="recording-notices"' not in body.decode()
    assert "Running for" in body.decode()


def test_the_list_poll_answers_only_a_change(live) -> None:  # noqa: ANN001
    base, _path, control = live
    _, _, page = _request(base, "GET", "/")
    key = _key(page.decode(), "list")
    assert _request(base, "GET", f"/section/recording/list?key={key}")[0] == 204
    name = _finished(control)
    status, _, body = _request(base, "GET", f"/section/recording/list?key={key}")
    assert status == 200
    assert f"/recordings/{name}.zip" in body.decode()


def test_a_download_is_the_recordings_folder_as_a_zip(live) -> None:  # noqa: ANN001
    base, _path, control = live
    name = _finished(control)
    (control.recording.root / name / f"{name}-01.mkv").write_bytes(b"video")
    status, headers, body = _request(base, "GET", f"/recordings/{name}.zip")
    assert status == 200
    assert headers["Content-Type"] == "application/zip"
    assert headers["Content-Disposition"] == f'attachment; filename="{name}.zip"'
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = archive.namelist()
        assert archive.read(f"{name}/{name}-01.mkv") == b"video"
    assert f"{name}/{store.CONFIG_NAME}" in names


def test_only_a_finished_recording_downloads(live) -> None:  # noqa: ANN001
    base, _path, control = live
    _finished(control)
    running = control.start_recording("2026-12-17T20:00:00+01:00", by="test")
    status, _, body = _request(base, "GET", f"/recordings/{running}.zip")
    assert (status, body) == (409, b"A recording that is running cannot be downloaded.")
    status, _, body = _request(base, "GET", "/recordings/Stage-20000101-000000.zip")
    assert (status, body) == (404, b"This recording is not on the station.")


def test_a_name_never_leaves_the_recordings_folder(live) -> None:  # noqa: ANN001
    base, _path, control = live
    # A folder above the recordings that looks like one.
    store.write_meta(control.recording.root.parent, store.RecordingMeta("x", "s", _STARTED, "rtsp", ""))
    control.recording.root.mkdir(exist_ok=True)
    assert _request(base, "GET", "/recordings/...zip")[0] == 404
    status, _, body = _request(base, "POST", "/section/recording/delete", {"name": ".."})
    assert status == 404
    assert (control.recording.root.parent / store.META_NAME).exists()


def test_delete_removes_a_finished_recording(live) -> None:  # noqa: ANN001
    base, _path, control = live
    name = _finished(control)
    status, _, body = _request(base, "POST", "/section/recording/delete", {"name": name})
    assert status == 200
    assert "No recordings are saved on this station yet." in body.decode()
    assert not (control.recording.root / name).exists()
    status, _, body = _request(base, "POST", "/section/recording/delete", {"name": name})
    assert (status, json.loads(body)["error"]) == (404, "This recording is no longer on the station.")


def test_the_running_recording_cannot_be_deleted(live) -> None:  # noqa: ANN001
    base, _path, control = live
    running = control.start_recording(_STARTED, by="test")
    status, _, body = _request(base, "POST", "/section/recording/delete", {"name": running})
    assert status == 409
    assert json.loads(body) == {"error": "A recording that is running cannot be deleted.", "action": ""}
    assert (control.recording.root / running).is_dir()


def test_a_delete_the_disk_refuses_says_so(live, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    base, _path, control = live
    name = _finished(control)

    def refuse(_root: Path, _name: str) -> bool:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(store, "delete_recording", refuse)
    status, _, body = _request(base, "POST", "/section/recording/delete", {"name": name})
    assert (status, json.loads(body)["error"]) == (500, "The recording could not be deleted.")


def test_a_full_disk_holds_back_the_start(live, disk: dict[str, Any]) -> None:  # noqa: ANN001
    base, _path, _control = live
    disk["free"] = int(1.6 * _GB)
    _, _, body = _request(base, "GET", "/")
    page = body.decode()
    assert "Less than 2 GB free for recordings." in page
    assert re.search(r'hx-post="/section/recording/start"[^>]*\sdisabled>Start Recording', page)
    # The free space moving on redraws the storage line, never the alert, which a screen reader would read again.
    disk["free"] = int(1.5 * _GB)
    status, _, body = _request(base, "GET", f"/section/recording/recorder?key={_key(page, 'recorder')}")
    assert status == 200
    assert "1.5 GB free" in body.decode()
    assert 'role="alert"' not in body.decode()


def test_the_page_reads_no_recordings_while_the_feature_is_off(live, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    base, config_path, control = live
    _finished(control)
    cfg = load_config(config_path)
    cfg.ui.shown_features = []
    save_config(cfg, config_path)
    listed: list[str] = []
    monkeypatch.setattr(store, "list_recordings", lambda root, skip="": listed.append(skip) or [])
    status, _, _ = _request(base, "GET", "/")
    assert (status, listed) == (200, [])


def test_a_station_without_recording_does_not_poll(live) -> None:  # noqa: ANN001
    base, _path, control = live
    control.recording = None
    _, _, body = _request(base, "GET", "/")
    page = body.decode()
    assert "/section/recording/recorder" not in page
    assert "/section/recording/list" not in page
    assert '<div class="group" id="recording-list">' in page
    assert "Recording is not available on this station." in page


def test_a_recordings_folder_that_cannot_be_read_keeps_the_page(live, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    base, _path, control = live

    def unreadable() -> list[store.RecordingEntry]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(control.recording, "recordings", unreadable)
    status, _, body = _request(base, "GET", "/")
    assert status == 200
    assert "The recordings on this station cannot be read." in body.decode()
    assert "No recordings are saved" not in body.decode()
    key = _key(body.decode(), "list")
    assert _request(base, "GET", f"/section/recording/list?key={key}")[0] == 204
    status, _, body = _request(base, "GET", "/section/recording/list?key=stale")
    assert status == 200
    assert "cannot be read" in body.decode()


def _api(base: str, method: str, path: str, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(f"{base}{path}", data=body, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.headers["Content-Type"].startswith("application/json")
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        assert e.headers["Content-Type"].startswith("application/json")
        return e.code, json.loads(e.read())


def test_the_api_starts_reads_and_stops_a_recording(live) -> None:  # noqa: ANN001
    base, _path, control = live
    status, idle = _api(base, "GET", "/api/recording")
    assert (status, idle["state"], idle["name"], idle["can_start"], idle["last"]) == (200, "idle", None, True, None)

    status, started = _api(base, "POST", "/api/recording/start")
    assert status == 200
    # Without a frame yet it is paused, as the web chip says.
    assert (started["state"], started["name"]) == ("paused", "Stage-20261218-200000")
    assert started["started_at"] == _STATION_TIME
    assert started["size_bytes"] > 0
    assert (started["can_start"], started["reason"]) == (False, "A recording is already running.")

    status, stopped = _api(base, "POST", "/api/recording/stop")
    assert (status, stopped["state"], stopped["can_start"]) == (200, "idle", True)
    assert stopped["last"] == {"name": "Stage-20261218-200000", "end_reason": "operator", "end_detail": ""}
    assert control.calls == [("start", None, "API"), ("stop", None, "API")]


@pytest.mark.parametrize("body", [b"{}", b"  "])
def test_an_api_start_that_names_no_time_leaves_it_to_the_station(live, body: bytes) -> None:  # noqa: ANN001
    base, _path, control = live
    assert _api(base, "POST", "/api/recording/start", body)[0] == 200
    assert control.calls == [("start", None, "API")]


def test_an_api_start_takes_the_callers_time(live) -> None:  # noqa: ANN001
    base, _path, _control = live
    status, state = _api(base, "POST", "/api/recording/start", json.dumps({"started_at": _STARTED}).encode())
    assert (status, state["name"], state["started_at"]) == (200, "Stage-20261217-193005", _STARTED)


@pytest.mark.parametrize(
    "body",
    [b"{", b"[]", b"null", b"\xff"]
    + [
        json.dumps({"started_at": v}).encode()
        for v in (None, 5, True, "", "yesterday", ["2026-12-17"], "9999-12-31T23:59:59", "0001-01-01")
    ],
)
def test_a_malformed_api_start_is_a_400_and_starts_nothing(live, body: bytes) -> None:  # noqa: ANN001
    base, _path, control = live
    status, answer = _api(base, "POST", "/api/recording/start", body)
    assert status == 400 and answer["error"]
    assert control.calls == []


def test_an_api_start_while_one_runs_is_refused_and_leaves_it_running(live) -> None:  # noqa: ANN001
    base, _path, _control = live
    name = _api(base, "POST", "/api/recording/start")[1]["name"]
    assert _api(base, "POST", "/api/recording/start") == (409, {"error": "A recording is already running."})
    assert _api(base, "GET", "/api/recording")[1]["name"] == name


def test_an_api_stop_with_nothing_running_is_refused(live) -> None:  # noqa: ANN001
    base, _path, _control = live
    assert _api(base, "POST", "/api/recording/stop") == (409, {"error": "No recording is running."})


def test_an_api_stop_the_station_does_not_answer_is_refused(live, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    base, _path, control = live

    def no_answer(*, by: str) -> bool:
        raise RecordingRefused("The station did not answer in time, so nothing was changed.")

    monkeypatch.setattr(control, "stop_recording", no_answer)
    status, answer = _api(base, "POST", "/api/recording/stop")
    assert (status, "did not answer" in answer["error"]) == (409, True)


@pytest.mark.parametrize("off", ["feature", "service"])
def test_the_api_starts_and_stops_nothing_while_recording_is_off_but_says_so(live, off: str) -> None:  # noqa: ANN001
    base, config_path, control = live
    if off == "feature":
        cfg = load_config(config_path)
        cfg.ui.shown_features = []
        save_config(cfg, config_path)
    else:
        control.recording = None
    refused = {"error": "Recording is switched off on this station."}
    assert _api(base, "POST", "/api/recording/start") == (403, refused)
    assert _api(base, "POST", "/api/recording/stop") == (403, refused)
    assert control.calls == []
    status, state = _api(base, "GET", "/api/recording")
    assert (status, state["state"], state["can_start"], state["reason"]) == (200, "idle", False, refused["error"])


@pytest.mark.parametrize(("method", "path"), [("GET", ""), ("POST", "/start"), ("POST", "/stop")])
def test_the_api_asks_for_the_web_pin(live, method: str, path: str) -> None:  # noqa: ANN001
    base, config_path, control = live
    cfg = load_config(config_path)
    cfg.web_pin = "24681357"
    save_config(cfg, config_path)
    req = urllib.request.Request(f"{base}/api/recording{path}", method=method, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            # A page request is sent to the login page instead.
            assert "/api/recording" not in r.url
    except urllib.error.HTTPError as e:
        assert e.code in (401, 403)
    assert control.calls == []


def test_the_web_buttons_name_themselves_in_the_log(live) -> None:  # noqa: ANN001
    base, _path, control = live
    _start(base)
    _request(base, "POST", "/section/recording/stop")
    assert control.calls == [("start", _STARTED, "web UI"), ("stop", None, "web UI")]
