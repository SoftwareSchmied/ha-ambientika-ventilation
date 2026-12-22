"""Chaos runs over the whole integration with fixed seeds.

``AMB_FUZZ_ITERATIONS`` sets the steps per seed (default 24). Larger campaigns:
``AMB_FUZZ_ITERATIONS=400 AMB_MONKEY_SEEDS=1000 pytest <this file>``
runs seeds 0..999 (``AMB_MONKEY_SEED_START`` shifts the first seed).
"""

from __future__ import annotations

import os

import pytest

from .battery_monkey_helpers import MASTER, SECOND, Action, Monkey

STEPS = int(os.environ.get("AMB_FUZZ_ITERATIONS", "24"))
SEED_COUNT = int(os.environ.get("AMB_MONKEY_SEEDS", "6"))
FIRST = int(os.environ.get("AMB_MONKEY_SEED_START", "0"))
SEEDS = list(range(FIRST, FIRST + SEED_COUNT))


@pytest.mark.parametrize("seed", SEEDS)
async def test_random_run_keeps_every_invariant(
    hass, hass_storage, houses_payload, status_payload, freezer, seed: int
) -> None:
    """Mixed cloud faults, frames, actions, options, reloads and time jumps."""
    monkey = Monkey(hass, freezer, houses_payload, status_payload, seed=seed)
    try:
        await monkey.begin()
        await monkey.run(STEPS)
        await monkey.end()
    finally:
        monkey.restore()
    assert monkey.steps == STEPS
    assert not monkey.world.violations


async def test_replayed_actions_give_the_same_run(
    hass, hass_storage, houses_payload, status_payload, freezer
) -> None:
    """A recorded action list can be replayed (the basis of shrinking a failure)."""
    first = Monkey(hass, freezer, houses_payload, status_payload, seed=7)
    await first.begin()
    await first.run(8)
    actions = list(first.trace)
    await first.end()
    again = Monkey(
        hass, freezer, houses_payload, status_payload, seed=7, start=first.start
    )
    await again.begin()
    await again.run_actions(actions)
    await again.end()
    assert [a.name for a in again.trace] == [a.name for a in actions]


async def test_clock_change_midnight_and_restart_in_one_run(
    hass, hass_storage, houses_payload, status_payload, freezer
) -> None:
    """Spring clock change, local midnight, a restart and a vanishing unit."""
    monkey = Monkey(
        hass,
        freezer,
        houses_payload,
        status_payload,
        seed=0,
        start="2027-03-27 22:50:00+00:00",
    )
    try:
        await monkey.begin()
        await monkey.run_actions(
            [
                Action("udp", {"kind": "valid", "serial": MASTER, "n": 3, "seed": 1}),
                Action("advance", {"seconds": 3600}),
                Action("advance", {"seconds": 3600}),
                Action("advance", {"seconds": 3600}),
                Action("cloud_topology", {"what": "second", "n": 0}),
                Action("advance", {"seconds": 1800}),
                Action("restart", {"gap": 600}),
                Action("udp", {"kind": "flood", "serial": SECOND, "n": 300, "seed": 2}),
                Action("advance", {"seconds": 86400}),
                Action("unload_load", {"gap": 3600}),
                Action("advance", {"seconds": 900}),
            ]
        )
        await monkey.end()
    finally:
        monkey.restore()
