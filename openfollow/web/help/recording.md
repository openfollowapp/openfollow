# Recording

> Experimental. Shown only with the **Recording** feature on (General tab, Features).

Records the camera's video exactly as it arrives, without decoding or re-encoding it and without the Operator Screen's overlay, together with the marker positions. RTSP, RTP and SRT sources can be recorded; NDI, the Media Gallery and local cameras cannot.

## What a recording holds

- **Video files** (`.mkv`) – one per uninterrupted stretch. When the video stops arriving the recording pauses and goes on in a new file once the video returns; a change of the video format or of the streams the sender carries starts a new file too, which begins at the next full picture of the video.
- **Marker tracks** (`.jsonl`) – one beside each video file, one line per video frame: the controlled markers as moved and as sent, with the prediction profile each runs on, and the markers received from other stations, with where their operator steers them while their station sends the PSN viewer stream, and the prediction profile they run on when exactly one station controls them and says which.
- **Settings** – this station's settings at the start, with passwords and the PIN removed.
- **Diagnostics** (`diagnostics.txt`) – the diagnostics bundle from the start. A recording is listed once its bundle is written, at most two minutes after its start.

A recording is named after the station and the time on the browser's clock when **Start Recording** was pressed.

## Starting it from elsewhere

- **OSC** – `/recording/start` and `/recording/stop` (see OSC Input).
- **HTTP** – `POST /api/recording/start` and `/api/recording/stop`. `GET /api/recording` answers as JSON: the state, how long the recording has run, its size and files, the free space, and why a start is not possible. With a web PIN set, the request must be signed in.

Such a recording is named after the station's own clock, unless the HTTP request sends a `started_at` time.

## Storage

::: linux
Recordings go to the NVMe when one is mounted at `/mnt/nvme`, otherwise to a `recordings` folder on the station's own disk. An SD card is slow and small for video, so a caution shows when recordings land there.
:::
::: macos
Recordings go to a `recordings` folder on this Mac's own disk.
:::
2 GB always stay free for the rest of the station: a recording stops before it would use them, and **Start Recording** stays unavailable until there is room again.

## Recordings

**Download** sends one recording as a ZIP file of its folder, uncompressed, so it starts at once. The recording that is running cannot be downloaded or deleted.

**Ended** says how each one finished:

- **Stopped** – with **Stop Recording**, over OSC or HTTP, or by switching the feature off.
- **OpenFollow stopped** – a restart or shutdown ended it.
- **Station restarted** / **Station shut down** – **Restart Station** or **Shut Down Station** ended it.
- **Disk full** – it stopped to keep 2 GB free.
- **Write error** – the storage refused the video.
- **Interrupted** – it never ended, for example after a power loss. Its files hold what was written until about two seconds before.
