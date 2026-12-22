# Local data

Local data from the UDP broadcasts of the units. Back to the [README](../README.md).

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

- For power and running, every unit has an **effective** entity,
  which prefers the local value while it is fresh and falls back to the cloud.
  Disabled variants `... (Cloud)` and `... (local)` show the raw sources.
- New entities: physical direction, physical fan stage, zone coupling,
  running, a diagnostic data source (`local_udp`, `cloud`, `degraded`,
  `offline`) and a diagnostic **local connection** sensor per unit. The local
  connection is on while frames are fresh and off after about 81 s without a
  frame; it is unavailable until the first frame. Every frame rewrites the
  unchanged state, so `last_reported` is the time of the last frame, and while
  it is off the attribute `last_contact` holds that time. This replaces the
  former "last seen" and "heartbeat age" sensors, which wrote a recorder row
  every minute.
- `power_local` never reports `off`. A frame with idle air and idle coupling
  says nothing about the setting (a unit in Away mode idles for long periods
  while it is on), so the value is then unknown and the effective power falls
  back to the pending command or the cloud. `power_local` claims only "on"
  (moving air or a coupled zone). `running_local`, in contrast, reports `off`
  on an idle frame, because it describes whether the fan moves air right now.
  This is by design.
- The fan, its presets and the selects always follow the setting reported by
  the cloud and your last command, never the broadcast. An idle unit in Away
  mode therefore stays "on".
- A changed setting seen locally (another coupling, for example after a mode
  change or switching off, or another fan stage) asks the cloud for
  confirmation at most once every 30 seconds. A reversal only flips the
  direction and is not a reason for an extra cloud read. If the cloud is unreachable, the local values keep the
  state of the unit current (data source `degraded`).
- Cloud health (reachable, consecutive failures, success rate, latency) is
  shown on an extra "Ambientika cloud" device.

Options (**Settings → Devices & services → Ambientika → Configure**):

| Option | Values | Effect |
| --- | --- | --- |
| Local UDP reception | Automatic (default), On, Off | Automatic listens for up to 60 seconds after each start and only keeps listening if broadcasts of your own units arrive (the result is remembered, an unsuccessful probe is repeated at the next restart). On always listens and creates a repair issue if a port cannot be opened or nothing arrives for five minutes; the issue disappears when frames arrive. A port that could not be opened is tried again when the zones of your units change or after a restart or reload, not periodically. Off never listens. |
| Create raw source variants | Off (default) | Enables the `... (Cloud)` and `... (local)` entities. |

With reception **Off** the local-only entities (direction, fan stage, coupling,
local connection) and the `... (local)` variants are not created.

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
[docs/ENTITIES.md](ENTITIES.md) for all entities.
