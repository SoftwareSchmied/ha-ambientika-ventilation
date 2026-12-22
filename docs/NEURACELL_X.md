# NeuraCell-X protection

Optional radon protection and dew-point ventilation control. Back to the [README](../README.md).

NeuraCell-X is an optional protection layer: **radon protection** and
**dew-point ventilation control**. It is off by default and creates no entity
until you choose a source. **It is untested on real hardware** (the author has
neither a radon meter nor a dew-point controller). Use it as a convenience and
never as your only radon or moisture safeguard.

**Configure** opens a menu with four pages: **General** (the options described
elsewhere in the documentation), **Averaging per unit**, **NeuraCell-X radon
protection** and **NeuraCell-X dew-point control**. Each page saves on its own
and keeps the options of the others.

## Radon protection

Sources (use either or both): one or more sensors in Bq/m³ (the highest value
counts; pCi/L is converted) and/or a binary entity that is on while a radon
alarm is active. Protection starts at the threshold (default 300 Bq/m³, 50 to
1000) and ends when the value is below threshold minus hysteresis (default 50); with
a hysteresis of 0 it ends only when the value falls below the threshold.
Either source keeps the protection on. While it is active every controllable
unit (masters and Gemini units; slaves follow their master) runs **Intake** at
the chosen fan speed (low, medium or high). Afterwards each unit gets back the
mode, fan speed and humidity level it had before (its baseline).

A radon meter that comes back from unavailable and reports 0 within three
minutes is ignored, because such meters report 0 until they have measured. A
meter counts as disconnected after the meter timeout (default 30 minutes; 0 =
as soon as it is unavailable). A lost meter never ends an alarm by itself.
The hysteresis must be smaller than the threshold. A source that keeps its
value but never reports it again also counts as disconnected after the meter
timeout; a state report of an unchanged value keeps it connected.

## Dew-point control

Choose exactly one source:

- a **block entity** (on = do not ventilate),
- a **dew-point controller entity** (on while it ventilates, so off = do not
  ventilate), or
- **four sensors** (indoor and outdoor temperature and humidity): ventilation
  is blocked when the outdoor dew point is at or above the indoor dew point
  minus the margin (default 1.0 °C) and released when it is at or below that
  value minus the hysteresis (default 0.5 °C). A humidity outside 0 to 100 % is
  not usable: the sensor counts like an unavailable source, so the source
  timeout and the lost-source action apply.

While blocked, the selected units (all by default) are switched **Off**, with
fan speed and humidity level kept; afterwards they get their baseline back.
**Radon protection has priority:** if both hold a unit, it runs Intake; when
radon clears while the block still holds only some units, the others are
restored at once. Options: the units to switch off, source timeout (default
30 minutes), what the block does while the source is disconnected (keep the
last decision, release or block), the fallback timeout and the fallback fan
speed.

**Fallback ventilation.** If the block holds units off while the dew-point
source is disconnected and no radon meter reports (not configured counts as not
reporting) for the fallback timeout (default 30 minutes, 0 = never), the blocked
units run heat recovery at the fallback fan speed (default low). It ends as soon
as the dew-point source reports again, a radon meter delivers a value, the
block is released, or radon protection takes over.

## Behaviour that matters

- **Your own changes:** a mode, fan speed or humidity level you set while
  protection holds a unit is kept and applied when protection ends. The request
  is checked like any other (unit type, what the mode allows) and an invalid one
  fails with the usual error. A valid one reports success although nothing is
  sent to the unit yet; the log says once per hold (info level) that changes
  are held until protection ends. A change that was still queued when
  protection engaged is held back the same way, so the protective mode is never
  overwritten by an earlier write. Fan speeds that cannot be written (Night,
  Standby, or Turbo without permission) are not part of a stored state; the
  restore leaves the speed to the unit.
- **Protective writes ignore the locks** of the filter status "Bad" and of the
  weekly schedule; the schedule switch itself is left as it is, so an active
  schedule may still change the unit afterwards (the protection re-asserts
  itself).
- **Restore is confirmed** by the next real status. If the unit does not show
  the restored state, the command is repeated at most three times, at least 20
  seconds apart; afterwards a warning is logged and the unit is left as it is.
- **Restarts:** baselines and pending restores are kept in Home Assistant's
  `.storage` (`ambientika_ventilation.neuracell.<entry id>`) and removed with the
  entry. After a start, stored baselines wait 90 seconds so the sources can
  report; a unit that someone changed while Home Assistant was down keeps its
  new state. The protection inputs themselves are not stored, so a source that has
  not reported 90 seconds after a start counts as lost and the lost-source
  action applies until it reports.
- **Not supported:** reading a radon meter or dew-point controller as a device
  from the Ambientika cloud. The integration only knows ventilation units, so
  such devices cannot be selected; use the Home Assistant entities of the meter.
- **Entities** appear on a device "NeuraCell-X" and only for the configured
  sources; see [docs/ENTITIES.md](ENTITIES.md).
