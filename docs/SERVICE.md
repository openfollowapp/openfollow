# Service Management (Raspberry Pi)

## Quick Commands

```bash
task install    # One-time setup
task start      # Start service
task stop       # Stop service
task restart    # Restart service
task status     # Check status
task logs       # View logs
task enable     # Autostart at boot
task disable    # Disable autostart
task uninstall  # Remove service
```

## Manual Run

```bash
task dev        # Run manually (not as service)
```

## Autostart from the Web UI

General → Station Settings → **Advanced Settings** carries a **Start OpenFollow at
boot** switch, so a station that has no keyboard attached does not need `task enable` /
`task disable` over SSH. The group is collapsed on every page load. The switch reads
`systemctl is-enabled` when the General section loads rather than a stored flag, so it
reports what the station will do at the next boot – including when the unit was enabled
or disabled from a shell. It does not poll: reload the page to pick up a change made
elsewhere while it is open.

Switching it off leaves the running station alone; it takes effect at the next boot.
The web UI is served by OpenFollow itself, so a station that no longer starts it at
boot serves no page to switch it back on – that needs SSH or a keyboard and screen.
The browser confirms before applying it for that reason.

The switch is absent on macOS and on any host not running OpenFollow as a systemd unit.

## Web Update Button

The General section in the web UI includes a **Software Update** action that installs
a newer OpenFollow release from GitHub Releases as a **signed `.ofupdate` bundle**.
(This is the sole update path; the earlier `git pull` + `poetry install` updater has
been removed – see "Removed: in-app git updater" in [`PACKAGING.md`](./PACKAGING.md).)

A bundle is a tar of the `.deb`, a `SHA256SUMS`, and an RSA signature over it. Before
anything is installed as root, both update paths verify the **signature** (against the
on-device public key) and the **`.deb`'s SHA-256**, and fail closed on any mismatch –
so a tampered, truncated, or unsigned package cannot install.

**Install Latest Version Online:**

1. Queries the GitHub Releases API for the newest published (incl. pre-release) tag of
   the repo in `update_github_repo` (default `openfollowapp/openfollow`).
2. If newer than the installed version, downloads the `openfollow_<version>_<arch>.ofupdate`
   bundle for this device's architecture to `/tmp`.
3. Verifies the bundle signature + checksum, extracts the inner `.deb`, re-checks its
   package identity + architecture, then installs it via `apt-get install`.
4. Restarts the `openfollow` service onto the new version.

**Install .ofupdate File** uploads an operator-supplied `.ofupdate`
bundle over the LAN and installs it the same way – same verification, but no GitHub
fetch and no version gate (downgrades and reinstalls are allowed for a properly signed
bundle).

### Detached install

The install runs in a transient `systemd-run` unit, **detached** from `openfollow.service`:
the package's `prerm` stops the service mid-install, which would otherwise kill the
in-process `apt-get` and leave the package half-configured. The new version clears the
on-disk update status on startup.

### Required privilege

The service user needs a NOPASSWD sudoers rule for the install (`systemd-run` → the
update wrapper script + `apt-get`). The package ships it in
`/etc/sudoers.d/openfollow-privileged` and depends on `sudo`. If the rule is missing, the
update fails with a hint to reinstall the package as root; on a host with no sudo binary,
it asks for `apt install sudo` instead.

### Failure behavior

- A network/API error, a wrong-architecture or non-`openfollow` asset, or a missing
  privilege aborts the update before any package is installed; the service keeps running.
- On failure the staged `/tmp/openfollow-update-*` artifact is removed and the General
  section shows the error.

## Service Details

- **Name:** `openfollow`
- **File:** `/etc/systemd/system/openfollow.service`
- **User:** `openfollow`
- **Display:** HDMI via Cage compositor
- **Auto-restart:** Yes (5s delay)
- **Logs:** `journalctl -u openfollow`

## Web UI unreachable after pinning it to an interface

`web_bind_iface` restricts the web UI to one interface. If that interface is
the wrong one, the UI stops answering where you are. Three ways back, cheapest
first:

1. **The station's own screen.** Settings → Network lists the address that
   reaches the UI on each adapter, and offers **Serve web UI on all
   interfaces**, which clears both `web_bind_iface` and `web_bind` and
   restarts. This works on a gamepad and needs no keyboard or network access,
   and it stays available on a station whose network backend is read-only.
2. **The pinned address.** The same screen shows which address does answer;
   browse to that from a machine on that network.
3. **Edit the config file** over SSH or on the SD card, then restart:

```bash
sudo -u openfollow sed -i '/^web_bind_iface/d;/^web_bind /d' /var/lib/openfollow/config.toml
sudo systemctl restart openfollow
```

A web UI pin exists only in Advanced network mode. A station in Simple holds
none: `network_mode = "simple"` in the config file clears every pin when it
loads, so setting it there and restarting is another way back. In Simple,
Settings → Network shows the station interface alone: an **Interface** row
(Automatic or a named interface; changing it moves all traffic), the IPv4
method, address, DNS, **Apply Changes** and **Renew DHCP lease**.

The pin only ever takes effect on restart, and an interface that has no
address at boot is ignored: the UI serves on every interface and the station
says so both on its own screen and in the web Network Interface Assignment panel. A
pin cannot leave the station with no web UI at all.

## Web UI opened by a venue DNS name refuses to save

A station answers saves through its IP addresses, its hostname and
`<hostname>.local`. Opened by any other name, every page loads and every save
is refused, because the station cannot tell that name from a forged one. On a
venue network whose DNS gives the station its own name, enter that name as
**Custom domain name (FQDN)** under General → Station Settings → Advanced Settings (on a
Mac the field is read only: set the name with `sudo scutil --set HostName`); saves
through it then work, and the station's screen shows it in place of the
`.local` name. On Linux it also goes into `/etc/hosts` and to the venue's DHCP
server as the client FQDN, and saving a changed name reconnects every
interface so the server sees it at once. The station never looks the name up.
If the name was mistyped
or the venue's DNS never pointed it here, Settings → Network on a Linux station's
own screen offers **Remove FQDN**, or delete the `station_fqdn` line from
`/var/lib/openfollow/config.toml`. Where OpenFollow manages the network settings
the button reads **Remove FQDN (interrupts network traffic)**, because clearing
the name reconnects every interface.

## NVMe for YOLO models (recommended on Pi)

If internal flash is nearly full, mount NVMe at `/mnt/nvme` and set:

```toml
[detection]
storage_path = "/mnt/nvme/openfollow/yolo"
```

Then ensure the path exists and is writable by the service user:

```bash
sudo mkdir -p /mnt/nvme/openfollow/yolo/models
sudo chown -R openfollow:openfollow /mnt/nvme/openfollow
```
