# Hardware rules

What the instruments physically demand from every caller. Every app and every agent should read this.

The nodes on the Pi enforce **no range limits** on the stage, the galvo or the temperature. Your app is the limit. When unsure, move in small steps and look.

## Instrument buffers: 50 commands per second

The Rigol DG1022Z (galvo) and the Wavelength TC10 LAB (temperature) have tiny input buffers. Past about 60 commands/s they lag seconds behind what they are told.

- The Pi paces each instrument to at most **50 commands/s**, across every client at once (`MIN_INTERVAL_S = 1/50` in each driver).
- Faster calls **queue; they do not fail**. But a service call waits at most 10 s by default, so a long queue ends in a 504.
- Don't loop small calls. Prefer one driver method that does the whole job (an arbitrary-waveform `upload()`, a `move()` ramp) over many `update()`s.
- One method can cost several commands: `dcinit()` sends four, `sinupdate()` three, and the temperature node's own status poll costs five every second.
- The UI, the MCP agent and your script share the same budget.

## Galvo: one channel at a time

Commanding the other channel (X → Y or Y → X) makes a mechanical change inside the AWG, and that takes time.

- Move one axis, wait, then move the other.
- `scope.galvo.move_xy(x, y)` does this. It sends only the axes that changed, so an unchanged axis costs no channel switch.
- If you call `update()` yourself, wait between channels.

## Galvo: stay inside ±2 V

The AWG's output has one range for |connector voltage| ≤ 2 V. Crossing ±2 V in either direction flips a mechanical relay. That is slow, and it wears the relay.

- Work inside ±2 V when you can.
- Never plan paths, scans or waveforms that oscillate across ±2 V.
- Wait longer after a move that crosses it.
- The connector voltage is **deflection + offset**. For a sine or arbitrary waveform, the peak is offset + Vpp/2.

`move_xy` waits after each axis:

| Constant on `_Galvo` | Default | Used |
|---|---|---|
| `AXIS_SETTLE_S` | 0.2 s | after each single-axis move |
| `RANGE_SETTLE_S` | 0.5 s | after a move that crossed ±`RANGE_V` |
| `RANGE_V` | 2.0 V | the range boundary, at the connector |

These waits are **untuned guesses**. They still need measuring on the rig. Override them per call with `move_xy(x, y, axis_settle_s=..., range_settle_s=...)`.

## Galvo: positions are deflections, with no readback

- `update(ch, val)` takes a deflection from the per-axis offset (`offsets()`). `val = 0` means centred, which is 0 V only if the offset is 0.
- `offsets()` is held in the galvo node's memory. It starts at 0 and resets when the node restarts.
- `position()` is the last **commanded** deflection. The DG1022Z has no position readback; it reflects every client's writes, but not a hand on the front panel.
- The plain instrument methods (`sine`, `dc`, `offset`, …) take raw connector volts and bypass this bookkeeping.

## Stage

- Units are Sangaboard **steps**, open-loop. There is no homing and no encoder.
- The origin is wherever the stage was when the stage node started, and it resets when the node restarts.
- `dx` / `dy` pan across the sample. `dz` is **focus**, along the optical axis.
- On this rig +x moves the picture **left** and +y moves it **up**. That is a camera-mounting fact; remounting the camera changes it.
- Micrometres come only from the calibration (`steps_per_um_*`).

## Camera

- A frame cannot be shorter than its exposure. A long exposure lowers the frame rate.
- Switching sensor mode (`detail` ↔ `fast`) interrupts the video for a moment and changes the frame size, and so the µm per pixel. Use `scope.calibration.um_per_px_now()`.
- Use the **measured** frame rate for timing, never the requested one.

## Temperature

- A setpoint is only a stored number. It heats or cools nothing until the output is enabled: `scope.temperature.output(True)`.
- Reaching a setpoint takes minutes, and the sample lags the sensor. Watch `in_tolerance` in `temperature/status`, then dwell before you trust the number.
- Set the current and temperature limits (`set_current_limits`, `set_temperature_limits`) before enabling the output.
- Restarting the node leaves the TEC output as it was.

## Laser

- An unknown state (`scope.laser.is_on()` returns `None`) is **ON**. Treat it as live.
- Switch the laser off when you are done, in a `finally`.
- `laser.on()`, `laser.off()` and `laser.set()` raise if the relay refused. A failed "off" never looks like a successful one.

## When an instrument is stuck

- `connected: false` on one node means that hardware is absent or unplugged. Everything else still works.
- `scope.instrument(name).reconnect()` re-opens an instrument.
- An error mentioning `ConnectHung` or "stuck inside the USB stack" needs a person to replug the box. Do not retry it in a loop.

## Next

- [BUILDING_APPS.md](BUILDING_APPS.md): recipes that follow these rules.
- [API_REFERENCE.md](API_REFERENCE.md#instruments): the instrument methods.
