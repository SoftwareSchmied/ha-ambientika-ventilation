"""Battery: edge cases of the hub's local handling (conflicts, topology, replays)."""

from __future__ import annotations

import pytest
from custom_components.ambientika_ventilation.datapoints import Source
from custom_components.ambientika_ventilation.local.models import (
    Coupling,
    Direction,
    Freshness,
)

from .hub_helpers import MASTER, SLAVE, cloud, device, local, make_hub


@pytest.mark.xfail(
    strict=True,
    reason="BUG-LOCAL-02: the cloud-cycle counter of the power conflict is only "
    "reset when the local claim changes between non-None values; since local "
    "power is only ever True or None it is reset once per device lifetime",
)
def test_a_new_local_power_on_gets_the_two_cycle_grace_before_a_conflict_counts() -> (
    None
):
    """docs/ARCHITECTURE.md: a conflict counts when the cloud still disagrees more
    than 2 cloud cycles *after the local change*. A unit that is switched on again
    after hours of idling must not be counted as conflicting at the first frame."""
    hub, clock = make_hub()
    n = 1

    def frames(count: int, **kwargs) -> None:
        nonlocal n
        for _ in range(count):
            clock.advance(27)
            hub.update_local(local(clock, n=n, **kwargs))
            n += 1

    hub.update_cloud(cloud(device(mode="ManualHeatRecovery")))
    frames(2)
    for _ in range(5):  # a long time on, cloud agrees
        clock.advance(30)
        hub.update_cloud(cloud(device(mode="ManualHeatRecovery")))
        frames(1)
    # switched off: idle frames make no claim, the cloud says off
    for _ in range(6):
        frames(1, coupling=Coupling.IDLE, direction=Direction.STOPPED)
        clock.advance(3)
        hub.update_cloud(cloud(device(mode="Off")))
    assert hub.liveness(MASTER).conflicts == 0  # type: ignore[union-attr]
    # switched on again: the unit moves air at once, the cloud still says off
    frames(1)
    clock.advance(1)
    hub.update_cloud(cloud(device(mode="Off")))  # first cloud cycle after the change
    liveness = hub.liveness(MASTER)
    assert liveness is not None
    assert (liveness.conflicts, liveness.in_conflict) == (0, False)


def test_conflict_with_a_failed_cloud_device_or_idle_local_is_never_counted() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(mode="Off")))
    for n in range(1, 12):
        clock.advance(30)
        hub.update_local(
            local(clock, n=n, coupling=Coupling.IDLE, direction=Direction.STOPPED)
        )
        hub.update_cloud(cloud(device(mode="Off")))
    assert hub.liveness(MASTER).conflicts == 0  # type: ignore[union-attr]


def test_a_zone_that_leaves_the_account_drops_its_local_state_and_streak() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(MASTER), device(SLAVE, role="SlaveOppositeMaster")))
    hub.update_local(local(clock, n=1))
    clock.advance(10)
    hub.update_local(local(clock, n=2))
    assert hub.liveness(MASTER).local_engaged  # type: ignore[union-attr]
    hub.update_cloud(cloud(device(MASTER, zone=5)))  # zone 1 is gone, master moved
    assert hub.local_state(4242, 1) is None
    assert hub.resolve(SLAVE, "direction").source is None
    # the master in its new zone starts from scratch: no leftover engagement
    assert not hub.liveness(MASTER).local_engaged  # type: ignore[union-attr]
    assert hub.liveness(MASTER).local_freshness is Freshness.NEVER  # type: ignore[union-attr]


def test_frames_for_a_zone_without_devices_apply_once_the_device_shows_up() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(MASTER, zone=2)))
    assert hub.update_local(local(clock, n=1)) == ()
    assert hub.unmapped_zones() == {(4242, 1)}
    hub.update_cloud(cloud(device(MASTER, zone=1)))
    assert hub.unmapped_zones() == frozenset()
    assert hub.resolve(MASTER, "direction").source is Source.LOCAL_UDP


def test_two_zones_never_leak_state_into_each_other() -> None:
    hub, clock = make_hub()
    other = "AA0000000009"
    hub.update_cloud(cloud(device(MASTER, zone=1), device(other, zone=2)))
    hub.update_local(local(clock, n=1, zone=1, direction=Direction.EXHAUST))
    hub.update_local(local(clock, n=1, zone=2, direction=Direction.INTAKE))
    assert hub.resolve(MASTER, "direction").value is Direction.EXHAUST
    assert hub.resolve(other, "direction").value is Direction.INTAKE
    clock.advance(100)
    hub.update_local(local(clock, n=2, zone=2, direction=Direction.INTAKE))
    assert hub.resolve(MASTER, "direction").source is None
    assert hub.resolve(other, "direction").source is Source.LOCAL_UDP


def test_same_state_object_replayed_does_not_engage_local() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(MASTER)))
    state = local(clock, n=1)
    for _ in range(10):
        hub.update_local(state)
    assert not hub.liveness(MASTER).local_engaged  # type: ignore[union-attr]


def test_not_configured_master_never_gets_local_values() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(MASTER, role="NotConfigured")))
    for n in range(1, 4):
        clock.advance(10)
        hub.update_local(local(clock, n=n))
    for key in ("direction", "coupling", "physical_stage"):
        assert hub.resolve(MASTER, key).source is None
    assert hub.resolve(MASTER, "local_link").value is False
