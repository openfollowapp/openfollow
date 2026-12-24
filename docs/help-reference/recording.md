# Recording

> Experimental. Shown only with the **Recording** feature on (General tab, Features).

Records the camera's video exactly as it arrives, without decoding or re-encoding it and without the Operator Screen's overlay, together with the marker positions. RTSP, RTP and SRT sources can be recorded; NDI, the Media Gallery and local cameras cannot.

## What a recording holds

- **Video files** (`.mkv`) – one per uninterrupted stretch. When the video stops arriving the recording pauses and goes on in a new file once the video returns; a change of the video format or of the streams the sender carries starts a new file too, which begins at the next full picture of the video.
- **Marker tracks** (`.jsonl`) – one beside each video file, one line per video frame: the controlled markers as moved and as sent, and the markers received from other stations.
- **Settings** – this station's settings at the start, with passwords and the PIN removed.
- **Diagnostics** – the diagnostics bundle collected as the recording started, the text file at the top of what **Download diagnostics bundle** gives. A recording is listed once its bundle is written, at most two minutes after its start.

A recording is named after the station and the time on the browser's clock when **Start Recording** was pressed, for example `Stage-Left-20261217-193005`; one started over OSC or HTTP takes the station's own clock, unless the HTTP request sends a `started_at` time. Its folder holds `recording.json` (when and how it started and ended, and where each file starts in the recording), `config.json`, `diagnostics.txt`, and one `<name>-01.mkv` / `<name>-01.jsonl` pair per file, counting up.

Each video file starts at a key frame, with its first frame at time 0. A track line carries that frame's time in the file (`pts`), its time since the recording started (`t`), the browser clock time it stands for (`time`), and every marker's position, speed and, for controlled markers, the position after output smoothing and prediction (`sent`) and the PSN tracker status. When the disk cannot keep up, frames are dropped rather than slowing the video down; the file resumes at the next key frame, and the track never lists a frame the video file does not hold.

## Starting it from elsewhere

A lighting console, a show controller or a script can start and stop a recording too:

- **OSC** – `/recording/start` and `/recording/stop`, arguments ignored. The allowed sender IPs apply. OSC sends no answer.
- **HTTP** – `POST /api/recording/start` and `POST /api/recording/stop`. A refused request answers with the reason. With a web PIN set, the request must be signed in.

`GET /api/recording` answers as JSON:

- `state` – `idle`, `recording` or `paused`. A recording is `paused` while no video arrives, also in the moment before its first picture.
- `name`, `started_at`, `elapsed_s` – the recording that runs, when it started and for how many seconds it has run, pauses included.
- `files`, `size_bytes`, `current_file` – its video files so far, the size of the whole recording, and the file being written.
- `storage` – where recordings go, with the free and the total space.
- `can_start`, `reason` – whether a start would be accepted now, and if not, why.
- `last` – how the last recording since the start of OpenFollow ended.

## Storage

Recordings go to the NVMe when one is mounted at `/mnt/nvme`, otherwise to a `recordings` folder on the station's own disk. An SD card is slow and small for video, so a caution shows when recordings land there. 2 GB always stay free for the rest of the station: a recording stops before it would use them, and **Start Recording** stays unavailable until there is room again.

## Recordings

**Download** sends one recording as a ZIP file of its folder, uncompressed, so it starts at once. The recording that is running cannot be downloaded or deleted.

**Ended** says how each one finished:

- **Stopped** – with **Stop Recording**, over OSC or HTTP, or by switching the feature off.
- **OpenFollow stopped** – a restart or shutdown ended it.
- **Station restarted** / **Station shut down** – **Restart Station** or **Shut Down Station** on Overview or the Operator Screen ended it.
- **Disk full** – it stopped to keep 2 GB free.
- **Write error** – the storage refused the video.
- **Interrupted** – it never ended, for example after a power loss. Its files hold what was written until about two seconds before.
