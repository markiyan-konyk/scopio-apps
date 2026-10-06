# scopio-apps

The programs that drive SCOPIO from your own computer: a Python SDK, a web UI, and an MCP server for Claude (more may be added in the future).

By Markiyan Konyk, Minho Kim and Jesus Valdes, MatterLab. Apps for SCOPIO, MatterLab's self-driving-lab microscope.
<!-- TODO: confirm the author/context line. The scopio README has no author line to copy; this one comes from scopio_client/pyproject.toml and the UI's title. -->

## Two repos, two machines

SCOPIO's hardware lives on a Raspberry Pi as ROS 2 nodes, behind one HTTP/WebSocket gateway with API keys.
That is the [scopio](https://github.com/markiyan-konyk/scopio) repo, and it must be running first.

This repo runs on any other computer. It needs no ROS, no Docker and none of the Pi's code: only the gateway URL (`http://<pi-ip>:8000`) and an API key.

```mermaid
flowchart LR
    UI[ui/] --> SDK[scopio_client]
    MCP[scopio_mcp/] --> SDK
    APP[your app] --> SDK
    SDK -- "HTTP / WebSocket :8000<br/>X-API-Key" --> GW[gateway on the Pi]
```

## What is inside

| Folder | What it is |
|---|---|
| [`scopio_client/`](scopio_client/README.md) | The Python SDK. Every app here is built on it. |
| [`ui/`](ui/README.md) | The web UI: live video, stage, galvo, temperature, laser, recording, measurement. |
| [`scopio_mcp/`](scopio_mcp/README.md) | An MCP server that lets Claude operate the microscope. |
| `.mcp.json` | Registers the MCP server for Claude Code in this repo. |

## Quick start

You need Python 3.10 or newer (the SDK alone runs on 3.9; the `mcp` package needs 3.10).
Mint an API key on the Pi first: `python3 ros2_ws/scripts/generate_api_key.py <name>`.

From the repo root, create a virtual environment:

```bash
python -m venv .venv
```

Activate it on Windows (PowerShell):

```bash
.venv\Scripts\Activate.ps1
```

Or on macOS / Linux:

```bash
source .venv/bin/activate
```

Install the SDK, from the repo root:

```bash
pip install -e ./scopio_client
```

Install the MCP server's packages, from the repo root:

```bash
pip install -r scopio_mcp/requirements.txt
```

Install the UI's packages **from inside `ui/`**. `ui/requirements.txt` contains `-e ../scopio_client`, and pip resolves that path against your current directory, not against the file:

```bash
cd ui
```

```bash
pip install -r requirements.txt
```

```bash
cd ..
```

Configure both apps. Copy each example, then set `SCOPIO_URL` and `SCOPIO_API_KEY` in the copy. From the repo root on Windows:

```bash
copy ui\.env.example ui\.env
```

```bash
copy scopio_mcp\.env.example scopio_mcp\.env
```

Or on macOS / Linux:

```bash
cp ui/.env.example ui/.env
```

```bash
cp scopio_mcp/.env.example scopio_mcp/.env
```

Run the UI, from the repo root:

```bash
python ui/run_ui.py
```

Open `http://localhost:8080` and log in. The password is `password` unless you set `SCOPIO_UI_PASSWORD`.

Use it with Claude: `.mcp.json` is already here. Start `claude` in the repo root and approve the `scopio` server.
`.mcp.json` runs a bare `python`, so start Claude Code with the venv activated, or point `command` at the venv's interpreter.

Or write your own app:

```python
import os
from scopio_client import Scopio

with Scopio(os.environ["SCOPIO_URL"], os.environ["SCOPIO_API_KEY"]) as scope:
    print(scope.stage.jog(dz=50))
    open("frame.jpg", "wb").write(scope.camera.snapshot())
```

## Docs map

**Building your own app?** Start at [docs/BUILDING_APPS.md](docs/BUILDING_APPS.md). **AI agent?** Read [AGENTS.md](AGENTS.md).

| Document | Read it to |
|---|---|
| [docs/BUILDING_APPS.md](docs/BUILDING_APPS.md) | write any SCOPIO app, in Python or another language |
| [docs/API_REFERENCE.md](docs/API_REFERENCE.md) | look up any endpoint, WebSocket op, service, topic or action |
| [docs/HARDWARE_RULES.md](docs/HARDWARE_RULES.md) | learn what the instruments physically demand from callers |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | see how the SDK, UI and MCP server are built |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | debug from the client side |
| [scopio_client/README.md](scopio_client/README.md) | look up an SDK method |
| [ui/README.md](ui/README.md) | run and change the UI |
| [scopio_mcp/README.md](scopio_mcp/README.md) | set up Claude, and run it unattended |

## Security

`.env` holds an API key and is gitignored. Never commit it.
The UI's default password is `password`, and it listens on every interface (`0.0.0.0`). Set `SCOPIO_UI_PASSWORD`.
Anyone with a key can drive the hardware, including the laser.
