# OpenFollow Testbench

The OpenFollow Testbench checks a real OpenFollow station end to end, with nobody on site.
Its names, here and in issues and pull requests:

| | |
|---|---|
| **Testbench** | everything on this page together: test Pi, station, camera, simulated devices, plugs, capture card and the programs |
| **Test Pi** | the Raspberry Pi that runs the checks. It is the station's USB devices, switches its power, films its HDMI output, receives what it sends and can be its video source |
| **Station** | the Raspberry Pi with the OpenFollow version under test |
| **Pico** | a Raspberry Pi Pico 2 that simulates one USB device at a time |
| **Check**, **run**, **report** | one test, several of them in a row, and what they found |

This page says how to build the Testbench and how to use it. How the checks work and what
they leave alone is in [Station checks](../README.md#station-checks), the simulated devices
in [Simulated USB devices](../README.md#simulated-usb-devices-raspberry-pi-pico-2).

Addresses, keys and the PIN of a Testbench belong on its test Pi, never in this repository.

## Parts

| Qty | Part | For |
|---|---|---|
| 1 | Raspberry Pi 5, 4 GB or more, with cooler, microSD card and 27 W supply | the test Pi |
| 2 | Raspberry Pi Pico 2 with pin headers | the station's USB devices |
| 2 | USB-A to Micro USB data cable, short | Picos to the station |
| 2 | USB power blocker: passes the data, not the 5 V. A "data blocker" does the opposite | one in each of these cables, at the station |
| 8 | jumper wire, socket to socket | power and UART of the Picos |
| 2 | Shelly Plug M Gen3, or another Shelly with the same HTTP interface | power of station and camera |
| 1 | HDMI capture card, 1080p60 as MJPEG, UVC, with loop-out | what leaves the station's HDMI output |
| 1 | Micro HDMI to HDMI cable, HDMI cable | station to card, card to monitor |
| 1 | network camera with its own supply | the video of the station |

The station is a Raspberry Pi 5 with OpenFollow installed as a package, wired to the same
network as the test Pi. Its supply and that of the camera go into the plugs, that of the
test Pi does not.

## Wiring

```mermaid
flowchart LR
  pi["Test Pi"]
  pico1["Pico 1"]
  pico2["Pico 2"]
  card["Capture card"]
  station["Station"]
  camera["Camera"]
  monitor["Monitor"]
  plug1["Plug: station"]
  plug2["Plug: camera"]
  pi -->|UART, 5 V| pico1 -->|USB, power blocker| station
  pi -->|UART, 5 V| pico2 -->|USB, power blocker| station
  station -->|HDMI| card -->|USB| pi
  card -->|loop-out| monitor
  pi <-->|network| station
  camera -->|network| station
  pi -.->|test video| station
  pi -.->|Wi-Fi| plug1 -->|mains| station
  pi -.->|Wi-Fi| plug2 -->|mains| camera
```

Switch the test Pi off before touching the jumper wires. The numbers are the pins of the
40-pin header and of the Pico, counted along its edge.

| Test Pi | Pico 1 | Test Pi | Pico 2 |
|---|---|---|---|
| 4 (5 V) | 39 (`VSYS`) | 2 (5 V) | 39 (`VSYS`) |
| 6 (ground) | 38 (`GND`) | 9 (ground) | 38 (`GND`) |
| 8 (GPIO 14, sends) | 2 (`GP1`) | 7 (GPIO 4, sends) | 2 (`GP1`) |
| 10 (GPIO 15, receives) | 1 (`GP0`) | 29 (GPIO 5, receives) | 1 (`GP0`) |

- Never connect a Pico to a USB port without a power blocker while its 5 V wire is on: two
  supplies would work against each other.
- `VSYS` is the second pin beside the USB socket on that side. The first one, `VBUS`, stays free.
- Without the power blockers the test Pi would feed the station through its USB ports, and
  taking its power away would not be a real power loss.

## Setting up

### Test Pi

1. Raspberry Pi OS Lite, 64 bit, with `openfollow` as user name and `openfollow-test-pi` as
   host name. Log in with an ssh key.
2. At the end of `/boot/firmware/config.txt`, then restart:

   ```ini
   [pi5]
   dtoverlay=uart0-pi5
   dtoverlay=uart2-pi5
   ```

3. `sudo apt install v4l-utils` for the capture card.
4. To send test videos, which is optional:

   ```sh
   sudo apt install --no-install-recommends python3-gi gir1.2-gst-rtsp-server-1.0 \
     gstreamer1.0-plugins-base gstreamer1.0-x gstreamer1.0-plugins-good \
     gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav
   ```

   `make station-check ARGS="video missing"` names those that are not there.
5. An ssh key of its own for the station, and a host `station` in `~/.ssh/config`:

   ```text
   Host station
     HostName <address of the station>
     User openfollow
     IdentityFile ~/.ssh/id_station
     IdentitiesOnly yes
   ```

   On the station its public key goes into `~/.ssh/authorized_keys` of the user OpenFollow
   runs as, with `restrict` in front of it.

### Picos

Hold `BOOTSEL` while plugging the Pico into a computer and copy MicroPython 1.29 for the
Pico 2 onto the drive that appears. The libraries and the program follow with
`pico_upload.py`, see [Simulated USB devices](../README.md#simulated-usb-devices-raspberry-pi-pico-2).
Give Pico 1 and Pico 2 USB ports of the station and leave them there: a controller slot
belongs to a port.

### Plugs

1. Bring each into the Wi-Fi with the Shelly app or its own access point, and give it a
   fixed address in the router.
2. Switch its cloud off and block its internet access in the router. It needs neither.
3. Set the state after a power loss to **on**. It is off as delivered, and the station would
   then stay off after a power cut.
4. Say on the test Pi, in `~/station-check.toml`, where they are:

   ```toml
   [plugs]
   station = "192.0.2.10"
   camera = "192.0.2.11"
   ```

### Station

- Its marker catalog needs the markers 1 and 2.
- Its video source is the camera. That should look at something with light on it that
  anybody may see.
- HDMI at 1920 x 1080, 60 Hz.

### Test data

Data sets that are not in the repository lie in `~/test-data/<name>/` on the test Pi.
[`testdata.toml`](station_check/testdata.toml) lists them with their checksums and their
class, which also decides who may see a picture of them. A data set that is `free` and holds a
video can be sent to the station as a test video. What is encoded of it lies in `~/test-clips`,
which may be deleted at any time.

### Service

```sh
make station-service                                     # from a workstation
```

Then on the test Pi, once:

```sh
sudo loginctl enable-linger "$USER"                      # it runs with nobody logged in
cd ~/station-service
python3 -m station_service pin                           # for people
python3 -m station_service key add laptop                # for an assistant, shown once
```

Its web interface is then at `http://openfollow-test-pi.local:8863`. Do not forward its port
in the router. From outside, use a VPN into the network.

## Is everything there?

```sh
make station-check ARGS=testbench
```

says as JSON whether the station answers and is free, which Picos and plugs answer, whether
the capture card is there, what the video source lacks, and which version of OpenFollow is
installed. Then
`make station-check` runs the short profile in a few minutes.

## Using it

| | |
|---|---|
| In a browser: start and follow runs, read and compare reports, use plugs and devices by hand, show a test video, watch HDMI | [the web interface](../README.md#on-request-the-service) |
| From a workstation, with the checks of the checkout | [`make station-check`](../README.md#station-checks) |
| From anywhere in the network, with the checks of `main` or a branch | [the API](../README.md#on-request-the-service) |
| By an AI assistant | the same service [over MCP](../README.md#on-request-the-service) |
| A plug or a device by hand | `make station-check ARGS="plug camera off --seconds 30"`, `make station-check ARGS="move 1 mouse3d circle"`, `make station-check ARGS="pico 1 'plug xbox' 'axis lx 500' 'wait 1000'"` |

An assistant can be asked in plain words, for example: "Run the station checks for gamepads
with the branch `fix/gamepad-slot` and tell me what differs from the last run", or "Start the
full profile tonight at two". The checks come from the branch, the OpenFollow version on the
station does not: install that first.

## When something is wrong

| | |
|---|---|
| `Pico 1 is not used: no answer` | The jumper wires, then the two overlays: `ls /dev/ttyAMA0 /dev/ttyAMA2` |
| The Pico answers, the station does not see it | The USB cable carries no data, or a data blocker is in it instead of a power blocker |
| The capture card delivers no picture | It shows its own logo for some seconds after it was opened. Otherwise `v4l2-ctl --list-devices` |
| The page By hand shows no picture | It says why: a run has the capture card, the card is not there, or it delivers nothing because the station is off |
| The station has no test video | The page By hand says what the station says. Ports 8554 (RTSP) and 8555 (SRT) of the test Pi and 5004 (RTP) of the station must not be in use |
| A test video stutters or loses pictures | 2160p and 60 fps are more than OpenFollow is made for. RTP has no way to ask for a lost packet again |
| `HDMI is dark` | Light what the camera looks at |
| `the station is in use` | A gate, a recording, an update or somebody logged in. A busy entry of a check that died ends by itself |
| The station still has the test settings | `make station-check ARGS=restore` |
| The service does not run | `systemctl --user status station-service`, `journalctl --user -u station-service` |
