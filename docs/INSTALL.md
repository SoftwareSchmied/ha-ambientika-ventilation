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
  discoveries never remove anything.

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
beta versions for the repository; the update then needs a restart.

One limitation applies to an update from beta.1: raw source variants (the
`_cloud` and `_local` entities) that you enabled under beta.1 are not disabled
automatically when you later switch "Create raw source variants" off. From
beta.2 on, the option disables only the variants the integration enabled
itself; disable the older ones by hand in the entity list.

### Downgrading

Going back to 0.9.3 (or to beta.1) works, but it is not a clean undo:

- The entry data and its version stay readable; the options and the extra
  entry data key of newer versions are ignored by older ones.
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
