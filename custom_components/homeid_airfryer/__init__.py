"""Philips HomeID Airfryer (SPECTRE HD9285/HD9280/HD9255) integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.const import ATTR_DEVICE_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .const import (
    ACTIVE_STATES,
    ATTR_DURATION,
    ATTR_FAHRENHEIT,
    ATTR_PRESET,
    ATTR_RECIPE_ID,
    ATTR_REMAINING,
    ATTR_TEMPERATURE,
    CONF_DEVICE,
    DOMAIN,
    MAX_SECONDS,
    MIN_SECONDS,
    SERVICE_ADD_TIME,
    SERVICE_PAUSE,
    SERVICE_RESUME,
    SERVICE_START_COOKING,
    SERVICE_STOP,
    SERVICE_UPDATE_SETTINGS,
)
from .coordinator import MAINTENANCE_INTERVAL, HomeIDConfigEntry, HomeIDCoordinator
from .frontend import async_register_card
from .homeid import Airfryer, Status
from .presets import async_setup_presets, presets

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.NUMBER, Platform.SENSOR]
# Entities of the removed built-in programs, deleted from the registry on setup.
REMOVED_ENTITIES = ((Platform.SELECT, "program_select"), (Platform.SENSOR, "program"))
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_DURATION = vol.All(cv.time_period, cv.positive_timedelta,
                    lambda value: int(value.total_seconds()), vol.Range(MIN_SECONDS, MAX_SECONDS))

START_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    # A saved preset supplies whichever of temperature and duration is not given.
    vol.Optional(ATTR_PRESET): cv.string,
    vol.Optional(ATTR_TEMPERATURE): vol.All(vol.Coerce(int), vol.Range(40, 400)),
    vol.Optional(ATTR_DURATION): _DURATION,
    vol.Optional(ATTR_FAHRENHEIT, default=False): cv.boolean,
    vol.Optional(ATTR_RECIPE_ID): cv.string,
})
UPDATE_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Optional(ATTR_TEMPERATURE): vol.All(vol.Coerce(int), vol.Range(40, 400)),
    vol.Exclusive(ATTR_DURATION, "time"): _DURATION,
    vol.Exclusive(ATTR_REMAINING, "time"): _DURATION,
})
DEVICE_SCHEMA = vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string})
ADD_TIME_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Optional(ATTR_DURATION, default={"minutes": 1}): vol.All(
        cv.time_period, lambda value: int(value.total_seconds()), vol.Range(-MAX_SECONDS, MAX_SECONDS)),
})


def start_parameters(hass: HomeAssistant, preset: str | None, temperature: int | None,
                     seconds: int | None, fahrenheit: bool = False) -> tuple[int, int]:
    """Fill in a saved preset's temperature and time where none was given."""
    if preset is not None:
        saved = presets(hass).get(preset)
        if saved is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="preset_not_found",
                                         translation_placeholders={"preset": preset})
        if temperature is None:
            temperature = round(saved["temperature"] * 9 / 5 + 32) if fahrenheit else saved["temperature"]
        if seconds is None:
            seconds = saved["minutes"] * 60
    if temperature is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="temperature_required")
    if seconds is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="duration_required")
    return temperature, seconds


def add_time_action(coordinator: HomeIDCoordinator, delta: int):
    """Extend (or shorten) the running cook by `delta` seconds."""

    async def action(fryer: Airfryer) -> Status:
        status = fryer.latest
        if status is None or status.state not in ACTIVE_STATES:
            status = await fryer.status()
        if status.state not in ACTIVE_STATES:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_cooking")
        if coordinator.is_cloud or status.remaining_seconds is None:
            # The cloud control port only takes the total cook time.
            total = (status.duration_seconds or 0) + delta
            remaining = (status.remaining_seconds or 0) + delta
            if remaining < MIN_SECONDS // 2 or total < MIN_SECONDS:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="time_out_of_range")
            return await fryer.update_settings(seconds=min(total, MAX_SECONDS))
        remaining = status.remaining_seconds + delta
        if remaining < MIN_SECONDS // 2:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="time_out_of_range")
        return await fryer.update_settings(remaining_seconds=max(MIN_SECONDS, min(remaining, MAX_SECONDS)))

    return action


def _status_response(status: Status) -> dict[str, Any]:
    return {
        "state": status.state,
        "temperature": status.temperature,
        "fahrenheit": status.fahrenheit,
        "duration": status.duration_seconds,
        "remaining": status.remaining_seconds,
        "drawer_open": status.drawer_open,
        "source": status.source,
        "error": status.error,
    }


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> HomeIDCoordinator:
    device = dr.async_get(hass).async_get(call.data[ATTR_DEVICE_ID])
    if device is not None:
        # Matched by identifier: DeviceEntry.config_entries is deprecated.
        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is not None and (DOMAIN, coordinator.config.device_id) in device.identifiers:
                return coordinator
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="device_not_found")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services that accept full cooking parameters."""

    async def start_cooking(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call)
        data = call.data
        fahrenheit = data[ATTR_FAHRENHEIT]
        temperature, seconds = start_parameters(
            hass, data.get(ATTR_PRESET), data.get(ATTR_TEMPERATURE), data.get(ATTR_DURATION), fahrenheit)
        status = await coordinator.async_command(lambda fryer: fryer.start_cooking(
            temperature, seconds, fahrenheit=fahrenheit, recipe_id=data.get(ATTR_RECIPE_ID)))
        return _status_response(status)

    async def update_settings(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call)
        data = call.data
        if not {ATTR_TEMPERATURE, ATTR_DURATION, ATTR_REMAINING} & data.keys():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="nothing_to_update")
        status = await coordinator.async_command(lambda fryer: fryer.update_settings(
            temperature=data.get(ATTR_TEMPERATURE), seconds=data.get(ATTR_DURATION),
            remaining_seconds=data.get(ATTR_REMAINING)))
        return _status_response(status)

    def simple(method: str):
        async def handler(call: ServiceCall) -> ServiceResponse:
            coordinator = _coordinator(hass, call)
            status = await coordinator.async_command(lambda fryer: getattr(fryer, method)())
            return _status_response(status)
        return handler

    async def add_time(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call)
        status = await coordinator.async_command(add_time_action(coordinator, call.data[ATTR_DURATION]))
        return _status_response(status)

    for name, handler, schema in (
        (SERVICE_START_COOKING, start_cooking, START_SCHEMA),
        (SERVICE_UPDATE_SETTINGS, update_settings, UPDATE_SCHEMA),
        (SERVICE_STOP, simple("stop"), DEVICE_SCHEMA),
        (SERVICE_PAUSE, simple("pause"), DEVICE_SCHEMA),
        (SERVICE_RESUME, simple("resume"), DEVICE_SCHEMA),
        (SERVICE_ADD_TIME, add_time, ADD_TIME_SCHEMA),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=schema,
                                     supports_response=SupportsResponse.OPTIONAL)
    await async_setup_presets(hass)
    await async_register_card(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HomeIDConfigEntry) -> bool:
    """Connect to the airfryer and set up its entities."""
    registry = er.async_get(hass)
    for platform, key in REMOVED_ENTITIES:
        unique_id = f"{entry.data[CONF_DEVICE]['device_id']}_{key}"
        if entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id):
            registry.async_remove(entity_id)
    coordinator = HomeIDCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    if coordinator.is_cloud:
        entry.async_on_unload(async_track_time_interval(
            hass, coordinator.async_maintain, MAINTENANCE_INTERVAL, name="homeid_airfryer session renewal"))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HomeIDConfigEntry) -> bool:
    """Unload entities and close the connection."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
