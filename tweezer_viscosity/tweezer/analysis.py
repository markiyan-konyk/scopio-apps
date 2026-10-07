"""From one bead's trace to a viscosity.

The beam moves as A sin(w t) along one axis. The bead follows with a lag set by
drag against the trap: in the harmonic limit

    gamma dx/dt = -k (x - A sin wt)   ->   x = A/sqrt(1+(wt)^2) sin(wt - phi),
    tan(phi) = w gamma / k,           gamma = 6 pi eta a

so the phase (or the amplitude ratio) gives gamma/k, and with k from the
Gaussian's calibration, eta. Steps:

1. lock-in: least-squares fit of offset + linear drift + sin + cos at the drive
   frequency -> the bead's first-harmonic amplitude and phase. Frame times are
   shifted to mid-exposure first.
2. harmonic estimate from the phase (and, for comparison, from the ratio).
3. Gaussian estimate: the trap is not a parabola. With the lag a fair fraction
   of the waist, the well is softer than k and the phase comes out larger, so
   the harmonic formula over-reads eta; the bead's own jiggling softens it ~10%
   more. Instead, find the gamma for which an ensemble of beads in the actual
   2-D Gaussian well, with thermal noise, gives the
   measured phase -- physics.thermal_response() on a grid, interpolated.
4. equipartition: during the hold the bead's variance along the axis is kT/k,
   a cross-check of the configured stiffness (blur and tracking noise bias it).
5. QC flags; the bead counts only if there are none.

The phase reference is the clock time the sine command took effect. On the
real rig that is the weak spot -- see the README.
"""

import math
from dataclasses import dataclass, field

import numpy as np

from .physics import GaussianTrap, faxen, kT, thermal_response


@dataclass
class Measurement:
    """Everything recorded for one bead -- saved as-is, analyzable later."""
    bead_px: tuple
    center_px: tuple              # beam rest position during the drive
    axis: str
    freq: float
    amp_um: float                 # drive amplitude (peak) in the sample, SIGNED by the galvo's px/V sign
    t_ref: float                  # clock time of phase 0
    hold: dict                    # {t, x, y, crowd} in px, beam still
    drive: dict                   # {t, x, y, crowd} in px, beam oscillating
    um_per_px: float
    trap: dict                    # {k_x, wx, wy} used
    temperature_K: float
    radius_um: float
    wall_height_um: float
    exposure_s: float
    frame_latency_s: float
    fps: float
    true_eta: float = float("nan")
    meta: dict = field(default_factory=dict)


def lockin(t, x, freq, t_ref):
    """x ~ c0 + c1 (t - tm) + a sin(w(t - t_ref)) + b cos(w(t - t_ref)).
    Returns amplitude, phase lag (rad; x ~ amp sin(w(t-t_ref) - phase)), the
    residual rms and r^2 of the oscillating part."""
    w = 2 * math.pi * freq
    tm = t.mean()
    s, c = np.sin(w * (t - t_ref)), np.cos(w * (t - t_ref))
    A = np.column_stack([np.ones_like(t), t - tm, s, c])
    coef, *_ = np.linalg.lstsq(A, x, rcond=None)
    resid = x - A @ coef
    a, b = coef[2], coef[3]
    osc = x - A[:, :2] @ coef[:2]
    ss = float(np.sum(osc ** 2))
    return {
        "amp": float(math.hypot(a, b)),
        "phase": float(math.atan2(-b, a)),
        "rms": float(np.sqrt(np.mean(resid ** 2))),
        "r2": 1.0 - float(np.sum(resid ** 2)) / ss if ss > 0 else 0.0,
        "n": int(len(t)),
    }


def _model_curve(trap, axis, gamma_lin, freq, amp, temperature_K, span):
    """(gammas, phase) of the thermal Gaussian model on a grid of `span`
    either side of the harmonic guess, smoothed with a cubic in ln(gamma) and
    cut where the phase stops rising (past that the model bead escapes)."""
    gammas = np.geomspace(gamma_lin / span, gamma_lin * span, 16)
    _, phase = thermal_response(trap, axis, gammas, freq, amp, temperature_K)
    falling = np.flatnonzero(np.diff(phase) <= 0)
    cut = falling[0] + 1 if len(falling) else len(gammas)
    gammas, phase = gammas[:cut], phase[:cut]
    if len(gammas) < 5:
        return gammas, phase
    lg = np.log(gammas)
    fine = np.linspace(lg[0], lg[-1], 400)
    smooth = np.polyval(np.polyfit(lg, phase, 3), fine)
    if np.any(np.diff(smooth) <= 0):            # the fit wiggled: use the raw points
        return gammas, phase
    return np.exp(fine), smooth


def analyze(m, measure_cfg=None):
    """One Measurement -> result dict (eta in Pa*s; 'ok' False when any QC flag)."""
    skip_cycles = getattr(measure_cfg, "skip_cycles", 1) if measure_cfg else 1
    min_frames_per_cycle = getattr(measure_cfg, "min_frames_per_cycle", 6) if measure_cfg else 6
    flags = []
    um = m.um_per_px
    i_ax = "x" if m.axis == "x" else "y"
    trap = GaussianTrap(m.trap["k_x"], m.trap["wx"], m.trap["wy"])
    k, w = trap.k(m.axis), trap.w(m.axis)
    gamma_per_eta = 6 * math.pi * m.radius_um * faxen(m.radius_um, m.wall_height_um)
    omega = 2 * math.pi * m.freq
    sign = 1.0 if m.amp_um >= 0 else -1.0
    amp = abs(m.amp_um)

    res = {"bead_x": m.bead_px[0], "bead_y": m.bead_px[1], "axis": m.axis,
           "freq": m.freq, "amp_um": amp, "true_eta": m.true_eta,
           "k_cfg": k, "eta": float("nan"), "eta_err": float("nan"),
           "eta_harm": float("nan"), "eta_amp": float("nan"), "k_eq": float("nan"),
           "phase_deg": float("nan"), "ratio": float("nan"), "r2": float("nan"),
           "n": 0, "ok": False, "flags": ""}

    # --- equipartition from the hold ----------------------------------------
    h = m.hold
    if len(h["t"]) >= 10:
        p = np.asarray(h[i_ax], float) * um
        tt = np.asarray(h["t"], float)
        p = p - np.polyval(np.polyfit(tt, p, 1), tt)
        var = float(np.sum(p * p)) / (len(p) - 2)          # the line fit took 2 dof
        # still biased high by a few % on a short hold (kT/var is convex in var),
        # and trackpy's pixel-locking shrinks var further: a cross-check, not a calibration
        if var > 0:
            res["k_eq"] = kT(m.temperature_K) / var

    # --- lock-in on the drive ------------------------------------------------
    d = m.drive
    t = np.asarray(d["t"], float) - m.exposure_s / 2 - m.frame_latency_s
    x = sign * np.asarray(d[i_ax], float) * um
    keep = t >= m.t_ref + skip_cycles / m.freq
    t, x = t[keep], x[keep]
    if len(t) < max(20, 2 * min_frames_per_cycle):
        res["flags"] = "too few frames"
        return res
    if len(t) < 0.6 * (t[-1] - t[0]) * m.fps:
        flags.append("dropped frames")
    if np.any(np.asarray(d["crowd"])[keep] > 1):
        flags.append("second bead in trap")
    li = lockin(t, x, m.freq, m.t_ref)
    phase, ratio = li["phase"], li["amp"] / amp
    res.update(phase_deg=math.degrees(phase), ratio=ratio, n=li["n"], r2=li["r2"])

    # escaped: the bead strayed from the beam by far more than the waist
    beam = amp * np.sin(omega * (t - m.t_ref))
    base = sign * m.center_px[0 if m.axis == "x" else 1] * um
    if np.max(np.abs(x - base - beam)) > 2.0 * w + 4 * math.sqrt(kT(m.temperature_K) / k):
        flags.append("escaped")
    if ratio < 0.3:
        flags.append("not following (stuck or lost)")
    if not (0 < phase < math.radians(85)):
        flags.append("phase out of range")
    if li["r2"] < 0.3:
        flags.append("noisy fit")

    # --- harmonic estimates --------------------------------------------------
    gamma_lin = k * math.tan(phase) / omega if 0 < phase < math.pi / 2 else float("nan")
    res["eta_harm"] = gamma_lin / gamma_per_eta
    if 0 < ratio < 1:
        res["eta_amp"] = k * math.sqrt(1 / ratio ** 2 - 1) / omega / gamma_per_eta

    # --- Gaussian estimate ---------------------------------------------------
    gammas = phases = np.array([])
    if math.isfinite(gamma_lin):
        try:
            for span in (2.5, 8.0):                 # widen once if the phase is off the grid
                gammas, phases = _model_curve(trap, m.axis, gamma_lin, m.freq, amp,
                                              m.temperature_K, span)
                if len(gammas) >= 3 and phases[0] <= phase <= phases[-1]:
                    break
        except Exception as exc:              # the integrator must not sink a bead
            flags.append(f"model failed: {exc}")
    if len(gammas) >= 3 and phases[0] <= phase <= phases[-1]:
        gamma = math.exp(float(np.interp(phase, phases, np.log(gammas))))
        res["eta"] = gamma / gamma_per_eta
        # error: phase noise from the lock-in residual, through d(ln gamma)/d(phase)
        sig_phase = li["rms"] * math.sqrt(2.0 / max(li["n"], 1)) / max(li["amp"], 1e-12)
        dlg = np.gradient(np.log(gammas), phases)
        res["eta_err"] = res["eta"] * abs(float(np.interp(phase, phases, dlg))) * sig_phase
    else:
        flags.append("phase outside the Gaussian model")

    res["ok"] = not flags
    res["flags"] = "; ".join(flags)
    return res


def summarize(results):
    """Mean +/- standard error of eta over the beads that passed QC."""
    good = np.array([r["eta"] for r in results if r.get("ok") and math.isfinite(r["eta"])])
    if not len(good):
        return {"n": 0, "mean": float("nan"), "sem": float("nan"), "median": float("nan")}
    sem = float(good.std(ddof=1) / math.sqrt(len(good))) if len(good) > 1 else float("nan")
    return {"n": int(len(good)), "mean": float(good.mean()), "sem": sem,
            "median": float(np.median(good))}
