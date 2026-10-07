#!/usr/bin/env python3
"""Optical tweezer viscometer -- sinusoidal drive of trapped beads, Gaussian trap.

    python run.py                         everything simulated, nothing leaves the PC
    python run.py --galvo usb             sim beads, the REAL DG1022Z on this PC's USB
    python run.py --galvo gateway         sim beads, the Pi's AWG through the API
    python run.py --feed gateway --galvo gateway --laser gateway    the real thing

Every source can also be switched live from the panel. Settings: config.yaml.
The Pi's URL and key: .env (or ui/.env), SCOPIO_URL / SCOPIO_API_KEY.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tweezer import config            # noqa: E402
from tweezer.app import App           # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--feed", choices=["sim", "gateway", "file"], default="sim")
    ap.add_argument("--tracker", choices=["trackpy", "truth"], default="trackpy")
    ap.add_argument("--galvo", choices=["off", "gateway", "usb"], default="off",
                    help="where beam commands go; off = visualization only")
    ap.add_argument("--laser", choices=["sim", "gateway"], default="sim",
                    help="the laser relay; gateway = the Pi's real relay")
    ap.add_argument("--video", help="video for --feed file (default viscosity/videos/rec1.mp4)")
    ap.add_argument("--config", help="settings file (default config.yaml next to this script)")
    ap.add_argument("--seed", type=int, help="seed the simulated sample")
    ap.add_argument("--screenshot", help=argparse.SUPPRESS)
    ap.add_argument("--quit-after", type=float, help=argparse.SUPPRESS)
    args = ap.parse_args()

    cfg = config.load(args.config)
    if args.seed is not None:
        cfg.sim.seed = args.seed
    app = App(cfg, feed=args.feed, galvo=args.galvo, laser=args.laser,
              tracker=args.tracker, video=args.video)
    app.run(screenshot=args.screenshot, quit_after=args.quit_after)


if __name__ == "__main__":
    main()
