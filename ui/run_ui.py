#!/usr/bin/env python3
"""SCOPIO web UI: a Flask client of the gateway; see ui/README.md."""

import math
import os
import re
import sys
import time
import queue
import socket
import secrets
import logging
import threading
from functools import wraps

from flask import (
    Flask, Response, jsonify, render_template_string, request, session,
    redirect, url_for,
)

HERE = os.path.dirname(os.path.abspath(__file__))
SDK_DIR = os.path.abspath(os.path.join(HERE, "..", "scopio_client"))
# Use the matching SDK when launched from a Scopio Apps checkout.
if os.path.isfile(os.path.join(SDK_DIR, "scopio_client", "__init__.py")):
    sys.path.insert(0, SDK_DIR)

from scopio_client import Scopio, ScopioError  # noqa: E402

# ========== Config ==========


def _load_dotenv(path):
    """Load KEY=VALUE lines from a .env file; real environment variables win."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:      # real env vars take precedence
            os.environ[key] = value


_load_dotenv(os.path.join(HERE, ".env"))

FRONTEND_DIR = os.path.join(HERE, "frontend")
PORT = int(os.environ.get("SCOPIO_UI_PORT", 8080))
PASSWORD = os.environ.get("SCOPIO_UI_PASSWORD", "password")
SCOPIO_URL = os.environ.get("SCOPIO_URL", "http://127.0.0.1:8000")
SCOPIO_API_KEY = os.environ.get("SCOPIO_API_KEY", "")

# Clip folder on this machine; changeable at runtime via /recordings/dir.
recordings_dir = os.path.abspath(os.environ.get("SCOPIO_RECORDINGS_DIR")
                                 or os.path.join(HERE, "recordings"))

log = logging.getLogger("scopio_ui")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")


# Button -> stage delta: a camera-mounting calibration (+x pans the picture left, +y up); see ui/README.md.
def dir_delta(direction, steps):
    return {
        "up":        (0, steps["y"], 0),
        "down":      (0, -steps["y"], 0),
        "left":      (steps["x"], 0, 0),
        "right":     (-steps["x"], 0, 0),
        "page_up":   (0, 0, steps["z"]),
        "page_down": (0, 0, -steps["z"]),
    }.get(direction)


class State:
    """Live microscope state, fed by SDK subscriptions + the MJPEG ingest."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jpeg = None            # newest JPEG frame (live view + recording)
        self.jpeg_seq = 0           # bumped per frame; /video_feed waits on it
        self.stream_fps = 0.0       # measured fps of the ingested stream
        self.last_error = ""        # why the microscope is unreachable, for the UI
        self.camera = None          # camera/state message dict
        self.stage = None           # stage/position message dict
        self.awg = None             # awg/status message dict (galvo wavegen)
        self.temp = None            # temperature/status message dict (TC10 LAB)
        self.temp_at = None         # monotonic receive time of the last sample
        self.relay = None
        self.calibration = None     # calibration message dict (latched)
        self.connected = False      # gateway subscriptions established
        # While recording: every ingested frame, in order (sampling self.jpeg would lose frames).
        self.rec_queue = None
        self.rec_dropped = 0


state = State()
scope = None      # set in main()
steps = {"x": 40, "y": 40, "z": 40}     # client-side step sizes
record_duration = 600                    # seconds, or None for infinite
# Autofocus / white balance: one at a time, and how the last one ended.
_camera_job = {"lock": threading.Lock(), "running": None, "last": None}

# ---- client-side recording state ----
_rec = {"active": False, "thread": None, "stop": threading.Event(),
        "filename": None, "started_at": None, "duration": None}
# Writer slack before it drops frames: seconds even at the fast mode's ~200 fps.
REC_QUEUE_FRAMES = 1024


def _read(name):
    with open(os.path.join(FRONTEND_DIR, name), encoding="utf-8") as f:
        return f.read()


# ---- background workers ----
# topic -> State attribute, and the rate to throttle it to (None = unthrottled).
TELEMETRY = (
    ("camera/state", "camera", 4),
    ("stage/position", "stage", 10),
    ("awg/status", "awg", 2),
    ("temperature/status", "temp", 2),
    ("relay/state", "relay", None),
    ("calibration", "calibration", None),
)


def _subscribe_loop():
    """Subscribe to the telemetry topics, retrying until the gateway answers; then heartbeat."""
    def store(attr):
        def cb(msg, _envelope):
            with state.lock:
                setattr(state, attr, msg)
                if attr == "temp":
                    state.temp_at = time.monotonic()
        return cb

    done, warned = set(), set()
    while True:
        try:
            # One try per topic, never re-subscribing one that took: a missing node darkens only its controls.
            for topic, attr, rate in TELEMETRY:
                if topic in done:
                    continue
                try:
                    scope.subscribe(topic, store(attr), rate_hz=rate)
                    done.add(topic)
                    log.info(f"subscribed to {topic}")
                except ScopioError as e:
                    # Anything but an absent node means the link is down: the outer handler reports it.
                    if (e.payload or {}).get("code") != "unknown_topic":
                        raise
                    if topic not in warned:
                        warned.add(topic)
                        log.warning(f"no {topic} in the microscope graph; those "
                                    "controls stay offline until that node appears")
            # Heartbeat, so `connected` is never a stale latch and the reason reaches the browser.
            scope.health()
            state.connected, state.last_error = True, ""
        except ScopioError as e:
            state.connected, state.last_error = False, str(e)
            log.warning(f"microscope unreachable ({e}); retrying in 3 s")
        time.sleep(3)


def _ingest(frame):
    """Hand one frame to the newest-frame slot and, while recording, the writer's queue (drops are counted)."""
    with state.lock:
        state.jpeg = frame
        state.jpeg_seq += 1
        q = state.rec_queue
    if q is not None:
        try:
            q.put_nowait(frame)
        except queue.Full:
            state.rec_dropped += 1


def _frame_ingest_loop():
    """Pull the live MJPEG stream into state.jpeg, reconnecting forever."""
    last_t = time.time()
    while True:
        try:
            for frame in scope.stream_frames():
                _ingest(frame)
                now = time.time()
                dt = now - last_t
                last_t = now
                if dt > 0:
                    state.stream_fps = 0.85 * state.stream_fps + 0.15 * (1.0 / dt)
            # Ended cleanly (no frame for 10 s): pause, so a stream that keeps closing does not hammer the gateway.
            state.stream_fps = 0.0
            time.sleep(0.5)
        except ScopioError as e:
            state.stream_fps = 0.0
            log.warning(f"camera stream unavailable ({e}); retrying in 2 s")
            time.sleep(2)


# ========== Flask app ==========
app = Flask(__name__)
app.secret_key = os.environ.get("SCOPIO_UI_SESSION_SECRET") or secrets.token_hex(16)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024   # screenshot upload ceiling


# ---- auth ----
def login_required(view):
    @wraps(view)
    def wrapped(*a, **k):
        if session.get("authed"):
            return view(*a, **k)
        # Only the page redirects: a fetch given the login page with a 200 looks like a dead microscope.
        if request.path == "/":
            return redirect(url_for("login"))
        return jsonify({"error": "Session expired -- log in again"}), 401
    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if PASSWORD and secrets.compare_digest(request.form.get("password", ""), PASSWORD):
            session.clear()
            session["authed"] = True
            return redirect(url_for("index"))
        error = "Incorrect password"
    # Template first, assets after: see index().
    return render_template_string(_read("login.html"), error=error).replace(
        "__LOGO__", _read("logo.svg"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    # Render the template, then inline the assets: a `{#` in app.js or style.css must never reach Jinja.
    return (render_template_string(_read("index.html"), steps=steps)
            .replace("__STYLE__", _read("style.css"))
            .replace("__SCRIPT__", _read("app.js"))
            .replace("__LOGO__", _read("logo.svg")))


@app.route("/health")
def health():
    """Whether this UI reaches the microscope; no login, so a broken link can be diagnosed."""
    with state.lock:
        seq, fps = state.jpeg_seq, round(state.stream_fps, 1)
    return jsonify({
        "scope_url": SCOPIO_URL,
        "scope_reachable": state.connected,
        "scope_error": state.last_error,
        "frames_ingested": seq,
        "stream_fps": fps,
    })


@app.route("/video_feed")
@login_required
def video_feed():
    def gen():
        # Send each frame once, so a stalled stream looks stalled rather than frozen.
        sent = -1
        while True:
            with state.lock:
                jpeg, seq = state.jpeg, state.jpeg_seq
            if jpeg is None or seq == sent:
                time.sleep(0.02)
                continue
            sent = seq
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
    return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/status")
@login_required
def status():
    with state.lock:
        st = state.stage
    # scope_*: whether the microscope is reachable at all, as distinct from the stage.
    return jsonify({"controller_connected": bool(st and st.get("connected")),
                    "scope_reachable": state.connected,
                    "scope_error": state.last_error,
                    "steps": steps})


@app.route("/telemetry")
@login_required
def telemetry():
    with state.lock:
        st, cs = state.stage, state.camera
    # None, not 0, until the stage reports: "0, 0, 0" would read as a real position.
    pos = {a: (st or {}).get(a) for a in ("x", "y", "z")}
    fps = round(state.stream_fps, 1) or (cs.get("measured_fps", 0.0) if cs else 0.0)
    return jsonify({
        "position": pos,
        "fps": fps,
        "target_fps": cs.get("target_fps", 0.0) if cs else 0.0,
        "controller_connected": bool(st and st.get("connected")),
        # Reachability of the microscope and why not, distinct from the stage's controller_connected.
        "scope_url": SCOPIO_URL,
        "scope_reachable": state.connected,
        "scope_error": state.last_error,
    })

# ---- relay (laser) ----
@app.route("/relay/status")
@login_required
def relay_status():
    with state.lock:
        current, live = state.relay, state.connected
    # Gated on the link: the cache is never cleared, and an unreachable laser is unknown, not off.
    on = bool(current and current.get("data", False))
    return jsonify({"available": bool(current is not None and live), "on": on})


@app.route("/relay/set", methods=["POST"])
@login_required
def relay_set():
    body = request.get_json(silent=True) or {}
    on = body.get("on")
    if not isinstance(on, bool):
        return jsonify({"error": "'on' must be true or false"}), 400
    try:
        result = scope.call_service("relay/set", {"data": on})
    except ScopioError as exc:
        return jsonify({"error": str(exc)}), 503
    if not result.get("success", False):
        return jsonify({"error": result.get("message", "Relay command failed")}), 503
    # Repaint at once; relay/state confirms it (and wins) a moment later.
    with state.lock:
        state.relay = {"data": on}
    return jsonify({"available": True, "on": on,
                    "message": result.get("message", "")})


# ---- stage ----
@app.route("/move/<direction>", methods=["GET", "POST"])
@login_required
def move(direction):
    delta = dir_delta(direction, steps)
    if delta is None:
        return "Unknown direction", 404
    try:
        res = scope.stage.jog(*delta)
        if not res.get("success"):
            return res.get("message") or "jog failed", 503
    except ScopioError as e:
        return str(e), 503
    return "OK", 200


@app.route("/adjust/<axis>/<op>", methods=["GET", "POST"])
@login_required
def adjust(axis, op):
    if axis not in steps:
        return "Unknown axis", 404
    steps[axis] = (steps[axis] + 5) if op == "inc" else max(1, steps[axis] - 5)
    return str(steps[axis]), 200


@app.route("/set_step/<axis>/<int:value>", methods=["GET", "POST"])
@login_required
def set_step(axis, value):
    if axis not in steps:
        return "Unknown axis", 404
    steps[axis] = max(1, int(value))
    return str(steps[axis]), 200


# ---- polarizer ----
@app.route("/polarizer/curve")
@login_required
def polarizer_curve():
    try:
        return jsonify(scope.call_service("polarizer/curve"))
    except ScopioError as exc:
        if exc.status == 404:
            return jsonify({"error": "Calibration curves are unavailable on this microscope"}), 404
        return jsonify({"error": str(exc)}), 503


@app.route("/polarizer/control", methods=["GET", "POST"])
@login_required
def polarizer_control():
    if request.method == "GET":
        command = {"operation": "read"}
    else:
        body = request.get_json(silent=True)
        operation = body.get("operation") if isinstance(body, dict) else None
        if operation not in (
            "jog", "move", "zero", "calibrate", "calibration_status", "cancel_calibration",
            "jog_steps", "set_reference", "clear_references",
        ):
            return jsonify({"error": "Choose a valid polarizer operation"}), 400

        command = {"operation": operation}
        if operation == "zero":
            start, end = body.get("start_deg"), body.get("end_deg")
            if (type(start) not in (int, float) or type(end) not in (int, float)
                    or not 0 <= start < end <= 300 or not 20 <= end - start <= 180):
                return jsonify({"error": "Enter an increasing scan interval spanning 20 to 180 degrees"}), 400
            command.update(start_deg=start, end_deg=end)
        elif operation in ("jog", "move"):
            angle = body.get("angle_deg")
            if type(angle) not in (int, float) or not -300 <= angle <= 300:
                return jsonify({"error": "Enter an angle between -300 and 300 degrees"}), 400
            command["angle_deg"] = angle
        elif operation == "jog_steps":
            motor_steps = body.get("motor_steps")
            if type(motor_steps) is not int or not 1 <= abs(motor_steps) <= 4096:
                return jsonify({"error": "Enter a signed jog between 1 and 4096 motor steps"}), 400
            command["motor_steps"] = motor_steps
        elif operation == "set_reference":
            angle = body.get("angle_deg")
            if type(angle) not in (int, float) or angle not in (0, 90, 180):
                return jsonify({"error": "Set a reference at 0, 90, or 180 degrees"}), 400
            command["angle_deg"] = angle

    try:
        timeout = 120 if command["operation"] in ("jog", "move", "zero", "jog_steps") else None
        result = scope.call_service("polarizer/control", command, timeout=timeout)
    except ScopioError as exc:
        if exc.status == 404:
            return jsonify({"error": "Polarizer control is unavailable on this microscope"}), 404
        return jsonify({"error": str(exc)}), 504 if exc.status == 504 else 503
    if not result.get("success"):
        return jsonify({"error": result.get("message") or "Polarizer command failed"}), 422
    return jsonify(result)


# ---- sensor mode: resolution vs frame rate ----
@app.route("/camera/mode", methods=["GET", "POST"])
@login_required
def camera_mode():
    """Read or switch the sensor mode; replies carry the geometry, since um/px depends on it."""
    try:
        if request.method == "POST":
            want = str((request.get_json(silent=True) or {}).get("mode", ""))
            data = scope.camera.set_mode(want)
        else:
            data = scope.camera.get_controls()
    except ScopioError as e:
        # A refused mode is the caller's 400; anything else is an unreachable microscope.
        return jsonify({"error": str(e)}), 400 if e.status == 400 else 503
    if data.get("error"):
        return jsonify({"error": data["error"]}), 400
    return jsonify({"mode": data.get("mode"), "modes": data.get("modes") or {},
                    "width": data.get("width"), "height": data.get("height"),
                    # Sensor pixels across the frame: the scale depends on window/width.
                    "window": data.get("window"),
                    "framerate": data.get("framerate")})


# ---- screenshot ----
# The browser sends the pixels, so the file is exactly the frame the operator measured on.
@app.route("/screenshot", methods=["POST"])
@login_required
def screenshot():
    data = request.get_data()
    if not data.startswith(b"\xff\xd8"):
        return jsonify({"error": "expected a JPEG body"}), 400
    try:
        folder = _ensure_dir(recordings_dir)
    except OSError as e:
        return jsonify({"error": f"Cannot write to {recordings_dir}: {e}"}), 400
    stem = time.strftime("shot_%Y%m%d_%H%M%S")
    name, n = stem + ".jpg", 1
    while os.path.exists(os.path.join(folder, name)):   # same-second collisions
        n += 1
        name = f"{stem}_{n}.jpg"
    path = os.path.join(folder, name)
    with open(path, "wb") as f:
        f.write(data)
    log.info(f"saved {path}  ({len(data)} bytes)")
    return jsonify({"filename": name, "path": path})


# ---- camera calibration and manual controls ----
_MANUAL_CAMERA_LIMITS = {
    "exposure": (1, 1_000_000),
    "analogue_gain": (1, 16),
    "red_gain": (0.01, 32),
    "blue_gain": (0.01, 32),
}


@app.route("/camera/controls", methods=["GET", "POST"])
@login_required
def camera_controls():
    try:
        if request.method == "GET":
            return jsonify(scope.camera.get_controls())
        settings = request.get_json(silent=True)
        if not isinstance(settings, dict) or not settings or settings.keys() - _MANUAL_CAMERA_LIMITS.keys():
            return jsonify({"error": "Supply exposure, analogue_gain, red_gain or blue_gain"}), 400
        for key, value in settings.items():
            low, high = _MANUAL_CAMERA_LIMITS[key]
            if type(value) not in (int, float) or not low <= value <= high:
                return jsonify({"error": f"{key} must be a number between {low} and {high}"}), 400
        if "exposure" in settings and settings["exposure"] % 1:
            return jsonify({"error": "Exposure must be a whole number of microseconds"}), 400
        with _camera_job["lock"]:
            if _camera_job["running"]:
                return jsonify({"error": f"{_camera_job['running']} already in progress"}), 409
            return jsonify(scope.camera.set_controls(**settings))
    except ScopioError as exc:
        return jsonify({"error": str(exc)}), exc.status if exc.status in (400, 409, 422) else 503


def _start_camera_job(label, work):
    """Run one camera job at a time in the background, keeping how it ended for /calibration_status."""
    with _camera_job["lock"]:
        if _camera_job["running"]:
            return jsonify({"error": f"{_camera_job['running']} already in progress"}), 409
        _camera_job["running"], _camera_job["last"] = label, None

    def run():
        try:
            outcome = {"label": label, "ok": True, "message": work() or "done"}
        except ScopioError as e:
            outcome = {"label": label, "ok": False, "message": str(e)}
        except Exception:
            log.exception("%s failed unexpectedly", label)
            outcome = {
                "label": label, "ok": False,
                "message": "Unexpected error. See the SCOPIO UI terminal for details.",
            }
        log.log(logging.INFO if outcome["ok"] else logging.WARNING,
                f"{label}: {outcome['message']}")
        with _camera_job["lock"]:
            _camera_job["running"], _camera_job["last"] = None, outcome

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"message": f"{label} started"})


@app.route("/camera/calibrate", methods=["POST"])
@login_required
def calibrate_camera():
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict) or type(body.get("auto_expose", False)) is not bool:
        return jsonify({"error": "auto_expose must be a boolean"}), 400
    auto_expose = body.get("auto_expose", False)
    manual = {key: body[key] for key in ("exposure", "analogue_gain") if key in body}

    def work():
        result = scope.camera.calibrate(auto_expose=auto_expose, **manual)
        gains = f"red {result['red_gain']:.2f}, blue {result['blue_gain']:.2f}"
        if auto_expose:
            if result.get("exposure") is None or result.get("analogue_gain") is None:
                raise ScopioError(
                    "The Pi returned a flat-field result without automatic exposure settings. "
                    "Update and rebuild both the camera and gateway services."
                )
            return f"{result['exposure']} µs, analogue gain {result['analogue_gain']:.2f}, {gains}"
        return gains

    return _start_camera_job("Full auto-calibration" if auto_expose else "Flat-field calibration", work)


@app.route("/white_balance", methods=["POST"])
@login_required
def white_balance():
    def work():
        res = scope.camera.white_balance()
        return f"red {res.get('red_gain', 0):.2f}, blue {res.get('blue_gain', 0):.2f}"
    return _start_camera_job("White balance", work)


@app.route("/autofocus", methods=["POST"])
@login_required
def autofocus():
    def work():
        # Backend action: the camera node sweeps Z and scores its own frames.
        res = scope.camera.autofocus(z_range=2000, steps=15, settle_s=0.2)
        r = res.get("result") or {}
        if res.get("status") != "succeeded" or not r.get("success", True):
            raise ScopioError(r.get("message") or f"autofocus {res.get('status')}")
        return f"best Z {r['best_z']}" if r.get("best_z") is not None else "done"
    return _start_camera_job("Autofocus", work)


@app.route("/calibration_status")
@login_required
def calibration_status():
    with _camera_job["lock"]:
        return jsonify({"running": bool(_camera_job["running"]),
                        "last": _camera_job["last"]})


# ---- calibration ----
@app.route("/get_calibration")
@login_required
def get_calibration():
    with state.lock:
        c = state.calibration
    if c is None or not c.get("has_um_per_px"):
        return jsonify({"um_per_px": None, "um_per_px_width": 0, "um_per_px_window": 0})
    # All three, always: um/px is unconvertible without both width and window.
    return jsonify({"um_per_px": c.get("um_per_px"),
                    "um_per_px_width": int(c.get("um_per_px_width") or 0),
                    "um_per_px_window": int(c.get("um_per_px_window") or 0)})


@app.route("/set_calibration", methods=["POST"])
@login_required
def set_calibration():
    d = request.get_json() or {}
    try:
        px = float(d["pixels"]); um = float(d["micrometres"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Need 'pixels' and 'micrometres'"}), 400
    if px <= 0 or um <= 0:
        return jsonify({"error": "Values must be positive"}), 400
    width, window = int(d.get("width") or 0), int(d.get("window") or 0)
    if width <= 0 or window <= 0:
        return jsonify({"error": "Need the frame 'width' the line was drawn on "
                                 "and the sensor 'window' behind it"}), 400
    try:
        scope.calibration.set(um_per_px=um / px, um_per_px_width=width,
                              um_per_px_window=window)
    except ScopioError as e:
        return jsonify({"error": str(e)}), 503
    return jsonify({"um_per_px": um / px, "um_per_px_width": width,
                    "um_per_px_window": window,
                    "ref_pixels": px, "ref_micrometres": um})


# ---- galvo laser (X = CH1, Y = CH2 on the Rigol DG1022Z) ----
# One sequenced move per button press, never on slider drag: the AWG's buffer is tiny.
_galvo = {"x": 0.0, "y": 0.0}     # last commanded volts, for display
GALVO_V_MIN, GALVO_V_MAX = -5.0, 5.0


def _galvo_connected():
    with state.lock:
        awg = state.awg
    return bool(awg and awg.get("connected"))


@app.route("/galvo/status")
@login_required
def galvo_status():
    """Where the mirrors are after every client's writes; position() sends no SCPI."""
    connected = _galvo_connected()
    if connected:
        try:
            pos = scope.galvo.call("position")
            _galvo["x"], _galvo["y"] = float(pos["x"]), float(pos["y"])
        except (ScopioError, KeyError, TypeError, ValueError):
            pass          # awg/status stays the authority on being connected
    return jsonify({"connected": connected, "x": _galvo["x"], "y": _galvo["y"]})


@app.route("/galvo/update", methods=["POST"])
@login_required
def galvo_update():
    d = request.get_json() or {}
    try:
        x = max(GALVO_V_MIN, min(GALVO_V_MAX, float(d.get("x", 0.0))))
        y = max(GALVO_V_MIN, min(GALVO_V_MAX, float(d.get("y", 0.0))))
    except (TypeError, ValueError):
        return jsonify({"error": "x and y must be numbers"}), 400
    try:
        # Sequenced, never two back-to-back update()s: channel switches and +/-2 V crossings need settling.
        moved = scope.galvo.move_xy(x=x, y=y)
    except ScopioError as e:
        return jsonify({"error": str(e)}), 503
    _galvo["x"], _galvo["y"] = moved["x"], moved["y"]
    return jsonify({"connected": _galvo_connected(), "x": moved["x"], "y": moved["y"],
                    "moved": moved["moved"], "range_switched": moved["range_switched"]})


# ---- sample temperature (Wavelength TC10 LAB) ----
# Two commands, like the instrument: set_setpoint only stores, output(True) drives.
TEMP_MIN, TEMP_MAX = -20.0, 120.0


def _num(v):
    """NaN/inf -> None: a bare NaN is not valid JSON."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def _temp_payload():
    with state.lock:
        t, received = state.temp or {}, state.temp_at
    fresh = received is not None and time.monotonic() - received < 15
    connected = fresh and bool(t.get("connected")) and not t.get("last_error")
    return {"connected": connected, "sample": received,
            "temperature": _num(t.get("temperature")) if connected else None,
            "current": _num(t.get("current")) if connected else None,
            "setpoint": _num(t.get("setpoint")),
            "output": bool(t.get("output")), "in_tolerance": bool(t.get("in_tolerance")),
            "units": t.get("units") or "C", "faults": list(t.get("faults") or [])}


@app.route("/temperature/status")
@login_required
def temperature_status():
    return jsonify(_temp_payload())


@app.route("/temperature/set", methods=["POST"])
@login_required
def temperature_set():
    d = request.get_json() or {}
    try:
        sp = float(d.get("setpoint"))
    except (TypeError, ValueError):
        return jsonify({"error": "setpoint must be a number"}), 400
    if not (TEMP_MIN <= sp <= TEMP_MAX):
        return jsonify({"error": f"setpoint must be {TEMP_MIN:g}..{TEMP_MAX:g} °C"}), 400
    try:
        scope.temperature.setpoint(sp)
    except ScopioError as e:
        return jsonify({"error": str(e)}), 503
    payload = _temp_payload()
    payload["setpoint"] = sp        # the status topic is up to a poll behind
    return jsonify(payload)


@app.route("/temperature/output", methods=["POST"])
@login_required
def temperature_output():
    on = bool((request.get_json() or {}).get("on"))
    try:
        scope.temperature.output(on)
    except ScopioError as e:
        return jsonify({"error": str(e)}), 503
    payload = _temp_payload()
    payload["output"] = on
    return jsonify(payload)


@app.route("/temperature/program", methods=["GET", "POST"])
@login_required
def temperature_program():
    if request.method == "GET":
        try:
            return jsonify(scope.temperature.call("program_status"))
        except ScopioError as exc:
            error = (exc.payload or {}).get("error", "")
            if "no such method 'program_status'" in error:
                return jsonify({"state": "unsupported"})
            return jsonify({"error": str(exc)}), 503

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Provide a temperature program object"}), 400
    units = data.get("units")
    if units not in ("C", "K", "F"):
        return jsonify({"error": "Select temperature units C, K, or F"}), 400
    steps = data.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        return jsonify({"error": "Provide 1 to 100 temperature steps"}), 400

    bounds = {"C": (TEMP_MIN, TEMP_MAX), "K": (TEMP_MIN + 273.15, TEMP_MAX + 273.15),
              "F": (TEMP_MIN * 1.8 + 32, TEMP_MAX * 1.8 + 32)}
    low, high = bounds[units]
    for index, step in enumerate(steps, 1):
        kind = step.get("kind") if isinstance(step, dict) else None
        if kind not in ("warm", "cool", "hold"):
            return jsonify({"error": f"Step {index} needs a warming ramp, cooling ramp, or hold"}), 400
        field = "duration_s" if kind == "hold" else "rate"
        target, amount = step.get("target"), step.get(field)
        if type(target) not in (float, int) or not low <= target <= high:
            return jsonify({"error": f"Step {index} target must be {low:g} to {high:g} {units}"}), 400
        if type(amount) not in (float, int) or not 0 < amount < math.inf:
            return jsonify({"error": f"Step {index} requires a positive {field}"}), 400
    try:
        return jsonify(scope.temperature.call("program_start", steps, units))
    except ScopioError as exc:
        return jsonify({"error": str(exc)}), 409 if exc.payload else 503


@app.route("/temperature/program/stop", methods=["POST"])
@login_required
def temperature_program_stop():
    try:
        return jsonify(scope.temperature.call("program_stop"))
    except ScopioError as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/temperature/recordings/<run_id>")
@login_required
def temperature_recording(run_id):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        return jsonify({"error": "Invalid temperature recording ID"}), 404
    try:
        recording = scope.temperature.recording(run_id)
    except ScopioError as exc:
        return jsonify({"error": str(exc)}), 404 if exc.status == 404 else 503
    return Response(recording, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="temperature_{run_id}.csv"',
        "Cache-Control": "no-store",
    })


# ========== Client-side recording ==========
def _next_index(folder):
    nums = [int(m.group(1)) for n in os.listdir(folder)
            if (m := re.match(r"recording_(\d+)_", n))]
    return (max(nums) + 1) if nums else 1


def _release_queue(frames):
    """Stop feeding `frames`, only if it is still the live queue (a late writer must not cut off the next)."""
    with state.lock:
        if state.rec_queue is frames:
            state.rec_queue = None


def _record_loop(path, fps, duration):
    """Write one MP4 frame per ingested frame, in order: the frame count is the clip's timebase."""
    # Install the queue FIRST, so nothing that arrives while cv2 loads is lost.
    frames = queue.Queue(maxsize=REC_QUEUE_FRAMES)
    with state.lock:
        state.rec_queue, state.rec_dropped = frames, 0
    import cv2
    import numpy as np
    writer, written = None, 0
    start = time.time()
    try:
        while True:
            if _rec["stop"].is_set() or (duration and time.time() - start >= duration):
                # Stop accepting, then drain what had already arrived.
                _release_queue(frames)
                if frames.empty():
                    break
            try:
                jpeg = frames.get(timeout=0.05)
            except queue.Empty:
                continue
            frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                continue
            if writer is None:
                h, w = frame.shape[:2]
                writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"),
                                         fps, (w, h))
                if not writer.isOpened():
                    # Only isOpened() tells: write() on an unopened writer is a silent no-op.
                    log.error(f"cannot open {path} for writing; recording stopped")
                    return
            writer.write(frame)
            written += 1
    finally:
        _release_queue(frames)
        if state.rec_dropped:
            log.warning(f"recording fell behind and DROPPED {state.rec_dropped} "
                        "frames; the clip's timebase is not trustworthy")
        if writer is not None:
            writer.release()
        _finish_recording(path, written, time.time() - start)


def _finish_recording(path, frames, elapsed):
    """Rename the clip to the length it actually ran, and report where it is."""
    _rec["active"] = False
    if not frames:
        log.warning("recording produced no frames; no file was written")
        return
    try:
        new = re.sub(r"_(\d+s|inf)\.mp4$", f"_{max(1, round(elapsed))}s.mp4", path)
        if new != path and os.path.exists(path):
            os.rename(path, new)
            path = new
    except OSError:
        pass
    _rec["filename"] = os.path.basename(path)
    log.info(f"saved {path}  ({frames} frames, {elapsed:.1f} s)")


@app.route("/set_recording_setting", methods=["POST"])
@login_required
def set_recording_setting():
    global record_duration
    d = request.get_json(silent=True) or {}
    if d.get("setting") != "duration":
        return jsonify({"error": "Invalid setting"}), 400
    v = d.get("value")
    # null = until stopped; a number is at least 1 s, so 0 can never mean "endless".
    if v is None:
        record_duration = None
    else:
        try:
            record_duration = max(1, int(v))
        except (TypeError, ValueError):
            return jsonify({"error": "duration must be seconds or null"}), 400
    return jsonify({"duration": record_duration})


@app.route("/start_recording", methods=["POST"])
@login_required
def start_recording():
    # The writer thread, not _rec["active"], is the interlock: the flag lags the file closing.
    previous = _rec["thread"]
    if previous is not None and previous.is_alive():
        if not _rec["stop"].is_set():
            return jsonify({"error": "Already recording"}), 409
        previous.join(timeout=10.0)         # stopping: let it close the file
        if previous.is_alive():
            return jsonify({"error": "The previous clip is still being written"}), 409
    with state.lock:
        cs, have_frames = state.camera, state.jpeg is not None
    if not have_frames:
        # Without frames no writer opens, and the page would count down a recording that never happens.
        return jsonify({"error": "No video from the microscope yet"}), 503
    try:
        folder = _ensure_dir(recordings_dir)
    except OSError as e:
        return jsonify({"error": f"Cannot write to {recordings_dir}: {e}"}), 400
    # Clamped: fps is the clip's timebase, and a reconnect burst spikes the measured rate.
    measured = state.stream_fps or (cs.get("measured_fps") or cs.get("target_fps")
                                    if cs else 0)
    fps = min(120, max(1, round(measured or 15)))
    dur = record_duration
    tail = f"{int(dur)}s" if dur else "inf"
    name = f"recording_{_next_index(folder)}_{int(fps)}fps_{tail}.mp4"
    path = os.path.join(folder, name)
    _rec.update(active=True, filename=name, started_at=time.time(), duration=dur)
    _rec["stop"].clear()
    _rec["thread"] = threading.Thread(target=_record_loop, args=(path, fps, dur),
                                      daemon=True)
    _rec["thread"].start()
    return jsonify({"filename": name, "path": path, "duration": dur})


@app.route("/stop_recording", methods=["POST"])
@login_required
def stop_recording():
    if not _rec["active"]:
        return jsonify({"error": "Not recording"}), 400
    _rec["stop"].set()
    # Wait for the file to close, so the reply names it and the page cannot flip back to "Stop".
    thread = _rec["thread"]
    if thread is not None:
        thread.join(timeout=15.0)
    return jsonify({"message": "Recording stopped", "filename": _rec["filename"],
                    "still_writing": bool(thread and thread.is_alive())})


@app.route("/recording_status")
@login_required
def recording_status():
    remaining = None
    if _rec["active"] and _rec["duration"]:
        remaining = max(0, int(_rec["duration"] - (time.time() - _rec["started_at"])))
    return jsonify({"recording": _rec["active"], "duration": _rec["duration"],
                    "remaining": remaining, "filename": _rec["filename"]})


# ---- where clips are saved ----
# On the machine running this program: the only disk the ingested frames can reach.
def _ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    if not os.access(path, os.W_OK):
        raise OSError("no write permission")
    return path


@app.route("/recordings/dir", methods=["GET", "POST"])
@login_required
def recordings_dir_route():
    global recordings_dir
    if request.method == "POST":
        if _rec["active"]:
            return jsonify({"error": "Stop the recording first"}), 409
        raw = str((request.get_json(silent=True) or {}).get("path", "")).strip()
        if not raw:
            return jsonify({"error": "Give a folder path"}), 400
        path = os.path.abspath(os.path.expanduser(raw))
        try:
            _ensure_dir(path)
        except OSError as e:
            return jsonify({"error": f"{path}: {e}"}), 400
        recordings_dir = path
    return jsonify({"path": recordings_dir, "host": socket.gethostname()})


# ========== main ==========
def main():
    global scope
    if not SCOPIO_API_KEY:
        raise SystemExit(
            "SCOPIO_API_KEY is not set. Put it (and SCOPIO_URL=http://<pi-ip>:8000) "
            "in ui/.env. Mint a key on the Pi with ros2_ws/scripts/generate_api_key.py.")
    scope = Scopio(SCOPIO_URL, api_key=SCOPIO_API_KEY)
    threading.Thread(target=_subscribe_loop, daemon=True).start()
    threading.Thread(target=_frame_ingest_loop, daemon=True).start()
    log.info(f"SCOPIO UI on http://0.0.0.0:{PORT} -> microscope {SCOPIO_URL}")
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
