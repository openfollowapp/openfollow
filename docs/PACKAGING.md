# Debian packaging (offline `.deb`)

OpenFollow ships as a self-contained Debian package. The primary target is
Raspberry Pi OS (`arm64`), and the same package is built for `amd64` so it also
installs on a commodity x86_64 Debian/Ubuntu host (mini-PC, NUC, laptop). The
`.deb` bundles the runtime **and all Python dependencies** in a private
virtualenv at `/opt/openfollow/venv`, so it installs and runs **with no
internet**. It installs the systemd service, the boot splash, and autostart, and
the `arm64` build is the input artifact for the `rpi-image-gen` appliance image
build (see [Appliance image](#appliance-image-rpi-image-gen); the appliance image
is Pi-only).

> Build time is online; install time is offline. The build resolves PyPI wheels
> and the `pypsn` git dependency and compiles any sdists, then bakes everything
> into the package. `dpkg -i` afterwards fetches nothing.

> **GObject-Introspection stack is the OS's, not bundled.** The venv is created
> with `--system-site-packages` and the pip-built `PyGObject`/`pycairo` are
> removed, so `gi` / GStreamer come from the distro packages (`python3-gi`,
> `python3-gi-cairo`, the `gir1.2-*` typelibs). Reason: pip resolves the newest
> `PyGObject` (the **girepository-2.0** ABI), which Debian
> Trixie (`python3-gi 3.50` on `libgirepository-1.0-1`) cannot load –
> `ImportError: libgirepository-2.0.so.0`. Using the OS bindings keeps the
> bindings, the typelibs and `libgirepository` coherent. Everything else (numpy,
> pygame, bottle, mido, the openfollow package, …) is still bundled in the venv.
> The `PyGObject` floor in `pyproject.toml` therefore tracks what `python3-gi`
> ships, not what pip would pick: a higher floor would declare the configuration
> shipped here unsupported. `tests/test_system_dependencies.py` guards it.
>
> **Do not add `python3-gst-1.0` to `Depends`.** Its `gi/overrides/Gst.py`
> makes `Gst.Caps.get_structure()` return a `StructureWrapper` that lacks
> `.get_value()`, so `video/receiver.py` and `video/detection.py` raise
> `AttributeError` reading frame width/height. The app targets the raw typelib
> `Gst.Structure` (which has `.get_value()`); the GStreamer Python *overrides*
> package is intentionally absent. Keep it uninstalled on the build host too,
> since the `--system-site-packages` venv would otherwise pick up its overrides.

## Files

| Path | Purpose |
| --- | --- |
| `packaging/build-deb.sh` | Builds the `.deb` (run natively on the target arch; `arch` comes from `dpkg --print-architecture`). |
| `packaging/debian/control.in` | Package metadata; `@VERSION@/@ARCH@/@PYTHON_DEP@/@ALSA_DEP@` are filled in by the build from the build host. |
| `packaging/debian/openfollow.service` | Main systemd unit (Cage Wayland kiosk, runs the bundled venv). |
| `packaging/debian/openfollow-splash.service` + `splash.sh` | Boot splash unit + KMS launcher. |
| `packaging/debian/stop-splash.sh` | `openfollow.service`'s one start step. It stops the splash so DRM is free for Cage once the splash has been up 1.5 s, which on a boot is at once; a restart of the unit starts the splash again, so a restart shows it 1.5 s. No fixed sleep for USB devices: the unit starts after udev settles, and the inputs pick up later devices on hotplug. |
| `packaging/debian/render-splash.sh` | Pre-renders the splash PNG at build time. |
| `packaging/debian/{postinst,prerm,postrm}` | Create the `openfollow` user + linger, enable/disable the units. |
| `packaging/debian/preinst.in` + `render-preinst.sh` | On upgrade, back up the station's settings before the new files unpack (see [Settings backups](#settings-backups)). |
| `.github/workflows/release-deb.yml` | Release CI: builds the `.deb`, signs it into an `.ofupdate` bundle, and attaches both to the release – natively per arch on GitHub-hosted `ubuntu-24.04-arm` (arm64) and `ubuntu-24.04` (amd64) runners (each inside a `debian:trixie` container). |

## Install layout

```
/opt/openfollow/venv/                      all Python deps + the openfollow package (incl. the detection backend: onnxruntime + opencv)
/usr/lib/systemd/system/openfollow.service
/usr/lib/systemd/system/openfollow-splash.service
/usr/share/openfollow/{openfollow.svg,splash.png,splash.sh,stop-splash.sh,config.example.toml,install-ndi.sh,install-detection.sh}
/usr/share/openfollow/scripts/export_onnx.py   model-export script (Download Model action shells out to it)
/usr/share/openfollow/models/{yolo26n,yolo26s,yolo26m}.onnx   pre-shipped quality tiers (Fastest/Fast/Balanced)
/usr/share/openfollow/write-to-media         root helper: saves one file to an unmounted USB drive (media.write)
/usr/share/openfollow/keyboard-layout        stdlib-only resolver the session runs for Cage's keyboard layout
/var/lib/openfollow/                       service user home + WorkingDirectory (config.toml)
/var/lib/openfollow/config.example.toml    first-boot seed; bootstrap copies it to config.toml
/var/lib/openfollow/backups/               pre-update settings archives (*.ofbackup) + last-backup.json
```

The example is shipped into `/var/lib/openfollow/` (not just `/usr/share`) because
`bootstrap_config_if_missing` looks for it next to `config.toml` – the
WorkingDirectory – so a fresh device seeds the curated config on first boot
instead of falling back to bare dataclass defaults.

The Pi-appropriate quality tiers (Fastest / Fast / Balanced) are exported at
build time into `/usr/share/openfollow/models/`; on first start the app seeds them
into the detection storage `models/` folder (`openfollow/model_seed.py`, called
from `init_video`) so detection works offline out of the box. The heavier
Accurate / XLarge tiers are Advanced downloads (a Pi can't run them well). The
export runs in a throwaway venv so torch/ultralytics never enter the `.deb`; it
needs an uplink, so set `OF_DEB_SKIP_MODELS=1` to build on an offline host.

The service runs as a dedicated `openfollow` login user (created by `postinst`)
with `loginctl enable-linger` so `/run/user/<uid>` exists at boot for the Cage
Wayland session. The unit binds web port 80 via `AmbientCapabilities=CAP_NET_BIND_SERVICE`.

### Root helper for removable drives

`/usr/share/openfollow/write-to-media` is a copy of the stdlib-only
`openfollow/privilege/media_writer.py`, run by root as `python3 -I` so it never
imports from the venv. The `media.write` grant in the sudoers drop-in (rendered
from the capability registry) admits exactly one form:
`write-to-media ^write /dev/sd[a-z]+[0-9]*$` – USB mass storage, card readers
included – with the file name and bytes on stdin. The helper checks the drive
again itself (USB, not a disk carrying `/`, `/boot/firmware` or `/mnt/nvme`,
unmounted, FAT32 / exFAT / NTFS / ext4), mounts it `nosuid,nodev,noexec` under
`/run/openfollow-media`, writes without overwriting, syncs and unmounts on every
path. The Pi kernel carries exFAT and `ntfs3` as modules, loaded by `mount`.

## Build it

Run **on the target architecture** – the venv embeds the build host's Python ABI,
so an `arm64` package only runs on `arm64` and an `amd64` one only on `amd64`
(no cross-compile). CI builds both natively as a two-leg matrix: `ubuntu-24.04-arm`
(arm64) and `ubuntu-24.04` (amd64), each inside a `debian:trixie` container so the
venv's Python (3.13) matches the Trixie image; the `ubuntu-24.04` hosts themselves
ship Python 3.12.

```bash
# Build prerequisites (CI installs these automatically):
sudo bash scripts/install-system-deps.sh
sudo apt-get install -y python3-venv python3-dev build-essential pkg-config \
  dpkg-dev libgirepository-2.0-dev libcairo2-dev libasound2-dev \
  python3-cairo gir1.2-rsvg-2.0 librsvg2-bin

bash packaging/build-deb.sh            # -> dist/openfollow_<version>_<arch>.deb
```

The version comes from `pyproject.toml` (`0.2.3rc6` → Debian `0.2.3~rc6`, so a
pre-release sorts before the final release). Override with `OF_DEB_VERSION=…`.

## Install it (offline)

On a host whose base OS already provides the `Depends` (GStreamer, GTK, Cage,
seatd, kanshi, the `gir1.2-*` typelibs, …) – a Pi, or an x86_64 machine on the
same OS release:

```bash
sudo apt-get install -y ./openfollow_*.deb   # or: sudo dpkg -i ./openfollow_*.deb
```

The target must run **Debian 13 (Trixie) / Python 3.13** (Raspberry Pi OS is
Trixie-based): the bundled venv is stamped `python3 (>= 3.13), (<< 3.14)`, so an
older-Python host (Ubuntu 24.04, Debian 12) refuses the install. The service is a
Cage/DRM kiosk, so the machine also needs a GPU + display – it will not come up on
a headless server / VM.

`postinst` creates the user, enables linger, and starts the service. Open the
web UI at `http://<host-ip>/`. On a host that boots to a desktop (a display
manager under `graphical.target`) it also prints the `systemctl set-default
multi-user.target` step, since the display manager holds the display Cage needs;
the install goes ahead either way.

Debian's installer leaves ifupdown in charge, which the station can only read:
the Network page sets addresses only once NetworkManager is installed
(`sudo apt install network-manager`). It leaves an interface still listed in
`/etc/network/interfaces` unmanaged until that stanza is removed.
`network-manager` is deliberately neither a `Depends` nor a `Recommends`: an
offline station cannot download it, and an update by hand with `apt` installs
both (from the release with the offline-update check below on, the in-app
updater installs no `Recommends`).

> In a chroot/image-build context (no running systemd), the maintainer scripts
> enable the units but skip the live start – exactly what `rpi-image-gen` needs.

## Settings backups

Every upgrade, reinstall and downgrade through the package manager archives the
station's settings first, whichever route started it: *Install Latest Version
Online*, *Install .ofupdate File*, or a hand-run `apt` / `dpkg`. The package's
`preinst` does it on `upgrade`, before the new files are unpacked, so it covers
the release that introduces it.

- **What goes in:** `config.toml`, the marker catalog (`markers.toml`, or
  wherever `markers_catalog_path` points), `templates/user/`, the saved lens
  calibrations (`lens-calibrations/`), and a `manifest.json` recording each file's original path, the from / to versions
  and the UTC time. A missing source is skipped and listed in the manifest. The
  Media Gallery and the detection models are left out: an update never rewrites
  them, and they are large.
- **Where:** `/var/lib/openfollow/backups/<station>-v<old>-<YYYYMMDDTHHMMSSZ>.ofbackup`,
  a gzip tar. `<station>` is `psn_system_name` without a leading `OpenFollow `,
  and it and the version are reduced to `[A-Za-z0-9._-]` (`0.4.4~rc1` becomes
  `v0.4.4-rc1`); the manifest keeps the exact version.
- **Retention:** the ten newest archives by the timestamp in the name,
  whatever the station was called.
- **Secrets:** `config.toml` carries the web PIN and stream credentials, so the
  folder is `0700` and each archive `0600`, owned by the service user. The
  archives are never exported or peer-broadcast; the diagnostics bundle (E5c)
  lists them by name and size only.
- **Runs as the service user.** The `preinst` is root, but it reads the
  sources as `openfollow`: that user can write `config.toml`, and so the path
  it names, so a root reader would copy any file on the box into an archive
  that user owns.
- **A failed backup never fails the install.** On a full disk it deletes the
  oldest archives one at a time and retries, never the newest one that already
  existed; if it still doesn't fit, or anything else goes wrong, the install
  continues. The outcome goes to `last-backup.json`, which What's new and the
  diagnostics bundle read.

The backup program is `openfollow/privilege/settings_backup.py`. Nothing from
the package is on disk when the `preinst` runs, so `render-preinst.sh` inlines
the program into `preinst.in` at build time; keep it standard-library only.

The web UI restores one: **General → Configuration Backup & Import → Backups on this station**
lists both folders, and **Restore…** writes the archive back, keeping the
station's name, network access and local file paths, and restarts (see the
[config guide](architecture/config.md#config-transfer-export--import--restore-defaults--restore-a-backup)).
It refuses a backup written by a newer version.

To restore by hand (the command restores whatever the archive holds, so an
older archive without `lens-calibrations/` restores the same way):

```bash
sudo systemctl stop openfollow
sudo -u openfollow tar -xzf /var/lib/openfollow/backups/<file>.ofbackup -C /var/lib/openfollow --exclude=manifest.json --exclude=markers.toml
# markers.toml: copy it back to the path manifest.json names
sudo systemctl start openfollow
```

## Release flow

`.github/workflows/release-deb.yml` triggers on a published GitHub Release (or
`workflow_dispatch`) and builds one leg per architecture on GitHub-hosted
`ubuntu-24.04-arm` (arm64) and `ubuntu-24.04` (amd64) runners (each in a
`debian:trixie` container). Each leg wraps its `.deb` in a **signed update bundle**
and attaches both the bundle and the raw `.deb` to the release, so a release
carries `arm64` and `amd64` variants side by side.

The bundle `openfollow_<version>_<arch>.ofupdate` is a plain tar of three members:
the `.deb`, a `SHA256SUMS` line for it, and `SHA256SUMS.sig` – an openssl RSA
signature over the checksum, made with the release private key
(`OPENFOLLOW_RELEASE_PRIVKEY` Actions secret). The matching public key ships in
the package (`openfollow/runtime/release-pubkey.pem`); the device verifies the
signature and checksum before installing (see the in-app updater below).

Both are release assets: the signed `.ofupdate` is what the in-app updater
downloads and verifies, while the raw `openfollow_<version>_<arch>.deb` is
attached for a one-step manual `apt`/`dpkg` install (trusted via GitHub/HTTPS,
like the appliance images). Older releases that shipped only the bundle can have
the `.deb` extracted from it:

```bash
tar xf openfollow_<version>_<arch>.ofupdate openfollow_<version>_<arch>.deb
```

### Depends and offline updates

An update installs offline only when the station already has every package it
pulls in. `make ci` therefore checks each `Depends` and `Recommends` relation
of `control.in`, its placeholders filled with the release host's values
(`packaging/debian/release-build.env`), against
`packaging/debian/depends-baseline`: what v0.5.0 shipped, plus each later
addition with the reason it was accepted. A new package, or a changed version
relation, fails the gate until it is listed there. Unless every station already
has it, the release notes tell operators to update with an internet connection.
`Recommends` counts because an updater older than this check installs them. A
relation stays listed after `control.in` drops it, since a station keeps the
package. `build-deb.sh` refuses to build a release on a host whose Python or ALSA
package differs from `release-build.env`, and only warns on a local build.

On the station, `apply-update.sh` first fetches the update with
`--download-only`. When that fails naming packages the station lacks, the
update stops before anything is stopped or installed, with "This update needs
<packages>: connect the station to the internet and update again." It never
installs a `Recommends`. The station runs its installed release's
`apply-update.sh`, so this protects updates from the release that ships it on.
The updater never refreshes the package lists, so a station that is online but
whose lists name versions the mirror has dropped gets the same message; the
recorded apt error shows the 404.

### What's new notes

A release can ship operator-facing notes that the in-app updater shows once, as
its last step (`openfollow/web/whats_new.py`). Write them in
`openfollow/web/whatsnew/whatsnew.md`: the first line is the version they
describe (`v0.4.4`), the rest is Markdown. Put images in
`openfollow/web/static/whatsnew/` and reference them as
`/assets/whatsnew/<file>`. Keep only the current release's notes. A release that
doesn't touch the file shows a generic confirmation rather than the previous
release's notes, because the version line no longer matches.

## Appliance image (rpi-image-gen)

The appliance image is **Pi-only** (arm64): x86_64 hosts are supported through the
`amd64` `.deb` / `.ofupdate` alone, not a flashable image.

For a turnkey deploy, the `arm64` `.deb` is baked into a flashable **Raspberry Pi
OS Lite (Trixie, arm64) image**, built with
[`rpi-image-gen`](https://github.com/raspberrypi/rpi-image-gen). The image boots
headless straight into the Cage Wayland kiosk. Two board targets are built from the
**same `.deb`, the same custom layer, and a shared base config** – each per-board
config just includes the common base and overrides the device layer + image name:

| Path | Purpose |
| --- | --- |
| `packaging/image/config/openfollow-common.yaml` | Shared base config (not built directly): the `openfollow` account, image size, custom layer, and `.deb` path – everything both boards have in common. |
| `packaging/image/config/openfollow-cm5.yaml` | Build config: **CM5** device (`rpi-cm5` layer, 16 GB eMMC defaults). Includes the common base; overrides only the device layer + image name. |
| `packaging/image/config/openfollow-pi5.yaml` | Build config: **standard Pi 5** device (`rpi5` layer, SD-card default). Includes the common base; overrides only the device layer + image name. |
| `packaging/image/layer/openfollow.yaml` | Custom layer (shared): installs the `.deb` (apt resolves its `Depends` from the Pi OS repos), applies the headless boot config, enables SSH. |

**What the image adds over the `.deb`** (OS/boot concerns the `.deb` deliberately
does not own): silent kiosk boot (`cmdline.txt` console → tty3 + `quiet`,
`disable_splash=1`), HDMI pinned to 1920×1080@60 (DMT), `dtoverlay=disable-wifi` +
`disable-bt`, `getty@tty1` masked, and the SSH server enabled. Every
`/etc/sudoers.d` drop-in is set to `0440` (rpi-image-gen writes its passwordless
rule at the build's umask), and the build fails unless `visudo -c` passes on the
image.

**Network stack: NetworkManager.** The layer installs and enables `network-manager`
(and masks `systemd-networkd`) instead of relying on the stock `systemd-net-min`
layer. OpenFollow's in-app Network page configures interfaces through `nmcli`, so
NetworkManager must own the links – on a `systemd-networkd` image the `nmcli` binary
is absent, the privilege broker's `network.nm.*` rows read as `unavailable`, and the
Network page silently falls back to a read-only view. This also matches the Ansible
deploy path, which already assumes NetworkManager. The `.deb`'s
`NetworkManager-wait-online` drop-in replaces its wait (see **Boot wait for the
network** below).

NetworkManager also owns tagged-VLAN sub-interfaces, which the Network page creates
and removes via two sudoers grants beside the existing `nmcli con mod` / `up` / `down`
rules:

```
/usr/bin/nmcli con add *
/usr/bin/nmcli con delete *
```

Both are wildcarded because their arguments vary per profile: the operator-influenced
name for `add`, the UUIDs of the VLAN's profiles for `delete` (profiles may share a
name, and nmcli given a name deletes every one of them). The narrowing is in the app layer rather than
the sudoers rule: it refuses to delete a profile that is not a VLAN, and refuses to
delete the interface serving the current request. That placement yields an actionable
error rather than a bare sudo failure, and the threat model here is a web user holding
the PIN, not someone with shell access. The runtime drop-in renders both from
`ALL_CAPABILITIES`; only the Ansible playbook mirrors them by hand.

**No-DHCP fallback.** The `.deb` writes
`/etc/NetworkManager/conf.d/10-openfollow-dhcp-fallback.conf`, and the image
carries it by installing the `.deb` rather than writing its own copy: dpkg would
read a second writer as an operator edit and stop the next upgrade at a
conffile prompt. The Ansible playbook writes the same file:

```ini
[connection]
ipv4.dhcp-timeout=2147483647
ipv4.link-local=4
```

Without it a show LAN with no DHCP server leaves the NIC with no IPv4 address
at all – the web server is up and avahi is answering, but nothing can reach
either. `link-local=4` is *fallback* (not `3`, *enabled*): the 169.254 address
appears only once DHCP has given up and goes away again when a lease arrives,
so a healthy LAN never carries a second address.

NetworkManager reads `conf.d` only at startup or on reload, so the `.deb`'s
`postinst` runs `nmcli general reload conf` on a running system (the playbook
has a handler for the same): an install or upgrade arms the fallback without
waiting for the next reboot.

`dhcp-timeout` must not be finite. On expiry NetworkManager fails the
activation with `ip-config-unavailable` and removes the fallback address along
with it, so the station goes dark on that interface for the gap before the next
retry – exactly the outage the drop-in exists to prevent. `2147483647` is
NetworkManager's *infinity*; the literal word `infinity` is accepted by `nmcli`
on a profile but silently ignored here, leaving the built-in 45 s in force.

An infinite timeout also serves the case a shorter one broke: a switch port
without portfast/edge blocks forwarding for roughly 30–50 s of spanning-tree
convergence after link-up, and DHCP that never gives up still gets the real
lease once the port starts forwarding.

It is a connection **default** rather than a per-profile setting for two
reasons: no profile exists at image-build time (NetworkManager isn't running in
the chroot), and defaults also cover profiles created later. Nothing in the
running app arms it – the application must never rewrite a NIC's persistent
NetworkManager profile, so this is provisioning and only provisioning.

The `.deb` declares it a **conffile**, so an operator who tuned the timeout
keeps that value across an upgrade. The operator reaches a fallen-back station
at `<hostname>.local` or at the address on the on-screen HUD;
`tests/test_dhcp_fallback_provisioning.py` pins the `.deb` and the playbook
against each other and asserts nothing in the app sets these properties at
runtime; `tests/test_image_layer.py` fails if the image writes any file the
`.deb` declares a conffile.

**Boot wait for the network.** `openfollow.service` pulls in
`network-online.target` but is not ordered after it: Cage and the app start
while the network wait runs, so the Operator Screen paints the first picture
without waiting for an address. The app holds back what binds one (a network
video input, the web UI, PSN, the outputs, discovery, catalog sync, input) until
the station interface has an address, or for at most 25 s
(`STARTUP_NETWORK_WAIT_S`), longer than this wait's own 20 s cap; the HUD says
"Waiting for network…" meanwhile. The web UI binds once, so it alone waits on
for its own listen address up to the same deadline: an interface pin needs an
address there, a 169.254 fallback held for 3 s as below.

The stock `NetworkManager-wait-online` runs `nm-online -s`, which waits for
NetworkManager's *startup* to complete: every auto-activated profile activated
or given up on. The infinite `dhcp-timeout` above means an unanswered DHCP
activation never gives up, so on a LAN without DHCP startup never
completes: that wait would run out on every boot, fail the unit and leave
`systemctl is-system-running` at `degraded`, though the fallback address is up
within seconds. Plain `nm-online` (without `-s`) does not help: it waits for an
activated connection, and that profile stays activating.

The `.deb`'s drop-in
(`/usr/lib/systemd/system/NetworkManager-wait-online.service.d/10-openfollow-timeout.conf`)
runs `/usr/share/openfollow/nm-wait-online.sh 20` instead. About four times a second
(`nm-online -s --timeout=0` answers at once) it succeeds when that does, or when
at least one device is activating and every activating device (loopback aside)
holds an IPv4 address. A lease counts at once. A device holding only its 169.254
fallback counts once it has held it for 3 s, on the time since boot (`grace_ms`
in the script), and starts over if it loses it, so a DHCP server that answers
within 3 s of the fallback still gives the station its lease before
`network-online.target` is reached. The app does not wait for that: its outputs
take the first address they see and follow a later lease, as below. Requiring an
activating device keeps the start of a boot, before any carrier, waiting for
startup as before, so a NIC that will get a lease is not raced. After 20 s with
a device still addressless, or on a fallback held for less than the grace, the
unit fails, as it should: the station has no settled address there. On a
cable-less boot nothing activates, and the wait passes as soon as startup
completes.

On a LAN whose DHCP answers later than the grace, the wait passes on the
169.254 address. The app rebinds each plane when its address changes, so the
lease that follows is picked up as on any replug.

**Single account.** `rpi-image-gen`'s `rpi-user-credentials` layer creates the
`openfollow` login user (password `openfollow`, **passwordless sudo**, in the
`video/render/input/audio/plugdev/dialout/sudo` groups) *before* the `.deb`
installs, so the deb's `postinst` finds it and only adds linger + enables the
units. That one account is **both** the SSH maintenance login and the Cage kiosk
service user. **Change the default password on a production unit.**

### Build it

Run natively on arm64 (CI uses a GitHub-hosted `ubuntu-24.04-arm` runner directly
– no container, since `rpi-image-gen`/`mmdebstrap` bootstrap a Trixie rootfs
regardless of host). `rpi-image-gen` is cloned at a pinned ref; the build is
online (apt pulls the deb's `Depends`), the result is offline.

```bash
cp dist/openfollow_*_arm64.deb packaging/image/openfollow.deb
git clone --depth 1 --branch v2.6.0 \
  https://github.com/raspberrypi/rpi-image-gen ~/rpi-image-gen
sudo ~/rpi-image-gen/install_deps.sh
cd ~/rpi-image-gen
# CM5 (eMMC):
./rpi-image-gen build -S /path/to/repo/packaging/image -c openfollow-cm5.yaml
# -> work/image-openfollow-cm5/openfollow-cm5.img (+ a zstd copy under deploy-*/)
# Standard Pi 5 (SD card):
./rpi-image-gen build -S /path/to/repo/packaging/image -c openfollow-pi5.yaml
# -> work/image-openfollow-pi5/openfollow-pi5.img
```

### Flash it (CM5 eMMC)

The CM5's eMMC is not removable, so flash it over USB with
[`rpiboot`](https://github.com/raspberrypi/usbboot): put the carrier in eMMC-boot
mode (nRPIBOOT jumper / `rpiboot -d`), then write the image to the exposed block
device with `rpi-imager` or `dd`. The rootfs auto-expands to fill the eMMC on
first boot.

### Flash it (standard Pi 5, SD card)

Write `openfollow-pi5_<version>.img.xz` to a microSD card with **Raspberry Pi
Imager** (**Choose OS → Use custom**) or `dd`, then boot the Pi 5 from it. The
rootfs auto-expands to fill the card on first boot.

### Root reference (boots by filesystem UUID)

`cmdline.txt` references the root filesystem as `root=UUID=<root-fs-uuid>` and
`/etc/fstab` mounts root and `/boot/firmware` by `UUID=` as well. UUID references
ride the stock `/dev/disk/by-uuid/*` udev links, which are created unconditionally
and resolved by `initramfs-tools` before the root mounts, and a UUID is identical
across boot media (SD / eMMC / NVMe). The `rpi-image-gen` image layout defaults to
`/dev/disk/by-slot/*` symlinks, which depend on a boot-device-gated udev rule
running early in the initramfs; when that rule does not resolve (Pi 5), the kernel
never finds root and boot drops to the initramfs rescue shell. Two SRCROOT hooks
override it: `packaging/image/pre-image.sh` chains
`packaging/image/openfollow-root-ref.sh` onto each `genimage` `exec-pre`, and that
script rewrites the by-slot references to the build's own `ROOT_UUID` / `BOOT_UUID`
(from `img_uuids`). The rewrite fails the build loudly if a by-slot reference ever
survives, so a changed upstream layout can't silently ship an image that boots to a
shell. Guarded by `tests/test_image_root_ref.py`.

### NVMe storage (auto-mount, presence-gated)

The CM5 ships an NVMe **slot**, not a guaranteed drive. A first-boot oneshot
(`openfollow-mount-nvme.service`, defined in `layer/openfollow.yaml` hook 2d)
handles whatever it finds, with an empty slot as an ordinary, fully supported
configuration:

- **No drive** – the unit's `ConditionPathExistsGlob=/dev/nvme*` makes systemd
  skip it cleanly; the appliance boots and runs from eMMC. Never an error, never
  a boot stall.
- **Drive with an existing filesystem** – mounted as-is at `/mnt/nvme`,
  persisted by-UUID in `/etc/fstab` with `nofail` (so a later drive removal
  can't block boot). The drive is **never reformatted**.
- **Truly blank drive** (no partition table, no filesystem, no on-disk
  signatures) – provisioned with a GPT label + a single ext4 partition, then
  mounted. The blank check is conservative: a drive that carries any
  partition/signature but nothing mountable is left untouched, not wiped.

On a mounted drive the hook creates `/mnt/nvme/openfollow/yolo/{models,cache}`
owned by the `openfollow` service user. Detection storage auto-resolves to
`/mnt/nvme/openfollow/yolo` whenever `/mnt/nvme` is mounted, else to a `yolo`
folder beside `config.toml` (`/var/lib/openfollow/yolo`) – see
`resolve_detection_storage_path`. There is no per-unit config edit and no web
field: storage is fully automatic (an absolute `detection.storage_path` in
`config.toml` still overrides). This mirrors the Ansible deploy's mount layout
(`scripts/ansible/install-raspberry-pi.yml`, `mount_nvme`).

### Release flow (CI)

`.github/workflows/release-deb.yml` builds the images in an `image` job that
`needs: build` and fans out over a `target: [cm5, pi5]` matrix. Each leg runs on
its own GitHub-hosted `ubuntu-24.04-arm` runner – so the two boards build in
parallel with an isolated `$RUNNER_TEMP` – downloads the `openfollow-deb-arm64`
artifact from the same run (the arm64 build leg; the image is Pi-only), clones
`rpi-image-gen` at the pinned `v2.6.0`, builds
`openfollow-<target>.yaml`, compresses to `.img.xz`, uploads it as the
`openfollow-image-<target>` workflow artifact, and (on a published release)
attaches it to the GitHub Release next to the `.ofupdate` bundle.

### Software BOM (SBOM)

`rpi-image-gen` ships an `sbom-base` layer (pulled in transitively by the image
layer) that runs [Syft](https://github.com/anchore/syft) over the finished
rootfs on every build. That single scan catalogues **both** the apt/dpkg OS
packages **and** the Python packages in the bundled `/opt/openfollow/venv` – so
it is the authoritative list of every piece of software actually on the image,
with versions and declared licenses. Each `image` matrix leg collects its own and
attaches **`openfollow-<target>_<version>.spdx.json`** (SPDX 2.3 JSON) to the
GitHub Release alongside the `.img.xz`, and uploads it as the
`openfollow-sbom-<target>` workflow artifact on every run. It is the
machine-readable companion to the curated
[`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md). The detection **backend**
(`onnxruntime` + `opencv`) is bundled in the venv, so it appears in the SBOM; the
AGPL model-**export** toolchain (`ultralytics` / `torch`) is not installed in the
image and is documented in the notices instead.

### Compliance gate

The release is gated on that SBOM. After it is collected,
[`packaging/image/check_sbom_compliance.py`](../packaging/image/check_sbom_compliance.py)
scans it and **fails the build before either release-attach** if it finds:

- **NDI** anywhere, by package name – the proprietary NDI SDK/plugin, whose
  license metadata is unreliable.
- **The model-export toolchain** (`ultralytics`) bundled in the **venv** – it is
  AGPL-3.0 and only needed to *export* models on a workstation, never at show
  time. The inference **backend** (`onnxruntime` + `opencv`) is bundled on purpose
  – both are permissively licensed – so detection runs on an offline Pi with no
  pip; the gate scopes to venv (pypi) packages, so a transitive copy in the OS
  media stack (Debian's `gstreamer1.0-plugins-bad` pulls `libonnxruntime`) never
  trips it.

There is **no blanket AGPL-license gate**: OpenFollow itself is
AGPL-3.0-or-later, so AGPL is the image's own license, not a forbidden one. The
Debian operating system it sits beside is an independent work combined on the
same medium (mere aggregation, predominantly GPL-2.0). This proves "the AGPL
export toolchain and NDI are not shipped" is enforced, not just intended, and
keeps the proprietary NDI code out of the image. The accepted, redistributable
Raspberry Pi GPU firmware blob is proprietary but is **not** flagged.

## Removed: in-app git updater

The old web "Update From Source" updater (git pull + `poetry install` + restart)
has been **removed entirely** – the signed-`.deb` release installer is now the
sole update path. (It was already inert on a `.deb` install, where `/opt/openfollow`
is not a git checkout.)

The in-app updater is the **GitHub Releases signed-bundle installer**
([`openfollow/runtime/deb_update.py`](../openfollow/runtime/deb_update.py)): the
General → **Software Update** section's *Install Latest Version Online*
downloads the newest release's `openfollow_<version>_<arch>.ofupdate` bundle,
and *Install .ofupdate File* takes an operator-supplied `.ofupdate` over the
LAN. Both paths verify the bundle's signature (against the on-device public
key) and the `.deb`'s SHA-256 before installing, and fail closed otherwise. See
[`SERVICE.md`](./SERVICE.md#web-update-button) for the install/privilege details.

## macOS `.dmg`

A self-contained macOS app for an **Apple silicon Mac** with macOS 15 or later.
The `.dmg` bundles everything – Python, the GTK / GStreamer / GObject / Cairo / Rsvg
native stack, the detection inference backend (`onnxruntime` + `opencv`), and the
model-export toolchain (`ultralytics` + `torch`) – so it runs on a clean Mac with
nothing pre-installed.

### Files (macOS)

Everything lives under [`packaging/macos/`](../packaging/macos/):

| File | Role |
| --- | --- |
| `build-dmg.sh` | Orchestrates icon → quality-tier models → PyInstaller → macOS minimum check → ad-hoc sign → self-check → DMG. |
| `openfollow.spec` | PyInstaller spec (collects the native stack + detection/export extras + every bundled `models/*.onnx`). |
| `launcher.py` | Bundle entry point: `--export` re-exec, `OPENFOLLOW_SELFCHECK`, and the GUI (seeds per-user config + all quality-tier models on first run). |
| `check_macos_minimum.py` | Build-time check: fails when a bundled Mach-O needs a newer macOS than the Info.plist's `LSMinimumSystemVersion`. |
| `runtime_hook.py` | Points `GI_TYPELIB_PATH` / `GST_PLUGIN_PATH` / GdkPixbuf / GTK theme paths at the bundle before `gi` loads. |
| `config.seed.toml` | First-run config (binds the web UI to port 8080, starts on the test pattern, detection off). |
| `make-icns.sh` | Renders the `.icns` from `openfollow/web/static/icon.svg`. |

### Build it (macOS)

```bash
# One-time host tools (in addition to the documented macOS dev setup):
brew install librsvg create-dmg

make dmg            # -> dist/OpenFollow-<version>-<arch>.dmg
```

`make dmg` is macOS-only, installs the optional `package-macos` Poetry group plus
the `detection` + `export` extras, then runs `build-dmg.sh`. The build host needs
an uplink (torch / ultralytics wheels + the five YOLO26 tier weights). It is
**large** because of torch – on Apple silicon the `.app` is ~900 MB and the
compressed `.dmg` ~350 MB.

The app is **Apple silicon only** and needs **macOS 15.0 or later**.
`build-dmg.sh` refuses any other host and the spec freezes for `arm64`. The
bundled native stack comes from Homebrew bottles, which target the build host's
macOS: today they declare `minos 15.0`. The spec writes that value as
`LSMinimumSystemVersion`, so an older Mac refuses the app with a message instead
of quitting at launch. After the freeze, `check_macos_minimum.py` reads every
bundled Mach-O's minimum (`otool -l`, `LC_BUILD_VERSION`) and fails the build
when one is newer than the declared value. On success it prints the newest
minimum it found, so a declared value above what the libraries need shows in the
build log. When a newer build host's bottles move up, raise
`LSMinimumSystemVersion` in `openfollow.spec` and the version stated here and in
`DEVELOPMENT.md`.

A post-build self-check runs the frozen app with a scrubbed environment (`env -i
HOME=$HOME OPENFOLLOW_SELFCHECK=1 …`) and fails the build unless the bundled
`gi` / GStreamer elements and the detection deps all resolve from inside the
`.app` (every typelib the app pins, the `typefindfunctions` plugin and a
`GstPbutils` Discoverer included) and the app exits cleanly; a failure prints
the exit status and everything the app wrote, such as the missing elements or a
crash. The scrubbed environment does not stop the bundled libgirepository from
falling back to the build host's Homebrew typelibs. So once the check has loaded
the pinned typelibs and imported `GLib` and `Gio`, whose overrides load
`GLibUnix` / `GioUnix` (no typelib depends on them), it reads the path of every
typelib loaded so far. It fails on one whose path, normalised without resolving
links, lies outside `sys._MEIPASS` (`Contents/Frameworks`, into which
PyInstaller links `gi_typelibs` from `Contents/Resources`). The elements it
requires (`REQUIRED_GST_ELEMENTS` in `launcher.py`) are every one the app builds
on macOS: those its pipelines create by name, and those `decodebin` plugs for
Media Gallery uploads and clips and for H.264 / H.265 / MPEG-TS streams.
`tests/test_macos_bundle_contract.py` fails when an element the sources create
by name, or one the diagnostics bundle checks, is missing from that list, and
pins each listed element to a plugin the allowlist keeps.

The About page's **License**, **Third-party notices** and **Written offer** read
`LICENSE`, `THIRD_PARTY_NOTICES.md` and `WRITTEN_OFFER.md` from beside the
`openfollow` package, as in a checkout. The spec bundles them there, so the app
shows them offline, as the `.deb` does from `/usr/share/openfollow`.
The repository's notices and offer describe the Pi image and the `.deb`, so after
the freeze `build-dmg.sh` runs `packaging/macos/bundle_notices.py`, which writes
the macOS app's own over the bundled copies: every native library in the `.app`
matched to the Homebrew formula whose keg ships it (`brew info --json=v2
--installed`, with version, license and homepage), every Python package
PyInstaller froze (`PYZ-00.toc` and `COLLECT-00.toc`) matched to its
distribution in the build venv, and any other library by name; the written offer
is `packaging/macos/WRITTEN_OFFER.md`, which covers the DMG. The build fails
when the bundle holds neither document to replace.

### Build internals (when the native stack breaks)

Freezing a relocated Homebrew GTK / GStreamer tree alongside torch / opencv hits
three native-library traps. Each has a guard that fails the build loudly rather
than shipping a bundle that crashes on launch, so a future spec edit that
regresses one is caught at build time:

- **Analysis-time dyld resolution.** PyInstaller's `gi` hooks resolve
  `libgio` / `libgobject` / `librsvg` / `libgstapp` through `macholib`, which does
  not search the Homebrew prefix. `build-dmg.sh` exports
  `DYLD_FALLBACK_LIBRARY_PATH` to the brew lib dir so the freeze can find them.
- **Vendored-dylib shadowing.** The `cv2`, `pygame`, `Pillow`, and `matplotlib`
  wheels each vendor an older `libglib` / `libintl` / `libharfbuzz` /
  `libfreetype` / `libfontconfig` under `<pkg>/.dylibs/`. PyInstaller dedups
  shared libs by basename, so a vendored copy can win and shadow the newer
  Homebrew build the GObject / pango stack needs (`g_string_copy`,
  `_hb_coretext_font_create`). `build-dmg.sh` prunes those vendored copies before
  the freeze (and swaps `opencv-python` → `opencv-python-headless`); the spec
  asserts every collected `libglib` / `libharfbuzz` comes from a Homebrew source.
- **GStreamer plugin scan.** The `gi` Gst hook collects all 270+ Homebrew
  plugins, including `gst-plugins-rs` ones that embed a Python runtime; GStreamer
  `dlopen`/`dlclose`s every plugin during its registry scan, and one of those
  `dlclose`s runs a matplotlib static destructor with the GIL released → a fatal
  abort in `Gst.init()`. The spec keeps an allowlist of the standard C plugins
  OpenFollow actually uses (and asserts the critical ones – `gtk`, `applemedia`,
  `videoconvertscale`, `videotestsrc`, `imagefreeze` – survive), and
  `runtime_hook.py` pins the versioned `GST_PLUGIN_SYSTEM_PATH_1_0` to the
  bundle's `gst_plugins/` dir so the scan can't recurse into `Frameworks/` and
  pick up `*.cpython-*.so` extension modules as would-be plugins.
- **Dynamically imported Python modules.** PyInstaller's static analysis only
  follows literal `import` statements, so modules pulled in by a runtime string
  are dropped. OpenFollow has three such surfaces: the video input plugins
  (discovered by walking `openfollow.video.inputs` with `pkgutil`), the bottle
  templates (`% from openfollow.<mod> import …` at render time), and `mido`'s
  MIDI backend. A partial collection is the nastiest failure mode here because it
  passes a naive smoke test: the app launches, then crash-loops on the first
  `init_video` (`Unknown video input type: 'testpattern'`) or 500s on the first
  web request (`No module named 'openfollow.web.labels'`). The spec collects the
  whole `openfollow` package plus the `mido.backends` / `rtmidi` modules, and the
  `OPENFOLLOW_SELFCHECK` step asserts the full input-plugin registry resolves and
  every template-imported submodule imports – so a regression fails the build.

### Models

- All five YOLO26 quality tiers (`yolo26{n,s,m,l,x}.onnx`, exported at imgsz 640)
  are generated at build time and seeded into
  `~/Library/Application Support/OpenFollow/yolo/models/` on first launch
  (`launcher.seed_user_data` copies every bundled `.onnx`), so detection runs
  immediately at any quality tier with no download. The seed config defaults the
  Mac to the Balanced tier (`yolo26m.onnx`).
- The web UI **Person Detection → Models → Advanced → Download model** action works from the
  installed app. Because the frozen `sys.executable` is the app (not a Python
  interpreter), the export route re-execs the app in `--export` mode and runs
  `export_onnx` in-process (see `_build_export_argv` in
  [`openfollow/web/routes.py`](../openfollow/web/routes.py)). This is the **same
  operator-clicked, online model-export action** the offline-runtime contract
  already allows as an exception – the desktop bundle just makes it functional.
  It is never on the show data path.
- A Finder-launched `.app` runs with a **read-only working directory** (`/`), and
  ultralytics downloads the `.pt` weights into the cwd. So the launcher's
  `run_export` `chdir`s into the writable storage root
  (`~/Library/Application Support/OpenFollow/yolo/`) and pins
  `YOLO_CONFIG_DIR` / `MPLCONFIGDIR` / `XDG_CACHE_HOME` under it before exporting.

### Logs

The app logs to `~/Library/Logs/OpenFollow/openfollow.log`, which Console lists
under Log Reports. A Finder launch has no terminal, so the file takes over the
process's stdout and stderr, as the journal does on a Pi. Beside every record at
INFO and above it holds what is written there directly, such as GLib, GTK and
GStreamer warnings and an uncaught exception in a thread. The launcher enables
`faulthandler` on stderr, so a native crash (GStreamer, GTK, Cocoa) leaves every
thread's Python traceback at the end of the file.

- **Size:** the file rotates at 5 MB and keeps four copies (`openfollow.log.1`
  the newest), 25 MB at most. Native output counts towards the size, and the
  next record rotates a file it has filled.
- **Restarts:** each process start logs `Process <pid> logging to <path>`, so the
  file shows where a restart or a relaunch begins.
- **Failure:** a file that cannot be opened leaves the log on stderr, with a
  warning in the in-memory ring.
- **Diagnostics:** the bundle reads the file and its copies where a Pi reads the
  journal ([diagnostics](architecture/diagnostics.md#log-sources)).

Only the bundled app writes the file. A source checkout run
(`poetry run openfollow`) logs to its terminal.

### Signing / Gatekeeper

The `.app` is **ad-hoc signed, not notarized**. macOS quarantines it on first
download, so the operator must clear the quarantine flag once:

```bash
xattr -dr com.apple.quarantine "/Applications/OpenFollow.app"
# or: right-click the app -> Open -> Open
```

Notarization (Developer ID + `notarytool` + stapling) and a CI `macos` release
job are tracked follow-ups.

### On-device "Open Web UI"

The Settings-menu **Open Web UI** action opens the local web UI
(`http://127.0.0.1:<port>/`) in the system default browser via `open`. The
embedded WebKitGTK overlay used on Linux/Pi is **not** available on macOS – the
Homebrew `webkitgtk` port renders through X11/Wayland (incompatible with the
native Quartz GTK window) and ships no bottle – so nothing WebKit-related is
bundled. The web server is unchanged and also reachable from any browser on the
LAN at `http://<mac-ip>:8080/`.

### Not bundled

**NDI** is excluded from the macOS bundle. The proprietary NDI SDK (`libndi`) and
the `ndisrc` GStreamer plugin (`libgstndi`) are pruned in `openfollow.spec` – the
SDK would otherwise be redistributed, and the spec now asserts neither survives so
a transitive re-add fails the build. With no `ndisrc` element,
`NdiInput.is_available()` is False, so **NDI does not appear in the source picker
on the Mac app**. (Discovery can't be made to work against a system NDI Tools
install either: the bundle's GStreamer scan is confined to its own `gst_plugins/`,
so a system `ndisrc` is never picked up.) NDI input remains available on the
Raspberry Pi build; receiving NDI on macOS would need a separate, NDI-licensed
build, which is out of scope for the developer DMG.
