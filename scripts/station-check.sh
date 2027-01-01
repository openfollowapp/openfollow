#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
#
# Copy this checkout's station checks to the test Pi and run them there against the OpenFollow
# version installed on the station. Used by `make station-check ARGS="run --scope mouse3d"`;
# without ARGS it runs the short profile.
#
# A run belongs to the test Pi: it goes on when this machine sleeps or Ctrl-C ends the output here.
# `make station-check ARGS=stop` ends it, and it then restores the station's settings.
#
#   OPENFOLLOW_TEST_PI  ssh destination of the test Pi (default: openfollow@openfollow-test-pi.local)

set -euo pipefail

TEST_PI="${OPENFOLLOW_TEST_PI:-openfollow@openfollow-test-pi.local}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=10 "$TEST_PI")

[ $# -gt 0 ] || set -- run
printf -v arguments ' %q' "$@"

# A fresh directory each time, so no check of another branch is left in it. -h: some files are links into the repository.
COPYFILE_DISABLE=1 tar -ch --exclude __pycache__ --exclude '._*' \
  -C "$SCRIPTS" station_busy.py -C "$SCRIPTS/hw_validation/test_pi" . |
  "${SSH[@]}" 'rm -rf ~/test_pi.new && mkdir ~/test_pi.new && tar -x --warning=no-unknown-keyword -C ~/test_pi.new && rm -rf ~/test_pi && mv ~/test_pi.new ~/test_pi'

case " $* " in
  *" run "*) ;;
  *) exec "${SSH[@]}" "cd ~/test_pi && python3 -m station_check$arguments" ;;
esac

status="$("${SSH[@]}" "bash -s --$arguments" <<'REMOTE' | tee /dev/stderr | sed -n 's/^exit \([0-9]*\)$/\1/p'
  mkdir -p ~/station-checks
  output=~/station-checks/$(date +%Y%m%d-%H%M%S)-$$.out
  : >"$output"
  cd ~/test_pi
  setsid -f bash -c 'python3 -u -m station_check "$@"; echo "exit $?"' run "$@" >"$output" 2>&1 </dev/null
  mkfifo "$output.follow"
  tail -n +1 -f "$output" >"$output.follow" &
  sed -u '/^exit [0-9]*$/q' <"$output.follow"
  kill $!
  rm "$output.follow"
REMOTE
)"
exit "${status:-3}"
