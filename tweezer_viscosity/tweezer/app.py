"""pygame front end: the video with the Gaussian beam drawn on it, a zoomed view
of the trap, a live trace of beam vs bead, and a panel of switches.

Every switch picks which part of the pipeline is real:
    Feed     SIM (synthetic beads + physics) | GATEWAY (the Pi's camera) | FILE
    Tracker  TRACKPY | TRUTH (sim positions -- takes detection out of the loop)
    Galvo    OFF (visualization only) | GATEWAY (Pi's AWG) | USB (local DG1022Z)
    Laser    SIM | GATEWAY (the Pi's relay)
The Gaussian is always simulated and drawn, from the trap constants below.

Mouse on the video:  left = grab the bead there (laser off, jump, laser on)
                     right = drag the held bead there at the safe speed
                             (with the laser off: just move the beam)
Keys: A run all  M measure held bead  L laser  S/SPACE stop  N new beads
      T show sim truth  ESC quit
"""

import math
import os
import threading
import time
import traceback
from collections import deque

import numpy as np
import pygame

from .analysis import summarize
from .config import HERE, load_dotenv
from .feeds import FileFeed, GatewayFeed, SimFeed, default_video
from .hardware import (Cancelled, Clock, Controller, GatewayGalvo, GatewayLaser,
                       NullGalvo, NullLaser, UsbGalvo, connect_scope)
from .physics import GaussianTrap, carry_speed
from .routine import BeadFailed, ResultLog, Routine
from .tracking import Scene, classify, nearest

SCALE = 1.25
VX, VY = 10, 10                       # video origin on screen
PANEL_X = 830
WIN_W, WIN_H = 1310, 820
INSET = 200                            # zoom inset size (screen px)
INSET_ZOOM = 10.0                      # screen px per image px in the inset

BG = (16, 20, 24)
FG = (205, 215, 220)
DIM = (120, 132, 140)
ACCENT = (255, 150, 60)
BEAM = (255, 90, 40)
BEAD = (90, 220, 230)
GOOD = (110, 230, 120)
BAD = (235, 80, 80)
WARN = (240, 190, 70)
STATUS_COLORS = {"ok": GOOD, "clump": BAD, "crowded": WARN, "edge": DIM, "reach": DIM}


class Button:
    def __init__(self, rect, label, on_click, active=None, enabled=None):
        self.rect = pygame.Rect(rect)
        self.label, self.on_click = label, on_click
        self.active = active or (lambda: False)
        self.enabled = enabled or (lambda: True)

    def draw(self, screen, font, mouse):
        on, en = self.active(), self.enabled()
        hover = self.rect.collidepoint(mouse) and en
        bg = (70, 52, 30) if on else ((48, 56, 64) if hover else (32, 38, 44))
        pygame.draw.rect(screen, bg, self.rect, border_radius=4)
        pygame.draw.rect(screen, ACCENT if on else (60, 70, 78), self.rect, 1, border_radius=4)
        text = self.label() if callable(self.label) else self.label
        img = font.render(text, True, FG if en else (80, 88, 94))
        screen.blit(img, img.get_rect(center=self.rect.center))

    def click(self, pos):
        if self.rect.collidepoint(pos) and self.enabled():
            self.on_click()
            return True
        return False


class App:
    def __init__(self, cfg, feed="sim", galvo="off", laser="sim", tracker="trackpy", video=None):
        self.cfg = cfg
        load_dotenv()
        self.clock = Clock()
        self.logs = deque(maxlen=7)
        self.ctl = Controller(cfg, self.clock, log=self.log)
        self.scene = Scene(cfg, self.clock)
        self.results = ResultLog(os.path.join(HERE, "runs"))
        self.rows = []
        self.routine = Routine(self.ctl, self.scene, cfg, self.log, self.on_result,
                               true_eta=self.true_eta)
        self.feed = None
        self.feed_name = None
        self.galvo_name = "off"
        self.laser_name = "sim"
        self.scope = None
        self.video = video or default_video()
        self.job = None
        self.job_name = ""
        self.show_truth = False
        self.trace = deque(maxlen=600)          # (t, dx, dy) of the bead nearest the beam
        self._last_feat_t = -1
        self._frame_t = None
        self._frame_surf = None
        self._beam_cache = {}

        self.set_feed(feed)
        self.set_tracker(tracker)
        if galvo != "off":
            self.set_galvo(galvo)
        if laser != "sim":
            self.set_laser(laser)

    # ------------------------------------------------------------------ utils
    def log(self, msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line)
        self.logs.append(line)

    def busy(self):
        return self.job is not None and self.job.is_alive()

    def true_eta(self):
        return self.cfg.sim.viscosity_Pa_s if self.feed_name == "sim" else float("nan")

    def on_result(self, res, meas):
        self.rows.append(res)
        try:
            self.results.add(res, meas)
        except OSError as exc:
            self.log(f"could not save: {exc}")

    def run_job(self, name, fn, keep_on_error=False):
        """Run fn on the worker thread -- one job at a time. A stop or an error
        leaves the beam safe (sine ramped down, laser off); keep_on_error keeps
        a held bead held when the job merely could not do its thing."""
        if self.busy():
            self.log(f"busy with {self.job_name}; press STOP first")
            return

        def body():
            try:
                fn()
            except Cancelled:
                self.log(f"{name}: stopped")
                self.ctl.make_safe()
            except BeadFailed as exc:
                self.log(f"{name}: {exc}")
                if not keep_on_error:
                    self.ctl.make_safe()
            except Exception as exc:
                traceback.print_exc()
                self.log(f"{name} failed: {exc}")
                self.ctl.make_safe()
            finally:
                self.routine.status = "idle"
                self.routine.targets = []

        self.ctl.cancel.clear()
        self.job_name = name
        self.job = threading.Thread(target=body, name=f"job-{name}", daemon=True)
        self.job.start()

    def stop(self):
        if self.busy():
            self.ctl.cancel.set()

    def get_scope(self):
        if self.scope is None:
            self.scope = connect_scope()
        return self.scope

    # ------------------------------------------------------------ switches
    def set_feed(self, name):
        if self.busy():
            return self.log("stop the job before switching the feed")
        try:
            if name == "sim":
                new = SimFeed(self.cfg, self.ctl, self.scene, self.clock, self.cfg.sim.seed)
            elif name == "gateway":
                new = GatewayFeed(self.get_scope(), self.scene, self.clock)
            else:
                new = FileFeed(self.video, self.scene, self.clock)
        except Exception as exc:
            return self.log(f"feed {name}: {exc}")
        if self.feed:
            self.feed.stop()
        self.scene.reset()
        self.trace.clear()
        self.feed, self.feed_name = new.start(), name
        self.ctl.effect_latency = self.cfg.sim.awg_latency_s if name == "sim" else 0.0
        if name != "sim" and self.scene.mode == "truth":
            self.scene.mode = "trackpy"
        self.log(f"feed: {name}")

    def set_tracker(self, name):
        if name == "truth" and self.feed_name != "sim":
            return self.log("TRUTH tracking needs the SIM feed")
        self.scene.mode = name
        self.log(f"tracker: {name}")

    def set_galvo(self, name):
        def connect():
            if name == "gateway":
                galvo = GatewayGalvo(self.get_scope())
            elif name == "usb":
                g = self.cfg.galvo
                galvo = UsbGalvo(g.usb_resource, g.usb_offsets_v)
            else:
                galvo = NullGalvo(self.cfg.galvo.usb_offsets_v)
            try:
                self.ctl.attach(galvo=galvo)
            except Exception:
                self.ctl.attach(galvo=NullGalvo(self.cfg.galvo.usb_offsets_v))
                self.galvo_name = "off"
                raise
            self.galvo_name = name
            self.log(f"galvo: {name}  offsets {self.ctl.offsets}")
        self.run_job(f"galvo {name}", connect)

    def set_laser(self, name):
        if self.busy():
            return self.log("stop the job before switching the laser")
        try:
            out = GatewayLaser(self.get_scope()) if name == "gateway" else NullLaser()
        except Exception as exc:
            return self.log(f"laser {name}: {exc}")
        self.ctl.laser(False, check_cancel=False)
        self.ctl.attach(laser=out)
        self.laser_name = name
        self.log(f"laser relay: {name}")

    # ------------------------------------------------------------- actions
    def grab(self, x, y):
        self.run_job("grab", lambda: self.routine.grab(x, y))

    def move_or_carry(self, x, y):
        if self.ctl.laser_is_on():
            self.run_job("carry", lambda: self.routine.carry(x, y), keep_on_error=True)
        else:
            self.run_job("move", lambda: self.ctl.jump_px(x, y))

    def measure(self):
        def job():
            res = self.routine.measure_trapped()
            tag = "ok" if res["ok"] else res["flags"]
            self.log(f"eta {res['eta'] * 1e3:.3f} +- {res['eta_err'] * 1e3:.3f} mPa s, "
                     f"phase {res['phase_deg']:.1f} deg [{tag}]")
        self.run_job("measure", job, keep_on_error=True)

    def toggle_laser(self):
        on = not self.ctl.laser_is_on()
        self.run_job("laser", lambda: self.ctl.laser(on))

    def run_all(self):
        self.run_job("run all", self.routine.run_all)

    def new_beads(self):
        if self.feed_name == "sim" and not self.busy():
            self.feed.respawn()
            self.scene.reset()
            self.trace.clear()

    # --------------------------------------------------------------- panel
    def build_panel(self):
        b, x0 = [], PANEL_X
        idle = lambda: not self.busy()
        self._labels, self._sections = [], []

        def choice(y, title, names, current, setter, enabled=idle):
            self._labels.append((x0, y + 4, title))
            bx = x0 + 70
            for n in names:
                w = 8 * len(n) + 22
                b.append(Button((bx, y, w, 22), n.upper(), (lambda n=n: setter(n)),
                                active=(lambda n=n: current() == n), enabled=enabled))
                bx += w + 6

        def stepper(y, text, minus, plus, auto=None):
            self._labels.append((x0, y + 4, text))
            bx = x0 + 330
            b.append(Button((bx, y, 28, 22), "-", minus, enabled=idle))
            b.append(Button((bx + 32, y, 28, 22), "+", plus, enabled=idle))
            if auto:
                b.append(Button((bx + 64, y, 50, 22), "auto", auto, enabled=idle))

        m, t, s = self.cfg.measure, self.cfg.trap, self.cfg.sim
        y = 34
        choice(y, "Feed", ["sim", "gateway", "file"], lambda: self.feed_name, self.set_feed); y += 26
        choice(y, "Tracker", ["trackpy", "truth"], lambda: self.scene.mode, self.set_tracker,
               enabled=lambda: True); y += 26
        choice(y, "Galvo", ["off", "gateway", "usb"], lambda: self.galvo_name, self.set_galvo); y += 26
        choice(y, "Laser", ["sim", "gateway"], lambda: self.laser_name, self.set_laser); y += 34

        acts = [("RUN ALL", self.run_all, idle), ("STOP", self.stop, self.busy),
                (lambda: "LASER OFF" if self.ctl.laser_is_on() else "LASER ON",
                 self.toggle_laser, idle),
                ("MEASURE", self.measure, idle),
                ("NEW BEADS", self.new_beads, lambda: idle() and self.feed_name == "sim")]
        bx = x0
        for label, fn, en in acts:
            b.append(Button((bx, y, 84, 26), label, fn, enabled=en))
            bx += 89
        y += 40

        self._sections.append((y - 4, "Gaussian trap  (calibrate these on the rig)"))
        y += 18
        stepper(y, "k_x", lambda: self._mul(t, "stiffness_pN_per_um", 1 / 1.25),
                lambda: self._mul(t, "stiffness_pN_per_um", 1.25)); y += 25
        stepper(y, "w_x", lambda: self._add(t, "waist_x_um", -0.1, 0.2),
                lambda: self._add(t, "waist_x_um", 0.1, 0.2)); y += 25
        stepper(y, "w_y", lambda: self._add(t, "waist_y_um", -0.1, 0.2),
                lambda: self._add(t, "waist_y_um", 0.1, 0.2)); y += 25
        self._trap_info_y = y
        y += 38

        self._sections.append((y - 4, "Drive"))
        y += 18
        self._labels.append((x0, y + 4, "axis"))
        b.append(Button((x0 + 330, y, 60, 22), lambda: m.axis.upper(),
                        lambda: setattr(m, "axis", "y" if m.axis == "x" else "x"), enabled=idle))
        y += 25
        stepper(y, "f", lambda: self._drive_mul("freq_hz", "freq", 1 / 1.25),
                lambda: self._drive_mul("freq_hz", "freq", 1.25),
                auto=lambda: setattr(m, "freq_hz", None)); y += 25
        stepper(y, "A", lambda: self._drive_mul("amplitude_um", "amp_um", 1 / 1.25),
                lambda: self._drive_mul("amplitude_um", "amp_um", 1.25),
                auto=lambda: setattr(m, "amplitude_um", None)); y += 25
        stepper(y, "cycles", lambda: setattr(m, "cycles", max(5, m.cycles - 10)),
                lambda: setattr(m, "cycles", m.cycles + 10)); y += 25
        self._drive_info_y = y
        y += 38

        self._sections.append((y - 4, "Simulation truth"))
        y += 18
        stepper(y, "eta", lambda: self._mul(s, "viscosity_Pa_s", 1 / 1.25),
                lambda: self._mul(s, "viscosity_Pa_s", 1.25)); y += 25
        stepper(y, "AWG latency", lambda: self._latency(-0.005), lambda: self._latency(0.005))
        y += 30
        self._status_y = y
        self.buttons = b

    def _mul(self, ns, key, f):
        setattr(ns, key, getattr(ns, key) * f)

    def _add(self, ns, key, d, lo):
        setattr(ns, key, max(lo, round(getattr(ns, key) + d, 3)))

    def _drive_mul(self, key, design_key, f):
        m = self.cfg.measure
        cur = getattr(m, key)
        if cur is None:
            cur = self.routine.drive()[design_key]
        setattr(m, key, cur * f)

    def _latency(self, d):
        s = self.cfg.sim
        s.awg_latency_s = max(0.0, round(s.awg_latency_s + d, 4))
        if self.feed_name == "sim":
            self.ctl.effect_latency = s.awg_latency_s

    # ---------------------------------------------------------------- draw
    def video_to_img(self, pos):
        return ((pos[0] - VX) / SCALE, (pos[1] - VY) / SCALE)

    def img_to_screen(self, x, y):
        return (int(VX + x * SCALE), int(VY + y * SCALE))

    def draw_video(self, screen, font):
        cam = self.cfg.camera
        vw, vh = int(cam.width * SCALE), int(cam.height * SCALE)
        frame, ft = self.scene.frame, self.scene.frame_t
        if frame is not None and ft != self._frame_t:
            rgb = np.ascontiguousarray(frame[:, :, ::-1])
            surf = pygame.image.frombuffer(rgb.tobytes(), (rgb.shape[1], rgb.shape[0]), "RGB")
            self._frame_surf = pygame.transform.smoothscale(surf, (vw, vh))
            self._frame_t = ft
        if self._frame_surf is not None and frame is not None:
            screen.blit(self._frame_surf, (VX, VY))
        else:
            pygame.draw.rect(screen, (8, 10, 12), (VX, VY, vw, vh))
            screen.blit(font.render("waiting for frames...", True, DIM), (VX + 20, VY + 40))

        # features, coloured by whether they are worth measuring
        feats = list(self.scene.features)
        roi = self.scene.roi
        if roi is None:
            for f, st in classify(feats, self.cfg, self.ctl.in_reach):
                pygame.draw.circle(screen, STATUS_COLORS[st], self.img_to_screen(f.x, f.y),
                                   int(7 * SCALE), 1)
        else:
            cx, cy, h = roi
            r = pygame.Rect(self.img_to_screen(cx - h, cy - h), (int(2 * h * SCALE),) * 2)
            pygame.draw.rect(screen, (90, 110, 120), r, 1)
            for f in feats:
                pygame.draw.circle(screen, BEAD, self.img_to_screen(f.x, f.y), int(7 * SCALE), 1)
        for i, (x, y) in enumerate(self.routine.targets):
            p = self.img_to_screen(x, y)
            screen.blit(font.render(str(i + 1), True, ACCENT), (p[0] + 9, p[1] - 18))
        if self.show_truth and self.feed_name == "sim":
            for x, y, n in self.feed.sim.truth_px():
                pygame.draw.circle(screen, (255, 255, 255), self.img_to_screen(x, y), 2)

        # the beam
        now = self.clock.now()
        bx, by = self.ctl.beam_px_at(now)
        on = self.ctl.laser_at(now)
        self.draw_beam(screen, self.img_to_screen(bx, by), SCALE, on)
        self.draw_inset(screen, font, bx, by, on)

    def beam_surface(self, scale, on):
        t = GaussianTrap.from_cfg(self.cfg)
        um = self.cfg.camera.um_per_px
        key = (t.wx, t.wy, scale, um, on)
        if key not in self._beam_cache:
            if len(self._beam_cache) > 16:
                self._beam_cache.clear()
            rx = max(3, int(1.6 * t.wx / um * scale))
            ry = max(3, int(1.6 * t.wy / um * scale))
            xs = (np.arange(-rx, rx + 1) / scale) * um
            ys = (np.arange(-ry, ry + 1) / scale) * um
            X, Y = np.meshgrid(xs, ys, indexing="ij")
            inten = t.intensity(X, Y)
            surf = pygame.Surface((2 * rx + 1, 2 * ry + 1), pygame.SRCALPHA)
            rgb = pygame.surfarray.pixels3d(surf)
            rgb[...] = BEAM if on else (150, 150, 160)
            del rgb
            a = pygame.surfarray.pixels_alpha(surf)
            a[...] = (inten * (190 if on else 45)).astype(np.uint8)
            del a
            self._beam_cache[key] = surf
        return self._beam_cache[key]

    def draw_beam(self, screen, center, scale, on):
        surf = self.beam_surface(scale, on)
        screen.blit(surf, surf.get_rect(center=center))
        t = GaussianTrap.from_cfg(self.cfg)
        um = self.cfg.camera.um_per_px
        # the 1/e^2 waist, and the ring where the restoring force peaks (w/2)
        for frac, col in ((1.0, BEAM if on else DIM), (0.5, WARN if on else DIM)):
            rect = pygame.Rect(0, 0, max(2, int(2 * frac * t.wx / um * scale)),
                               max(2, int(2 * frac * t.wy / um * scale)))
            rect.center = center
            pygame.draw.ellipse(screen, col, rect, 1)

    def draw_inset(self, screen, font, bx, by, on):
        """10x zoom around the beam: where the Gaussian and the bead really are.
        At 1x the waist is ~2 px and the bead's image is 11 -- invisible."""
        cam = self.cfg.camera
        x0 = VX + int(cam.width * SCALE) - INSET - 6
        y0 = VY + 6
        box = pygame.Rect(x0, y0, INSET, INSET)
        half = INSET / INSET_ZOOM / 2                       # image px either side
        frame = self.scene.frame
        pygame.draw.rect(screen, (8, 10, 12), box)
        if frame is not None:
            cx, cy = self.ctl.beam_px()
            ix0, iy0 = int(math.floor(cx - half)), int(math.floor(cy - half))
            ix1, iy1 = ix0 + int(2 * half) + 2, iy0 + int(2 * half) + 2
            h, w = frame.shape[:2]
            if 0 <= ix0 and 0 <= iy0 and ix1 <= w and iy1 <= h:
                crop = np.ascontiguousarray(frame[iy0:iy1, ix0:ix1, ::-1])
                surf = pygame.image.frombuffer(crop.tobytes(), (crop.shape[1], crop.shape[0]), "RGB")
                surf = pygame.transform.scale(surf, (int(crop.shape[1] * INSET_ZOOM),
                                                     int(crop.shape[0] * INSET_ZOOM)))
                to = lambda x, y: (int(x0 + (x - (cx - half)) * INSET_ZOOM),
                                   int(y0 + (y - (cy - half)) * INSET_ZOOM))
                screen.set_clip(box)
                screen.blit(surf, to(ix0 - 0.5, iy0 - 0.5))      # pixel centres at integers
                self.draw_beam(screen, to(bx, by), INSET_ZOOM, on)
                for f in self.scene.features:
                    p = to(f.x, f.y)
                    pygame.draw.line(screen, BEAD, (p[0] - 6, p[1]), (p[0] + 6, p[1]))
                    pygame.draw.line(screen, BEAD, (p[0], p[1] - 6), (p[0], p[1] + 6))
                if self.show_truth and self.feed_name == "sim":
                    for x, y, n in self.feed.sim.truth_px():
                        pygame.draw.circle(screen, (255, 255, 255), to(x, y), 3)
                screen.set_clip(None)
        pygame.draw.rect(screen, (90, 100, 110), box, 1)
        screen.blit(font.render(f"x{INSET_ZOOM:.0f} at the trap", True, DIM), (x0 + 4, y0 + INSET + 2))

    def update_trace(self):
        """Follow the bead nearest the beam's rest position for the live plot."""
        ft = self.scene.features_t
        if ft == self._last_feat_t:
            return
        self._last_feat_t = ft
        cx, cy = self.ctl.beam_px()
        f = nearest(self.scene.features, cx, cy, 3 * self.routine.waist_px() + 4)
        if f is not None and self.ctl.laser_is_on():
            self.trace.append((ft, f.x - cx, f.y - cy))

    def draw_plot(self, screen, font):
        cam = self.cfg.camera
        top = VY + int(cam.height * SCALE) + 10
        rect = pygame.Rect(VX, top, int(cam.width * SCALE), WIN_H - top - 10)
        pygame.draw.rect(screen, (10, 13, 16), rect)
        pygame.draw.rect(screen, (50, 58, 64), rect, 1)
        um = cam.um_per_px
        ch = 1 if self.cfg.measure.axis == "x" else 2
        ppv = self.cfg.galvo.px_per_volt_x if ch == 1 else self.cfg.galvo.px_per_volt_y
        now, span = self.clock.now(), 3.0
        t0 = now - span
        pts = [(t, (dx if ch == 1 else dy) * um) for t, dx, dy in self.trace if t >= t0]
        bt = np.linspace(t0, now, 300)
        beam = [(self.ctl.volts_at(t)[ch - 1] - self.ctl.state(ch, t).center) * ppv * um
                for t in bt]
        ymax = max([0.3] + [abs(v) for _, v in pts] + [abs(v) for v in beam]) * 1.2

        def to(t, v):
            return (rect.x + (t - t0) / span * rect.w, rect.centery - v / ymax * (rect.h / 2 - 8))

        pygame.draw.line(screen, (40, 46, 52), (rect.x, rect.centery), (rect.right, rect.centery))
        if any(abs(v) > 1e-9 for v in beam):
            pygame.draw.lines(screen, BEAM, False, [to(t, v) for t, v in zip(bt, beam)], 2)
        if len(pts) > 1:
            pygame.draw.lines(screen, BEAD, False, [to(t, v) for t, v in pts], 1)
            for t, v in pts:
                pygame.draw.circle(screen, BEAD, to(t, v), 2)
        screen.blit(font.render(f"{'xy'[ch - 1]} relative to the trap centre (+/-{ymax:.2f} um)"
                                f"   beam = orange   tracked bead = cyan", True, DIM),
                    (rect.x + 6, rect.y + 4))

    def draw_panel(self, screen, font, small, mouse):
        x0 = PANEL_X
        screen.blit(font.render("OPTICAL TWEEZER VISCOMETER", True, ACCENT), (x0, 10))
        for x, y, text in self._labels:
            screen.blit(font.render(text, True, FG), (x, y))
        for y, text in self._sections:
            pygame.draw.line(screen, (50, 58, 64), (x0, y), (WIN_W - 12, y))
            screen.blit(small.render(text, True, ACCENT), (x0, y + 3))
        for btn in self.buttons:
            btn.draw(screen, small, mouse)

        cfg, m = self.cfg, self.cfg.measure
        trap = GaussianTrap.from_cfg(cfg)
        T = cfg.fluid.temperature_K
        _, g_max = self.routine.gammas()
        try:
            d = self.routine.drive()
        except Exception:
            d = None
        vals = {"k_x": f"{trap.k_x:.3f} pN/um  (k_y {trap.k_y:.3f})",
                "w_x": f"{trap.wx:.2f} um", "w_y": f"{trap.wy:.2f} um",
                "eta": f"{cfg.sim.viscosity_Pa_s * 1e3:.3f} mPa s",
                "AWG latency": f"{cfg.sim.awg_latency_s * 1e3:.0f} ms",
                "cycles": str(m.cycles)}
        if d:
            vals["f"] = f"{d['freq']:.2f} Hz {'(auto)' if m.freq_hz is None else ''}"
            vals["A"] = f"{d['amp_um']:.3f} um {'(auto)' if m.amplitude_um is None else ''}"
            vals["cycles"] = f"{m.cycles}  ({m.cycles / d['freq']:.1f} s)"
        for x, y, text in self._labels:
            if text in vals:
                screen.blit(font.render(vals[text], True, (240, 230, 200)), (x + 110, y))

        info = [f"depth {trap.depth_kT(T):.0f} kT   escape force {trap.escape_force('x'):.3f} pN"
                f"   equipartition k {trap.equipartition_k('x', T):.3f}",
                f"safe carry {carry_speed(trap, g_max, m.safety):.1f} um/s"
                f"   (safety {m.safety:.0%} up to eta {m.eta_max_Pa_s * 1e3:.1f} mPa s)"]
        for i, line in enumerate(info):
            screen.blit(small.render(line, True, DIM), (x0, self._trap_info_y + 2 + 15 * i))
        if d:
            col = BAD if d["force_fraction"] > 0.9 else DIM
            info = [(f"expect phase {d['phase_deg']:.1f} deg, lag {d['lag_um']:.3f} um"
                     f"   (corner {d['corner_hz']:.1f} Hz)", DIM),
                    (f"worst-case lag {d['lag_worst_um']:.3f} um = "
                     f"{d['force_fraction']:.0%} of the escape force", col)]
            for i, (line, c) in enumerate(info):
                screen.blit(small.render(line, True, c), (x0, self._drive_info_y + 2 + 15 * i))

        y = self._status_y
        pygame.draw.line(screen, (50, 58, 64), (x0, y - 4), (WIN_W - 12, y - 4))
        job = self.job_name if self.busy() else "-"
        st = lambda ch: type(self.ctl.state(ch)).__name__.upper()
        lines = [(f"job: {job}   {self.routine.status}", FG),
                 (f"AWG {self.ctl.galvo.name}: {self.ctl.writes} writes   CH1 {st(1)}  CH2 {st(2)}"
                  f"   laser {'ON' if self.ctl.laser_is_on() else 'off'} ({self.ctl.laser_out.name})",
                  FG)]
        if self.ctl.last_error:
            lines.append((f"last error: {self.ctl.last_error}"[:72], BAD))
        if self.feed and self.feed.error:
            lines.append((f"feed: {self.feed.error}"[:72], BAD))
        for text, col in lines:
            screen.blit(small.render(text, True, col), (x0, y))
            y += 15
        y += 6
        screen.blit(small.render("results  eta mPa s (Gaussian)   harmonic   phase", True, ACCENT),
                    (x0, y))
        y += 16
        first = max(1, len(self.rows) - 5)
        for i, r in enumerate(self.rows[-6:], start=first):
            tag = "ok" if r["ok"] else r["flags"][:24]
            text = (f"{i:2d}  {r['eta'] * 1e3:6.3f} +-{r['eta_err'] * 1e3:5.3f}   "
                    f"{r['eta_harm'] * 1e3:6.3f}   {r['phase_deg']:5.1f}  {tag}")
            screen.blit(small.render(text, True, GOOD if r["ok"] else WARN), (x0, y))
            y += 15
        s = summarize(self.rows)
        if s["n"]:
            truth = self.true_eta()
            t_txt = f"   true {truth * 1e3:.3f}" if math.isfinite(truth) else ""
            sem = f" +- {s['sem'] * 1e3:.3f}" if s["n"] > 1 else ""
            screen.blit(small.render(f"mean {s['mean'] * 1e3:.3f}{sem}  ({s['n']} beads){t_txt}",
                                     True, FG), (x0, y))
        y = WIN_H - 7 * 15 - 8
        for line in self.logs:
            screen.blit(small.render(line[:78], True, DIM), (x0, y))
            y += 15

    def draw_hud(self, screen, small):
        lag = getattr(self.feed, "lag", 0.0)
        txt = (f"feed {self.feed_name}   tracker {self.scene.mode} {self.scene.track_ms:4.1f} ms"
               f"   features {len(self.scene.features)}"
               + (f"   sim behind by {lag * 1e3:.0f} ms" if lag > 0.05 else ""))
        img = small.render(txt, True, FG)
        bg = pygame.Surface((img.get_width() + 8, img.get_height() + 4), pygame.SRCALPHA)
        bg.fill((0, 0, 0, 150))
        screen.blit(bg, (VX + 4, VY + 4))
        screen.blit(img, (VX + 8, VY + 6))

    # ---------------------------------------------------------------- loop
    def run(self, screenshot=None, quit_after=None, script=None):
        """screenshot/quit_after/script: headless checks -- save the window to
        `screenshot` and exit after `quit_after` s; `script` is [(t, fn)]."""
        pygame.init()
        t_start = time.monotonic()
        script = sorted(script or [], key=lambda s: s[0])
        screen = pygame.display.set_mode((WIN_W, WIN_H))
        pygame.display.set_caption("Optical tweezer viscometer")
        font = pygame.font.SysFont("consolas", 15)
        small = pygame.font.SysFont("consolas", 13)
        self.build_panel()
        clock = pygame.time.Clock()
        cam = self.cfg.camera
        video = pygame.Rect(VX, VY, int(cam.width * SCALE), int(cam.height * SCALE))
        keys = {pygame.K_a: self.run_all, pygame.K_m: self.measure, pygame.K_l: self.toggle_laser,
                pygame.K_s: self.stop, pygame.K_SPACE: self.stop, pygame.K_n: self.new_beads}
        running = True
        try:
            while running:
                for e in pygame.event.get():
                    if e.type == pygame.QUIT:
                        running = False
                    elif e.type == pygame.KEYDOWN:
                        if e.key == pygame.K_ESCAPE:
                            running = False
                        elif e.key == pygame.K_t:
                            self.show_truth = not self.show_truth
                        elif e.key in keys:
                            keys[e.key]()
                    elif e.type == pygame.MOUSEBUTTONDOWN:
                        if any(b.click(e.pos) for b in self.buttons):
                            continue
                        if video.collidepoint(e.pos):
                            x, y = self.video_to_img(e.pos)
                            if e.button == 1:
                                self.grab(x, y)
                            elif e.button == 3:
                                self.move_or_carry(x, y)
                elapsed = time.monotonic() - t_start
                while script and script[0][0] <= elapsed:
                    script.pop(0)[1](self)
                if quit_after is not None and elapsed >= quit_after:
                    running = False
                self.update_trace()
                screen.fill(BG)
                self.draw_video(screen, font)
                self.draw_hud(screen, small)
                self.draw_plot(screen, small)
                self.draw_panel(screen, font, small, pygame.mouse.get_pos())
                pygame.display.flip()
                if screenshot and not running:
                    pygame.image.save(screen, screenshot)
                clock.tick(60)
        finally:
            self.shutdown()
            pygame.quit()

    def shutdown(self):
        self.stop()
        if self.job:
            self.job.join(timeout=5)
        self.ctl.make_safe()
        if self.feed:
            self.feed.stop()
        self.scene.stop()
        self.ctl.galvo.close()
        if self.results.rows:
            print(f"results saved in {self.results.dir}")
