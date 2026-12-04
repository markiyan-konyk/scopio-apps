"""The Scopio client and its namespaces; see scopio_client/README.md."""

import json
import time
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from .errors import ScopioError
from .stream import iter_jpegs
from .ws import WsManager

DEFAULT_TIMEOUT = 15.0
# GET-only (plus connect timeouts): a jog whose reply was lost must never be re-sent.
RETRIES = 2
RETRY_BACKOFF_S = 0.5


def _checked(resp, what):
    """A service that answered success=false is a failure, not a result."""
    if isinstance(resp, dict) and resp.get("success") is False:
        raise ScopioError(f"{what}: {resp.get('message') or resp.get('error') or 'failed'}",
                          payload=resp)
    return resp


class Scopio:
    def __init__(self, base_url, api_key, timeout=DEFAULT_TIMEOUT):
        base_url = base_url.strip().rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            base_url = "http://" + base_url      # "10.42.0.1:8000" is a fine URL to type
        self.base_url = base_url
        self.api_key = api_key
        self.timeout = timeout
        self._http = requests.Session()
        self._http.headers["X-API-Key"] = api_key
        # The default pool of 10 churns when a whole app's threads share one client.
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=32)
        self._http.mount("http://", adapter)
        self._http.mount("https://", adapter)
        # http -> ws, https -> wss.
        ws_url = ("ws" + self.base_url[4:] +
                  f"/api/v1/ws?api_key={quote(api_key, safe='')}")
        self._ws = WsManager(ws_url)
        self.stage = _Stage(self)
        self.camera = _Camera(self)
        self.galvo = _Galvo(self)
        self.temperature = _Temperature(self)
        self.laser = _Laser(self)
        self.calibration = _Calibration(self)

    # ------------------------------------------------------------ plumbing
    def _request(self, method, path, json_body=None, timeout=None, **kw):
        url = f"{self.base_url}{path}"
        for attempt in range(RETRIES + 1):
            try:
                r = self._http.request(method, url, json=json_body,
                                       timeout=timeout or self.timeout, **kw)
                break
            except requests.ConnectionError as exc:
                safe = method == "GET" or isinstance(exc, requests.ConnectTimeout)
                if not safe or attempt == RETRIES:
                    raise ScopioError(f"cannot reach the microscope at {url}: {exc}")
                time.sleep(RETRY_BACKOFF_S * (attempt + 1))
            except requests.RequestException as exc:
                raise ScopioError(f"cannot reach the microscope at {url}: {exc}")
        if r.status_code >= 400:
            try:
                body = r.json()
                # A non-dict body (a proxy's list, a bare string) must still become a ScopioError.
                detail = body.get("detail", body) if isinstance(body, dict) else body
            except ValueError:
                detail = r.text[:200]
            raise ScopioError(f"{method} {path} -> {r.status_code}: {detail}",
                              status=r.status_code)
        try:
            return r.json()
        except ValueError:
            raise ScopioError(f"{method} {path} returned non-JSON")

    # ------------------------------------------------------ generic surface
    def call_service(self, path, body=None, timeout=None):
        """Call any ROS service (path relative to /scopio); returns its response fields as sent."""
        q = f"?timeout={timeout}" if timeout else ""
        return self._request("POST", f"/api/v1/service/{path}{q}",
                             json_body=body or {},
                             timeout=(timeout or self.timeout) + 5.0)

    def subscribe(self, topic, callback, rate_hz=None):
        """Stream a topic to callback(msg, envelope) on the WebSocket thread; returns a handle with .unsubscribe()."""
        return self._ws.subscribe(topic, callback, rate_hz=rate_hz)

    def publish(self, topic, msg, msg_type=None):
        """Publish one message; msg_type ('pkg/msg/Type') only if nothing publishes the topic yet."""
        self._ws.publish(topic, msg, msg_type)

    def send_goal(self, action, goal=None, on_feedback=None, timeout=600.0):
        """Run an action to completion; returns {"status", "result"}. A timeout or Ctrl-C cancels the goal."""
        return self._ws.send_goal(action, goal, on_feedback=on_feedback,
                                  timeout=timeout)

    def start_goal(self, action, goal=None, on_feedback=None):
        """Start an action; returns a Goal handle (.feedback, .done(), .wait(), .cancel())."""
        return self._ws.start_goal(action, goal, on_feedback=on_feedback)

    def health(self):
        return self._request("GET", "/api/v1/health")

    def status(self):
        return self._request("GET", "/api/v1/status")

    def interfaces(self):
        return self._request("GET", "/api/v1/interfaces")

    def telemetry(self, topic):
        """Latest cached message of a state topic (from /api/v1/status)."""
        entry = self.status()["telemetry"].get(topic)
        return entry["msg"] if entry else None

    def instruments(self):
        """{name: service} for every InstrumentCall service, e.g. {"awg": "awg/call"}."""
        out = {}
        for full, spec in self.interfaces().get("services", {}).items():
            if not str((spec or {}).get("type", "")).endswith("/InstrumentCall"):
                continue
            rel = full[len("/scopio/"):] if full.startswith("/scopio/") else full.lstrip("/")
            if rel.endswith("/call"):
                out[rel[:-len("/call")]] = rel
        return out

    def instrument(self, name):
        """The driver handle of any instrument node, by name ("awg", "galvo", "temperature", ...)."""
        known = {"awg": self.galvo, "galvo": self.galvo, "temperature": self.temperature}
        return known.get(name) or _InstrumentCall(self, service=f"{name}/call")

    def stream_frames(self, chunk_size=16384, stall_timeout=15.0):
        """Generator of JPEG frames from the live stream; raises after stall_timeout s without data."""
        url = f"{self.base_url}/api/v1/stream.mjpg"
        try:
            r = self._http.get(url, stream=True,
                               timeout=(self.timeout, stall_timeout))
        except requests.RequestException as exc:
            raise ScopioError(f"cannot open camera stream: {exc}")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:
                detail = None
            r.close()          # a streamed error response still holds a connection
            raise ScopioError(f"camera stream -> {r.status_code}"
                              + (f": {detail}" if detail else ""),
                              status=r.status_code)
        return iter_jpegs(r, chunk_size=chunk_size)

    def close(self):
        self._ws.close()
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ------------------------------------------------------------- namespaces
class _Stage:
    """The Sangaboard stage, in open-loop steps from where the stage node started."""

    def __init__(self, scope):
        self._s = scope

    def jog(self, dx=0, dy=0, dz=0):
        """Relative move in steps; returns the new position once stopped. Raises if refused."""
        return _checked(self._s.call_service(
            "stage/jog", {"dx": int(dx), "dy": int(dy), "dz": int(dz)}), "stage/jog")

    def move_abs(self, x, y, z):
        """Absolute move in steps; returns once stopped, with the position."""
        return _checked(self._s.call_service(
            "stage/move_abs", {"x": int(x), "y": int(y), "z": int(z)}), "stage/move_abs")

    def position(self):
        return self._s.telemetry("stage/position")

    def move_path(self, points, settle_s=0.0, on_feedback=None, timeout=3600.0):
        """points: [{'x':..,'y':..,'z':..}, ...] visited in order."""
        return self._s.send_goal("stage/move_path",
                                 {"points": points, "settle_s": settle_s},
                                 on_feedback=on_feedback, timeout=timeout)

    def scan_region(self, x_min, x_max, y_min, y_max, step, settle_s=0.0,
                    on_feedback=None, timeout=3600.0):
        return self._s.send_goal("scan_region",
                                 {"x_min": x_min, "x_max": x_max,
                                  "y_min": y_min, "y_max": y_max,
                                  "step": step, "settle_s": settle_s},
                                 on_feedback=on_feedback, timeout=timeout)


class _Camera:
    """Camera controls via the gateway's HTTP endpoints; autofocus via the ROS action."""

    def __init__(self, scope):
        self._s = scope

    def get_controls(self):
        return self._s._request("GET", "/api/v1/camera/controls")

    def set_controls(self, **controls):
        """Partial update of the camera controls; only the fields passed change."""
        return self._s._request("POST", "/api/v1/camera/controls",
                                json_body=controls)

    def set_framerate(self, fps):
        return self.set_controls(framerate=float(fps))

    def set_mode(self, mode):
        """Switch to 'detail' (full field) or 'fast' (highest fps, cropped); this changes um/px."""
        return self._s._request("POST", "/api/v1/camera/mode",
                                json_body={"mode": mode},
                                timeout=self._s.timeout + 10.0)

    def white_balance(self):
        """One-shot AWB; blocks ~1.5 s while the camera converges."""
        return self._s._request("POST", "/api/v1/camera/white_balance",
                                timeout=self._s.timeout + 10.0)

    def calibrate(self):
        """Capture a blank field and apply lens shading and white balance."""
        return self._s._request("POST", "/api/v1/camera/calibrate", timeout=35.0)

    def focus_metric(self):
        return self._s._request("GET", "/api/v1/camera/focus")

    def state(self):
        return self._s.telemetry("camera/state")

    def snapshot(self, discard=0):
        """One fresh JPEG frame, after skipping `discard` more (e.g. one exposed during a move)."""
        frames = self._s.stream_frames()
        try:
            for i, jpeg in enumerate(frames):
                if i >= discard:
                    return jpeg
        finally:
            frames.close()
        raise ScopioError("camera stream ended before a frame arrived")

    def autofocus(self, z_range=2000, steps=15, settle_s=0.2,
                  on_feedback=None, timeout=600.0):
        return self._s.send_goal("camera/autofocus",
                                 {"z_range": int(z_range), "steps": int(steps),
                                  "settle_s": float(settle_s)},
                                 on_feedback=on_feedback, timeout=timeout)


class _InstrumentCall:
    """A node that exposes a whole driver class over one InstrumentCall service."""

    SERVICE = None      # e.g. "temperature/call"

    def __init__(self, scope, service=None):
        self._s = scope
        if service:
            self.SERVICE = service

    def call(self, method, *args, timeout=None, **kwargs):
        """Call any driver method: call("sine", 2, freq=1000, amp=2.0). Raises on failure."""
        resp = self._s.call_service(self.SERVICE, {
            "method": method,
            "args": json.dumps(list(args)) if args else "",
            "kwargs": json.dumps(kwargs) if kwargs else "",
        }, timeout=timeout)
        if not resp.get("success", False):
            raise ScopioError(f"{self.SERVICE} {method}: {resp.get('error')}",
                              payload=resp)
        try:
            return json.loads(resp.get("result") or "null")
        except ValueError:
            return resp.get("result")

    def methods(self):
        """Every driver method, [{name, signature, doc}]; answers while the hardware is offline."""
        return self.call("list_methods")

    def connected(self):
        return bool(self.call("connected"))

    def reconnect(self):
        return bool(self.call("reconnect"))

    def status(self):
        """This instrument's cached status topic (<name>/status), or None."""
        return self._s.telemetry(self.SERVICE.rsplit("/", 1)[0] + "/status")


class _Galvo(_InstrumentCall):
    """The DG1022Z driving the galvo mirrors: CH1 = X, CH2 = Y, in volts of deflection from offsets()."""

    SERVICE = "awg/call"
    # Settle times: untuned guesses -- measure them on the rig.
    AXIS_SETTLE_S = 0.2       # after each single-axis move
    RANGE_V = 2.0             # connector volts; one output range inside +/- this
    RANGE_SETTLE_S = 0.5      # after a move that crossed +/- RANGE_V

    def move_xy(self, x=None, y=None, axis_settle_s=None, range_settle_s=None):
        """Move one axis at a time, only those that change; waits longer after crossing +/-RANGE_V at the connector."""
        axis_wait = self.AXIS_SETTLE_S if axis_settle_s is None else float(axis_settle_s)
        range_wait = self.RANGE_SETTLE_S if range_settle_s is None else float(range_settle_s)
        pos = self.call("position")
        offsets = self.call("offsets")
        moved, switched, waited = [], [], 0.0
        for axis, channel, target in (("x", 1, x), ("y", 2, y)):
            if target is None:
                continue
            target = float(target)
            if abs(target - float(pos[axis])) < 1e-6:
                continue
            before = float(pos[axis]) + float(offsets[axis])
            after = target + float(offsets[axis])
            crossed = (abs(before) <= self.RANGE_V) != (abs(after) <= self.RANGE_V)
            pos = self.call("update", channel, target)
            wait = range_wait if crossed else axis_wait
            time.sleep(wait)
            waited += wait
            moved.append(axis)
            if crossed:
                switched.append(axis)
        return {"x": pos["x"], "y": pos["y"], "moved": moved,
                "range_switched": switched, "waited_s": round(waited, 3)}

    def _scpi(self, service, command):
        resp = self._s.call_service(service, {"command": command})
        if not resp.get("success", False):
            raise ScopioError(f"{service} {command!r}: {resp.get('error')}",
                              payload=resp)
        return resp

    def write(self, command):
        """Send one raw SCPI command to the AWG. Raises on failure."""
        self._scpi("awg/write", command)

    def write_all(self, commands):
        """Send a list of SCPI commands in order (stops at the first failure)."""
        for cmd in commands:
            self.write(cmd)

    def query(self, command):
        """Send one SCPI query and return the instrument's reply string."""
        return self._scpi("awg/query", command)["response"]


class _Temperature(_InstrumentCall):
    """The TC10 LAB temperature controller; status() is the cheap cached read."""

    SERVICE = "temperature/call"

    def temperature(self):
        """Control-sensor reading, live from the instrument."""
        return self.call("temperature")

    def setpoint(self, celsius=None):
        """Read the setpoint, or set it when `celsius` is given."""
        if celsius is None:
            return self.call("get_setpoint")
        return self.call("set_setpoint", float(celsius))

    def output(self, on=None):
        """Read or switch the TEC output (nothing heats/cools while it's off)."""
        if on is None:
            return self.call("output_enabled")
        return self.call("output", bool(on))


class _Laser:
    """The laser relay. is_on() is None when unknown -- treat that as ON; set() raises if refused."""

    def __init__(self, scope):
        self._s = scope

    def is_on(self):
        state = self._s.telemetry("relay/state")
        return None if state is None else bool(state.get("data", False))

    def set(self, on):
        return _checked(self._s.call_service("relay/set", {"data": bool(on)}),
                        f"laser relay {'ON' if on else 'OFF'}")

    def on(self):
        return self.set(True)

    def off(self):
        return self.set(False)


def convert_um_per_px(um_per_px, measured_width, measured_window, width, window):
    """Carry a scale to another sensor mode by window/width (not width alone); missing geometry returns it unchanged."""
    have = all(v and v > 0 for v in (measured_width, measured_window, width, window))
    if not have:
        return um_per_px
    return um_per_px * (window / float(width)) / (measured_window / float(measured_width))


class _Calibration:
    FIELDS = ("um_per_px", "um_per_px_width", "um_per_px_window",
              "steps_per_um_x", "steps_per_um_y", "steps_per_um_z")

    def __init__(self, scope):
        self._s = scope

    def get(self):
        return self._s.telemetry("calibration")

    def um_per_px(self, width=None, window=None):
        """The scale converted to this frame width/window (omit them: unconverted), or None if uncalibrated."""
        cal = self.get() or {}
        if not cal.get("has_um_per_px"):
            return None
        return convert_um_per_px(float(cal["um_per_px"]),
                                 int(cal.get("um_per_px_width") or 0),
                                 int(cal.get("um_per_px_window") or 0),
                                 width, window)

    def um_per_px_now(self):
        """The image scale for the sensor mode running now, or None if uncalibrated."""
        controls = self._s.camera.get_controls()
        return self.um_per_px(controls.get("width"), controls.get("window"))

    def set(self, **values):
        """Partial update; send um_per_px_width and um_per_px_window with any um_per_px."""
        body = {f: values.get(f) for f in self.FIELDS}
        unknown = set(values) - set(self.FIELDS)
        if unknown:
            raise ScopioError(f"unknown calibration fields: {sorted(unknown)}")
        # int fields: no NaN sentinel, and 0 already means "leave unchanged".
        for f in ("um_per_px_width", "um_per_px_window"):
            body[f] = int(values.get(f) or 0)
        return _checked(self._s.call_service("calibration/set", body), "calibration/set")
