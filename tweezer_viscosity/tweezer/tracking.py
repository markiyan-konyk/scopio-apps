"""Finding beads: trackpy on every frame, plus the rules for which beads are good.

Two trackers produce the same Feature records:
  * trackpy -- tp.locate on one colour channel, linked frame to frame with
    trackpy's streaming Linker. During a measurement it only looks inside a
    small box around the trap (ROI), which takes ~2 ms instead of ~30 ms.
  * truth   -- the simulator's own positions plus a little noise. Only for the
    simulated feed; it takes detection out of the loop when you are testing
    the physics or the analysis.

`separation` is half the diameter on purpose: with trackpy's default (the
diameter) two touching beads come back as ONE ordinary-looking feature and a
clump passes as a single. At half, each member is its own feature, and the
crowding rule rejects them.
"""

import math
import threading
import time
import warnings
from collections import namedtuple

import numpy as np
import trackpy as tp
from trackpy.linking import Linker

warnings.filterwarnings("ignore", message="No maxima survived", category=UserWarning)
tp.quiet()

Feature = namedtuple("Feature", "x y mass size ecc pid")


def detect_trackpy(frame_bgr, tcfg, roi=None):
    """Features in one frame. roi = (cx, cy, half) restricts the search to a box."""
    plane = frame_bgr[:, :, int(tcfg.channel)]
    ox = oy = 0
    if roi is not None:
        cx, cy, half = roi
        h, w = plane.shape
        x0, x1 = max(int(cx - half), 0), min(int(cx + half), w)
        y0, y1 = max(int(cy - half), 0), min(int(cy + half), h)
        if x1 - x0 < tcfg.diameter * 2 or y1 - y0 < tcfg.diameter * 2:
            return []
        plane, ox, oy = plane[y0:y1, x0:x1], x0, y0
    diameter = int(tcfg.diameter) | 1                      # trackpy wants it odd
    df = tp.locate(plane, diameter, minmass=float(tcfg.minmass),
                   separation=max(3.0, diameter / 2.0))
    return [Feature(float(r.x) + ox, float(r.y) + oy, float(r.mass), float(r.size),
                    float(r.ecc), -1)
            for r in df.itertuples()]


def detect_truth(truth, tcfg, rng, width, height, roi=None):
    """Feature records from the simulator's bodies (x_px, y_px, n_members)."""
    out = []
    noise = float(tcfg.truth_noise_px)
    for i, (x, y, n) in enumerate(truth):
        if not (0 <= x < width and 0 <= y < height):
            continue
        if roi is not None and (abs(x - roi[0]) > roi[2] or abs(y - roi[1]) > roi[2]):
            continue
        out.append(Feature(x + rng.normal(0, noise), y + rng.normal(0, noise),
                           1340.0 * n, 2.0 * math.sqrt(n), 0.07 if n == 1 else 0.5, i))
    return out


# =============================================================================
#  Which beads are worth measuring
# =============================================================================

def classify(features, cfg, reach):
    """Label every feature: 'ok', 'clump', 'crowded', 'edge' or 'reach'.

    clump   : mass / size / eccentricity well above the typical bead (a blob
              trackpy saw as one feature)
    crowded : another feature closer than min_separation_px -- the trap would
              pull both, and touching members of a clump land here too
    edge    : too near the image border to track through a measurement
    reach   : outside what the galvo can address within its voltage range
    `reach(x, y) -> bool` comes from the controller.
    """
    s, cam = cfg.select, cfg.camera
    if not features:
        return []
    mass = np.median([f.mass for f in features])
    size = np.median([f.size for f in features])
    xy = np.array([(f.x, f.y) for f in features])
    out = []
    for i, f in enumerate(features):
        d = np.hypot(xy[:, 0] - f.x, xy[:, 1] - f.y)
        d[i] = np.inf
        if (f.mass > (1 + s.mass_tolerance) * mass or f.size > (1 + s.size_tolerance) * size
                or f.ecc > s.max_ecc):
            status = "clump"
        elif d.min() < s.min_separation_px:
            status = "crowded"
        elif not (s.edge_margin_px <= f.x <= cam.width - s.edge_margin_px
                  and s.edge_margin_px <= f.y <= cam.height - s.edge_margin_px):
            status = "edge"
        elif not reach(f.x, f.y):
            status = "reach"
        else:
            status = "ok"
        out.append((f, status))
    return out


def plan_order(points, start):
    """Visit order for the good beads: greedy nearest neighbour in Manhattan
    distance -- the galvo moves one axis at a time, so that is the real cost."""
    todo, order, cur = list(points), [], start
    while todo:
        j = min(range(len(todo)),
                key=lambda i: abs(todo[i][0] - cur[0]) + abs(todo[i][1] - cur[1]))
        cur = todo.pop(j)
        order.append(cur)
    return order


def nearest(features, x, y, radius):
    best, bd = None, radius
    for f in features:
        d = math.hypot(f.x - x, f.y - y)
        if d <= bd:
            best, bd = f, d
    return best


# =============================================================================
#  Scene: the tracking thread every frame goes through
# =============================================================================

class Scene:
    """Takes frames from whichever feed is active, runs the tracker on the
    newest one, and keeps what the rest of the app reads: the latest frame,
    the latest features, and -- while a measurement records -- the trace of
    the bead nearest the trap.

    Thread-safe: feeds call submit(), the routine reads features and records,
    the UI reads everything.
    """

    def __init__(self, cfg, clock):
        self.cfg, self.clock = cfg, clock
        self.mode = "trackpy"                 # or "truth"
        self.rng = np.random.default_rng()
        self._cv = threading.Condition()
        self._pending = None                  # newest (frame, t, truth) not yet tracked
        self.frame = None
        self.frame_t = -math.inf
        self.features = []
        self.features_t = -math.inf
        self.track_ms = 0.0
        self.dropped = 0
        self._roi = None
        self._rec = None
        self._linker = None
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="tracker", daemon=True)
        self._thread.start()

    # --- input ------------------------------------------------------------
    def submit(self, frame, t, truth=None):
        with self._cv:
            if self._pending is not None:
                self.dropped += 1
            self._pending = (frame, t, truth)
            self.frame, self.frame_t = frame, t
            self._cv.notify()

    def reset(self):
        """A new feed: forget links and old features."""
        with self._cv:
            self._linker = None
            self.features, self.features_t = [], -math.inf
            self.frame, self.frame_t = None, -math.inf

    def stop(self):
        with self._cv:
            self._stop = True
            self._cv.notify()

    # --- ROI + recording (used by the routine) -----------------------------
    def set_roi(self, cx, cy):
        with self._cv:
            self._roi = (cx, cy, float(self.cfg.tracking.roi_px))
            self._linker = None

    def clear_roi(self):
        with self._cv:
            self._roi = None
            self._linker = None

    @property
    def roi(self):
        return self._roi

    def start_recording(self, anchor, radius):
        """From now on, every tracked frame appends the feature nearest `anchor`
        (within `radius` px): (t, x, y, n_features_within_radius)."""
        with self._cv:
            self._rec = {"anchor": anchor, "radius": radius, "rows": []}

    def stop_recording(self):
        with self._cv:
            rec, self._rec = self._rec, None
        rows = np.array(rec["rows"] if rec else [], float).reshape(-1, 4)
        return {"t": rows[:, 0], "x": rows[:, 1], "y": rows[:, 2], "crowd": rows[:, 3]}

    def fresh_features(self, after, timeout=2.0):
        """Features from a frame stamped after `after` (clock time). Blocks up to
        `timeout`; returns None if no such frame came."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while self.features_t <= after:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cv.wait(left)
            return list(self.features)

    # --- the thread -------------------------------------------------------
    def _run(self):
        while True:
            with self._cv:
                while self._pending is None and not self._stop:
                    self._cv.wait(0.5)
                if self._stop:
                    return
                frame, t, truth = self._pending
                self._pending = None
                roi, mode = self._roi, self.mode
            t0 = time.perf_counter()
            cam = self.cfg.camera
            if mode == "truth" and truth is not None:
                feats = detect_truth(truth, self.cfg.tracking, self.rng, cam.width, cam.height, roi)
            else:
                try:
                    feats = detect_trackpy(frame, self.cfg.tracking, roi)
                except Exception as exc:          # one bad frame must not kill tracking
                    print(f"[tracker] {exc}")
                    feats = []
            if roi is None and feats:
                feats = self._link(feats, t)
            ms = (time.perf_counter() - t0) * 1e3
            with self._cv:
                self.features, self.features_t = feats, t
                self.track_ms = 0.8 * self.track_ms + 0.2 * ms
                rec = self._rec
                if rec is not None:
                    ax, ay = rec["anchor"]
                    near = [f for f in feats if math.hypot(f.x - ax, f.y - ay) <= rec["radius"]]
                    f = nearest(near, ax, ay, rec["radius"])
                    if f is not None:
                        rec["rows"].append((t, f.x, f.y, len(near)))
                self._cv.notify_all()

    def _link(self, feats, t):
        coords = np.array([(f.x, f.y) for f in feats])
        tc = self.cfg.tracking
        try:
            if self._linker is None:
                self._linker = Linker(float(tc.search_range), memory=int(tc.memory))
                self._linker.init_level(coords, t)
            else:
                self._linker.next_level(coords, t)
            ids = self._linker.particle_ids
        except Exception:                          # linker gave up (subnet too big): restart it
            self._linker = None
            return feats
        return [f._replace(pid=int(i)) for f, i in zip(feats, ids)]
