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
[docs/ENTITIES.md](ENTITIES.md) for all entities.
