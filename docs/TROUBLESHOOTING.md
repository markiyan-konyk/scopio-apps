# Troubleshooting

Client-side symptoms, and what to check. For problems on the Pi itself, see the [scopio](https://github.com/markiyan-konyk/scopio) repo's `ros2_ws/README.md`.

## Can't reach the Pi

Ask the one endpoint that needs no key, from any directory:

```bash
curl http://<pi-ip>:8000/api/v1/health
```

- **No answer**: the network, the address, or the gateway is down. Check the IP, the port (8000), and that you are on the same network or VPN as the Pi.
- **An answer**: the network is fine. Read the fields:
  - `ros_ok: false`: the gateway runs without its ROS graph. Every service call answers 503.
  - `camera_ok: false`: the camera server is down, or its sensor is not open.
  - `auth_configured: false`: the Pi has no API keys at all, so every key is refused.

## 401

The key is wrong or missing. It goes in the `X-API-Key` header, or `?api_key=` for `<img>` and WebSocket.
Check `SCOPIO_API_KEY` in the app's `.env` for stray quotes or spaces, and list the keys on the Pi with `python3 ros2_ws/scripts/generate_api_key.py --list`.

## 404 on a service

No node in the graph serves that path. Check the spelling (paths are relative to `/scopio`, e.g. `stage/jog`) and list what exists:

```python
print(sorted(scope.interfaces()["services"]))
```

## 503 or 504

- **503 on `/camera/*` or the stream**: the camera server is unreachable, or its sensor is not open. The 503 body carries the camera server's `error` and `diagnosis`.
- **503 on a service**: the gateway is not attached to ROS (see `ros_ok`).
- **504**: the node did not answer within the timeout (10 s by default). A busy instrument queue is the usual cause; see [HARDWARE_RULES.md](HARDWARE_RULES.md#instrument-buffers-50-commands-per-second).

## `connected: false` on one instrument

That hardware is absent or unplugged. Everything else still works. Try `scope.instrument("awg").reconnect()` (or `"temperature"`).
An error mentioning `ConnectHung` or "stuck inside the USB stack" needs a person to replug the box.

## Video frozen in the UI

Open `http://localhost:8080/health` (no login needed) twice, a few seconds apart, and compare `frames_ingested`:

- **It climbs**: frames are reaching the UI server. The problem is in the browser: reload the page.
- **It is stuck**: the break is between the UI and the Pi. On the Pi, `GET http://127.0.0.1:8081/controls` shows the camera server's own `frames`.
  If that climbs, the gateway or the network is the problem. If it is stuck too, the encoder stopped on the Pi.

`stream_fps` in the same reply is the UI's measured ingest rate. `scope_error` says why the microscope is unreachable, if it is.

## Telemetry stale

The SDK pings after 10 s of silence and drops a dead link after 30 s, then reconnects and re-subscribes. Stale values should recover on their own within about 30 s.
If they don't, check `/api/v1/health`, and look at the app's log for `disconnected` errors.

## The MCP server does not load

- **The wrong interpreter.** `.mcp.json` runs a bare `python scopio_mcp/server.py`. That `python` must be the one with `scopio_client` and `scopio_mcp/requirements.txt` installed. Start Claude Code with the venv activated, or put the venv's interpreter in `command`. The server exits with "scopio_client is not installed for this interpreter" when it is wrong.
- **No `.env`.** Tools answer "SCOPIO_API_KEY is not set". Copy `scopio_mcp/.env.example` to `scopio_mcp/.env` and fill it in.
- Run `/mcp` in Claude Code to see the server's state. Ask for `status`: it says what is missing.

## `pip install -r` fails on `-e ../scopio_client`

pip resolves that relative path against your **current directory**, not against the requirements file. Run the UI's install from inside `ui/`:

```bash
cd ui
```

```bash
pip install -r requirements.txt
```

Or install the SDK first from the repo root (`pip install -e ./scopio_client`).

## The UI keeps sending you to the login page

The UI server restarted and minted a new session key, so every old login is void. Set `SCOPIO_UI_SESSION_SECRET` in `ui/.env` to keep logins across restarts.
If you can never log in, check `SCOPIO_UI_PASSWORD`: an empty value disables login entirely.

## A recording is missing or short

- "No video from the microscope yet": the UI has not ingested a frame; check `/health`.
- The log says frames were **dropped**: the writer fell behind, and the clip's timebase is not trustworthy.
- The clip is on the computer running `run_ui.py`, in the folder shown under **Save Clips To**, never on the Pi.

## Next

- [BUILDING_APPS.md](BUILDING_APPS.md#7-errors): every error code.
- [ARCHITECTURE.md](ARCHITECTURE.md): how the reconnect and the UI's workers behave.
