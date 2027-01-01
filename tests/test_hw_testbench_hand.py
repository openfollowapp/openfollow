# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Movement runs, plugs and the running HDMI picture of the OpenFollow Testbench, on the page By hand and for others."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._testbench import ALL_THERE, PIN, Browser, Rig, Seen, load, running

_CIRCLE = {"device": "mouse3d", "name": "circle"}
_CHOSEN = {"device-1": "mouse3d", "device-2": "gamepad"}


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return load(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, tool: SimpleNamespace) -> Iterator[Rig]:
    with running(tmp_path, tool) as rig:
        rig.how(testbench=ALL_THERE)
        yield rig
        rig.held.unlink(missing_ok=True)
        rig.plugging.unlink(missing_ok=True)


@pytest.fixture
def person(rig: Rig) -> Browser:
    browser = Browser(rig)
    assert browser.sign_in() == 303
    return browser


def _wait(true: Callable[[], Any]) -> Any:
    deadline = time.monotonic() + 20
    while not (found := true()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return found


def _use(rig: Rig, tool: str, **arguments: Any) -> tuple[bool, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    caller = rig.access.caller(f"Bearer {rig.key}", "127.0.0.1")
    result = rig.server.mcp.answer(caller, {}, body)[1]["result"]
    text = result["content"][0]["text"]
    return result["isError"], text if result["isError"] else json.loads(text)


# -- movement runs ---------------------------------------------------------------------


@pytest.mark.integration
def test_a_movement_run_from_the_list_to_its_end(rig: Rig) -> None:
    listed = rig.ask("GET", "/movements")[1]
    first = {"name": "typical", "title": "A minute of typical movement", "seconds": 60}
    assert listed["devices"]["mouse3d"]["title"] == "3D Mouse" and listed["devices"]["mouse3d"]["runs"][0] == first
    assert listed["going"] is None
    rig.held.touch()
    begun = {"pico": 1, "device": "mouse3d", "name": "circle", "title": "Circle", "seconds": 8}
    assert rig.ask("POST", "/picos/1/movement", _CIRCLE) == (200, begun)
    assert rig.calls()[-1] == ["move", "1", "mouse3d", "circle"]
    going = rig.ask("GET", "/movements")[1]["going"]
    assert 0 <= going.pop("played_s") < 20 and going == {"kind": "movement"} | begun
    assert rig.ask("GET", "/testbench")[1]["in_use"]["title"] == "Circle"
    rig.held.unlink()
    _wait(lambda: rig.ask("GET", "/movements")[1]["going"] is None)
    assert rig.said[-1].startswith("laptop: POST /picos/1/movement, ")


@pytest.mark.integration
def test_a_movement_run_is_stopped(rig: Rig) -> None:
    rig.held.touch()
    assert _use(rig, "play_movement", pico=2, device="xbox", name="circle")[1]["device"] == "xbox"
    assert _use(rig, "list_movements")[1]["going"]["pico"] == 2
    assert _use(rig, "stop_movement") == (False, {"stopped": "Circle"})
    assert rig.ask("DELETE", "/movement")[1]["error"] == "no movement run goes on"
    assert rig.service.movement_trouble == ""


@pytest.mark.integration
def test_nothing_else_is_done_by_hand_during_a_movement_run(rig: Rig) -> None:
    rig.held.touch()
    rig.ask("POST", "/picos/1/movement", _CIRCLE)
    for path, order in (
        ("/plugs/camera", {"on": False}),
        ("/plugs/camera", {"on": True}),
        ("/picos/2", {"commands": ["status"]}),
        ("/picos/2/movement", _CIRCLE),
        ("/restart", {}),
    ):
        status, said = rig.ask("POST", path, order)
        assert (status, said["error"]) == (409, "a movement run goes on, Circle; wait for it, or stop it"), path
    assert len(rig.calls()) == 1


@pytest.mark.integration
def test_only_one_movement_run_begins_at_a_time(rig: Rig) -> None:
    rig.held.touch()
    rig.plugging.touch()
    answers: list[Any] = []
    first = threading.Thread(target=lambda: answers.append(rig.ask("POST", "/picos/1/movement", _CIRCLE)))
    first.start()
    going = _wait(lambda: rig.ask("GET", "/movements")[1]["going"])
    assert going["played_s"] is None
    assert rig.ask("POST", "/picos/2/movement", _CIRCLE)[1]["error"] == "something else is beginning by hand, try again"
    rig.plugging.unlink()
    first.join()
    assert answers[0][0] == 200


@pytest.mark.integration
def test_a_movement_run_that_is_stopped_before_it_began(rig: Rig) -> None:
    rig.plugging.touch()
    answers: list[Any] = []
    playing = threading.Thread(target=lambda: answers.append(rig.ask("POST", "/picos/1/movement", _CIRCLE)))
    playing.start()
    _wait(lambda: rig.ask("GET", "/movements")[1]["going"])
    assert rig.ask("DELETE", "/movement")[0] == 200
    playing.join()
    assert answers == [(409, {"error": "it was stopped before it began"})]


@pytest.mark.integration
def test_a_movement_run_goes_on_when_the_service_restarts(rig: Rig) -> None:
    rig.held.touch()
    rig.ask("POST", "/picos/1/movement", _CIRCLE)
    rig.stop()
    rig.start()
    assert rig.ask("GET", "/movements")[1]["going"]["title"] == "Circle"
    assert rig.ask("DELETE", "/movement") == (200, {"stopped": "Circle"})


@pytest.mark.integration
@pytest.mark.parametrize("left", [{"pid": 1 << 30}, {}, {"pid": "x"}, None])
def test_a_movement_run_that_died_does_not_go_on(rig: Rig, left: Any) -> None:
    (rig.runs / "moving.json").write_text("" if left is None else json.dumps(left | {"begun": 1.0}), encoding="utf-8")
    assert rig.ask("GET", "/movements")[1]["going"] is None


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "order", "status", "said"),
    [
        ("/picos/1/movement", {"device": "mouse3d", "name": "gone"}, 404, "no such movement run: mouse3d gone"),
        ("/picos/1/movement", {"device": "oven", "name": "typical"}, 404, "no such movement run: oven typical"),
        ("/picos/1/movement", {"device": "mouse3d"}, 400, "needs the device and the name"),
        ("/picos/1/movement", {"device": "mouse3d", "name": 1}, 400, "are texts"),
        ("/picos/1/movement", _CIRCLE | {"hold": True}, 400, "needs the device and the name"),
        ("/picos/3/movement", _CIRCLE, 404, "no such address"),
    ],
)
def test_a_movement_run_that_makes_no_sense(rig: Rig, path: str, order: Any, status: int, said: str) -> None:
    answer, content = rig.ask("POST", path, order)
    assert answer == status and said in content["error"]
    assert not (rig.checks / "calls").exists()


@pytest.mark.integration
def test_why_a_movement_run_does_not_begin_or_breaks_off(rig: Rig) -> None:
    rig.how(exit=1)
    assert rig.ask("POST", "/picos/1/movement", _CIRCLE) == (409, {"error": "the station is in use: a gate"})
    assert rig.service.movement_trouble == ""
    rig.how(breaks=True)
    assert rig.ask("POST", "/picos/1/movement", _CIRCLE)[0] == 200
    assert _wait(lambda: rig.service.movement_trouble) == "Pico 1: no answer"


@pytest.mark.integration
def test_no_movement_run_begins_during_a_run(rig: Rig) -> None:
    rig.held.touch()
    number = rig.order()
    rig.until(number, "running")
    assert rig.ask("POST", "/picos/1/movement", _CIRCLE)[1]["error"].startswith(f"order {number} of laptop goes on")


# -- the page --------------------------------------------------------------------------


def _buttons(seen: Seen) -> dict[str, bool]:
    """What each button does, and whether it can be pressed."""
    return {str(tag["hx-post"]): "disabled" not in tag for tag in seen.all("button") if "hx-post" in tag}


def _devices(seen: Seen) -> list[str | None]:
    """The device that is chosen for each Pico."""
    return [tag["value"] for tag in seen.all("option") if "selected" in tag][-2:]


def _there(person: Browser) -> Seen:
    """The page once the devices have been looked at."""
    return _wait(lambda: seen if "on, 8.2 W" in (seen := person.see("/hand")).text else None)  # type: ignore[no-any-return]


@pytest.mark.integration
def test_the_page_offers_what_can_be_done(rig: Rig, person: Browser) -> None:
    seen = _there(person)
    assert _devices(seen) == ["mouse3d", "gamepad"]
    buttons = _buttons(seen)
    assert {"/hand/picos/1/mouse3d/typical", "/hand/picos/2/gamepad/sticks"} <= set(buttons) and all(buttons.values())
    assert {"/hand/plugs/station/off", "/hand/plugs/camera/off", "/hand/restart"} <= set(buttons)
    confirmed = {tag["hx-post"] for tag in seen.all("button") if "hx-confirm" in tag}
    assert confirmed == {"/hand/plugs/station/off", "/hand/plugs/camera/off", "/hand/restart"}


@pytest.mark.integration
def test_another_device_is_chosen(person: Browser) -> None:
    buttons = _buttons(person.see("/hand/state?device-1=midi&device-2=gone"))
    assert "/hand/picos/1/midi/slow" in buttons and "/hand/picos/2/gamepad/typical" in buttons


@pytest.mark.integration
def test_play_becomes_stop_and_back(rig: Rig, person: Browser) -> None:
    _there(person)
    rig.held.touch()
    status, text = person.ask("POST", "/hand/picos/1/mouse3d/circle", _CHOSEN)
    seen = Seen(text)
    assert status == 200 and rig.calls()[-1] == ["move", "1", "mouse3d", "circle"]
    buttons = _buttons(seen)
    assert (
        buttons.pop("/hand/stop")
        and "/hand/picos/1/mouse3d/circle" not in buttons
        and not any(pressed for path, pressed in buttons.items() if "picos" in path)
    )
    assert all("disabled" in tag for tag in seen.all("fieldset"))  # the plugs
    (played,) = seen.all("progress")
    assert played["max"] == "8" and 0 <= float(str(played["value"])) <= 8
    renewed = {tag["id"] for _, tag in seen.tags if "hx-swap-oob" in tag}
    assert renewed == {"hand-notes", "power", "video", "moves-1", "moves-2", "openfollow"}
    seen = Seen(person.ask("POST", "/hand/stop", _CHOSEN)[1])
    assert all(_buttons(seen).values()) and "/hand/stop" not in _buttons(seen)


@pytest.mark.integration
def test_stop_when_it_is_over_already(rig: Rig, person: Browser) -> None:
    status, text = person.ask("POST", "/hand/stop", _CHOSEN)
    assert status == 200 and "/hand/stop" not in _buttons(Seen(text))


@pytest.mark.integration
def test_a_movement_run_may_have_a_hyphen_in_its_name(
    tool: SimpleNamespace, rig: Rig, person: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tool.service.movement.load()
    runs["mouse3d"]["slow-fast"] = runs["mouse3d"]["circle"]
    monkeypatch.setattr(tool.service.movement, "load", lambda: runs)
    assert person.ask("POST", "/hand/picos/1/mouse3d/slow-fast", _CHOSEN)[0] == 200
    assert rig.calls()[-1] == ["move", "1", "mouse3d", "slow-fast"]


@pytest.mark.integration
def test_what_an_assistant_plays_can_be_stopped_too(rig: Rig, person: Browser) -> None:
    rig.held.touch()
    rig.ask("POST", "/picos/2/movement", {"device": "midi", "name": "slow"})
    seen = person.see("/hand")
    assert _devices(seen) == ["mouse3d", "midi"]
    seen = person.see("/hand/state?device-1=mouse3d&device-2=gamepad")
    assert "Pico 2 plays: MIDI controller, Circle" in seen.text and _buttons(seen)["/hand/stop"]


@pytest.mark.integration
def test_a_device_that_is_only_being_plugged_in(rig: Rig, person: Browser) -> None:
    rig.plugging.touch()
    playing = threading.Thread(target=person.ask, args=("POST", "/hand/picos/1/mouse3d/circle", _CHOSEN))
    playing.start()
    other = Browser(rig)
    other.cookie = person.cookie
    seen = _wait(lambda: seen if "/hand/stop" in _buttons(seen := other.see("/hand/state")) else None)
    assert "The device is plugged in." in seen.text
    assert "A movement run begins" not in seen.text  # nothing that moves the button away comes above it
    said = Seen(other.ask("POST", "/hand/restart", _CHOSEN)[1]).text
    assert said.startswith("Not done. A movement run begins.")
    rig.plugging.unlink()
    playing.join()


@pytest.mark.integration
def test_the_page_says_why_a_movement_run_broke_off(rig: Rig, person: Browser) -> None:
    rig.how(testbench=ALL_THERE, breaks=True)
    person.ask("POST", "/hand/picos/1/mouse3d/circle", _CHOSEN)
    _wait(lambda: rig.service.movement_trouble)
    assert "The movement run broke off. Pico 1: no answer" in person.see("/hand").text
    rig.how(testbench=ALL_THERE)
    person.ask("POST", "/hand/picos/1/mouse3d/circle", _CHOSEN)
    _wait(lambda: rig.service.moving() is None)
    assert "broke off" not in person.see("/hand").text


@pytest.mark.integration
def test_during_a_run_the_page_is_locked(rig: Rig, person: Browser) -> None:
    _there(person)
    rig.held.touch()
    rig.until(rig.order(), "running")
    seen = person.see("/hand")
    assert "A run goes on. It needs the devices until it is over." in seen.text
    assert not any(pressed for path, pressed in _buttons(seen).items() if "picos" in path)
    assert all("disabled" in tag for tag in seen.all("fieldset"))
    said = Seen(person.ask("POST", "/hand/picos/1/mouse3d/circle", _CHOSEN)[1]).text
    assert "Not done. Order 1 of laptop goes on" in said


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "answer", "words", "said"),
    [
        (
            "plugs/camera/off",
            {"plug": "camera", "on": False, "on_again_in_s": 30},
            ["plug", "camera", "off", "--seconds=30"],
            "The camera is without power. For 30 s.",
        ),
        ("plugs/camera/on", {"plug": "camera", "on": True}, ["plug", "camera", "on"], ""),
        ("restart", {"restarted": True, "took_s": 12}, ["restart"], "OpenFollow runs again. That took 12 s."),
    ],
)
def test_power_and_restart(
    rig: Rig, person: Browser, path: str, answer: dict[str, Any], words: list[str], said: str
) -> None:
    rig.how(testbench=ALL_THERE, answer=answer)
    text = Seen(person.ask("POST", f"/hand/{path}", _CHOSEN)[1]).text
    assert text.strip().startswith(said) and words in rig.calls()
    assert any(line.startswith(f"a person: POST /hand/{path}, ") for line in rig.said)


@pytest.mark.integration
@pytest.mark.parametrize(("path", "button"), [("plugs/station/off", "Cut it anyway"), ("restart", "Restart it anyway")])
def test_the_page_asks_before_a_silent_station_is_interrupted(
    rig: Rig, person: Browser, path: str, button: str
) -> None:
    rig.how(testbench=ALL_THERE, silent=True)
    seen = Seen(person.ask("POST", f"/hand/{path}", _CHOSEN)[1])
    assert "Not done. The station does not say what it is doing. Whatever goes on there" in seen.text
    assert button in seen.text and "allow-cut" not in seen.text
    assert not any("--although-silent" in call for call in rig.calls())
    (anyway,) = [tag for tag in seen.all("button") if "hx-vals" in tag]
    assert anyway["hx-post"] == f"/hand/{path}"
    person.ask("POST", f"/hand/{path}", _CHOSEN | json.loads(str(anyway["hx-vals"])))
    assert any(call[-1] == "--although-silent" for call in rig.calls())


@pytest.mark.integration
def test_a_plug_that_is_off_can_only_be_switched_on(rig: Rig, person: Browser) -> None:
    off = {"station": {"on": False, "watts": 0.0}}
    rig.how(testbench=ALL_THERE | {"plugs": off, "station": {"answers": False}})
    seen = _wait(lambda: seen if "no power" in (seen := person.see("/hand")).text else None)
    plugs = {path for path in _buttons(seen) if "picos" not in path and "video" not in path}
    assert plugs == {"/hand/plugs/station/on"} and "It can be switched on under By hand." in seen.text


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/hand/picos/1/mouse3d/circle", "/hand/plugs/camera/off", "/hand/restart"])
def test_only_people_and_only_from_the_page(rig: Rig, person: Browser, path: str) -> None:
    assert person.ask("POST", path, Origin="http://192.0.2.1")[0] == 403
    person.cookie = ""
    for who in (f"Bearer {rig.key}", f"PIN {PIN}"):
        assert person.ask("POST", path, Authorization=who)[0] == 303
        assert person.ask("GET", "/hand/hdmi", Authorization=who)[0] == 303
    assert not (rig.checks / "calls").exists()


# -- what HDMI shows now ---------------------------------------------------------------

_CARD = """
import struct, sys, time
whole = lambda n: b"\\xff\\xd8 picture %d \\xff\\xd9" % n
for n in range(10000):
    for data in (whole(n), b"half", b"\\xff\\xd8 torn"):
        sys.stdout.buffer.write(struct.pack("!4sI", b"rdhV", len(data)) + data)
    sys.stdout.buffer.flush()
    time.sleep(0.01)
"""


@pytest.fixture
def card(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[str]]]:
    """A capture card; what it was opened with."""
    opened: list[list[str]] = []
    monkeypatch.setattr(tool.film.capture, "find_device", lambda: "card")
    monkeypatch.setattr(tool.film.capture, "CLOSED_S", 0.0)
    monkeypatch.setattr(tool.film, "LOGO_S", 0.0)
    monkeypatch.setattr(tool.film, "LOOK_S", 0.01)
    monkeypatch.setattr(
        tool.film.capture, "command", lambda *how: opened.append(list(how)) or [sys.executable, "-c", _CARD]
    )
    yield opened


def _picture(person: Browser, after: Any = 0) -> tuple[int, str, str]:
    status, text = person.ask("GET", f"/hand/hdmi?after={after}")
    return status, str(person.headers.get("X-Picture")), text


@pytest.mark.integration
def test_every_picture_is_another_whole_one(rig: Rig, person: Browser, card: list[list[str]]) -> None:
    numbers, seen = [0], []
    for _ in range(4):
        status, number, text = _picture(person, numbers[-1])
        assert status == 200 and person.headers["Content-Type"].startswith("image/jpeg")
        numbers.append(int(number))
        seen.append(text)
    assert numbers == sorted(set(numbers)) and len(set(seen)) == 4
    assert all("picture" in text for text in seen)
    assert _picture(person, "x")[0] == 200
    assert card == [["card", "MJPG", 30]]  # opened once for all of them


@pytest.mark.integration
def test_the_card_is_let_go_of_when_nobody_looks(
    tool: SimpleNamespace, rig: Rig, person: Browser, card: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    film = rig.server.web._film
    assert _picture(person)[0] == 200
    monkeypatch.setattr(tool.film, "IDLE_S", 0.0)
    _wait(lambda: film._worker is None)
    assert film.trouble == ""
    monkeypatch.setattr(tool.film, "IDLE_S", 5.0)
    assert _picture(person)[0] == 200 and len(card) == 2


@pytest.mark.integration
def test_a_run_gets_the_card_at_once(rig: Rig, person: Browser, card: list[list[str]]) -> None:
    assert _picture(person)[0] == 200
    with rig.from_the_command_line():
        _wait(lambda: rig.server.web._film._worker is None)
        assert _picture(person) == (404, "None", "A run uses the capture card. What it sees is on the page Status.")
    assert _picture(person)[0] == 200


@pytest.mark.integration
def test_a_card_that_a_run_still_has(rig: Rig, person: Browser, card: list[list[str]]) -> None:
    import fcntl

    with (rig.runs / "card.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert "A run uses the capture card." in _picture(person)[2]
    assert card == []


@pytest.mark.integration
@pytest.mark.parametrize(
    ("fault", "said"),
    [
        ("gone", "The capture card is not there."),
        ("ends", "delivers no picture"),
        ("no program", "delivers no picture"),
    ],
)
def test_why_there_is_no_picture(
    tool: SimpleNamespace,
    rig: Rig,
    person: Browser,
    card: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    said: str,
) -> None:
    if fault == "gone":
        monkeypatch.setattr(tool.film.capture, "find_device", lambda: None)
    command = [sys.executable, "-c", ""] if fault == "ends" else [str(rig.path / "none")]
    monkeypatch.setattr(tool.film.capture, "command", lambda *_: command)
    status, _, text = _picture(person)
    assert status == 404 and said in text


@pytest.mark.integration
def test_a_card_that_says_nothing(
    tool: SimpleNamespace, rig: Rig, person: Browser, card: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = [sys.executable, "-c", "import time; time.sleep(60)"]
    monkeypatch.setattr(tool.film.capture, "command", lambda *_: waits)
    monkeypatch.setattr(tool.film, "WAIT_S", 0.1)
    status, _, text = _picture(person)
    assert status == 404 and "Look whether the station is on." in text
    monkeypatch.setattr(tool.film, "STUCK_S", 0.0)  # then it is opened anew
    _wait(lambda: rig.server.web._film._worker is None)
