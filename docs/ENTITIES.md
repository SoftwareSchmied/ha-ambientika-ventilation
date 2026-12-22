# Entity reference

Entity unique IDs use the device serial number and an invariant entity key.
Renaming a room or device therefore does not create duplicate entities.

## Controls

| Platform | Key | Purpose | Availability |
| --- | --- | --- | --- |
| Fan | `ventilation` | Power, Low/Medium/High/Turbo speed, Night preset | Zone masters and Gemini devices |
| Climate | `climate` | One card for the unit: off / fan only, operating modes as presets, Low/Medium/High (Turbo when allowed) as fan modes, humidity target | Zone masters and Gemini devices |
| Select | `operating_mode` | Supported operating modes for the device family | Zone masters and Gemini devices |
| Select | `humidity_level` | Low (40 %) / Medium (60 %) / High (75 %) humidity target | Always shown; a change is accepted only in modes that permit it |
| Select | `light_sensor_level` | "Twilight sensor" (German: Dämmerungssensor): Off / Low sensitivity / High sensitivity | Created when the unit reports a twilight sensor; a change is accepted only in modes that permit it |
| Switch | `schedule_control` | Enable or disable an existing weekly schedule | Devices with schedule support |
| Button | `reset_filter` | Reset filter status after cleaning the filter | Only while filter status is Medium or Bad (slaves: only with the option, see "Filter reset of slaves") |
| Calendar | `schedule_calendar` | Weekly schedule as recurring events; editable when the account and unit allow it | Units with a loaded schedule |

Manual controls are intentionally rejected while a schedule is active or the
filter state is `Bad`. The schedule can still be disabled and the filter can
still be reset.

### Climate entity

A ventilation unit is not a thermostat, so the climate entity has no target
temperature and no `hvac_action`. It mirrors the fan and the selects on one
card and uses the same write path (merging, locks, read-back):

- **HVAC modes:** `off` and `fan_only`. Turning on from Off restores the last
  operating mode, like the fan entity does (fallback: heat recovery).
- **Presets:** the writable operating modes of the device family, without Off.
- **Fan modes:** low, medium, high, plus turbo while the unit allows it. Night
  and Turbo are shown read-only when the unit reports them; writing Night is
  refused. Fan modes are offered only in modes that accept a speed.
- **Target humidity:** the three real levels, shown as 40, 60 and 75 %
  (minimum 40, maximum 75, step 5). A value in between selects the nearest
  level (a tie goes to the drier one). The target humidity is offered only in
  modes that accept a humidity target. This is deliberately not the vendor's
  1..3 scale.
- **Current temperature and humidity:** the last valid room values of the
  derived data (`room_temperature`, `room_humidity`) when the engine has one,
  otherwise the unit's raw readings.
- The card is locked like the fan while a schedule is active or the filter is
  `Bad`: calls are refused with a message that names the lock, and the
  attribute `controls_locked_by` (`filter` or `schedule`) shows it.

## Schedule calendar

One calendar per controllable unit that has a weekly schedule (the unit reports
a schedule state other than `NotAvailable` and the account has the
`weeklyScheduler` feature). Each time slot is a weekly recurring event in the
house time zone (`ianaTimezone`, else the Home Assistant time zone). The event
title shows mode, fan speed and humidity target; the description lists every
field as `field: option` lines. The calendar is read-only when the account
lacks the feature or the unit reports `NotAvailable`.

Actions on the calendar: `set_time_slot`, `delete_time_slot`, `clear_schedule`
and `copy_schedule_day` (both need `confirm: true`) and `get_schedule` (returns
the slots). See [Schedules](SCHEDULES.md).

## Primary sensors

| Platform | Key | Value |
| --- | --- | --- |
| Sensor | `temperature` | Temperature in °C |
| Sensor | `humidity` | Relative humidity in % (plausibility-filtered; 100 when the sensor is saturated) |
| Sensor | `humidity_raw` | Relative humidity as reported, unfiltered (diagnostic, disabled by default) |
| Sensor | `air_quality` | Vendor air-quality classification, shown with the app's words: Very good / Good / Medium / Poor / Bad (German: Sehr gut / Gut / Mittelmäßig / Wenig / Schlecht) |
| Sensor | `filter_status` | OK, Dirty or Needs cleaning (the app's words for Good, Medium and Bad). For a slave whose filter maintenance is recorded (option) it reads Good while the record holds |
| Sensor | `filter_status_raw` | The filter status the unit itself reports, never changed by a maintenance record (diagnostic, disabled by default) |
| Sensor | `fan_speed` | Fan speed reported by the unit: low, medium, high, night or turbo (also the automatic Night and Turbo speeds); masters and slaves |
| Sensor | `zone_operating_mode` | Slave units only: operating mode of the zone master (same house and zone); unavailable while the master has no status |
| Binary sensor | `humidity_alarm` | High-humidity condition |
| Binary sensor | `filter_problem` | Filter needs attention |
| Binary sensor | `night` | Night detected by the unit |
| Binary sensor | `schedule` | Weekly schedule is active; off for a unit without a schedule (slaves, units reporting `NotAvailable`) |
| Binary sensor | `cloud_connection` | The cloud has current status data for the unit (diagnostic; available while the unit is offline). Rewritten on every successful poll: `last_reported` is the last contact; while off, the attribute `last_contact` holds it |
| Binary sensor | `local_connection` | Local frames of the unit's zone are fresh (diagnostic; only with local reception; unavailable until the first frame). Rewritten on every frame; while off, `last_contact` holds the last frame |

## Local data and data sources

Every value that both the cloud and the local UDP broadcast can provide has an
effective entity (the existing unique ID `<serial>_<key>`), which prefers the
local value while it is fresh, plus a cloud and a local variant. See
[Local data](LOCAL_DATA.md) for the setup and the options.

| Platform | Unique ID | Meaning | Default | Recorded |
| --- | --- | --- | --- | --- |
| Binary sensor | `<serial>_power` | Unit is on (local: moving air or non-idle coupling; otherwise pending command or cloud mode) | Enabled | Yes, attribute `source` |
| Binary sensor | `<serial>_running` | Air is physically moving (local direction, cloud mode as fallback) | Enabled | Yes, attribute `source` |
| Binary sensor | `<serial>_power_cloud`, `_power_local`, `_running_cloud`, `_running_local` | Raw value of one source | Disabled | Yes |
| Sensor | `<serial>_direction` | Physical direction: stopped, exhaust, intake | Enabled | Yes |
| Sensor | `<serial>_physical_stage` | Physical fan stage: night, low, medium, high; unknown while idle | Enabled | Yes |
| Sensor | `<serial>_coupling` | Zone coupling: idle, opposite, same | Enabled | Yes |
| Sensor | `<serial>_data_source` | `local_udp`, `cloud`, `degraded` or `offline` (diagnostic) | Enabled | Yes |
| Binary sensor | `<serial>_local_connection` | Local frames are fresh (diagnostic, connectivity). Every frame rewrites the state, so `last_reported` is the last frame; while off, the attribute `last_contact` holds it. Replaces `last_seen_local` and `heartbeat_age` | Enabled with local reception | Yes, a row only when the state changes |
| Binary sensor | `<entry id>_cloud_reachable` | Cloud delivered data recently and without repeated failures (account device). Every successful poll rewrites the state, so `last_reported` is the last success; while off, `last_contact` holds it. Replaces `cloud_last_success` | Enabled | Yes, a row only when the state changes |
| Sensor | `<entry id>_cloud_consecutive_failures` | Failed polls in a row (account device) | Enabled | Yes |
| Sensor | `<entry id>_cloud_success_rate`, `_cloud_last_latency`, `_cloud_last_failure_kind` | Request health (account device) | Disabled | Yes |

While the local reception is **Off**, the local-only entities (direction,
physical stage, coupling, local connection) and all `_local` variants are not
created; the udp-dependent derived values below are skipped as well.

The effective entities carry the attribute `source` (`local_udp`, `expected`,
`cloud`, `cloud_heuristic`), which has few distinct values and is recorded,
and `age_s`, which changes constantly and is excluded from the recorder.
The raw variants are created disabled; the option "Create raw source variants"
creates or enables them.

The fan state, presets, percentage and the selects keep following the cloud
setting (and the commands you just sent), never the local broadcast, so a unit
that idles in Away mode is not shown as off.

## Diagnostic entities

The following entities are disabled by default to limit state-history and UI
clutter: packet type, last operating mode, signal strength (raw and in dBm),
the numeric twins below, schedule entries,
device type/subtype/role, installation time, controller/radio firmware, house,
zone, room, cloud IDs, and zone index. Enable only the diagnostics needed for a
specific dashboard or automation.

Unknown or absent API values are represented as unknown. A failed cloud poll
keeps the previous values: the entities become unavailable only after the
configured number of failed polls in a row (option **Failed polls before
unavailable**, default 3). A unit that reports itself offline, or whose status
could not be read, is unavailable at once, and recovers automatically on the
next successful poll. Entities that show a value from the hub (physical stage,
power and running) are "unknown" while their data source is fresh
but makes no statement (for example the fan stage of an idling unit), and
"unavailable" only when no data source is usable.

Per-unit diagnostics, disabled by default:

| Entity | Meaning |
| --- | --- |
| `<serial>_failed_readings` | Failed status readings since start (total increasing). Attributes: current streak, last failure kind and time, start and end of the running and the last outage. |
| `<serial>_filter_reset_status` | Outcome of the last filter reset: idle, running (being verified), confirmed, not confirmed, maintenance recorded (slaves with the option). |

The reset button (`<serial>_reset_filter`) is available when the filter status
is Medium or Bad. The press returns once the reset is sent. In the background
the unit is then read back up to three times, about 12 s apart; the status is
shown as reported, never assumed to be Good. A second press while this runs is
ignored. The button carries the attribute `reset_status` (idle, running,
confirmed, unconfirmed, acknowledged), the same outcome as the diagnostic
sensor above. The derived filter counters restart only after the unit confirms
the reset, not when the cloud merely accepts the request.

### Filter reset of slaves

A slave has the same reset button only while the option "Record the filter
maintenance of slaves" is on; the other controls of a slave stay read-only. The
reset goes to the slave alone. Unlike the vendor integration, the zone master
is not reset implicitly: clearing the master's counter without cleaning its
filter would hide a due cleaning, so the master keeps its own button. A slave
keeps its own filter counter, which the cloud cannot clear, so the read-back
normally finds it unchanged: the status is then "not confirmed" and the log
explains it once. With the option "Record the filter maintenance of slaves" a
maintenance record (time and the unit's value at that time, stored per entry)
is written instead, the status is "maintenance recorded", and `filter_status`,
`filter_problem` and the derived filter values read Good for that slave.
`filter_status_raw` and `filter_status_num` keep the unit's own value. The
record ends after "Maintenance record validity" days (1 to 3650,
default 90) or when the unit's own value changes. The filter lock of the
controls applies to masters only. Untested on hardware.

The disabled diagnostic timestamp sensors `<serial>_filter_maintenance_since`
(the time the maintenance was recorded) and `<serial>_filter_maintenance_until`
(the time the record ends) exist for slave units only, and only while the
option is on. They are unknown while there is no record.

### Reported values

Disabled by default, not diagnostic; they show exactly what the cloud reports,
for masters and slaves alike (a slave reports its own values, see also
`zone_operating_mode` for the master's mode):

| Entity | Shows |
| --- | --- |
| `<serial>_operating_mode_reported` | Operating mode of the unit, including a reported Turbo (the select cannot show it). `last_operating_mode` is a different value: the mode before the unit was switched off. |
| `<serial>_humidity_level_reported` | Humidity target as "Low (40 %)", "Medium (60 %)", "High (75 %)" |
| `<serial>_light_sensor_level_reported` | Twilight sensor: Off, Low sensitivity, High sensitivity or Not available |

### Signal strength in dBm

`signal_strength` keeps the raw cloud value. `signal_strength_dbm` is the same
value as a signed byte: dBm = raw - 256 (raw 204 is -52 dBm), shown only for raw
128..255. It was checked against access point readings of the same units.

### Numeric twins

Enum sensors have no long-term statistics. The disabled diagnostic sensors
`operating_mode_num`, `fan_speed_num`, `humidity_level_num`,
`filter_status_num`, `last_operating_mode_num` and `light_sensor_level_num`
(state class measurement) carry the same values as numbers.
The index of each value is fixed and never reordered:

| Twin | Index |
| --- | --- |
| `operating_mode_num` | Smart 0, Auto 1, Heat recovery 2, Night 3, Away 4, Surveillance 5, Timed extraction 6, Extraction 7, Intake 8, Master to slave flow 9, Slave to master flow 10, Off 11, Turbo (retired) 12 |
| `last_operating_mode_num` | The same index as `operating_mode_num` |
| `fan_speed_num` | Low 0, Medium 1, High 2, Night 3, Turbo 4 |
| `humidity_level_num` | Dry 0, Normal 1, Moist 2 |
| `filter_status_num` | Good 0, Medium 1, Bad 2 |
| `light_sensor_level_num` | Not available 0, Off 1, Low 2, Medium 3 |

There is no `air_quality_num`: the derived `air_quality_index` already is the
numeric air quality.

## House device

Values of the whole installation live on one device per house ("house device",
identifier `house_<house id>`, named after the house, no serial number). It
carries the house totals and the outdoor values (see below) and five
diagnostic sensors that are **disabled by default** because they identify the
installation:

| Platform | Unique ID | Value | Default |
| --- | --- | --- | --- |
| Sensor | `<house>_address` | Address of the house | Disabled |
| Sensor | `<house>_latitude` | Latitude in degrees | Disabled |
| Sensor | `<house>_longitude` | Longitude in degrees | Disabled |
| Sensor | `<house>_time_zone` | IANA time zone, else the UTC offset | Disabled |
| Sensor | `<house>_time` | House time reported at the last discovery | Disabled |

They are created only when the cloud reports the value. The privacy rule is
unchanged: address, coordinates and time are never attributes of any entity and
never part of the diagnostics download.

The disabled diagnostic sensor `house` on each unit is different: its state is
the house name exactly as the cloud holds it, so it is recorded in the history
and logbook like any state. If you named the house after its address, either
rename the house (the `rename_house` action) or leave this sensor disabled.

## NeuraCell-X

On the device `neuracell_x_<entry id>` ("NeuraCell-X"). Optional: nothing is
created until a radon or dew-point source is configured under **Configure**,
and only the entities of the configured sources exist. All are always
available and untested on real hardware. Unique IDs are
`<entry id>_neuracell_<key>`.

| Platform | Unique ID | Value | Created for |
| --- | --- | --- | --- |
| Binary sensor | `<entry id>_neuracell_radon_protection` | Radon protection active (safety); attributes `radon_threshold`, `radon_value_alarm`, `radon_signal_alarm` | any radon source |
| Binary sensor | `<entry id>_neuracell_radon_meter_connected` | Radon meter connected (connectivity) | any radon source |
| Sensor | `<entry id>_neuracell_radon_level` | Radon level, highest current value in Bq/m³ | radon sensors |
| Binary sensor | `<entry id>_neuracell_dewpoint_block` | Ventilation blocked (dew point) | any dew-point source |
| Binary sensor | `<entry id>_neuracell_dewpoint_controller_connected` | Dew-point controller connected (connectivity) | any dew-point source |
| Binary sensor | `<entry id>_neuracell_dewpoint_fallback` | Fallback ventilation active (problem) | any dew-point source |
| Sensor | `<entry id>_neuracell_dewpoint_indoor` | Dew point indoor in °C | the four sensors |
| Sensor | `<entry id>_neuracell_dewpoint_outdoor` | Dew point outdoor in °C | the four sensors |

Connected entities report "unknown" while the source has not been judged yet
(first 90 seconds after a start). Entities of a source that is no longer
configured are removed at the next reload.

## Derived data

All entities below come from the derived-data engine (see
[Derived data](DERIVED_DATA.md) for formulas and the recorder budget and the
[Derived data](DERIVED_DATA.md#options-and-counter-persistence) for the options). They exist per scope:

* **Unit** (`<serial>_<key>`): on the unit's own device.
* **Zone** (`<house>_<zone index>_<key>`): totals of the units of one zone, on
  the device of the zone's master (no extra device).
* **House** (`<house>_<key>`): totals of one house and the outdoor values, on
  the house device.

The house id appears in unique IDs only, never in names or attributes. Entities
marked as an estimate carry the attribute `estimate: true`; the helper
attributes `measurement_context` and `air_quality_raw` are not recorded. An
entity writes its state only when the engine reports a meaningful change
(rounding, threshold and minimum interval of the recorder budget), never on a
heartbeat. **Needs** names the precondition for creating the entity:
`outdoor` (an outdoor source is configured), `room_volume` (a volume is set for
the unit) and `udp` (local reception is not Off).

Numbers for an account with one house, two zones and two masters:

| Configuration | Unit entities (enabled / total) | Zone entities | House entities | Total |
| --- | --- | --- | --- | --- |
| Local reception on, no outdoor source | 48 / 146 | 10 / 12 | 5 / 6 | 63 / 164 |
| Local reception on, with outdoor source | 60 / 160 | 10 / 16 | 7 / 10 | 77 / 186 |
| Local reception off, no outdoor source | 42 / 128 | 10 / 12 | 5 / 6 | 57 / 146 |

A room volume adds one enabled air change rate per unit that has one (one more
enabled and one more in total; the totals above are without a room volume).

| Platform | Unique ID | Name | Unit | Default | Recorded | Needs |
| --- | --- | --- | --- | --- | --- | --- |
| Sensor | `<serial>_operating_hours` | Operating hours | h | Enabled | Yes |  |
| Sensor | `<serial>_on_hours` | Powered-on hours | h | Disabled | Yes |  |
| Sensor | `<serial>_operating_hours_today` | Operating hours today | h | Disabled | No |  |
| Sensor | `<serial>_runtime_mode_smart` | Runtime Smart | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_auto` | Runtime Auto | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_heat_recovery` | Runtime Heat recovery | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_night` | Runtime Night | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_away` | Runtime Away | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_surveillance` | Runtime Surveillance | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_timed_extraction` | Runtime Timed extraction | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_extraction` | Runtime Extraction | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_intake` | Runtime Intake | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_master_slave_flow` | Runtime Master to slave flow | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_slave_master_flow` | Runtime Slave to master flow | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_off` | Off time | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_mode_turbo` | Runtime Turbo | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_stage_night` | Runtime stage Night | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_stage_low` | Runtime stage Low | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_stage_medium` | Runtime stage Medium | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_stage_high` | Runtime stage High | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_stage_turbo` | Runtime stage Turbo | h | Disabled | Yes |  |
| Sensor | `<serial>_runtime_direction_exhaust` | Runtime exhaust direction | h | Disabled | Yes | udp |
| Sensor | `<serial>_runtime_direction_intake` | Runtime intake direction | h | Disabled | Yes | udp |
| Sensor | `<serial>_runtime_direction_stopped` | Runtime stopped or reversing | h | Disabled | Yes | udp |
| Sensor | `<serial>_reversals` | Direction reversals |  | Disabled | Yes | udp |
| Sensor | `<serial>_heat_recovery_cycles` | Heat recovery cycles |  | Disabled | Yes | udp |
| Sensor | `<serial>_half_cycle_duration` | Half cycle duration | s | Disabled | No | udp |
| Sensor | `<serial>_airflow` | Airflow | m³/h | Enabled | Yes |  |
| Sensor | `<serial>_fresh_air_flow` | Fresh air flow | m³/h | Disabled | Yes |  |
| Sensor | `<serial>_air_volume` | Air volume moved | m³ | Enabled | Yes |  |
| Sensor | `<serial>_air_change_rate` | Air change rate | 1/h | Enabled | Yes | room_volume |
| Sensor | `<serial>_power_estimate` | Estimated power | W | Enabled | Yes |  |
| Sensor | `<serial>_energy_estimate` | Estimated energy | kWh | Enabled | Yes |  |
| Sensor | `<serial>_heat_recovered_power` | Recovered heat power | W | Enabled | Yes | outdoor |
| Sensor | `<serial>_heat_recovered_energy` | Recovered heat energy | kWh | Enabled | Yes | outdoor |
| Sensor | `<serial>_ventilation_loss_power` | Ventilation heat loss power | W | Enabled | Yes | outdoor |
| Sensor | `<serial>_ventilation_loss_energy` | Ventilation heat loss energy | kWh | Enabled | Yes | outdoor |
| Sensor | `<serial>_moisture_recovered` | Recovered moisture | g/h | Disabled | No | outdoor |
| Sensor | `<serial>_dew_point` | Dew point | °C | Enabled | Yes |  |
| Sensor | `<serial>_absolute_humidity` | Absolute humidity | g/m³ | Enabled | Yes |  |
| Sensor | `<serial>_humidity_setpoint` | Humidity setpoint | % | Enabled | No |  |
| Sensor | `<serial>_humidity_setpoint_distance` | Humidity distance to setpoint | % | Enabled | Yes |  |
| Sensor | `<serial>_comfort` | Humidity comfort |  | Enabled | Yes |  |
| Sensor | `<serial>_room_temperature` | Room temperature (last valid) | °C | Enabled | Yes |  |
| Sensor | `<serial>_room_humidity` | Room humidity (last valid) | % | Enabled | Yes |  |
| Sensor | `<serial>_temperature_avg` | Temperature (average) | °C | Enabled | Yes |  |
| Sensor | `<serial>_humidity_avg` | Humidity (average) | % | Enabled | Yes |  |
| Binary sensor | `<serial>_measurement_valid` | Measurement representative |  | Enabled | Yes |  |
| Sensor | `<serial>_measurement_context` | Measurement context |  | Disabled | No |  |
| Sensor | `<serial>_drying_potential` | Drying potential | g/m³ | Enabled | Yes | outdoor |
| Binary sensor | `<serial>_outdoor_humidifies` | Outdoor air would humidify |  | Enabled | Yes | outdoor |
| Sensor | `<serial>_air_quality_index` | Air quality index |  | Enabled | Yes |  |
| Sensor | `<serial>_filter_hours` | Filter operating hours | h | Enabled | Yes |  |
| Sensor | `<serial>_filter_remaining_hours` | Filter remaining hours | h | Enabled | Yes |  |
| Sensor | `<serial>_filter_alarm_predicted` | Filter alarm expected on |  | Enabled | No |  |
| Sensor | `<serial>_filter_clean_due` | Filter cleaning due |  | Disabled | No |  |
| Sensor | `<serial>_filter_replace_due` | Filter replacement due |  | Disabled | No |  |
| Sensor | `<serial>_filter_last_reset` | Filter last reset |  | Disabled | No |  |
| Sensor | `<serial>_filter_medium_hours` | Filter hours at Medium | h | Disabled | No |  |
| Sensor | `<serial>_filter_alarm_hours` | Filter hours at alarm | h | Disabled | No |  |
| Binary sensor | `<serial>_humidity_exhaust_active` | Humidity exhaust active |  | Enabled | Yes |  |
| Binary sensor | `<serial>_night_reduction_active` | Night reduction active |  | Enabled | Yes | udp |
| Binary sensor | `<serial>_timed_exhaust_active` | Timed extraction active |  | Enabled | Yes |  |
| Binary sensor | `<serial>_free_cooling_active` | Free cooling active |  | Enabled | Yes | udp |
| Sensor | `<serial>_smart_behaviour` | Smart behaviour |  | Enabled | Yes | udp |
| Sensor | `<serial>_timed_exhaust_ends` | Timed extraction ends |  | Disabled | No |  |
| Sensor | `<serial>_damper_state` | Damper state |  | Disabled | No |  |
| Sensor | `<serial>_humidity_alarm_duration` | Humidity alarm duration | h | Disabled | Yes |  |
| Sensor | `<serial>_humidity_alarm_today` | Humidity alarm today | min | Disabled | No |  |
| Sensor | `<serial>_humidity_alarm_current` | Humidity alarm since: start of the running alarm (timestamp; unknown without an alarm) | | Disabled | No |  |
| Sensor | `<serial>_night_alarm_duration` | Night alarm duration | h | Disabled | Yes |  |
| Sensor | `<serial>_night_alarm_today` | Night alarm today | min | Disabled | No |  |
| Sensor | `<serial>_night_alarm_current` | Night alarm since: start of the running alarm (timestamp; unknown without an alarm) | | Disabled | No |  |
| Sensor | `<serial>_command_latency` | Last command latency | s | Disabled | No |  |
| Sensor | `<serial>_command_latency_cloud` | Command latency (cloud) | s | Disabled | No |  |
| Sensor | `<serial>_command_latency_local` | Command latency (local) | s | Disabled | No |  |
| Sensor | `<serial>_command_latency_average` | Average command latency | s | Disabled | No |  |
| Sensor | `<serial>_commands_sent` | Commands sent |  | Disabled | Yes |  |
| Sensor | `<serial>_commands_confirmed` | Commands confirmed |  | Disabled | Yes |  |
| Sensor | `<serial>_commands_unconfirmed` | Commands unconfirmed |  | Disabled | Yes |  |
| Sensor | `<serial>_commands_rejected` | Commands rejected |  | Disabled | Yes |  |
| Sensor | `<house>_<zone>_zone_airflow` | Zone airflow | m³/h | Enabled | Yes |  |
| Sensor | `<house>_<zone>_zone_power` | Zone estimated power | W | Enabled | Yes |  |
| Sensor | `<house>_<zone>_zone_energy` | Zone estimated energy | kWh | Enabled | Yes |  |
| Sensor | `<house>_<zone>_zone_air_volume` | Zone air volume moved | m³ | Enabled | Yes |  |
| Sensor | `<house>_<zone>_zone_running_units` | Zone running units |  | Enabled | Yes |  |
| Sensor | `<house>_<zone>_zone_units` | Zone units |  | Disabled | No |  |
| Sensor | `<house>_<zone>_zone_heat_recovered_power` | Zone recovered heat power | W | Disabled | Yes | outdoor |
| Sensor | `<house>_<zone>_zone_heat_recovered_energy` | Zone recovered heat energy | kWh | Disabled | Yes | outdoor |
| Sensor | `<house>_house_airflow` | House airflow | m³/h | Enabled | Yes |  |
| Sensor | `<house>_house_power` | House estimated power | W | Enabled | Yes |  |
| Sensor | `<house>_house_energy` | House estimated energy | kWh | Enabled | Yes |  |
| Sensor | `<house>_house_air_volume` | House air volume moved | m³ | Enabled | Yes |  |
| Sensor | `<house>_house_running_units` | House running units |  | Enabled | Yes |  |
| Sensor | `<house>_house_units` | House units |  | Disabled | No |  |
| Sensor | `<house>_house_heat_recovered_power` | House recovered heat power | W | Disabled | Yes | outdoor |
| Sensor | `<house>_house_heat_recovered_energy` | House recovered heat energy | kWh | Disabled | Yes | outdoor |
| Sensor | `<house>_outdoor_dew_point` | Outdoor dew point | °C | Enabled | Yes | outdoor |
| Sensor | `<house>_outdoor_absolute_humidity` | Outdoor absolute humidity | g/m³ | Enabled | Yes | outdoor |

## Default entities per unit

Each controllable zone master or Gemini unit receives the entities below. Configured slave units receive sensor and binary-sensor entities only (see [CONTROLS.md](CONTROLS.md)).

| Platform | Entity | Default |
| --- | --- | --- |
| Fan | Ventilation power and speed | Enabled |
| Fan preset | Night operation | Enabled |
| Climate | One card per unit: off / fan only, operating modes, fan speed, humidity target | Enabled |
| Select | Operating mode | Enabled |
| Select | Humidity target | Enabled |
| Select | Twilight sensor | Enabled when supported |
| Sensor | Temperature | Enabled |
| Sensor | Humidity | Enabled |
| Sensor | Air quality | Enabled |
| Sensor | Filter status | Enabled |
| Sensor | Fan speed (as reported, including automatic Night and Turbo) | Enabled |
| Sensor | Zone master operating mode (slave units only) | Enabled |
| Binary sensor | Humidity alarm | Enabled |
| Binary sensor | Filter attention | Enabled |
| Binary sensor | Night detected | Enabled |
| Binary sensor | Schedule active | Enabled |
| Binary sensor | Cloud connection (diagnostic, stays available while a unit is offline) | Enabled |
| Binary sensor | Local connection (diagnostic, with local reception) | Enabled |
| Switch | Schedule control | Enabled when supported |
| Button | Reset filter status | Available when the filter status is Medium or Bad |
| Calendar | Weekly schedule (editable when supported) | Enabled when a schedule exists |
| Sensor | Signal strength, raw and in dBm | Disabled |
| Sensors | Numeric twins of operating mode, last operating mode, fan speed, humidity target, twilight sensor and filter status (long-term statistics) | Disabled |
| Sensor | Last operating mode | Disabled |
| Sensors | Filter maintenance recorded and valid until (slaves, with the maintenance option) | Disabled |
| Sensors | Reported operating mode, humidity target and twilight sensor (exactly as the cloud reports them) | Disabled |
| Sensor | Weekly schedule entries and details | Disabled when available |
| Sensors | Device role, type, subtype, and cloud IDs | Disabled |
| Sensors | Installation and firmware versions | Disabled |
| Sensors | House, zone, and room assignment | Disabled when available |

## Recorder budget

An entity must not change its state or attributes without a reason: Home
Assistant writes a recorder row for every change and the integration cannot
exclude its entities from the recorder. Therefore:

- Times and ages that move with every poll or heartbeat are no entities
  (retired: `last_seen`, `last_seen_cloud`, `last_seen_local`, `heartbeat_age`,
  `cloud_last_success`, `measurement_last_valid`). The connection sensors carry
  the same information in `last_reported` and `last_contact`.
- Counters of runtime, volume, energy and alarm sums change while a unit runs.
  Each is written at most every 5 minutes; the exact value is written when the
  unit stops, at local midnight and when the entry unloads. See
  [DERIVED_DATA.md](DERIVED_DATA.md).
- A running alarm shows its start (one row per alarm), not a running duration.
- The connection sensors keep `last_contact` across a restart.
- A test sets up every entity, lets ten minutes of unchanged data pass and
  fails if any entity changes without a real input change.
