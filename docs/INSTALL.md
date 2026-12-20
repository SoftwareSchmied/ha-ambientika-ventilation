# Installation, migration and removal

Installation with HACS or by hand, sign-in options, discovery, stale devices, and how to migrate from the former integration. Back to the [README](../README.md).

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
