# Testing on a Debian VM

Some changes can only be judged on a whole station: what the `.deb` does on
install, what systemd starts at boot, which network backend OpenFollow finds,
how platform detection reads the system. Neither the test suite (mocks) nor the
test Pis (Raspberry Pi OS) cover a **generic Debian install**. For that we use a
disposable Debian 13 arm64 VM under QEMU on an Apple-silicon Mac, installed with
the real Debian installer, so it looks like what an operator gets: no desktop,
ifupdown managing the network, an SSH server.

These runs are not part of `make ci`. They are scripted by hand, by a developer
or a coding agent: every step goes over SSH and HTTP, so a run is repeatable and
its results can be quoted in the pull request. A run always works on a snapshot,
so the VM can be thrown back to a known state at any time.

## What it needs

- An Apple-silicon Mac with QEMU (`brew install qemu`); `-accel hvf` runs the
  arm64 guest at native speed.
- About 15 GB of disk for the VM.
- An internet connection while installing, and for any `apt-get install` in a
  test (the VM's first adapter is on QEMU's NAT).

## Build the VM once

Everything lives in one folder, for example `~/VMs/openfollow-debian13-arm64`.

1. Fetch the Debian netboot installer, and make a password and a disk:

   ```bash
   mkdir -p ~/VMs/openfollow-debian13-arm64/installer && cd ~/VMs/openfollow-debian13-arm64
   B=https://deb.debian.org/debian/dists/trixie/main/installer-arm64/current/images/netboot/debian-installer/arm64
   curl -sSfL -o installer/linux $B/linux && curl -sSfL -o installer/initrd.gz $B/initrd.gz
   openssl rand -hex 8 > password.txt && chmod 600 password.txt
   cp /opt/homebrew/share/qemu/edk2-arm-vars.fd vars.fd
   qemu-img create -f qcow2 disk.qcow2 16G
   ```

2. Write `installer/preseed.cfg`. It answers every installer question: user
   `openfollow` with the password from `password.txt`, no root login, the
   standard system plus an SSH server, and, at the end, your SSH key and
   passwordless `sudo` for that user. `10.0.2.2` is the Mac as QEMU's NAT
   network sees it.

   ```
   d-i debian-installer/locale string en_US.UTF-8
   d-i keyboard-configuration/xkb-keymap select us
   d-i netcfg/choose_interface select auto
   d-i netcfg/get_hostname string of-deb
   d-i netcfg/get_domain string
   d-i netcfg/hostname string of-deb
   d-i mirror/country string manual
   d-i mirror/http/hostname string deb.debian.org
   d-i mirror/http/directory string /debian
   d-i mirror/http/proxy string
   d-i passwd/root-login boolean false
   d-i passwd/user-fullname string OpenFollow
   d-i passwd/username string openfollow
   d-i passwd/user-password password <the password from password.txt>
   d-i passwd/user-password-again password <the password from password.txt>
   d-i clock-setup/utc boolean true
   d-i time/zone string Etc/UTC
   d-i clock-setup/ntp boolean true
   d-i partman-auto/disk string /dev/vda
   d-i partman-auto/method string regular
   d-i partman-auto/choose_recipe select atomic
   d-i partman-partitioning/confirm_write_new_label boolean true
   d-i partman/choose_partition select finish
   d-i partman/confirm boolean true
   d-i partman/confirm_nooverwrite boolean true
   d-i partman-efi/non_efi_system boolean true
   d-i apt-setup/cdrom/set-first boolean false
   tasksel tasksel/first multiselect standard, ssh-server
   popularity-contest popularity-contest/participate boolean false
   d-i grub-installer/force-efi-extra-removable boolean true
   d-i grub-installer/only_debian boolean true
   d-i preseed/late_command string in-target mkdir -p /home/openfollow/.ssh; wget -qO /target/home/openfollow/.ssh/authorized_keys http://10.0.2.2:8765/key.pub; in-target chown -R openfollow:openfollow /home/openfollow/.ssh; echo 'openfollow ALL=(ALL) NOPASSWD:ALL' > /target/etc/sudoers.d/90-test; chmod 440 /target/etc/sudoers.d/90-test
   d-i finish-install/reboot_in_progress note
   d-i debian-installer/exit/poweroff boolean true
   ```

3. Serve the preseed and your public key to the installer, and install. The
   installer runs unattended and powers the VM off when it is done (about ten
   minutes); `install.log` shows its progress.

   ```bash
   cp ~/.ssh/id_ed25519.pub installer/key.pub
   (cd installer && python3 -m http.server 8765 --bind 127.0.0.1) &
   qemu-system-aarch64 -M virt -accel hvf -cpu host -smp 4 -m 4096 \
     -drive if=pflash,format=raw,readonly=on,file=/opt/homebrew/share/qemu/edk2-aarch64-code.fd \
     -drive if=pflash,format=raw,file=vars.fd \
     -drive if=virtio,file=disk.qcow2,format=qcow2 \
     -nic user,model=virtio-net-pci \
     -kernel installer/linux -initrd installer/initrd.gz \
     -append "auto=true priority=critical url=http://10.0.2.2:8765/preseed.cfg console=ttyAMA0 interface=auto" \
     -display none -serial file:install.log -no-reboot
   kill %1
   qemu-img snapshot -c fresh disk.qcow2
   ```

## Start, reach and stop it

`start.sh` boots the VM in the background. QEMU forwards the VM's SSH to
`127.0.0.1:2222` and its web UI (port 80) to `127.0.0.1:8088`.

```bash
#!/bin/bash
# Usage: ./start.sh [dhcp|nodhcp]
#   dhcp   (default) one adapter, enp0s1, on QEMU's NAT with DHCP
#   nodhcp enp0s1 on an isolated link with no DHCP server; enp0s2 on NAT for SSH
set -euo pipefail
cd "$(dirname "$0")"
FWD="hostfwd=tcp:127.0.0.1:2222-:22,hostfwd=tcp:127.0.0.1:8088-:80"
case "${1:-dhcp}" in
  dhcp)   NET=(-netdev "user,id=mgmt,$FWD" -device virtio-net-pci,netdev=mgmt,mac=52:54:00:12:34:56,addr=0x1) ;;
  nodhcp) NET=(-netdev socket,id=show,mcast=230.0.0.1:4321 -device virtio-net-pci,netdev=show,mac=52:54:00:12:34:56,addr=0x1
               -netdev "user,id=mgmt,$FWD" -device virtio-net-pci,netdev=mgmt,mac=52:54:00:aa:bb:cc,addr=0x2) ;;
  *) echo "usage: $0 [dhcp|nodhcp]" >&2; exit 2 ;;
esac
exec qemu-system-aarch64 -M virt -accel hvf -cpu host -smp 4 -m 4096 \
  -drive if=pflash,format=raw,readonly=on,file=/opt/homebrew/share/qemu/edk2-aarch64-code.fd \
  -drive if=pflash,format=raw,file=vars.fd \
  -drive if=virtio,file=disk.qcow2,format=qcow2 \
  "${NET[@]}" \
  -device virtio-gpu-pci,addr=0x3 -device qemu-xhci -device usb-kbd \
  -display none -serial file:serial.log -daemonize -pidfile qemu.pid
```

`nodhcp` puts the station adapter on a link of its own with no DHCP server, as
on a show network, and keeps SSH on a second adapter.

`ssh_config` names the VM for SSH. The host key changes with every reinstall,
so it is not recorded:

```
Host of-debian-vm
  HostName 127.0.0.1
  Port 2222
  User openfollow
  IdentityFile ~/.ssh/id_ed25519
  IdentitiesOnly yes
  BatchMode yes
  ConnectTimeout 5
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  LogLevel ERROR
```

```bash
./start.sh
until ssh -F ssh_config of-debian-vm true 2>/dev/null; do sleep 3; done
ssh -F ssh_config of-debian-vm sudo poweroff
```

## Snapshots

| Snapshot | State |
|---|---|
| `fresh` | Plain Debian after the install: ifupdown, no OpenFollow |
| `handed-over` | A released OpenFollow `.deb` installed, and the network handed to NetworkManager as the installation guide describes (`apt install network-manager`, the wired adapter's lines in `/etc/network/interfaces` commented out, reboot) |

A snapshot is applied only while the VM is off. Before a run, keep the state
the VM is in, then start from a base:

```bash
qemu-img snapshot -c before-<topic>-$(date +%Y%m%d) disk.qcow2
qemu-img snapshot -a handed-over disk.qcow2
qemu-img snapshot -l disk.qcow2
```

## Putting a branch on it

To test the packaging itself, build the `.deb` for `arm64`
([PACKAGING.md](PACKAGING.md)) and install it with
`sudo apt-get install -y ./openfollow_<version>_arm64.deb`.

To test application code, copy the branch's `openfollow` package over the one
the installed `.deb` put in `/opt/openfollow/venv`. That only works while the
branch needs no dependency the installed release lacks: compare
`pyproject.toml` between the release tag and the branch first.

```bash
COPYFILE_DISABLE=1 tar --no-xattrs --exclude=__pycache__ -czf /tmp/openfollow-branch.tgz openfollow
scp -F ssh_config /tmp/openfollow-branch.tgz of-debian-vm:/tmp/
ssh -F ssh_config of-debian-vm 'set -e
  SP=/opt/openfollow/venv/lib/python3.13/site-packages
  rm -rf /tmp/branch && mkdir /tmp/branch && tar -xzf /tmp/openfollow-branch.tgz -C /tmp/branch
  owner=$(stat -c %U:%G $SP/openfollow)
  sudo rm -rf $SP/openfollow && sudo cp -a /tmp/branch/openfollow $SP/ && sudo chown -R $owner $SP/openfollow
  sudo systemctl restart openfollow'
```

## A test run

Each case follows the same pattern:

1. **Set up the state** over SSH: install or mask a package, change the boot
   target, edit `/var/lib/openfollow/config.toml` (keep a copy first).
2. **Reboot** the VM. Much of what OpenFollow reads about the system, such as
   the platform and the network backend, is read once when it starts, and a
   reboot is what a station goes through.
3. **Check** what the station reports, from the Mac:
   - `/api/stats` and the other JSON routes:
     `curl -s http://127.0.0.1:8088/api/stats | python3 -m json.tool` (the VM
     has no `curl`)
   - the log: `ssh -F ssh_config of-debian-vm sudo journalctl -b -u openfollow`
   - the web UI in a browser at `http://127.0.0.1:8088`, for what an operator
     sees
4. **Write down** each case and its result in the pull request's test plan.

As an example, the desktop warning was checked this way: no display manager
(supported); LightDM installed (warning names LightDM, its help opens on the
main and the login page); the help's own command run as written (the warning
is gone after the reboot); LightDM masked; and GDM, whose unit is an alias,
installed and then masked.

A station without a usable display is tried by replacing `-device
virtio-gpu-pci,addr=0x3` in `start.sh`: with `-device bochs-display,addr=0x3`
Cage has no 3D acceleration (software rendering), with no graphics device at
all it runs without an Operator Screen.

## What it cannot show

- **The Operator Screen.** The VM has no display; OpenFollow runs, and its log
  and web UI work, but the screen itself is not seen.
- **Hardware:** no GPU decoding, no USB cameras, gamepads, 3D mice or drives,
  no Raspberry Pi firmware or camera. Those need a test Pi.
- **amd64.** The VM is arm64; the amd64 `.deb` needs an x86 machine.
- **Root's password.** The preseed sets none, so a `su` command cannot be
  tried as written.
- **A real show network.** QEMU's NAT and the isolated `nodhcp` link carry no
  multicast to other stations.
