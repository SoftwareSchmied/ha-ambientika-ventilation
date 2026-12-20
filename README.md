<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/ambientika_ventilation/brand/dark_icon@2x.png">
    <img src="custom_components/ambientika_ventilation/brand/icon@2x.png" alt="Ambientika Integration" width="128">
  </picture>
</p>

<h1 align="center">Ambientika Integration for Home Assistant</h1>

<p align="center">
  A modern Home Assistant integration for cloud-connected<br>
  Südwind Ambientika ventilation systems.
</p>

<p align="center">
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/releases"><img src="https://img.shields.io/github/v/release/SoftwareSchmied/ha-ambientika-ventilation" alt="Latest release"></a>
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/ci.yml"><img src="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/codeql.yml"><img src="https://github.com/SoftwareSchmied/ha-ambientika-ventilation/actions/workflows/codeql.yml/badge.svg" alt="CodeQL"></a>
  <a href="https://github.com/hacs/default/pull/10223"><img src="https://img.shields.io/badge/HACS-default-41BDF5" alt="Available in the default HACS catalog"></a>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=SoftwareSchmied&repository=ha-ambientika-ventilation&category=integration"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open this repository in HACS"></a>
</p>

Ambientika Integration discovers the supported devices on an Ambientika
account and provides monitoring and safe controls without YAML.

> [!IMPORTANT]
> Version 1.0.0-beta.2 is a prerelease. It adds local data from the UDP
> broadcasts of the units, about 100 derived values, schedules as a calendar,
> and a robustness and efficiency overhaul of the cloud connection. Existing
> entity IDs, history and automations are kept. It was tested on Home
> Assistant 2026.11.1 with two Ghost masters. The current stable release is
> 0.9.3. For local data, Home Assistant should be in the same network (VLAN) as
> the units, see [Local data](#local-data). Feedback is welcome.

## Quick installation

### HACS

Ambientika Integration (named Ambientika Ventilation up to 1.0.0-beta.1) is included in the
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
  discoveries never remove anything.

## Key features

- Home Assistant Config Flow with token refresh and reauthentication
- Dynamic discovery across houses, rooms, zones, and Gemini devices
- Fan power and speed control, including Turbo when reported by the device
- Dedicated Night operating preset that preserves the reported fan speed
- Device-specific operating modes, including both Ghost/Icon airflow directions
- Mode-aware operating mode, humidity target, and light sensitivity controls
- Schedule status/control and read-only weekly time-slot details when available
- Temperature, humidity, air quality, filter state, alarms, and schedule state
- Optional diagnostic entities for topology, firmware, role, and installation data
- Optional local data: the UDP broadcasts of the units add the physical
  direction, fan stage and coupling within seconds, with the cloud as fallback
- Effective values that prefer fresh local data, with optional raw cloud and
  local variants for comparison
- About 100 derived values: runtimes, airflow and air volume, estimated power
  and energy, heat recovery, dew point, filter forecast, zone and house totals
- Weekly schedules as an editable calendar, plus the `set_state` action for
  atomic changes
- Partial-failure handling, rate-limit backoff, and last-good-value retention
- Privacy-preserving diagnostics and translations in 25 languages

## Languages

The integration ships 25 languages: English (en), German (de), Italian (it),
French (fr), Spanish (es), Catalan (ca), Portuguese (pt), Romanian (ro), Dutch
(nl), Swedish (sv), Danish (da), Norwegian Bokmal (nb), Finnish (fi), Estonian
(et), Polish (pl), Czech (cs), Slovak (sk), Slovenian (sl), Croatian (hr),
Ukrainian (uk), Hungarian (hu), Lithuanian (lt), Latvian (lv), Greek (el) and
Bulgarian (bg). English and German are maintained by the project. The other
translations have not yet been reviewed by native speakers; corrections are
welcome through issues or pull requests.

## Requirements

- Home Assistant 2026.9.0 or newer (tested with 2026.9.4, 2026.10.4 and
  2026.11.1)
- An Ambientika cloud account with at least one configured ventilation unit
- Internet access from Home Assistant to `app.ambientika.eu` on TCP port 4521
- For local data (optional, recommended): Home Assistant in the same network
  or VLAN as the units, see [Local data](#local-data)

This integration uses the same email address and password as the Ambientika
mobile app. The vendor API currently exposes password authentication and JWT
refresh, not OAuth or PKCE. Credentials and tokens are kept in the Home
Assistant config entry and are never written to logs or diagnostics.

## Supported devices

| Device family | Discovery | Monitoring | Control | Validation status |
| --- | --- | --- | --- | --- |
| Ambientika Ghost | Yes | Yes | Yes | Validated on two installations |
| Ambientika Diamond | Yes | Yes | Yes | API/app contract; field reports welcome |
| Ambientika Icon | Yes | Yes | Yes | API/app contract; field reports welcome |
| Ambientika Gemini | Yes | Yes | Yes | API/app contract; field reports welcome |

Non-Gemini installations are controlled through the master of each ventilation
zone. Configured slave devices also expose their own sensor values when the
cloud provides them. Slaves remain read-only apart from the optional filter
reset (see "Filter reset of slaves"); use their readings in dashboards
or as automation triggers for the zone master.

## Entities

Each controllable zone master or Gemini unit receives the controls below.
Configured slave units receive sensor and binary-sensor entities once their
first usable status arrives, in addition to static diagnostics. They receive
no fan, select, or schedule switch controls; their only control is the optional
filter reset button (see "Filter reset of slaves"). Available readings
depend on the device and firmware; missing fields remain unknown. Devices
marked as not configured during discovery retain only their static diagnostics.

| Platform | Entity | Default |
| --- | --- | --- |
| Fan | Ventilation power and speed | Enabled |
| Fan preset | Night operation | Enabled |
| Climate | One card per unit: off / fan only, operating modes, fan speed, humidity target | Enabled |
| Select | Operating mode | Enabled |
| Select | Humidity target | Enabled |
| Select | Light sensor sensitivity | Enabled when supported |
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
| Switch | Schedule control | Enabled when supported |
| Button | Reset filter status | Available when the filter status is Medium or Bad |
| Calendar | Weekly schedule (editable when supported) | Enabled when a schedule exists |
| Sensor | Signal strength, raw and in dBm | Disabled |
| Sensors | Numeric twins of operating mode, fan speed, humidity target and filter status (long-term statistics) | Disabled |
| Sensor | Last operating mode | Disabled |
| Sensors | Reported operating mode, humidity target and light sensor sensitivity (exactly as the cloud reports them) | Disabled |
| Sensor | Weekly schedule entries and details | Disabled when available |
| Sensors | Device role, type, subtype, and cloud IDs | Disabled |
| Sensors | Installation and firmware versions | Disabled |
| Sensors | House, zone, and room assignment | Disabled when available |

Unknown API values become unavailable for the affected entity instead of
stopping the integration. New devices and newly reported light/Turbo
capabilities are adopted without restarting Home Assistant.

Manual writes follow the same safety rules as app version 1.5.1. Fan speed,
humidity target, and light sensitivity are accepted only in operating modes
where the app enables them. Manual controls are locked while a weekly schedule
is active and while the filter status is `Bad`; schedule deactivation and filter
reset remain available. The two airflow-direction modes are offered only for
non-Gemini units, while Gemini units also omit Away mode.

### Filter reset

**Reset filter status** is offered when the filter status is **Medium** (the
app says "dirty") and when it is **Bad** (the app says "needs cleaning"). The
official app offers the reset only at Bad. Offering it at Medium as well is a
deliberate superset: the unit reports Medium for a while before the controls
lock at Bad, and people who clean the filter early would otherwise have to wait
until their unit blocks its controls. The reset sends the same command as the
app and is verified by reading the status back. Nothing changes for Bad: the
controls stay locked until the filter status is reset.

### Filter reset of slaves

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

## Schedules

Units that report a weekly schedule get a calendar entity named "Schedule".
Every time slot of the schedule appears as a weekly recurring event in the
house time zone, with the operating mode, fan speed and humidity target in the
title. Units whose schedule state is `NotAvailable` (the common case when no
schedule was ever created in the Ambientika app) get no calendar.

**Editing.** The calendar is editable when the account has the weekly scheduler
feature and the unit reports a schedule. Otherwise it is read-only and the
actions below fail with a clear message. A time slot always lies within one day,
starts before it ends, has zero seconds and must not overlap another slot of
the same day. Fan speed `Night` is never written; Turbo only when the unit
allows it.

*Through the calendar.* Create, edit or delete events in the calendar card. Only
events that repeat weekly on their own weekday, without end date, count or
interval, can be stored; anything else, all-day events and changes to a single
occurrence are rejected with an explanation. Write the operating mode as the
title (for example `Night`), and optionally the other fields in the description:

```text
operating_mode: heat_recovery
fan_speed: medium
humidity_level: normal
light_sensor_level: off
```

*Through actions* (target the calendar entity or the device):

| Action | Purpose |
| --- | --- |
| `ambientika_ventilation.set_time_slot` | Create a slot (`day`, `start`, `end`, `operating_mode` required) or change one (`slot_id`). Unspecified values default to low speed, normal humidity, light sensor off on creation and stay unchanged on update. |
| `ambientika_ventilation.delete_time_slot` | Delete one slot by `slot_id`. |
| `ambientika_ventilation.clear_schedule` | Delete every slot; needs `confirm: true`. |
| `ambientika_ventilation.copy_schedule_day` | Replace the slots of the `target_days` with copies of the slots of `source_day`; needs `confirm: true`. From the official app (its "Copy day"); validate on your installation. |
| `ambientika_ventilation.get_schedule` | Response-only: returns the slots with their `slot_id`. |

```yaml
action: ambientika_ventilation.set_time_slot
target:
  entity_id: calendar.living_room_schedule
data:
  day: monday
  start: "22:00:00"
  end: "23:30:00"
  operating_mode: night
```

The write endpoints come from the official app and are not yet verified against
a unit with an active schedule. Please report unexpected rejections with the
diagnostics download.

**Copying a day.** `copy_schedule_day` is safer than the app's "Copy day": it
first checks everything locally (days, values, and overlaps inside each target
day after the copy), then deletes the slots of the target days and creates the
copies one after the other. If a request fails, the target days are restored
from a snapshot taken before (the restored slots get new ids), and the
schedule is read again at the end. It needs `confirm: true`.

```yaml
action: ambientika_ventilation.copy_schedule_day
target:
  entity_id: calendar.living_room_schedule
data:
  source_day: monday
  target_days: [tuesday, wednesday, thursday, friday]
  confirm: true
```

## Renaming devices, zones and houses

The actions `ambientika_ventilation.rename_device`, `rename_zone` and
`rename_house` rename the object in the Ambientika cloud, exactly like the
official app does. They are **from the official app; validate on your
installation.** Target any entity, device or area of a unit; the zone and house are
the ones that unit belongs to. An area works when it leads to exactly one device,
zone or house (several units of one zone are fine for `rename_zone`, but an area
with two units cannot rename a device). One call renames one device, zone or house, and
you give `name`. The name is trimmed, must not be empty and has at most 50
characters. After a successful rename the name of the Home Assistant device
follows (for devices and houses), unless you gave it your own name; your own
name is never touched. The integration also runs an early discovery so the
sensors that show house and zone names update soon.

```yaml
action: ambientika_ventilation.rename_zone
target:
  entity_id: sensor.living_room_temperature
data:
  name: Ground floor
```
## Local data

The master of every zone broadcasts its physical state (zone coupling,
airflow direction, fan stage) on the local network every 27 seconds and
immediately on every change. The integration listens passively to these UDP
frames (UDP port 45000 plus the zone index, one per zone; nothing is sent) and combines them
with the cloud values.

> [!TIP]
> **Put Home Assistant in the same network as the units.** Broadcasts only
> reach devices in the same network segment; routers never forward them, and
> firewall rules between VLANs do not change that. If the units are in an IoT
> VLAN, give Home Assistant an additional interface in that VLAN (one command
> on Home Assistant OS, see the network requirements below). Without local
> frames the integration works with the cloud alone.

What the local data adds:

- For power, running and last seen, every unit has an **effective** entity,
  which prefers the local value while it is fresh and falls back to the cloud.
  Disabled variants `... (Cloud)` and `... (local)` show the raw sources.
- New entities: physical direction, physical fan stage, zone coupling,
  running, last seen (local), and a diagnostic data source (`local_udp`,
  `cloud`, `degraded`, `offline`). The heartbeat age is available, disabled.
- The fan, its presets and the selects always follow the setting reported by
  the cloud and your last command, never the broadcast. An idle unit in Away
  mode therefore stays "on".
- A physical change seen locally asks the cloud for confirmation at most once
  every 30 seconds. If the cloud is unreachable, the local values keep the
  state of the unit current (data source `degraded`).
- Cloud health (reachable, consecutive failures, success rate, latency) is
  shown on an extra "Ambientika cloud" device.

Options (**Settings → Devices & services → Ambientika → Configure**):

| Option | Values | Effect |
| --- | --- | --- |
| Local UDP reception | Automatic (default), On, Off | Automatic listens for up to 60 seconds after each start and only keeps listening if broadcasts of your own units arrive (the result is remembered, an unsuccessful probe is repeated at the next restart). On always listens and creates a repair issue if a port cannot be opened or nothing arrives for five minutes; the issue disappears when frames arrive. Off never listens. |
| Create raw source variants | Off (default) | Enables the `... (Cloud)` and `... (local)` entities. |

With reception **Off** the local-only entities (direction, fan stage, coupling,
heartbeat age) and the `... (local)` variants are not created.

Network requirements: the broadcasts must reach Home Assistant. Home Assistant
OS and Supervised work without changes. A Docker container needs
`network_mode: host`. Routers never forward broadcasts, so a firewall rule
between VLANs does not help. If the units sit in their own VLAN (for example an
IoT network), give Home Assistant an interface in that VLAN. On Home Assistant
OS this is one command, for example with a free address and without a gateway
so that the default route stays unchanged:

```shell
ha network vlan <interface> <vlan id> --ipv4-method static \
  --ipv4-address <free address>/24 --ipv6-method disabled --mdns off --llmnr off
```

The switch port of the Home Assistant host (or its hypervisor bridge) must
carry that VLAN tagged. Alternatively add a second virtual network card with
the VLAN tag in the hypervisor. The integration works with the cloud alone if
no broadcast arrives; the diagnostics show the result of the last automatic
probe (bound ports, frames heard, rejected frames). Diagnostics
list counters only, without house ids or addresses. See
[docs/ENTITIES.md](docs/ENTITIES.md) for all entities.

## Derived data

Besides the values of the cloud and the broadcast the integration derives
about 100 more values: runtimes per mode, fan stage and direction, estimated
airflow, air volume, power and energy, dew point and absolute humidity, a
humidity comfort class, filter remaining hours and the date of the next filter
alarm, the visible automatic actions (humidity exhaust, night reduction, timed
extraction, Smart behaviour, free cooling, damper), alarm durations, command
latency statistics, and totals per zone and per house. **Values marked
"(estimate)" are model results, not measurements:** the units have no power
meter, flow sensor or heat meter; the figures come from the manual and the
TUeV SUeD/DIBt test report. The formulas are in
[docs/DERIVED_DATA.md](docs/DERIVED_DATA.md), all entities in
[docs/ENTITIES.md](docs/ENTITIES.md). Most are disabled by default; about 22
enabled values per unit, 5 per zone and 5 per house remain.

The counters (runtimes, energy, filter hours, command statistics) are kept in
Home Assistant's `.storage` every five minutes and when the integration
unloads, and continue after a restart. Time while Home Assistant was down is
never credited.

Options in the same dialog as above (**Configure**):

| Option | Values | Effect |
| --- | --- | --- |
| Outdoor weather entity | Any `weather` entity | Outdoor temperature and humidity. Enables recovered heat, ventilation heat loss, drying potential, the "outdoor air would humidify" warning and the outdoor dew point and absolute humidity. Units °C, °F and K are converted; an unavailable entity leaves the values unknown. |
| Outdoor temperature sensor, outdoor humidity sensor | Any temperature or humidity sensor | Optional. Replace the temperature or the humidity of the weather entity, or work without one. |
| Filter hours count | Operating hours (default), Powered-on time | Whether the filter hours count only while the fan moves air or whenever the unit is on. |
| Record the filter maintenance of slaves | Off (default), on | Shows the filter reset button on slaves; its press records the maintenance instead of expecting the unit's own counter to clear. The zone master is never reset implicitly. Untested on hardware. See "Filter reset of slaves". |
| Validity of the maintenance record | 1 to 3650 days (default 90) | How long a recorded maintenance counts. It also ends when the unit's own filter status changes. |
| Failed polls before unavailable | 1 to 10 (default 3) | Failed cloud polls in a row after which the entities become unavailable; until then they keep their last values. A unit that reports itself offline is unavailable at once. |
| Command merge window | 0 to 10000 ms (default 400) | Commands for one unit within this window are sent as one request; 0 sends each command alone. |
| Create raw source variants | On, off | Enables the additional cloud and local variants. Switching it off disables again the variants the integration enabled; your own choices stay. |
| Averaging per unit (own menu entry) | Window 1 to 240 min, humidity hysteresis 0 to 10 %, temperature hysteresis 0 to 5 K, one page per unit | Overrides the global averaging values for that unit. An empty field uses the global value. |
| Room volumes (second step) | m³ per unit, listed by unit name | Enables the air change rate of that unit. Leave a unit empty to skip it. |

Values that need a missing precondition are not created: outdoor values need
an outdoor source, the air change rate a room volume, and the direction-based
values (cycle counters, Smart behaviour, free cooling, night reduction) need
the local reception to be on. Changing an option reloads the integration.
The vendor's embedded weather key is never used; weather data comes only from
the entities you choose.

Address, coordinates, time zone and house time of the installation are
available as five separate diagnostic sensors on the "house" device, disabled by
default. They are never attributes of other entities and never part of the
diagnostics download.

## NeuraCell-X

NeuraCell-X is an optional protection layer: **radon protection** and
**dew-point ventilation control**. It is off by default and creates no entity
until you choose a source. **It is untested on real hardware** (the author has
neither a radon meter nor a dew-point controller). Use it as a convenience and
never as your only radon or moisture safeguard.

**Configure** now opens a menu with three pages: **General** (the options
described elsewhere in this document), **NeuraCell-X radon protection** and
**NeuraCell-X dew-point control**. Each page saves on its own and keeps the
options of the others.

### Radon protection

Sources (use either or both): one or more sensors in Bq/m³ (the highest value
counts; pCi/L is converted) and/or a binary entity that is on while a radon
alarm is active. Protection starts at the threshold (default 300 Bq/m³, 50 to
1000) and ends when the value is below threshold minus hysteresis (default 50).
Either source keeps the protection on. While it is active every controllable
unit (masters and Gemini units; slaves follow their master) runs **Intake** at
the chosen fan speed (low, medium or high). Afterwards each unit gets back the
mode, fan speed and humidity level it had before (its baseline).

A radon meter that comes back from unavailable and reports 0 within three
minutes is ignored, because such meters report 0 until they have measured. A
meter counts as disconnected after the meter timeout (default 30 minutes; 0 =
as soon as it is unavailable). A lost meter never ends an alarm by itself.

### Dew-point control

Choose exactly one source:

- a **block entity** (on = do not ventilate),
- a **dew-point controller entity** (on while it ventilates, so off = do not
  ventilate), or
- **four sensors** (indoor and outdoor temperature and humidity): ventilation
  is blocked when the outdoor dew point is at or above the indoor dew point
  minus the margin (default 1.0 °C) and released when it is at or below that
  value minus the hysteresis (default 0.5 °C).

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

### Behaviour that matters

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
  new state. The protection inputs themselves are not stored.
- **Not supported:** reading a radon meter or dew-point controller as a device
  from the Ambientika cloud. The integration only knows ventilation units, so
  such devices cannot be selected; use the Home Assistant entities of the meter.
- **Entities** appear on a device "NeuraCell-X" and only for the configured
  sources; see [docs/ENTITIES.md](docs/ENTITIES.md).

## Reliability and cloud usage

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
Affected entities are marked unavailable until their next successful update. An
empty discovery answer for an account that had devices is treated as a cloud
error and the known devices are kept. The integration uses its own connection
pool that keeps connections open for two minutes, which avoids a new TLS
handshake with every poll, and it renews the login token 30 days before it
expires.

For each configured slave missing from the house batch, polling adds one
individual status request per cycle. A unit whose status request is rejected
with HTTP 403 or 404 is asked again after 1, 2, 5, and 15 minutes and is only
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
humidity target, and light sensor sensitivity of one or more units in a single
command; only the given values change and the usual mode rules apply.

## Migrating from the former integration

This project deliberately uses the new `ambientika_ventilation` domain so it
does not inherit unstable config entries or name-based unique IDs from the
former `ambientika` integration. Remove the former integration, restart Home
Assistant, install this project, and configure the account again.

The climate entity of the former integration has a counterpart here
(`climate.<unit>`, unique ID `<serial>_climate`), but with honest semantics:
there is no `hvac_action` and no target temperature, the humidity target shows
the real levels 40, 60 and 75 % instead of 1..3, and turning on restores the
last operating mode instead of always starting Auto. The fan entity and the
explicit selects remain available next to it. Automations that targeted the
old climate entity must be pointed at the new entity once.

Back up the Home Assistant configuration before replacing an installed custom
integration. Existing automations must be updated to reference the new entities.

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

## Diagnostics and privacy

Download diagnostics from **Settings → Devices & services → Ambientika
Ventilation → ⋮ → Download diagnostics**. Diagnostics include integration and
entry versions, detected capabilities, request/status counters, update
duration and its recent history, failure causes, token expiry date, request
metrics including the structure (keys and types, never values) of the last
response per endpoint, a firmware history, and active conditions; per-device
diagnostics are available too. Passwords, JWTs, email addresses, room/house
names, full serial numbers, exact API payloads, and callback URLs are excluded.

## Troubleshooting

- **Invalid credentials:** Sign in to the mobile app with the same credentials,
  then use **Reconfigure** in Home Assistant.
- **No devices found:** Confirm the account already contains a fully configured
  Ambientika device.
- **Values update slowly:** The unit first reports to the vendor cloud; Home
  Assistant then polls that status. A short delay is expected.
- **Rate limiting:** Leave the default interval unchanged. Diagnostics count
  rate-limit events without exposing request content.
- **A single device is unavailable:** Confirm it is online in the Ambientika
  app. Other devices continue updating during an isolated failure.
- **Controls are unavailable:** Disable the weekly schedule first. If the
  filter status is `Bad`, replace the filter and use **Reset filter status**.

For a support request, attach downloaded diagnostics. Keep raw cloud responses,
tokens, packet captures, and account details private.

## Supported and unsupported functionality

Supported API resources and data contracts are listed in
[`docs/API_REFERENCE.md`](docs/API_REFERENCE.md). Device factory reset, account
management, house/zone reconfiguration, and firmware operations are
deliberately not exposed. Local TCP control is a separate architecture and is
not part of this cloud integration.

## Typical automations

- Increase ventilation when measured humidity rises in a bathroom.
- Switch to Night mode as part of a bedtime scene.
- Notify when the filter requires attention.
- Disable a weekly schedule before applying a temporary manual mode.

Use Home Assistant's entity picker when creating automations so that stable
entity registry IDs are used. Write actions can fail safely when a device is
offline, scheduled, blocked by its filter state, or does not support the chosen
mode.

## Development

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). The complete entity catalog is
in [`docs/ENTITIES.md`](docs/ENTITIES.md), and the assessed path to a Home
Assistant Core submission is documented in
[`docs/CORE_READINESS.md`](docs/CORE_READINESS.md).

The project is licensed under the MIT License and is not affiliated with or
endorsed by Südwind s.r.l. Ambientika and Südwind are trademarks of their
respective owner.
