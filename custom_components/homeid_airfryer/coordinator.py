"""Connection management and polling for one HomeID airfryer."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
import logging
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ACTIVE_STATES,
    CONF_DEVICE,
    DEFAULT_SECONDS,
    DEFAULT_TEMPERATURE,
    DOMAIN,
    SCAN_INTERVAL_ACTIVE_CLOUD,
    SCAN_INTERVAL_ACTIVE_LOCAL,
    SCAN_INTERVAL_CLOUD,
    SCAN_INTERVAL_LOCAL,
    TRANSPORT_CLOUD,
)
from .homeid import Airfryer, CommandError, DeviceConfig, Status
from .homeid._vendor.cloud_auth import CloudAuthError, CloudConnectionError

_LOGGER = logging.getLogger(__name__)

type HomeIDConfigEntry = ConfigEntry[HomeIDCoordinator]

# A finish-time estimate that moves less than this is jitter from the
# observation timing, not a real change; keeping it stable avoids state churn.
FINISH_TIME_TOLERANCE = timedelta(seconds=5)
# The cloud session is renewed on its own timer: during a cook the appliance
# pushes every second, which keeps postponing the poll.
MAINTENANCE_INTERVAL = timedelta(seconds=60)
# A dropped cloud session usually reconnects within seconds; until then the
# last known state is kept instead of flagging the entities unavailable.
RECONNECT_GRACE = timedelta(seconds=90)


@dataclass
class PendingSettings:
    """Settings used by the Start button; edited through the number entities."""

    temperature: int = DEFAULT_TEMPERATURE
    seconds: int = DEFAULT_SECONDS


def device_config(entry: ConfigEntry) -> DeviceConfig:
    """Build a client configuration from stored entry data."""
    return DeviceConfig(**entry.data[CONF_DEVICE])


def _translated(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key,
                              translation_placeholders=placeholders or None)


class HomeIDCoordinator(DataUpdateCoordinator[Status]):
    """Owns the client connection; reconnects after failures.

    State reaches Home Assistant as soon as the appliance reports it: every
    observation the client receives is published immediately, and polling
    only fills the gaps (faster while a cook is running).
    """

    config_entry: HomeIDConfigEntry

    def __init__(self, hass: HomeAssistant, entry: HomeIDConfigEntry) -> None:
        self.config = device_config(entry)
        self._idle_interval = SCAN_INTERVAL_CLOUD if self.config.transport == TRANSPORT_CLOUD else SCAN_INTERVAL_LOCAL
        self._active_interval = (SCAN_INTERVAL_ACTIVE_CLOUD if self.config.transport == TRANSPORT_CLOUD
                                 else SCAN_INTERVAL_ACTIVE_LOCAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {self.config.device_id}",
            update_interval=self._idle_interval,
        )
        self.pending = PendingSettings()
        self.finish_time: datetime | None = None
        self._client: Airfryer | None = None
        self._connect_lock = asyncio.Lock()
        self._command_lock = asyncio.Lock()
        self._disconnected_since: datetime | None = None

    @property
    def is_cloud(self) -> bool:
        """Return True when the appliance is controlled through FUSION MQTT."""
        return self.config.transport == TRANSPORT_CLOUD

    @property
    def busy(self) -> bool:
        """Return True while a control command is running."""
        return self._command_lock.locked()

    @property
    def active(self) -> bool:
        """Return True while a cook is running or paused."""
        return self.data is not None and self.data.state in ACTIVE_STATES

    def _persist(self, updated: DeviceConfig) -> None:
        """Save rotated refresh tokens and exchanged AES keys to the entry."""
        stored = asdict(updated)
        if stored == self.config_entry.data.get(CONF_DEVICE):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, CONF_DEVICE: stored}
        )

    async def _ensure_client(self) -> Airfryer:
        async with self._connect_lock:
            if self._client is not None:
                return self._client
            client = Airfryer(self.config, self._persist)
            client.add_listener(self._on_observation)
            # __aenter__ connects (MQTT or AES key exchange) and reads status.
            await client.__aenter__()
            self._client = client
            return client

    async def _drop_client(self) -> None:
        async with self._connect_lock:
            client, self._client = self._client, None
        if client is not None:
            try:
                await client.close()
            except Exception:  # closing must never raise
                _LOGGER.debug("Error while closing HomeID client", exc_info=True)

    async def async_maintain(self, _now: datetime | None = None) -> None:
        """Renew the cloud session before it expires; runs every minute."""
        client = self._client
        if client is None:
            return
        try:
            await client.maintain()
        except Exception:
            _LOGGER.debug("Cloud session renewal failed", exc_info=True)

    @property
    def recent_messages(self) -> list[dict[str, Any]]:
        """Recent cloud traffic with the appliance, for diagnostics."""
        return self._client.recent_messages if self._client else []

    async def async_shutdown(self) -> None:
        """Close connections when the entry unloads."""
        await super().async_shutdown()
        await self._drop_client()

    # -- state -------------------------------------------------------------

    def _merge(self, status: Status) -> Status:
        """Keep the temperature unit while the controller sleeps; the shadow does not report it."""
        previous = self.data
        if status.source == "shadow" and previous is not None and previous.fahrenheit is not None:
            return replace(status, fahrenheit=previous.fahrenheit)
        return status

    def _update_finish_time(self, status: Status) -> None:
        if status.state != "cooking" or status.remaining_seconds is None:
            self.finish_time = None
            return
        estimate = dt_util.utc_from_timestamp(status.observed_at + status.remaining_seconds)
        if self.finish_time is None or abs(estimate - self.finish_time) >= FINISH_TIME_TOLERANCE:
            self.finish_time = estimate

    def _adapt_interval(self, status: Status) -> None:
        self.update_interval = self._active_interval if status.state in ACTIVE_STATES else self._idle_interval

    def _accept(self, status: Status) -> Status:
        status = self._merge(status)
        self._update_finish_time(status)
        self._adapt_interval(status)
        return status

    @callback
    def _on_observation(self, status: Status) -> None:
        """Publish an observation the moment the client receives it."""
        if self._client is None:  # still connecting; the first refresh publishes it
            return
        self.async_set_updated_data(self._accept(status))

    async def _async_update_data(self) -> Status:
        if self.busy and self.data is not None:
            # A running command reads the appliance itself and its observations
            # are published as they arrive; a poll now would only collide.
            return self.data
        try:
            client = await self._ensure_client()
            await client.maintain()
            # Polling must not wake a sleeping appliance; a sleeping one is
            # reported from the cloud shadow.
            status = self._accept(await client.status(wake=False))
            self._disconnected_since = None
            return status
        except CloudConnectionError as err:
            await self._drop_client()
            raise UpdateFailed(f"HomeID cloud unreachable: {err}") from err
        except CloudAuthError as err:
            await self._drop_client()
            raise ConfigEntryAuthFailed(str(err)) from err
        except (CommandError, aiohttp.ClientError, OSError, TimeoutError) as err:
            if self._reconnecting(err):
                _LOGGER.debug("Cloud session is reconnecting; keeping the last state: %s", err)
                return self.data
            # A missed reply on a live MQTT session is not a broken connection;
            # reconnecting would only add another busy port discovery.
            if not isinstance(err, CommandError) or not self._client or not self._client.connected:
                await self._drop_client()
            message = "network request failed" if isinstance(err, aiohttp.ClientError) else str(err)
            raise UpdateFailed(f"Airfryer unavailable: {message}") from err

    def _reconnecting(self, err: Exception) -> bool:
        """Whether a failure is a cloud session that is still within its reconnect grace."""
        client = self._client
        if (not isinstance(err, CommandError) or client is None or client.connected
                or self.data is None or not self.is_cloud):
            self._disconnected_since = None
            return False
        now = dt_util.utcnow()
        if self._disconnected_since is None:
            self._disconnected_since = now
        if now - self._disconnected_since < RECONNECT_GRACE:
            return True
        self._disconnected_since = None
        return False

    # -- commands ------------------------------------------------------------

    async def async_command(self, action: Callable[[Airfryer], Awaitable[Status]]) -> Status:
        """Run one control command and publish the confirmed resulting state.

        Commands never queue up behind each other: a second press while the
        first is still running is refused instead of being executed later.
        """
        if self.busy:
            raise _translated("busy")
        failed = False
        try:
            async with self._command_lock:
                try:
                    client = await self._ensure_client()
                    status = await action(client)
                except ValueError as err:
                    raise HomeAssistantError(str(err)) from err
                except CloudAuthError as err:
                    await self._drop_client()
                    if not isinstance(err, CloudConnectionError):
                        self.config_entry.async_start_reauth(self.hass)
                    raise _translated("cloud_error", error=str(err)) from err
                except (CommandError, aiohttp.ClientError, OSError, TimeoutError) as err:
                    failed = True
                    message = "network request failed" if isinstance(err, aiohttp.ClientError) else str(err)
                    raise _translated("command_failed", error=message) from err
        finally:
            if failed:
                # The command may have reached the appliance; show the truth.
                await self.async_request_refresh()
        self.async_set_updated_data(self._accept(status))
        return status

    async def async_device_info(self) -> dict[str, Any]:
        """Return appliance metadata for diagnostics."""
        client = await self._ensure_client()
        return await client.device_info()
