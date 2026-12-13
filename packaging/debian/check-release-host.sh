#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
# Compare the build host with release-build.env, whose values the Depends check in
# make ci expands control.in with. A release (GITHUB_ACTIONS) built elsewhere would
# ship Depends nothing checked, so it is refused; a local build only warns.
# Usage: check-release-host.sh <python X.Y> <alsa package>
set -eu
. "$(dirname "$0")/release-build.env"
[ "$1" = "$RELEASE_PYTHON" ] && [ "$2" = "$RELEASE_ALSA_DEP" ] && exit 0
msg="host has python $1 and $2, the release build python $RELEASE_PYTHON and $RELEASE_ALSA_DEP (packaging/debian/release-build.env)"
if [ -n "${GITHUB_ACTIONS:-}" ]; then
    echo "[build-deb] ERROR: $msg" >&2
    exit 1
fi
echo "[build-deb] WARNING: $msg" >&2
