"""Entity, control, and service tests against a fake client."""

from __future__ import annotations

import pytest

from custom_components.homeid_airfryer.const import CONF_DEVICE, DOMAIN
from custom_components.homeid_airfryer.homeid import CommandError, Status
from custom_components.homeid_airfryer.homeid._vendor.cloud_auth import CloudAuthError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from .conftest import make_status


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_entities_reflect_status(hass, fake_airfryer, config_entry):
    fake_airfryer.status_value = make_status(status="cooking", cur_time=420, drawer_open=False, preset=2)
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.airfryer_state").state == "cooking"
    assert hass.states.get("sensor.airfryer_remaining_time").state == "7.0"
    assert hass.states.get("sensor.airfryer_target_temperature").state == "180"
    assert hass.states.get("sensor.airfryer_active_program") is None
    assert hass.states.get("binary_sensor.airfryer_drawer").state == "off"
    assert hass.states.get("binary_sensor.airfryer_cooking").state == "on"
    assert hass.states.get("binary_sensor.airfryer_problem").state == "off"


async def test_start_button_uses_staged_settings(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    assert hass.states.get("select.airfryer_program") is None  # built-in programs are gone
    await hass.services.async_call("number", "set_value",
                                   {ATTR_ENTITY_ID: "number.airfryer_temperature", "value": 160}, blocking=True)
    await hass.services.async_call("number", "set_value",
                                   {ATTR_ENTITY_ID: "number.airfryer_cook_time", "value": 12}, blocking=True)
    client = fake_airfryer.instances[-1]
    assert client.calls == []  # Idle appliance: values are only staged.
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.airfryer_start"}, blocking=True)
    assert client.calls == [("start_cooking", (160, 720), {})]
    assert hass.states.get("sensor.airfryer_state").state == "cooking"


async def test_setpoints_apply_live_while_cooking(hass, fake_airfryer, config_entry):
    fake_airfryer.status_value = make_status(status="cooking")
    await _setup(hass, config_entry)
    await hass.services.async_call("number", "set_value",
                                   {ATTR_ENTITY_ID: "number.airfryer_temperature", "value": 190}, blocking=True)
    await hass.services.async_call("number", "set_value",
                                   {ATTR_ENTITY_ID: "number.airfryer_cook_time", "value": 5}, blocking=True)
    assert fake_airfryer.instances[-1].calls == [
        ("update_settings", (), {"temperature": 190}),
        ("update_settings", (), {"seconds": 300}),
    ]


async def test_missed_poll_keeps_live_connection(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    client = fake_airfryer.instances[-1]
    fake_airfryer.fail_with = CommandError("No fresh status from the appliance or the cloud shadow")
    await config_entry.runtime_data.async_refresh()
    assert not client.closed
    assert hass.states.get("sensor.airfryer_state").state == "unavailable"
    fake_airfryer.fail_with = None
    await config_entry.runtime_data.async_refresh()
    assert fake_airfryer.instances[-1] is client
    assert hass.states.get("sensor.airfryer_state").state == "idle"


async def test_cloud_reconnect_keeps_last_state_briefly(hass, fake_airfryer, config_entry, freezer):
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    client = fake_airfryer.instances[-1]
    client.connected = False
    fake_airfryer.fail_with = CommandError("Cloud connection is down; reconnecting")
    await coordinator.async_refresh()
    assert hass.states.get("sensor.airfryer_state").state == "idle"
    assert not client.closed
    # Still down after the grace period: report it and start over.
    freezer.tick(120)
    await coordinator.async_refresh()
    assert hass.states.get("sensor.airfryer_state").state == "unavailable"
    assert client.closed


async def test_session_is_renewed_on_its_own_timer(hass, fake_airfryer, config_entry, freezer):
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from homeassistant.util import dt as dt_util

    await _setup(hass, config_entry)
    client = fake_airfryer.instances[-1]
    before = getattr(client, "maintained", 0)
    # Pushes keep postponing the poll during a cook; renewal must still run.
    for _ in range(30):
        freezer.tick(5)
        client.push(make_status(status="cooking", cur_time=600))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    assert client.maintained - before >= 2


async def test_sleeping_appliance_reports_shadow_state(hass, fake_airfryer, config_entry):
    fake_airfryer.status_value = Status(
        state="standby", temperature=None, fahrenheit=None, duration_seconds=None,
        remaining_seconds=None, drawer_open=None, preset=None, error=0,
        observed_at=0, raw={}, source="shadow")
    await _setup(hass, config_entry)
    assert hass.states.get("sensor.airfryer_state").state == "standby"
    assert hass.states.get("sensor.airfryer_target_temperature").state == "unknown"
    assert hass.states.get("binary_sensor.airfryer_problem").state == "off"


async def test_pause_stop_buttons(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.airfryer_pause"}, blocking=True)
    assert hass.states.get("sensor.airfryer_state").state == "pause"
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.airfryer_stop"}, blocking=True)
    assert hass.states.get("sensor.airfryer_state").state == "standby"


async def test_command_failure_raises(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    client = fake_airfryer.instances[-1]

    async def refuse():
        raise CommandError("Resume requires a paused cook")

    client.resume = refuse
    with pytest.raises(HomeAssistantError, match="Resume requires"):
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.airfryer_resume"}, blocking=True)


async def test_services(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "ext-123")})
    response = await hass.services.async_call(DOMAIN, "start_cooking", {
        "device_id": device.id, "temperature": 200, "duration": {"minutes": 20},
    }, blocking=True, return_response=True)
    assert response["state"] == "cooking"
    await hass.services.async_call(DOMAIN, "update_settings", {
        "device_id": device.id, "remaining": "00:03:00"}, blocking=True)
    assert fake_airfryer.instances[-1].calls == [
        ("start_cooking", (200, 1200), {"fahrenheit": False, "recipe_id": None}),
        ("update_settings", (), {"temperature": None, "seconds": None, "remaining_seconds": 180}),
    ]


async def test_rotated_token_is_persisted(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    client = fake_airfryer.instances[-1]
    client.config.refresh_token = "refresh-2"
    client.save_config(client.config)
    assert config_entry.data[CONF_DEVICE]["refresh_token"] == "refresh-2"


async def test_offline_appliance_retries_setup(hass, fake_airfryer, config_entry):
    fake_airfryer.fail_with = CommandError("Airfryer is offline")
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_rejected_token_starts_reauth(hass, fake_airfryer, config_entry):
    fake_airfryer.fail_with = CloudAuthError("Token refresh rejected")
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_unload_closes_client(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert fake_airfryer.instances[-1].closed


async def test_diagnostics_redact_credentials(hass, fake_airfryer, config_entry):
    from custom_components.homeid_airfryer.diagnostics import async_get_config_entry_diagnostics

    await _setup(hass, config_entry)
    result = await async_get_config_entry_diagnostics(hass, config_entry)
    text = repr(result)
    assert "refresh-1" not in text and "user@example.com" not in text and "ext-123" not in text
    assert result["entry"]["device"]["transport"] == "fusion"
    assert result["status"]["state"] == "idle"
    assert result["recent_messages"] == [{"direction": "received", "cn": "updatePort"}]


async def test_timer_reads_zero_when_not_cooking(hass, fake_airfryer, config_entry):
    # The appliance leaves its last countdown in cur_time after a cook.
    fake_airfryer.status_value = make_status(status="standby", cur_time=60, time=60)
    await _setup(hass, config_entry)
    assert hass.states.get("sensor.airfryer_remaining_time").state == "0.0"
    assert hass.states.get("sensor.airfryer_finish_time").state == "unknown"
    assert hass.states.get("sensor.airfryer_total_cook_time").state == "unknown"


async def test_pushed_observation_updates_immediately(hass, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    client = fake_airfryer.instances[-1]
    pushed = Status.from_properties({"status": "cooking", "temp": 180, "temp_unit": False, "time": 900,
                                     "cur_time": 600, "drawer_open": False, "preset": 0, "error": 0},
                                    observed_at=1_800_000_000)
    client.push(pushed)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.airfryer_state").state == "cooking"
    assert hass.states.get("sensor.airfryer_remaining_time").state == "10.0"
    assert hass.states.get("sensor.airfryer_finish_time").state == "2027-01-15T08:10:00+00:00"
    # While cooking, the setpoint numbers show what the appliance is doing.
    assert hass.states.get("number.airfryer_cook_time").state == "15"
    assert config_entry.runtime_data.update_interval.total_seconds() == 10


async def test_second_command_is_refused_while_first_runs(hass, fake_airfryer, config_entry):
    import asyncio

    await _setup(hass, config_entry)
    client = fake_airfryer.instances[-1]
    release = asyncio.Event()

    async def slow_start(*args, **kwargs):
        await release.wait()
        return client._record("start_cooking", *args, **kwargs)

    client.start_cooking = slow_start
    first = hass.async_create_task(hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: "button.airfryer_start"}, blocking=True))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.airfryer_start"}, blocking=True)
    assert err.value.translation_key == "busy"
    release.set()
    await first
    assert [call[0] for call in client.calls] == ["start_cooking"]


async def test_custom_presets(hass, hass_ws_client, fake_airfryer, config_entry):
    await _setup(hass, config_entry)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "ext-123")})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": f"{DOMAIN}/presets/subscribe"})
    assert (await ws.receive_json())["success"]
    assert (await ws.receive_json())["event"] == {"presets": []}

    await ws.send_json({"id": 2, "type": f"{DOMAIN}/presets/save", "name": " Fries ", "temperature": 190, "minutes": 18})
    assert (await ws.receive_json())["event"]["presets"] == [{"name": "Fries", "temperature": 190, "minutes": 18}]
    assert (await ws.receive_json())["success"]
    # Saving under the same name (any case) overwrites.
    await ws.send_json({"id": 3, "type": f"{DOMAIN}/presets/save", "name": "fries", "temperature": 200, "minutes": 20})
    assert (await ws.receive_json())["event"]["presets"] == [{"name": "fries", "temperature": 200, "minutes": 20}]
    assert (await ws.receive_json())["success"]
    await ws.send_json({"id": 4, "type": f"{DOMAIN}/presets/save", "name": "Hot", "temperature": 250, "minutes": 5})
    assert not (await ws.receive_json())["success"]  # out of range

    await hass.services.async_call(DOMAIN, "start_cooking", {"device_id": device.id, "preset": "FRIES"}, blocking=True)
    await hass.services.async_call(DOMAIN, "stop", {"device_id": device.id}, blocking=True)
    await hass.services.async_call(DOMAIN, "start_cooking", {
        "device_id": device.id, "preset": "fries", "duration": 600}, blocking=True)
    assert fake_airfryer.instances[-1].calls[0] == ("start_cooking", (200, 1200), {"fahrenheit": False, "recipe_id": None})
    assert fake_airfryer.instances[-1].calls[-1] == ("start_cooking", (200, 600), {"fahrenheit": False, "recipe_id": None})
    with pytest.raises(HomeAssistantError, match="Nope"):
        await hass.services.async_call(DOMAIN, "start_cooking", {"device_id": device.id, "preset": "Nope"}, blocking=True)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "start_cooking", {"device_id": device.id}, blocking=True)

    await ws.send_json({"id": 5, "type": f"{DOMAIN}/presets/delete", "name": "Fries"})
    assert (await ws.receive_json())["event"]["presets"] == []
    assert (await ws.receive_json())["success"]


async def test_add_time_and_stop_services(hass, fake_airfryer, config_entry):
    fake_airfryer.status_value = make_status(status="cooking", time=900, cur_time=300)
    await _setup(hass, config_entry)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "ext-123")})
    await hass.services.async_call(DOMAIN, "add_time", {"device_id": device.id}, blocking=True)
    fake_airfryer.status_value = make_status(status="cooking", time=900, cur_time=300)
    await hass.services.async_call(DOMAIN, "add_time", {"device_id": device.id, "duration": -120},
                                   blocking=True)
    await hass.services.async_call(DOMAIN, "stop", {"device_id": device.id}, blocking=True)
    assert fake_airfryer.instances[-1].calls == [
        ("update_settings", (), {"seconds": 960}),
        ("update_settings", (), {"seconds": 780}),
        ("stop", (), {}),
    ]
    assert hass.states.get("sensor.airfryer_state").state == "standby"
