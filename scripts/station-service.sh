#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
#
# Install or update the service that runs station checks on request, with this checkout's checks,
# on the test Pi: `make station-service`. A run that goes on there is not disturbed. The web interface
# names the commit it was installed from and links to its source code.
#
#   OPENFOLLOW_TEST_PI  ssh destination of the test Pi (default: openfollow@openfollow-test-pi.local)

set -euo pipefail

TEST_PI="${OPENFOLLOW_TEST_PI:-openfollow@openfollow-test-pi.local}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=10 "$TEST_PI")

commit="$(git -C "$SCRIPTS" rev-parse HEAD)"
[ -z "$(git -C "$SCRIPTS" status --porcelain)" ] || commit="$commit changed"

# -h: htmx, the license and the picture of the concert are links to those of OpenFollow.
COPYFILE_DISABLE=1 tar -ch --exclude __pycache__ --exclude '._*' \
  -C "$SCRIPTS" station_busy.py -C "$SCRIPTS/hw_validation/test_pi" . |
  "${SSH[@]}" 'rm -rf ~/station-service.new && mkdir ~/station-service.new && tar -x --warning=no-unknown-keyword -C ~/station-service.new && echo "'"$commit"'" >~/station-service.new/commit && rm -rf ~/station-service && mv ~/station-service.new ~/station-service'

"${SSH[@]}" bash -s <<'REMOTE'
  set -euo pipefail
  mkdir -p ~/.config/systemd/user
  cp ~/station-service/station_service/station-service.service ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --quiet station-service
  systemctl --user restart station-service
  sleep 2
  systemctl --user --no-pager --lines=3 status station-service
  if [ "$(loginctl show-user "$USER" --property=Linger --value)" != yes ]; then
    echo
    echo "The service ends when nobody is logged in to the test Pi. Once, on the test Pi:"
    echo "  sudo loginctl enable-linger $USER"
  fi
REMOTE
