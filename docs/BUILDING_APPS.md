# Building SCOPIO apps

How to write any program that drives SCOPIO, in Python or any other language.

You do not need to know ROS. You send JSON; the gateway on the Pi turns it into ROS commands.

## 1. The mental model

The microscope is a set of ROS 2 interfaces, all under the namespace `/scopio`. There are three kinds:

| Kind | Shape | Used for | Example |
|---|---|---|---|
| **Service** | one request → one response | commands with an immediate answer | `stage/jog` |
| **Topic** | a stream of messages | telemetry | `stage/position` |
| **Action** | a goal → feedback while it runs → a result; cancellable | long jobs | `camera/autofocus` |

The **gateway** on the Pi turns each one into JSON over HTTP or WebSocket.
The **scopio_client** SDK wraps the gateway, so most Python apps never see raw JSON.
But the JSON *is* the contract. That is why an app in any language works.

```mermaid
flowchart LR
    APP[your app] -- "JSON over HTTP / WS" --> GW[gateway :8000]
    GW -- "ROS 2 services, topics, actions" --> NODES[stage, camera, galvo,<br/>temperature, relay, calibration]
    CAM[camera server] -- MJPEG --> GW
```

## 2. Connecting

- **Base URL**: `http://<pi-ip>:8000`. The SDK adds `http://` if you leave it out.
- **API key**: minted on the Pi with `python3 ros2_ws/scripts/generate_api_key.py <name>`.
  Send it as the `X-API-Key` header. Browser `<img>` tags and WebSockets cannot set headers, so they use `?api_key=<key>` instead.
- **First check**: `GET /api/v1/health` needs no key. If it answers, the network is fine; a later 401 means the key is wrong.

```python
import os
from scopio_client import Scopio, ScopioError

scope = Scopio(os.environ["SCOPIO_URL"], os.environ["SCOPIO_API_KEY"])
print(scope.health())
```

`health()` returns `{"ok", "ros_ok", "camera_ok", "auth_configured", "uptime_s"}`.
`auth_configured: false` means the Pi has no keys file, so every keyed route answers 401.

Every recipe below starts from this prelude.

## 3. The three channels

### 3.1 HTTP service calls

`POST /api/v1/service/<path>`

- `<path>` is relative to `/scopio`: `stage/jog` means `/scopio/stage/jog`. A path starting with `/` is used as is.
- The JSON body maps 1:1 to the service's **request** fields.
- The response JSON is the service's **response** fields.
- `?timeout=<s>` sets how long the gateway waits for the node (default 10, maximum 120).

A worked example: `stage/jog`. The definition in `scopio_interfaces/srv/StageJog.srv`:

```
int32 dx
int32 dy
int32 dz
---
bool success
string message
int32 x
int32 y
int32 z
```

The SDK call:

```python
print(scope.stage.jog(dx=100))
```

The same call with curl (bash), from any directory:

```bash
curl -X POST "http://<pi-ip>:8000/api/v1/service/stage/jog" -H "X-API-Key: $SCOPIO_API_KEY" -H "Content-Type: application/json" -d '{"dx": 100}'
```

Both answer `{"success": true, "message": "ok", "x": 100, "y": 0, "z": 0}`.
`dy` and `dz` were left out, so they are 0.

`scope.call_service(path, body)` reaches any service the same way:

```python
print(scope.call_service("stage/jog", {"dx": 100}))
```

### 3.2 WebSocket

`ws://<pi-ip>:8000/api/v1/ws?api_key=<key>`

Every frame, in both directions, is a JSON object with an `op`. The client picks an `id` per request; every server frame about that request carries the same `id`.

| You send | The server replies |
|---|---|
| `{"op": "subscribe", "id": "s1", "topic": "stage/position", "rate_hz": 2}` | `{"op": "ok", "id": "s1"}`, then `{"op": "message", "id": "s1", "topic": ..., "stamp": ..., "msg": {...}}` for each message |
| `{"op": "unsubscribe", "id": "s1"}` | `{"op": "ok", "id": "s1"}` |
| `{"op": "publish", "id": "p1", "topic": "...", "msg": {...}, "type": "pkg/msg/Type"}` | `{"op": "ok", "id": "p1"}` |
| `{"op": "action_send_goal", "id": "g1", "action": "camera/autofocus", "goal": {...}}` | `{"op": "action_ack", "id": "g1", "accepted": true}`, then `action_feedback` frames, then `{"op": "action_result", "id": "g1", "status": "succeeded", "result": {...}}` |
| `{"op": "action_cancel", "id": "g1"}` | `{"op": "ok", "id": "g1"}` |

Any failure is `{"op": "error", "id": ..., "code": "...", "detail": "..."}`.

- **`rate_hz`** thins a topic on the Pi: a message is dropped if it arrives sooner than `1/rate_hz` after the last one sent. Leave it out to get every message.
- **Latched topics** (`calibration`, `relay/state`) deliver their last value right after the `ok`.
- **`type`** on `publish` is needed only when nothing publishes that topic yet.
- Video topics are refused with `use_mjpeg`. Use the MJPEG stream.

In the SDK:

```python
sub = scope.subscribe("stage/position", lambda msg, env: print(msg["x"], msg["y"], msg["z"]), rate_hz=2)
```

The callback runs on the SDK's WebSocket thread. Keep it quick.

### 3.3 MJPEG video

`GET /api/v1/stream.mjpg` is `multipart/x-mixed-replace` JPEG frames. Add `?api_key=<key>` to use it as a browser `<img src>`.

A frame arrives only **after** the stream opens. There is no buffered "last frame", so the first one is the next frame the camera encodes.

```python
jpeg = scope.camera.snapshot()      # one fresh frame, bytes
for jpeg in scope.stream_frames():  # every frame, until you stop
    break
```

`snapshot(discard=N)` skips N more frames, for example to let a frame exposed during a stage move go by.

## 4. The JSON ↔ ROS mapping

| ROS type | JSON | Notes |
|---|---|---|
| `bool` | `true` / `false` | |
| `int8` … `int64`, `uint8` … `uint64` | integer | |
| `float32`, `float64` | number | see the NaN rule |
| `string` | string | |
| `T[]`, `sequence<T>` | array | |
| nested message | object | e.g. `{"points": [{"x": 0, "y": 0, "z": 0}]}` |
| `std_msgs/Header` | `{"stamp": {"sec", "nanosec"}, "frame_id"}` | on every status message |

An omitted int is 0, an omitted string is `""`, an omitted bool is `false`. An unknown field is a 422 (HTTP) or `bad_fields` (WebSocket).

### The NaN rule

Some services use NaN to mean "leave this field unchanged" (`camera/set_controls`, `calibration/set`). JSON has no NaN, so the gateway (`conversion.py`) applies these rules on the way in:

| Where | Float field omitted | Float field `null` or `"nan"` |
|---|---|---|
| **Service request** | NaN ("leave unchanged") | NaN |
| **Action goal** | 0.0 | NaN |
| **Published message** | 0.0 | NaN |

On the way out, NaN and inf become `null`. A disconnected temperature controller, for example, reports `"temperature": null`.

So `{"contrast": 1.2}` sent to `camera/set_controls` changes only the contrast. The same rule does **not** protect action goals: an omitted `settle_s` there really means "no pause".

### InstrumentCall: `awg/call` and `temperature/call`

These two services expose a whole driver class through one service (`scopio_interfaces/srv/InstrumentCall`):

| Request field | Meaning |
|---|---|
| `method` | the driver method's name |
| `args` | a **JSON-encoded string** of a positional-argument array, e.g. `"[30.0]"`; `""` for none |
| `kwargs` | a **JSON-encoded string** of a keyword-argument object, e.g. `"{\"freq\": 50}"`; `""` for none |

| Response field | Meaning |
|---|---|
| `success` | whether the call worked |
| `result` | the **JSON-encoded** return value (`"null"` for none) |
| `error` | why it failed; `""` on success |

Raw:

```bash
curl -X POST "http://<pi-ip>:8000/api/v1/service/temperature/call" -H "X-API-Key: $SCOPIO_API_KEY" -H "Content-Type: application/json" -d '{"method": "get_setpoint", "args": "", "kwargs": ""}'
```

The SDK hides the encoding:

```python
print(scope.temperature.call("get_setpoint"))
```

## 5. Discovery

Ask the microscope what it has instead of trusting a list.

- **`GET /api/v1/interfaces`** (`scope.interfaces()`) lists every service, topic and action in the live graph, with field schemas.
  New nodes appear automatically. Names are full (`/scopio/stage/jog`); field types are ROS IDL names (`boolean`, `int32`, `double` = float64, `float` = float32, `string`, `sequence<...>`).
- **`scope.instruments()`** finds every service of type `InstrumentCall` and returns `{name: service}`, e.g. `{"awg": "awg/call", "temperature": "temperature/call"}`.
- **`scope.instrument(name).methods()`** calls the `list_methods` meta-method: `[{name, signature, doc}, ...]` for the whole driver.
  The node introspects the class, so it answers while the hardware is unplugged.
- **The `<name>/status` convention**: the gateway caches every topic under `/scopio` whose last segment is `status` or `state`, plus `calibration`. `GET /api/v1/status` (`scope.status()`) returns them all. A new node that publishes `<name>/status` shows up there with no change anywhere.

```python
print(sorted(scope.interfaces()["services"]))
print(scope.instruments())
print([m["name"] for m in scope.instrument("temperature").methods()][:20])
```

## 6. Actions in depth

An action runs in three steps: the server **accepts** the goal, sends **feedback** while it runs, then sends a **result** with a status of `succeeded`, `aborted` or `canceled`.

| Action | Goal |
|---|---|
| `camera/autofocus` | `z_range`, `steps`, `settle_s` |
| `stage/move_path` | `points` (list of `{x, y, z}`), `settle_s` |
| `scan_region` | `x_min`, `x_max`, `y_min`, `y_max`, `step`, `settle_s` |

Full fields are in [API_REFERENCE.md](API_REFERENCE.md#actions).

- **A goal outlives the WebSocket that sent it.** Closing the socket does not cancel it.
  The gateway also forgets the goal when that socket closes, so after a disconnect nothing can cancel it through the gateway: it runs to its end on the Pi. Cancel explicitly while you are still connected.
- **`scope.send_goal(action, goal, on_feedback=None, timeout=600)`** blocks and returns `{"status", "result"}`. A timeout or Ctrl-C **cancels the goal** first, then raises.
- **`scope.start_goal(action, goal, on_feedback=None)`** returns as soon as the goal is accepted, with a `Goal` handle:
  `.feedback` (the latest feedback), `.done()`, `.wait(timeout)` (returns `{"status", "result"}` or raises), `.cancel()`, plus `.status`, `.result`, `.accepted`, `.error`.
- **An aborted action does not raise.** `send_goal` and `Goal.wait` return `{"status": "aborted", ...}`. Check `status` and the result's own `success`.

## 7. Errors

### HTTP status codes

| Code | Meaning |
|---|---|
| 401 | missing or invalid API key |
| 404 | no such service in the graph (node not running, or a typo) |
| 422 | bad request fields (unknown field, wrong type) |
| 503 | the gateway is not attached to ROS, or the camera server is unreachable or its sensor is not open |
| 504 | the service did not answer within the timeout (10 s by default) |
| 400 | the camera refused a sensor mode (`camera/mode`) |
| 409 | the camera refused white balance (e.g. a monochrome sensor) |
| 502 / 500 | the camera server answered non-JSON, or failed inside |

### WebSocket error codes

`unauthorized` (the server then closes with code 4401), `bad_request`, `unknown_topic`, `unknown_action`, `use_mjpeg`, `bad_fields`, `timeout`.
One bad request costs one error frame. It does not drop the connection or your other subscriptions.

### In the SDK

Every failure raises `ScopioError`. `.status` is the HTTP code (when there is one); `.payload` is the decoded error body or envelope.
A dropped WebSocket fails whatever was waiting on it with `.payload["code"] == "disconnected"`.

The convenience methods also raise when a service answers `success: false`: `stage.jog`, `stage.move_abs`, `laser.set/on/off`, `calibration.set`, and every instrument `.call()` (including `galvo.write` / `galvo.query`).
**Raw `call_service()` returns the response as it came**, `success: false` included. Check it yourself.

```python
try:
    scope.stage.move_abs(0, 0, 0)
except ScopioError as exc:
    print(exc, exc.status, exc.payload)
```

## 8. Hardware rules

This is the most common way apps go wrong. Full detail in [HARDWARE_RULES.md](HARDWARE_RULES.md).

- The galvo AWG and the TC10 are paced to 50 commands/s each. Faster calls queue, and a queue past 10 s fails. Don't loop small calls.
- Move the galvo with `scope.galvo.move_xy()`: one axis at a time, with a wait, longer across ±2 V.
- The stage is open-loop steps. The origin is wherever the stage was when its node started. `dz` is focus. On this rig +x moves the picture left and +y moves it up.
- A temperature setpoint does nothing until the output is enabled. Settling takes minutes.
- An unknown laser state (`None`) means ON. Switch it off when done.
- Nothing on the Pi enforces range limits. Your app is the limit.

## 9. Recipes

Each recipe runs after the prelude in section 2.

### Move the stage and grab a frame

```python
print(scope.stage.jog(dx=200, dy=-100))
jpeg = scope.camera.snapshot(discard=1)
with open("frame.jpg", "wb") as f:
    f.write(jpeg)
```

### Autofocus

```python
def show(fb):
    print(f"sample {fb['index']}: z={fb['z']} score={fb['score']:.1f}")

out = scope.camera.autofocus(z_range=2000, steps=15, settle_s=0.2, on_feedback=show)
if out["status"] != "succeeded" or not out["result"]["success"]:
    raise SystemExit(f"autofocus failed: {out['status']} {out['result']}")
print("best z:", out["result"]["best_z"])
```

### Scan a region in the background, grab frames, then cancel

```python
pos = scope.stage.position()
if pos is None:
    raise SystemExit("the stage has not reported a position")
goal = scope.start_goal("scan_region", {
    "x_min": pos["x"], "x_max": pos["x"] + 2000,
    "y_min": pos["y"], "y_max": pos["y"] + 2000,
    "step": 500, "settle_s": 0.5})
frames = []
try:
    while not goal.done() and len(frames) < 5:
        frames.append(scope.camera.snapshot())
        print("feedback:", goal.feedback)
finally:
    if not goal.done():
        goal.cancel()
print(goal.wait(timeout=60))
```

### Point the galvo

```python
moved = scope.galvo.move_xy(x=0.5, y=-0.3)
print(moved)
```

`moved` is `{"x", "y", "moved": [...], "range_switched": [...], "waited_s"}`. It returns only after the settle waits.

### Drive the temperature to a setpoint and wait for `in_tolerance`

```python
import time

scope.temperature.setpoint(30.0)
scope.temperature.output(True)
deadline = time.monotonic() + 1800
while True:
    st = scope.temperature.status() or {}
    if st.get("faults"):
        raise SystemExit(f"controller faults: {st['faults']}")
    if st.get("in_tolerance"):
        break
    if time.monotonic() > deadline:
        raise SystemExit("did not settle within 30 minutes")
    print("temperature:", st.get("temperature"))
    time.sleep(5)
print("at setpoint")
```

### Laser on and off, treating unknown as ON

```python
if scope.laser.is_on() is not False:
    print("laser is ON or unknown")
scope.laser.on()
try:
    scope.camera.snapshot()
finally:
    scope.laser.off()
```

### Record N seconds and use the measured fps

```python
import pathlib
import time

out = pathlib.Path("recordings/clip1")
out.mkdir(parents=True, exist_ok=True)
frames = scope.stream_frames()
n, t0 = 0, time.monotonic()
try:
    for jpeg in frames:
        (out / f"{n:05d}.jpg").write_bytes(jpeg)
        n += 1
        if time.monotonic() - t0 >= 10:
            break
finally:
    frames.close()
fps = n / (time.monotonic() - t0)
print(f"{n} frames, measured {fps:.2f} fps")
```

Use the measured fps for timing, never the requested frame rate. The files land on the computer running this script.

### Convert pixels to micrometres

```python
um_per_px = scope.calibration.um_per_px_now()
if um_per_px is None:
    raise SystemExit("no image scale stored; set one first")
print(f"120 px = {120 * um_per_px:.2f} um")
```

`um_per_px_now()` converts the stored scale for the sensor mode running now. See [API_REFERENCE.md](API_REFERENCE.md#calibration_node).

### Subscribe to telemetry

```python
import time

def on_temp(msg, env):
    print(msg["temperature"], msg["setpoint"], msg["in_tolerance"])

sub = scope.subscribe("temperature/status", on_temp, rate_hz=1)
time.sleep(10)
sub.unsubscribe()
```

### Call any driver method

```python
print([m["name"] for m in scope.galvo.methods()][:20])
print(scope.galvo.call("frequency", 1))
print(scope.temperature.call("get_pid"))
print(scope.instrument("temperature").call("get_tolerance"))
```

## 10. Other languages

The JSON contract is the same from any language.

Health, from any directory (bash):

```bash
curl "http://<pi-ip>:8000/api/v1/health"
```

Telemetry snapshot:

```bash
curl -H "X-API-Key: $SCOPIO_API_KEY" "http://<pi-ip>:8000/api/v1/status"
```

Two seconds of raw MJPEG (curl exits with code 28 when `--max-time` cuts the stream; that is expected):

```bash
curl -H "X-API-Key: $SCOPIO_API_KEY" "http://<pi-ip>:8000/api/v1/stream.mjpg" --max-time 2 -o stream.mjpg
```

A minimal JavaScript client. Save it as `scope.mjs` and run it with Node 22 or newer, which has `fetch` and `WebSocket` built in:

```js
const BASE = process.env.SCOPIO_URL;            // e.g. http://192.168.1.20:8000
const KEY = process.env.SCOPIO_API_KEY;

const r = await fetch(`${BASE}/api/v1/service/stage/jog`, {
  method: "POST",
  headers: { "X-API-Key": KEY, "Content-Type": "application/json" },
  body: JSON.stringify({ dx: 100 }),
});
console.log(r.status, await r.json());

const ws = new WebSocket(`${BASE.replace(/^http/, "ws")}/api/v1/ws?api_key=${encodeURIComponent(KEY)}`);
ws.onopen = () => ws.send(JSON.stringify({ op: "subscribe", id: "s1", topic: "stage/position", rate_hz: 2 }));
ws.onmessage = (e) => console.log(JSON.parse(e.data));
setTimeout(() => ws.close(), 5000);
```

```bash
node scope.mjs
```

A web page served from another origin cannot `fetch` the gateway: it sends no CORS headers, and the `X-API-Key` header triggers a preflight. An `<img src=".../stream.mjpg?api_key=...">` and a WebSocket do work cross-origin. The UI avoids the issue by calling the gateway from its own Flask server.

## 11. Testing an app without a Pi

**The mock gateway.** `scopio_client/test_scopio_client.py` contains a FastAPI app that speaks the real API for a subset of services, the WebSocket and the MJPEG stream.
It needs `fastapi`, `uvicorn` and `websockets`:

```bash
pip install fastapi uvicorn websockets
```

Start it from your own test, run from the repo root:

```python
import sys
sys.path.insert(0, "scopio_client")
import test_scopio_client as mock
from scopio_client import Scopio

port = mock._free_port()
mock._serve(port)
scope = Scopio(f"http://127.0.0.1:{port}", mock.KEY)
print(scope.stage.jog(dx=10))
mock.state["awg_offline"] = True       # make the galvo fail
```

`mock.state` holds the knobs: `awg_offline`, `reject_ws`, `drop_ws_after_message`, `jpeg` (the frame it serves), `galvo` (position and offsets), and logs such as `awg_calls`, `temperature_calls`, `published`, `canceled`.
The mock is not the Pi: its `camera/focus` answers `{"focus": ...}` where the real camera answers `{"metric": ...}`, and it knows only the services the SDK tests use.

**The no-hardware dev stack.** The scopio repo runs the real graph and gateway on a laptop with Docker; every node reports `connected: false` and there is no camera. From the scopio repo:

```bash
cd ros2_ws
```

```bash
python3 scripts/generate_api_key.py dev
```

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

Then point your app at `SCOPIO_URL=http://localhost:8000` with the `dev` key.

## 12. Performance etiquette

- `scope.status()` is one GET of cached telemetry. It sends nothing to an instrument. Prefer it to live instrument reads.
- To follow something over time, `subscribe(..., rate_hz=...)` instead of polling.
- One `Scopio` client per app. It is thread-safe and pools its HTTP connections.
- For many frames, keep one `stream_frames()` open rather than calling `snapshot()` in a loop; each snapshot opens a new stream.
- Pace instrument calls. The Pi already caps each instrument at 50 commands/s, and every caller shares that budget.

## Next

- [API_REFERENCE.md](API_REFERENCE.md): every field of every interface.
- [HARDWARE_RULES.md](HARDWARE_RULES.md): the physics callers must respect.
- [../scopio_client/README.md](../scopio_client/README.md): every SDK method.
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md): when something does not answer.
