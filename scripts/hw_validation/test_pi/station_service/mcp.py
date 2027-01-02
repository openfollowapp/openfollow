# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Model Context Protocol under ``/mcp``: an AI assistant uses the service as tools.

Every request stands for itself and gets one JSON answer; there are no sessions and no streams. Clients of 2026-07-28
send their version with each request, older ones begin with ``initialize``.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from email.message import Message
from typing import Any

from station_check import movement, video

from .access import Caller
from .jobs import Refused
from .redact import clean
from .service import Service, Wrong, told
from .versions import MAIN

MODERN = "2026-07-28"
OLDER = ("2025-11-25", "2025-06-18", "2025-03-26")
META = "io.modelcontextprotocol/"
SERVER = {"name": "openfollow-testbench", "title": "OpenFollow Testbench", "version": "1"}
CACHED = {"ttlMs": 300_000, "cacheScope": "private"}
INVALID_REQUEST, NO_METHOD, INVALID_PARAMS = -32600, -32601, -32602
HEADER_MISMATCH, UNSUPPORTED_VERSION = -32020, -32022
LOG_LINES = 200
INSTRUCTIONS = """\
Checks the OpenFollow version installed on a real station, with simulated USB devices, switched power and captured HDMI.

- While working on a feature run the short profile with the areas (scopes) the feature touches; before a release the \
full one.
- The checks come from the branch main, or from the pushed branch you name. They test the OpenFollow version that is \
installed on the station, which a run never changes: naming a branch does not install it.
- start_run answers at once with an id. Ask get_run now and then, a check takes about its "seconds"; a run of the full \
profile takes half an hour and cuts the station's power several times.
- One run goes on at a time, later ones wait. Never start one only to try the tools: get_testbench does that.
- A run restores the station's own settings at its end, also when stopped. restore_settings is only for one that died.
- Outcomes: failed is a finding about OpenFollow, unstable failed first and passed when run again, error means the \
test setup did not work, skipped that something it needs is missing. Report what was found; whether a version is good \
enough to release is for people to say.
"""


class Failure(Exception):
    """An answer that is a JSON-RPC error."""

    def __init__(self, status: int, code: int, message: str, **data: Any) -> None:
        super().__init__(message)
        self.status, self.error = status, {"code": code, "message": message} | ({"data": data} if data else {})


@dataclass(frozen=True)
class Tool:
    title: str
    description: str
    call: Callable[[Service, Caller, dict[str, Any]], dict[str, Any] | bytes]
    properties: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    changes: bool = False
    destroys: bool = False

    def shown(self, name: str) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": "object", "properties": dict(self.properties), "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        hints = {"readOnlyHint": not self.changes, "destructiveHint": self.destroys, "openWorldHint": False}
        return {
            "name": name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": hints,
        }


def _short(service: Service, name: str, earlier: str | None) -> dict[str, Any]:
    """A report without the details of what passed at once."""
    run = service.report(name, earlier)
    results = run.pop("results")
    run["passed"] = [result["name"] for result in results if result["outcome"] == "passed"]
    run["others"] = [result for result in results if result["outcome"] != "passed"]
    return run


def _values(service: Service, name: str, check: str) -> dict[str, Any]:
    found = [result for result in service.report(name)["results"] if result["name"] == check]
    if not found:
        raise Wrong(f"{check} was not in this run")
    return {"results": found}


def _log(service: Service, order: dict[str, Any]) -> dict[str, Any]:
    # Cleaned before it is searched, or a search could guess what cleaning takes out.
    lines = clean(service.log(order["report"], order["file"])["log"]).splitlines()
    if text := order.get("contains"):
        lines = [line for line in lines if text.lower() in line.lower()]
    last = order.get("last_lines", LOG_LINES)
    return {"lines": len(lines), "log": "\n".join(lines[-last:])}


NAMES = {"type": "array", "items": {"type": "string"}}
REPORT = {"type": "string", "description": "The name of a report, like 20300131-020000"}
BRANCH = {"type": "string", "description": "The checks of this branch of the repository, main without it"}
ORDER = {"type": "integer", "minimum": 1, "description": "The id start_run gave"}

TOOLS: dict[str, Tool] = {
    "list_checks": Tool(
        "List the checks",
        "Every check with its area, what it checks, about how long it takes and what hardware it needs, and the "
        "profiles with their checks.",
        lambda service, _caller, order: service.checks(order.get("branch", MAIN)),
        {"branch": BRANCH},
    ),
    "get_testbench": Tool(
        "Look at the Testbench",
        "Whether the station answers and is free, its OpenFollow version, and which simulated devices, plugs and "
        "capture card are there; during a run or a movement run what goes on instead. Takes a few seconds and disturbs "
        "nothing.",
        lambda service, _caller, _order: service.testbench(),
    ),
    "start_run": Tool(
        "Start a run",
        "Order a run on the station, at once or at a time. Without profile and tests it is the short profile. The "
        "station has test settings during the run, and its power is cut in the checks of the area power.",
        lambda service, caller, order: service.start(caller, order),
        {
            "profile": {"type": "string", "description": "short, full or long; see list_checks"},
            "scopes": NAMES | {"description": "Also every check of these areas"},
            "tests": NAMES | {"description": "Also these checks"},
            "repeat": {
                "type": "integer",
                "minimum": 1,
                "maximum": 1000,
                "description": "How often scopes and tests run",
            },
            "branch": BRANCH,
            "at": {
                "type": "string",
                "description": "When to start, ISO 8601; without an offset the test Pi's own time",
            },
        },
        changes=True,
        destroys=True,
    ),
    "list_runs": Tool(
        "List the runs",
        "The run that goes on, the orders that wait and the last ones that are over.",
        lambda service, _caller, _order: service.runs(),
    ),
    "get_run": Tool(
        "Follow a run",
        "How far an order is: its state, what it waits for, the check that goes on, the outcomes so far, the checks it "
        "missed when it ended early, and the name of its report.",
        lambda service, _caller, order: service.run(order["id"]),
        {"id": ORDER},
        ("id",),
    ),
    "stop_run": Tool(
        "Stop a run",
        "Take a waiting order from the list or stop its run. The run still restores the station's settings, which "
        "takes up to a few minutes.",
        lambda service, caller, order: service.stop(caller, order["id"]),
        {"id": ORDER},
        ("id",),
        changes=True,
        destroys=True,
    ),
    "restore_settings": Tool(
        "Restore the settings",
        "Give the station its own settings back after a run that died. A run that ended has done it already.",
        lambda service, caller, _order: service.restore(caller),
        changes=True,
    ),
    "switch_plug": Tool(
        "Switch a plug",
        "Switch the power of the station or of its camera on, or off for some seconds after which it comes on again by "
        "itself. Refused during a run, and off also while a gate or a recording goes on; the station also during an "
        "update or while somebody is logged in. The station is cut off hard: restart_openfollow is the gentler way "
        "when it still answers.",
        lambda service, caller, order: service.switch(
            caller, order["plug"], {name: value for name, value in order.items() if name != "plug"}
        ),
        {
            "plug": {"type": "string", "enum": ["station", "camera"]},
            "on": {"type": "boolean"},
            "seconds": {
                "type": "integer",
                "minimum": 5,
                "maximum": 600,
                "description": "How long it is off, 10 without",
            },
            "although_silent": {
                "type": "boolean",
                "description": "Also when the station does not say what it is doing. Needs a person's consent before.",
            },
        },
        ("plug", "on"),
        changes=True,
        destroys=True,
    ),
    "restart_openfollow": Tool(
        "Restart OpenFollow",
        "Start OpenFollow on the station again and wait until it runs, up to two minutes. Refused during a run, and "
        "while a gate, a recording or an update goes on.",
        lambda service, caller, order: service.restart(caller, order),
        {
            "although_silent": {
                "type": "boolean",
                "description": "Also when the station does not say what it is doing. Needs a person's consent before.",
            },
        },
        changes=True,
        destroys=True,
    ),
    "list_movements": Tool(
        "List the movement runs",
        "The short movement runs of each simulated device with their seconds, and the one that goes on. typical is a "
        "minute of movement like in a show.",
        lambda service, _caller, _order: service.movements(),
    ),
    "play_movement": Tool(
        "Play a movement run",
        "Make a Pico this USB device on the station and play one of list_movements. The answer comes when it begins; "
        "it ends by itself and leaves nothing pressed. Refused during a run and while a gate or a recording goes on. "
        "It moves real markers of the station, which sends them to its network.",
        lambda service, caller, order: service.play(
            caller, order["pico"], {name: order[name] for name in ("device", "name")}
        ),
        {
            "pico": {"type": "integer", "minimum": 1, "maximum": 2, "description": "1 or 2, its controller slot"},
            "device": {"type": "string", "enum": list(movement.DEVICES)},
            "name": {"type": "string"},
        },
        ("pico", "device", "name"),
        changes=True,
    ),
    "stop_movement": Tool(
        "Stop the movement run",
        "End the movement run that goes on; everything is let go of.",
        lambda service, caller, _order: service.stop_movement(caller),
        changes=True,
    ),
    "get_video_source": Tool(
        "Look at the video source",
        "What test videos the test Pi can send to the station, packages it still needs for that, and the one that goes "
        "on with what the station makes of it: whether it is connected, the size and rate it receives, its trouble or "
        "its warning.",
        lambda service, _caller, _order: service.video(),
    ),
    "show_video_source": Tool(
        "Show a test video",
        "Make the test Pi the video source of the station. OpenFollow starts again with it, and with its own settings "
        "after stop_video_source, after 30 minutes at the latest; runs wait meanwhile, and nothing else is done by "
        "hand. A combination is encoded the first time it is used, which can take minutes: follow it with "
        "get_video_source. The picture circle shows whether a size that is not 16:9 keeps its shape. 2160p and more "
        "than 30 fps are above what OpenFollow supports, it then warns. Refused while a run, a gate or a recording "
        "goes on.",
        lambda service, caller, order: service.show_video(caller, order),
        {
            "picture": {"type": "string", "description": "One of get_video_source, clock without"},
            "size": {
                "type": "string",
                "enum": list(video.SIZES),
                "description": "1080p without. Shown as: "
                + ", ".join(f"{name} {size.title}" for name, size in video.SIZES.items()),
            },
            "fps": {"type": "integer", "enum": list(video.RATES), "description": "30 without"},
            "codec": {"type": "string", "enum": list(video.CODECS), "description": "h264 without"},
            "protocol": {"type": "string", "enum": list(video.PROTOCOLS), "description": "rtsp without"},
        },
        changes=True,
        destroys=True,
    ),
    "cut_video_source": Tool(
        "Interrupt the test video",
        "Send nothing for 5 seconds, as if a cable was pulled, while the station shows a test video.",
        lambda service, caller, _order: service.cut_video(caller),
        changes=True,
    ),
    "stop_video_source": Tool(
        "End the test video",
        "Stop sending, also while it is still prepared. The station gets its own settings back, which takes up to a "
        "minute; until then get_video_source still shows it.",
        lambda service, caller, _order: service.stop_video(caller),
        changes=True,
    ),
    "use_device": Tool(
        "Use a simulated device",
        "For movements that list_movements does not have. Make a Pico a USB device on the station and use it. "
        "Commands, one text each: plug mouse3d | gamepad | xbox | midi | keyboard | mouse | pointer; unplug; axis "
        "<name> <-1000 to 1000>; button <name> <0 or 1>; note <channel> <number> <velocity>; cc <channel> <number> "
        "<value>; move <right> <down>; wheel <steps>; at <x> <y>; release; status; wait <ms>. Axes: x y z pitch roll "
        "yaw of mouse3d; lx ly rx ry of gamepad and xbox, also lt rt of xbox. Buttons: left right of mouse3d; a b x y "
        "lb rb back start ls rs up down left right of gamepad and xbox, also lt rt of gamepad; left right middle of "
        "mouse and pointer; of keyboard the keys by their US names, like w, enter, leftshift. Hold a button for 100 "
        "ms or more. It moves real markers of the station, which sends them to its network.",
        lambda service, caller, order: service.use_device(
            caller, order["pico"], {name: value for name, value in order.items() if name != "pico"}
        ),
        {
            "pico": {"type": "integer", "minimum": 1, "maximum": 2, "description": "1 or 2, its controller slot"},
            "commands": NAMES,
            "hold": {"type": "boolean", "description": "Leave pressed what is pressed at the end"},
        },
        ("pico", "commands"),
        changes=True,
    ),
    "list_reports": Tool(
        "List the reports",
        "The reports of all runs, the newest first, also of those from the command line.",
        lambda service, _caller, _order: service.reports(),
    ),
    "get_report": Tool(
        "Read a report",
        "What a run found: which checks passed, and for the others the reasons, measured values and logs. With "
        "earlier also what differs from that report.",
        lambda service, _caller, order: _short(service, order["report"], order.get("earlier")),
        {"report": REPORT, "earlier": REPORT},
        ("report",),
    ),
    "get_result": Tool(
        "Read one result",
        "What one check of a run measured, also when it passed.",
        lambda service, _caller, order: _values(service, order["report"], order["check"]),
        {"report": REPORT, "check": {"type": "string"}},
        ("report", "check"),
    ),
    "get_log": Tool(
        "Read a log",
        "OpenFollow's log during an attempt that did not pass, the end of it. The report names the files.",
        lambda service, _caller, order: _log(service, order),
        {
            "report": REPORT,
            "file": {"type": "string"},
            "contains": {"type": "string", "description": "Only lines with this text"},
            "last_lines": {"type": "integer", "minimum": 1, "maximum": 2000, "description": f"{LOG_LINES} without it"},
        },
        ("report", "file"),
    ),
    "get_picture": Tool(
        "Look at a picture",
        "What HDMI showed during an attempt. The report names the pictures and their class: released ones can be seen, "
        "those of the room camera once a person allowed it for this run, internal ones never.",
        lambda service, caller, order: service.picture(caller, order["report"], order["file"]),
        {"report": REPORT, "file": {"type": "string"}},
        ("report", "file"),
    ),
}

TYPES: dict[str, type] = {"string": str, "integer": int, "array": list, "boolean": bool}


def _checked(tool: Tool, arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise Wrong("the arguments are not an object")
    if unknown := set(arguments) - set(tool.properties):
        raise Wrong(f"no such argument: {', '.join(sorted(unknown))}")
    if missing := [name for name in tool.required if name not in arguments]:
        raise Wrong(f"needs {', '.join(missing)}")
    for name, value in arguments.items():
        form = tool.properties[name]
        fits = type(value) is TYPES[form["type"]]
        if fits and form["type"] == "integer":
            fits = form.get("minimum", value) <= value <= form.get("maximum", value)
        fits = fits and value in form.get("enum", [value])
        if not fits:
            raise Wrong(f"{name} does not fit: {json.dumps({key: form[key] for key in form if key != 'description'})}")
    return arguments


class Protocol:
    def __init__(self, service: Service, log: Callable[[str], None]) -> None:
        self._service, self._log = service, log

    def answer(self, caller: Caller, headers: Message, message: Any) -> tuple[int, dict[str, Any] | None]:
        """The status and the body for one message, without a body for a notification."""
        number = message.get("id") if isinstance(message, dict) else None
        try:
            if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                raise Failure(400, INVALID_REQUEST, "one JSON-RPC request with a method is needed")
            if "id" not in message:
                return 202, None
            params = message.get("params", {})
            if type(number) not in (str, int) or not isinstance(params, dict):
                raise Failure(400, INVALID_REQUEST, "the id or the params do not fit")
            modern = self._version(headers, message["method"], params)
            result = self._result(caller, message["method"], params)
        except Failure as failure:
            return failure.status, {"jsonrpc": "2.0", "id": number, "error": failure.error}
        if modern:
            result = {"resultType": "complete"} | result | {"_meta": {f"{META}serverInfo": SERVER}}
        return 200, {"jsonrpc": "2.0", "id": number, "result": result}

    @staticmethod
    def _version(headers: Message, method: str, params: dict[str, Any]) -> bool:
        """Whether the request is one of 2026-07-28, which then has to be whole."""
        meta = params.get("_meta")
        said = meta.get(f"{META}protocolVersion") if isinstance(meta, dict) else None
        header = headers.get("MCP-Protocol-Version")
        if said is None and (header is None or header in OLDER or method == "initialize"):
            return False
        known = [MODERN, *OLDER]
        for version in (said, header):
            if version is not None and version not in known:
                raise Failure(
                    400, UNSUPPORTED_VERSION, "Unsupported protocol version", supported=known, requested=str(version)
                )
        if said is None or not isinstance(meta, dict) or not isinstance(meta.get(f"{META}clientCapabilities"), dict):
            raise Failure(400, INVALID_PARAMS, "_meta needs the protocol version and the client's capabilities")
        expected = {"MCP-Protocol-Version": said, "Mcp-Method": method}
        if method == "tools/call":
            expected["Mcp-Name"] = params.get("name")
        for name, value in expected.items():
            if _plain(headers.get(name)) != value:
                raise Failure(400, HEADER_MISMATCH, f"Header mismatch: {name}")
        return True

    def _result(self, caller: Caller, method: str, params: dict[str, Any]) -> dict[str, Any]:
        about = {"capabilities": {"tools": {}}, "instructions": INSTRUCTIONS}
        if method == "server/discover":
            return {"supportedVersions": [MODERN, *OLDER], **about, **CACHED}
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return {"protocolVersion": wanted if wanted in OLDER else OLDER[0], "serverInfo": SERVER, **about}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [tool.shown(name) for name, tool in TOOLS.items()], **CACHED}
        if method == "tools/call":
            return self._call(caller, params)
        raise Failure(404, NO_METHOD, f"Method not found: {method}")

    def _call(self, caller: Caller, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        tool = TOOLS.get(name) if isinstance(name, str) else None
        if tool is None:
            raise Failure(400, INVALID_PARAMS, f"Unknown tool: {name}")
        try:
            answer = tool.call(self._service, caller, _checked(tool, params.get("arguments", {})))
        except (Wrong, Refused) as exc:  # for the assistant to read, not a fault of the protocol
            return {"content": [{"type": "text", "text": clean(str(exc))}], "isError": True}
        if isinstance(answer, bytes):
            self._log(f"{caller.name}: saw {params['arguments']['report']}/{params['arguments']['file']}")
            picture = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(answer).decode()}
            return {"content": [picture], "isError": False}
        if tool.changes:
            self._log(f"{caller.name}: {name}, {told(answer)}")
        text = json.dumps(clean(answer), ensure_ascii=False, separators=(",", ":"))
        return {"content": [{"type": "text", "text": text}], "isError": False}


def _plain(value: str | None) -> str | None:
    """A header value, which is base64 between ``=?base64?`` and ``?=`` when it is not plain ASCII."""
    if value is None or not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    try:
        return base64.b64decode(value[9:-2], validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
