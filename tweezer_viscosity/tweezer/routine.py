"""The measurement program -- the part that becomes the real external program.

Plain blocking code, run on a worker thread, talking only to the Controller
(beam) and the Scene (tracked beads). It cannot tell a simulated feed from the
real one, or a visualization-only beam from the real AWG, which is the point.

One bead:
    laser OFF, jump the galvo onto the bead (one axis at a time), look again
    (it diffused during the jump) and correct, laser ON, wait for the capture,
    check it is alone in the trap -> hold still (equipartition) -> sine on one
    axis -> ramp the sine down to DC (the bead slows with the beam) -> settle ->
    laser OFF (release) -> analyze.

All of them: survey with the laser off, keep the beads that are alone and not
clumps, measure the nearest, survey again (beads wander), repeat.
"""

import math
import os
import time

import numpy as np

from .analysis import Measurement, analyze, summarize
from .physics import GaussianTrap, carry_speed, design_drive, drag
from .tracking import classify, nearest, plan_order


class BeadFailed(Exception):
    """This bead cannot be measured; skip to the next one."""


class Routine:
    def __init__(self, ctl, scene, cfg, log, on_result, true_eta=lambda: float("nan")):
        self.ctl, self.scene, self.cfg, self.log = ctl, scene, cfg, log
        self.on_result = on_result
        self.true_eta = true_eta
        self.status = "idle"
        self.targets = []              # planned bead positions (overlay)
        self.design = None

    # --- derived numbers --------------------------------------------------
    def trap(self):
        return GaussianTrap.from_cfg(self.cfg)

    def gammas(self):
        a, h = self.cfg.bead.radius_um, self.cfg.fluid.wall_height_um
        m = self.cfg.measure
        return drag(m.eta_guess_Pa_s, a, h), drag(m.eta_max_Pa_s, a, h)

    def drive(self):
        m, cam = self.cfg.measure, self.cfg.camera
        g_guess, g_max = self.gammas()
        return design_drive(self.trap(), m.axis, g_guess, g_max, cam.fps,
                            m.min_frames_per_cycle, m.safety,
                            freq=m.freq_hz, amp=m.amplitude_um)

    def waist_px(self):
        t = self.trap()
        return max(t.wx, t.wy) / self.cfg.camera.um_per_px

    # --- building blocks (the UI calls these directly too) -----------------
    def _fresh(self, timeout=2.0):
        feats = self.scene.fresh_features(self.ctl.clock.now(), timeout)
        if feats is None:
            raise BeadFailed("no frames from the feed")
        return feats

    def grab(self, x, y):
        """Trap the bead at/near image point (x, y). Returns its feature."""
        ctl = self.ctl
        w_px = self.waist_px()
        self.status = "grab: laser off"
        ctl.laser(False)
        target = (x, y)
        f = nearest(self._fresh(), x, y, 15.0)
        if f is not None:
            target = (f.x, f.y)
        for attempt in range(4):
            if not ctl.in_reach(*target):
                raise BeadFailed("out of galvo range")
            self.status = f"grab: jump ({attempt + 1})"
            ctl.jump_px(*target)
            f = nearest(self._fresh(), target[0], target[1], 4 * w_px + 6)
            if f is None:
                raise BeadFailed("bead lost during the jump")
            if math.hypot(f.x - target[0], f.y - target[1]) <= 0.5 * w_px:
                break
            target = (f.x, f.y)                  # it diffused: chase it once more
        self.status = "grab: laser on"
        ctl.laser(True)
        ctl.sleep(self.cfg.measure.capture_s)
        return self.check_trapped()

    def check_trapped(self):
        """The bead in the trap, verified: within the waist of the beam and
        alone (nothing else within min_separation_px)."""
        bx, by = self.ctl.beam_px()
        w_px = self.waist_px()
        feats = self._fresh()
        f = nearest(feats, bx, by, 1.5 * w_px + 2)
        if f is None:
            raise BeadFailed("not captured")
        crowd = [g for g in feats
                 if math.hypot(g.x - bx, g.y - by) < self.cfg.select.min_separation_px]
        if len(crowd) > 1:
            raise BeadFailed(f"{len(crowd) - 1} other bead(s) near the trap")
        return f

    def carry(self, x, y):
        """Drag the held bead to (x, y) at the Gaussian's safe speed."""
        _, g_max = self.gammas()
        um = self.cfg.camera.um_per_px
        trap = self.trap()
        v = carry_speed(trap, g_max, self.cfg.measure.safety) / um        # px/s
        step = 0.25 * min(trap.wx, trap.wy) / um                          # px per write
        self.status = f"carry at {v * um:.1f} um/s"
        self.ctl.carry_px(x, y, v, step)

    def measure_trapped(self):
        """Hold, drive, ramp down, settle, analyze. Assumes a bead is trapped."""
        ctl, scene, cfg = self.ctl, self.scene, self.cfg
        m, cam, g = cfg.measure, cfg.camera, cfg.galvo
        bead = self.check_trapped()
        cx, cy = ctl.beam_px()
        scene.set_roi(cx, cy)
        radius = 2.5 * self.waist_px() + 4
        ch = 1 if m.axis == "x" else 2
        ppv = g.px_per_volt_x if ch == 1 else g.px_per_volt_y
        try:
            self.status = f"hold {m.hold_s:.1f}s"
            scene.start_recording((cx, cy), radius)
            ctl.sleep(m.hold_s)
            hold = scene.stop_recording()

            d = self.design = self.drive()
            amp_v = d["amp_um"] / cam.um_per_px / abs(ppv)
            self.status = f"drive {d['freq']:.2f} Hz, {d['amp_um']:.3f} um, {m.cycles} cycles"
            scene.start_recording((cx, cy), radius)
            t_ref = ctl.sine(ch, d["freq"], amp_v)
            ctl.sleep(m.cycles / d["freq"])
            drive = scene.stop_recording()
            self.status = "ramp down"
            ctl.ramp_down(ch, m.rampdown_steps, m.rampdown_s)
            ctl.sleep(m.settle_s)
        finally:
            scene.stop_recording()
            scene.clear_roi()

        trap = self.trap()
        meas = Measurement(
            bead_px=(bead.x, bead.y), center_px=(cx, cy), axis=m.axis, freq=d["freq"],
            amp_um=d["amp_um"] * (1 if ppv > 0 else -1), t_ref=t_ref, hold=hold, drive=drive,
            um_per_px=cam.um_per_px, trap={"k_x": trap.k_x, "wx": trap.wx, "wy": trap.wy},
            temperature_K=cfg.fluid.temperature_K, radius_um=cfg.bead.radius_um,
            wall_height_um=cfg.fluid.wall_height_um, exposure_s=cam.exposure_s,
            frame_latency_s=cam.frame_latency_s, fps=cam.fps, true_eta=self.true_eta(),
            meta={"galvo": ctl.galvo.name, "laser": ctl.laser_out.name,
                  "tracker": scene.mode, "design": d})
        self.status = "analyzing"
        res = analyze(meas, m)
        self.on_result(res, meas)
        return res

    def release(self):
        self.ctl.laser(False)

    # --- the whole run -----------------------------------------------------
    def survey(self):
        """Laser off, wait one fresh frame, classify everything in view."""
        self.status = "survey"
        self.ctl.laser(False)
        self.scene.clear_roi()
        self.ctl.sleep(0.2)
        return classify(self._fresh(3.0), self.cfg, self.ctl.in_reach)

    def _diffusion_px(self, dt):
        """How far (1 sigma, per axis, px) a free bead wanders in dt seconds."""
        cfg = self.cfg
        d = 1.380649e-5 * cfg.fluid.temperature_K / self.gammas()[0]           # um^2/s
        return math.sqrt(2 * d * max(dt, 0.0)) / cfg.camera.um_per_px

    def run_all(self):
        """Survey -> measure the nearest good bead -> survey again -> ...

        A fresh survey before every bead, because a measurement takes ~10 s and
        a free 1 um bead wanders several pixels in that time: positions from
        the first survey are stale by the third bead. Beads already measured
        are skipped by where they were released, allowing for their wander."""
        cfg = self.cfg
        done, visited, failures = [], [], 0
        max_beads = int(cfg.measure.max_beads)
        first = True
        while len(done) < max_beads and failures < 2 * max_beads:
            labelled = self.survey()
            if first:
                counts = {}
                for _, s in labelled:
                    counts[s] = counts.get(s, 0) + 1
                self.log(f"survey: {len(labelled)} beads " +
                         ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
                first = False
            now = self.ctl.clock.now()
            good = [(f.x, f.y) for f, s in labelled if s == "ok"
                    and all(math.hypot(f.x - vx, f.y - vy) > 15 + 4 * self._diffusion_px(now - vt)
                            for vx, vy, vt in visited)]
            if not good:
                self.log("no unmeasured good beads left in view")
                break
            self.targets = plan_order(good, self.ctl.beam_px())[: max_beads - len(done)]
            x, y = self.targets[0]
            self.log(f"bead {len(done) + 1}/{max_beads} at ({x:.0f}, {y:.0f})")
            visited.append((x, y, now))            # measured or failed: not again
            try:
                f = self.grab(x, y)
                visited[-1] = (f.x, f.y, self.ctl.clock.now())
                res = self.measure_trapped()
                done.append(res)
                tag = "ok" if res["ok"] else res["flags"]
                self.log(f"  eta {res['eta'] * 1e3:.3f} +- {res['eta_err'] * 1e3:.3f} mPa s, "
                         f"phase {res['phase_deg']:.1f} deg  [{tag}]")
            except BeadFailed as exc:
                failures += 1
                self.log(f"  skipped: {exc}")
            finally:
                self.release()
        s = summarize(done)
        self.targets = []
        if s["n"]:
            self.log(f"RESULT eta = {s['mean'] * 1e3:.3f} +- {s['sem'] * 1e3:.3f} mPa s "
                     f"(median {s['median'] * 1e3:.3f}, {s['n']} beads)")
        else:
            self.log("RESULT: no bead passed QC")
        return s


class ResultLog:
    """Every analyzed bead goes to runs/<session>/: one CSV row in results.csv
    and the raw traces in bead_NNN.npz, so a run can be re-analyzed later."""

    COLUMNS = ["time", "bead_x", "bead_y", "axis", "freq", "amp_um", "phase_deg", "ratio",
               "eta", "eta_err", "eta_harm", "eta_amp", "k_cfg", "k_eq", "r2", "n",
               "true_eta", "ok", "flags", "galvo", "tracker"]

    def __init__(self, root):
        self.dir = os.path.join(root, time.strftime("%Y%m%d-%H%M%S"))
        self.rows = []

    def add(self, res, meas):
        os.makedirs(self.dir, exist_ok=True)
        path = os.path.join(self.dir, "results.csv")
        new = not os.path.exists(path)
        row = dict(res, time=time.strftime("%H:%M:%S"),
                   galvo=meas.meta.get("galvo"), tracker=meas.meta.get("tracker"))
        self.rows.append(row)
        with open(path, "a", encoding="utf-8") as fh:
            if new:
                fh.write(",".join(self.COLUMNS) + "\n")
            fh.write(",".join(_csv(row.get(c, "")) for c in self.COLUMNS) + "\n")
        np.savez(os.path.join(self.dir, f"bead_{len(self.rows):03d}.npz"),
                 hold_t=meas.hold["t"], hold_x=meas.hold["x"], hold_y=meas.hold["y"],
                 drive_t=meas.drive["t"], drive_x=meas.drive["x"], drive_y=meas.drive["y"],
                 drive_crowd=meas.drive["crowd"], t_ref=meas.t_ref, freq=meas.freq,
                 amp_um=meas.amp_um, axis=meas.axis, center_px=meas.center_px,
                 um_per_px=meas.um_per_px, trap_k_x=meas.trap["k_x"], trap_wx=meas.trap["wx"],
                 trap_wy=meas.trap["wy"], temperature_K=meas.temperature_K,
                 radius_um=meas.radius_um, exposure_s=meas.exposure_s)


def _csv(v):
    s = f"{v:.6g}" if isinstance(v, float) else str(v)
    return '"' + s.replace('"', "'") + '"' if ("," in s or ";" in s) else s
