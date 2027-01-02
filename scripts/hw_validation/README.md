# Hardware validation tooling (two-Pi)

End-to-end validation of network-driven features across two devices: a
**device under test (DUT)** running the deployed code, and a **companion**
device that drives traffic at it. The seed here validates the OSC
**operator-message** feature (#330) over unicast **and** multicast; it's meant
to grow into a fuller two-Pi validation suite (see the tracking issue).

## Layout

| Script | Runs on | Purpose |
| --- | --- | --- |
| `operator_message_receiver.py` | DUT | Drives the deployed `OscService` + ingest adapter + store on a real listener; records every accept/clear to JSON. Writes a readiness marker once bound. |
| `operator_message_sender.py` | companion | Fires the operator-message battery (unicast + multicast). |
| `analyze_results.py` | anywhere | Asserts every functionality from the receiver JSON; exits non-zero on failure. |
| `raw_udp_probe.py` | both | Dependency-free UDP reachability preflight – tells a network drop apart from an app bug. |
| `psn_packet_size_probe.py` | DUT | Builds real multi-tracker PSN datagrams with the deployed encoder, round-trips them through a loopback socket at 1500 vs 65535, and guards the receiver's `recvfrom` buffer (#463). |
| `output_protocol_driver.py` | DUT | Drives N moving markers out of the deployed PSN / OTP / RTTrPM servers so real consumer software (PSNView, OTPAnalyzer, OTPView) can be pointed at the live output. `--markers 40` splits every stream; `--markers 13` is the control where nothing splits. Classifies datagrams by their own header bytes and reports per-stream counts and largest size. |
| `output_datagram_size_probe.py` | DUT | Drives the deployed PSN / OTP / RTTrPM send paths at 4-100 markers and asserts no stream emits a datagram past the 1472 B MTU budget - the size at which IP fragments and a loaded show network starts dropping frames. Exits `0` (PASS) / `1` (FAIL). |
| `lens_edge_benchmark.py` | DUT | Times the Lens step's edge suggestions (`find_edge_candidates`, as `/api/wizard/lens/edges` runs it) on synthetic stages and on snapshot JPEGs passed with `--image`, and reports the longest gap a 60 Hz ticker thread sees meanwhile, the stall the frame loop would take. Exits `0` (PASS) / `1` (a scene over `--budget`, default 1 s). |
| `hud_probe.py` | DUT | Measures the Operator Screen on a running station: CPU of the OpenFollow process, its main and HUD render threads and the compositor from `/proc`, and the `hud` section of `/api/stats` (CPU per picture and per repaint or GL render, how many refreshes each picture and video frame stayed on screen), one JSON line per run. Exits `0` (measured) / `2` (no process, or no display drawing). |
| `hud_bench.py` | DUT / anywhere | Times the Operator Screen drawing (`CairoOverlayRenderer.draw`) on the bench scenes in `tests/_hud_scenes.py`, per picture and with `--split` per drawing pass. `--compare <dir>` draws the scenes with another checkout's renderer, each checkout with its own `tests/_hud_scenes.py` (this one's when it has none), rounds alternating, and exits `1` when a scene is more than `--max-slowdown` (default 15 %) slower; `0` otherwise, `2` when a side cannot run or its renderer fails to draw a frame. |
| `osc_socket_options_probe.py` | DUT | Builds clients via the deployed `OscService._make_client` and asserts the broadcast/multicast socket options (#482). |
| `eos_console_probe.py` | workstation | Drives the deployed `OscTransmitterManager` at an Eos console / ETCnomad. `verify` reads Eos's own parameter values back and asserts the bundled ETC Eos templates' X/Y/Z mapping, exiting `0` (mapping correct) / `1` (mismatch or setup fault). `test` / `sweep` / `stream` drive the console for an operator to watch; their exit code reports only whether the sends reached the socket. |
| `marker_catalog_two_station.py` | workstation | Reproduces the clock-skew marker-rename revert across two stations: steps station B's clock ahead, renames on A, asserts the rename holds on both. Exits `0` (PASS) / `1` (FAIL). |
| `osc_marker_paths.py` | companion / workstation | Drives any number of markers along predefined paths (circle, figure8, line, square, spiral, random, static) over OSC, so a receiver can be checked against motion rather than a single static write. Stdlib only. `--dry-run` prints the samples instead of sending. |
| `multi_interface_two_station.py` | workstation | Drives the multi-interface feature end-to-end: creates a tagged VLAN from the web UI, asserts it becomes a pinnable netdev, exercises the delete guards, then proves PSN leaves tagged on the pinned NIC and **stops** when its interface is unavailable. Exits `0` (PASS) / `1` (FAIL). |
| `discovery_containment_probe.py` | DUT | Tallies discovery-beacon and marker-catalog-sync datagrams **per interface, by source IP**, over one window, and asserts either silence everywhere or traffic on one interface and nowhere else. Watches every interface at once, because a leak that moved to a second adapter reads as containment on the one interface you thought to watch. Exits `0` (PASS) / `1` (FAIL). |
| `vlan_tag_probe.py` | DUT | Dependency-free raw-socket capture reporting the 802.1Q tag on each frame. A station ships no `tcpdump` and no uplink to install one. |
| `dhcp_fqdn_probe.py` | companion | Watches the station's DHCP requests by MAC and asserts the Station FQDN went out as option 81 (S and E flags set, no option 12), or after Remove FQDN, the hostname as option 12 and no option 81. Exits `0` (PASS) / `1` (FAIL) / `2` (no request seen). |

## DUT-local probes (no companion)

`psn_packet_size_probe.py` and `osc_socket_options_probe.py` validate OS-level
socket behaviour that fake-socket unit tests can't reach, entirely on the DUT –
no second device, no service stop. Each exits `0` (PASS) / `1` (FAIL):

```sh
# On the DUT, from the repo root
poetry run python scripts/hw_validation/psn_packet_size_probe.py
poetry run python scripts/hw_validation/output_datagram_size_probe.py
poetry run python scripts/hw_validation/osc_socket_options_probe.py
```

- **PSN receive** – a PSN data packet crosses 1500 B at ~15 trackers; a
  `recvfrom(1500)` receiver then silently drops the tail markers every frame.
  The probe confirms the deployed receiver's buffer covers a realistic packet
  (40 trackers ≈ 2.1 kB).
- **Live consumers** – `output_protocol_driver.py` is the one that needs a
  second machine, but only as a *viewer*: it transmits and you watch. Point the
  consumer at a **wired** interface. PSN and OTP are multicast at 60 Hz, and
  60 Hz multicast is routinely dropped over Wi-Fi while low-rate advertisement
  traffic survives - which looks exactly like a broken split. RTTrPM is unicast,
  so it needs `--rttrpm-host <consumer IP>`.

  OTPView and OTPAnalyzer both bind UDP `*:5568` without `SO_REUSEPORT`, so only
  one of them can run at a time; the second silently shows nothing. A packet
  capture has to bind the group address rather than the wildcard to coexist.

  The paging boundary is where to look: at 40 markers the OTP transform splits
  31 + 9, so **points 32-40 are the ones that only appear if paging works**, and
  the name advertisement splits 35 + 5, so **names 36-40 are the second paged
  stream's proof**. Everything below those numbers rides on page 0 and looks
  identical either way.

  `--reverse-ids` registers markers highest id first. The OTP name
  advertisement has to carry one ascending list per *folio* (Section 13.5) and
  a page can only sort what it is handed, so an ascending marker list cannot
  tell a correct split from one that sorts each page separately - this is the
  flag that makes the difference visible on the wire.
- **Output sizes** – every marker-carrying output splits a large set across
  datagrams rather than emitting one oversize datagram. The probe walks the
  marker counts that straddle each stream's boundary (PSN data 14, OTP transform
  32, RTTrPM 35, OTP name advertisement 36, PSN info 85 with short labels) and
  reports the largest datagram per stream.
- **OSC** – a plain `SimpleUDPClient` to `255.255.255.255` raises `EACCES`; the
  probe confirms the deployed `_make_client` sets `SO_BROADCAST` (and reports the
  multicast TTL/loop) so broadcast/multicast rows actually transmit.
- **OSC input interface** – `osc_listen_iface_probe.py` writes a marker over OSC
  and reads the position back through the web API, so it proves *delivery* on a
  station with several adapters, not just what `/proc/net/igmp` claims. It needs
  a marker id and the web PIN:

  ```sh
  sudo /opt/openfollow/venv/bin/python \
      scripts/hw_validation/osc_listen_iface_probe.py --marker 301 --pin 0303
  ```

  Both halves have to hold at once, and either alone passes while the feature is
  broken: the group arrives **only** via the pinned interface, and unicast still
  arrives via **every** one. A listener bound to a single address satisfies the
  first and fails the second in silence – the join keeps reporting success while
  no multicast is ever delivered. Where the group belongs is read from
  `config.toml` (`osc.listen_iface`, else `psn_source_iface`), never from
  `/proc/net/igmp`: judged against the kernel alone, a join on the wrong adapter
  matches itself and passes.

  Worth running **after an interface flap**, not only from a clean boot. A
  membership that cannot be released strands the group on the adapter the pin
  moved off, which a probe run on a freshly-started station cannot see.

- **Sender egress pin** – `egress_pin_probe.py` checks that RTTrPM and OSC
  output pinned to an interface leave on it or not at all, against the
  deployed `pin_socket_egress`. Run it as root (it captures with AF_PACKET),
  pinned to one interface, with `--other-dest` an address the routing table
  sends out of another interface and that answers ARP there:

  ```sh
  sudo /opt/openfollow/venv/bin/python \
      scripts/hw_validation/egress_pin_probe.py --iface eth0.13 --other-dest 192.0.2.50
  ```

  It applies the pin as the service user, then sends unicast, limited
  broadcast, multicast and a TCP connect pinned, each after the same traffic
  unpinned as a control, and fails any leak onto another interface. A control
  that never reaches another interface fails too: the capture could not have
  seen a leak. It also reports what a pinned socket does with 127.0.0.1, which
  is why loopback destinations are never pinned.

## Station FQDN on the wire (companion)

`dhcp_fqdn_probe.py` runs as root on the companion, on an interface that shares a
network with the station, and checks what the station sends its DHCP server.
Start it, then save the Station FQDN on the station (or press Remove FQDN): the
save reconnects every interface, and a reconnecting client broadcasts its
request, so it reaches the companion.

```sh
sudo python3 scripts/hw_validation/dhcp_fqdn_probe.py --iface eth0 \
    --mac 02:00:5e:00:53:01 --expect-fqdn of-1.stage.example.com
sudo python3 scripts/hw_validation/dhcp_fqdn_probe.py --iface eth0 \
    --mac 02:00:5e:00:53:01 --expect-hostname openfollow-noble-bear
```

Capture at the companion, not on the station: a capture on the sender shows
what left it, not what arrived. A renewal is unicast to the server and never
reaches the companion, so a quiet window is inconclusive (`2`), never a pass.

## Eos console / ETCnomad axis convention

`eos_console_probe.py` verifies the bundled **ETC Eos** templates against a real
console. Unit tests pin the wire bytes; only hardware can say which axis each
argument lands on. The probe drives the deployed `OscTransmitterManager` and
`OscService`, so the bytes on the wire are the app's, not a re-render.

```sh
# assert the axis mapping - reads Eos's own values back, no human needed
python3 scripts/hw_validation/eos_console_probe.py --host <EOS_IP> --channel 401 verify

# look at it yourself: one packet / one axis at a time / 30 Hz soak
python3 scripts/hw_validation/eos_console_probe.py --host <EOS_IP> --channel 401 test
python3 scripts/hw_validation/eos_console_probe.py --host <EOS_IP> --channel 401 sweep
python3 scripts/hw_validation/eos_console_probe.py --host <EOS_IP> --channel 401 stream
```

`verify` exits `0` / `1` and needs **OSC TX enabled on the console** pointed back
at `--rx-port` (default 8001). The other three report only that the sends left
the transmitter; their verdict is the operator's, from Augment3d.

**Console setup, the failure modes, and the Eos behaviours that mislead a manual
run are in [`docs/EOS_NOMAD_VERIFICATION.md`](../../docs/EOS_NOMAD_VERIFICATION.md).**
Read it before a first run - notably that Eos silently discards OSC arriving on a
duplicate-subnet interface, which looks exactly like a broken template.

## Two-station marker-catalog conflict (clock skew)

`marker_catalog_two_station.py` runs from a **workstation** (not the Pis) and
drives both stations over HTTP + SSH. It reproduces the field bug where a
clock-ahead peer's stale catalog entry reverted a fresh marker rename: it pauses
NTP and steps station B's clock ~1 h ahead so B's write carries a far-future
`updated_at`, renames the marker on A (normal clock), then asserts both stations
converge on A's name and hold it. B's clock + NTP are restored in a `finally`.

The catalog resolves conflicts by a Lamport logical clock, so the rename wins
despite the skew (on the old wall-clock code the test FAILS – B keeps the stale
name). Needs HTTP reachability to both web UIs and passwordless SSH (key auth) to
both as a sudo-capable user. The marker id must already exist in the catalog.

```sh
# From a workstation on the same LAN
python3 scripts/hw_validation/marker_catalog_two_station.py \
    --a <STATION_A_IP> --b <STATION_B_IP> \
    --ssh-user openfollow --ssh-key ~/.ssh/openfollow_pi
```

## Station checks

The [OpenFollow Testbench](test_pi/README.md) is a test Pi wired to a station and to the
simulating Picos below. [`test_pi/station_check/`](test_pi/station_check/) runs there and
checks the OpenFollow version installed on a station: it moves the simulated devices and
reads what the station makes of them.

```sh
make station-check                              # the short profile
make station-check ARGS="run --scope input"     # and every check of one area: mouse3d, video, power and so on
make station-check ARGS="run --profile full"    # before a release
make station-check ARGS="run --test base.mouse3d --repeat 20"
make station-check ARGS=list
```

The run belongs to the test Pi and goes on when the workstation sleeps; `ARGS=stop` ends
it, a movement run or a test video. Meanwhile the station is marked as busy (`scripts/station_busy.py`), so no gate starts
there, and a run waits for a gate or a recording that is going on.

- **Settings**: a run lays `station_profile.toml` over the station's own settings and puts
  those back at the end, compared byte by byte, also after Ctrl-C or an error. A run that
  died leaves them in `station-check-backup` beside the station's `config.toml`; the next
  run restores them first, `ARGS=restore` does it by hand. What was set in between is then
  kept as `config.toml.station-check-replaced-<time>`. OpenFollow restarts for both, and
  after a check that failed or that changes settings, so the next one starts clean; its
  diagnostics archive then also holds the logs of the run.
- **Devices**: a check names what each Pico has to be:
  `@check("gamepad.two", ..., picos={1: "gamepad", 2: "xbox"})`. Pico 1 always holds
  controller slot 1 and Pico 2 slot 2 (`slot_pins`). Before each check OSC from the
  station itself puts the markers in place, which needs none of the devices.
- **Markers**: the checks move markers 1 and 2. A run does not start when the station's
  catalog lacks one: OpenFollow would add it, there and on every station of the network.
- **Outputs**: during a run the station also sends OTP (system 200), RTTrPM and OSC, the
  last two to the test Pi alone. `receivers.py` reads the packets by the protocol
  descriptions, without OpenFollow or `pypsn`, and refuses what a strict receiver could
  not read.
- **PSN input**: the test Pi sends marker 2 to the PSN group of the network, and the station
  only views it meanwhile. The packets in `psn_packets.py` were made by the reference
  implementation of PSN, not by OpenFollow, and are sent as they are. When another device
  on the network sends a marker 2, these checks end with `error`. Some of the packets also
  carry a marker 1, which has to leave that of the station alone, and numbers no catalog
  knows: for these seconds, other PSN receivers there see marker 1 jump and 15 more trackers.
- **OSC input**: the test Pi is an allowed sender during a run and steers markers 1 and 2
  over the network. The packets in `osc_packets.py` were made by `liblo`, while OpenFollow
  reads OSC with `python-osc`. They cover positions, parking and prediction, wrong types,
  numbers and addresses, damaged packets, 10,000 messages in three seconds, the allowed
  senders and a multicast group. Surface Lock, recordings, paths and operator messages over
  OSC are not checked.
- **Operator Screen**: a USB capture card on the station's HDMI output (1920 x 1080). The
  picture has to match what `grim` reads from the station's compositor, the markers have to
  be where the station says they are on the picture, and a movement has to be even, seen at
  60 pictures a second. Without a card these checks are skipped.
- **Plugs**: Shelly plugs switch the power of the camera. `~/station-check.toml` on the test
  Pi says where they are (`plug.py`); without it these checks are skipped. A plug that is
  switched off gets the time after which it switches on again by itself. The checks of the
  camera (`own_video=True`) run with the station's own video source, all others with a
  still picture of the Media Gallery, except for the two that send a video from the test Pi.
  Those need its packages for test videos and are skipped without them.
  What the camera looks at needs light: in the dark two of them end with `error`.
- **Power**: these checks run last. The station restarts, shuts down and loses its power
  while idle, saving and recording; its settings and marker catalog have to be the same
  afterwards (`checks/power.py`). They leave it alone while someone else is logged in, a
  gate, an update or another recording runs, and delete only recordings of their own.
- **Result**: `report.md`, `report.json` and `summary.md` in `~/station-checks/<time>/` on
  the test Pi. A check that fails runs once more on a restarted OpenFollow and counts as
  `unstable` when it passes then; its picture from the capture card, OpenFollow's log and
  the course of the markers are kept beside the report. Only `summary.md` is free of
  addresses and names.
- **Movement runs**: `make station-check ARGS="move 1 mouse3d circle"` has Pico 1 play a short
  one, with the settings the station has. Each device has some in
  [`movements.toml`](test_pi/station_check/movements.toml), and first of all a minute of
  typical movement: one marker of a real show, without where and when (`typical_minute.csv`),
  turned into what the device has to do at the speed and curve this station has
  (`movement.py`). The station is taken only while one lasts, and nothing stays pressed. A new
  one is a `title` and its `steps` in that file, which explains the words; the tests play it.
- **Video source**: `make station-check ARGS="video show --protocol srt --codec h265"` has the
  station show a video the test Pi sends (`video.py`), over RTSP (port 8554), SRT (8555) or RTP
  (5004), also in 4:3, with pixels that are not square (`--size 576p-16x9`), and in sizes and
  rates above what OpenFollow is made for. Only the settings of its video source are replaced,
  and they come back when the command is stopped (`ARGS=stop`) or after 30 minutes; what was set in between is then in `config.toml.station-check-replaced`.
  `ARGS="video cut"` interrupts the video for 5 seconds. The pictures are a
  clock with a frame counter, the concert OpenFollow brings, a circle that shows whether the
  shape is right, and the data sets that are `free`. Each combination is encoded once, into
  `~/test-clips/` on the test Pi, and then only played: a Pi 5 has no hardware encoder. That
  works with the station free or not and rests during a run. `sender.py` is the one program here that uses GStreamer.
- **A new check** is a function with `@check` in `station_check/checks/`. The first part of
  its name is its area: a commit scope, `power` or `long`. `profiles.toml` says which checks run how often.

How the test Pi and all around it are built and set up is on the page of the [OpenFollow
Testbench](test_pi/README.md). The test Pi needs Python 3.11, `v4l2-ctl` for the pictures,
and an ssh host `station` whose key logs in as the user OpenFollow runs as, with `sudo` for
`systemctl` without a password. The PIN of the web interface is read on the station and
never leaves it.

### On request: the service

[`test_pi/station_service/`](test_pi/station_service/) is a service on the test Pi that takes
orders for runs, so none needs a workstation. `make station-service` installs or updates it.
Its runs use the checks of `main`, or of the branch of this repository an order names,
fetched from GitHub when the run is ordered (`versions.py`); the report names the commit.
Without an uplink it takes the last ones it has. `make station-check` still brings those of
the checkout. Neither changes the OpenFollow version on the station.

```sh
sudo loginctl enable-linger "$USER"                      # once, so it runs with nobody logged in
cd ~/station-service
python3 -m station_service pin                           # the PIN for people
python3 -m station_service key add laptop                # a key for an assistant, shown once
python3 -m station_service key remove laptop
journalctl --user -u station-service                     # who started and stopped what
```

The service listens on port 8863 over plain HTTP, for IPv4 addresses of the local network and
a VPN into it only. Signing in to its web interface (`web.py`) with the PIN lasts 30 days on a
device, and a new PIN signs all of them out. Keys do not open it. Everything it needs is in
`static/`, so it works without internet.

- **Status** shows what is there and missing, the orders that wait, and the run that goes on
  with what HDMI of the station shows, renewed every few seconds. The run writes these
  pictures to the memory of the test Pi while somebody looks (`live.py`), and none whose class
  is internal: not before the test settings are loaded, and not with the station's own video
  when that is no camera. Runs are started, stopped and taken from the list here,
  with the checks of `main` or of a branch.
- **Reports** begin with what did not pass or only at the second try: what was measured, what
  it had to be (`ctx.note(name, value, limit)`), the picture and the log of OpenFollow. What
  passed is folded below. A report can be compared with an earlier one, and its pictures of the
  room camera allowed to assistants or no longer.
- **By hand** is for trying something at once. Each Pico plays the movement runs of the device
  it is to be; Play becomes Stop. The plugs are switched and OpenFollow is restarted here, and
  the page asks before it interrupts a station that does not say what it is doing. Above it is
  the running HDMI picture (`film.py`), whatever the station shows, for people who signed in
  only. A run locks the page and gets the capture card. **Video source** makes the test Pi
  that of the station, and shows what the station makes of it: size and rate, or its trouble
  and its warning. While the station shows a test video, runs wait and nothing else is done by
  hand. What packages are missing stands there too; without them all the rest works.

The API is JSON. Every request needs `Authorization: Bearer <key>` or `Authorization: PIN
<pin>`; five wrong ones lock the sender out for a minute.

| Request under `/api/v1` | |
|---|---|
| `GET /checks?branch=<name>` | the checks, their areas and the profiles, of `main` without a branch |
| `GET /testbench` | station, Picos, capture card and plugs; during a run only that one goes on |
| `POST /runs` | order a run: `profile`, `scopes`, `tests`, `repeat`, `branch`, and `at` for later (`2030-01-31T02:00`, the test Pi's own time without an offset). Answers at once with its `id` |
| `GET /runs`, `GET /runs/<id>` | what goes on, waits (`waits_for` what) and is over; how far one is, and what one that ended early `missed` |
| `DELETE /runs/<id>` | take an order from the list or stop its run, which still restores the settings |
| `POST /plugs/station`, `/plugs/camera` | switch a plug: `on`, and `seconds` (5 to 600) after which one that is off comes on again by itself |
| `POST /picos/1`, `/picos/2` | use a simulated device: `commands` as in [`pico/main.py`](test_pi/pico/main.py) or `wait <ms>`, and `hold` to leave pressed what is pressed |
| `GET /movements` | the movement runs of each device, and the one that goes on |
| `POST /picos/1/movement`, `/picos/2/movement` | play one: `device` and `name`. Answers once it has begun |
| `DELETE /movement` | stop it; the device lets go of everything |
| `GET /video` | what can be sent, the packages that are `missing`, and what goes on: how far it is prepared (`done`), then how long it still lasts and what the station `says` |
| `POST /video` | show a test video on the station: `picture`, `size`, `fps`, `codec`, `protocol`. Answers once it has begun |
| `POST /video/cut` | interrupt it for 5 seconds |
| `DELETE /video` | end it; the station gets its own source back |
| `POST /restart` | restart OpenFollow on the station |
| `POST /restore` | have the station get its settings back after a run that died |
| `GET /reports`, `GET /reports/<name>?than=<name>` | what the runs found, also those from the command line, and what differs from an earlier one |
| `GET /reports/<name>/<file>.png` | what HDMI showed, within the rules below |
| `POST /reports/<name>/pictures` | with the PIN: `allow` assistants to see the room camera's pictures of this run, or no longer |
| `GET /reports/<name>/<file>.log` | the station's log of an attempt that did not pass |

An AI assistant gets the same functions as tools, over the Model Context Protocol under
`/mcp` (`mcp.py`). For Claude Code, with the key in the environment:

```sh
claude mcp add --transport http station-checks http://openfollow-test-pi.local:8863/mcp \
  --header "Authorization: Bearer $STATION_CHECKS_KEY"
```

- One run goes on at a time, also with those from the command line; the others wait. The
  list survives a restart, and a run goes on when only the service restarts.
- An order whose time passed more than an hour ago while the test Pi was off lapses.
- By hand nothing is switched, pressed or restarted during a run, a movement run, a gate or a
  recording; nor is OpenFollow restarted during an update. The station also keeps its power
  then and while somebody is logged in.
- A station that does not say what it is doing is not interrupted until a person agrees: with the
  PIN in the request, or with `python3 -m station_service allow-cut` on the test Pi, which
  lets an assistant try it once in the next ten minutes (`although_silent`). The same goes for
  the camera. The Picos are not used then at all.
- A test video goes on when only the service restarts. The station's own source, its address and
  its login are never part of an answer.
- After a run or a test video that died the service has the station's settings restored first, and tries
  again every minute while the station does not answer.
- Whatever it hands out is free of addresses, stream URLs and passwords, and of the host
  names it can recognise (`redact.py`). A picture shows what is on HDMI, also the address and
  the name of the station.

An assistant that looks at a picture sends it to an outside service, so each has the class of
the video and the test data it was taken with (`station_check/shown.py`):

| Class | Of | Who sees it |
|---|---|---|
| released | the pictures OpenFollow brings, data sets that are `free` | everybody with a key or the PIN |
| room camera | the camera of the station | with the PIN; an assistant once a person allowed it for the run, also with `python3 -m station_service allow-pictures <name>` on the test Pi |
| internal | everything else, also what has no class | nobody, it stays on the test Pi |

The class of a data set stands in [`testdata.toml`](test_pi/station_check/testdata.toml), so
it changes by pull request only. What a run with the checks of another branch or from the
command line calls released counts as room camera.

## Simulated USB devices (Raspberry Pi Pico 2)

[`test_pi/`](test_pi/) makes a Pico 2 a USB device a script can move: 3D Mouse,
gamepad (DirectInput), Xbox controller, MIDI controller, keyboard, or mouse. The
station sees a real device on a real port, so plugging in, unplugging while
something is held and the way through the kernel are part of the check.

| File | Runs on | Purpose |
| --- | --- | --- |
| `pico/roles.py`, `pico/main.py` | Pico 2 | The devices and the loop that puts one of them on the bus. |
| `pico_upload.py` | the USB host | Copies files to the Pico over its USB console, which is open for five seconds after power-on or `restart`, and starts the new program. |
| `pico_command.py` | the Pi wired to the Pico | Sends commands over UART, 115200 baud, 3.3 V. Pico 1: GP0/GP1 to GPIO 15/14 (overlay `uart0-pi5`), Pico 2: GP0/GP1 to GPIO 5/4 (`uart2-pi5`), ground to ground. |

The Pico runs MicroPython 1.29 with `usb-device-hid` and `usb-device-midi` from
[micropython-lib](https://github.com/micropython/micropython-lib) in its `lib` folder.
A Pico powered by its own supply takes a USB power blocker (data only) in the
station's port, so the station does not feed it.

```sh
python3 pico_command.py 1 "plug xbox" "axis lx 500" "wait 1000" "release"
python3 pico_command.py 2 "plug keyboard" "button w 1" "wait 300" "button w 0"
python3 pico_command.py 2 "plug pointer" "at 16384 16384" "button left 1" "wait 100" "button left 0"
```

- `mouse` moves like any mouse, and the station accelerates it. `pointer` names a
  place on the screen (0 to 32767 from the left and the top edge), so a click hits
  what `/api/scene/project` says is there.
- Hold a key or a pad button for 100 ms or more. The station reads their state once
  per frame, so it can miss a shorter press.

## Running

The receiver imports the installed package, so run it from the repo root on the
DUT. If you bind the device's configured OSC port (8765), stop the app first so
the port is free:

```sh
# On the DUT
sudo systemctl stop openfollow.service
cd /home/openfollow/openfollow
python3 scripts/hw_validation/operator_message_receiver.py \
    --port 8765 --group 239.20.20.20 --controlled 3,4 --window 15 &
# wait for the readiness marker (/tmp/of_validate_ready) before sending

# On the companion Pi (after readiness)
cd /home/openfollow/openfollow
python3 scripts/hw_validation/operator_message_sender.py --host <DUT_IP> --port 8765

# Back on the DUT once the window closes
python3 scripts/hw_validation/analyze_results.py /tmp/of_validate_out.json
sudo systemctl start openfollow.service
```

The receiver/sender/analyzer need `pythonosc`, which the project venv provides
(`poetry run python ...`). `raw_udp_probe.py` is pure stdlib.

## What it checks

Unicast + multicast receive; broadcast routing (markerId 0); marker routing
accept (controlled ids) vs drop (uncontrolled); negative-id and empty-message
drops; the `info`/`seconds` fields; clear-by-marker and clear-all.

Overlay-only concerns (title bar, compact layout, `+N more` overflow, top/bottom
placement) are render-layer, not OSC-driven, and are covered by the unit suite
plus on-screen checks – not by this network harness.

## Known caveat: port reachability

On the test bench, UDP to an **arbitrary** port (8790) never reached the DUT
from either the companion Pi or a laptop, while the configured OSC port **8765**
worked – with **no firewall** on the DUT (nft/ufw/firewalld inactive, iptables
absent). Likely switch/AP isolation of non-service ports. Until that's
understood, **bind the harness to 8765** (stop the app first), and run
`raw_udp_probe.py` as a preflight if a run records zero packets:

```sh
# DUT
python3 scripts/hw_validation/raw_udp_probe.py listen --port 8765
# companion
python3 scripts/hw_validation/raw_udp_probe.py send --host <DUT_IP> --port 8765
```

## Multi-interface networking (two stations)

`multi_interface_two_station.py` runs from a **workstation** and drives the DUT
over HTTP + SSH. It is the hardware half of issue #50 - the parts a fake-socket
test cannot reach, because they depend on real frames on a real wire.

```sh
python3 scripts/hw_validation/multi_interface_two_station.py \
    --dut <DUT_IP> --parent eth0 --vlan-id 10 \
    --ssh-user openfollow --ssh-key ~/.ssh/openfollow_pi --pin <WEB_PIN>
```

The two load-bearing checks:

- **Traffic separation** - with PSN pinned to `eth0.10`, every PSN frame on the
  parent carries `vlan 10` and none from this station is untagged. If PSN
  appears untagged on the office LAN the feature has failed at its purpose.
- **Fail closed** - pinning to an interface that has no address must make PSN
  **stop**, closing its sockets rather than rebinding. On a show a dead output
  is diagnosable and a misrouted one is not.

### Four things that make this harder than it looks

**A trunk port is not needed for the tagging check.** Tagging is done by the
host: sending via `eth0.10` makes the kernel add the VLAN header before the
frame reaches `eth0`, so capturing on the parent proves the pin is honoured
even on an access port. Only end-to-end delivery to a second station needs a
trunk. Capture on the **parent** - the VLAN interface sees its own frames
untagged.

**There is no `tcpdump` on a station**, and the offline contract means a
validation step cannot install one. `vlan_tag_probe.py` is a raw `AF_PACKET`
socket in the bundled venv's Python. A tcpdump-based check reports "no traffic"
on every station, which reads as a pass.

**A tag is in the frame on the way out and in socket metadata on the way in.**
The kernel lifts an 802.1Q header off on ingress, so reading the ethernet header
alone finds the tag at the sender and nothing at the receiver - a delivered
frame reports as untagged, which reads as a leak. The probe asks for
`PACKET_AUXDATA` and recovers the tag from there, the same source tcpdump uses
to print `vlan 10`. Note also that a capture sees a multicast group only if
something on that host has joined it: without a joiner the switch prunes the
group and the capture reports zero frames, which reads as "never arrived".

**A VLAN is not pinnable until it has an address.** The interface pickers list
interfaces that *have* an IPv4, so a freshly created VLAN is absent from them
until `Configure` gives it one. The Create banner says so; the script skips the
traffic phases rather than reporting a false failure.

**Do not set the pin through `/api/config/interface_assignment`.**
`psn_source_iface` is device-local, so the JSON section API strips it and
answers `{"success": true}` having written nothing - every later assertion then
measures the old pin. The panel's form POST to `/section/interface_assignment`
is the working path, and the script re-reads the pin to confirm it landed.

### Why the fail-closed check has no cross-station control

Suspending PSN stops the *receiver* as well, which drops the DUT's IGMP
membership for the group. The switch then prunes it from that port, so **every**
station's PSN vanishes from the capture, not just the DUT's. A second station is
therefore not a usable control here; the DUT's own closed send socket plus the
journal line naming the interface are the direct evidence, and that is what the
script asserts.

The script restores what it changed in a `finally`: the PSN pin returns to its
original value and the VLAN it created is deleted. It refuses to start if the
VLAN name already exists, so cleanup can never remove one you rely on.

`--other-nic` and `--companion` are optional; both skip loudly when absent
rather than passing vacuously.

## Operator Screen drawing cost

`hud_bench.py` draws each bench scene (light, full scene with grid, zones,
paths and lens, eight markers, cones, a menu screen) frame by frame into a
1920x1080 picture and reports the CPU time per picture, the median over
rounds. Run it on a Pi 5 for numbers that mean something for a station; a
desktop is faster by a large factor.

```sh
poetry run python scripts/hw_validation/hud_bench.py
poetry run python scripts/hw_validation/hud_bench.py --scenes full --split
# against the merge-base: unpack its package and scenes next to the checkout
rm -rf /tmp/of-base && mkdir -p /tmp/of-base && git archive "$(git merge-base origin/main HEAD)" openfollow tests/_hud_scenes.py | tar x -C /tmp/of-base
poetry run python scripts/hw_validation/hud_bench.py --compare /tmp/of-base
```

With `--compare`, each side draws the scenes of its own checkout, so a change
to the scenes' data (a zone tuple growing a value, say) never hands a renderer
data it cannot read. The scenes change only on purpose, and the report ends
with a line when the two checkouts' scenes differ. A scene only this checkout
has is timed here alone ("base has no such scene"). A checkout without
`tests/_hud_scenes.py` draws this one's, less any scene field its
`OverlayState` lacks; the report names those fields under the scene.

`make ci-remote` runs the comparison against the merge-base by itself after a
green `make ci` when a change touches the drawing paths (`make perf-ab
PERF_BASE=<dir>` is the same step by hand); see the `pre-push-ci` skill.

The timing is CPU time of the drawing thread alone. On a running station the
same picture costs more, since decoding, the GTK main thread and the drawing
thread share the cores and the memory bus.

## Operator Screen on a running station

`hud_probe.py` runs on the station next to the app, with the station's venv,
while the scene you want to measure plays (moving markers: `osc_marker_paths.py`):

```sh
/opt/openfollow/venv/bin/python scripts/hw_validation/hud_probe.py --pin <PIN> --runs 3 --window 20 --label before
```

Each line holds the process and compositor CPU (% of one core), the CPU per
thread (`main`, `hud_render`, GStreamer threads by name), the averaged `hud`
figures and `pictures_on_time`, the share of pictures held exactly the pacing
interval. Repeat runs: the main thread's share moves with how often video and
HUD repaints fall on the same refresh. On the GL display the main thread's cost
per refresh is `gl_render_ms`; the fields that do not apply there (`paint_ms`,
`repaints_per_s`, `clear_ms`) are `null`. A field is averaged over the windows
that report it and left out when none does (see
[hud](../../docs/architecture/hud.md#what-the-operator-screen-costs-apistats--hud)).
