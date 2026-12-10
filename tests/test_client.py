"""Client command flow against a simulated FUSION appliance."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import time
from typing import Any

import pytest

from custom_components.homeid_airfryer.homeid import client as client_module
from custom_components.homeid_airfryer.homeid.client import Airfryer, CommandError

from .conftest import DEVICE


@dataclass
class _Snapshot:
    properties: dict[str, Any]


@dataclass
class FakeAppliance:
    """An HD9285 behind the cloud: answers reads after a delay, may sleep."""

    loop: asyncio.AbstractEventLoop
    callback: Any = None
    props: dict[str, Any] = field(default_factory=lambda: {
        "status": "standby", "temp": 180, "temp_unit": False, "time": 60, "cur_time": 60,
        "drawer_open": False, "preset": 0, "error": 0})
    asleep: bool = False
    drop_acks: int = 0
    push_after_write: bool = True
    reply_delay: float = 0.05
    reads: int = 0
    wakes: int = 0
    writes: list[dict[str, Any]] = field(default_factory=list)
    revision: int = 0
    connected: bool = True

    # -- PhilipsMQTTClient surface used by the client --
    @property
    def device_state(self) -> _Snapshot:
        return _Snapshot({"connected": True, "productState": self.props["status"],
                          "_homeid_shadow_revision": self.revision, "_homeid_shadow_observed_at": time.time()})

    def set_state_callback(self, callback) -> None:
        self.callback = callback

    def _push(self) -> None:
        self.revision += 1
        snapshot = _Snapshot({"airfryer": dict(self.props), "_homeid_airfryer_revision": self.revision,
                              "_homeid_airfryer_observed_at": time.time()})
        self.loop.call_soon_threadsafe(self.loop.call_later, self.reply_delay, self.callback, snapshot)

    def refresh_airfryer_status(self) -> None:
        self.reads += 1
        if not self.asleep:
            self._push()

    def request_state(self) -> None:
        self.revision += 1

    def wake_airfryer(self) -> None:
        self.wakes += 1
        self.asleep = False
        self._push()

    def _cancel_port_queue(self) -> None:
        pass

    def has_cooking_control_port(self) -> bool:
        return not self.asleep

    def needs_token_refresh(self) -> bool:
        return False

    def send_port_command_and_wait(self, port, command, properties, timeout=10.0):
        self.writes.append(dict(properties))
        self.props.update(properties)
        if properties.get("status") == "cooking":
            self.props["cur_time"] = self.props["time"]
        if self.push_after_write:
            self._push()  # the real appliance pushes its new state
        if self.drop_acks:
            self.drop_acks -= 1
            return False, None, "timeout"
        return True, 0, "ok"

    def disconnect(self) -> None:
        self.connected = False


@pytest.fixture
async def fryer(monkeypatch):
    monkeypatch.setattr(client_module, "COMMAND_READ_TIMEOUT", 0.5)
    monkeypatch.setattr(client_module, "PORT_READ_TIMEOUT", 0.5)
    monkeypatch.setattr(client_module, "CONFIRM_READ_INTERVAL", 0.3)
    client = Airfryer(DEVICE)
    appliance = FakeAppliance(asyncio.get_running_loop())
    appliance.set_state_callback(client._on_state)
    client._mqtt = appliance
    yield client, appliance
    client._closed = True


async def test_start_from_standby_is_quick_and_sends_each_write_once(fryer):
    client, appliance = fryer
    seen = []
    client.add_listener(seen.append)
    started = time.monotonic()
    status = await client.start_cooking(200, 600, preset=2)
    assert status.state == "cooking"
    assert time.monotonic() - started < 2
    assert appliance.writes == [
        {"temp": 200, "time": 600, "temp_unit": False, "preset": 2, "status": "setting"},
        {"status": "cooking"},
    ]
    assert seen and seen[-1].state == "cooking"


async def test_sleeping_appliance_is_woken_without_waiting_twice(fryer):
    client, appliance = fryer
    appliance.asleep = True
    polled = await client.status(wake=False)
    assert polled.source == "shadow" and polled.error is None
    reads = appliance.reads
    started = time.monotonic()
    await client.stop()  # standby per shadow: nothing to wake or send
    assert appliance.writes == [] and appliance.wakes == 0
    await client.start_cooking(180, 300)
    assert appliance.wakes == 1
    # The known-asleep controller is woken at once, not read first.
    assert appliance.reads - reads >= 1
    assert time.monotonic() - started < 2


async def test_unacknowledged_write_is_confirmed_from_state_not_resent(fryer):
    client, appliance = fryer
    appliance.props["status"] = "cooking"
    appliance.drop_acks = 1
    status = await client.pause()
    assert status.state == "pause"
    assert appliance.writes == [{"status": "pause"}]


async def test_ignored_write_fails_after_timeout(fryer, monkeypatch):
    monkeypatch.setattr(client_module, "CONFIRM_TIMEOUT", 1.0)
    client, appliance = fryer
    appliance.props["status"] = "cooking"
    original = appliance.send_port_command_and_wait

    def ignore(port, command, properties, timeout=10.0):
        appliance.writes.append(dict(properties))
        return True, 0, "ok"

    appliance.send_port_command_and_wait = ignore
    with pytest.raises(CommandError, match="did not stop"):
        await client.stop()
    appliance.send_port_command_and_wait = original
    assert appliance.writes == [{"status": "standby"}]


async def test_pause_when_already_paused_sends_nothing(fryer):
    client, appliance = fryer
    appliance.props["status"] = "pause"
    assert (await client.pause()).state == "pause"
    assert appliance.writes == []


async def test_open_drawer_blocks_start(fryer):
    client, appliance = fryer
    appliance.props.update(status="idle", drawer_open=True)
    with pytest.raises(CommandError, match="drawer is open"):
        await client.start_cooking(180, 300)
    assert appliance.writes == []


async def test_total_time_change_while_cooking(fryer):
    client, appliance = fryer
    appliance.props.update(status="cooking", time=600, cur_time=300)
    status = await client.update_settings(seconds=660)
    assert status.duration_seconds == 660
    assert appliance.writes == [{"temp_unit": False, "time": 660}]


def test_busy_echo_of_our_read_is_retried_not_dropped():
    """The NCP refuses a read by echoing the command (type "command") with status busy."""
    from custom_components.homeid_airfryer.homeid._vendor.mqtt_api import FusionDeviceInfo, PhilipsMQTTClient

    mqtt = PhilipsMQTTClient(FusionDeviceInfo("da-thing", "ext", "da", "host", "rest"))
    mqtt._inflight_port, mqtt._inflight_cid = "Status", "abcd1234"
    try:
        mqtt._handle_ncp_response({"ct": "mobile", "type": "command", "cid": "abcd1234",
                                   "cn": "getPort", "status": 1, "data": {}})
        assert mqtt._inflight_port is None
        assert list(mqtt._port_queue) == ["Status"]
        # Another client's busy echo must not touch our queue.
        mqtt._port_queue.clear()
        mqtt._inflight_port, mqtt._inflight_cid = "Status", "abcd1234"
        mqtt._handle_ncp_response({"ct": "mobile", "type": "command", "cid": "ffff0000",
                                   "cn": "getPort", "status": 1, "data": {}})
        assert mqtt._inflight_port == "Status"
    finally:
        mqtt._cancel_port_queue()


async def test_fresh_pushed_state_skips_the_read_before_a_command(fryer):
    """While cooking the appliance pushes every second; a command must not add a colliding read."""
    client, appliance = fryer
    appliance.props["status"] = "cooking"
    appliance._push()
    await asyncio.sleep(0.1)
    reads = appliance.reads
    started = time.monotonic()
    assert (await client.stop()).state == "standby"
    assert appliance.reads == reads
    assert time.monotonic() - started < 1


def test_appliance_traffic_is_kept_for_diagnostics():
    from types import SimpleNamespace

    from custom_components.homeid_airfryer.homeid._vendor.mqtt_api import FusionDeviceInfo, PhilipsMQTTClient

    mqtt = PhilipsMQTTClient(FusionDeviceInfo("da-thing", "ext", "da", "host", "rest"))
    push = {"ct": "ncp", "type": "event", "cid": "0", "cn": "updatePort", "status": 0,
            "data": {"portName": "Status", "properties": {"status": "standby"}}}
    message = SimpleNamespace(topic=mqtt._topics["from_ncp"], payload=json.dumps(push).encode())
    try:
        for _ in range(400):
            mqtt._on_message(None, None, message)
        assert len(mqtt.message_log) == 300
        entry = mqtt.message_log[-1]
        assert entry["direction"] == "received" and entry["data"]["properties"] == {"status": "standby"}
        assert "da-thing" not in repr(list(mqtt.message_log))
    finally:
        mqtt._cancel_port_queue()
