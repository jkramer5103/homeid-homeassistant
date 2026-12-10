"""User-defined presets: a named temperature and cook time.

Presets live in Home Assistant storage, so every dashboard and device shows
the same list. The card reads and edits them over the websocket API below;
automations start one with ``start_cooking`` and ``preset: <name>``.
"""

from __future__ import annotations

from typing import Any, TypedDict

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN, MAX_SECONDS, MAX_TEMP_C, MIN_SECONDS, MIN_TEMP_C

STORAGE_KEY = f"{DOMAIN}.presets"
STORAGE_VERSION = 1
MAX_NAME_LENGTH = 30
MAX_PRESETS = 24
DATA_PRESETS = f"{DOMAIN}_presets"


class Preset(TypedDict):
    """One saved preset; temperatures are in °C."""

    name: str
    temperature: int
    minutes: int


def _key(name: str) -> str:
    return name.strip().casefold()


class PresetStore:
    """Loads, edits and saves the preset list and notifies subscribers."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.presets: list[Preset] = []
        self._listeners: set[Any] = set()

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if data:
            self.presets = [Preset(name=p["name"], temperature=int(p["temperature"]), minutes=int(p["minutes"]))
                            for p in data.get("presets", [])]

    def get(self, name: str) -> Preset | None:
        return next((p for p in self.presets if _key(p["name"]) == _key(name)), None)

    def save(self, name: str, temperature: int, minutes: int, replace: str | None = None) -> None:
        """Add a preset, or update one (renaming it when `replace` names the old one)."""
        name = name.strip()
        old = self.get(replace if replace is not None else name)
        clash = self.get(name)
        if clash is not None and clash is not old:
            # Saving under an existing name overwrites that preset.
            self.presets.remove(clash)
        preset = Preset(name=name, temperature=temperature, minutes=minutes)
        if old is not None:
            self.presets[self.presets.index(old)] = preset
        else:
            if len(self.presets) >= MAX_PRESETS:
                raise ValueError(f"At most {MAX_PRESETS} presets can be saved")
            self.presets.append(preset)
        self._changed()

    def delete(self, name: str) -> None:
        if (preset := self.get(name)) is not None:
            self.presets.remove(preset)
            self._changed()

    def _changed(self) -> None:
        self._store.async_delay_save(lambda: {"presets": self.presets}, 0.5)
        for listener in list(self._listeners):
            listener(self.presets)

    @callback
    def subscribe(self, listener) -> Any:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)


def presets(hass: HomeAssistant) -> PresetStore:
    return hass.data[DATA_PRESETS]


async def async_setup_presets(hass: HomeAssistant) -> None:
    """Load stored presets and register the websocket commands."""
    store = PresetStore(hass)
    await store.async_load()
    hass.data[DATA_PRESETS] = store
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_save)
    websocket_api.async_register_command(hass, ws_delete)


_NAME = vol.All(str, vol.Strip, vol.Length(min=1, max=MAX_NAME_LENGTH))


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/presets/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Send the preset list now and again whenever it changes."""
    store = presets(hass)
    msg_id = msg["id"]

    @callback
    def forward(items: list[Preset]) -> None:
        connection.send_message(websocket_api.event_message(msg_id, {"presets": items}))

    connection.subscriptions[msg_id] = store.subscribe(forward)
    connection.send_result(msg_id)
    forward(store.presets)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/presets/save",
    vol.Required("name"): _NAME,
    vol.Required("temperature"): vol.All(vol.Coerce(int), vol.Range(MIN_TEMP_C, MAX_TEMP_C)),
    vol.Required("minutes"): vol.All(vol.Coerce(int), vol.Range(MIN_SECONDS // 60, MAX_SECONDS // 60)),
    vol.Optional("replace"): str,
})
@callback
def ws_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Add or update a preset."""
    try:
        presets(hass).save(msg["name"], msg["temperature"], msg["minutes"], msg.get("replace"))
    except ValueError as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/presets/delete",
    vol.Required("name"): str,
})
@callback
def ws_delete(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Remove a preset."""
    presets(hass).delete(msg["name"])
    connection.send_result(msg["id"])
