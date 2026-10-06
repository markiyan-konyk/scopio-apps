# Architecture

How the SDK, the UI and the MCP server are built, and how they fit together.

```mermaid
flowchart LR
    subgraph computer["Your computer"]
        Browser -- "HTTP polls + /video_feed" --> UI["ui/run_ui.py<br/>Flask"]
        Claude -- "MCP over stdio" --> MCP["scopio_mcp/server.py"]
        Script["your app"]
        UI --> SDK1["Scopio client"]
        MCP --> SDK2["Scopio client"]
        Script --> SDK3["Scopio client"]
    end
    subgraph pi["Raspberry Pi (scopio repo)"]
        GW["gateway :8000"] --> ROS["ROS 2 nodes /scopio"]
        GW --> CAM["camera server :8081<br/>(loopback)"]
    end
    SDK1 -- "HTTP + WebSocket + MJPEG" --> GW
    SDK2 --> GW
    SDK3 --> GW
```

Each app owns one `Scopio` client. None of them talks to another; they meet only at the gateway, so the galvo, the stage and the instrument budgets are shared.

## The SDK (`scopio_client/`)

| File | Job |
|---|---|
| `client.py` | `Scopio`, the namespaces (`stage`, `camera`, `galvo`, `temperature`, `laser`, `calibration`), `convert_um_per_px` |
| `ws.py` | `WsManager`, `Subscription`, `Goal`: the one WebSocket |
| `stream.py` | `iter_jpegs`: MJPEG bytes → JPEG frames |
| `errors.py` | `ScopioError` |

**HTTP.** One pooled `requests.Session` (up to 32 connections) carries every request, with the `X-API-Key` header set once. The default timeout is 15 s; a service call waits its own timeout plus 5 s.

**Retries only where repeating is safe.** A failed connection is retried twice (0.5 s, then 1 s) only for a GET, or when the connect itself timed out, so the request never left. A jog whose reply was lost is never re-sent: it may already have moved the stage.

**Errors.** Every HTTP status ≥ 400 becomes a `ScopioError` with `.status`. The convenience methods wrap responses in `_checked()`, which raises on `success: false`.

**One background WebSocket.** `WsManager` connects lazily on first use and runs one receive thread (`scopio-ws`) that dispatches frames by `id` to subscriptions, goals and waiting requests. Sends are serialized by a lock.

**Keepalive.** The receive timeout is 10 s (`PING_INTERVAL_S`); after that much silence the client pings. With no frame at all for 30 s (`DEAD_AFTER_S`) the link is declared dead. Without this, a Pi that vanished without closing the socket would freeze every subscription on its last value and nothing would ever raise.

**Reconnect.** After a drop the thread retries every second for as long as the client lives, and re-sends every subscription the gateway had **confirmed**. Anything in flight fails with the `disconnected` code. Running goals are not re-attached: the gateway forgets them with the old connection.

**Subscribe order.** A subscription is registered before its request is sent, because a latched topic's value arrives right behind the `ok`.

**Video.** `stream_frames()` opens a new MJPEG GET with a 15 s read timeout, so a stream that stalls raises instead of blocking forever. `iter_jpegs` finds frames by their JPEG start/end markers, not the multipart framing, and closes the response when you stop iterating, so a caller that wanted one frame does not leave the Pi holding a stream.
A stream that dies mid-flight raises `ScopioError`, never a raw `requests` exception: callers catch `ScopioError` to reconnect, and anything else would kill their ingest thread.

**Thread safety.** Share one client across threads (the UI does). Subscription and goal callbacks all run on the single WebSocket thread, so a slow callback delays every other subscription; exceptions in callbacks are swallowed.

## The UI (`ui/`)

A Flask server that runs on your computer, owns one SDK client, and serves a single page to the browser. The browser never talks to the Pi.

**Background workers**, started in `main()`:

| Thread | Does |
|---|---|
| `_subscribe_loop` | subscribes to six telemetry topics into the `State` object, one at a time, tolerating a node that does not exist; then checks `health()` every 3 s to keep `connected` and `last_error` honest |
| `_frame_ingest_loop` | pulls `stream_frames()` forever; each frame goes into `State.jpeg` and, while recording, onto the recorder's queue. Keeps a smoothed measured fps |
| `_record_loop` | one per recording: writes the queued frames to MP4 |

| Topic | Rate it is thinned to |
|---|---|
| `camera/state` | 4 Hz |
| `stage/position` | 10 Hz |
| `awg/status` | 2 Hz |
| `temperature/status` | 2 Hz |
| `relay/state` | every message |
| `calibration` | every message |

**The browser polls** these routes:

| Route | Every |
|---|---|
| `/telemetry` | 1 s |
| `/recording_status` | 2 s |
| `/relay/status` | 2 s |
| `/temperature/status` | 2 s |
| `/galvo/status` | 3 s |
| `/status` | 5 s |
| `/calibration_status` | 1 s, while autofocus or white balance runs |

The ingest loop reopens the stream 0.5 s after it ends cleanly (the camera server closes a stream after 10 s without a frame) and 2 s after an error, so a stream that keeps closing does not hammer the gateway.

`/video_feed` re-serves the ingested MJPEG, sending each frame once (by sequence number), so a stalled stream looks stalled rather than frozen.

**The frontend** is `frontend/index.html`, `app.js`, `style.css` and `logo.svg`. Flask renders the template with Jinja first, then replaces `__STYLE__`, `__SCRIPT__` and `__LOGO__` with the files. That order matters: run through Jinja, a `{#` in the JavaScript or CSS would blank the page.

**The recorder** runs in the Flask process, so clips land on the computer running `run_ui.py`, never on the Pi or in the browser.
Every ingested frame is queued (up to 1024), and the writer writes exactly one frame per ingested frame. Sampling the newest frame instead would duplicate or skip frames, and the clip's frame count is its timebase.
The MP4's fps is the measured ingest rate, clamped to 1 … 120. If the queue overflows, the dropped frames are counted and logged.

**Login.** A password form sets a signed session cookie. The cookie key is `SCOPIO_UI_SESSION_SECRET`, or random per start, so a restart logs everyone out.
Only the page itself redirects to `/login`. Every other route answers **401 JSON**, because `app.js` fetches them: a redirect would hand it a login page with a 200. `app.js` sends the page to `/login` on any 401.

## The MCP server (`scopio_mcp/`)

One file, `server.py`, on the `mcp` Python SDK (`MCPServer` in 2.x, `FastMCP` in 1.x; it imports whichever is installed). Claude Code starts it over stdio.

**Two layers of tools.**

- **Generic** tools reach everything, including hardware added later: `describe_instrument`, `status`, `call_service`, `send_goal`, `goal`, `read_topic`, `publish`, `instrument_call`.
- **Task** tools do common jobs in one call and carry the hardware's rules, so the agent cannot get them wrong: `stage_move`, `galvo_move`, `autofocus`, `grab_frame`, `record_clip`, `temperature`, `laser`, and others.

**`INSTRUCTIONS` is functional.** It is sent to the agent as the server's standing brief: the physics, units and conventions that no tool schema can express. The `WHAT` strings and every tool docstring are also sent, as tool descriptions. Edit them when the hardware changes; the tests check that key rules are still in the brief.

**Long tools are async.** `send_goal`, `goal`, `autofocus` and `wait` don't block the MCP event loop. When the client cancels a call (the user interrupts) or its timeout runs out, the goal is canceled on the Pi. `send_goal(wait=False)` keeps the handle in memory for `goal(goal_id)`.

**Discovery.** Instruments are every `InstrumentCall` service in `/interfaces`, so a new instrument node appears under its own name with no edit. The alias `galvo` → `awg` gives the AWG a friendlier name, and `WHAT` adds a one-line brief for the two that exist today.

**Lazy connection.** The `Scopio` client is created on the first tool call, from `scopio_mcp/.env` (real environment variables win). Registering the server never needs the Pi, so a switched-off rig still lists its tools, and an unreachable one answers with a tool error.

**Images.** Frames are decoded with Pillow, optionally cropped to `roi`, downscaled to `max_width`, and returned as JPEG image content the agent can see.

**Files** (`record_clip`, `grab_frame(save_as=...)`) land under `recordings/` in the MCP client's working directory, with names reduced to a single path component.

## Next

- [BUILDING_APPS.md](BUILDING_APPS.md): write an app of your own.
- [../scopio_client/README.md](../scopio_client/README.md), [../ui/README.md](../ui/README.md), [../scopio_mcp/README.md](../scopio_mcp/README.md): each app in detail.
