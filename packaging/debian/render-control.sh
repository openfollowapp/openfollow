#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
# Fill control.in's placeholders; the .deb build and the Depends check in make ci share it.
# Usage: render-control.sh <control.in> <version> <arch> <python X.Y> <alsa package>
set -eu
[ $# -eq 5 ] || { echo "usage: $0 <control.in> <version> <arch> <python X.Y> <alsa package>" >&2; exit 2; }
py=$4
case "$py" in
    *[!0-9.]* | .* | *. | *.*.* | *..*) py= ;;
    *.*) ;;
    *) py= ;;
esac
[ -n "$py" ] || { echo "render-control: not a Python X.Y version: '$4'" >&2; exit 2; }
python_dep="python3 (>= $py), python3 (<< ${py%%.*}.$((${py#*.} + 1)))"
sed -e "s|@VERSION@|$2|g" \
    -e "s|@ARCH@|$3|g" \
    -e "s|@PYTHON_DEP@|$python_dep|g" \
    -e "s|@ALSA_DEP@|$5|g" \
    "$1"
