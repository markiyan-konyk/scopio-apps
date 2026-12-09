#!/usr/bin/env python3
"""Offline tests of the UI: recorder, routes, auth and page assembly; no microscope needed."""

import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("SCOPIO_API_KEY", "offline-test")
import run_ui  # noqa: E402


def _feed(frames, gap=0.01):
    """Push `frames` distinct JPEGs through the same path the ingest loop uses."""
    jpeg = _jpeg()
    for _ in range(frames):
        run_ui._ingest(jpeg)
        time.sleep(gap)


def _jpeg():
    import cv2
    import numpy as np
    ok, buf = cv2.imencode(".jpg", np.full((48, 64, 3), 120, np.uint8))
    assert ok
    return buf.tobytes()


def test_one_written_frame_per_ingested_frame():
    """The clip's frame count is its timebase: one written frame per ingested frame."""
    import cv2

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "recording_1_10fps_5s.mp4")
        run_ui._rec["stop"].clear()
        with run_ui.state.lock:
            run_ui.state.jpeg = None        # start from an empty stream
        # Declared 10 fps, frames arriving at 50: all 12 must be written, once each.
        writer = threading.Thread(target=run_ui._record_loop, args=(path, 10, 5.0))
        writer.start()
        time.sleep(0.15)                    # let the writer reach its poll loop
        _feed(12, gap=0.02)
        time.sleep(0.2)
        run_ui._rec["stop"].set()
        writer.join(timeout=10)

        saved = [f for f in os.listdir(tmp) if f.endswith(".mp4")]
        assert len(saved) == 1, saved
        cap = cv2.VideoCapture(os.path.join(tmp, saved[0]))
        written = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
        assert written == 12, f"12 frames in, {written} frames out"
        # ...and the name carries the length it really ran, not the requested one.
        assert saved[0] != "recording_1_10fps_5s.mp4", saved[0]


def test_a_burst_faster_than_the_writer_loses_nothing():
    """A burst faster than decode+encode, even while the writer opens, loses no frame."""
    import cv2

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "recording_1_30fps_5s.mp4")
        run_ui._rec["stop"].clear()
        writer = threading.Thread(target=run_ui._record_loop, args=(path, 30, 5.0))
        writer.start()
        time.sleep(0.1)
        _feed(60, gap=0)                    # one burst, no pacing at all
        run_ui._rec["stop"].set()
        writer.join(timeout=10)

        saved = [f for f in os.listdir(tmp) if f.endswith(".mp4")]
        cap = cv2.VideoCapture(os.path.join(tmp, saved[0]))
        written = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
        assert written == 60, f"60 frames in, {written} frames out"
        assert run_ui.state.rec_queue is None, "queue must be released"


def test_a_second_recording_cannot_start_over_the_first():
    """A quick stop-then-start must not run two writers over one recording."""
    app = run_ui.app.test_client()
    with app.session_transaction() as s:
        s["authed"] = True

    with tempfile.TemporaryDirectory() as tmp:
        run_ui.recordings_dir = tmp
        with run_ui.state.lock:
            run_ui.state.jpeg = _jpeg()
            run_ui.state.jpeg_seq += 1
        run_ui.record_duration = None

        assert app.post("/start_recording").status_code == 200
        assert app.post("/start_recording").status_code == 409, "flag interlock"
        time.sleep(0.1)          # writer installs its queue
        _feed(3)
        app.post("/stop_recording")
        # Immediately, before the writer thread has necessarily finished.
        assert app.post("/start_recording").status_code == 200
        assert run_ui._rec["thread"].is_alive()
        time.sleep(0.1)
        _feed(3)
        app.post("/stop_recording")
        run_ui._rec["thread"].join(timeout=10)
        assert run_ui._rec["active"] is False
        assert len([f for f in os.listdir(tmp) if f.endswith(".mp4")]) == 2


def test_each_jog_button_pans_the_way_it_is_labelled():
    """Each jog button pans the way it is labelled (on this rig +x pans the picture left, +y up)."""
    picture = {(1, 0): "left", (-1, 0): "right", (0, 1): "up", (0, -1): "down"}
    steps = {"x": 40, "y": 40, "z": 40}
    for button in ("up", "down", "left", "right"):
        dx, dy, dz = run_ui.dir_delta(button, steps)
        assert dz == 0, f"{button} must not touch focus"
        moved = picture[(0 if not dx else dx // abs(dx), 0 if not dy else dy // abs(dy))]
        assert moved == button, f"pressing {button} pans {moved}"
    # Focus is the other axis entirely, and is not part of the rotation.
    assert run_ui.dir_delta("page_up", steps) == (0, 0, 40)
    assert run_ui.dir_delta("page_down", steps) == (0, 0, -40)
    assert run_ui.dir_delta("sideways", steps) is None


def test_the_recording_folder_is_validated():
    app = run_ui.app.test_client()
    with app.session_transaction() as s:
        s["authed"] = True

    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "new", "nested")
        r = app.post("/recordings/dir", json={"path": target})
        assert r.status_code == 200 and os.path.isdir(target)
        assert r.get_json()["path"] == target
        assert app.post("/recordings/dir", json={"path": ""}).status_code == 400
        # A path that cannot be created is refused, and the old one is kept.
        bad = os.path.join(tmp, "file")
        open(bad, "w").close()
        assert app.post("/recordings/dir", json={"path": bad}).status_code == 400
        assert run_ui.recordings_dir == target


def test_a_screenshot_lands_in_the_clip_folder():
    """The browser's JPEG lands in the clip folder, never overwriting, and non-JPEGs are refused."""
    app = run_ui.app.test_client()
    with app.session_transaction() as s:
        s["authed"] = True

    with tempfile.TemporaryDirectory() as tmp:
        run_ui.recordings_dir = tmp
        shot = app.post("/screenshot", data=_jpeg(), content_type="image/jpeg")
        assert shot.status_code == 200
        name = shot.get_json()["filename"]
        assert name.endswith(".jpg") and os.path.exists(os.path.join(tmp, name))
        # Two in the same second must not overwrite each other.
        second = app.post("/screenshot", data=_jpeg(), content_type="image/jpeg")
        assert second.get_json()["filename"] != name
        assert len(os.listdir(tmp)) == 2
        # Anything that is not a JPEG is refused rather than written.
        assert app.post("/screenshot", data=b"<html>",
                        content_type="image/jpeg").status_code == 400


def test_a_scale_is_refused_without_the_geometry_it_was_measured_in():
    """A scale without both the frame width and the sensor window is refused."""
    app = run_ui.app.test_client()
    with app.session_transaction() as s:
        s["authed"] = True
    body = {"pixels": 320, "micrometres": 100}
    for missing in [body,
                    {**body, "width": 1640},                  # no window
                    {**body, "window": 3280},                 # no width
                    {**body, "width": 0, "window": 3280},
                    {**body, "width": 1640, "window": 0},
                    {"width": 1640, "window": 3280}]:         # no measurement
        assert app.post("/set_calibration", json=missing).status_code == 400, missing


def _authed_client():
    app = run_ui.app.test_client()
    with app.session_transaction() as s:
        s["authed"] = True
    return app


def test_an_expired_session_is_a_401_the_page_can_act_on():
    """Without a session the page redirects, but every fetched route answers 401."""
    app = run_ui.app.test_client()                    # not logged in
    assert app.get("/").status_code == 302, "the page itself still redirects"
    for path in ("/status", "/telemetry", "/galvo/status", "/video_feed"):
        r = app.get(path)
        assert r.status_code == 401, (path, r.status_code)
        assert "expired" in r.get_json()["error"]


def test_polarizer_commands_use_the_gateway_and_return_measured_position(monkeypatch):
    commands = []
    position = {"success": True, "adc_counts": 4200, "calibrated_deg": 55.2,
                "zeroed": True, "angle_deg": -2.4}

    def call_service(path, body, timeout):
        commands.append((path, body, timeout))
        return position

    monkeypatch.setattr(run_ui, "scope", types.SimpleNamespace(call_service=call_service))
    app = _authed_client()
    url = "/polarizer/control"
    assert app.get(url).get_json() == position
    for command in (
        {"operation": "jog", "angle_deg": -2},
        {"operation": "move", "angle_deg": 45},
        {"operation": "zero", "start_deg": 30, "end_deg": 100},
        {"operation": "jog_steps", "motor_steps": -120},
    ):
        assert app.post(url, json=command).get_json() == position
        assert commands[-1] == ("polarizer/control", command, 120)
    for command in (
        {"operation": "set_reference", "angle_deg": 90},
        {"operation": "clear_references"},
    ):
        assert app.post(url, json=command).get_json() == position
        assert commands[-1] == ("polarizer/control", command, None)
    assert commands[0] == ("polarizer/control", {"operation": "read"}, None)
    assert len(commands) == 7


def test_polarizer_curve_returns_live_or_saved_samples(monkeypatch):
    curve = {"state": "running", "message": "Scanning", "started_at": "2026-12-09T12:00:00+00:00",
             "storage_error": "", "samples": [{"elapsed_s": 1.2, "motor_steps": 240,
                                               "intensity": 25.0, "adc_counts": 12000,
                                               "adc_voltage_v": 1.5, "segment_start": True}]}

    def read_curve(path):
        assert path == "polarizer/curve"
        return curve

    monkeypatch.setattr(run_ui, "scope", types.SimpleNamespace(call_service=read_curve))
    url = "/polarizer/curve"
    assert run_ui.app.test_client().get(url).status_code == 401
    app = _authed_client()
    assert app.get(url).get_json() == curve
    curve.update(state="stopped", message="Calibration stopped")
    assert app.get(url).get_json() == curve


def test_polarizer_can_start_monitor_and_stop_automatic_calibration(monkeypatch):
    calls = []

    def call_service(path, body, timeout):
        calls.append((path, body, timeout))
        return {"success": True, "calibrating": True, "message": "Sweeping"}

    monkeypatch.setattr(run_ui, "scope", types.SimpleNamespace(call_service=call_service))
    app = _authed_client()
    for operation in ("calibrate", "calibration_status", "cancel_calibration"):
        assert app.post("/polarizer/control", json={"operation": operation}).get_json()["calibrating"]
        assert calls[-1] == ("polarizer/control", {"operation": operation}, None)


def test_polarizer_read_preserves_raw_counts_before_calibration(monkeypatch):
    result = {"success": True, "adc_counts": 4200, "calibrated_deg": None,
              "zeroed": False, "message": "Set the measured polarizer calibration to enable motion"}
    scope = types.SimpleNamespace(call_service=lambda *args, **kwargs: result)
    monkeypatch.setattr(run_ui, "scope", scope)
    assert _authed_client().get("/polarizer/control").get_json() == result


def test_polarizer_rejects_invalid_and_unauthenticated_commands(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Invalid command reached the gateway")

    monkeypatch.setattr(run_ui, "scope", types.SimpleNamespace(call_service=unexpected))
    url = "/polarizer/control"
    command = {"operation": "jog", "angle_deg": 2}
    guest = run_ui.app.test_client()
    assert guest.get(url).status_code == 401
    assert guest.post(url, json=command).status_code == 401
    app = _authed_client()
    for body in (
        [],
        {"operation": "read"},
        {"operation": "move"},
        {"operation": "jog", "angle_deg": True},
        {"operation": "jog", "angle_deg": float("nan")},
        {"operation": "jog_steps", "motor_steps": 0},
        {"operation": "jog_steps", "motor_steps": 4097},
        {"operation": "jog_steps", "motor_steps": 1.5},
        {"operation": "set_reference", "angle_deg": True},
        {"operation": "set_reference", "angle_deg": 45},
        {"operation": "zero", "start_deg": 100, "end_deg": 30},
        {"operation": "zero", "start_deg": 0, "end_deg": 181},
        {"operation": "zero", "start_deg": 0, "end_deg": 19},
    ):
        assert app.post(url, json=body).status_code == 400


def test_polarizer_reports_device_refusal_and_missing_service(monkeypatch):
    app = _authed_client()
    url = "/polarizer/control"

    def refuse(*args, **kwargs):
        return {"success": False, "message": "Stage or polarizer is busy"}

    monkeypatch.setattr(run_ui, "scope", types.SimpleNamespace(call_service=refuse))
    response = app.post(url, json={"operation": "jog", "angle_deg": 2})
    assert response.status_code == 422
    assert response.get_json()["error"] == "Stage or polarizer is busy"

    def missing(*args, **kwargs):
        raise run_ui.ScopioError("Service not found", status=404)

    monkeypatch.setattr(run_ui, "scope", types.SimpleNamespace(call_service=missing))
    response = app.get(url)
    assert response.status_code == 404
    assert "unavailable" in response.get_json()["error"]


def test_temperature_program_forwards_steps_and_can_stop():
    from unittest.mock import Mock, patch

    steps = [{"kind": "warm", "target": 24, "rate": 2},
             {"kind": "hold", "target": 24, "duration_s": 30},
             {"kind": "cool", "target": 20, "rate": 1}]
    reply = {"state": "running", "step": 1, "steps": 3, "run_id": "f" * 32}
    temperature = Mock()
    temperature.call.side_effect = [reply, reply, {**reply, "state": "stopped"}]
    with patch.object(run_ui, "scope", types.SimpleNamespace(temperature=temperature)):
        app = _authed_client()
        assert app.post("/temperature/program", json={"units": "C", "steps": steps}).get_json() == reply
        temperature.call.assert_called_once_with("program_start", steps, "C")
        assert app.get("/temperature/program").get_json() == reply
        temperature.call.assert_called_with("program_status")
        assert app.post("/temperature/program/stop").get_json()["state"] == "stopped"
        temperature.call.assert_called_with("program_stop")


def test_temperature_program_rejects_out_of_range_targets_and_nonpositive_rates():
    from unittest.mock import Mock, patch

    temperature = Mock()
    body = {"units": "F", "steps": [{"kind": "warm", "target": 300, "rate": 2}]}
    with patch.object(run_ui, "scope", types.SimpleNamespace(temperature=temperature)):
        app = _authed_client()
        assert app.post("/temperature/program", json=body).status_code == 400
        body["steps"][0].update(target=77, rate=0)
        assert app.post("/temperature/program", json=body).status_code == 400
        assert run_ui.app.test_client().post("/temperature/program/stop").status_code == 401
        temperature.call.assert_not_called()


def test_temperature_status_supplies_current_and_suppresses_stale_samples():
    from unittest.mock import patch

    fresh_state = run_ui.State()
    fresh_state.temp_at = time.monotonic()
    fresh_state.temp = {"connected": True, "temperature": 22.0, "current": -0.5, "units": "C"}
    with patch.object(run_ui, "state", fresh_state):
        app = _authed_client()
        data = app.get("/temperature/status").get_json()
        assert data["current"] == -0.5 and data["sample"] == fresh_state.temp_at
        fresh_state.temp_at -= 20
        data = app.get("/temperature/status").get_json()
        assert data["connected"] is False and data["current"] is None


def test_temperature_recording_download_requires_login_and_valid_id():
    from unittest.mock import Mock, patch

    run_id = "a" * 32
    csv = b"temperature,current_a\r\n24.5,-0.5\r\n"
    temperature = Mock()
    temperature.recording.return_value = csv
    with patch.object(run_ui, "scope", types.SimpleNamespace(temperature=temperature)):
        app = _authed_client()
        assert run_ui.app.test_client().get(f"/temperature/recordings/{run_id}").status_code == 401
        assert app.get("/temperature/recordings/bad-id").status_code == 404
        temperature.recording.assert_not_called()
        response = app.get(f"/temperature/recordings/{run_id}")
        assert response.data == csv
        assert response.mimetype == "text/csv"
        assert f"temperature_{run_id}.csv" in response.headers["Content-Disposition"]
        temperature.recording.assert_called_once_with(run_id)


def test_the_page_ships_the_script_byte_for_byte():
    """The assets are inlined after Jinja renders, so they reach the page byte for byte."""
    page = _authed_client().get("/").get_data(as_text=True)
    assert run_ui._read("app.js") in page
    assert run_ui._read("style.css") in page
    assert 'value="40"' in page, "the template variables still render"


def test_a_zero_length_recording_is_not_an_endless_one():
    app = _authed_client()
    try:
        assert app.post("/set_recording_setting",
                        json={"setting": "duration", "value": 0}).get_json() == {"duration": 1}
        assert app.post("/set_recording_setting",
                        json={"setting": "duration", "value": None}).get_json() == {"duration": None}
        assert app.post("/set_recording_setting",
                        json={"setting": "duration", "value": "x"}).status_code == 400
    finally:
        run_ui.record_duration = 600


class _FakeScope:
    """Just what the galvo and camera-job routes touch."""

    def __init__(self):
        self.moves, self.release = [], threading.Event()
        self.galvo = types.SimpleNamespace(move_xy=self._move_xy)
        self.camera = types.SimpleNamespace(white_balance=self._wb,
                                            autofocus=self._af)

    def _move_xy(self, x=None, y=None):
        self.moves.append((x, y))
        return {"x": x, "y": y, "moved": ["x", "y"], "range_switched": ["y"]}

    def _wb(self):
        self.release.wait(5)
        return {"red_gain": 1.5, "blue_gain": 2.0}

    def _af(self, **kw):
        return {"status": "aborted", "result": {"success": False,
                                                 "message": "stage/jog unavailable"}}


def test_the_galvo_panel_moves_through_the_sequenced_move():
    """The galvo panel goes through the sequenced move_xy, clamped to +/-5 V."""
    fake, real = _FakeScope(), run_ui.scope
    run_ui.scope = fake
    try:
        d = _authed_client().post("/galvo/update", json={"x": 1.0, "y": 9.0}).get_json()
        assert fake.moves == [(1.0, 5.0)], "clamped to the panel's +/-5 V, sent once"
        assert d["range_switched"] == ["y"]
    finally:
        run_ui.scope = real


def test_camera_jobs_run_one_at_a_time_and_report_how_they_ended():
    fake, real = _FakeScope(), run_ui.scope
    run_ui.scope = fake
    app = _authed_client()
    try:
        assert app.post("/white_balance").status_code == 200
        assert app.post("/autofocus").status_code == 409, "second job must wait"
        fake.release.set()
        for _ in range(100):
            last = app.get("/calibration_status").get_json()
            if not last["running"]:
                break
            time.sleep(0.02)
        assert last["last"] == {"label": "White balance", "ok": True,
                                "message": "red 1.50, blue 2.00"}
        # A sweep that FAILED is reported as failed -- it used to say "complete".
        assert app.post("/autofocus").status_code == 200
        for _ in range(100):
            last = app.get("/calibration_status").get_json()
            if not last["running"]:
                break
            time.sleep(0.02)
        assert last["last"]["ok"] is False
        assert "stage/jog unavailable" in last["last"]["message"]
    finally:
        run_ui.scope = real


def test_manual_camera_controls_validate_and_forward_partial_settings():
    from unittest.mock import Mock, patch

    settings = {"exposure": 7000, "analogue_gain": 1.5, "red_gain": 1.8, "blue_gain": 1.2}
    camera = Mock()
    camera.get_controls.return_value = settings
    camera.set_controls.return_value = settings
    app = _authed_client()
    with patch.object(run_ui, "scope", types.SimpleNamespace(camera=camera)):
        assert app.get("/camera/controls").get_json() == settings
        for invalid in ({}, {"exposure": 1.5}, {"analogue_gain": 17},
                        {"red_gain": True}, {"blue_gain": 0}, {"framerate": 30}):
            assert app.post("/camera/controls", json=invalid).status_code == 400
        assert app.post("/camera/controls", json={"exposure": 7000}).status_code == 200
        camera.set_controls.assert_called_once_with(exposure=7000)
        with patch.dict(run_ui._camera_job, running="Full auto-calibration"):
            assert app.post("/camera/controls", json={"exposure": 4000}).status_code == 409
        assert camera.set_controls.call_count == 1


def test_camera_calibration_forwards_auto_and_manual_settings():
    from unittest.mock import Mock, patch

    camera = Mock()
    camera.calibrate.return_value = {
        "exposure": 8000, "analogue_gain": 1.25, "red_gain": 1.2, "blue_gain": 1.5,
    }
    app = _authed_client()
    with patch.object(run_ui, "scope", types.SimpleNamespace(camera=camera)):
        assert app.post("/camera/calibrate", json={"auto_expose": "true"}).status_code == 400
        for options in ({"auto_expose": True}, {"exposure": 7000, "analogue_gain": 2}):
            assert app.post("/camera/calibrate", json=options).status_code == 200
            for _ in range(100):
                status = app.get("/calibration_status").get_json()
                if not status["running"]:
                    break
                time.sleep(0.01)
            assert not status["running"] and status["last"]["ok"]
        assert camera.calibrate.call_args_list[0].kwargs == {"auto_expose": True}
        assert camera.calibrate.call_args_list[1].kwargs == {
            "auto_expose": False, "exposure": 7000, "analogue_gain": 2,
        }


def test_auto_calibration_reports_an_outdated_camera_or_gateway():
    from unittest.mock import Mock, patch

    camera = Mock()
    camera.calibrate.return_value = {"red_gain": 1.2, "blue_gain": 1.5}
    app = _authed_client()
    with patch.object(run_ui, "scope", types.SimpleNamespace(camera=camera)):
        assert app.post("/camera/calibrate", json={"auto_expose": True}).status_code == 200
        for _ in range(100):
            status = app.get("/calibration_status").get_json()
            if not status["running"]:
                break
            time.sleep(0.01)
        assert not status["running"]
        assert status["last"]["ok"] is False
        assert "Update and rebuild both the camera and gateway" in status["last"]["message"]


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"  ok  {name}")
    print("\nall good")


if __name__ == "__main__":
    main()
