# AGENTS.md

A one-page brief for an AI coding agent asked to write a SCOPIO app.

## Connect

```python
import os
from scopio_client import Scopio, ScopioError

scope = Scopio(os.environ["SCOPIO_URL"], os.environ["SCOPIO_API_KEY"])
```

- Take the URL (`http://<pi-ip>:8000`) and the key from env vars or a gitignored `.env`. Never hard-code the key.
- One `Scopio` per app. It is thread-safe. Close it (`scope.close()`) or use `with Scopio(...) as scope:`.
- `scope.health()` needs no key. Call it first to tell "can't reach the Pi" from "bad key".

## The three channels

- **HTTP service calls**: `scope.call_service("stage/jog", {"dx": 100})` is `POST /api/v1/service/stage/jog`. Request and response are JSON.
- **WebSocket**: topics (`scope.subscribe`), actions (`scope.send_goal` / `scope.start_goal`) and `scope.publish`.
- **MJPEG video**: `scope.stream_frames()` yields JPEG bytes; `scope.camera.snapshot()` returns one fresh frame.

## The JSON ↔ ROS rule

- A JSON body maps 1:1 to the ROS request fields; the response JSON is the response fields. Paths are relative to `/scopio`.
- **NaN rule:** in a *service request*, an omitted float field (or `null`) is sent as NaN, meaning "leave unchanged". In *action goals and published messages* an omitted float is 0.0. NaN/inf come back as `null`.

## Discover before you assume

- `scope.interfaces()`: every service, topic and action, with field schemas. Live.
- `scope.instruments()`: every instrument node (`{"awg": "awg/call", "temperature": "temperature/call"}`).
- `scope.instrument(name).methods()`: an instrument's whole driver API, with signatures. Works while it is unplugged.
- `scope.status()`: cached telemetry for every `*/status` and `*/state` topic. Free to call.

## Hardware rules (read [docs/HARDWARE_RULES.md](docs/HARDWARE_RULES.md))

- [ ] Never loop small instrument calls. The galvo AWG and the TC10 are paced to 50 commands/s; a queue past the 10 s service timeout fails.
- [ ] Move the galvo with `scope.galvo.move_xy(x, y)`, never two back-to-back `update()`s.
- [ ] Keep galvo connector voltage (deflection + offset) inside ±2 V; never oscillate across it.
- [ ] Stage units are open-loop steps; the origin resets when the stage node restarts. `dz` is focus.
- [ ] A temperature setpoint does nothing until `scope.temperature.output(True)`. Settling takes minutes; wait for `in_tolerance`.
- [ ] `scope.laser.is_on()` returning `None` means unknown: treat it as ON. Switch the laser off when done.
- [ ] The Pi enforces no range limits. Your app is the limit.

## Failures

- Every SDK failure raises `ScopioError` (`.status` = HTTP code, `.payload` = error body or envelope).
- The convenience methods (`stage.*`, `laser.*`, `calibration.set`, every instrument `.call()`) also raise when a service answers `success: false`.
- **Raw `call_service()` does not.** It returns the response as sent; check `success` yourself.
- **`send_goal()` does not raise when an action aborts.** Check `result["status"] == "succeeded"` and the result's own `success`.

## Skeleton

```python
import os
from scopio_client import Scopio, ScopioError

def main():
    with Scopio(os.environ["SCOPIO_URL"], os.environ["SCOPIO_API_KEY"]) as scope:
        print(scope.health())
        print(scope.stage.position())
        try:
            scope.stage.jog(dx=100)
            frame = scope.camera.snapshot(discard=1)
            with open("frame.jpg", "wb") as f:
                f.write(frame)
        except ScopioError as exc:
            print("failed:", exc, exc.status, exc.payload)

if __name__ == "__main__":
    main()
```

## Where the full references are

- [docs/BUILDING_APPS.md](docs/BUILDING_APPS.md): concepts, recipes, other languages, testing without a Pi.
- [docs/API_REFERENCE.md](docs/API_REFERENCE.md): every endpoint, op, service, topic, action and field.
- [scopio_client/README.md](scopio_client/README.md): every SDK method.
- `scopio_client/test_scopio_client.py`: a mock gateway to test against.
