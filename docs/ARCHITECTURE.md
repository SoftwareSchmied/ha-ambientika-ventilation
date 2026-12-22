# Architecture

One config entry represents one Ambientika cloud account. It owns one shared
`aiohttp` session-backed API client and one `DataUpdateCoordinator`.

The client centralizes authentication, token refresh, concurrency limiting,
HTTP classification, backoff, JSON parsing, and non-sensitive request metrics.
The coordinator refreshes static discovery and read-only schedules separately
from dynamic status. Status polling prefers one aggregate request per house and
falls back to individual devices for missing packets. Successful device data is
retained through partial outages, and commands are followed by a read-back
(after 3 s, once more after another 3 s).

Non-Gemini controls are master-oriented, matching the official app's zone
model. Status polling includes configured slaves, independently of whether a
device is controllable. A usable house-batch packet avoids an individual
request; a missing or empty packet triggers per-device fallback. Individual
responses identifying a different device are rejected. A packet must contain
at least one parsed dynamic value; metadata alone is insufficient. Missing
measurement fields remain unknown, and false/zero values remain valid.

HTTP 403/404 status failures are retried after 1, 2 and 5 minutes; the fourth
rejection in a row blocks the device until the next successful discovery,
normally six hours later. A usable batch packet can recover the device sooner.
Transient errors remain eligible for the next regular poll. A failed device's
previous readings are retained but its entities are unavailable. Discovery
also removes obsolete failure suppression for removed or reconfigured devices.

Slave sensor and binary-sensor entities are added dynamically when status first
becomes available. Controls are prohibited if either discovery or status marks
the device as a slave or not configured, including when those sources disagree.
After promotion to master, both sources must stop reporting a read-only role
before controls become usable. Devices marked as not configured during
discovery are excluded from status polling and retain only static diagnostics.
Schedule discovery remains limited to controllable devices.

The coordinator is the single enforcement point for device-type mode lists,
mode-dependent writable fields, schedule/manual exclusion, and the bad-filter
write lock.

Platforms consume immutable combined device/status models. Their entity unique
IDs use `<serial>_<entity-key>`; device registry identifiers use
`(ambientika_ventilation, <serial>)`. These identifiers are compatibility
contracts and must not change after release.

New device serials are detected by platform listeners after coordinator
updates. Optional controls are instantiated only after the corresponding
capability is observed. Unknown enum values are retained in the model but are
not emitted as invalid Home Assistant enum states.

The parser deliberately accepts both documented and app-observed wire shapes,
including numeric/string weekdays, numeric/string enums, legacy role `NC`, and
both signal-strength spellings.

## Security boundaries

The integration sends credentials only to one HTTPS host: the Ambientika API host that the setup
stores (an entry that was edited by hand may name another HTTPS host).
It logs neither credentials nor bodies. Diagnostics use redacted identifier
suffixes and omit user-created names and full cloud payloads. The vendor API
does not currently offer OAuth/PKCE; this limitation is documented rather than
hidden behind a custom token scheme.

## Integration type (`iot_class`)

The manifest says `cloud_polling` although the optional local UDP broadcast
pushes data as well. Home Assistant allows only one class per integration, and
the rule is to describe the primary connection. The cloud is the one source
that is always required: the account is the config entry, setup needs one
successful cloud poll, all controls and writes go through it, and several
values (temperature, humidity, air quality, filter state) exist only there.
The UDP listener is optional, can be switched off and only adds the physical
state. `local_push` would claim that the integration works without the cloud,
and a mixed class does not exist, so `cloud_polling` is the honest choice.

## Hybrid data model (cloud + local)

`datapoints.py` and `hub.py` are pure Python (no Home Assistant imports); the
setup, the coordinator and the platforms use them as described under
"Wiring".

Ambientika units are reported by the cloud REST API; a passive local UDP
broadcast adds the physical state. For every value that exists in both
sources there is a cloud variant, a local variant and an effective value.

### Sources

| Source | Provides | Notes |
|---|---|---|
| `cloud` | settings, measurements, alarms, filter, signal, mode | polled every 60 s by default (30 to 600 s, option) |
| `local_udp` | coupling, direction, physical stage, liveness | master only, heartbeat ~27 s plus a frame on every change |
| `expected` | pending command values | lifetime 30 s by default (60 s for commands), cleared when the cloud confirms |
| `cloud_heuristic` | `running` derived from the mode | fallback only |
| `local_tcp` | reserved | not used yet |

Slaves never transmit. Their direction is derived from the zone coupling:
opposite runs reverse to the master, same runs alike, idle is stopped. UDP has
no temperature or humidity.

### Freshness

| Source | Fresh | Stale | Gone |
|---|---|---|---|
| UDP | last frame < 3 heartbeats (~81 s) | 3 heartbeats missed | 5 min or more |
| Cloud | last good poll < 150 s (or held, see below) and device not failed | older, device failed or no status | no poll for 150 s |
| Expected | < 30 s (60 s for commands) | expired | - |

One timer per hub (`evaluate()`, every 10 s) ages the sources; there are no
per-entity timers.

While a failed poll is tolerated (fewer failed polls in a row than the option
**Failed polls before unavailable**), the coordinator holds the cloud values in
the hub until the next poll is due plus 60 s (`hold_cloud`), so that the
entities that read the hub keep their values as long as the other entities. The
failure beyond the threshold and every successful poll end the hold. When the
cloud answers but every unit is offline, `cloud_answered()` keeps the account's
cloud reachable sensor on.

### Selection rules

- Priority: local, then expected, then cloud.
- Hysteresis: cloud to local only after 2 local frames; local to cloud
  immediately when local is stale. A datapoint without cloud alternative
  (direction, stage) uses local from the first frame.
- Settings (operating mode, fan speed setting, humidity level, light level)
  come from expected or cloud only. Controls follow the setting, never the
  physical state, so an idle unit in Away mode is not shown as off.
- The UDP stage and the cloud fan speed are different quantities and never
  conflict. A conflict is counted once per episode when the cloud still
  disagrees with a fresh local `power` more than 2 cloud cycles after the
  local change.
- Notifications are sent only when the effective value, the source, the
  availability or a raw variant changes. Identical heartbeats notify nothing.
  The connectivity sensors are the exception: they subscribe to every accepted
  local frame (`subscribe_local_contact`) and to every successful poll and
  rewrite their unchanged state, which moves only `last_reported` and writes no
  recorder row. Times and ages are no datapoints: they would change with every
  poll or heartbeat.
- Local `power` claims "on" only for a moving direction or a non-idle
  coupling. An idle frame makes no claim (`None`), because a unit in Away mode
  idles locally for long periods while it is on; the effective value then
  falls back to expected or cloud.
- `physical_stage` is `None` while the unit is idle or stopped with idle
  coupling, because the frame keeps the last stage while the unit is off.

### Per-device data source

`data_source` is `local_udp` (local engaged and cloud fresh), `cloud`,
`degraded` (only one of the two sources works although both were expected,
for example a cloud outage while UDP still flows) or `offline`.

### Entity schema

- The effective entity keeps the unique ID `<serial>_<key>`, so history and
  automations survive.
- For datapoints with `has_variants` (`power`, `running`) the
  variants `<serial>_<key>_cloud` and `<serial>_<key>_local` always exist but
  are disabled by default. The option "Create raw source variants" enables
  them in the entity registry before the platforms load (no reload needed).
- Local-only datapoints (direction, physical stage, coupling)
  and the diagnostic `data_source` are normal entities.
- The attribute `source` is recorded (few distinct values); `age_s` is listed
  in `_unrecorded_attributes`.
- Hub-backed entities (`AmbientikaHubEntity`, `entity.py`) subscribe with
  `hub.subscribe()` and write state only from the callback, never from
  coordinator updates.
- The cloud health (`CloudHealth`) is shown by entities of a separate
  account-level service device (identifier `cloud_<entry id>`).

### Wiring

- `__init__.py` creates one `AmbientikaHub` per entry (`runtime_data.hub`,
  `cloud_ttl_s = max(150, 2.5 x scan interval)`) and one 10 s timer calling
  `hub.evaluate()`.
- The coordinator feeds the hub after every successful poll, also an unchanged
  one (`update_cloud`, with offline devices counted as failed) and passes the
  `CloudHealth` built from the request metrics. A failed poll updates the
  health and, while it is tolerated, holds the cloud values (see Freshness).
- Commands: `_async_execute_write` calls `hub.set_expected()` (60 s) before the
  request and `clear_expected()` when the cloud rejects it. Controls keep
  reading the coordinator data (cloud plus written values), never UDP.
- `local_manager.AmbientikaLocal` owns one `AmbientikaUdpListener` per house id
  of the topology, feeds `hub.update_local()`, asks the coordinator for a
  refresh at most every 30 s after a UDP-detected change of the coupling or
  the fan stage (not after a plain reversal), runs the automatic
  probe and raises the repair issues.
- Reception mode (option `local_udp`): `off` never listens; `on` always
  listens and raises a repair issue when a port cannot be bound or no frame
  arrives for 5 minutes (resolved by the first frame); `auto` runs `probe()`
  for up to 60 s in the background after setup and keeps the listener only if
  frames with the account's house id arrive. The result is stored; without
  detection the next restart probes again.

### Persistence

`export_topology()` / `import_topology()` exchange plain dictionaries (device
serial, house, zone index, role, type) for a Home Assistant `Store`
(`.storage/ambientika_ventilation.<entry id>`, together with the last probe
result). The topology is imported at start and saved (delayed) when it
changes; the file is removed with the config entry. Setup currently still
requires a successful first cloud poll, so the cache does not yet allow a
local-only start while the cloud is unreachable; that is planned for a later
release.

## Derived data (analytics)

`analytics.py` (engine), `analytics_descriptions.py`, `psychrometrics.py` and
`weather_input.py` are pure Python. `analytics_manager.AmbientikaAnalytics`
(one per entry, `runtime_data.analytics`) is the Home Assistant side:

- **Store:** counters live in `.storage/ambientika_ventilation.analytics.<entry
  id>` (own file, loaded at setup, `async_delay_save` every five minutes while
  no write is pending, saved on unload, removed with the entry).
- **Updates:** one pass updates all units (snapshots built with
  `snapshot_from_values` from `hub.resolve()` plus the zone and the tracker's
  reversals), then the zone and house totals. Triggers: a coordinator poll
  listener (`async_add_poll_listener`, called for every successful poll,
  changed or not, because `always_update=False` silences the regular
  listeners), the regular listener for command results, every local *change*
  (`AmbientikaLocal.add_change_listener`, not heartbeats) and a 60 s timer
  while a unit is on. There is no second poll. Entities subscribe per scope
  and receive only `Derived.changed`.
- **Commands:** the coordinator's `command_observer` (a protocol the manager
  implements) is told about `command_sent` before the request,
  `command_confirmed` when the read-back matches, `command_rejected` on every
  failure path and `filter_reset` after an accepted reset. A local change that
  shows the expected power or coupling (`local_matches`) confirms with
  `source="local"`. The 60 s timer expires unconfirmed commands.
- **Outdoor source:** the options select a weather entity or temperature and
  humidity sensors. State changes (`async_track_state_change_event`) and every
  pass read the current states (units converted, unavailable clears the
  input, the entity's `last_reported` gives the age) into `WeatherInput`.
- **Entities:** `derived_entity.AmbientikaDerivedEntity` plus the thin
  `AmbientikaDerivedSensor` / `AmbientikaDerivedBinarySensor` classes build
  everything from the `DerivedDescription`. `analytics.targets(platform)`
  yields the entities that exist now: it applies the `requires` rules and
  assigns the device (unit; zone master; house device
  `(ambientika_ventilation, house_<id>)`).
