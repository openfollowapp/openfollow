#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
# OpenFollow Wayland kiosk session launcher – runs as the openfollow user.
#
# Resolves XDG_RUNTIME_DIR from the *current* uid rather than a systemd %U
# specifier: in a system unit %U expands to the service-manager uid (0), NOT the
# User= uid, so /run/user/%U would point at the nonexistent /run/user/0 and the
# session would never find its Wayland runtime dir. id -u (this process already
# runs as openfollow) gives the real, install-time-assigned uid.
#
# enable-linger (postinst) makes /run/user/<uid> exist at boot without a login;
# wait for it before starting Cage. This wait lives in ExecStart (not a
# start-pre) so it is not bounded by TimeoutStartSec.
set -u
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
# The unit's ExecStopPost: a try ended by a stop or restart is no evidence about
# the display. Only then does the unit have a job; Cage exits 1 either way.
if [ "${1:-}" = stopped ]; then
  case $(systemctl show -P Job openfollow.service 2>/dev/null) in
  '' | 0) ;;
  *) rm -f "$XDG_RUNTIME_DIR/openfollow-kiosk-attempts" ;;
  esac
  exit 0
fi
# The unit's ExecStop: the app ends first, while its display is still there. GTK
# ends or hangs the app at once when Cage goes before it.
if [ "${1:-}" = stopping ]; then
  proc=/proc cgroups=/sys/fs/cgroup app=''
  for pid in $(sort -n "$cgroups$(cut -d: -f3- $proc/self/cgroup)/cgroup.procs"); do
    case $(cat "$proc/$pid/comm" 2>/dev/null) in python*) ;; *) continue ;; esac
    if grep -q openfollow.main "$proc/$pid/cmdline" 2>/dev/null; then
      app=$pid
      break
    fi
  done
  if [ -z "$app" ]; then
    # Cage takes SIGTERM before it forks the app, then waits for the app without
    # signalling it, so a stop that lands in between would hang.
    if [ -n "${MAINPID:-}" ]; then kill -KILL "$MAINPID"; fi
    exit 0
  fi
  # In fifths of a second, inside TimeoutStopSec: a stop takes up to 28 s plus the
  # last writes. Without a main process Cage has died and the app may hang.
  if [ -n "${MAINPID:-}" ]; then left=170; else left=75; fi
  kill "$app"
  while kill -0 "$app" 2>/dev/null; do
    if [ "$left" -eq 0 ]; then
      kill -KILL "$app"
      break
    fi
    left=$((left - 1))
    sleep 0.2
  done
  exit 0
fi
until [ -d "$XDG_RUNTIME_DIR" ]; do sleep 0.5; done
# Keyboard layout: the station's setting, else /etc/default/keyboard, else us.
# Read line by line, never evaluated; nothing is exported without the helper.
kb_layout='' kb_variant='' kb_source='' kb_model='' kb_options=''
if kb_env=$(/usr/share/openfollow/keyboard-layout env config.toml 2>/dev/null); then
  while IFS='=' read -r key value; do
    case $key in
      options) case $value in *[!A-Za-z0-9_:,-]*) continue ;; esac ;;
      *) case $value in *[!A-Za-z0-9_-]*) continue ;; esac ;;
    esac
    case $key in
      layout) kb_layout=$value ;;
      variant) kb_variant=$value ;;
      source) kb_source=$value ;;
      model) kb_model=$value ;;
      options) kb_options=$value ;;
    esac
  done <<EOF
$kb_env
EOF
fi
if [ -n "$kb_layout" ] && [ -n "$kb_source" ]; then
  export XKB_DEFAULT_LAYOUT="$kb_layout" OPENFOLLOW_KEYBOARD_SOURCE="$kb_source"
  if [ -n "$kb_variant" ]; then export XKB_DEFAULT_VARIANT="$kb_variant"; fi
  if [ -n "$kb_model" ]; then export XKB_DEFAULT_MODEL="$kb_model"; fi
  if [ -n "$kb_options" ]; then export XKB_DEFAULT_OPTIONS="$kb_options"; fi
fi
# Which display Cage gets. The first two tries are the normal one, so a graphics
# device still held or still appearing costs a retry, not the picture. Then the
# CPU draws (pixman), and last the app runs on a virtual display nobody sees, so
# the web UI answers and says why. The file counts the tries whose app never
# started; the app's start removes it, so a restart begins with the normal try.
attempts=''
if [ -r "$XDG_RUNTIME_DIR/openfollow-kiosk-attempts" ]; then
  read -r attempts <"$XDG_RUNTIME_DIR/openfollow-kiosk-attempts"
fi
case $attempts in 1 | 2 | 3) ;; *) attempts=0 ;; esac
set -- /dev/dri/card*
unset OPENFOLLOW_KIOSK_DISPLAY
export OPENFOLLOW_KANSHI_CONFIG=/usr/share/openfollow/kanshi.config
if [ "$attempts" -ge 1 ] && [ ! -e "$1" ]; then
  attempts=3
  export OPENFOLLOW_KIOSK_DISPLAY=no-device WLR_BACKENDS=headless WLR_RENDERER=pixman
  echo "no display the kiosk can use: this station has no graphics device. Starting without an Operator Screen." >&2
elif [ "$attempts" -eq 3 ]; then
  export OPENFOLLOW_KIOSK_DISPLAY=unusable WLR_BACKENDS=headless WLR_RENDERER=pixman
  echo "no display the kiosk can use: Cage could not start on the graphics device, see its errors above. Starting without an Operator Screen." >&2
elif [ "$attempts" -eq 2 ]; then
  export OPENFOLLOW_KIOSK_DISPLAY=software WLR_RENDERER=pixman
  echo "Cage could not start with 3D acceleration, see its errors above. Starting with software rendering." >&2
fi
if [ -n "${OPENFOLLOW_KIOSK_DISPLAY:-}" ]; then
  OPENFOLLOW_KANSHI_CONFIG=/usr/share/openfollow/kanshi-fallback.config
fi
echo "$((attempts + 1))" >"$XDG_RUNTIME_DIR/openfollow-kiosk-attempts"
# kanshi runs *inside* the Cage session (it needs the Wayland display) to apply
# the multi-output layout (mirror all HDMI outputs). -c points at the
# package-managed config (the openfollow user has no ~/.config/kanshi/config,
# unlike the Ansible deploy).
#
# Run the app in the FOREGROUND (do NOT `exec` it) and kill kanshi once it
# returns: the web-UI restart calls sys.exit, relying on Cage exiting so systemd
# (Restart=always) respawns a fresh session. A backgrounded kanshi keeps the
# Cage session non-empty, so with the old `exec python` Cage stayed alive after
# the app died (zombie app, black screen) and systemd never respawned. Killing
# kanshi empties the session so Cage exits cleanly.
exec /usr/bin/cage -- /bin/sh -c \
  'rm -f "$XDG_RUNTIME_DIR/openfollow-kiosk-attempts"; kanshi -c "$OPENFOLLOW_KANSHI_CONFIG" & /opt/openfollow/venv/bin/python -m openfollow.main; rc=$?; kill "$!" 2>/dev/null; exit $rc'
