# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-12-22

First stable release of 1.0. It contains everything from 1.0.0-beta.1 and
1.0.0-beta.2 and the changes below: no entity writes a database row only
because time passes, values derived from the readings are written at most every
five minutes, the averages are held while a unit is off, and the move from the
vendor integration is documented. Coming from 0.9.3, read the sections of both
betas as well; existing entity IDs, history and automations are kept. Coming
from a beta, note the one breaking change: the "last seen" sensors are retired
(see "Changed"). Tested on Home Assistant 2026.12 with two Ghost masters.

### Changed

- **Breaking: the entities that ticked every minute are retired.** The sensors
  `last_seen`, `last_seen_cloud`, `last_seen_local` and `heartbeat_age` of each
  unit, the account sensor `cloud_last_success` and the disabled derived sensor
  `measurement_last_valid` wrote a new row to the recorder database every
  minute, because their value is a time that moves with every poll or
  heartbeat. About two thirds of the rows of the integration came from them.
  An update removes them from the entity registry; automations, dashboards and
  templates that use them must be changed. The values stay in the diagnostics
  download.
- **Replacement: the connection sensors.** A connection sensor is rewritten on
  every contact with the same state. Home Assistant then only moves the
  `last_reported` time of the state and stores it in the existing row: no new
  row per minute, and no recorder configuration is needed.
  - `binary_sensor.<unit>_cloud_connection` (existing): `last_reported` is the
    last poll that delivered status for the unit.
  - `binary_sensor.<unit>_local_connection` (new, diagnostic, per unit with
    local reception): on while local frames are fresh, off after about 81 s
    without a frame. It is unavailable until the first frame was received and
    does not exist while the local reception is Off.
  - `binary_sensor.ambientika_cloud_cloud_reachable` (existing, account
    device): `last_reported` is the last successful poll.
  - While a connection sensor is off, the attribute `last_contact` holds the
    time of the last contact (ISO 8601). It is set when the sensor turns off and
    removed when it turns on, so it never writes a row by itself.
  Template examples for the exact last contact (replace the entity ids):

  ```jinja
  {{ relative_time(states.binary_sensor.living_room_local_connection.last_reported) }}
  {{ state_attr('binary_sensor.living_room_cloud_connection', 'last_contact') }}
  {{ (now() - states.binary_sensor.living_room_cloud_connection.last_reported).total_seconds() }}
  ```

  `last_reported` is the last contact while the sensor is on; while it is off
  use `last_contact`.
- The 60 s write throttle of the volatile diagnostics is removed together with
  the entities that needed it. `cloud_success_rate` (disabled by default) is
  rounded to 0.1 % so that it no longer changes with every poll after a failure.
- `night_alarm_current` and `humidity_alarm_current` (disabled by default) are
  now timestamps: the start of the running alarm, unknown while no alarm
  runs. Before, they were the minutes of the running alarm and wrote a row every
  minute. The entity ids stay; the device class and the unit change, and the
  names are now "Night alarm since" and "Humidity alarm since" (all languages).
- Every counter that grows while a unit runs (air volume, energy, recovered
  heat, hours, runtime, alarm sums, also the zone and house totals) is written at
  most every 5 minutes. The exact value is written when a unit stops, at local
  midnight and when the entry unloads; nothing is lost and the long-term
  statistics are unchanged, only the write cadence is.
- A running night or humidity alarm keeps its start over a restart of Home
  Assistant: the start is stored with the counters (an optional field of store
  version 2, so older stores still load). It is kept only when the restart took
  at most 15 minutes and the unit does not report the alarm as over; otherwise
  the alarm starts fresh with the first update.
- The connection sensors keep `last_contact` over a restart of Home Assistant:
  a sensor that is off after the start shows the last contact from before it
  (the stored `last_contact`, or the last report of a sensor that was on).

### Added

- Regression tests that set up every entity, let ten minutes of unchanged data
  pass (polls, heartbeats, freshness and analytics ticks) and assert that no
  entity writes a recorder row without a real change.
- An extended test suite with fuzz, chaos and property tests over the cloud,
  local reception, commands, derived values, NeuraCell-X, the lifecycle and the
  recorder.

### Derived data

- `humidity_avg` and `temperature_avg` (the average humidity and temperature) no
  longer stay unknown for hours while a unit is off. When the live mean ends
  (about ten minutes after the ventilation stopped) the last mean is held for up
  to the hold time (12 hours, like `room_humidity`). While it is held the entity
  has the attributes `held` (true) and `held_since` (when the mean was last
  live, ISO 8601); both change only when a unit stops or starts again. The held
  mean also survives a restart.
- `comfort` (humidity comfort) is derived from the held humidity, consistent with
  `room_humidity`: it is no longer unknown while the unit is off. Whether the
  reading is current is in the attribute `measurement_context`.
- The command latencies (`command_latency`, the cloud and local latency and the
  average) are kept over a restart (an optional field of the store; older stores
  load as before).
- `smart_behaviour` is `idle` while the unit is switched off (it was unknown).
  In every other mode that is not Smart it stays unknown.
- Fewer recorder rows: the values derived from the room and outdoor readings
  (absolute humidity, dew point, distance to the setpoint, comfort, room
  temperature and humidity, the averages, drying potential, outdoor dew point and
  absolute humidity) are written at most every 5 minutes. A change after a quiet
  window is written at once, the exact value at the end of every window. The raw
  cloud sensors, the physical states (running, direction, stage, measurement
  context), the alarms and the threshold states (`measurement_valid`,
  `outdoor_humidifies`) are not delayed. A guard test covers ten minutes of
  readings that change every minute.

### Entities and actions

- Fixed: the house name sensor now follows `rename_house` at once. The same
  holds for `rename_zone` and `rename_device`: a name the cloud accepted is
  shown immediately and kept until the cloud reports it (at most ten minutes).
- `set_state` with an unknown option now answers with a translated message that
  names the option, instead of "400: Bad Request". The percentage of
  `fan.set_percentage` is checked by Home Assistant itself (0 to 100); its
  message cannot be changed by the integration.
- During a short disagreement of local reception and cloud (data source
  `degraded`, local frames stale for less than five minutes) the local-only
  entities (physical fan stage, direction, coupling, `running_local`,
  `power_local`) show `unknown` instead of `unavailable`. They are unavailable
  when no data source is usable, or when the local link is lost.
- The climate entity offers `fan_mode` for an automatic Night or Turbo speed
  reported in Auto or Smart. It is read-only; writing stays limited to the
  settable speeds.
- New numeric twins (disabled by default): `last_operating_mode_num` and
  `light_sensor_level_num`. The twin of the raw filter status already exists as
  `filter_status_num`.
- New timestamp sensors (disabled by default, diagnostic, only for slave units
  with the option "Record the filter maintenance of slaves"): the time the
  maintenance was recorded and the time it is valid until.
- The filter reset button has the attribute `reset_status` (idle, running,
  confirmed, unconfirmed, acknowledged).
- The zone topology (zone count and devices per zone, no identifiers) is written
  to the debug log when it changes.

### Fixed

- The trace identifier of a failed cloud request is reduced to plain
  identifier characters and limited in length before it reaches the log and the
  diagnostics.
- A zone index outside the range of valid zones (broken topology data) is
  reported as a port that cannot be bound instead of aborting the start of the
  local reception or leaving the automatic detection unfinished.
- The diagnostic conflict counter gives a unit that is switched on again after
  an idle period the same two cloud cycles of grace as the first time.
- A Turbo speed that the unit reports automatically is no longer written back
  unchanged when Turbo is not allowed; High is written, as for time slots.
- A name made only of invisible characters (such as a zero-width space) is
  refused as empty.
- Turning on a unit that reports the retired Turbo mode returns to the last
  user mode (or heat recovery), as from Off, instead of failing.
- The options of the actions `set_state` and `set_time_slot` (operating mode,
  fan speed, humidity target, twilight sensor) show translated names in all
  languages instead of the raw values.
- A device that left the account is removed with the current registry call;
  the former call is deprecated in Home Assistant and stops working in 2027.8.
- The sensors "Runtime intake" and "Runtime exhaust" of the airflow direction
  have names of their own ("... direction"); they no longer repeat the names of
  the mode sensors, so no entity id gets the suffix `_2`.
- The averages page of the options reports an entry that is not loaded as such,
  and the number fields of the options refuse NaN.
- A hand-edited scan interval that is not a usable number no longer fails the
  setup; it is limited to one day at most.
- An automatic detection of local reception that finishes while the entry
  unloads can no longer start the listeners again.
- The predicted filter alarm no longer fails for a unit that ran only a few
  seconds in the last week (a prediction beyond ten years is not shown), and an
  error while updating one unit's derived values no longer stops the other
  units and the zone and house totals; it is logged once per unit.
- Damaged values in the stored counters or in the options (times without an
  offset or far outside any real date, numbers too large to use) are ignored
  instead of stopping the updates or the setup.
- The held room temperature and humidity expire after the hold time each on
  their own; a reading that stays invalid is no longer kept alive by the other.
- The start of a night or humidity alarm that spans a change between summer and
  winter time is correct (it was one hour off).
- A tolerated cloud outage no longer turns the physical stage, power and running
  entities unavailable before the other entities: they keep their values until
  the configured number of failed polls is reached.
- The cloud reachable sensor stays on while the cloud answers, also when every
  unit is offline.
- Implausible numbers in cloud answers (integers beyond the float range, NaN and
  infinity as coordinates or readings) are dropped instead of breaking discovery
  or the sensor states.
- Batch status packets with capitalised field names are read like all other
  status payloads.
- The length of the last outage of a unit is never negative after a clock change.
- A unit that goes missing from discovery a second time is found again early.
- NeuraCell-X: a stored baseline restored after a restart is now verified and
  repeated like any other restore. Radon protection no longer toggles at a
  reading equal to the threshold with a hysteresis of 0. A huge pCi/L reading
  no longer becomes infinite. The radon options page requires the hysteresis to
  be smaller than the threshold. Dew-point humidity outside 0 to 100 % counts as
  an unusable source, so the timeout and fallback apply.
- The stored counters of a unit are no longer lost when one discovery answer
  leaves the unit out or is empty at startup. They are dropped only when the
  device is removed from the registry (stale-device rule or by you).
- The derived filter counters restart only after the unit confirms a filter
  reset, not when the cloud merely accepts the request.
- A reversal of the airflow seen by local reception no longer asks the cloud for
  an extra read; only another coupling or fan stage does. This halves the cloud
  requests of a unit in heat recovery.

### Documentation

- Moving from the vendor integration: mapping of the vendor entity keys to the
  keys here, a note that history does not carry over, and how to move
  automations and dashboards.
- Reasons for the deliberate differences (temperature unit, time slot modes,
  names on the wire, sign-in, dew-point timeout, outdoor weather, account and
  house management).
- `power_local` never reports `off` on idle frames; a note on database load
  and how to exclude single entities from the recorder.

### Known limitations

- Not tested on hardware: the schedule write endpoints (create, update, clear,
  copy a day), NeuraCell-X (radon protection and dew-point control), slave units
  including the filter maintenance record, and writes at Turbo speed. They
  follow the official app; validate them on your installation and report what
  you see.
- The cloud cannot clear the filter counter of a slave; only a factory reset of
  the unit does. Without the maintenance record, a slave keeps reporting its own
  value.
- Setup still needs one successful cloud poll.
- Temperature, humidity, air quality and filter state come only from the cloud,
  because the UDP broadcast does not carry them.

## [1.0.0-beta.2] - 2026-12-20

Second beta of 1.0. It builds on beta.1 with closer parity to the official
integration and app, write paths that are safe against lost answers, outages and
concurrent writes, the optional NeuraCell-X protection layer, a climate entity,
and all texts in 25 languages (English and German are maintained by the
project, the other languages are not yet reviewed by native speakers).
Existing entity IDs, history and automations are kept. Tested on Home
Assistant 2026.12 with two Ghost masters. Several features could not be
tested on hardware, see "Known limitations".

### Highlights

- New climate entity per controllable unit, new rename and schedule-copy
  actions, and a per-unit averaging options page.
- Every write path is safe against lost answers, outages and concurrent
  writes: nothing is sent twice by mistake, and the displayed state is what the
  cloud holds.
- NeuraCell-X, an optional protection layer with radon protection and dew-point
  ventilation control.
- Optional record of the filter maintenance of slave units, with a reset
  button that is deliberately safer than the vendor's.
- The integration is now called **Ambientika Integration** (formerly Ambientika
  Ventilation). The domain `ambientika_ventilation`, entity IDs and settings
  stay the same; an existing entry with the old default title is renamed at the
  next start.
- Compatible with Home Assistant 2026.11 and later: the climate entity provides
  `native_current_temperature` and `native_temperature_unit` there, so Home
  Assistant no longer logs deprecation warnings at import. Older versions (from
  2026.9) keep using the classic names.

### Feature parity with the official integration and app

- Parity with the official app 1.5.3: the dusk setting is called "Twilight
  sensor" (German "Dämmerungssensor") in the select and in the reported sensor;
  a missing `turboMode` feature flag counts as off (as in the app), and the
  last feature flags that were read successfully are stored, so one failed
  request no longer hides Turbo; time slots send `scheduleId` -1 when no
  schedule id is known (the app does the same) instead of 0.
- Labels follow the wording of the official app (user manual 12/2025); the
  state keys are unchanged, so automations keep working: humidity target Low
  (40 %), Medium (60 %), High (75 %); dusk sensor Off, Low sensitivity, High
  sensitivity; filter OK, Dirty, Needs cleaning (the filters are cleaned, not
  replaced); air quality Very good, Good, Medium, Poor, Bad (German: Sehr gut,
  Gut, Mittelmäßig, Wenig, Schlecht).
- New actions `rename_device`, `rename_zone` and `rename_house` (from the
  official app, `POST /house/rename-*`). The name is trimmed, not empty and at
  most 50 characters. The device registry name follows unless you set your own,
  and an early discovery runs. An area is accepted as target when it leads to
  one device, zone or house.
- New action `copy_schedule_day` (`source_day`, `target_days`, `confirm`):
  validates everything first, replaces the target days sequentially and restores
  them from a snapshot if a request fails.
- The filter reset is offered at Medium as well as Bad, while the app offers it
  only at Bad. `docs/CONTROLS.md` explains why.
- Slave units get the filter reset as in the vendor integration, with one
  deliberate difference: the zone master is not reset implicitly (see
  "Controls").

### Local data

- Local sender pinning needs two consecutive frames from a host, so a single
  spoofed frame can no longer lock out the real unit. The trust assumption is
  documented in `docs/API_REFERENCE.md`.
- While a unit idles, the physical fan stage and the "Power (local)" variant
  show "unknown" instead of "unavailable" as long as the local reception is
  fresh. Entities are unavailable only when no data source is usable.
- A command accepted for an offline unit no longer makes it look available
  again; only a status read back from the unit does.

### Derived data

- Measurement quality: humidity above 100 % reads 100 (saturated sensor)
  instead of unknown, and the reported value is kept in the new disabled
  diagnostic sensor `<serial>_humidity_raw`. Float readings are accepted.
- New plausibility filter for temperature and humidity (hard ranges, lone
  dry-air glitches, spikes held for at most 600 s, duplicate packets never
  confirm). Statuses read back after a command pass the filter too, and a
  status that was not filtered can never be carried over unfiltered. The number
  of held-back readings is part of the diagnostics.
- New sensors `<serial>_temperature_avg` and `<serial>_humidity_avg`: a
  time-weighted sliding mean of valid room readings only, so the duct readings
  of an idle unit never enter the average. Options: average window (1 to 240
  minutes, default 30) and optional hysteresis for humidity and temperature.
- New options page **Averaging per unit**: window (1 to 240 min), humidity
  hysteresis (0 to 10 %) and temperature hysteresis (0 to 5 K) for each unit.
  An empty field uses the global value of the general page.
- New sensor `fan_speed` with the speed reported by the unit, including the
  automatic Night and Turbo speeds (masters and slaves), and the sensor
  `zone_operating_mode` for slave units: the operating mode of the zone master.
- New disabled diagnostic sensors: `signal_strength_dbm` (raw - 256, device
  class signal strength), the numeric twins `operating_mode_num`,
  `fan_speed_num`, `humidity_level_num` and `filter_status_num` for long-term
  statistics (indexes in `docs/ENTITIES.md`), and the reported-value sensors
  `<serial>_operating_mode_reported`, `<serial>_humidity_level_reported` and
  `<serial>_light_sensor_level_reported`, which show exactly what the cloud
  reports, for masters and slaves.
- Zone and house energy, air volume and recovered heat energy are now
  accumulated from the increments of the units and kept in the store (format
  version 2, version 1 is migrated without a jump). A unit that joins, leaves or
  loses its role no longer makes them jump or drop, so the Energy dashboard shows
  no phantom days or resets.
- Zone and house airflow, power and recovered heat power add the units that have
  a value and carry the attribute `partial` while a unit has none.
- `commands_confirmed` never decreases any more: a confirmed command that is
  rejected afterwards stays counted in both counters.
- Time between two updates that crosses local midnight is split at the local
  midnight (daylight saving time aware) instead of going to the new day.
- A change inside the recorder throttle window is written when the window ends
  and is no longer held back until the next update; values are still not
  smoothed.
- The sliding mean of the averages updates in constant time instead of walking
  the whole window.
- Derived entities now show "unavailable" while their unit is offline or the
  status could not be read, instead of "unknown" or a stale value. Zone and
  house values stay available while one of their units is; cumulative counters
  (energy, air volume, hours) keep their last value.
- The `schedule` binary sensor shows "off" for units without a schedule (slaves)
  instead of "unknown" forever. The entity is still created for every unit, as
  in 0.9.3, so no existing entity disappears.
- The operating-mode select, the climate preset and the zone mode sensor of
  slaves keep the cloud's text in a `raw_value` attribute when they show
  "unknown" for a mode they do not know, as the status sensors already did.
- While the filter is Bad or a schedule is active, the fan and climate entities
  keep their controls and refuse a call with the translated message that names
  the lock (also when turning the unit off), instead of Home Assistant's generic
  "does not support action". The new attribute `controls_locked_by` (`filter` or
  `schedule`) shows the lock.
- `fan.set_percentage` now behaves like `fan.turn_on` with a percentage: in a mode
  without a speed (or while off) it switches to the last mode that takes a speed,
  else heat recovery, instead of failing. The fan always offers the speed control.
- The error "setting cannot be changed in this mode" is now translated completely
  in all 25 languages: the setting name is part of a message of its own for fan
  speed, humidity target and twilight sensor, and the mode is named as the
  operating-mode select names it in the system language.
- With local UDP, a frame that shows a unit running now also feeds the memory of
  the mode to restore after an off, not only own writes and cloud polls.

### Schedules

- A failed schedule read (timeout, 5xx, 429) is retried with the next poll.
  Schedules are also read again every 30 minutes, before every create, update
  or clear (so the overlap check uses the cloud's slots) and after the cloud
  answers a write with an overlap error.
- An HTTP 400 with an empty body on deleting a time slot is no longer read as
  an overlap; only creating and replacing a slot can overlap.
- Creating a time slot (also in "copy day" and its rollback) is never sent
  twice by mistake: after a timeout, a server error or a rate limit the
  schedule is read first, and the request is only repeated when the slot is
  really missing. If the schedule cannot be read, the request is not repeated.
- A schedule change whose answer was lost reports that the cloud could not be
  reached and shows the schedule the cloud actually holds.
- A failed copy of a day is rolled back in every failure case, and slots with a
  fan speed the cloud does not accept are restored with Low instead of failing.
- A poll that read the schedule just before you changed it no longer overwrites
  the change.
- Schedule changes no longer wait for fan commands of the same unit, and a long
  copy of a day no longer holds up fan commands.
- A copy of a schedule day that is cancelled halfway (Home Assistant stopping)
  puts the target days back.

### Controls

- New **climate entity** per controllable unit (`<serial>_climate`): off / fan
  only, the operating modes as presets, Low/Medium/High (Turbo when allowed) as
  fan modes with Night and Turbo shown read-only, and the humidity target as
  the real levels 40, 60 and 75 %. It prefers the last valid room temperature
  and humidity of the derived data. No `hvac_action`.
- The filter reset button is available at filter status Medium as well as Bad
  and returns right after the reset was sent. The read-back (up to three reads,
  about 12 s apart) runs in the background and is cancelled when the
  integration unloads. If the unit still reports the old status, that status is
  kept (no optimistic "Good") and one warning is logged. The disabled
  diagnostic sensor `<serial>_filter_reset_status` follows the outcome (idle,
  running, confirmed, not confirmed, maintenance recorded). Errors of the reset
  request itself are still shown to you. A second press while one is running
  sends nothing.
- Filter reset of slave units: a slave keeps its own filter counter, which the
  cloud cannot clear. With the new option **Record the filter maintenance of
  slaves** (off by default) slaves get the reset button, and a press records the
  maintenance instead: **Filter status**, **Filter attention** and the derived
  filter values read Good for that slave while the record holds (validity 1 to
  3650 days, default 90; it also ends when the unit's own value changes). The
  unit's own value stays in the disabled sensor `<serial>_filter_status_raw`.
  The reset goes to the slave alone: unlike the vendor integration, the zone
  master is not reset implicitly, because clearing the master's counter without
  cleaning its filter would hide a due cleaning. The master keeps its own
  button. Without the option, slaves have no reset button.
- New option **Command merge window** (0 to 10000 ms, default 400): commands for
  one unit within this window are sent as one request.
- A commanded operating mode that the cloud does not confirm within 60 s logs
  one warning per command (serial masked) and is counted in the diagnostics.

### Robustness and write safety

- Fix an `OverflowError` in the poll backoff after about 44 failed polls in a
  row; the exponent is capped.
- New option **Failed polls before unavailable** (1 to 10, default 3): a failed
  cloud poll keeps the previous values and the entities stay available until
  this many polls failed in a row. The cloud health counters and "Cloud
  reachable" still see every failure. A unit that reports itself offline is
  unavailable at once, and so are the hub entities of a unit that left the
  account.
- New diagnostic sensor **Failed readings** per unit (disabled by default): the
  number of failed status readings, with the current streak, the last failure
  kind and time and the start and end of the last outage as attributes.
- Commands queued behind one that found the cloud unreachable fail at once
  instead of waiting out the outage and being replayed later; a clear "cloud
  could not be reached" message replaces the generic rejection.
- Renames of the same device, zone or house are sent one after the other, so the
  last one wins. A cancelled command no longer leaves its expected values
  behind. A 404 "Status packet not found" on a command is reported as an
  offline unit.
- Switching "Create raw source variants" off disables the variant entities that
  the integration enabled itself; entities you enabled or disabled stay as you
  left them.
- A second DHCP discovery shows a translated "already in progress" message.
- Per-unit state of units that left the account is dropped (plausibility
  filter, failed readings, unconfirmed modes, filter-reset status and more).
- A store written by a newer version, without a migration, or unreadable no
  longer stops the integration from starting; the data is rebuilt.
- Answers with undecodable bytes, oversized numbers or extreme nesting, and a
  login answer with an unusable expiry, are handled as cloud faults.
- Requests rejected together no longer repeat a login the cloud just refused.
- An unexpected error inside a poll is now a regular failed poll: it is logged
  once with its stack trace (then at debug level), counted as failure kind
  "unexpected" and advances the failure counters and the cloud health.
- The 10 s hub and local-data timer contains exceptions: each step is guarded,
  a failure is logged once with its stack trace and the timer keeps running.
- When a unit leaves the account, the last per-unit and per-zone leftovers are
  dropped as well (remembered mode before off, idle rename locks, local state
  and streak of the zone in the hub).
- A token refresh that fails with a timeout or server error inside the five
  minutes before the expiry no longer fails every request: the still valid
  token keeps being used and the refresh is retried with a growing pause. A
  login or reauthentication only follows when the token really expired or the
  cloud rejected it.
- A command that is queued or on the wire when the entry reloads now ends for
  its caller with a translated error ("The integration was reloaded while the
  command was being sent") instead of a raw cancellation that a script could
  mistake for its own. A caller that is cancelled itself still is cancelled.
- Weekly schedules are read after the status fetch, outside its time budget,
  in slices of at most 10 units per poll and for at most 30 s. Completed reads
  are kept and the rest stays due, so a slow cloud with many units never marks a
  poll as failed because of its schedule reads.
- The 60 s analytics tick no longer repeats a full refresh that a poll ran in
  the last 30 s.
- An entry created before the account identifier existed now gets it at setup
  from the stored user id instead of with the first token update. A second
  entry for the same account no longer starts.
- Verified, with tests, that a 401 caused by another sign-in to the same
  account (for example the vendor integration) is repaired by one shared login
  without reauthentication, and that a refused login is not repeated within its
  pause and is tried again afterwards.

### NeuraCell-X

- New optional protection layer: radon protection (Intake at a chosen fan speed
  from radon sensors and/or an alarm entity, with threshold and hysteresis) and
  dew-point ventilation control (block entity, controller entity or four
  sensors; selected units switched Off). Radon has priority; units get back
  their previous mode, fan speed and humidity level, confirmed by the next
  status and retried up to three times. It includes a fallback ventilation when
  both sources are lost, deferral of your own changes while a unit is held,
  baselines that survive restarts, and a device "NeuraCell-X" with its
  entities. Off by default and without entities until a source is configured.
- The options dialog is a menu: **General** (all former options, unchanged),
  **Averaging per unit**, **NeuraCell-X radon protection** and **NeuraCell-X
  dew-point control**.
- Writes that were queued (or waiting for the unit's write lock) when
  protection engaged are held back as the new baseline instead of overwriting
  the protective mode. A change held back by protection is validated like a
  normal one and logged once per hold. Baselines and restores ignore fan speeds
  that cannot be written (Night, Standby, Turbo without permission).
- The dew-point options page keeps the unit selection when it cannot offer it,
  and aborts with a clear reason while the entry is not loaded.
- `async_write_state` of the coordinator has a documented `force` flag for
  protective writes (skips the filter-Bad lock, the schedule lock and the
  per-mode setting check; slaves stay read-only).

### Quality and privacy

- Every test module also passes when run on its own. Deleted entities come back
  with their entity ID, name and area when the integration is deleted and set up
  again (tested and documented). The light sensor select is created as soon as a
  unit reports a level other than `NotAvailable`, and never for units without it.
- Own icon and logo instead of the vendor mark. The brand folder holds the
  project's own icon and logo.
- README redesigned; details moved to docs/ (install, local data, schedules,
  NeuraCell-X, reliability, controls, troubleshooting).
- `docs/ENTITIES.md` and the other pages under `docs/` document the new
  entities, options and actions.
- The test stack moved from the discontinued community plugin to
  `pytest-homeassistant` with Home Assistant 2026.12.3 (pytest 9.2.0,
  pytest-asyncio 1.5.0). A new CI job `minimum-home-assistant` runs the suite on
  the minimum version 2026.9.4 with the old plugin.
- The release workflow is split: a read-only job runs all checks and builds the
  archive, a second job with write permission only publishes it.
- Documented: the house sensor shows the house name from the cloud, the
  beta.1 raw-variant limitation on update, and why `iot_class` stays
  `cloud_polling`. The README states exactly which Home Assistant versions are
  tested.

### Languages

- All 25 languages (bg, ca, cs, da, de, el, en, es, et, fi, fr, hr, hu, it, lt,
  lv, nb, nl, pl, pt, ro, sk, sl, sv, uk) contain every new text. A test checks
  that all files have the keys of the English file, identical placeholders and
  the expected encoding.

### Known limitations

- Not tested on hardware: the schedule write endpoints (create, update, clear,
  copy a day), renaming a zone or a house (renaming a device was tested),
  NeuraCell-X (radon protection and dew-point control), slave units including
  the filter maintenance record, and writes at Turbo speed. They follow the
  official app; validate them on your installation and report what you see.
- The cloud cannot clear the filter counter of a slave; only a factory reset of
  the unit does. Without the maintenance record, a slave keeps reporting its own
  value.
- Setup still needs one successful cloud poll.
- Temperature, humidity, air quality and filter state come only from the cloud,
  because the UDP broadcast does not carry them.

## [1.0.0-beta.1] - 2026-11-10

First beta of 1.0. It combines the cloud integration with the local UDP
broadcasts of the units. It also adds about 100 derived values, schedules as a
calendar, and a large robustness and efficiency overhaul. Existing entity IDs,
history and automations are kept. Tested on Home Assistant 2026.11.1 with two
Ghost masters in separate zones. The minimum Home Assistant version is now
2026.9.0.

### Local data (UDP) and hybrid model

- Passive reception of the UDP broadcasts of the zone masters (ports 45000 and
  up; nothing is sent). They carry the physical state, which is the zone
  coupling, airflow direction and fan stage. They arrive every 27 s and
  immediately on every change.
- New option "Local UDP reception" with the values automatic, on and off.
  Automatic is the default: it listens for up to 60 s in the background after
  setup and remembers the result.
- Hybrid model: values available from both sources (power, running, last seen)
  get an effective entity that prefers the local value while it is fresh. They
  also get `(Cloud)` and `(local)` variants, which are disabled unless the
  option "Create raw source variants" is on. Controls and selects keep
  following the cloud setting.
- New entities per unit:
  - power, running, physical direction, physical fan stage and zone coupling
  - last seen, both effective and local
  - data source (`local_udp`, `cloud`, `degraded`, `offline`)
  - heartbeat age (disabled)

  A new "Ambientika cloud" device shows reachability and request health.
- Commands are confirmed locally about 6 s after they are sent. A change
  detected over UDP asks the cloud for confirmation at most every 30 s.
- Frames are checked for length, header, zone, ports, house id, sender and
  rate. Local data is informative only and never bypasses locks.
- Repair issues explain bind failures and missing frames in mode "on". The
  diagnostics show the result of the last automatic probe: bound ports, frames
  heard and rejected frames.

### Network requirements for local data

- Home Assistant must be in the same network (layer 2 segment or VLAN) as the
  units. Routers never forward broadcasts, and firewall rules between VLANs do
  not change that.
- Home Assistant OS and Supervised work directly when they share the network
  with the units. Docker needs `network_mode: host`.
- Units in an IoT VLAN need one of the following:
  - an interface for Home Assistant in that VLAN; on Home Assistant OS use
    `ha network vlan <interface> <id>` with a static address and no gateway
    (see `docs/LOCAL_DATA.md`)
  - a second virtual network card with the VLAN tag in the hypervisor

  Without local frames, everything keeps working with the cloud.

### Derived data

- About 100 derived sensors per unit, zone and house. Most are disabled by
  default. They cover:
  - runtimes per mode, stage and direction, reversals and heat-recovery cycles
  - airflow, moved air volume and the air change rate (needs a room volume)
  - estimated power and energy
  - recovered heat and ventilation heat loss (needs an outdoor source)
  - dew point, absolute humidity, distance to the humidity setpoint, comfort
    class and a numeric air quality
  - filter hours, remaining hours and the predicted alarm date
  - visible automatic actions: humidity exhaust, night reduction, timed
    extraction, Smart behaviour and free cooling
  - measurement validity with the last valid room values
  - alarm durations and command statistics
  - zone and house totals
- New options: an outdoor weather entity or outdoor temperature and humidity
  sensors (°C, °F, K), the filter hours basis, and the room volume per unit.
- Estimates are marked as such, and counters survive restarts. Formulas and
  sources are documented in `docs/DERIVED_DATA.md`.
- While a unit stands still it measures the air in the wall duct. Climate
  values derived from these readings use the last valid reading instead.

### Schedules

- Weekly schedules appear as a calendar for each unit that has a schedule, in
  the house time zone. Events can be created, changed and deleted when the
  account has the weekly scheduler feature.
- New actions `set_time_slot`, `delete_time_slot`, `clear_schedule` (needs
  `confirm: true`) and `get_schedule` (response only). Values and overlaps are
  checked before anything is sent.
- The write endpoints come from the official app. They are not yet verified
  against a unit with an active schedule.

### Cloud robustness and efficiency

- A dedicated connection pool with 120 s keep-alive replaces the new TLS
  handshake on every poll.
- Poll interval:
  - a new option, 30 to 600 s (default 60 s)
  - 30 s for three minutes after a command
  - growing to ten minutes while the cloud is unreachable
- Polls make a single attempt, requests time out after 10 s, and commands have
  their own request lane.
- Commands for one unit that arrive together are merged into one request. The
  new action `set_state` sets the mode, fan speed, humidity target and light
  sensitivity at once.
- A poll that started before a command no longer overwrites it. Confirmed
  read-backs reach the hub immediately.
- Entities update only when data changes. Names, roles and firmware are read
  from every status response, and the diagnostics keep a firmware history.
- Schedules are requested only for units that report one.
- The login token is renewed when fewer than 30 days remain. A failed renewal
  keeps the token that is still valid.
- Units rejected with HTTP 403 or 404 are retried after 1, 2, 5 and 15 minutes
  before they count as unsupported. An empty discovery no longer removes all
  devices. There is a new binary sensor "Cloud connection" per unit.
- Turbo respects the `turboMode` feature flag. Unknown enum values show as
  unknown with a `raw_value` attribute.

### Quality and privacy

- Stale devices are removed after four successful discoveries without them,
  and only once at least 24 hours have passed. Devices the cloud no longer
  reports can also be removed manually.
- DHCP discovery for the hostnames `VMC_*` and `GMN_*`.
- New option "Do not store the password": only the 180-day token is stored and
  renewed. If renewal fails, reauthentication starts.
- The house sensor no longer has address, coordinates, time zone and house
  time attributes. These values are now separate diagnostic sensors on a new
  house device, disabled by default. No entity attribute exposes serials,
  house ids or locations.
- New `quality_scale.yaml`, icon translations, translated exceptions,
  parallel update limits, and extended diagnostics with masked serials.
- Test coverage is enforced at 98 %. CI runs with Python 3.14.7, plus a
  non-blocking job against the newest Home Assistant release.

### Fixed during the beta test

- Entity actions are now registered with field dictionaries. Home Assistant
  2026.11 rejected the previous schema and did not load the integration.
- No fan stage, airflow or power is reported while the fan stands still, both
  after a command (about 45 s) and during the ~10 s reversal.
- The "no frames" repair issue is no longer reset by internal freshness
  reports.
- A new sender address is accepted after about 81 s instead of five minutes.

### Known limitations

- Setup still needs one successful cloud poll. Starting from the cached
  topology while the cloud is down is planned for a later release.
- Temperature, humidity, air quality and filter state come only from the cloud,
  because the UDP broadcast does not carry them.

### Maintenance

- The test stack is updated to Home Assistant 2026.10.4 with
  pytest-homeassistant-custom-component 0.13.375.
- Ruff is updated to 0.17.4 and Mypy to 2.4.1, and the GitHub Actions
  setup-python, hassfest and CodeQL are updated, all from Dependabot #18, #20
  and #22.
- Home Assistant 2026.11.0, pytest 9.2.0 and pytest-asyncio 1.4.1 from #22 are
  not used, because the newest test plugin pins Home Assistant 2026.10.4,
  pytest 9.0.3 and pytest-asyncio 1.4.0.
- The Mypy configuration treats `voluptuous`, which is an alias of `probatio`
  inside Home Assistant, as untyped, and allows the platform re-exports of
  Home Assistant.

## [0.9.3] - 2026-11-10

- Fix commands failing while a unit reports the automatic `Night` fan speed,
  including turning off and changing the humidity target, light sensitivity,
  or schedule control. Reported values the cloud does not accept are replaced
  by the unit's last writable value, falling back to `Low` for the fan speed
  and `Normal` for the humidity target. Unknown values are never written back.
- Report a unit that does not acknowledge a command (HTTP 406) as offline
  instead of as a generic cloud error. Removed devices, deleted houses, houses
  without a master, and missing schedules are now distinguished, and devices
  are rediscovered early when a house or device disappears. A validation error
  during login is no longer reported as invalid credentials.
- Detect powered-off units: when the cloud has no current status packet
  (HTTP 404 "Status packet not found!"), the unit's entities become
  unavailable, it keeps being polled every minute, and it recovers on the next
  poll after reconnecting. Going offline and coming back are each logged once
  and counted in diagnostics.
- Show the actual result of a command: the state is read back after 3 s,
  retried once after another 3 s, and otherwise the written values are shown
  until the next poll, instead of the stale state the cloud returns right
  after a command. A failed read-back no longer reports an accepted command as
  failed. The cloud also accepts commands for powered-off units, so a
  successful command does not prove delivery.
- Start reauthentication when a command fails because the cloud rejected the
  stored credentials.
- Name the cause of polling failures (timeout, transport error, HTTP status,
  cloud trace ID) in the single outage log entry and in diagnostics, with
  counters per failure kind. Serial numbers remain masked.
- Reduce cloud load during outages. A failed discovery is retried after 5, 10,
  and 30 minutes, up to six hours, instead of every minute. A failed house
  status request triggers at most one individual device probe per house.
- Add a reconfiguration flow for updating the account credentials, as already
  referenced in the troubleshooting section.
- The error responses, the offline behavior of a powered-off unit, and the
  command delay were checked against a live installation. The `Night`
  handling follows the official app and has not yet been observed on a unit
  at night.

## [0.9.2] - 2026-10-20

- Add read-only sensor and binary-sensor readings for configured slave devices
  when the cloud provides them. Master controls and existing entity IDs are
  preserved, including when cloud role information disagrees.
- Prefer house-wide status polling, with individual requests for devices
  missing usable readings. Retry unsupported endpoints after discovery and
  isolate device failures. Reject empty or mismatched status packets.
- Update the test environment to Home Assistant 2026.9.4 with compatible
  test plugin 0.13.367 and pytest 9.0.3.
- Update Ruff to 0.16.10, Mypy to 2.4.0, and the hassfest and CodeQL workflows.
- Document direct installation from the default HACS catalog.
- Initial community testing confirmed slave readings and master controls on
  Ghost Version160. Issue #11 remains open for longer-term feedback.

## [0.9.2-beta.1] - 2026-10-03

- Expose configured slave devices' sensor and binary-sensor readings when the
  cloud provides device-level status, with per-device fallback after house
  polling. Slaves remain read-only, including conflicting cloud role reports.
- Retry unsupported status endpoints after device discovery and recover from
  per-device outages without interrupting other devices. Reject empty status
  packets and individual responses identifying another device.
- Update the test environment to Home Assistant 2026.9.4 and its matching
  test plugin, retaining pytest 9.0.3 as required by that plugin.
- Update Ruff and its pre-commit hook to 0.16.9, plus hassfest and CodeQL
  workflow dependencies. This preview combines PRs #12, #13, #14, and #15.
- Publish for testing on physical master/slave installations; the maintainer
  has no slave units and cannot validate their measurements locally.

## [0.9.1] - 2026-09-28

- Refine night detection so Home Assistant presents the Ambientika night
  signal with neutral binary-state wording instead of light-specific wording.
  Entity IDs and automation states remain unchanged.
- Present the vendor's unitless signal-strength value as a numeric measurement
  so Home Assistant can display its history as a measurement graph.
- Validate the integration against Home Assistant 2026.9.1 and refresh the
  matching Home Assistant test environment.
- Update Ruff, hassfest, CodeQL, and repository automation dependencies.

## [0.9.0] - 2026-08-22

- Publish the first public beta.
- Add UI-only account setup, token refresh, and reauthentication.
- Add dynamic multi-house and multi-device discovery.
- Add fan, sensor, binary sensor, select, and button platforms.
- Add validated state writes with immediate read-back.
- Add resilient polling, request metrics, redacted diagnostics, and DE/EN UI.
- Publish under the `ambientika_ventilation` domain as Ambientika Ventilation.
- Add aggregate house polling with per-device fallback.
- Add schedule control, read-only time-slot details, and a Night fan preset.
- Add optional diagnostic entities for all useful device metadata.
- Align Night, fan speed, operating-mode availability, and write locks with the
  official Android app 1.5.1.
- Add Ghost/Icon airflow modes and Gemini-specific mode restrictions.
- Normalize numeric schedule weekdays and expose complete schedule/topology
  identifiers plus house metadata.
- Poll and control non-Gemini zones through their master device.
- Add translated action errors and per-device availability tracking.
- Add reproducible release archives, HACS/hassfest validation, security checks,
  repository templates, and complete release documentation.

[Unreleased]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v1.0.0-beta.2...v1.0.0
[1.0.0-beta.2]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v1.0.0-beta.1...v1.0.0-beta.2
[1.0.0-beta.1]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v0.9.3...v1.0.0-beta.1
[0.9.3]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v0.9.2...v0.9.3
[0.9.2]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v0.9.1...v0.9.2
[0.9.2-beta.1]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v0.9.1...v0.9.2-beta.1
[0.9.1]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/SoftwareSchmied/ha-ambientika-ventilation/releases/tag/v0.9.0
