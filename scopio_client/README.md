# scopio-client

The Python SDK for the SCOPIO gateway: one object that reaches everything the microscope can do, over HTTP and WebSocket with an API key.

No ROS, no Docker, no DDS. Concepts and recipes are in [docs/BUILDING_APPS.md](../docs/BUILDING_APPS.md); this page is the method reference.

## Install

From the repo root:

```bash
pip install -e ./scopio_client
```

It needs Python 3.9+, `requests` and `websocket-client`.

## Connect

```python
import os
from scopio_client import Scopio, ScopioError

scope = Scopio(os.environ["SCOPIO_URL"], os.environ["SCOPIO_API_KEY"], timeout=15.0)
...
scope.close()
```

Or as a context manager, which closes the WebSocket thread and the HTTP pool for you:

```python
with Scopio(os.environ["SCOPIO_URL"], os.environ["SCOPIO_API_KEY"]) as scope:
    print(scope.health())
```

`Scopio(base_url, api_key, timeout=15.0)`: `base_url` is `http://<pi-ip>:8000`; a missing `http://` is added. `timeout` is the default HTTP timeout in seconds.

## Methods

Every method raises `ScopioError` on failure. "Raises on `success: false`" marks the ones that also raise when the service answers with `success: false`.

### Generic

| Method | Returns |
|---|---|
| `call_service(path, body=None, timeout=None)` | the response fields, as sent. Does **not** raise on `success: false`. `timeout` is the gateway's wait (default 10 s, max 120) |
| `subscribe(topic, callback, rate_hz=None)` | a `Subscription` with `.unsubscribe()`. `callback(msg, envelope)` runs on the WebSocket thread. Survives reconnects |
| `publish(topic, msg, msg_type=None)` | `None`. `msg_type` (`pkg/msg/Type`) only if nothing publishes the topic yet |
| `send_goal(action, goal=None, on_feedback=None, timeout=600.0)` | `{"status", "result"}`, blocking. A timeout or Ctrl-C cancels the goal, then raises. An aborted goal does **not** raise |
| `start_goal(action, goal=None, on_feedback=None)` | a `Goal` handle, once accepted |
| `health()` | `GET /api/v1/health`. Needs no valid key |
| `status()` | `GET /api/v1/status`: cached telemetry |
| `interfaces()` | `GET /api/v1/interfaces`: every service, topic, action, with schemas |
| `telemetry(topic)` | the latest cached message of one topic, or `None` |
| `instruments()` | `{name: service}` for every `InstrumentCall` service |
| `instrument(name)` | an instrument handle. `"awg"` and `"galvo"` give `scope.galvo`, `"temperature"` gives `scope.temperature`, any other name gives a handle on `<name>/call` |
| `stream_frames(chunk_size=16384, stall_timeout=15.0)` | a generator of JPEG `bytes`. Raises if no data arrives for `stall_timeout` s. Close it (`.close()` or `break`) to release the stream |
| `close()` | closes the WebSocket and the HTTP pool |

### `Goal` (from `start_goal`)

| Member | Meaning |
|---|---|
| `.feedback` | the latest feedback message, or `None` |
| `.done()` | whether a result (or an error) has arrived |
| `.wait(timeout=None)` | `{"status", "result"}`; raises on timeout, rejection or disconnect |
| `.cancel()` | asks the Pi to cancel; returns at once |
| `.status`, `.result`, `.accepted`, `.error`, `.id`, `.action` | the raw state |

The class lives in `scopio_client.ws`.

### `scope.stage`

Units are steps, open-loop; the origin is where the stage was when its node started.

| Method | Returns |
|---|---|
| `jog(dx=0, dy=0, dz=0)` | `{success, message, x, y, z}` once stopped. Raises on `success: false` |
| `move_abs(x, y, z)` | as `jog`. Raises on `success: false` |
| `position()` | the cached `stage/position` message, or `None` |
| `move_path(points, settle_s=0.0, on_feedback=None, timeout=3600.0)` | `send_goal("stage/move_path", ...)`; `points` is `[{"x", "y", "z"}, ...]` |
| `scan_region(x_min, x_max, y_min, y_max, step, settle_s=0.0, on_feedback=None, timeout=3600.0)` | `send_goal("scan_region", ...)` |

### `scope.camera`

| Method | Returns |
|---|---|
| `get_controls()` | the camera controls object (settings, `mode`, `width`, `height`, `window`, `modes`, ...) |
| `set_controls(**controls)` | partial update of `framerate`, `exposure`, `analogue_gain`, `red_gain`, `blue_gain`, `contrast`, `saturation`, `brightness`, `sharpness` |
| `set_framerate(fps)` | `set_controls(framerate=fps)` |
| `set_mode(mode)` | `"detail"` or `"fast"`; the new controls. Video drops for a moment, and µm/px changes |
| `white_balance()` | `{red_gain, blue_gain}`; blocks about 1.5 s |
| `focus_metric()` | `{"metric": N}`, the newest JPEG's byte size |
| `state()` | the cached `camera/state` message, or `None` |
| `snapshot(discard=0)` | one fresh JPEG (`bytes`), skipping `discard` more frames |
| `autofocus(z_range=2000, steps=15, settle_s=0.2, on_feedback=None, timeout=600.0)` | `send_goal("camera/autofocus", ...)` |

### Instrument handles (`scope.galvo`, `scope.temperature`, `scope.instrument(name)`)

| Method | Returns |
|---|---|
| `call(method, *args, timeout=None, **kwargs)` | the driver method's decoded return value. Raises on `success: false` |
| `methods()` | `[{name, signature, doc}, ...]`; works while the hardware is unplugged |
| `connected()` | bool |
| `reconnect()` | bool |
| `status()` | the cached `<name>/status` message, or `None` |

`timeout` is the SDK's own keyword, so a driver argument named `timeout` cannot pass through `.call()`. Use `call_service` for that.

### `scope.galvo` (the DG1022Z AWG; CH1 = X, CH2 = Y)

| Method | Returns |
|---|---|
| `move_xy(x=None, y=None, axis_settle_s=None, range_settle_s=None)` | `{x, y, moved, range_switched, waited_s}`, once settled. See below |
| `write(command)` | `None`; raw SCPI. Raises on failure |
| `write_all(commands)` | `None`; stops at the first failure |
| `query(command)` | the instrument's reply string |

Plus every instrument-handle method. `position`, `offsets`, `update`, `sininit` and the rest go through `call()`.

### `scope.temperature` (the TC10 LAB)

| Method | Returns |
|---|---|
| `temperature()` | live reading |
| `setpoint(celsius=None)` | reads the setpoint, or sets it |
| `output(on=None)` | reads whether the TEC output is on, or switches it |

Plus every instrument-handle method. `status()` is the cheap read: cached telemetry, no instrument traffic.

### `scope.laser`

| Method | Returns |
|---|---|
| `is_on()` | `True`, `False`, or `None` when no state was ever reported. Treat `None` as ON |
| `set(on)` | `{success, message}`. Raises on `success: false` |
| `on()`, `off()` | `set(True)`, `set(False)` |

### `scope.calibration`

| Method | Returns |
|---|---|
| `get()` | the cached `calibration` message, or `None` |
| `um_per_px(width=None, window=None)` | the scale converted to that frame geometry, or the stored one unconverted; `None` if uncalibrated |
| `um_per_px_now()` | the scale for the sensor mode running now (one extra request); `None` if uncalibrated |
| `set(**values)` | partial update of `um_per_px`, `um_per_px_width`, `um_per_px_window`, `steps_per_um_x/y/z`. Unknown names raise. Raises on `success: false` |

`set()` sends every float you don't name as `null` (so NaN, "leave unchanged") and every int as 0 (also "leave unchanged").
Send `um_per_px_width` and `um_per_px_window` with every `um_per_px`, or the scale cannot be converted to the other sensor mode.

## Reliability semantics

- **Failures raise.** Unreachable Pi, HTTP ≥ 400, rejected WebSocket op, rejected goal, timeout: all `ScopioError` (`.status`, `.payload`).
- **Retries only where safe.** A failed connection is retried twice, only for a GET or a connect timeout. A POST that may have reached the Pi is never re-sent.
- **The WebSocket heals.** Ping after 10 s of silence, dead after 30 s, reconnect every second, confirmed subscriptions re-sent. In-flight requests fail with `payload["code"] == "disconnected"`.
- **Goals don't leak.** `send_goal` cancels its goal when it gives up. A goal started by a socket that dropped keeps running on the Pi and can no longer be canceled.
- **Thread-safe.** One client per app, shared by every thread. Callbacks run on the one WebSocket thread; keep them quick.

## `move_xy`

Moves the galvo mirrors the way the AWG needs:

1. Reads `position()` and `offsets()`.
2. For X, then Y: skips the axis if it is unchanged; otherwise sends one `update()`.
3. Waits after each move: `AXIS_SETTLE_S` (0.2 s), or `RANGE_SETTLE_S` (0.5 s) when the connector voltage (deflection + offset) crossed ±`RANGE_V` (2 V).

The three constants are class attributes on `_Galvo`, and starting guesses that still need tuning on the rig. Override per call with `axis_settle_s` and `range_settle_s`. Why: [docs/HARDWARE_RULES.md](../docs/HARDWARE_RULES.md#galvo-one-channel-at-a-time).

## `convert_um_per_px`

```python
from scopio_client.client import convert_um_per_px

convert_um_per_px(um_per_px, measured_width, measured_window, width, window)
```

Carries a scale from the frame geometry it was measured in (`measured_width` image pixels across `measured_window` sensor pixels) to another one:

```
um_per_px × (window / width) / (measured_window / measured_width)
```

If any geometry value is missing or 0, it returns `um_per_px` unchanged. Binning changes the scale; cropping does not. The derivation is in [docs/API_REFERENCE.md](../docs/API_REFERENCE.md#calibration_node).

## Tests

The tests start a mock gateway on localhost; no Pi needed. Install the test packages, from anywhere:

```bash
pip install pytest fastapi uvicorn websockets
```

Run them from `scopio_client/`:

```bash
cd scopio_client
```

```bash
python -m pytest -q
```

If an older copy of the SDK is installed, put this repo's first: set `PYTHONPATH` to the `scopio_client/` folder (the one holding `pyproject.toml`).

## Next

- [docs/BUILDING_APPS.md](../docs/BUILDING_APPS.md): concepts and recipes.
- [docs/API_REFERENCE.md](../docs/API_REFERENCE.md): every field behind these methods.
- [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#the-sdk-scopio_client): how the SDK is built.
