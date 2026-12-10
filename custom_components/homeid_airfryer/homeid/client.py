"""Public SPECTRE API. Settings and start are separate, acknowledged operations."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Self

from ._vendor.cloud_api import PhilipsCloudAPI
from ._vendor.local_api import PhilipsLocalAPI
from ._vendor.local_models import LocalDeviceInfo, LocalDeviceState
from ._vendor.mqtt_api import FusionDeviceInfo, PhilipsMQTTClient

_LOGGER = logging.getLogger(__name__)

# A status-port read normally answers within about a second. Polls allow for a
# busy reply (retried after 3 s) before falling back to the cloud shadow.
PORT_READ_TIMEOUT = 8.0
# Before a command: how long an unanswered read waits before waking the
# appliance. An awake appliance answers well within this.
COMMAND_READ_TIMEOUT = 5.0
# After a wake request the appliance rediscovers its ports before answering.
WAKE_TIMEOUT = 20.0
# How long a command waits for the appliance to report the expected state.
CONFIRM_TIMEOUT = 15.0
# While waiting for a state, re-read the status port this often unless the
# appliance pushed an observation by itself.
CONFIRM_READ_INTERVAL = 2.0
# How long to wait for the acknowledgement of a single write.
WRITE_ACK_TIMEOUT = 8.0
# After a write the appliance pushes its new state within about a second; a
# read sent in that window would only be answered busy.
PUSH_GRACE = 1.5
# During a cook the appliance pushes its status every second. An observation
# this recent is current, so a command uses it instead of reading again: the
# NCP refuses requests that collide with its own pushes, and every avoided
# read is a second saved.
FRESH_OBSERVATION = 2.5

ACTIVE_STATES = frozenset({"cooking", "pause"})


class CommandError(RuntimeError):
    """A read/write failed or its resulting state could not be confirmed."""


@dataclass
class DeviceConfig:
    """Credentials belong to the user's paired appliance, not an app API key."""

    host: str = ""
    model: str = "HD9285"
    device_id: str = ""
    appliance_id: str = ""
    transport: str = "local"
    use_https: bool = True
    client_id: str = field(default="", repr=False)
    client_secret: str = field(default="", repr=False)
    encryption_key: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    thing_name: str = ""
    mqtt_host: str = "ats.prod.eu-da.iot.versuni.com"
    platform_rest_url: str = "prod.eu-da.iot.versuni.com"
    tenant: str = "da"

    def validate(self) -> None:
        if self.model.upper().split("/")[0] not in {"HD9285", "HD9280", "HD9255", "SPECTRE"}:
            raise ValueError("This client supports SPECTRE (HD9285/HD9280/HD9255) only")
        if self.transport == "local":
            if not self.host or any(c in self.host for c in "/?#@"):
                raise ValueError("host must be an appliance IP address or hostname, optionally with port")
            for name in ("client_id", "client_secret"):
                try:
                    decoded = base64.b64decode(getattr(self, name), validate=True)
                except ValueError:
                    raise ValueError(f"{name} must be valid base64") from None
                if not decoded or (name == "client_id" and len(decoded) != 16):
                    raise ValueError(f"{name} has an invalid length")
        elif self.transport == "fusion":
            if not self.refresh_token or not self.thing_name:
                raise ValueError("FUSION requires refresh_token and thing_name")
        else:
            raise ValueError("transport must be local or fusion")


@dataclass(frozen=True)
class Status:
    """A device observation; remaining time is reported, never extrapolated."""

    state: str
    temperature: int | None
    fahrenheit: bool | None
    duration_seconds: int | None
    remaining_seconds: int | None
    drawer_open: bool | None
    preset: int | None
    error: int | None
    observed_at: float
    raw: dict[str, Any] = field(repr=False)
    # "appliance": read from the cooking status port. "shadow": the FUSION
    # cloud's device report, used when the appliance controller is asleep;
    # it carries only state and error.
    source: str = "appliance"

    @classmethod
    def from_properties(cls, properties: dict[str, Any], observed_at: float | None = None) -> Status:
        def integer(name: str) -> int | None:
            value = properties.get(name)
            return value if type(value) is int else None

        def boolean(name: str) -> bool | None:
            value = properties.get(name)
            return value if type(value) is bool else None

        return cls(
            state=properties.get("status", "unknown"), temperature=integer("temp"),
            fahrenheit=boolean("temp_unit"), duration_seconds=integer("time"),
            remaining_seconds=integer("cur_time"), drawer_open=boolean("drawer_open"),
            preset=integer("preset"), error=integer("error"),
            observed_at=time.time() if observed_at is None else observed_at,
            raw=dict(properties),
        )


def cooking_settings(temperature: int, seconds: int, fahrenheit: bool = False,
                     preset: int = 0) -> dict[str, Any]:
    """Use the HD9285 manual ranges, with time encoded in seconds."""
    if type(fahrenheit) is not bool:
        raise ValueError("fahrenheit must be boolean")
    lower, upper = (104, 400) if fahrenheit else (40, 200)
    if type(temperature) is not int or not lower <= temperature <= upper:
        raise ValueError(f"temperature must be an integer in {lower}..{upper}")
    if type(seconds) is not int or not 60 <= seconds <= 3600:
        raise ValueError("duration must be 60..3600 seconds")
    if type(preset) is not int or not 0 <= preset <= 8:
        raise ValueError("preset must be 0..8")
    if preset == 8 and (temperature != (175 if fahrenheit else 80) or seconds > 1800):
        raise ValueError("Keep warm uses fixed 80 C / 175 F for at most 1800 seconds")
    return {"temp": temperature, "time": seconds, "temp_unit": fahrenheit, "preset": preset}


class Airfryer:
    """Async context manager for local HTTPS/AES or FUSION MQTT control.

    Every airfryer status observation, whether it answers our own read, a read
    by another client on the shared cloud channel, or an unsolicited push, is
    delivered to the registered listeners as soon as it arrives.
    """

    def __init__(self, config: DeviceConfig,
                 save_config: Callable[[DeviceConfig], None] | None = None) -> None:
        config.validate()
        self.config = config
        self._save_config = save_config
        self._api = PhilipsLocalAPI()
        self._cloud = PhilipsCloudAPI()
        self._device = LocalDeviceInfo(
            ip_address=config.host, cpp_id=config.device_id, model_number=config.model,
            client_id=config.client_id, client_secret=config.client_secret,
            use_https=config.use_https, encryption_key=config.encryption_key or None,
            airfryer_port="airfryer", purifier_port=False, espresso_port=False,
        )
        self._mqtt: PhilipsMQTTClient | None = None
        self._latest: Status | None = None
        # Counts airfryer status observations; waiting on a change of this
        # number is how reads and confirmations detect fresh data.
        self._revision = 0
        self._mqtt_revision = 0
        self._local_lock = asyncio.Lock()
        self._operation_lock = asyncio.Lock()
        self._token_lock = asyncio.Lock()
        self._listeners: list[Callable[[Status], None]] = []
        # Set when the last passive read found the controller asleep, so the
        # next command wakes it straight away instead of first sitting out a
        # read that cannot be answered.
        self._asleep = False
        self._closed = False

    async def __aenter__(self) -> Self:
        try:
            if self.config.transport == "local":
                if not self.config.use_https and not self._device.encryption_key:
                    key = await self._api.exchange_encryption_key(self._device)
                    if not key:
                        raise CommandError("HTTP device AES key exchange failed")
                    self.config.encryption_key = key
                    if self._save_config:
                        self._save_config(self.config)
                await self.status(wake=False)
            else:
                revision = self._revision
                await self._connect_mqtt()
                # The connect already asks for every port; a second read sent
                # now only collides with it and gets a busy reply. Wait for
                # that answer, then fall back to an explicit read (which does
                # not wake a sleeping appliance just because a client connected).
                if await self._await_observation(revision, PORT_READ_TIMEOUT) is None:
                    await self.status(wake=False)
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        self._closed = True
        self._listeners.clear()
        if self._mqtt:
            await asyncio.to_thread(self._mqtt.disconnect)
        await self._api.close()
        await self._cloud.close()

    def add_listener(self, listener: Callable[[Status], None]) -> Callable[[], None]:
        """Call `listener` with every new appliance observation; returns an unsubscribe."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def _observe(self, status: Status) -> None:
        self._latest = status
        self._asleep = False
        self._revision += 1
        for listener in list(self._listeners):
            try:
                listener(status)
            except Exception:  # a listener must not break the transport
                _LOGGER.exception("Status listener failed")

    @property
    def recent_messages(self) -> list[dict[str, Any]]:
        """Recent cloud traffic with the appliance, oldest first (empty locally)."""
        return list(self._mqtt.message_log) if self._mqtt else []

    @property
    def latest(self) -> Status | None:
        """The most recent appliance observation, if any."""
        return self._latest

    async def _mqtt_credentials(self) -> tuple[dict[str, Any], str]:
        async with self._token_lock:
            tokens = await self._cloud.refresh_tokens(self.config.refresh_token)
            self.config.refresh_token = tokens.get("refresh_token", self.config.refresh_token)
            if self._save_config:
                self._save_config(self.config)
            signature = await self._cloud.get_mqtt_signature(
                tokens["access_token"], self.config.platform_rest_url, self.config.tenant)
            if not signature.get("signature"):
                raise CommandError("Cloud returned no MQTT signature")
            return tokens, signature["signature"]

    async def _connect_mqtt(self) -> None:
        loop = asyncio.get_running_loop()
        tokens, signature = await self._mqtt_credentials()
        user_id = await self._cloud.get_mqtt_user_id(
            tokens["access_token"], tokens.get("id_token", ""),
            self.config.platform_rest_url, self.config.tenant)
        if not user_id:
            raise CommandError("Cloud returned no MQTT user ID")

        def refresh() -> tuple[str, str]:
            if self._closed:
                raise CommandError("Client is closed")
            future = asyncio.run_coroutine_threadsafe(self._mqtt_credentials(), loop)
            try:
                new_tokens, new_signature = future.result(timeout=30)
            except BaseException:
                future.cancel()
                raise
            return new_tokens["access_token"], new_signature

        self._mqtt = PhilipsMQTTClient(FusionDeviceInfo(
            thing_name=self.config.thing_name, device_id=self.config.device_id,
            tenant=self.config.tenant, mqtt_host=self.config.mqtt_host,
            platform_rest_url=self.config.platform_rest_url, model_number=self.config.model,
            model_name="Spectre", user_id=user_id,
        ), loop=loop, credential_refresh=refresh)
        self._mqtt.set_state_callback(self._on_state)
        await asyncio.to_thread(self._mqtt.connect, tokens["access_token"], signature)

    def _on_state(self, state: LocalDeviceState) -> None:
        """Runs on the event loop for every MQTT state snapshot."""
        if self._closed:
            return
        properties = state.properties.get("airfryer")
        revision = state.properties.get("_homeid_airfryer_revision", 0)
        if revision > self._mqtt_revision and isinstance(properties, dict) and properties.get("status"):
            self._mqtt_revision = revision
            self._observe(Status.from_properties(
                properties, state.properties["_homeid_airfryer_observed_at"]))

    @property
    def connected(self) -> bool:
        """Whether the transport is usable; a local client has no session."""
        return not self._closed and (self._mqtt is None or self._mqtt.connected)

    async def maintain(self) -> None:
        """Renew the cloud session before its access token expires.

        Without this the broker drops the session when the token runs out and
        commands sent in the reconnect gap fail.
        """
        mqtt = self._mqtt
        if mqtt is None or self._closed or not mqtt.needs_token_refresh() or not mqtt.claim_reconnect():
            return
        try:
            tokens, signature = await self._mqtt_credentials()
            mqtt._refreshing = True  # keep reporting connected during the swap
            try:
                await asyncio.to_thread(mqtt._do_reconnect, tokens["access_token"], signature)
            finally:
                mqtt._refreshing = False
        except Exception as err:  # noqa: BLE001 - the reactive loop recovers
            _LOGGER.debug("Proactive MQTT refresh failed: %s", err)
            mqtt.release_reconnect()
            mqtt.start_reconnect()
            return
        mqtt.release_reconnect()

    # -- reading ---------------------------------------------------------

    async def status(self, *, wake: bool = True) -> Status:
        """Read a fresh status.

        FUSION firmware (e.g. HD9285 0.5.6) parks the appliance controller in
        standby while Wi-Fi stays online; a parked controller answers no port
        read. With wake=True (used before commands) the appliance is woken and
        a real port status is required. With wake=False (for passive
        monitoring) a fresh cloud shadow report is returned instead, with
        source="shadow" and only the state populated.
        """
        if self._closed:
            raise CommandError("Client is closed")
        if not self._mqtt:
            return await self._local_read()
        self._check_mqtt()
        latest = self._latest
        if (latest is not None and latest.source == "appliance"
                and time.time() - latest.observed_at < FRESH_OBSERVATION):
            return latest
        if not (wake and self._asleep):
            status = await self._fresh_port_status(COMMAND_READ_TIMEOUT if wake else PORT_READ_TIMEOUT)
            if status is not None:
                return status
            if not wake:
                self._asleep = True
                return await self._shadow_status()
        # The wake request rediscovers ports, which re-reads Status.
        _LOGGER.debug("Airfryer did not answer a status read; waking it")
        revision = self._revision
        self._mqtt._cancel_port_queue()  # the unanswered read must not hold back the re-read
        await asyncio.to_thread(self._mqtt.wake_airfryer)
        status = await self._await_observation(revision, WAKE_TIMEOUT)
        if status is not None:
            return status
        raise CommandError("Airfryer did not respond, even after a wake request; check that it is powered")

    async def _local_read(self) -> Status:
        async with self._local_lock:
            properties = await self._api.get_airfryer_status(self._device)
            if not isinstance(properties, dict) or not properties.get("status"):
                raise CommandError("No usable airfryer status; check connectivity and credentials")
            status = Status.from_properties(properties)
            self._observe(status)
            return status

    def _check_mqtt(self) -> None:
        if self._mqtt is None or not self._mqtt.connected:
            raise CommandError("Cloud connection is down; reconnecting")
        self._check_appliance_online()

    def _request_read(self) -> None:
        """Ask for the status port without blocking; replies arrive as observations."""
        assert self._mqtt is not None
        self._mqtt.refresh_airfryer_status()

    async def _fresh_port_status(self, timeout: float) -> Status | None:
        assert self._mqtt is not None
        revision = self._revision
        await asyncio.to_thread(self._request_read)
        return await self._await_observation(revision, timeout)

    async def _await_observation(self, revision: int, timeout: float) -> Status | None:
        """Wait for an observation newer than `revision`; None on timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._revision == revision:
            if self._mqtt is not None:
                self._check_mqtt()
            if self._closed:
                raise CommandError("Client is closed")
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(0.05)
        assert self._latest is not None
        return self._latest

    async def _shadow_status(self) -> Status:
        """Request the device shadow and report its productState."""
        assert self._mqtt is not None

        def shadow() -> dict[str, Any]:
            state = self._mqtt.device_state if self._mqtt else None
            return state.properties if state else {}

        revision = shadow().get("_homeid_shadow_revision", 0)
        await asyncio.to_thread(self._mqtt.request_state)
        deadline = asyncio.get_running_loop().time() + PORT_READ_TIMEOUT
        while shadow().get("_homeid_shadow_revision", 0) == revision:
            self._check_mqtt()
            if asyncio.get_running_loop().time() >= deadline:
                raise CommandError("No fresh status from the appliance or the cloud shadow")
            await asyncio.sleep(0.1)
        properties = shadow()
        state = properties.get("productState")
        if not isinstance(state, str) or not state:
            raise CommandError("Appliance controller is asleep and the cloud reports no state")
        # productError is not the cooking port's error code (a parked HD9285
        # reports "4" while its Status port reports error 0), so it is kept in
        # raw only and not presented as an appliance error.
        return Status(
            state=state, temperature=None, fahrenheit=None, duration_seconds=None,
            remaining_seconds=None, drawer_open=None, preset=None, error=None,
            observed_at=properties.get("_homeid_shadow_observed_at", time.time()),
            raw={"productState": state, "productError": properties.get("productError")},
            source="shadow",
        )

    def _check_appliance_online(self) -> None:
        if self._mqtt:
            state = self._mqtt.device_state
            if state and state.properties.get("connected") is False:
                raise CommandError("Airfryer is offline (cloud reports connected=false); plug it in and reconnect")

    # -- writing ---------------------------------------------------------

    async def _write(self, properties: dict[str, Any], *, recipe: bool = False) -> bool:
        """Send one write. Returns False when it went out but was never acknowledged.

        An unacknowledged write may still have been applied, so callers confirm
        the result from the reported state rather than failing (or resending)
        right away. A refused write raises.
        """
        if self._closed:
            raise CommandError("Client is closed")
        if not self._mqtt:
            result = await self._api._request(self._device, "airfryer", method="PUT", data=properties)
            if result is None:
                raise CommandError("The airfryer rejected the command")
            return True
        self._check_appliance_online()
        if not self._mqtt.has_cooking_control_port():
            await asyncio.to_thread(self._mqtt.wake_airfryer)
            deadline = asyncio.get_running_loop().time() + 10
            while not self._mqtt.has_cooking_control_port():
                if asyncio.get_running_loop().time() >= deadline:
                    raise CommandError("Device did not advertise a cooking control port")
                await asyncio.sleep(0.1)
        # A pending background read would compete with the write for the NCP.
        self._mqtt._cancel_port_queue()
        accepted, code, name = await asyncio.to_thread(
            self._mqtt.send_port_command_and_wait,
            "recipe_control" if recipe else "control", "setPort", properties, WRITE_ACK_TIMEOUT)
        if accepted:
            return True
        if code is None and name == "timeout":
            _LOGGER.debug("Write %s was not acknowledged; confirming from status", properties)
            return False
        raise CommandError(f"The airfryer refused the command: {name} ({code})")

    async def _wait_for(self, predicate: Callable[[Status], bool], after: int, what: str, *,
                        acknowledged: bool = True, timeout: float | None = None) -> Status:
        """Wait until an observation newer than revision `after` satisfies `predicate`.

        Observations pushed by the appliance count immediately; otherwise the
        status port is re-read every CONFIRM_READ_INTERVAL seconds.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (CONFIRM_TIMEOUT if timeout is None else timeout)
        if self._mqtt and self._revision == after:
            await self._await_observation(after, PUSH_GRACE)
        while True:
            latest = self._latest
            if self._revision > after and latest is not None:
                if latest.error:
                    raise CommandError(f"Appliance reports error {latest.error}")
                if predicate(latest):
                    return latest
            remaining = deadline - loop.time()
            if remaining <= 0:
                state = latest.state if latest else "unknown"
                hint = "" if acknowledged else " (the command was not acknowledged)"
                raise CommandError(f"{what}{hint}; the airfryer reports {state}")
            if self._mqtt:
                self._check_mqtt()
                revision = self._revision
                await asyncio.to_thread(self._request_read)
                await self._await_observation(revision, min(CONFIRM_READ_INTERVAL, remaining))
            else:
                await asyncio.sleep(min(0.5, remaining))
                await self._local_read()

    async def _send(self, properties: dict[str, Any], predicate: Callable[[Status], bool], what: str, *,
                    recipe: bool = False, timeout: float | None = None) -> Status:
        """Write and wait for the appliance to report the result."""
        revision = self._revision
        acknowledged = await self._write(properties, recipe=recipe)
        return await self._wait_for(predicate, revision, what, acknowledged=acknowledged, timeout=timeout)

    # -- commands ----------------------------------------------------------

    async def configure(self, temperature: int, seconds: int, *,
                        fahrenheit: bool = False, preset: int = 0,
                        recipe_id: str | None = None) -> Status:
        settings = cooking_settings(temperature, seconds, fahrenheit, preset)
        async with self._operation_lock:
            return await self._configure(await self.status(), settings, recipe_id)

    async def _configure(self, state: Status, settings: dict[str, Any],
                         recipe_id: str | None = None) -> Status:
        if recipe_id is not None and not recipe_id:
            raise ValueError("recipe_id cannot be empty")
        if state.state in ACTIVE_STATES:
            raise CommandError("A cook is already running; stop it first or change its settings")
        if state.error:
            raise CommandError(f"Appliance reports error {state.error}")
        # Settings are written straight from standby: the HD9285 acknowledges
        # a {"status": "idle"} write but stays in standby, while a setting
        # write switches it on directly.
        data = {**settings, "status": "setting"}
        if recipe_id is not None:
            data.update(recipe_id=recipe_id, step_id="")
            if self._mqtt:
                data.pop("preset")

        def configured(status: Status) -> bool:
            # Do not start on previously configured settings after a silently ignored write.
            return (status.state == "setting"
                    and all(status.raw.get(name) == settings[name] for name in ("temp", "time", "temp_unit"))
                    and (recipe_id is not None or status.preset == settings["preset"]))

        return await self._send(data, configured, "The airfryer did not take the cooking settings",
                                recipe=recipe_id is not None, timeout=10)

    async def start_cooking(self, temperature: int, seconds: int, *,
                            fahrenheit: bool = False, preset: int = 0,
                            recipe_id: str | None = None) -> Status:
        settings = cooking_settings(temperature, seconds, fahrenheit, preset)
        async with self._operation_lock:
            state = await self.status()
            if state.drawer_open and state.state not in ACTIVE_STATES:
                raise CommandError("The drawer is open; close it and try again")
            state = await self._configure(state, settings, recipe_id)
            if state.drawer_open is not False:
                raise CommandError("The drawer is open; close it and try again")
            return await self._send({"status": "cooking"}, lambda s: s.state == "cooking",
                                    "The airfryer did not start cooking")

    async def pause(self) -> Status:
        async with self._operation_lock:
            state = await self.status()
            if state.state == "pause":
                return state
            if state.state != "cooking":
                raise CommandError("Nothing is cooking")
            return await self._send({"status": "pause"}, lambda s: s.state == "pause",
                                    "The airfryer did not pause")

    async def resume(self) -> Status:
        async with self._operation_lock:
            state = await self.status()
            if state.state == "cooking":
                return state
            if state.state != "pause":
                raise CommandError("Only a paused cook can be resumed")
            if state.drawer_open is not False:
                raise CommandError("The drawer is open; close it and try again")
            if state.error:
                raise CommandError(f"Appliance reports error {state.error}")
            return await self._send({"status": "cooking"}, lambda s: s.state == "cooking",
                                    "The airfryer did not resume")

    async def stop(self) -> Status:
        async with self._operation_lock:
            # A parked controller is already off; do not wake it just to stop.
            state = await self.status(wake=False)
            if state.state == "standby":
                return state
            if state.source == "shadow":
                state = await self.status()
                if state.state == "standby":
                    return state
            return await self._send({"status": "standby"}, lambda s: s.state == "standby",
                                    "The airfryer did not stop")

    async def update_settings(self, *, temperature: int | None = None,
                              seconds: int | None = None,
                              remaining_seconds: int | None = None) -> Status:
        if temperature is None and seconds is None and remaining_seconds is None:
            raise ValueError("Provide temperature, seconds, or remaining_seconds")
        if seconds is not None and remaining_seconds is not None:
            raise ValueError("Choose total duration or remaining duration, not both")
        if remaining_seconds is not None and self._mqtt:
            # The SPECTRE FUSION Control port has no cur_time property;
            # writing it is refused with NCP port_error (8).
            raise ValueError("Over the cloud connection only the total cook time can be changed, "
                             "not the remaining time")
        async with self._operation_lock:
            state = await self.status()
            if state.state not in ACTIVE_STATES:
                raise CommandError("Nothing is cooking; the new settings apply when you start")
            if state.fahrenheit is None:
                raise CommandError("Device temperature unit is unknown")
            validated = cooking_settings(
                temperature if temperature is not None else state.temperature,
                seconds if seconds is not None else state.duration_seconds,
                state.fahrenheit, state.preset or 0)
            data = {key: value for key, value in validated.items()
                    if key == "temp_unit" or (key == "temp" and temperature is not None)
                    or (key == "time" and seconds is not None)}
            if remaining_seconds is not None:
                cooking_settings(state.temperature, remaining_seconds, state.fahrenheit, state.preset or 0)
                data["cur_time"] = remaining_seconds
            written_at = time.monotonic()

            def applied(status: Status) -> bool:
                elapsed = math.ceil(time.monotonic() - written_at) + 1
                for key, value in data.items():
                    reported = status.raw.get(key)
                    if key == "cur_time" and status.state == "cooking":
                        if not (type(reported) is int and max(0, value - elapsed) <= reported <= value):
                            return False
                    elif reported != value:
                        return False
                return True

            return await self._send(data, applied, "The airfryer did not apply the new settings", timeout=10)

    async def keep_warm(self, seconds: int = 1800) -> Status:
        return await self.start_cooking(80, seconds, preset=8)

    async def watch(self, interval: float = 5) -> AsyncIterator[Status]:
        if not math.isfinite(interval) or interval < 1:
            raise ValueError("Polling interval must be finite and at least one second")
        while True:
            # Monitoring must not wake a parked appliance.
            yield await self.status(wake=False)
            await asyncio.sleep(interval)

    async def monitor_job(self, interval: float = 5, timeout: float = 7200) -> Status:
        """Wait for an observed cook to finish; a standby transition is a stop."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        started = time.monotonic()
        observed_active = False
        async for state in self.watch(interval):
            if state.error:
                raise CommandError(f"Appliance reports error {state.error}")
            observed_active |= state.state in ACTIVE_STATES
            if observed_active and state.state in {"finish", "standby", "idle"}:
                return state
            if time.monotonic() - started >= timeout:
                raise TimeoutError("Cooking monitor timed out; cooking was not stopped")

    async def device_info(self) -> dict[str, Any]:
        if self._mqtt:
            state = self._mqtt.device_state
            return {key: value for key, value in state.properties.items()
                    if not key.startswith("_homeid_")} if state else {}
        info = await self._api.get_device_info(self._device)
        firmware = await self._api.get_firmware_info(self._device)
        if info is None:
            raise CommandError("Device metadata unavailable")
        return {"device": info, "firmware": firmware}
