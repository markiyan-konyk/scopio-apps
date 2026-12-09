# SCOPIO UI

The web UI for the microscope: live video, stage, galvo, temperature, laser, recording and measurement. It is a Flask server that runs on your computer and talks to the Pi through `scopio_client`.

It owns no hardware and speaks no ROS. Several people can each run their own UI against one microscope.

```
gateway on the Pi  --HTTP / WS / MJPEG-->  ui/run_ui.py  --HTTP-->  your browser
```

## Run

Install, **from inside `ui/`** (the requirements file holds `-e ../scopio_client`, which pip resolves against the current directory):

```bash
cd ui
```

```bash
pip install -r requirements.txt
```

Configure: copy `ui/.env.example` to `ui/.env` and set `SCOPIO_URL` and `SCOPIO_API_KEY`. From `ui/` on Windows:

```bash
copy .env.example .env
```

Or on macOS / Linux:

```bash
cp .env.example .env
```

Run it, from the repo root (any directory works; paths are relative to `run_ui.py`):

```bash
python ui/run_ui.py
```

Open `http://localhost:8080`. The server listens on every interface, so others on your network can reach it at `http://<your-ip>:8080`.

### `.env` keys

A real environment variable wins over the file.

| Key | Default | Meaning |
|---|---|---|
| `SCOPIO_URL` | `http://127.0.0.1:8000` | the Pi's gateway |
| `SCOPIO_API_KEY` | required | minted on the Pi with `generate_api_key.py` |
| `SCOPIO_UI_PORT` | `8080` | this UI's port |
| `SCOPIO_UI_PASSWORD` | `password` | the login password. Change it. An empty value makes login impossible |
| `SCOPIO_RECORDINGS_DIR` | `ui/recordings` | the first clip folder; changeable in the page |
| `SCOPIO_UI_SESSION_SECRET` | random per start | signs the login cookie. Set it to keep logins across restarts |

## Panels

**Left column: instruments.**

- **Laser.** One switch, the only amber control on the page. It is disabled while the relay is offline or the microscope is unreachable, and then shows the last state it reported. Offline is unknown, not off: a last state of ON reads "Relay offline — assume LIVE".
- **Galvo.** X (CH1) and Y (CH2), ±5 V. Moving a slider or typing a value only *stages* it; nothing reaches the AWG. **Update Galvo** sends one sequenced `move_xy` for both axes, and the message says which axes moved and whether a ±2 V relay switch happened. Every 3 s the panel shows where the mirrors really are, including moves made by other clients, unless you have a value staged.
- **Temperature.** The reading, a setpoint box and **Enable**. Typing a setpoint (−20 … 120 °C, then Enter) only stores it. Nothing heats or cools until **Enable** is on. The reading's colour is the status: grey idle, amber driving, green in tolerance, red offline or faulted (hover for the fault).
  Open **Program & live plots** to see the last five minutes of measured temperature and TEC current and to configure a sequence. Add warming ramps, cooling ramps, or constant-temperature holds in order. Ramp rates are degrees per minute in the active controller units. Hold duration starts when the setpoint is commanded. Enable the TEC and select **Run and record**. The Pi runs and records the sequence if you close the UI. **Stop** holds the last commanded setpoint with TEC output enabled. After the run ends, select **Download CSV**. Programs require the matching SCOPIO backend.
- **Save Clips To.** The folder on **the computer running `run_ui.py`** where clips and screenshots go, with that computer's name shown. It cannot change during a recording.

**Centre: video.** The live view, with X/Y/Z stage position in the corner. The status pill says "Microscope unreachable", "Stage unavailable" or "Controller online"; hover for the reason. **Phone** opens phone mode; **Lock** logs out.

**Right column: controls.**

- **Record.** Starts and stops an MP4 recording, written on the UI's computer. Its fps is the **measured** ingest rate, and every ingested frame is written once, so the frame count matches real time. The file is named `recording_<n>_<fps>fps_<length>.mp4` and renamed to the length it really ran.
- **Camera calibration / White Balance / Autofocus.** The camera panel shows measured settings or the reason a job failed. One job runs at a time. Autofocus sweeps ±2000 steps in 15 samples.
- **Sensor mode.** Choose Detail, Fast, or another resolution advertised by the attached camera. The picker shows the resolution, maximum frame rate, and whether the mode uses the full field or a crop. The readout shows the active stream size and frame rate.
- **Jog.** Arrow buttons pan, **Focus + / −** move Z. Keyboard: arrow keys pan, Page Up / Page Down focus. Holding repeats every 110 ms, one request at a time. Every held direction is released when the window loses focus or the tab is hidden.
  Which delta each button sends is a camera-mounting calibration (`dir_delta` in `run_ui.py`): on this rig +x moves the picture left and +y moves it up. After remounting the camera, jog one axis at a time, note which way the picture goes, and update the table.
- **Step Size.** Steps per jog for X, Y and Z (default 40). `‹` / `›` change it by 5, or type a value (at least 1).
- **Polarizer.** Read the current position and raw PHS21 ADC counts. Set a jog step and press **Jog −** or **Jog +** for one movement. Use **Go to angle** after automatic or manual calibration. For a configured two-point calibration, open **Optical zero** and find the reference first. The controller discovers the ADS1115 on the Pi and shows raw ADC counts before calibration. With continuous rotation and a fixed analyzer, **Auto-calibrate** finds two dark positions with a bright maximum between them. It assigns the dark positions 90° and 180° and returns to 90°. These labels define the automatic calibration scale. Use **Stop calibration** to interrupt the sweep. The result lasts until the stage node restarts. **Motor steps** controls the size of **Step −** and **Step +** before or after calibration. Under **Manual calibration**, use **Set 0°**, **Set 90°**, and **Set 180°** to capture the ADC readings at your references. The third valid capture enables angle control without an optical sweep. Use a clear field with fixed camera exposure and gain during the scan. The live calibration plot shows camera intensity and ADC voltage, or raw counts when the IIO scale is unavailable. Select **View calibration curve** to reopen the latest trace saved on the Pi, including a stopped or failed sweep. Keep this page open until the scan finishes. After a failed command, select **Read angle** to reacquire the position.
- **Recording Length.** Hours, minutes, seconds (default 10 min), or **∞** for "until stopped". A finite length is at least 1 s.
- **Freeze / Screenshot.** Freeze holds the picture while the stream and any recording carry on. Screenshot saves the frame on screen (held or live) as `shot_<date>_<time>.jpg` in the clip folder, with the scale bar and any measurement burned in at 1:1 frame pixels.
- **Set Scale / Measure.** Set Scale: click two points a known distance apart, then type the distance in µm. The scale is stored on the Pi with the frame width and sensor window it was measured on. Measure: click two points to get the distance in pixels and µm. The µm per pixel is converted for whichever sensor mode is running. Esc cancels.

**Phone mode.** A full-screen landscape overlay with a move pad, Record, and Focus + / −.

## Code map

| File | What it is |
|---|---|
| `run_ui.py` | the Flask server: config, background workers, every route, the recorder |
| `frontend/index.html` | the page template |
| `frontend/app.js` | all the page's behaviour |
| `frontend/style.css` | all its styling |
| `frontend/login.html` | the login page |
| `frontend/logo.svg` | the logo, inlined into both pages |
| `test_run_ui.py` | offline tests: recorder, routes, auth, page assembly |

### Routes

Everything except `/login`, `/logout` and `/health` needs a login. Without one, `/` redirects to `/login` and every other route answers 401.

| Route | Method | Does |
|---|---|---|
| `/login` | GET, POST | the login form; POST checks the password |
| `/logout` | GET | clears the session |
| `/` | GET | the page |
| `/health` | GET | `{scope_url, scope_reachable, scope_error, frames_ingested, stream_fps}`. No login: it diagnoses the link |
| `/video_feed` | GET | the re-served MJPEG, each frame once |
| `/status` | GET | `{controller_connected, scope_reachable, scope_error, steps}` |
| `/telemetry` | GET | stage position (`null` until reported), fps, target fps, reachability |
| `/move/<direction>` | GET, POST | one jog: `up`, `down`, `left`, `right`, `page_up`, `page_down` |
| `/adjust/<axis>/<inc\|dec>` | GET, POST | step size ± 5 |
| `/set_step/<axis>/<value>` | GET, POST | step size = value |
| `/polarizer/control` | GET, POST | GET reads the angle. POST sends a jog, absolute optical angle, or optical zero scan to the Pi. |
| `/camera/mode` | GET, POST | read or switch the sensor mode `{mode}` |
| `/camera/controls` | GET, POST | Read camera settings or apply manual exposure, analogue gain, and red or blue gain |
| `/camera/calibrate` | POST | Start blank-field calibration. Send `{"auto_expose": true}` for full auto-calibration |
| `/white_balance` | POST | start a white balance (409 if a job is running) |
| `/autofocus` | POST | start an autofocus (409 if a job is running) |
| `/calibration_status` | GET | `{running, last}`, with `last` = `{label, ok, message}` |
| `/get_calibration` | GET | `{um_per_px, um_per_px_width, um_per_px_window}` |
| `/set_calibration` | POST | `{pixels, micrometres, width, window}` → stores the scale |
| `/galvo/status` | GET | `{connected, x, y}` from the node's `position()` |
| `/galvo/update` | POST | `{x, y}`, clamped to ±5 V → `move_xy` |
| `/relay/status` | GET | `{available, on}` |
| `/relay/set` | POST | `{on}` → `relay/set` |
| `/temperature/status` | GET | reading, setpoint, output, in tolerance, units, faults |
| `/temperature/set` | POST | `{setpoint}`, −20 … 120 → `set_setpoint` |
| `/temperature/output` | POST | `{on}` → `output` |
| `/temperature/program` | GET, POST | Read program status or start a sequence with `{units, steps}` |
| `/temperature/program/stop` | POST | Stop the sequence at the last commanded setpoint |
| `/temperature/recordings/<run_id>` | GET | Download the Pi's CSV recording |
| `/set_recording_setting` | POST | `{setting: "duration", value: seconds \| null}` |
| `/start_recording` | POST | start (409 if one is running; 503 with no video yet) |
| `/stop_recording` | POST | stop, waiting up to 15 s for the file to close |
| `/recording_status` | GET | `{recording, duration, remaining, filename}` |
| `/recordings/dir` | GET, POST | read or set the clip folder `{path}`; returns `{path, host}` |
| `/screenshot` | POST | a JPEG body → saved in the clip folder |

### Background workers

- `_subscribe_loop`: WebSocket subscriptions to `camera/state`, `stage/position`, `awg/status`, `temperature/status`, `relay/state` and `calibration`, stored in `State`; then a `health()` check every 3 s.
- `_frame_ingest_loop`: the MJPEG stream into `State.jpeg` and, while recording, the recorder's queue.
- `_record_loop`: one thread per recording, writing the queue to MP4.

Details in [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#the-ui-ui).

### `app.js` sections

| Section | Drives |
|---|---|
| Splash | the load-in screen |
| Movement | jog buttons and keys |
| Step size | the Step Size panel |
| Recording length | the h/m/s boxes and ∞ |
| Recording control + timer | Record, and the countdown |
| Calibration (autofocus / white balance) | the two camera-job buttons |
| Telemetry HUD | X/Y/Z, and the status pill |
| Where clips are saved | Save Clips To |
| Calibration + Measure tools | Set Scale, Measure, the overlay and scale bar |
| Freeze / screenshot | Freeze and Screenshot |
| Sensor mode | Detail / Fast |
| Galvo laser | the Galvo panel |
| GPIO laser relay | the Laser switch |
| Sample temperature | the Temperature row |
| Mobile mode | Phone mode |

## Tests

Install the test packages, from anywhere:

```bash
pip install pytest
```

Run them from `ui/` (no microscope or gateway needed):

```bash
cd ui
```

```bash
python -m pytest -q
```

## Known limitations

- **The state is shared by every user of one UI server**: step sizes, the recording folder, the recording length, and the one recording.
- **It runs on Flask's development server** (`app.run(threaded=True)`), not a production WSGI server.
- **The setpoint floor is −20 °C** (`TEMP_MIN` in `run_ui.py`), above the TC10's own limit.
- The galvo panel's ±5 V range spans the ±2 V relay boundary; the UI does not stop you crossing it.
- **Full Auto-Calibrate** adjusts exposure and analogue gain for a blank field, then calibrates shading and white balance. **Manual camera calibration** lets you set exposure, analogue gain, and red or blue gain. **Calibrate Flat Field** uses the chosen exposure and analogue gain and measures new red and blue gains.
- Several UIs jogging one stage interleave safely at the hardware, but can fight each other.

## Style-refactor backlog

Already identified, not yet done:

- Split `app.js` and `run_ui.py` into modules.
- One push feed (server-sent events or a WebSocket) instead of six polls.
- Consistent JSON responses: some routes answer plain text (`/move`, `/adjust`, `/set_step`).
- Define the limits (±5 V, −20 … 120 °C) in one place; today they are in `run_ui.py`, `app.js` and `index.html`.
- Accessibility labels on the controls.
- Serve with waitress instead of the Flask development server.

## Next

- [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#the-ui-ui): how the UI is built.
- [../docs/TROUBLESHOOTING.md](../docs/TROUBLESHOOTING.md#video-frozen-in-the-ui): frozen video, logins.
- [../docs/HARDWARE_RULES.md](../docs/HARDWARE_RULES.md): why the galvo and temperature panels behave as they do.
