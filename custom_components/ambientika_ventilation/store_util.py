"""Safe reading of the persistent stores."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.helpers.storage import Store

LOGGER = logging.getLogger(__name__)


async def async_load_store(store: Store[Any]) -> Any:
    """Return the stored data, or ``None`` when it cannot be used.

    Everything kept in the stores can be rebuilt, so a store that is corrupt,
    was written by a newer version, has no migration or cannot be read must
    never stop the integration from starting. The next save replaces it.
    """
    try:
        return await store.async_load()
    except Exception as err:  # noqa: BLE001 - any storage fault is survivable
        LOGGER.warning(
            "Ignoring the stored data %s, it cannot be read (%s: %s)",
            store.key,
            type(err).__name__,
            err,
        )
        return None
