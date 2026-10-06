# scopio_mcp

An MCP server that lets Claude (Claude Code, or any MCP client) operate the microscope through 22 tools.

It is a thin client of the gateway, built on `scopio_client`. Nothing else in this repo needs it.

```
Claude Code  --stdio / MCP-->  scopio_mcp/server.py  --HTTP / WS-->  gateway on the Pi
```

## Setup

Install the SDK and the server's packages into one interpreter, from the repo root:

```bash
pip install -e ./scopio_client -r scopio_mcp/requirements.txt
```

Create the config, from the repo root (Windows):

```bash
copy scopio_mcp\.env.example scopio_mcp\.env
```

Or on macOS / Linux:

```bash
cp scopio_mcp/.env.example scopio_mcp/.env
```

Set `SCOPIO_URL` (`http://<pi-ip>:8000`) and `SCOPIO_API_KEY` in it. The key is minted on the Pi with `python3 ros2_ws/scripts/generate_api_key.py <name>`.
`.env` sits next to `server.py`; a real environment variable wins over it.

**In this repo**, `.mcp.json` already registers the server:

```json
{"mcpServers": {"scopio": {"command": "python", "args": ["scopio_mcp/server.py"]}}}
```

It runs from the repo root, with a bare `python`. That `python` must be the interpreter you installed into: start Claude Code with the venv activated, or replace `"python"` with the absolute path of the venv's interpreter.

**In another folder**, register the server there with absolute paths. Run this from that folder:

```bash
claude mcp add -s project scopio -- <absolute path to the venv's python> <absolute path to scopio-apps>/scopio_mcp/server.py
```

`-s project` writes a `.mcp.json` in that folder. Recordings then land in *that* folder's `recordings/`.

**Check it**: start `claude`, approve the server, and run `/mcp`. Then ask for `status`: it answers with live telemetry, or says what is missing.

## Tools

Generic tools reach everything, including hardware added later. Task tools do common jobs in one call and follow the hardware rules for you.

| Tool | Arguments | Returns |
|---|---|---|
| `describe_instrument` | `subject=None` | No subject: the index of every service, topic, action and instrument (with `connected`). `'stage/jog'`: that schema. `'galvo'`: every driver method. `'galvo.sin'`: methods matching `sin` |
| `status` | `topic=None` | Health plus every cached telemetry topic, or one `{topic, entry}` |
| `call_service` | `path, body=None, timeout=10.0` | The service's response fields |
| `send_goal` | `action, goal=None, wait=True, timeout=600.0` | `{status, result}`; with `wait=False`, `{goal_id, ...}` at once |
| `goal` | `goal_id, cancel=False, wait_s=0.0` | `{goal_id, action, done, feedback}`, plus `status`/`result` or `error` once finished (reported once) |
| `read_topic` | `topic, count=1, timeout_s=5.0` | The next `count` (≤ 50) messages: `{topic, messages, complete}` |
| `publish` | `topic, msg, msg_type=None` | `{published}` |
| `instrument_call` | `instrument, method, args=None, kwargs=None` | The driver method's return value |
| `stage_move` | `dx=0, dy=0, dz=0, absolute=False, grab=False, max_width=800` | The position once stopped. With `grab=True`: the position, the frame geometry and an image |
| `autofocus` | `z_range=2000, steps=15, settle_s=0.2` | `{status, result}` with `best_z` and `best_score` |
| `galvo_move` | `x=None, y=None, axis_settle_s=None, range_settle_s=None` | `{x, y, moved, range_switched, waited_s}`, once settled |
| `galvo_scpi` | `command` | A query (ending in `?`) returns the reply; a write returns `"ok"` |
| `grab_frame` | `max_width=800, roi=None, discard=0, save_as=None` | The geometry (`frame`, `shown`, `roi`, `saved`) and an image. `roi=[x, y, w, h]` crops first |
| `record_clip` | `seconds=10.0, name=None` | `{dir, abs_dir, frames, seconds, fps}`, fps **measured**. At most 600 s |
| `camera_controls` | `settings=None` | The camera settings, after writing only the ones given |
| `camera_mode` | `mode=None` | `{mode, width, height, framerate, modes}`; `'detail'` or `'fast'` switches |
| `white_balance` | — | `{red_gain, blue_gain}` |
| `focus_metric` | — | `{metric}`; compare only within one scene |
| `calibration` | `um_per_px=None, steps_per_um_x=None, steps_per_um_y=None, steps_per_um_z=None` | `{um_per_px_now, mode, frame, stored}`. Setting `um_per_px` records the running mode's geometry with it |
| `temperature` | `celsius=None, enable=None` | `{temperature, setpoint, output_on, in_tolerance, faults, connected, note}`. `celsius` alone also **enables** the output |
| `laser` | `on=None` | `{on}` (`null` = unknown, treat as ON), or `{on, message}` after switching |
| `wait` | `seconds` | `{waited_s}`, at most 3600 |

`describe_instrument`, `status`, `read_topic`, `focus_metric` and `wait` are marked read-only.

## Design

- **The brief is what the agent reads.** `INSTRUCTIONS` in `server.py` is sent as the server's standing instructions: units, directions, the instrument rules, what does not exist, and what to do when things fail. The `WHAT` strings and every tool docstring are sent as tool descriptions. **Update them when the hardware changes.** The tests check that the key rules are still in the brief.
- **Discovery, not a list.** Instruments are every `InstrumentCall` service in the live graph, and their methods come from the driver class. A new node or driver method needs no edit here. `galvo` is an alias for the `awg` node.
- **Long tools are async.** `send_goal`, `goal`, `autofocus` and `wait` don't block the server. Interrupting one, or its timeout, cancels the goal on the Pi.
- **Lazy connection.** The server registers without touching the Pi. An unreachable microscope is a tool error, not a crash.
- **Recordings land in the client's working directory**: `recordings/<name>/00000.jpg ...` for clips and `recordings/frames/<name>.jpg` for saved frames, never next to the server and never on the Pi. That is what lets the agent read them back with its own file tools. Names are reduced to a single path component.

## Unattended runs

By default Claude Code asks before each tool call, so an unattended run stops at the first one. An allowlist in `.claude/settings.json` in the working folder removes the prompts:

```json
{
  "permissions": {
    "allow": [
      "mcp__scopio__status",
      "mcp__scopio__describe_instrument",
      "mcp__scopio__read_topic",
      "mcp__scopio__grab_frame",
      "mcp__scopio__focus_metric",
      "mcp__scopio__record_clip",
      "mcp__scopio__camera_controls",
      "mcp__scopio__camera_mode",
      "mcp__scopio__white_balance",
      "mcp__scopio__calibration",
      "mcp__scopio__stage_move",
      "mcp__scopio__autofocus",
      "mcp__scopio__send_goal",
      "mcp__scopio__goal",
      "mcp__scopio__wait"
    ]
  }
}
```

Anything left off the list makes the run stop and wait for you. That is deliberate:

- `laser`, `temperature`, `galvo_move` and `publish` drive hardware that can hurt a sample or a person, so the operator decides on each one. `laser` is its own tool precisely so it can be withheld on its own.
- `call_service`, `instrument_call` and `galvo_scpi` are escape hatches that reach the same hardware (`call_service("relay/set", ...)` switches the laser). Allow them only for a campaign that needs them, and know they reach everything.

To run a campaign over hours, start Claude again and again with the same instruction, each run doing one step and writing what happened to a notebook file it reads back next time. A fresh context each run does not degrade. For example, in PowerShell, stopped by creating a file named `STOP`:

```powershell
$prompt = 'Read CLAUDE.md and NOTEBOOK.md. Do the next single step of the campaign, append what happened to NOTEBOOK.md, then stop.'
while (-not (Test-Path STOP)) {
    claude -p $prompt
    Start-Sleep -Seconds 30
}
```

Before leaving it alone: **nothing on the Pi enforces range limits** on the stage, temperature or galvo. A limit written only in a prompt is not a limit.

## Tests

The tests run every tool against the mock gateway from `scopio_client`'s test, plus a real stdio registration with the microscope deliberately unreachable. No Pi needed.

Install the test packages, from anywhere:

```bash
pip install pytest fastapi uvicorn websockets
```

Run them from `scopio_mcp/`:

```bash
cd scopio_mcp
```

```bash
python -m pytest -q
```

Run them after touching `server.py` or upgrading `mcp`. Both `mcp` generations are supported: 1.x (`mcp.server.fastmcp.FastMCP`) and 2.x (`mcp.server.mcpserver.MCPServer`). `server.py` imports whichever is installed.

## Next

- [../docs/HARDWARE_RULES.md](../docs/HARDWARE_RULES.md): the rules the brief carries.
- [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#the-mcp-server-scopio_mcp): how the server is built.
- [../docs/TROUBLESHOOTING.md](../docs/TROUBLESHOOTING.md#the-mcp-server-does-not-load): when it does not load.
