# Optical tweezer viscometer

Measures a fluid's viscosity by trapping isolated beads with the laser and
shaking the trap sinusoidally along one axis. Drag makes the bead lag the beam;
the size of that lag (its phase), against a calibrated Gaussian trap, gives η.

It is the real program and its test harness in one window: every stage can be
real or simulated, independently.

| Switch  | Options | |
|---|---|---|
| Feed    | `SIM` · `GATEWAY` · `FILE` | synthetic beads + physics · the Pi's camera · a recorded video |
| Tracker | `TRACKPY` · `TRUTH` | trackpy on the frames (always, real or fake) · the simulator's own positions |
| Galvo   | `OFF` · `GATEWAY` · `USB` | visualization only · the Pi's AWG via `scopio_client` · a DG1022Z on this PC |
| Laser   | `SIM` · `GATEWAY` | simulated relay · the Pi's laser relay |

The Gaussian beam is **always** simulated and drawn: the simulated beads feel
it, and over a real feed it shows where the laser should be.

```bash
pip install -r tweezer_viscosity/requirements.txt
python tweezer_viscosity/run.py                   # all simulated
python tweezer_viscosity/run.py --galvo usb       # sim beads, real AWG on USB: watch the laser move
python tweezer_viscosity/run.py --feed gateway --galvo gateway --laser gateway   # the real thing
```

The Pi's address and key come from `tweezer_viscosity/.env`, or from `ui/.env`
if that already exists (`SCOPIO_URL`, `SCOPIO_API_KEY`).

**Mouse:** left-click a bead = grab it (laser off → jump → laser on);
right-click = drag the held bead there at the safe speed (laser off: just
move the beam). **Keys:** `A` run all · `M` measure the held bead · `L` laser ·
`S`/`Space` stop · `N` new sim beads · `T` show sim truth · `Esc` quit.

## What one measurement does

1. **Survey** with the laser off; trackpy finds every bead. A bead is *good*
   if nothing else is within `min_separation_px`, it is not a clump (mass/size/
   eccentricity, and touching members show up as separate close features),
   it is away from the edge, and the galvo can reach it within ±2 V.
2. **Grab**: laser off, jump the galvo there one axis at a time, look again
   (it diffused during the jump) and correct, laser on, wait `capture_s`,
   check the bead is in the trap and alone.
3. **Hold** `hold_s`: the variance gives an equipartition stiffness (a cross-check).
4. **Drive**: a sine on CH1 (x) or CH2 (y) about the bead, `cycles` cycles.
5. **Slow down**: ramp the sine amplitude down in steps, then DC; settle.
6. **Release**: laser off. Survey again (beads wander ~7 px in 10 s) and take
   the nearest good bead not yet measured.

Every bead goes to `runs/<timestamp>/results.csv` with its raw trace
(`bead_NNN.npz`), so it can be re-analyzed later.

## The physics

`tweezer/physics.py`, in µm, pN and s:

- **Gaussian trap**: U(x,y) = −U₀·exp(−2x²/wₓ² − 2y²/w_y²). Configured by the
  centre stiffness k = 4U₀/w² and the two waists (an elliptical spot is fine).
  The restoring force peaks at w/2. Beyond that a dragged bead is lost.
- **Drive design** (`design_drive`): the frequency is the trap corner
  k/(2πγ), capped so the camera sees ≥ `min_frames_per_cycle` frames per cycle.
  The amplitude keeps the bead's peak lag at `safety` × the escape force for
  the most viscous fluid expected (`eta_max_Pa_s`). The panel shows the
  expected phase and turns red when an override comes too close to escape.
- **Simulator**: overdamped Langevin (Heun steps ≤ τ/10) in the 2-D Gaussian
  well with Brownian noise, clumps (n× drag) and stuck beads. Inertia is
  left out: m/γ ≈ 10⁻⁷ s for a 1 µm bead, far below anything a camera sees.
- **Analysis** (`tweezer/analysis.py`): a lock-in fit at the drive frequency
  (with linear drift) gives the bead's phase lag. The harmonic formula
  tan φ = ωγ/k over-reads η once the lag reaches the soft part of the Gaussian,
  and the bead's own thermal jiggling softens the well by another ~10%. So η
  comes from matching the phase against a Monte-Carlo model of beads in the
  same Gaussian well. The harmonic number is shown alongside for comparison.

On simulated data the Gaussian model recovers η to within a few %; the
harmonic formula reads 10–35% high (see the tests).

## AWG rules (enforced in `tweezer/hardware.py`, nowhere else)

- One channel per command. Before a command to the *other* channel, it waits
  `switch_delay_s` after the last write.
- At least `min_interval_s` between any two commands (tiny input buffer).
- |deflection + offset| ≤ `range_v` (2 V) at the connector, including a
  sine's peak, so the output range relay never flips.
- Commands are the galvo_node driver's own methods (`update`, `sine`,
  `amplitude`, `dc`), so `GATEWAY` and `USB` send identical SCPI.

## Before trusting it on the rig

Placeholders in `config.yaml` that the real setup must measure:

- **The Gaussian**: `trap.stiffness_pN_per_um`, `waist_x_um`, `waist_y_um`.
  `stiffness` is the *bare* centre curvature. An equipartition or power-spectrum
  calibration reports the thermally softened value; the panel shows that
  conversion ("equipartition k").
- **Galvo ↔ image**: `galvo.px_per_volt_x/y` (sign included), `center_px`.
- `camera.um_per_px`, `fps`, `exposure_s`.
- **Timing, the biggest risk.** The phase is measured against the moment the
  sine command returned, and frames are stamped when they arrive. On the real
  rig, AWG latency and camera latency both read as extra lag. 10 ms of
  unaccounted latency inflates η by >20% at these settings. Use the
  *AWG latency* knob in the sim to see it happen. Measure `camera.frame_latency_s`,
  or better, image the laser spot and reference the phase to it.
- `fluid.wall_height_um` near the coverslip (Faxén correction).

## Files

| | |
|---|---|
| `run.py` | entry point / CLI |
| `config.yaml` | every setting (defaults in `tweezer/config.py`) |
| `tweezer/physics.py` | Gaussian trap, drive design, response models, bead simulator |
| `tweezer/synth.py` | synthetic frames that look like `viscosity/videos/rec1.mp4` |
| `tweezer/tracking.py` | trackpy + linking, bead classification, the tracking thread |
| `tweezer/hardware.py` | Controller (beam timeline + AWG rules), galvo/laser backends |
| `tweezer/routine.py` | the measurement program, result logging |
| `tweezer/analysis.py` | lock-in, harmonic and Gaussian η, QC |
| `tweezer/feeds.py` | sim / gateway / file frame sources |
| `tweezer/app.py` | pygame UI |
| `test_tweezer.py` | `python -m pytest tweezer_viscosity/test_tweezer.py` (no hardware) |
