# API reference

Every gateway endpoint, WebSocket op, service, topic and action, with all fields, read from the scopio repo's code.

Sources: `ros2_ws/src/scopio_gateway/`, `ros2_ws/src/scopio_interfaces/`, `ros2_ws/src/scopio_microscope/` and `camera_server/pi_camera_server.py` in [scopio](https://github.com/markiyan-konyk/scopio).
For concepts (the NaN rule, actions, errors) read [BUILDING_APPS.md](BUILDING_APPS.md) first.

## Conventions

- Every name below is relative to `/scopio`. The gateway reports full names (`/scopio/stage/jog`) in `/interfaces`.
- Auth "key" means an `X-API-Key: <key>` header or a `?api_key=<key>` query parameter.
- "Latched" topics deliver their last value to a new subscriber at once.
- Rates are what the nodes publish at. Subscribe with `rate_hz` to thin them.

## HTTP endpoints

| Method | Path | Auth | Body | Response | Status codes |
|---|---|---|---|---|---|
| GET | `/api/v1/health` | none | — | `{ok, ros_ok, camera_ok, auth_configured, uptime_s}` | 200 |
| GET | `/api/v1/status` | key | — | `{telemetry, camera_ok, gateway_uptime_s}` | 200, 401 |
| GET | `/api/v1/interfaces` | key | — | `{namespace, services, topics, actions}` | 200, 401, 503 |
| POST | `/api/v1/service/<path>?timeout=<s>` | key | the request fields | the response fields | 200, 401, 404, 422, 503, 504 |
| WS | `/api/v1/ws` | key | envelopes | envelopes | see [WebSocket](#websocket) |
| GET | `/api/v1/stream.mjpg` | key | — | `multipart/x-mixed-replace; boundary=FRAME`, JPEG parts | 200, 401, 503 |
| GET | `/api/v1/camera/controls` | key | — | [controls object](#camera-controls) | 200, 401, 502, 503 |
| POST | `/api/v1/camera/controls` | key | a partial controls object | controls object | 200, 401, 500, 502, 503 |
| POST | `/api/v1/camera/mode` | key | `{"mode": "detail" \| "fast"}` | controls object | 200, 400, 401, 500, 503 |
| POST | `/api/v1/camera/white_balance` | key | — | `{red_gain, blue_gain}` | 200, 401, 409, 500, 503 |
| GET | `/api/v1/camera/focus` | key | — | `{metric}` | 200, 401, 503 |
| GET | `/` | none | — | `{name, docs, manual, health}` | 200 |
| GET | `/docs` | none | — | FastAPI's interactive docs for the curated routes | 200 |

There is no `GET /api/v1/camera/mode`. Read the running mode from `GET /api/v1/camera/controls`.

### `GET /api/v1/health`

| Field | Meaning |
|---|---|
| `ok`, `ros_ok` | the gateway's ROS node is up. `false` means it is serving without ROS |
| `camera_ok` | the camera server answers `GET /controls` with 200 (cached for 3 s) |
| `auth_configured` | the Pi has at least one API key. `false` means every keyed route answers 401 |
| `uptime_s` | seconds since the gateway started |

### `GET /api/v1/status`

`telemetry` maps a topic name to `{"msg": {...}, "stamp": <gateway receive time, Unix s>}`, or to `null` if that topic has not published.
It always contains `stage/position`, `camera/state`, `awg/status`, `temperature/status`, `relay/state` and `calibration`.
It also contains every other topic under `/scopio` whose last segment is `status` or `state`, found by a graph scan every 5 s.

### `GET /api/v1/interfaces`

```json
{
  "namespace": "/scopio",
  "services": {"/scopio/stage/jog": {"type": "scopio_interfaces/srv/StageJog",
                                     "request": {"dx": "int32", "dy": "int32", "dz": "int32"},
                                     "response": {"success": "boolean", "message": "string",
                                                  "x": "int32", "y": "int32", "z": "int32"}}},
  "topics": {"/scopio/stage/position": {"type": "scopio_interfaces/msg/StagePosition",
                                        "fields": {"header": "std_msgs/Header", "connected": "boolean", "...": "..."},
                                        "subscribable_over_ws": true}},
  "actions": {"/scopio/camera/autofocus": {"type": "scopio_interfaces/action/Autofocus",
                                           "goal": {"...": "..."}, "result": {"...": "..."}, "feedback": {"...": "..."}}}
}
```

Per-node ROS plumbing (`rcl_interfaces/*`, `/rosout`, `/parameter_events`, action internals) is filtered out.

### `POST /api/v1/service/<path>`

- `timeout`: how long to wait for the node, seconds, `0 < timeout ≤ 120`, default 10.
- 404: no such service in the graph. 422: bad fields. 503: the gateway is not attached to ROS. 504: the node did not answer in time.
- The NaN rule applies: an omitted float field is sent as NaN. See [BUILDING_APPS.md §4](BUILDING_APPS.md#4-the-json--ros-mapping).

### Camera controls

These endpoints forward to the camera server on the Pi, which owns the sensor. They do not go through ROS, so they work while the graph restarts. The camera server's own error status is passed through.

**`GET /api/v1/camera/controls`** returns:

| Field | Meaning |
|---|---|
| `framerate` | requested frames per second |
| `exposure` | exposure time, µs (live, from sensor metadata) |
| `analogue_gain` | sensor gain (live) |
| `red_gain`, `blue_gain` | colour gains (live) |
| `green_gain`, `colour_gain` | kept for the interface; no effect on the image |
| `contrast`, `saturation`, `brightness`, `sharpness` | image controls |
| `mode` | `"detail"` or `"fast"` |
| `width`, `height` | the frame size of the running mode, pixels |
| `window` | sensor pixels across the frame (for scale conversion) |
| `modes` | `{"detail": spec, "fast": spec}`, where spec is `{sensor: [w, h], size: [w, h], fps, full_fov, window: [w, h]}` |
| `frames` | total frames the encoder has produced |
| `frame_age_s` | seconds since the newest frame, or `null` |

**`POST /api/v1/camera/controls`** takes any subset of `framerate`, `exposure`, `analogue_gain`, `red_gain`, `blue_gain`, `contrast`, `saturation`, `brightness`, `sharpness`, and returns the controls object.

- Only the keys you send change.
- `framerate` is clamped to 1 … the running mode's maximum fps.
- Setting `exposure` or `analogue_gain` turns auto-exposure off. Setting a colour gain turns auto white balance off.
- A `0` or `null` for `framerate`, `exposure`, `analogue_gain`, `red_gain` or `blue_gain` is ignored.
- A frame cannot be shorter than its exposure. If `exposure` is longer than the frame period, the frame rate is lowered to fit.
- A control this sensor does not have (e.g. colour gains on a monochrome sensor) is dropped silently.
- This path does not do the ROS node's exposure-budget math. `camera/set_framerate` does (see [camera_node](#camera_node)).

**`POST /api/v1/camera/mode`** switches the sensor:

| Mode | What it is |
|---|---|
| `detail` | the most pixels over the sensor's full field of view |
| `fast` | the highest frame rate the sensor offers, at a cropped field |

The modes come from what the camera module advertises. On a Camera Module 2 they are about 1640×1232 at 42 fps (window 3280) and 640×480 at 207 fps (window 1280).
A switch stops and restarts the sensor, so video drops for a moment; exposure and gains are re-applied. An unknown mode is a 400. If the switch fails, the old mode is restored and the reply is an error.

**`POST /api/v1/camera/white_balance`** runs one-shot auto white balance (about 1.2 s), locks the measured gains, and returns `{red_gain, blue_gain}`. A sensor with no AWB answers 409.

**`GET /api/v1/camera/focus`** returns `{"metric": N}`, where N is the byte size of the newest JPEG. More detail compresses worse, so a larger N usually means sharper. Compare it only between frames of the same scene and settings.

While the sensor is not open, every camera endpoint answers 503 with `{error, cameras, diagnosis}` from the camera server.

## WebSocket

`ws://<pi-ip>:8000/api/v1/ws?api_key=<key>` (an `X-API-Key` header also works).

### Client → server

| `op` | Fields | Notes |
|---|---|---|
| `subscribe` | `id`, `topic`, `rate_hz` (optional) | `id` must be unique on this connection. `rate_hz` omitted or 0: every message |
| `unsubscribe` | `id` | |
| `publish` | `id`, `topic`, `msg`, `type` (optional) | `type` (`pkg/msg/Type`) is required when the topic has no live publisher |
| `action_send_goal` | `id`, `action`, `goal` | `id` must not be in use on this connection |
| `action_cancel` | `id` (the goal's id) | |

### Server → client

| `op` | Fields | When |
|---|---|---|
| `ok` | `id` | subscribe, unsubscribe, publish and cancel succeeded |
| `message` | `id`, `topic`, `stamp`, `msg` | one per topic message |
| `action_ack` | `id`, `accepted` | the server accepted or rejected the goal |
| `action_feedback` | `id`, `feedback` | while the goal runs |
| `action_result` | `id`, `status` (`succeeded` \| `aborted` \| `canceled`), `result` | once, at the end |
| `error` | `id`, `code`, `detail` | any failure |

### Error codes

| Code | Meaning |
|---|---|
| `unauthorized` | bad or missing key. Sent with `id: null`, then the socket closes with code 4401 |
| `bad_request` | malformed frame, missing `id`/`topic`, duplicate id, bad `rate_hz`, unknown op, or any error inside a handler |
| `unknown_topic` | no such topic, or (for `publish`) no live publisher and no `type` given |
| `unknown_action` | no such action |
| `use_mjpeg` | a video topic (`sensor_msgs/Image`, `CompressedImage`); use `/api/v1/stream.mjpg` |
| `bad_fields` | the `msg` or `goal` does not match the type |
| `timeout` | the action server was not ready within ~2 s, the goal was not acknowledged within 10 s, a cancel was not acknowledged within 5 s, or the result could not be fetched |

The SDK adds one more, client-side: `disconnected`, for anything in flight when the socket dropped.

- The server's outbound queue holds 256 frames per connection and drops on overflow.
- Closing the socket destroys its subscriptions and publishers. It does **not** cancel running goals, and the goal ids die with the connection.

## Nodes

### stage_node

The Sangaboard XYZ stage. Units are motor **steps**, open-loop: the position is counted from where the stage was when this node started, and is lost when it restarts. There is no homing and no encoder. `z` is focus.

| Kind | Name | Type |
|---|---|---|
| topic | `stage/position` | `scopio_interfaces/msg/StagePosition`, 5 Hz |
| service | `stage/jog` | `scopio_interfaces/srv/StageJog` |
| service | `stage/move_abs` | `scopio_interfaces/srv/MoveAbs` |
| action | `stage/move_path` | `scopio_interfaces/action/MoveStagePath` |
| action | `scan_region` | `scopio_interfaces/action/ScanRegion` |

**StagePosition**

| Field | Type | Meaning |
|---|---|---|
| `header` | `std_msgs/Header` | |
| `connected` | bool | the board is open |
| `x`, `y`, `z` | int32 | position, steps |
| `x_um`, `y_um`, `z_um` | float32 | position ÷ `steps_per_um_*` from the calibration. With no stage calibration that divisor is 1, so these equal the steps |

**StageJog**: request `dx`, `dy`, `dz` (int32, steps, relative). Response `success` (bool), `message` (string), `x`, `y`, `z` (int32, the resulting position).
**MoveAbs**: request `x`, `y`, `z` (int32, absolute steps). Response as StageJog.

Both return once the stage has stopped. With no board, `success` is `false` and `message` is `"Sangaboard unavailable"`. Three failed moves in a row drop the board, and it is re-opened every 10 s.

### Actions

**MoveStagePath** (`stage/move_path`): visits absolute targets in order.

| Part | Field | Type | Meaning |
|---|---|---|---|
| goal | `points` | `StagePoint[]` (`x`, `y`, `z` int32) | absolute targets, steps |
| goal | `settle_s` | float32 | pause at each point, s |
| result | `success` | bool | |
| result | `points_reached` | int32 | |
| feedback | `current_index` | int32 | the point just reached |
| feedback | `x`, `y`, `z` | int32 | position, steps |

**ScanRegion** (`scan_region`): jumps across a grid, row by row in a snake pattern. Z is left where it is. The Pi only moves; what each frame shows is the client's job.

| Part | Field | Type | Meaning |
|---|---|---|---|
| goal | `x_min`, `x_max`, `y_min`, `y_max` | int32 | the region, steps, inclusive |
| goal | `step` | int32 | spacing between stops, steps (at least 1) |
| goal | `settle_s` | float32 | pause at each stop, s |
| result | `success` | bool | |
| result | `frames_visited` | int32 | |
| feedback | `frames_visited` | int32 | |
| feedback | `x`, `y` | int32 | position, steps |

**Autofocus** (`camera/autofocus`, served by camera_node): sweeps Z around the current position, scores each step, and parks at the sharpest.

| Part | Field | Type | Meaning |
|---|---|---|---|
| goal | `z_range` | int32 | half-range of the sweep, steps (at least 1; e.g. 2000) |
| goal | `steps` | int32 | sample points across the sweep (at least 3; e.g. 15) |
| goal | `settle_s` | float32 | pause after each Z move, s (e.g. 0.2) |
| result | `success` | bool | |
| result | `best_z` | int32 | absolute Z it parked at, steps |
| result | `best_score` | float32 | score at `best_z` |
| result | `message` | string | `"ok"`, `"canceled"`, or the reason it failed |
| feedback | `index` | int32 | sample just measured |
| feedback | `z` | int32 | its absolute Z |
| feedback | `score` | float32 | its score |

Every Z is approached from 256 steps below to take up backlash. The score is the variance of the Laplacian of a frame taken after the move (higher is sharper).
It needs `stage/jog`, and aborts with `"Camera unavailable"` if the camera is down.

### camera_node

The graph's camera surface. It does not own the sensor; it is a client of the camera server.

| Kind | Name | Type |
|---|---|---|
| topic | `camera/state` | `scopio_interfaces/msg/CameraState`, 2 Hz |
| topic | `image/compressed` | `sensor_msgs/CompressedImage` (refused over WS with `use_mjpeg`) |
| service | `camera/set_controls` | `scopio_interfaces/srv/SetCameraControls` |
| service | `camera/set_framerate` | `scopio_interfaces/srv/SetFramerate` |
| service | `camera/white_balance` | `scopio_interfaces/srv/WhiteBalance` |
| action | `camera/autofocus` | `scopio_interfaces/action/Autofocus` (see [Actions](#actions)) |

**CameraState**

| Field | Type | Meaning |
|---|---|---|
| `header` | `std_msgs/Header` | |
| `connected` | bool | the camera server answers, or frames are arriving |
| `target_fps` | float32 | requested fps |
| `measured_fps` | float32 | real fps, from the encoder's frame counter |
| `exposure_us` | int32 | µs |
| `analogue_gain`, `red_gain`, `green_gain`, `blue_gain`, `colour_gain` | float32 | `green_gain` has no effect; `colour_gain` multiplies red and blue |
| `contrast`, `saturation`, `brightness`, `sharpness` | float32 | |
| `width`, `height` | int32 | the running frame size |

The node re-reads the camera server every 2 s, so changes made through `/api/v1/camera/*` show up here.

**SetCameraControls**: request `red_gain`, `green_gain`, `blue_gain`, `colour_gain`, `analogue_gain`, `contrast`, `saturation`, `brightness`, `sharpness` (all float64; NaN or omitted = leave unchanged). Response `success`, `message`.
Gains must be > 0; `brightness` 0 is its neutral value. `analogue_gain` is treated as a brightness change (the exposure budget), clamped to 1 … 16.

**SetFramerate**: request `fps` (float64, required). Response `success`, `framerate` (the clamped fps applied, 1 … 120), `exposure_us`, `analogue_gain`.
It keeps brightness constant: exposure × gain stays fixed, the exposure is capped at 92 % of the frame period, and the gain makes up the rest (1 … 16).

**WhiteBalance**: empty request. Response `success`, `red_gain`, `blue_gain` (float64), `message`.

### galvo_node (AWG)

The Rigol DG1022Z steering the optical-tweezers galvo mirrors: CH1 = X, CH2 = Y.

| Kind | Name | Type |
|---|---|---|
| topic | `awg/status` | `scopio_interfaces/msg/AwgStatus`, 5 Hz (cached; no instrument traffic) |
| service | `awg/call` | `scopio_interfaces/srv/InstrumentCall` |
| service | `awg/write` | `scopio_interfaces/srv/AwgWrite` |
| service | `awg/query` | `scopio_interfaces/srv/AwgQuery` |

**AwgStatus**: `header`, `connected` (bool), `idn` (string, `*IDN?` reply), `last_command` (string), `last_error` (string, empty if none).
**AwgWrite**: request `command` (string, raw SCPI). Response `success`, `error`.
**AwgQuery**: request `command` (string, SCPI ending in `?`). Response `success`, `response` (string), `error`.

On connect the node runs `dcinit()`: both channels DC at their offsets, HighZ load, outputs on. Three instrument failures in a row drop the session; it is re-opened every 15 s.

### temperature_node

The Wavelength TC10 LAB sample-temperature controller.

| Kind | Name | Type |
|---|---|---|
| topic | `temperature/status` | `scopio_interfaces/msg/TemperatureStatus`, 1 Hz (polled: five instrument queries per poll) |
| service | `temperature/call` | `scopio_interfaces/srv/InstrumentCall` |

**TemperatureStatus**

| Field | Type | Meaning |
|---|---|---|
| `header` | `std_msgs/Header` | |
| `connected` | bool | |
| `idn` | string | `*IDN?` reply |
| `temperature` | float32 | at the control sensor, in `units`; `null` when disconnected |
| `setpoint` | float32 | in `units` |
| `current` | float32 | TEC current, A (+ heats, − cools) |
| `voltage` | float32 | TEC voltage, V |
| `output` | bool | TEC output enabled. Nothing heats or cools while this is false |
| `in_tolerance` | bool | inside the tolerance window (`set_tolerance`) |
| `units` | string | `"C"`, `"K"`, `"F"` or `"raw"`. The node forces `C` on connect |
| `condition` | uint16 | raw `TEC:COND?` bit field |
| `faults` | string[] | decoded faults: `current_limit`, `sensor_limit`, `temp_high_limit`, `temp_low_limit`, `sensor_shorted`, `sensor_open`, `tec_open_circuit`, `laser_shutdown_triggered`. Empty when healthy |
| `last_error` | string | |

Three failures in a row drop the session; it is re-opened every 5 s. A node restart leaves the TEC output as it was.

### relay_node (laser)

The laser relay: one GPIO pin on the Pi.

| Kind | Name | Type |
|---|---|---|
| service | `relay/set` | `std_srvs/srv/SetBool` |
| topic | `relay/state` | `std_msgs/msg/Bool`, latched, published on change |

**SetBool**: request `data` (bool, `true` = laser ON). Response `success` (bool), `message` (`"Relay ON"`, `"Relay OFF"`, or the reason it failed).
**Bool**: `data` (bool).

If the pin throws, the node forces it off and publishes `false` only if that worked; otherwise it publishes `true` (unknown is reported as ON). The node switches the relay off when it shuts down.

### calibration_node

The spatial calibration, persisted on the Pi.

| Kind | Name | Type |
|---|---|---|
| topic | `calibration` | `scopio_interfaces/msg/Calibration`, latched, published on change |
| service | `calibration/set` | `scopio_interfaces/srv/CalibrationSet` |

**Calibration**

| Field | Type | Meaning |
|---|---|---|
| `header` | `std_msgs/Header` | |
| `has_um_per_px` | bool | an image scale is stored |
| `um_per_px` | float64 | µm per pixel of a frame `um_per_px_width` pixels wide |
| `um_per_px_width` | int32 | frame width the scale was measured at; 0 = unknown |
| `um_per_px_window` | int32 | sensor window width behind that frame; 0 = unknown |
| `steps_per_um_x`, `_y`, `_z` | float64 | stage steps per µm, per axis (default 1.0) |

**CalibrationSet**: request `um_per_px`, `steps_per_um_x`, `steps_per_um_y`, `steps_per_um_z` (float64; NaN **or 0** = leave unchanged), `um_per_px_width`, `um_per_px_window` (int32; 0 = leave unchanged). Response `success`, `message`.
Negative or infinite values are refused. A request that sets nothing answers `success: false`, `"nothing to set"`. If the file cannot be written, the values still apply but `success` is `false`.

Send `um_per_px_width` **and** `um_per_px_window` with every `um_per_px`. A sensor mode can change the scale in two independent ways: binning changes how much slide one pixel covers, and cropping only changes how much you see. What the scale tracks is sensor pixels per image pixel (window ÷ width), so:

```
um_per_px_now = um_per_px × (window_now / width_now) / (um_per_px_window / um_per_px_width)
```

If any of the four is 0 or missing, the stored scale is used unconverted.
On a Camera Module 2 both modes are 2× binned (1640 of 3280, 640 of 1280), so their µm/px is the same while their widths differ by 2.56×.
`scopio_client.client.convert_um_per_px` is the reference implementation; `scope.calibration.um_per_px_now()` applies it to the running mode.

## Instruments

`awg/call` and `temperature/call` expose a whole driver class each, through `InstrumentCall` (see [BUILDING_APPS.md §4](BUILDING_APPS.md#instrumentcall-awgcall-and-temperaturecall)). Together they have about 240 methods. Don't learn them from a list; ask:

```python
print(scope.galvo.methods())        # [{name, signature, doc}, ...]
print(scope.temperature.methods())
```

Rules of the dispatcher:

- Private methods (leading `_`) and `close` cannot be called.
- `args` may be a bare JSON scalar instead of an array: `"25.0"` is the same as `"[25.0]"`.
- An unknown method, bad JSON, the wrong number of arguments, or a refused argument fails without counting against the link. Any other instrument error counts toward the three-in-a-row that drops the session.
- Return values are JSON-encoded; NaN and inf become `null`.

**Meta-methods** on every instrument node, handled by the node itself:

| Method | Returns |
|---|---|
| `list_methods()` | `[{name, signature, doc}]` of every callable, including these three. Works while disconnected |
| `connected()` | bool |
| `reconnect()` | re-opens the session; bool |

### Galvo: essential methods

Source: [`drivers/dg1022z.py`](https://github.com/markiyan-konyk/scopio/blob/main/ros2_ws/src/scopio_microscope/scopio_microscope/drivers/dg1022z.py).
Positions are **deflections** in volts from the per-axis offset; the connector voltage is deflection + offset.

| Method | What it does |
|---|---|
| `dcinit()` | HighZ load, both channels DC at their offsets, outputs on. Sets the position to 0. Four commands |
| `update(ch: int, val: float)` | jump one mirror (`ch` 1 = X, 2 = Y) to deflection `val`; returns `{x, y}` |
| `move(ch: int, endval: float, t: float = 1.0, steps: int = 60)` | ramp one mirror to `endval` over `t` s; steps are capped to the 50/s pacing |
| `offsets(x=None, y=None)` | read, or set, the per-axis offsets (the zero of the position scale); returns `{x, y}` |
| `position()` | `{x, y}`, the last **commanded** deflection. No instrument traffic, no readback |
| `sininit(freq=None, amp=None, phase=None)` | a sine on both channels about their current position; `amp` is Vpp and must be > 0 |
| `sinupdate(ch: int, freq=None, amp=None, phase=None)` | change one channel's sine |

`offsets()` lives in the node's memory: it starts at 0 and is reset when the galvo node restarts.
The rest of the class is the plain instrument (`sine`, `dc`, `frequency`, `amplitude`, `offset`, `upload`, …). Those take **raw connector volts** and bypass the deflection bookkeeping.

### Temperature: essential methods

Source: [`drivers/TC10LAB.py`](https://github.com/markiyan-konyk/scopio/blob/main/ros2_ws/src/scopio_microscope/scopio_microscope/drivers/TC10LAB.py). Temperatures are in the active units (Celsius).

| Method | What it does |
|---|---|
| `temperature()` | actual temperature at the control sensor |
| `get_setpoint()` | the setpoint |
| `set_setpoint(degrees)` | store a setpoint. It does nothing until the output is on |
| `output(on)` | enable or disable the TEC current |
| `output_enabled()` | bool |
| `status()` | the dict behind `temperature/status` (five queries) |
| `set_pid(p, i=None, d=None)` / `get_pid()` | PID terms: P 0.1 … 1000, I 0 … 200, D off or 1 … 100 |
| `set_tolerance(deg=0.05, seconds=1.0)` / `get_tolerance()` / `in_tolerance()` | the in-tolerance window |
| `set_current_limits(positive, negative)` / `get_current_limits()` | A, both positive |
| `set_temperature_limits(low, high)` / `get_temperature_limits()` | active units, −99 … 250 °C |
| `set_sensor_limits(low, high)` / `get_sensor_limits()` | in the sensor's physical units |
| `set_voltage_limit(volts)` / `get_voltage_limit()` | V |
| `faults()` | decoded fault list |

Set the limits before enabling the output.

## Next

- [BUILDING_APPS.md](BUILDING_APPS.md): how to use all of this.
- [HARDWARE_RULES.md](HARDWARE_RULES.md): what the instruments demand.
- [../scopio_client/README.md](../scopio_client/README.md): the SDK wrappers for these interfaces.
