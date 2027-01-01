# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Who may use the service: people with the PIN, assistants with a key of their own that can be taken away."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .files import read_json, write_json

PIN_LENGTH = 6
KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
TRIES = 5  # wrong ones in a row from one address, then it has to wait
LOCKED_S = 60.0
PERMIT_S = 600.0
MAX_ADDRESSES = 1000
SESSION_S = 30 * 24 * 3600.0
MAX_SESSIONS = 100
PERSON = "a person"
# A VPN into the local network counts as local.
LOCAL = [
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8")
]


@dataclass(frozen=True)
class Caller:
    name: str
    person: bool  # with the PIN, not with a key


class Locked(Exception):
    """Too many wrong tries."""


def is_local(address: str) -> bool:
    return any(ipaddress.ip_address(address) in network for network in LOCAL)


def _pin_hash(pin: str, salt: str) -> str:
    return hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Access:
    def __init__(self, path: Path, clock: Callable[[], float] = time.monotonic) -> None:
        self._path, self._sessions, self._clock = path, path.with_name("sessions.json"), clock
        self._lock = threading.Lock()  # one try after the other, or many at once would count as few
        self._wrong: dict[str, tuple[int, float]] = {}  # per address, how many and when the last one came

    def _read(self) -> dict[str, Any]:
        """Read anew each time, so a key that was taken away is refused at once."""
        try:
            return {"pin": None, "keys": {}} | read_json(self._path)
        except FileNotFoundError:
            return {"pin": None, "keys": {}}

    def set_pin(self, pin: str) -> None:
        if len(pin) < PIN_LENGTH:
            raise ValueError(f"the PIN needs {PIN_LENGTH} characters or more")
        salt = secrets.token_hex(16)
        write_json(self._path, self._read() | {"pin": {"salt": salt, "hash": _pin_hash(pin, salt)}})

    def add_key(self, name: str) -> str:
        """A new key; it is not kept and cannot be shown again."""
        if not KEY_NAME.fullmatch(name):
            raise ValueError("a name has up to 40 letters, digits, spaces, dots, dashes and underscores")
        known = self._read()
        if name in known["keys"]:
            raise ValueError(f"there is a key named {name} already")
        key = f"ofk_{secrets.token_urlsafe(32)}"
        known["keys"][name] = {"hash": _key_hash(key), "created": time.time()}
        write_json(self._path, known)
        return key

    def remove_key(self, name: str) -> None:
        known = self._read()
        if known["keys"].pop(name, None) is None:
            raise ValueError(f"no such key: {name}")
        write_json(self._path, known)

    def permit_cut(self) -> None:
        """Let an assistant cut the power of a station that is silent, or of its camera, once in the next minutes."""
        with self._lock:
            write_json(self._path, self._read() | {"cut_until": time.time() + PERMIT_S})

    def use_permit(self) -> bool:
        """Good for one attempt, also when that fails: a plug that did not answer may still have switched."""
        with self._lock:
            known = self._read()
            until = known.pop("cut_until", None)
            if until is None:
                return False
            write_json(self._path, known)
            return bool(0 < until - time.time() <= PERMIT_S)

    def allow_pictures(self, report: str, allowed: bool) -> None:
        """Let assistants see what the room camera showed during a run, or no longer."""
        with self._lock:
            known = self._read()
            others = [name for name in known.get("pictures", []) if name != report]
            write_json(self._path, known | {"pictures": [*others, *([report] if allowed else [])]})

    def pictures_allowed(self, report: str) -> bool:
        return report in self._read().get("pictures", [])

    def keys(self) -> dict[str, float]:
        """The names of the keys, with the time each was made."""
        return {name: entry["created"] for name, entry in self._read()["keys"].items()}

    def has_pin(self) -> bool:
        return self._read()["pin"] is not None

    def _open_sessions(self, pin: dict[str, str]) -> dict[str, float]:
        """Until when each is good, by the hash of its token. A new PIN has another salt, which ends them all."""
        try:
            known = read_json(self._sessions)
        except (OSError, ValueError):
            return {}
        now = time.time()
        if known.get("salt") != pin["salt"]:
            return {}
        return {token: until for token, until in known["until"].items() if 0 < until - now <= SESSION_S}

    def sign_in(self, pin: str, address: str) -> str | None:
        """The token of a new session, for the one who knows the PIN."""
        with self._lock:
            known = self._read()["pin"]  # before the try: a PIN that is replaced meanwhile opens nothing
            found = self._try(f"PIN {pin}", address)
            if found is None or known is None:
                return None
            token = secrets.token_urlsafe(32)
            newest = sorted(self._open_sessions(known).items(), key=lambda item: item[1])[1 - MAX_SESSIONS :]
            until = dict(newest) | {_key_hash(token): time.time() + SESSION_S}
            write_json(self._sessions, {"salt": known["salt"], "until": until})
            return token

    def session(self, token: str) -> Caller | None:
        known = self._read()["pin"]
        if known is None or _key_hash(token) not in self._open_sessions(known):
            return None
        return Caller(PERSON, person=True)

    def sign_out(self, token: str) -> None:
        with self._lock:
            known = self._read()["pin"]
            if known is not None and (sessions := self._open_sessions(known)).pop(_key_hash(token), 0.0):
                write_json(self._sessions, {"salt": known["salt"], "until": sessions})

    def caller(self, header: str, address: str) -> Caller | None:
        """Whom an ``Authorization`` header names: ``Bearer <key>`` or ``PIN <pin>``."""
        with self._lock:
            return self._try(header, address)

    def _try(self, header: str, address: str) -> Caller | None:
        count, last = self._wrong.get(address, (0, 0.0))
        if count >= TRIES and self._clock() - last < LOCKED_S:
            raise Locked
        kind, _, secret = header.partition(" ")
        found = self._find(kind.lower(), secret.strip())
        if found is not None:
            if found.person:  # whoever has a key must not get more tries at the PIN with it
                self._wrong.pop(address, None)
        elif secret:
            if len(self._wrong) >= MAX_ADDRESSES:
                self._wrong.clear()
            self._wrong[address] = (1 if count >= TRIES else count + 1, self._clock())
        return found

    def _find(self, kind: str, secret: str) -> Caller | None:
        known = self._read()
        if kind == "bearer":
            tried = _key_hash(secret)
            for name, entry in known["keys"].items():
                if hmac.compare_digest(entry["hash"], tried):
                    return Caller(name, person=False)
        elif kind == "pin" and known["pin"] is not None:
            tried = _pin_hash(secret, known["pin"]["salt"])
            if hmac.compare_digest(known["pin"]["hash"], tried):
                return Caller(PERSON, person=True)
        return None
