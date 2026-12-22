# Installation, migration and removal

Installation with HACS or by hand, sign-in options, discovery, stale devices, updating, downgrading, coexistence, and how to migrate from the former integration. Back to the [README](../README.md).

## Quick installation

### HACS

Ambientika Integration is included in the
[default HACS catalog](https://github.com/hacs/default/pull/10223).

1. Open **HACS** and search for **Ambientika Integration**, or use the
   **Open this repository in HACS** button above.
2. Install **Ambientika Integration** and restart Home Assistant.
3. Open **Settings → Devices & services → Add integration** and select
   **Ambientika Integration**.

### Manual

Copy `custom_components/ambientika_ventilation` into the `custom_components`
directory of your Home Assistant configuration, restart Home Assistant, and
add the integration from the user interface.

To remove the integration, delete its config entry under **Settings → Devices &
services**, uninstall it in HACS, and restart Home Assistant. Removing the
config entry does not delete the account or change any device configuration in
the Ambientika cloud.

## Credentials, discovery and stale devices

- **Do not store the password:** The setup and reconfigure forms offer this
  option (off by default). Only the 180-day token is then kept in the Home
  Assistant storage; it is renewed automatically about 30 days before it
  expires. If renewal fails, or Home Assistant was offline for longer than the
  token lives, you are asked to sign in again (reauthentication). The
  trade-off: no password on disk, but occasional reauthentication instead of
  silent re-login.
- **Discovery:** Units announce the DHCP host names `VMC_<MAC>` and
  `GMN_<MAC>`. Home Assistant then offers the setup; the cloud credentials are
  still required. Nothing is offered once the account is configured.
- **Stale devices:** A device the cloud no longer reports can be deleted
  manually. It is also removed automatically after it was missing from four
  consecutive successful discoveries (about 24 hours). Failed or empty
  discoveries never remove anything. The stored counters of a unit are kept
  until its device is removed, so a single discovery answer that leaves the unit
  out loses nothing.

## Updating, downgrading and running next to the vendor integration

### Updating

An update from 0.9.x or from a beta keeps every existing unique ID, entity ID,
device, name and area. Config entries need no migration (entry version 1.1 is
unchanged), options that an older version did not know use their defaults, and
the stores of earlier betas are read as they are. New entities are added next
to the old ones; the raw `_cloud` and `_local` variants and most diagnostics
start disabled. Entities that development builds had created and that no
version provides any more are deleted from the registry at the next start. The
entry title "Ambientika Ventilation" is renamed to "Ambientika Integration";
a title you chose yourself is kept. HACS offers a beta only after you enable
beta versions for the repository; every update needs a restart.

An update from a beta removes the retired "last seen" sensors (`last_seen`,
`last_seen_cloud`, `last_seen_local`, `heartbeat_age`, `cloud_last_success`
and `measurement_last_valid`). Change automations, dashboards and templates
that use them to the connection sensors, see [When did a unit last answer?](RELIABILITY.md#when-did-a-unit-last-answer).

One limitation applies to an update from beta.1: raw source variants (the
`_cloud` and `_local` entities) that you enabled under beta.1 are not disabled
automatically when you later switch "Create raw source variants" off. From
beta.2 on, the option disables only the variants the integration enabled
itself; disable the older ones by hand in the entity list.

### Downgrading

Going back to 0.9.3 (or to beta.1) works, but it is not a clean undo:

- The entry data and its version stay readable; the options and the extra
  entry data key of newer versions are ignored by older ones. An entry that
  was set up with a token only (no stored password) cannot be read by 0.9.3,
  which needs the password: add the entry again after the downgrade.
- Entities and devices that only the newer version provides (climate,
  calendar, house, cloud service and NeuraCell-X devices, derived data) stay in
  the registry and show as "no longer provided" until you delete them. Their
  history stays, and they come back when you update again.
- The newer version keeps up to five small files in `.storage`
  (`ambientika_ventilation.*`: topology, counters, NeuraCell-X baselines, cloud
  feature flags and filter records). An older version neither reads nor deletes
  them; removing the entry with an older version leaves them behind. They are
  safe to delete while Home Assistant is stopped.
- Back up the Home Assistant configuration before a downgrade.

### Running next to the vendor integration

The vendor integration (`ambientika`) and this one use different domains, so
they share no config entry, device, entity or unique ID and can be installed at
the same time. Both read the same cloud account and therefore poll the cloud
twice, which doubles the load on the vendor's servers and may make updates a
little slower; use only one of them in the long run. The optional local UDP
listeners bind their ports with `SO_REUSEPORT`, so another listener on the
same host can receive the broadcasts as well. Whether the cloud accepts two
parallel sign-ins of the same account has not been verified on hardware; if
one integration is signed out repeatedly, remove one of them.

## Migrating from the former integration

This project deliberately uses the new `ambientika_ventilation` domain so it
does not inherit unstable config entries or name-based unique IDs from the
former `ambientika` integration. Remove the former integration, restart Home
Assistant, install this project, and configure the account again.

The climate entity of the former integration has a counterpart here
(`climate.<unit>`, unique ID `<serial>_climate`), but with honest semantics:
there is no `hvac_action` and no target temperature, the humidity target shows
the real levels 40, 60 and 75 % instead of 1..3, and turning on restores the
last operating mode instead of always starting Auto. The cloud updates that
"last operating mode" with a delay of up to a few minutes after fast mode
changes, so turning on right after several quick changes can pick an older
mode. The fan entity and the
explicit selects remain available next to it. Automations that targeted the
old climate entity must be pointed at the new entity once.

Back up the Home Assistant configuration before replacing an installed custom
integration. Existing automations must be updated to reference the new entities.

### What does not carry over

The two integrations have different domains (`ambientika` and
`ambientika_ventilation`), so every entity of this integration is a new entity
with a new unique ID. Home Assistant cannot move history between them:

- **History and statistics stay with the old entities.** The new entities start
  empty. Graphs, long-term statistics and logbook entries of the old entities
  are not merged into the new ones; they stay readable as long as the old
  entities (or their statistics) are kept.
- **Entity IDs are not taken over.** A new entity gets a free entity ID. If you
  want the old ID on the new entity, rename the old entity first, then rename
  the new one.
- **Customisations are not taken over:** names, icons, areas, labels and
  aliases of the old entities have to be set again.

### Mapping of the vendor entities

Unique IDs have the form `<serial>_<key>` in both integrations; only the key
differs for some entities. Entity IDs follow the entity names and therefore
differ too. To find an entity quickly, open **Settings → Devices & services →
Entities** and search for the key (for example `reset_filter`).

| Vendor key | Entity here (key) | Note |
| --- | --- | --- |
| `climate` | `climate` | Different semantics, see above. |
| `operating_mode_select` | `operating_mode` (select) | Masters and Gemini units only. |
| `fan_speed_select` | `ventilation` (fan: percentage, presets) and the `set_state` action | Night cannot be written, see "Deliberate differences". The fan speed reported by the cloud is the sensor `fan_speed`. |
| `humidity_level_select` | `humidity_level` (select) | |
| `light_sensor_level_select` | `light_sensor_level` (select) | |
| `temperature`, `humidity` | `temperature`, `humidity` | Same keys. A saturated sensor reading above 100 % is shown as 100 here; the value as reported is `humidity_raw`. |
| `temperature_avg`, `humidity_avg` | `temperature_avg`, `humidity_avg` | Built from valid room readings only. |
| `air_quality` | `air_quality` | |
| `filter_status` | `filter_status` | |
| `filter_status_raw` | `filter_status_raw` | Diagnostic, disabled by default. |
| `operating_mode` (sensor), `humidity_level` (sensor), `light_sensor_level` (sensor) | the states of the selects `operating_mode`, `humidity_level`, `light_sensor_level` | The selects carry the state. |
| `operating_mode_raw` | `operating_mode_reported` | Diagnostic. Also `humidity_level_reported`, `light_sensor_level_reported`. |
| `fan_speed` | `fan_speed` | |
| `humidity_raw` | `humidity_raw` | Diagnostic, disabled by default. |
| `device_role`, `last_operating_mode`, `zone_index` | `device_role`, `last_operating_mode`, `zone_index` | Diagnostics, disabled by default. |
| `operating_mode_num`, `fan_speed_num`, `humidity_level_num`, `filter_status_num`, `last_operating_mode_num`, `light_sensor_level_num` | same keys | Diagnostic, disabled; they let long-term statistics follow the enum. |
| `air_quality_num` | `air_quality_index` | Derived sensor, see [DERIVED_DATA.md](DERIVED_DATA.md). |
| `operating_mode_raw_num`, `filter_status_raw_num` | `operating_mode_num`, `filter_status_num` | The numeric twins carry the unit's own value already. |
| `humidity_alarm` | `humidity_alarm` | |
| `night_alarm` | `night` | Binary sensor "Night detected". |
| `filter_reset` | `reset_filter` | Button; offered at filter status Medium and Bad. |
| `reset_state` | `filter_reset_status` | Diagnostic, disabled by default. |
| `poll_failures` | `failed_readings` | Diagnostic, disabled by default. |
| `last_status` | none | Replaced by the connection sensors (`cloud_connection`, `local_connection`): their `last_reported` is the time of the last contact. See [RELIABILITY.md](RELIABILITY.md). |
| Filter acknowledged since / valid until | `filter_maintenance_since`, `filter_maintenance_until` | Timestamp diagnostics for slaves, disabled by default, only with the option "Record the filter maintenance of slaves". |
| NeuraCell-X device | NeuraCell-X device | See [NEURACELL_X.md](NEURACELL_X.md); the options differ (no cloud meter as a source). |

The vendor creates all entity types for slave units too; here a slave gets
sensors and binary sensors only (optionally the filter reset button).

### Moving automations, scripts and dashboards

1. Install and set up this integration next to the old one (see above), and
   check that the entities show the same values.
2. Look up each old entity in the table and note its new entity ID.
3. Replace the entity IDs in automations, scripts, scenes, templates and
   dashboard cards. **Search related** in the settings of an old entity lists
   the automations, scripts and scenes that use it; dashboards and templates
   are easiest to find with a text search over the YAML files.
4. Services: the entity services (`select.select_option`, `climate.*`,
   `fan.*`, `button.press`) work the same way on the new entities; the options
   of the selects use the translated names of this integration. The actions
   `ambientika_ventilation.*` are new, see the README.
5. Use the new entities for a few days, then remove the vendor integration.

Triggers and conditions on the state of the select entities use the option
names of this integration; check them in the entity's dialog. A trigger on the
vendor binary sensor `night_alarm` becomes the binary sensor `night`.

## Deliberate differences from the vendor integration and the app

These differences are intentional; the reasons are given where they matter.

- **Temperature unit.** The app can show the temperature in Kelvin. The cloud
  delivers degrees Celsius, so the sensors and the climate entity use °C as
  their native unit, and Home Assistant converts to the unit system you have
  chosen (for example °F) and to Kelvin where you pick it for a sensor.
- **Time slot modes per device type.** The app offers the same list of modes
  for every slot. Here, a slot accepts only the operating modes the device type
  supports (Gemini units have no Away, master/slave flow modes), and Turbo only
  where the unit reports it as available. A slot with another mode is refused
  with an explanation instead of being sent. See [SCHEDULES.md](SCHEDULES.md).
- **Names on the wire.** Operating mode, fan speed, humidity level and twilight
  level are sent as their names (for example `ManualHeatRecovery`), not as the
  numbers the app uses. The cloud accepts the names for all writable fields, and
  they stay independent of the numeric order of the values. The schedule on/off
  field is `isScheduleMode`.
- **Sign-in.** The app has a "remember me" checkbox (`rememberMeLogin`). Here the
  token is always kept, renewed automatically before it expires and, if
  renewal fails, replaced through a reauthentication request. Optionally the
  password is not stored at all (see above).
- **Dew-point source timeout.** One timeout (default 30 minutes) applies to
  every dew-point source. The vendor integration waits 30 minutes for a
  controller source but by default never for a signal (state or sensor) source.
  Set the timeout to the value you want under **Configure → NeuraCell-X dew-point control**.
- **Outdoor weather.** The app takes the weather from a weather service. Here
  you choose a Home Assistant weather or sensor entity as the input (option
  "Outdoor weather entity"), so any provider you already use works. There is no
  weather icon and no outdoor air quality. See
  [DERIVED_DATA.md](DERIVED_DATA.md).
- **Account and house management is not part of the integration.** Registering,
  password reset or change, changing the name or email address, deleting the
  account, creating or deleting houses and zones, assigning units and managing
  roles are done in the Ambientika app. They are administrative or destructive
  and not needed for automation. Renaming houses, zones and units is supported.
- **Night is not a writable fan speed.** Night is an operating mode. When a
  unit reports Night as its speed (for example in Auto or Smart), it is shown
  read-only here instead of being shown as Low.

### Deleting and setting up this integration again

If you delete the integration's entry and add it again, Home Assistant restores
each entity by its unique ID (`<serial>_<key>`): the entity ID, your custom name
and icon, the area, labels, hidden/disabled state and aliases come back, and
dashboards and automations keep working. This is Home Assistant's own behaviour
(the removed entity registry entries are kept for 30 days and are matched by
integration and unique ID, not by config entry), so the integration needs no
code for it. It does not apply after those 30 days or when another entity has
taken over the old entity ID in the meantime; then a new ID is generated. History
stays attached to the entity ID.
