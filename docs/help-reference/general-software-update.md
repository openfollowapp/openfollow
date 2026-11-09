# Software Update

Install a newer OpenFollow release and restart the service – no SSH session needed.

**Installed** shows the version currently running on this device.

**Version … is available** appears when the station's own background check, at startup and when its address changes, found a newer release on GitHub. The section then starts unfolded, unless this browser remembers it folded. Without an internet uplink the check finds nothing and no box appears. While an install is under way it is not shown, and after a failed install the failure shows in its place: what went wrong, with the reason on a second line.

**Install Latest Version Online** queries GitHub for the newest published release. If it is newer than the installed version, a confirmation dialog appears; confirming downloads the signed update bundle (`.ofupdate`) for this device's architecture, verifies it, and installs it. Progress is shown in a locked dialog and the page reloads automatically once the new version is up. The reloaded page then opens **What's new**: the installed release's notes, or a pointer to the full release notes when the package carries none. It appears once per update on this station, and closing it marks it seen; **(What's new)** after the version at the foot of the page opens it again at any time. It also names the settings backup the update made, or why it couldn't make one. Beside **Continue**, a **Support OpenFollow** card links to how to support the project, with a QR code to scan from a phone when the station has no internet. If the device is already current, you'll see an "already up to date" message and nothing is changed.

The install runs detached from the running service (the package restarts the service itself), so the device briefly goes away and comes back on the new version. An install that fails before the service has stopped shows its reason in the dialog, and the running version stays. An update is refused while OpenFollow is restarting. If the updater reports a missing system permission, reinstall the OpenFollow package as root (`apt install --reinstall ./openfollow_<version>_<arch>.deb`), then try again. If it reports that sudo is not installed (a Debian install set up with a root password has none), install it as root with `apt install sudo` first.

> **Needs internet.** This option reaches `api.github.com` and the release download. On an isolated show LAN with no uplink, **Install .ofupdate File** is the path that works.


### On a Mac

The Mac app does not install updates itself.

When the station's background check finds a newer release, this section shows **Version … is available** with a link to its release page, and the footer flag links there too. Download the new version there. Without an internet uplink nothing is shown.

## Settings backup

Before an update installs, the station saves its settings: the configuration, the marker catalog, your own templates and the saved lens calibrations. The Media Gallery and the detection models are not included. Backups are kept in `/var/lib/openfollow/backups/`, one per install, named after the station, the version it came from and the time, for example `brave-otter-v0.4.3-20260929T180000Z.ofbackup`. The ten newest are kept.

The backup holds the web PIN and stream passwords, so only the OpenFollow service user can read it.

If the backup can't be made, for example because the disk is full, the update still installs: the update is often the fix. On a full disk the oldest backups are deleted to make room first, but never the most recent one. To keep a copy of your own, use **Export Configuration** under **General → Configuration Backup & Import** before updating.

To restore a backup, stop the service, then extract `config.toml` and `templates/user/` from the archive into `/var/lib/openfollow/` as the `openfollow` user, and copy `markers.toml` back to the path its `manifest.json` names. A backup is a gzip tar, so `tar xzf` opens it.

## What's verified before install

Every update – online or offline – is checked before anything is installed as root, and refused on any failure:

- **Signature** – the bundle carries a signature made with the OpenFollow release key. The device holds the matching public key and rejects anything not signed by it, so a tampered or third-party package cannot install.
- **Checksum** – the package's SHA-256 must match the signed manifest, so a truncated or corrupted download is caught.
- **Identity** – the package inside must be `openfollow` and match this device's architecture.

## Offline install

For venues with no internet, **Install .ofupdate File** installs an update bundle you supply. It opens a file picker for an `openfollow_<version>_<arch>.ofupdate` bundle, downloaded from the release on a machine that does have internet. Choosing the file starts the install straight away: it uploads over your local network and installs after the same signature + checksum verification as the online path. A locked dialog shows the upload percentage, then the verification and the install, until the page reloads on the new version.

Unlike the online check, the offline path does **not** gate on version – you can deliberately reinstall the same version or downgrade, as long as the bundle is properly signed.

> The bundle is a single file that contains the `.deb`, its checksum, and the signature. Only an `.ofupdate` signed for an OpenFollow release will install – an unsigned or hand-built package is rejected.
