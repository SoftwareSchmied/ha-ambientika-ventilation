"""Helpers for tests of the options flow menu."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType


async def open_page(hass: HomeAssistant, entry_id: str, page: str) -> dict[str, Any]:
    """Start the options flow and open one page of its menu."""
    result = await hass.config_entries.options.async_init(entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": page}
    )


async def open_general(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Open the General page (the former single options form)."""
    return await open_page(hass, entry_id, "general")
