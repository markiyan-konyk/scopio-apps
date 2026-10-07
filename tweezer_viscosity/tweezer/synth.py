"""Synthetic microscope frames that trackpy treats like the real ones.

Modelled on viscosity/videos/rec1.mp4 (640x480): a teal background (BGR ~ 84,
98, 3) with a slow brightness gradient, a dark vignette corner, a few static
dark specks of dirt, ~1.5 counts of noise, and beads drawn as a bright Gaussian
core (sigma ~1.8 px, +120 in green) inside a faint dark ring at ~5 px. Clumps
are simply their member beads drawn touching.
"""

import numpy as np

CORE = np.array([70.0, 120.0, 75.0])      # BGR peak of the bright core
RING = np.array([-18.0, -24.0, -2.0])     # BGR depth of the dark ring
CORE_SIGMA = 1.8
RING_R, RING_SIGMA = 5.0, 0.9
PATCH = 9                                  # half-size of a bead stamp, px


class FrameSynth:
    def __init__(self, width, height, rng=None):
        self.w, self.h = int(width), int(height)
        self.rng = rng or np.random.default_rng()
        self.background = self._background()

    def _background(self):
        h, w, rng = self.h, self.w, self.rng
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        base = np.array([84.0, 98.0, 3.0], np.float32)
        grad = 1.0 + 0.10 * (xx / w - 0.5) - 0.06 * (yy / h - 0.5)
        img = base[None, None, :] * grad[..., None]
        # dark corner, like the edge of the field stop in the real footage
        corner = np.clip(1.0 - np.hypot(xx / w, (h - yy) / h) / 0.35, 0, 1) ** 2
        img *= (1.0 - 0.85 * corner)[..., None]
        # static dark specks (dirt on the optics): dark, so trackpy ignores them
        for _ in range(25):
            cx, cy = rng.uniform(0, w), rng.uniform(0, h)
            s = rng.uniform(1.0, 2.5)
            d = np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * s * s))
            img -= (d * rng.uniform(8, 25))[..., None] * np.array([0.8, 1.0, 0.2], np.float32)
        return img

    def render(self, beads_px):
        """beads_px: (N, 2) array of bead (member) centres in px. -> BGR uint8."""
        img = self.background.copy()
        r = np.arange(-PATCH, PATCH + 1, dtype=np.float32)
        for x, y in np.asarray(beads_px, float).reshape(-1, 2):
            ix, iy = int(round(x)), int(round(y))
            x0, x1 = max(ix - PATCH, 0), min(ix + PATCH + 1, self.w)
            y0, y1 = max(iy - PATCH, 0), min(iy + PATCH + 1, self.h)
            if x0 >= x1 or y0 >= y1:
                continue
            dx = (r[x0 - ix + PATCH:x1 - ix + PATCH] + ix - x)[None, :]
            dy = (r[y0 - iy + PATCH:y1 - iy + PATCH] + iy - y)[:, None]
            rr = np.sqrt(dx * dx + dy * dy)
            core = np.exp(-rr * rr / (2 * CORE_SIGMA ** 2))
            ring = np.exp(-(rr - RING_R) ** 2 / (2 * RING_SIGMA ** 2))
            img[y0:y1, x0:x1] += core[..., None] * CORE + ring[..., None] * RING
        img += self.rng.normal(0.0, 1.5, img.shape).astype(np.float32)
        return np.clip(img, 0, 255).astype(np.uint8)
