"""Where frames come from. Every feed hands (frame, clock time) to the Scene.

  sim      BeadSim + FrameSynth on a thread at camera.fps, in real time. The
           beam it feels is the Controller's timeline, so the sample reacts
           to exactly what was commanded (and the real AWG, if attached, got
           the same commands at the same moment).
  gateway  the Pi's MJPEG stream through scopio_client, stamped on arrival.
  file     a recorded video, looped -- for checking detection and bead
           selection on real footage. Nothing reacts to the beam.
"""

import os
import threading
import time

import cv2
import numpy as np

from .physics import BeadSim
from .synth import FrameSynth


class _Feed:
    name = "?"

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self.error = ""
        self.frames = 0

    def start(self):
        self._thread = threading.Thread(target=self._guard, name=f"feed-{self.name}", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _guard(self):
        try:
            self._run()
        except Exception as exc:
            self.error = str(exc)
            print(f"[feed {self.name}] {exc}")


class SimFeed(_Feed):
    name = "sim"

    def __init__(self, cfg, ctl, scene, clock, seed=None):
        super().__init__()
        self.cfg, self.ctl, self.scene, self.clock = cfg, ctl, scene, clock
        rng = np.random.default_rng(seed)
        self.sim = BeadSim(cfg, rng)
        self.synth = FrameSynth(cfg.camera.width, cfg.camera.height, rng)
        self._lock = threading.Lock()
        self.lag = 0.0                 # how far behind real time the sim runs (s)

    def respawn(self):
        with self._lock:
            self.sim.spawn()

    def beam_um(self, t):
        um = self.cfg.camera.um_per_px
        x, y = self.ctl.beam_px_at(t)
        return self.ctl.laser_at(t), x * um, y * um

    def _run(self):
        cam = self.cfg.camera
        t_prev = self.clock.now()
        while not self._stop.is_set():
            t = t_prev + 1.0 / cam.fps
            wait = t - self.clock.now()
            if wait > 0:
                time.sleep(wait)
                self.lag = 0.0
            else:
                self.lag = -wait
                if wait < -1.0:          # hopelessly behind (debugger, sleep): jump ahead
                    t = self.clock.now()
            with self._lock:
                self.sim.advance(t_prev, t, self.beam_um)
                members = self.sim.members_um() / cam.um_per_px
                truth = self.sim.truth_px()
            frame = self.synth.render(members)
            # positions are at t; the frame is stamped like a camera: end of exposure
            self.scene.submit(frame, t + cam.exposure_s / 2, truth)
            self.frames += 1
            t_prev = t


class GatewayFeed(_Feed):
    name = "gateway"

    def __init__(self, scope, scene, clock):
        super().__init__()
        self.scope, self.scene, self.clock = scope, scene, clock

    def _run(self):
        while not self._stop.is_set():
            try:
                for jpg in self.scope.stream_frames():
                    t = self.clock.now()
                    frame = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                    if frame is not None:
                        self.scene.submit(frame, t)
                        self.frames += 1
                        self.error = ""
                    if self._stop.is_set():
                        return
            except Exception as exc:          # stream dropped: say so, retry
                self.error = str(exc)
                self._stop.wait(2.0)


class FileFeed(_Feed):
    name = "file"

    def __init__(self, path, scene, clock):
        super().__init__()
        if not path or not os.path.exists(path):
            raise FileNotFoundError(path or "no video file")
        self.path, self.scene, self.clock = path, scene, clock

    def _run(self):
        cap = cv2.VideoCapture(self.path)
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        nxt = time.monotonic()
        while not self._stop.is_set():
            ok, frame = cap.read()
            if not ok:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                continue
            nxt += 1.0 / fps
            time.sleep(max(0.0, nxt - time.monotonic()))
            self.scene.submit(frame, self.clock.now())
            self.frames += 1
        cap.release()


def default_video():
    from .config import REPO
    p = os.path.join(REPO, "viscosity", "videos", "rec1.mp4")
    return p if os.path.exists(p) else None
