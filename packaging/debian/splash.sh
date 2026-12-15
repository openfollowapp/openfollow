#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# OpenFollow boot splash launcher.
#
# Mirrors /usr/share/openfollow/splash.png to every connected display of the
# first KMS card that has one, whatever its driver. A single unpinned kmssink
# only drives one connector, and one kmssink process per connector does NOT
# work: DRM master is exclusive per device, so only the first process lights its
# screen while the rest fail with "drmModeSetPlane: Permission denied". Instead
# a single process takes DRM master once and shares that one fd across one
# kmssink per connector (fanned off a tee), so every sink can modeset its own
# CRTC.
#
# A card that reports no connected connector, or no connector ids, gets one
# unpinned kmssink. The helper holds until systemd stops the unit; on SIGTERM it
# exits hard (KillMode=control-group reaps the in-process kmssink), skipping
# GStreamer's NULL-state teardown which can deadlock on kmssink.
set -u
PNG="/usr/share/openfollow/splash.png"
exec python3 - "$PNG" <<'PYEOF'
import ctypes
import os
import re
import signal
import sys

DRM = "/sys/class/drm"
DRM_IOCTL_SET_MASTER = 0x641E  # _IO('d', 0x1e)
_CONNECTOR = re.compile(r"card(\d+)-.")


def _read(path):
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ""


def pick_outputs(drm=DRM):
    """The card to drive and the ids of its connected connectors, or ``(None, [])``.

    The first card with a connected connector wins, pinned to those connectors when all have an id. Else the first
    card whose display connector has not been probed (``unknown``), else the first with any connector, both unpinned.
    """
    try:
        names = sorted(os.listdir(drm))
    except OSError:
        return None, []
    connected, unprobed = {}, set()
    for name in names:
        match = _CONNECTOR.match(name)
        # Writeback is never a display, though vc4's reads connected once probed.
        if match is None or "-Writeback-" in name:
            continue
        card = int(match.group(1))
        ids = connected.setdefault(card, [])
        status = _read(os.path.join(drm, name, "status"))
        if status == "connected":
            cid = _read(os.path.join(drm, name, "connector_id"))
            ids.append(cid if cid.isdigit() else "")
        elif status == "unknown":
            unprobed.add(card)
    for card in sorted(connected):
        ids = connected[card]
        if ids:
            return "/dev/dri/card%d" % card, sorted(ids, key=int) if all(ids) else []
    if connected:
        return "/dev/dri/card%d" % min(unprobed or connected), []
    return None, []


def pipeline_desc(png, fd, cids):
    """The splash pipeline on the card behind *fd* (``None``: kmssink picks one), one sink per connector id."""
    head = "filesrc location=%s ! pngdec ! imagefreeze ! videoconvert ! " % png
    sink = "kmssink force-modesetting=true sync=false"
    if fd is None:
        return head + sink
    if not cids:
        return head + "%s fd=%d" % (sink, fd)
    branches = " ".join("t. ! queue ! %s fd=%d connector-id=%s" % (sink, fd, cid) for cid in cids)
    return head + "tee name=t " + branches


def main():
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gst

    card, cids = pick_outputs()
    fd = None
    if card is not None:
        # One DRM master fd shared by every sink – the whole point.
        fd = os.open(card, os.O_RDWR | os.O_CLOEXEC)
        ctypes.CDLL("libc.so.6", use_errno=True).ioctl(fd, DRM_IOCTL_SET_MASTER, 0)
    Gst.init(None)
    pipe = Gst.parse_launch(pipeline_desc(sys.argv[1], fd, cids))
    pipe.set_state(Gst.State.PLAYING)
    signal.signal(signal.SIGTERM, lambda *_a: os._exit(0))
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
PYEOF
