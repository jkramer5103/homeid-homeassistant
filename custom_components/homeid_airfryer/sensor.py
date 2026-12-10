"""Sensors reporting the airfryer's observed state."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import ACTIVE_STATES, STATES
from .coordinator import HomeIDConfigEntry, HomeIDCoordinator
from .entity import HomeIDEntity
from .homeid import Status


@dataclass(frozen=True, kw_only=True)
class HomeIDSensorDescription(SensorEntityDescription):
    """Describes a sensor derived from the latest observation."""

    value: Callable[[HomeIDCoordinator], Any]


def _state(coordinator: HomeIDCoordinator) -> str:
    state = coordinator.data.state
    return state if state in STATES else "unknown"


def _remaining(coordinator: HomeIDCoordinator) -> int | None:
    status = coordinator.data
    if status.state in ACTIVE_STATES:
        return status.remaining_seconds
    # Nothing is counting down; the port's leftover value is not a timer.
    return 0 if status.state in STATES else None


def _setting(read: Callable[[Status], Any]) -> Callable[[HomeIDCoordinator], Any]:
    """A cook setting; meaningless (and stale) while the appliance is off."""

    def value(coordinator: HomeIDCoordinator) -> Any:
        status = coordinator.data
        return None if status.state == "standby" else read(status)

    return value


SENSORS: tuple[HomeIDSensorDescription, ...] = (
    HomeIDSensorDescription(
        key="state",
        device_class=SensorDeviceClass.ENUM,
        options=STATES,
        value=_state,
    ),
    HomeIDSensorDescription(
        key="remaining_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value=_remaining,
    ),
    HomeIDSensorDescription(
        key="finish_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda coordinator: coordinator.finish_time,
    ),
    HomeIDSensorDescription(
        key="cook_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value=_setting(lambda status: status.duration_seconds),
    ),
    HomeIDSensorDescription(
        key="target_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        value=_setting(lambda status: status.temperature),
    ),
    HomeIDSensorDescription(
        key="error_code",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda coordinator: coordinator.data.error,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeIDConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    coordinator = entry.runtime_data
    async_add_entities(HomeIDSensor(coordinator, description) for description in SENSORS)


class HomeIDSensor(HomeIDEntity, SensorEntity):
    """A value read from the latest airfryer status."""

    entity_description: HomeIDSensorDescription

    def __init__(self, coordinator: HomeIDCoordinator, description: HomeIDSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Follow the unit the appliance reports for temperatures."""
        if self.entity_description.key == "target_temperature" and self.coordinator.data.fahrenheit:
            return UnitOfTemperature.FAHRENHEIT
        return self.entity_description.native_unit_of_measurement

    @property
    def native_value(self) -> Any:
        """Return the observed value."""
        return self.entity_description.value(self.coordinator)
