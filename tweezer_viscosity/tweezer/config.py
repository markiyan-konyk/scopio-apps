"""Settings: config.yaml merged over DEFAULTS, plus .env for the Pi's URL and key.

Everything is a nested SimpleNamespace (cfg.trap.waist_x_um), so the UI can edit
a value in place and every module sees the change on its next read. `null` in
the YAML means "auto" wherever a comment says so.
"""

import copy
import os
from types import SimpleNamespace

import yaml

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # tweezer_viscosity/
REPO = os.path.dirname(HERE)

DEFAULTS = {
    "camera": {
        "um_per_px": 0.5,          # objective + sensor calibration
        "fps": 30.0,               # frame rate of the feed (sim renders at this)
        "width": 640,
        "height": 480,
        "exposure_s": 0.01,        # a frame shows the bead mid-exposure
        "frame_latency_s": 0.0,    # stamp-to-capture delay of a REAL feed
    },
    "bead": {
        "radius_um": 0.5,          # the real radius; the image blob is much bigger
    },
    "fluid": {
        "temperature_K": 298.15,
        "wall_height_um": 0.0,     # bead centre above the coverslip; 0 = no Faxen correction
    },
    "trap": {                      # THE GAUSSIAN -- calibrate these on the rig
        "stiffness_pN_per_um": 0.5,    # k along x at the centre
        "waist_x_um": 1.0,             # 1/e^2 intensity radius along x
        "waist_y_um": 1.0,             # ... and along y (ellipticity)
    },
    "galvo": {
        "px_per_volt_x": 160.0,    # image px per volt of CH1 (negative if flipped)
        "px_per_volt_y": 160.0,    # image px per volt of CH2
        "center_px": [320.0, 240.0],   # where 0 V deflection lands in the image
        "range_v": 2.0,            # |deflection + offset| at the connector stays inside this
        "switch_delay_s": 0.2,     # wait when the next command goes to the OTHER channel
        "min_interval_s": 0.02,    # between any two AWG commands (driver paces at 1/50 s)
        "relay_delay_s": 0.15,     # laser relay settle after on/off
        "usb_offsets_v": [0.0, 0.0],   # trims for the USB backend (the Pi node has its own)
        "usb_resource": "",        # VISA resource for the USB backend; "" = first Rigol
    },
    "measure": {
        "axis": "x",
        "freq_hz": None,           # null = auto
        "amplitude_um": None,      # null = auto (peak, in the sample plane)
        "cycles": 20,
        "hold_s": 3.0,             # trapped, beam still: equipartition stiffness check
        "capture_s": 0.8,          # laser on -> wait for the bead to fall in
        "settle_s": 0.5,           # after the drive stops, before release
        "rampdown_steps": 4,
        "rampdown_s": 0.6,
        "skip_cycles": 1,          # transient at the start of the drive
        "safety": 0.5,             # peak bead lag may use this fraction of the escape force
        "min_frames_per_cycle": 6,
        "eta_guess_Pa_s": 8.9e-4,  # picks the frequency
        "eta_max_Pa_s": 2.0e-3,    # sizes the amplitude: safe up to this viscosity
        "max_beads": 10,
    },
    "select": {
        "min_separation_px": 40.0,
        "edge_margin_px": 24.0,
        "mass_tolerance": 0.6,     # mass > (1+tol) x median -> clump
        "size_tolerance": 0.35,    # size > (1+tol) x median -> clump
        "max_ecc": 0.35,
    },
    "tracking": {
        "diameter": 11,
        "minmass": 800.0,
        "channel": 1,              # BGR channel trackpy looks at (green)
        "search_range": 6.0,
        "memory": 3,
        "roi_px": 48,              # half-size of the box tracked during a measurement
        "truth_noise_px": 0.05,    # TRUTH tracker: added localisation noise
    },
    "sim": {
        "n_beads": 24,
        "clump_fraction": 0.15,
        "stuck_fraction": 0.05,
        "viscosity_Pa_s": 8.9e-4,  # the answer the analysis has to recover
        "awg_latency_s": 0.0,      # the AWG acts this long after the command returns
        "drift_um_s": [0.0, 0.0],
        "seed": None,
    },
}


def _ns(d):
    return SimpleNamespace(**{k: _ns(v) if isinstance(v, dict) else v for k, v in d.items()})


def to_dict(ns):
    return {k: to_dict(v) if isinstance(v, SimpleNamespace) else v
            for k, v in vars(ns).items()}


def _merge(base, over):
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path=None):
    """DEFAULTS, overlaid by config.yaml (or `path`) when it exists."""
    data = copy.deepcopy(DEFAULTS)
    path = path or os.path.join(HERE, "config.yaml")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            _merge(data, yaml.safe_load(fh) or {})
    return _ns(data)


def load_dotenv(path=None):
    """KEY=VALUE lines into os.environ; a real environment variable wins.
    Falls back to ui/.env, which already holds this Pi's URL and key."""
    for p in ([path] if path else [os.path.join(HERE, ".env"), os.path.join(REPO, "ui", ".env")]):
        if not p or not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
        return p
    return None
