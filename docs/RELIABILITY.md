# Reliability and cloud usage

How the integration talks to the cloud, retries, merges and confirms commands. Back to the [README](../README.md).

Device status is refreshed every 60 seconds by default, preferably through one
aggregate request per house. The interval can be changed under **Configure**
(30 to 600 seconds; the unit itself reports only about every 30 seconds). After
a command the integration polls every 30 seconds for three minutes. While the
cloud is unreachable it slows down step by step to at most ten minutes, and it
returns to the normal pace with the first successful poll. Missing packets
automatically fall back to per-device requests. Discovery metadata and server
features are refreshed every six hours; names, roles, and firmware versions are
also read from every status response, so a firmware update or rename shows up
within one poll (the device registry is updated and an
`ambientika_ventilation_device_changed` event is fired). Weekly schedules are
requested only for units that report a schedule, and as soon as one starts
reporting it. Poll requests make a single attempt, because the next poll is the
retry; commands and discovery retry with bounded exponential backoff and
jitter. Requests are limited to three in parallel, with a separate lane for
commands. Each request times out after 10 seconds. A failure of one optional
resource or device retains its last good data and does not block other devices.
A failed poll keeps the previous values: the entities become unavailable only
after the configured number of failed polls in a row (option **Failed polls
before unavailable**, default 3), and this holds for the values that come from
the local and cloud merge (physical stage, power, running) as well. A unit that
reports itself offline, or whose status cannot be read, is unavailable at once
and recovers with its next successful update. The cloud reachable sensor stays on
while the cloud answers, also when every unit is offline. An
empty discovery answer for an account that had devices is treated as a cloud
error and the known devices are kept. The integration uses its own connection
pool that keeps connections open for two minutes, which avoids a new TLS
handshake with every poll, and it renews the login token 30 days before it
expires.

For each configured slave missing from the house batch, polling adds one
individual status request per cycle. A unit whose status request is rejected
with HTTP 403 or 404 is asked again after 1, 2 and 5 minutes and is only
skipped until the next discovery (normally every six hours) after four
consecutive rejections, so a short outage does not disable it. Empty status
packets and packets identifying another device are not used as that device's
readings. The API supplies no measurement timestamp, so a successful cloud read
cannot establish when the unit last measured a value. Entities update only when
a poll brings new data.

Turbo is offered only when the unit reports it as available and the server
feature flag `turboMode` is on. Like the app, a missing flag counts as off; to
keep one failed feature flag request from hiding Turbo, the last flags that were
read successfully are stored and used until the next successful read. Field names
are read regardless of capitalization. The legacy Turbo operating mode is shown
read-only in the "Last operating mode" sensor. Unknown enum values show as
unknown and keep the raw text in the `raw_value` attribute.

Controls send only values documented as writable by the current API and
confirmed by the official Android app. Every write sends a complete, validated
state. Commands for the same unit that arrive within about 0.4 seconds are
merged into one request and are based on the last known state plus commands not
yet confirmed, so a scene that sets mode and humidity no longer overwrites
itself. The written values are shown at once and read back after 3 seconds (a
second time after another 3 seconds), because the cloud needs about 0.2 to 3
seconds to reflect a command. A poll that was started before or right after a
command never overwrites the commanded values.

The action `ambientika_ventilation.set_state` sets operating mode, fan speed,
humidity target, and twilight sensor setting of one or more units in a single
command; only the given values change and the usual mode rules apply.

## When did a unit last answer?

The connection sensors answer this without filling the recorder database:

| Question | Entity | Where to read it |
| --- | --- | --- |
| Does the cloud have current data for the unit? | `binary_sensor.<unit>_cloud_connection` | state; `last_reported` is the last successful poll |
| Does the unit send local frames? | `binary_sensor.<unit>_local_connection` | state; `last_reported` is the last frame |
| Does the integration reach the cloud at all? | `binary_sensor.ambientika_cloud_cloud_reachable` | state; `last_reported` is the last successful poll |

While a sensor is off, the attribute `last_contact` holds the time of the last
contact. It is set when the sensor turns off and removed when it turns on.

```jinja
{{ relative_time(states.binary_sensor.living_room_local_connection.last_reported) }}
{{ state_attr('binary_sensor.living_room_cloud_connection', 'last_contact') }}
```

Why no "last seen" sensor: a time that moves with every poll or heartbeat is a
new state every minute, and Home Assistant writes a recorder row for each of
them (together about 8 000 rows per day and unit). A rewrite with an unchanged state
only moves `last_reported`, which the recorder stores in the existing row.
The retired sensors' values are part of the diagnostics download
(`local_last_seen`, `cloud_last_seen`, ages and the cloud health times).

## Database load

The integration itself writes no ticking timestamps or ages: nothing changes
without a real input change, and a test checks that ten minutes of unchanged
data produce no state change (see "Recorder budget" in
[ENTITIES.md](ENTITIES.md)). The remaining changes are real measurements:

- **Reversal states** (`direction`, `physical_stage`, `running`,
  `running_local` and `measurement_context`): a unit in heat recovery reverses
  its fan about every 70 seconds and stops for about 10 seconds each time. Each
  of these five states changes with it, which is about 100 rows per hour and
  state for every unit in heat recovery. `direction`, `physical_stage` and
  `running` are enabled by default (the first two need local reception and
  exist only for units whose zone sends frames); `running_local` exists with
  the option "Create raw source variants" and `measurement_context` is
  disabled by default, both only add rows once you enable them. They are
  physical states and are deliberately not smoothed; exclude the ones you do not
  need from the recorder (see below). A unit that is not in heat recovery
  changes them far less often.
- **Signal strength** (`signal_strength`, `signal_strength_dbm`): follows the
  radio level of the unit. Disabled by default.
- **Raw humidity** (`humidity_raw`) and the temperature and humidity readings:
  follow the room. `humidity_raw` is disabled by default.
- Values derived from the readings (dew point, absolute humidity, comfort, the
  averages and the outdoor values) are written at most every five minutes each.
  The raw readings themselves are not delayed.
- Counters of derived data (runtime, volume, energy) change while a unit runs,
  at most every five minutes each.

If you want to keep single entities out of the database, exclude them in the
recorder with explicit entity IDs. Use the exact IDs from your entity list;
broad patterns such as `sensor.*` or `*_ambientika_*` also remove entities you
want to keep:

```yaml
recorder:
  exclude:
    entities:
      - sensor.living_room_direction
      - sensor.living_room_signal_strength
```

An excluded entity still shows its current state and works in automations; it
only has no history and no long-term statistics. Entities that are not enabled
write nothing at all.
