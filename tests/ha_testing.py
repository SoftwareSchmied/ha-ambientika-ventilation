"""Home Assistant test helpers, from whichever test package is installed.

Home Assistant core now ships ``pytest-homeassistant``; the older community
package ``pytest-homeassistant-custom-component`` is no longer updated. Both
provide the same helpers, so the tests import them from here.
"""

from __future__ import annotations

from typing import Any

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
    )
except ImportError:  # the older community package
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
    )


def device_info_field(info: Any, key: str) -> Any:
    """Return one field of a device info, which is a dict before 2026.11."""
    return getattr(info, key) if hasattr(info, key) else info[key]


__all__ = [
    "MockConfigEntry",
    "async_capture_events",
    "async_fire_time_changed",
    "device_info_field",
]
