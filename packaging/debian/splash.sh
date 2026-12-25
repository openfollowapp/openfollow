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
#
# While the first start of a new image runs, the picture says so: the image ships
# the marker file, and openfollow-first-start.service removes it when it is done.
set -u
PNG="/usr/share/openfollow/splash.png"
exec python3 - "$PNG" <<'PYEOF'
import ctypes
import glob
import os
import re
import signal
import sys

DRM = "/sys/class/drm"
FIRST_START = "/var/lib/openfollow/first-start"
SPINNER_FPS = 12  # one turn a second
PLUGINS = "/usr/lib/*/gstreamer-1.0"
PIPELINE_PLUGINS = ("coreelements", "imagefreeze", "kms", "multifile", "png", "videoconvertscale")
DRM_IOCTL_SET_MASTER = 0x641E  # _IO('d', 0x1e)
_CONNECTOR = re.compile(r"card(\d+)-.")


def _read(path):
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ""


def pick_picture(png, marker=FIRST_START):
    """The pictures that explain the first start, ``%02d`` in their name, while its marker is there; else *png*."""
    first = os.path.join(os.path.dirname(png), "splash-first-start-%02d.png")
    return first if os.path.exists(marker) and os.path.exists(first % 0) else png


def read_ahead(png):
    """Have the kernel read the pictures while the rest loads: one by one, a busy card holds the spinner for seconds."""
    for path in sorted(glob.glob(png.replace("%02d", "??"))):
        try:
            with open(path, "rb") as f:
                os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_WILLNEED)
        except OSError:
            pass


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
    if "%" in png:
        head = 'multifilesrc location="%s" loop=true caps=image/png,framerate=%d/1 ! pngdec ! videoconvert ! ' % (
            png,
            SPINNER_FPS,
        )
        sink = "kmssink force-modesetting=true"
    else:
        head = "filesrc location=%s ! pngdec ! imagefreeze ! videoconvert ! " % png
        sink = "kmssink force-modesetting=true sync=false"
    if fd is None:
        return head + sink
    if not cids:
        return head + "%s fd=%d" % (sink, fd)
    branches = " ".join("t. ! queue ! %s fd=%d connector-id=%s" % (sink, fd, cid) for cid in cids)
    return head + "tee name=t " + branches


def start_gstreamer(folder=PLUGINS):
    """GStreamer with the pipeline's plugins alone, or with every one when they are not all found.

    Its own start looks through every installed plugin to list them the first time: minutes from a slow card.
    """
    files = [path for name in PIPELINE_PLUGINS for path in glob.glob("%s/libgst%s.so" % (folder, name))[:1]]
    alone = len(files) == len(PIPELINE_PLUGINS)
    if alone:
        # A list of its own, should GStreamer write one: the empty one must not replace root's.
        os.environ.update(GST_PLUGIN_SYSTEM_PATH_1_0="", GST_REGISTRY="/run/openfollow-splash.registry")
    from gi.repository import Gst

    Gst.init(None)
    for path in files if alone else ():
        Gst.Plugin.load_file(path)
    return Gst


def main():
    png = pick_picture(sys.argv[1])
    read_ahead(png)

    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import GLib

    card, cids = pick_outputs()
    fd = None
    if card is not None:
        # One DRM master fd shared by every sink – the whole point.
        fd = os.open(card, os.O_RDWR | os.O_CLOEXEC)
        ctypes.CDLL("libc.so.6", use_errno=True).ioctl(fd, DRM_IOCTL_SET_MASTER, 0)
    Gst = start_gstreamer()
    pipe = Gst.parse_launch(pipeline_desc(png, fd, cids))
    pipe.set_state(Gst.State.PLAYING)
    signal.signal(signal.SIGTERM, lambda *_a: os._exit(0))
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
PYEOF
