# Schedules and renaming

Weekly schedules as an editable calendar, the schedule actions, and the rename actions. Back to the [README](../README.md).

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
official app does. They come from the official app and were tested on hardware
(renaming a device, a zone and a house, each followed by renaming it back). Target any entity, device or area of a unit; the zone and house are
the ones that unit belongs to. An area works when it leads to exactly one device,
zone or house (several units of one zone are fine for `rename_zone`, but an area
with two units cannot rename a device). One call renames one device, zone or house, and
you give `name`. The name is trimmed, must not be empty and has at most 50
characters. After a successful rename the name of the Home Assistant device
follows (for devices and houses), unless you gave it your own name; your own
name is never touched. The integration also runs an early discovery. The name the cloud accepted is
shown at once (also by the sensors that show device, zone and house names) and
is kept until the cloud reports it, at most ten minutes.

```yaml
action: ambientika_ventilation.rename_zone
target:
  entity_id: sensor.living_room_temperature
data:
  name: Ground floor
```
