"""A bead in a Gaussian optical trap, in micrometres, piconewtons and seconds.

In these units a stiffness is pN/um, a drag coefficient pN*s/um, and a viscosity
in Pa*s is numerically pN*s/um^2, so gamma = 6*pi*eta*a needs no conversion and
kT at 298 K is 4.11e-3 pN*um.

Inertia is left out on purpose. A 1 um silica bead in water has m/gamma ~ 1e-7 s,
four orders of magnitude below a camera frame, so the motion is overdamped: the
lag behind the beam is drag against the trap's restoring force, nothing else.
"""

import math

import numpy as np

KB = 1.380649e-5            # Boltzmann constant, pN*um/K


def kT(temperature_K):
    return KB * temperature_K


def faxen(a, h):
    """How much a wall raises the drag PARALLEL to it on a sphere of radius a
    whose centre is h above the coverslip (Faxen). h <= 0 switches it off."""
    if not h or h <= 0:
        return 1.0
    if h <= a:
        raise ValueError(f"bead centre height {h} um is inside the bead (radius {a} um)")
    r = a / h
    return 1.0 / (1 - 9 / 16 * r + r ** 3 / 8 - 45 / 256 * r ** 4 - r ** 5 / 16)


def drag(eta, a, h=0.0):
    """Stokes drag coefficient (pN*s/um) of a sphere: 6 pi eta a, wall-corrected."""
    return 6 * math.pi * eta * a * faxen(a, h)


class GaussianTrap:
    """The trap a Gaussian beam makes: U(x, y) = -U0 exp(-2x^2/wx^2 - 2y^2/wy^2).

    wx, wy are the 1/e^2 intensity radii of the spot. The gradient force follows
    the intensity gradient, so the well has the beam's own Gaussian shape. Its
    curvature at the centre is the stiffness everyone quotes, k_x = 4 U0 / wx^2,
    but that only holds near the centre: the restoring force PEAKS at w/2 and
    falls away beyond it. A bead pulled harder than that peak is left behind --
    that is the escape the drive design keeps clear of.

    Built from k_x (what a calibration measures) and the two waists, so an
    elliptical spot has a softer axis: k_y = k_x (wx/wy)^2.
    """

    def __init__(self, k_x, wx, wy=None):
        self.wx = float(wx)
        self.wy = float(wy if wy is not None else wx)
        if self.wx <= 0 or self.wy <= 0:
            raise ValueError("beam waists must be positive")
        self.U0 = float(k_x) * self.wx ** 2 / 4.0

    @classmethod
    def from_cfg(cls, cfg):
        t = cfg.trap
        return cls(t.stiffness_pN_per_um, t.waist_x_um, t.waist_y_um)

    @property
    def k_x(self):
        return 4 * self.U0 / self.wx ** 2

    @property
    def k_y(self):
        return 4 * self.U0 / self.wy ** 2

    def k(self, axis):
        return self.k_x if axis == "x" else self.k_y

    def w(self, axis):
        return self.wx if axis == "x" else self.wy

    def force(self, dx, dy):
        """Force (pN) on a bead displaced (dx, dy) um from the beam centre."""
        e = np.exp(-2 * dx * dx / self.wx ** 2 - 2 * dy * dy / self.wy ** 2)
        return (-4 * self.U0 * dx / self.wx ** 2 * e,
                -4 * self.U0 * dy / self.wy ** 2 * e)

    def intensity(self, dx, dy):
        """Relative intensity 0..1 -- what the overlay draws."""
        return np.exp(-2 * dx * dx / self.wx ** 2 - 2 * dy * dy / self.wy ** 2)

    def escape_force(self, axis):
        """The largest restoring force the trap has along an axis (at w/2), pN."""
        return 2 * self.U0 / self.w(axis) * math.exp(-0.5)

    def depth_kT(self, temperature_K):
        return self.U0 / kT(temperature_K)

    def lag_for_force(self, axis, fraction):
        """Displacement (um, < w/2) at which the restoring force reaches
        `fraction` of escape_force(). Bisection: the force rises monotonically
        from the centre to w/2."""
        fraction = min(max(fraction, 0.0), 1.0)
        lo, hi = 0.0, 0.5
        for _ in range(60):
            u = (lo + hi) / 2
            if u * math.exp(-2 * u * u) / (0.5 * math.exp(-0.5)) < fraction:
                lo = u
            else:
                hi = u
        return lo * self.w(axis)

    def equipartition_k(self, axis, temperature_K, n=201):
        """The stiffness an equipartition (or power-spectrum) calibration would
        report for this well: kT / <x^2> under the Boltzmann distribution.

        Softer than k_x: a trapped bead explores sigma^2 ~ kT/k around the
        centre, where the Gaussian is already flattening. Exact (numerical
        integral over the well out to 1.5 w), not an approximation.
        """
        kt = kT(temperature_K)
        xs = np.linspace(-1.5 * self.wx, 1.5 * self.wx, n)
        ys = np.linspace(-1.5 * self.wy, 1.5 * self.wy, n)
        X, Y = np.meshgrid(xs, ys, indexing="ij")
        u = -self.U0 * np.exp(-2 * X * X / self.wx ** 2 - 2 * Y * Y / self.wy ** 2)
        p = np.exp(-(u - u.min()) / kt)
        q = X if axis == "x" else Y
        return kt / float((p * q * q).sum() / p.sum())


def design_drive(trap, axis, gamma_guess, gamma_max, fps, min_frames_per_cycle,
                 safety, freq=None, amp=None):
    """Pick the sine for one measurement, from the Gaussian.

    Frequency: the corner f_c = k / (2 pi gamma) gives the biggest phase change
    per change in viscosity, but the camera must still see a cycle in
    `min_frames_per_cycle` frames, so the lower of the two.

    Amplitude: the bead lags the beam by A wt/sqrt(1+(wt)^2), wt = omega*gamma/k.
    That lag is what is measured AND what can lose the bead, so it is sized for
    the most viscous fluid we expect (gamma_max): the restoring force at the
    peak lag stays at `safety` of the trap's escape force.

    `freq`/`amp` override the automatic choice. Returns a dict of the choice
    and what to expect at gamma_guess.
    """
    k = trap.k(axis)
    auto_f = freq is None
    if auto_f:
        freq = min(k / (2 * math.pi * gamma_guess), fps / float(min_frames_per_cycle))
    omega = 2 * math.pi * freq
    lag_max = trap.lag_for_force(axis, safety)
    wt_max = omega * gamma_max / k
    if amp is None:
        amp = lag_max * math.sqrt(1 + wt_max ** 2) / wt_max
    wt = omega * gamma_guess / k
    lag = amp * wt / math.sqrt(1 + wt * wt)
    lag_worst = amp * wt_max / math.sqrt(1 + wt_max ** 2)
    return {
        "freq": freq, "amp_um": amp, "auto_freq": auto_f,
        "phase_deg": math.degrees(math.atan(wt)),
        "lag_um": lag, "lag_worst_um": lag_worst, "lag_max_um": lag_max,
        "force_fraction": (k * lag_worst * math.exp(-2 * (lag_worst / trap.w(axis)) ** 2)
                           / trap.escape_force(axis)),
        "corner_hz": k / (2 * math.pi * gamma_guess),
    }


def carry_speed(trap, gamma_max, safety):
    """Fastest a held bead may be dragged (um/s): drag stays at `safety` of the
    weaker axis's escape force for the most viscous fluid we expect."""
    return safety * min(trap.escape_force("x"), trap.escape_force("y")) / gamma_max


def driven_response(k, w, gammas, freq, amp, periods=8, keep=3):
    """First harmonic of a noise-free bead in a 1-D Gaussian well (stiffness k at
    the centre, waist w) whose centre moves as amp*sin(2 pi f t) from t = 0,
    the bead starting at the centre. Vectorized over `gammas`.

    Returns (ratio, phase): bead ~ ratio*amp*sin(2 pi f t - phase). In the
    harmonic limit that is 1/sqrt(1+(wt)^2) and atan(wt); with a real Gaussian
    and a lag comparable to w the well is softer than k and the phase larger,
    which is exactly what this captures. RK4, at least 4 steps per tau.
    """
    gammas = np.atleast_1d(np.asarray(gammas, float))
    u0 = k * w * w / 4
    omega = 2 * math.pi * freq
    tau_min = float(gammas.min()) / k
    steps = int(min(20000, max(256, math.ceil(4 / (freq * tau_min)))))
    dt = 1.0 / (freq * steps)

    def vel(x, t):
        d = x - amp * math.sin(omega * t)
        return -4 * u0 * d / (w * w) * np.exp(-2 * d * d / (w * w)) / gammas

    x = np.zeros_like(gammas)
    s = np.zeros_like(gammas)
    c = np.zeros_like(gammas)
    start = (periods - keep) * steps
    for i in range(periods * steps):
        t = i * dt
        k1 = vel(x, t)
        k2 = vel(x + 0.5 * dt * k1, t + 0.5 * dt)
        k3 = vel(x + 0.5 * dt * k2, t + 0.5 * dt)
        k4 = vel(x + dt * k3, t + dt)
        x = x + dt / 6 * (k1 + 2 * k2 + 2 * k3 + k4)
        if i + 1 > start:
            tt = (i + 1) * dt
            s += x * math.sin(omega * tt)
            c += x * math.cos(omega * tt)
    n = keep * steps
    a, b = 2 * s / n, 2 * c / n
    return np.hypot(a, b) / amp, np.arctan2(-b, a)


def thermal_response(trap, axis, gammas, freq, amp, temperature_K,
                     particles=384, periods=10, keep=7, seed=0):
    """driven_response() with thermal motion: the mean of an ensemble of beads
    diffusing in the full 2-D Gaussian well while it oscillates along `axis`.

    This is the model the analysis fits, because it is the same physics as the
    simulator: the jiggling bead feels a softer well than k (about 10% softer
    for a 30 kT trap) and a deterministic or mean-field model misses part of
    that. Common random numbers -- every gamma sees the same noise sequence --
    keep the curve smooth in gamma, so it can be interpolated. Heun steps of at
    most tau/10, matching the simulator.
    """
    gammas = np.atleast_1d(np.asarray(gammas, float))
    rng = np.random.default_rng(seed)
    kt = kT(temperature_K)
    k = max(trap.k_x, trap.k_y)
    omega = 2 * math.pi * freq
    steps = int(min(4000, max(64, math.ceil(10 * k / (freq * float(gammas.min()))))))
    dt = 1.0 / (freq * steps)
    G, P = len(gammas), int(particles)
    sd = np.sqrt(2 * kt / gammas * dt)[:, None]
    mob = (1.0 / gammas)[:, None]
    i_ax = 0 if axis == "x" else 1
    # start in equilibrium (near enough: the harmonic Boltzmann cloud)
    x = np.broadcast_to(rng.normal(0, math.sqrt(kt / trap.k_x), P), (G, P)).copy()
    y = np.broadcast_to(rng.normal(0, math.sqrt(kt / trap.k_y), P), (G, P)).copy()
    s = np.zeros(G)
    c = np.zeros(G)
    start = (periods - keep) * steps

    def vel(px, py, t):
        bx = amp * math.sin(omega * t)
        if i_ax == 0:
            fx, fy = trap.force(px - bx, py)
        else:
            fx, fy = trap.force(px, py - bx)
        return fx * mob, fy * mob

    for i in range(periods * steps):
        t = i * dt
        nz = rng.standard_normal((2, P))
        kx, ky = sd * nz[0], sd * nz[1]
        vx0, vy0 = vel(x, y, t)
        vx1, vy1 = vel(x + vx0 * dt + kx, y + vy0 * dt + ky, t + dt)
        x += 0.5 * (vx0 + vx1) * dt + kx
        y += 0.5 * (vy0 + vy1) * dt + ky
        if i + 1 > start:
            tt = (i + 1) * dt
            m = (x if i_ax == 0 else y).mean(axis=1)
            s += m * math.sin(omega * tt)
            c += m * math.cos(omega * tt)
    n = keep * steps
    a, b = 2 * s / n, 2 * c / n
    return np.hypot(a, b) / amp, np.arctan2(-b, a)


# =============================================================================
#  The simulated sample
# =============================================================================

class BeadSim:
    """Beads (and clumps of them) diffusing in a fluid, pulled by the beam.

    Bodies move as rigid units: a clump of n beads translates together with n
    times the drag of one (rough, but a clump only has to look and act wrong
    enough to be rejected). Stuck bodies never move. Positions are um in the
    image plane, origin at the image's top-left.

    advance() integrates the overdamped Langevin equation
        dx = F_trap/gamma dt + sqrt(2 kT/gamma dt) N(0,1) + drift dt
    with sub-steps of at most tau/10 for bodies near the beam, and one exact
    Brownian step for the rest (no force reaches them).
    """

    def __init__(self, cfg, rng=None):
        self.cfg = cfg
        self.rng = rng or np.random.default_rng(cfg.sim.seed)
        self.trap = GaussianTrap.from_cfg(cfg)
        self.spawn()

    # --- setup -------------------------------------------------------------
    def spawn(self):
        cfg, rng = self.cfg, self.rng
        um = cfg.camera.um_per_px
        w, h = cfg.camera.width * um, cfg.camera.height * um
        blob = cfg.tracking.diameter * um            # apparent bead size, um
        margin = 2 * blob
        pos, members, body_of, n_of, mobile = [], [], [], [], []
        tries = 0
        while len(pos) < cfg.sim.n_beads and tries < 20000:
            tries += 1
            p = rng.uniform([margin, margin], [w - margin, h - margin])
            if any(np.hypot(*(p - q)) < 2.5 * blob for q in pos):
                continue
            n = 1
            if rng.random() < cfg.sim.clump_fraction:
                n = int(rng.integers(2, 4))
            # members touch: a chain/triangle of beads one apparent diameter apart
            offs = [np.zeros(2)]
            for _ in range(n - 1):
                ang = rng.uniform(0, 2 * np.pi)
                offs.append(offs[-1] + 0.95 * blob * np.array([np.cos(ang), np.sin(ang)]))
            offs = np.array(offs) - np.mean(offs, axis=0)
            b = len(pos)
            pos.append(p)
            for o in offs:
                members.append(o)
                body_of.append(b)
            n_of.append(n)
            mobile.append(rng.random() >= cfg.sim.stuck_fraction)
        self.pos = np.array(pos, float).reshape(-1, 2)
        self.offsets = np.array(members, float).reshape(-1, 2)
        self.body_of = np.array(body_of, int)
        self.n = np.array(n_of, int)
        self.mobile = np.array(mobile, bool)

    def gamma(self):
        g1 = drag(self.cfg.sim.viscosity_Pa_s, self.cfg.bead.radius_um,
                  self.cfg.fluid.wall_height_um)
        return g1 * self.n

    def members_um(self):
        return self.pos[self.body_of] + self.offsets

    # --- dynamics ----------------------------------------------------------
    def advance(self, t0, t1, beam):
        """Move every body from time t0 to t1. beam(t) -> (on, x_um, y_um)."""
        dt_total = t1 - t0
        if dt_total <= 0 or not len(self.pos):
            return
        self.trap = GaussianTrap.from_cfg(self.cfg)     # the UI may have changed it
        trap = self.trap
        kt = kT(self.cfg.fluid.temperature_K)
        gamma = self.gamma()
        diff = kt / gamma
        drift = np.asarray(self.cfg.sim.drift_um_s, float)

        samples = [beam(t0 + dt_total * i / 6) for i in range(7)]
        near = np.zeros(len(self.pos), bool)
        reach = 4 * max(trap.wx, trap.wy)
        mem = self.members_um()
        for (on, bx, by), nxt in zip(samples, samples[1:] + samples[-1:]):
            if not on:
                continue
            r = reach + math.hypot(nxt[1] - bx, nxt[2] - by)
            d = np.hypot(mem[:, 0] - bx, mem[:, 1] - by)
            near[self.body_of[d < r]] = True
        near &= self.mobile

        far = self.mobile & ~near
        if far.any():
            sd = np.sqrt(2 * diff[far] * dt_total)[:, None]
            self.pos[far] += sd * self.rng.standard_normal((far.sum(), 2)) + drift * dt_total

        if not near.any():
            return
        idx = np.flatnonzero(near)
        sel = np.isin(self.body_of, idx)
        m_body = np.searchsorted(idx, self.body_of[sel])     # member -> row in idx
        m_off = self.offsets[sel]
        g = gamma[idx]
        dmax = min(1e-3, 0.1 * float(g.min()) / max(trap.k_x, trap.k_y))
        n_sub = max(1, int(math.ceil(dt_total / dmax)))
        h = dt_total / n_sub
        sd = np.sqrt(2 * diff[idx] * h)[:, None]
        p = self.pos[idx].copy()

        def vel(q, t):
            on, bx, by = beam(t)
            if not on:
                return 0.0
            m = q[m_body] + m_off
            fx, fy = trap.force(m[:, 0] - bx, m[:, 1] - by)
            f = np.zeros_like(q)
            np.add.at(f, m_body, np.column_stack([fx, fy]))
            return f / g[:, None]

        # Heun (stochastic RK2): plain Euler at h = tau/10 shifts the effective
        # relaxation time by ~5%, and that shift IS the measured quantity.
        for i in range(n_sub):
            t = t0 + i * h
            kick = drift * h + sd * self.rng.standard_normal(p.shape)
            v0 = vel(p, t)
            v1 = vel(p + v0 * h + kick, t + h)
            p = p + 0.5 * (v0 + v1) * h + kick
        self.pos[idx] = p

    def truth_px(self):
        """[(x_px, y_px, n_members), ...] per body, for the TRUTH tracker."""
        um = self.cfg.camera.um_per_px
        return [(x / um, y / um, int(n)) for (x, y), n in zip(self.pos, self.n)]
