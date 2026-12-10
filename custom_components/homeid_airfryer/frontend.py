"""Serve the bundled dashboard card and load it in every browser session."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARD_FILE = Path(__file__).parent / "www" / "homeid-airfryer-card.js"
CARD_URL = f"/{DOMAIN}/homeid-airfryer-card.js"
DATA_CARD_REGISTERED = f"{DOMAIN}_card_registered"


def _version() -> str:
    manifest = json.loads((Path(__file__).parent / "manifest.json").read_text())
    return manifest["version"]


async def async_register_card(hass: HomeAssistant) -> None:
    """Register the card once; a no-op where the web frontend is not loaded."""
    if hass.data.get(DATA_CARD_REGISTERED) or hass.http is None or "frontend" not in hass.config.components:
        return
    from homeassistant.components.frontend import add_extra_js_url
    from homeassistant.components.http import StaticPathConfig

    version = await hass.async_add_executor_job(_version)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_FILE), cache_headers=False)])
    # The version query makes browsers fetch the new card after an update.
    add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    hass.data[DATA_CARD_REGISTERED] = True
    _LOGGER.debug("Registered dashboard card at %s", CARD_URL)
