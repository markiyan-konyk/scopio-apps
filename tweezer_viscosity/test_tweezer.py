"""Checks for the tweezer viscometer. No hardware, no Pi, no display.

    python -m pytest tweezer_viscosity/test_tweezer.py        (~1 min)

What they pin down: the Gaussian's constants, the response model against the
harmonic closed form, the simulator's thermal equilibrium, the analysis getting
the simulator's viscosity back, trackpy on synthetic frames (clumps rejected),
the AWG rules in the Controller (channel-switch wait, pacing, +/-2 V incl. the
sine's peak), the SCPI the REAL galvo_node driver emits for our calls, and one
real-time run of the whole routine.
"""

import importlib.util
import math
import os
import sys
import time

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from tweezer import config                                                # noqa: E402
from tweezer.analysis import Measurement, analyze                          # noqa: E402
from tweezer.hardware import DRIVER_PATH, Clock, Controller, Dc, Sine      # noqa: E402
from tweezer.physics import (BeadSim, GaussianTrap, design_drive, drag,    # noqa: E402
                             driven_response, kT)
from tweezer.synth import FrameSynth                                       # noqa: E402
from tweezer.tracking import classify, detect_trackpy                      # noqa: E402


def cfg_one_bead(**sim):
    cfg = config.load()
    cfg.sim.n_beads, cfg.sim.clump_fraction, cfg.sim.stuck_fraction = 1, 0.0, 0.0
    for k, v in sim.items():
        setattr(cfg.sim, k, v)
    return cfg


# --------------------------------------------------------------- physics
def test_gaussian_constants():
    t = GaussianTrap(0.5, 1.0, 1.25)
    assert t.k_x == pytest.approx(0.5)
    assert t.k_y == pytest.approx(0.5 * (1.0 / 1.25) ** 2)
    # the restoring force peaks at w/2 and equals escape_force() there
    xs = np.linspace(0, 1.5, 3001)
    fx, _ = t.force(xs, 0 * xs)
    assert xs[np.argmax(-fx)] == pytest.approx(0.5, abs=1e-3)
    assert -fx.min() == pytest.approx(t.escape_force("x"), rel=1e-4)
    assert t.lag_for_force("x", 1.0) == pytest.approx(0.5, rel=1e-3)
    # near the centre it is a spring of stiffness k
    assert -t.force(1e-4, 0.0)[0] / 1e-4 == pytest.approx(0.5, rel=1e-6)
    # a thermal bead sees a softer well
    assert t.equipartition_k("x", 298.15) < t.k_x


def test_response_model_matches_harmonic_limit():
    k, w, g, f = 0.5, 1.0, drag(8.9e-4, 0.5), 5.0
    ratio, phase = driven_response(k, w, [g], f, amp=0.005)          # tiny: harmonic
    wt = 2 * math.pi * f * g / k
    assert phase[0] == pytest.approx(math.atan(wt), rel=2e-3)
    assert ratio[0] == pytest.approx(1 / math.sqrt(1 + wt * wt), rel=2e-3)
    # a big drive reaches the soft part of the Gaussian: more lag than harmonic
    _, big = driven_response(k, w, [g], f, amp=0.6)
    assert big[0] > phase[0] * 1.05


def test_design_respects_camera_and_safety():
    t = GaussianTrap(0.5, 1.0)
    d = design_drive(t, "x", drag(8.9e-4, .5), drag(2e-3, .5), fps=30,
                     min_frames_per_cycle=6, safety=0.5)
    assert d["freq"] == pytest.approx(5.0)                  # camera-limited, below the corner
    assert d["force_fraction"] == pytest.approx(0.5, rel=1e-3)


def test_sim_equilibrium_is_the_gaussian_boltzmann():
    cfg = cfg_one_bead(seed=1)
    sim = BeadSim(cfg, np.random.default_rng(1))
    c = sim.pos[0].copy()
    xs, tp = [], 0.0
    for i in range(1, 30 * 60):
        t = i / 30
        sim.advance(tp, t, lambda _t: (True, c[0], c[1]))
        tp = t
        xs.append(sim.pos[0, 0] - c[0])
    k = kT(298.15) / np.var(xs)
    assert k == pytest.approx(GaussianTrap.from_cfg(cfg).equipartition_k("x", 298.15), rel=0.1)


# --------------------------------------------------------------- analysis
def _driven_measurement(seed, eta, amp_scale=1.0, cycles=40, latency=0.0):
    """A bead in the simulator driven by a perfect sine, sampled at 30 fps."""
    cfg = cfg_one_bead(viscosity_Pa_s=eta)
    sim = BeadSim(cfg, np.random.default_rng(seed))
    um = cfg.camera.um_per_px
    c = sim.pos[0].copy()
    trap = GaussianTrap.from_cfg(cfg)
    d = design_drive(trap, "x", drag(8.9e-4, .5), drag(2e-3, .5), 30, 6, .5)
    f, A, t_ref = d["freq"], d["amp_um"] * amp_scale, 1.0
    beam = lambda t: (True, c[0] + (A * math.sin(2 * math.pi * f * (t - t_ref - latency))
                                    if t >= t_ref + latency else 0.0), c[1])
    rows = {"hold": [], "drive": []}
    tp = 0.0
    for i in range(1, int((t_ref + cycles / f) * 30) + 1):
        t = i / 30
        sim.advance(tp, t, beam)
        tp = t
        p = sim.pos[0] / um
        rows["hold" if t < t_ref else "drive"].append((t + cfg.camera.exposure_s / 2, p[0], p[1]))
    rec = {k: {"t": np.array([r[0] for r in v]), "x": np.array([r[1] for r in v]),
               "y": np.array([r[2] for r in v]), "crowd": np.ones(len(v))}
           for k, v in rows.items()}
    return Measurement((0, 0), tuple(c / um), "x", f, A, t_ref, rec["hold"], rec["drive"], um,
                       {"k_x": trap.k_x, "wx": trap.wx, "wy": trap.wy}, 298.15, 0.5, 0.0,
                       cfg.camera.exposure_s, 0.0, 30.0, eta)


def test_analysis_recovers_the_simulated_viscosity():
    for eta in (8.9e-4, 1.8e-3):
        res = [analyze(_driven_measurement(s, eta, amp_scale=2.0)) for s in range(6)]
        assert all(r["ok"] for r in res), [r["flags"] for r in res]
        got = np.mean([r["eta"] for r in res])
        harm = np.mean([r["eta_harm"] for r in res])
        assert got == pytest.approx(eta, rel=0.08)
        assert abs(harm - eta) > abs(got - eta)     # the Gaussian model beats the parabola


def test_awg_latency_shows_up_as_a_wrong_phase():
    """The phase reference is the command time; an AWG that reacts late reads
    as extra lag. This is the real rig's main systematic -- keep it visible."""
    late = np.mean([analyze(_driven_measurement(s, 8.9e-4, latency=0.01))["eta"]
                    for s in range(3)])
    assert late > 1.2 * 8.9e-4


# --------------------------------------------------------------- tracking
def test_trackpy_on_synthetic_frames():
    cfg = config.load()
    cfg.sim.seed = 3
    sim = BeadSim(cfg, np.random.default_rng(3))
    img = FrameSynth(640, 480, np.random.default_rng(4)).render(sim.members_um() / cfg.camera.um_per_px)
    feats = detect_trackpy(img, cfg.tracking)
    truth = sim.members_um() / cfg.camera.um_per_px
    singles = [i for i, b in enumerate(sim.body_of) if sim.n[b] == 1]
    for i in singles:
        d = min(math.hypot(f.x - truth[i, 0], f.y - truth[i, 1]) for f in feats)
        assert d < 0.15
    labels = classify(feats, cfg, lambda x, y: True)
    for f, s in labels:          # every member of a clump is rejected
        j = int(np.argmin(np.hypot(truth[:, 0] - f.x, truth[:, 1] - f.y)))
        if sim.n[sim.body_of[j]] > 1:
            assert s != "ok"


# --------------------------------------------------------------- AWG rules
class RecordingGalvo:
    name = "rec"

    def __init__(self, clock):
        self.clock, self.calls = clock, []

    def call(self, method, *args, **kwargs):
        self.calls.append((self.clock.now(), method, args, kwargs))
        return {"x": 0.0, "y": 0.0}

    def close(self):
        pass


def test_controller_obeys_the_awg_rules():
    cfg = config.load()
    cfg.galvo.switch_delay_s, cfg.galvo.min_interval_s = 0.15, 0.03
    clock = Clock()
    ctl = Controller(cfg, clock, log=lambda m: None)
    rec = RecordingGalvo(clock)
    ctl.attach(galvo=rec)
    rec.calls = [c for c in rec.calls if c[1] not in ("offsets", "position")]
    ctl.jump_px(400, 300)
    ctl.set_dc(2, 0.5)
    ctl.sine(1, 5.0, 0.01)
    ctl.ramp_down(1, 3, 0.1)
    calls = rec.calls
    for (t0, _, a0, _), (t1, _, a1, _) in zip(calls, calls[1:]):
        gap = t1 - t0
        assert gap >= cfg.galvo.min_interval_s * 0.95
        if a0[0] != a1[0]:
            assert gap >= cfg.galvo.switch_delay_s * 0.95, (a0, a1, gap)
    assert isinstance(ctl.state(1), Dc)           # ramp_down ends in DC, at the centre
    assert ctl.state(1).v == pytest.approx(ctl.px_to_volts(400, 300)[0])
    # +/-2 V at the connector, including a sine's peak
    with pytest.raises(ValueError):
        ctl.set_dc(1, 2.5)
    ctl.set_dc(1, 1.99)
    with pytest.raises(ValueError):
        ctl.sine(1, 5.0, 0.05)
    # only changed axes are sent, current channel first
    n = len(rec.calls)
    ctl.jump_px(*ctl.volts_to_px(1.0, 0.5))
    assert [c[2][0] for c in rec.calls[n:]] == [1]


def test_sim_latency_delays_the_beam_not_the_reference():
    cfg = config.load()
    cfg.galvo.min_interval_s = 0.0
    clock = Clock()
    ctl = Controller(cfg, clock, log=lambda m: None)
    ctl.effect_latency = 0.05
    t_ref = ctl.sine(1, 5.0, 0.01)
    s = ctl.state(1)
    assert isinstance(s, Sine) and s.t0 == pytest.approx(t_ref + 0.05)
    assert isinstance(ctl.state(1, t_ref + 0.01), Dc)


def test_real_driver_speaks_our_calls():
    """Our Controller calls the galvo_node driver by method name; check those
    names, keywords and the SCPI they produce against the real driver file."""
    import types
    sys.modules.setdefault("pyvisa", types.ModuleType("pyvisa"))
    spec = importlib.util.spec_from_file_location("dg1022z_contract", DRIVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Dev:
        def __init__(self):
            self.sent = []

        def write(self, cmd):
            self.sent.append(cmd)

        def query(self, cmd):
            return "0"

    drv = mod.DG1022Z()
    drv.MIN_INTERVAL_S = 0.0
    drv.device = Dev()

    class Direct:
        name = "direct"

        def call(self, method, *a, **k):
            return getattr(drv, method)(*a, **k)

        def close(self):
            pass

    cfg = config.load()
    cfg.galvo.switch_delay_s = cfg.galvo.min_interval_s = 0.0
    cfg.galvo.relay_delay_s = 0.0
    ctl = Controller(cfg, Clock(), log=lambda m: None)
    ctl.attach(galvo=Direct())
    drv.device.sent.clear()
    ctl.jump_px(336, 240)                    # +0.1 V on CH1
    ctl.sine(1, 5.0, 0.01)
    ctl.ramp_down(1, 2, 0.0)
    sent = drv.device.sent
    assert sent[0] == ":SOURce1:VOLTage:OFFSet 0.100"
    assert sent[1].startswith(":SOURce1:APPLy:SINusoid 5.0,0.02,0.1,0")
    assert sent[2] == ":SOURce1:VOLTage 0.01"
    assert sent[3].startswith(":SOURce1:APPLy:DC 1,1,0.1")


# --------------------------------------------------------------- whole loop
def test_routine_runs_end_to_end_in_real_time():
    from tweezer.feeds import SimFeed
    from tweezer.routine import Routine
    from tweezer.tracking import Scene
    cfg = config.load()
    cfg.sim.seed = 5
    cfg.measure.max_beads, cfg.measure.cycles, cfg.measure.hold_s = 1, 20, 1.0
    clock = Clock()
    ctl = Controller(cfg, clock, log=lambda m: None)
    scene = Scene(cfg, clock)
    feed = SimFeed(cfg, ctl, scene, clock, seed=5).start()
    out = []
    try:
        time.sleep(0.8)
        r = Routine(ctl, scene, cfg, lambda m: None, lambda a, m: out.append(a))
        s = r.run_all()
    finally:
        feed.stop()
        scene.stop()
    assert len(out) == 1 and out[0]["ok"], out
    assert s["mean"] == pytest.approx(cfg.sim.viscosity_Pa_s, rel=0.5)
    assert not ctl.laser_is_on()
