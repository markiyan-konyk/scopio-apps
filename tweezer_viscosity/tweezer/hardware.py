"""The beam: one controller that every move goes through, real or not.

Controller is the only thing that commands the galvo and the laser. Each command
does two things:
  1. records what the beam does from that moment on (a timeline of DC levels and
     sines per channel, and of the relay) -- the simulator moves the beam from
     this, and the overlay draws the Gaussian where it says;
  2. forwards the command to a backend, if one is attached:
       off      nothing leaves the PC (pure visualization)
       gateway  scope.galvo.call(...) through scopio_client -> the Pi's galvo_node
       usb      the galvo_node's own driver class, opened locally over USB-VISA
     and, separately for the laser relay: sim | gateway.

Because both happen in the same call, the simulated beam is exactly what the
AWG was told, including every wait. The AWG rules live here, so nothing above
can break them:
  * ONE channel per command; when the next command goes to the OTHER channel,
    wait switch_delay_s from the previous write (the box switches mechanically);
  * at least min_interval_s between any two commands (tiny input buffer);
  * |deflection + offset| stays inside +/- range_v at the connector, sines
    included (centre + peak), so the output range relay never flips.

Method names and arguments are the galvo_node driver's (update, sine, amplitude,
dc, position, offsets), so the gateway and USB backends are the same call.
"""

import importlib.util
import math
import os
import threading
import time
from dataclasses import dataclass

from .config import REPO

DRIVER_PATH = os.path.join(REPO, "ros2_ws", "src", "scopio_microscope",
                           "scopio_microscope", "drivers", "dg1022z.py")


class Cancelled(Exception):
    """Stop was pressed: unwind the job, leave the beam safe."""


class Clock:
    """Seconds since the app started, monotonic. Frames, commands and the
    simulator all stamp with this one clock, so phases line up."""

    def __init__(self):
        self.t0 = time.monotonic()

    def now(self):
        return time.monotonic() - self.t0


# =============================================================================
#  Backends
# =============================================================================

class NullGalvo:
    name = "off"

    def __init__(self, offsets=(0.0, 0.0)):
        self._offsets = {"x": float(offsets[0]), "y": float(offsets[1])}

    def call(self, method, *args, **kwargs):
        if method == "offsets":
            return dict(self._offsets)
        if method == "position":
            return {"x": 0.0, "y": 0.0}
        return None

    def close(self):
        pass


class GatewayGalvo:
    """The Pi's galvo_node over the API -- what the final program uses."""
    name = "gateway"

    def __init__(self, scope):
        self.scope = scope
        if not scope.galvo.connected():
            raise RuntimeError("the Pi answers, but its AWG is not connected")

    def call(self, method, *args, **kwargs):
        return self.scope.galvo.call(method, *args, **kwargs)

    def close(self):
        pass


class UsbGalvo:
    """The DG1022Z on this PC's USB, through the SAME driver class the Pi's
    galvo_node loads (paced and locked), loaded from its file in ros2_ws."""
    name = "usb"

    def __init__(self, resource="", offsets=(0.0, 0.0)):
        spec = importlib.util.spec_from_file_location("scopio_dg1022z", DRIVER_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.dev = mod.DG1022Z(resource)
        self.dev._open()
        self.dev.offsets(*offsets)
        self.dev.dcinit()

    def call(self, method, *args, **kwargs):
        return getattr(self.dev, method)(*args, **kwargs)

    def close(self):
        try:
            self.dev._close()
        except Exception:
            pass


class NullLaser:
    name = "sim"

    def set(self, on):
        pass


class GatewayLaser:
    name = "gateway"

    def __init__(self, scope):
        self.scope = scope

    def set(self, on):
        self.scope.laser.set(bool(on))


def connect_scope():
    """A Scopio client from SCOPIO_URL / SCOPIO_API_KEY (.env or ui/.env)."""
    from scopio_client import Scopio        # only needed for the gateway
    url = os.environ.get("SCOPIO_URL")
    key = os.environ.get("SCOPIO_API_KEY", "")
    if not url:
        raise RuntimeError("SCOPIO_URL is not set (tweezer_viscosity/.env or ui/.env)")
    scope = Scopio(url, key)
    scope.health()
    return scope


# =============================================================================
#  What the beam does over time
# =============================================================================

@dataclass(frozen=True)
class Dc:
    v: float                     # deflection, volts

    @property
    def center(self):
        return self.v

    def at(self, t):
        return self.v


@dataclass(frozen=True)
class Sine:
    center: float                # deflection, volts
    amp: float                   # PEAK volts (the AWG is told 2*amp Vpp)
    freq: float
    t0: float                    # clock time of phase 0

    def at(self, t):
        return self.center + self.amp * math.sin(2 * math.pi * self.freq * (t - self.t0))


class Controller:
    def __init__(self, cfg, clock, log=print):
        self.cfg, self.clock, self.log = cfg, clock, log
        self.galvo = NullGalvo(cfg.galvo.usb_offsets_v)
        self.laser_out = NullLaser()
        self.effect_latency = 0.0     # sim only: the beam obeys this long after the command
        self.cancel = threading.Event()
        self._lock = threading.Lock()
        self._io = threading.Lock()   # one command on the wire at a time
        self._tl = {1: [(-math.inf, Dc(0.0))], 2: [(-math.inf, Dc(0.0))]}
        self._laser_tl = [(-math.inf, False)]
        self._last_ch = None
        self._last_io = -math.inf
        self.offsets = {"x": 0.0, "y": 0.0}
        self.writes = 0
        self.last_error = ""

    # --- backends ---------------------------------------------------------
    def attach(self, galvo=None, laser=None):
        """Swap backends (only between jobs). Reads the new galvo's offsets and
        position so the timeline starts where the mirrors really are, and puts
        both channels in DC there -- a sine left running by someone else would
        otherwise keep going under us."""
        if galvo is not None:
            old = self.galvo
            self.galvo = galvo
            if old is not galvo:
                old.close()
            off = galvo.call("offsets") or {"x": 0.0, "y": 0.0}
            pos = galvo.call("position") or {"x": 0.0, "y": 0.0}
            self.offsets = {"x": float(off["x"]), "y": float(off["y"])}
            now = self.clock.now()
            for ch, axis in ((1, "x"), (2, "y")):
                v = float(pos[axis])
                self._check_range(axis, v)
                if galvo.name != "off":
                    self._awg(ch, "dc", ch, offset=round(v + self.offsets[axis], 4))
                self._push(ch, now, Dc(v))
        if laser is not None:
            self.laser_out = laser

    # --- timeline ---------------------------------------------------------
    def _push(self, ch, t, state):
        with self._lock:
            tl = self._tl[ch]
            tl.append((t, state))
            if len(tl) > 64:
                del tl[:-32]

    @staticmethod
    def _lookup(tl, t):
        for ts, s in reversed(tl):
            if ts <= t:
                return s
        return tl[0][1]

    def state(self, ch, t=None):
        with self._lock:
            tl = self._tl[ch]
            return tl[-1][1] if t is None else self._lookup(tl, t)

    def volts_at(self, t):
        with self._lock:
            return (self._lookup(self._tl[1], t).at(t), self._lookup(self._tl[2], t).at(t))

    def laser_at(self, t):
        with self._lock:
            return self._lookup(self._laser_tl, t)

    def laser_is_on(self):
        with self._lock:
            return self._laser_tl[-1][1]

    # --- calibration: image px <-> deflection volts -----------------------
    def px_to_volts(self, x, y):
        g = self.cfg.galvo
        return ((x - g.center_px[0]) / g.px_per_volt_x, (y - g.center_px[1]) / g.px_per_volt_y)

    def volts_to_px(self, vx, vy):
        g = self.cfg.galvo
        return (g.center_px[0] + vx * g.px_per_volt_x, g.center_px[1] + vy * g.px_per_volt_y)

    def beam_px_at(self, t):
        return self.volts_to_px(*self.volts_at(t))

    def beam_px(self):
        """Where the beam rests now (centre of a running sine)."""
        return self.volts_to_px(self.state(1).center, self.state(2).center)

    def in_reach(self, x, y, margin_v=0.0):
        vx, vy = self.px_to_volts(x, y)
        r = self.cfg.galvo.range_v - margin_v
        return abs(vx + self.offsets["x"]) <= r and abs(vy + self.offsets["y"]) <= r

    def _check_range(self, axis, v, peak=0.0):
        out = abs(v + self.offsets[axis]) + abs(peak)
        if out > self.cfg.galvo.range_v + 1e-9:
            raise ValueError(f"{axis}: {out:.3f} V at the connector is outside "
                             f"+/-{self.cfg.galvo.range_v} V")

    # --- waiting ----------------------------------------------------------
    def sleep(self, seconds):
        if seconds > 0 and self.cancel.wait(seconds):
            raise Cancelled()
        if self.cancel.is_set():
            raise Cancelled()

    def _awg(self, ch, method, *args, check_cancel=True, **kwargs):
        """One AWG command, paced. Returns the clock time it took effect (mid-call)."""
        with self._io:
            g = self.cfg.galvo
            gap = g.switch_delay_s if (self._last_ch is not None and ch != self._last_ch) \
                else g.min_interval_s
            wait = self._last_io + gap - self.clock.now()
            if wait > 0:
                if check_cancel:
                    self.sleep(wait)
                else:
                    time.sleep(wait)
            t_a = self.clock.now()
            try:
                self.galvo.call(method, *args, **kwargs)
            except Exception as exc:
                self.last_error = f"{method}: {exc}"
                raise
            t_b = self.clock.now()
            self._last_ch, self._last_io = ch, t_b
            self.writes += 1
            return (t_a + t_b) / 2

    # --- commands ---------------------------------------------------------
    def set_dc(self, ch, v, check_cancel=True):
        axis = "x" if ch == 1 else "y"
        self._check_range(axis, v)
        if isinstance(self.state(ch), Dc):
            t = self._awg(ch, "update", ch, round(v, 4), check_cancel=check_cancel)
        else:                          # a sine is running: back to DC in one command
            t = self._awg(ch, "dc", ch, offset=round(v + self.offsets[axis], 4),
                          check_cancel=check_cancel)
        self._push(ch, t + self.effect_latency, Dc(v))
        return t

    def jump_px(self, x, y):
        """Straight to (x, y): one axis at a time, the channel already selected
        first (saves a switch), unchanged axes not sent at all."""
        vx, vy = self.px_to_volts(x, y)
        self._check_range("x", vx)
        self._check_range("y", vy)
        moves = [(1, vx), (2, vy)]
        if self._last_ch == 2:
            moves.reverse()
        for ch, v in moves:
            if abs(self.state(ch).center - v) > 1e-4:
                self.set_dc(ch, v)

    def carry_px(self, x, y, speed_px_s, max_step_px):
        """Drag a held bead to (x, y): single-axis ramps of steps no bigger than
        max_step_px, no faster than speed_px_s on average."""
        vx, vy = self.px_to_volts(x, y)
        self._check_range("x", vx)
        self._check_range("y", vy)
        order = [1, 2] if self._last_ch != 2 else [2, 1]
        g = self.cfg.galvo
        for ch in order:
            ppv = g.px_per_volt_x if ch == 1 else g.px_per_volt_y
            start = self.state(ch).center
            target = vx if ch == 1 else vy
            dist = abs(target - start) * abs(ppv)
            if dist < 1e-3:
                continue
            dt = max(g.min_interval_s, max_step_px / speed_px_s)
            n = max(1, int(math.ceil(dist / (speed_px_s * dt))))
            for i in range(1, n + 1):
                t_next = self.clock.now() + dt
                self.set_dc(ch, start + (target - start) * i / n)
                self.sleep(t_next - self.clock.now())

    def sine(self, ch, freq, amp_peak_v):
        """Start a sine about the channel's current position. Returns the clock
        time the command took effect -- phase 0 as far as the analysis knows."""
        axis = "x" if ch == 1 else "y"
        c = self.state(ch).center
        self._check_range(axis, c, amp_peak_v)
        t = self._awg(ch, "sine", ch, freq=float(freq), amp=round(2 * amp_peak_v, 5),
                      offset=round(c + self.offsets[axis], 4), phase=0)
        self._push(ch, t + self.effect_latency, Sine(c, amp_peak_v, freq, t + self.effect_latency))
        return t

    def sine_amplitude(self, ch, amp_peak_v, check_cancel=True):
        s = self.state(ch)
        if not isinstance(s, Sine):
            return
        vpp = max(round(2 * amp_peak_v, 5), 0.002)        # the DG1022Z floor
        t = self._awg(ch, "amplitude", ch, vpp=vpp, check_cancel=check_cancel)
        self._push(ch, t + self.effect_latency, Sine(s.center, vpp / 2, s.freq, s.t0))

    def ramp_down(self, ch, steps, duration, check_cancel=True):
        """Shrink a running sine to nothing in `steps`, then hold DC at its
        centre: the bead slows down with the beam instead of being yanked."""
        s = self.state(ch)
        if not isinstance(s, Sine):
            return
        steps = max(1, int(steps))
        for i in range(steps - 1, 0, -1):
            t_next = self.clock.now() + duration / steps
            self.sine_amplitude(ch, s.amp * i / steps, check_cancel=check_cancel)
            wait = t_next - self.clock.now()
            if check_cancel:
                self.sleep(wait)
            elif wait > 0:
                time.sleep(wait)
        self.set_dc(ch, s.center, check_cancel=check_cancel)

    def laser(self, on, check_cancel=True):
        on = bool(on)
        if on == self.laser_is_on():
            return
        try:
            self.laser_out.set(on)
        except Exception as exc:
            self.last_error = f"laser: {exc}"
            raise
        with self._lock:
            self._laser_tl.append((self.clock.now() + self.effect_latency, on))
            if len(self._laser_tl) > 64:
                del self._laser_tl[:-32]
        if check_cancel:
            self.sleep(self.cfg.galvo.relay_delay_s)
        else:
            time.sleep(self.cfg.galvo.relay_delay_s)

    def make_safe(self):
        """After a stop or an error: any sine ramped down to DC, laser off.
        Ignores the cancel flag; never raises."""
        for ch in (1, 2):
            try:
                if isinstance(self.state(ch), Sine):
                    self.ramp_down(ch, 2, 0.2, check_cancel=False)
            except Exception as exc:
                self.log(f"make_safe ch{ch}: {exc}")
        try:
            self.laser(False, check_cancel=False)
        except Exception as exc:
            self.log(f"make_safe laser: {exc}")
