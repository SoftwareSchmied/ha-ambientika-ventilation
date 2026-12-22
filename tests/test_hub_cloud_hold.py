"""The hub keeps cloud values during a tolerated failure and notes cloud answers."""

from __future__ import annotations

from .hub_helpers import MASTER, cloud, device, make_hub


def test_hold_keeps_cloud_values_past_the_ttl_until_it_ends() -> None:
    hub, clock = make_hub(cloud_ttl_s=30)
    hub.update_cloud(cloud(device()))
    hub.hold_cloud(clock() + 200)
    clock.advance(100)
    assert hub.resolve(MASTER, "temperature").value == 21
    assert hub.cloud_reachable()
    clock.advance(101)
    assert hub.resolve(MASTER, "temperature").value is None
    assert not hub.cloud_reachable()


def test_releasing_the_hold_expires_old_values_at_once() -> None:
    hub, clock = make_hub(cloud_ttl_s=30)
    hub.update_cloud(cloud(device()))
    hub.hold_cloud(clock() + 1000)
    clock.advance(100)
    hub.hold_cloud(None)
    assert hub.resolve(MASTER, "temperature").value is None


def test_cloud_answered_keeps_the_cloud_reachable() -> None:
    hub, clock = make_hub(cloud_ttl_s=30)
    hub.update_cloud(cloud(device()))
    clock.advance(100)
    assert not hub.cloud_reachable()
    hub.cloud_answered()
    assert hub.cloud_reachable()
