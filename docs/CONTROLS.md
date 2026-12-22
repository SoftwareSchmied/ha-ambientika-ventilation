# Controls, locks and filter reset

Which controls each unit gets, when manual writes are locked, and how the filter reset works. The complete entity catalog is in [ENTITIES.md](ENTITIES.md). Back to the [README](../README.md).

Each controllable zone master or Gemini unit receives the controls below.
Configured slave units receive sensor and binary-sensor entities once their
first usable status arrives, in addition to static diagnostics. They receive
no fan, select, or schedule switch controls; their only control is the optional
filter reset button (see "Filter reset of slaves"). Available readings
depend on the device and firmware; missing fields remain unknown. Devices
marked as not configured during discovery retain only their static diagnostics.

The default entities of a unit are listed in [ENTITIES.md](ENTITIES.md#default-entities-per-unit).

Unknown API values show as unknown on the affected entity (enum sensors keep
the text in the attribute `raw_value`) instead of stopping the integration. New devices and newly reported light/Turbo
capabilities are adopted without restarting Home Assistant.

Manual writes follow the same safety rules as app version 1.5.1. Fan speed,
humidity target, and light sensitivity are accepted only in operating modes
where the app enables them. Manual controls are locked while a weekly schedule
is active and while the filter status is `Bad`; schedule deactivation and filter
reset remain available. The two airflow-direction modes are offered only for
non-Gemini units, while Gemini units also omit Away mode.

While a lock is active the fan and climate entities keep their controls, so
every call (also turning the unit off) is answered with the translated message
that names the lock ("Device controls are locked until the filter status is
reset" or "Disable the weekly schedule before changing manual settings")
instead of Home Assistant's generic "does not support action". The
attribute `controls_locked_by` (`filter` or `schedule`) of both entities lets
automations check the lock first; it is absent while nothing is locked.

## Turning on and setting a speed

"Turn on" restores the operating mode the unit had before it went off (the
integration remembers it, because the cloud updates its own value late). If that
mode is not available for the device type, heat recovery is used.

A speed request behaves the same way, whether it comes as `fan.turn_on` with a
percentage or as `fan.set_percentage`: in a mode that takes a speed the speed is
set; in a mode without one (Auto, Night, ...) and while the unit is off, it
switches to the last mode if that takes a speed (Expulsion, Intake, the flow
modes), otherwise to heat recovery. 0 percent turns the unit off.

## Filter reset

**Reset filter status** is offered when the filter status is **Medium** (the
app says "dirty") and when it is **Bad** (the app says "needs cleaning"). The
official app offers the reset only at Bad. Offering it at Medium as well is a
deliberate superset: the unit reports Medium for a while before the controls
lock at Bad, and people who clean the filter early would otherwise have to wait
until their unit blocks its controls. The reset sends the same command as the
app and is verified by reading the status back. Nothing changes for Bad: the
controls stay locked until the filter status is reset. The derived filter
counters (`filter_hours` and the values built on it) restart only after the
unit confirms the reset; if the status does not change, they keep counting.

## Filter reset of slaves

A slave keeps its own filter counter, and the cloud cannot clear it; only a
factory reset of the unit does. The **Reset filter status** button of a slave
therefore appears only with the option **Record the filter maintenance of
slaves** (below). Pressing it sends the reset to the slave alone and reads the
slave back. If its own counter did not clear, the outcome in the disabled
**Filter reset status** sensor is "Not confirmed" and the log says why (once
per press).

This differs deliberately from the vendor integration, which also resets the
zone master when a slave is reset. Resetting the master's counter without
cleaning the master's filter would hide a due cleaning, so this integration
never resets the master on behalf of a slave. The master keeps its own
**Reset filter status** button; press it after cleaning the master's filter.

With the option **Record the filter maintenance of slaves** (off by default;
**Configure**, general page) the press of the slave button records the maintenance instead: the
outcome reads "Maintenance recorded", and **Filter status**, **Filter
attention** and the filter values of the derived data read Good for that slave.
The unit's own value stays visible in the disabled **Filter status raw** sensor,
and `filter_status_num` keeps it as a number. The record ends after the chosen
number of days (default 90) or as soon as the unit's own filter status changes,
also to Good after a factory reset. It is kept over restarts and removed with
the integration entry. This feature is untested on hardware: it follows the
documented behaviour of the vendor integration, and the maintainer has no
slave units.
