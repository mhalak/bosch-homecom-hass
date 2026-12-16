"""Aqua 8000i S bulk responses, discovery and state updates."""

import asyncio
from unittest.mock import AsyncMock, patch

from homeassistant.const import CONF_TOKEN, EVENT_LOGBOOK_ENTRY, STATE_UNAVAILABLE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.bosch_homecom import async_remove_entry
from custom_components.bosch_homecom.const import (
    CONF_DEVICES,
    CONF_REFRESH,
    DOMAIN,
    MAX_CLOUD_FAILURES_HELD,
)
from custom_components.bosch_homecom.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.bosch_homecom.sensor import _redacted_snapshot
from custom_components.bosch_homecom.watersoftener import HomeComWaterSoftener

DEVICE_ID = "123456789"
BASE = "/swCircuits/sw1/"
# Shape and units observed on an 8000iS26L. No gateway identifiers.
SNAPSHOT = {
    "/system/appliance/model": {"value": "8000iS26L"},
    "/system/appliance/versionFirmware": {"value": "8.5"},
    BASE + "sensor/saltLevel": {"value": 44, "unitOfMeasure": "%"},
    BASE + "sensor/availableWater": {"value": 3500, "unitOfMeasure": "l"},
    BASE + "sensor/waterFlow": {"value": 0.0, "unitOfMeasure": "l/min"},
    BASE + "regeneration/timeUntilNext": {"value": 2, "unitOfMeasure": "days"},
    BASE + "regeneration/totalProgressStatus": {"value": 0, "unitOfMeasure": "%"},
    BASE + "regeneration/enabled": {"value": "off", "allowedValues": ["on"]},
    BASE + "holidayMode/enabled": {"value": "off", "allowedValues": ["on", "off"]},
}


@pytest.fixture
async def softener(hass, request):
    """Exercise the real coordinator and all platforms with only network calls mocked."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_DEVICES: {f"{DEVICE_ID}_watersoftener": True},
            CONF_TOKEN: "mock_token",
            CONF_REFRESH: "mock_refresh",
        },
    )
    entry.add_to_hass(hass)
    cloud = AsyncMock(token="mock_token", refresh_token="mock_refresh")
    cloud.async_get_devices.return_value = [
        {"deviceId": DEVICE_ID, "deviceType": "watersoftener"}
    ]
    cloud.async_get_firmware.return_value = {"value": "gateway"}
    with (
        patch("custom_components.bosch_homecom.HomeComAlt.create", return_value=cloud),
        patch(
            "custom_components.bosch_homecom.async_get_bacon_devices", return_value=[]
        ),
        patch.object(HomeComWaterSoftener, "get_token", return_value=True),
        patch.object(
            HomeComWaterSoftener,
            "async_request_bulk",
            return_value=getattr(request, "param", SNAPSHOT),
        ) as bulk,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, entry.runtime_data[0], bulk
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _states(hass, entry):
    registry = er.async_get(hass)
    return {
        item.translation_key: hass.states.get(item.entity_id)
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def test_aqua_setup(hass, softener):
    entry, coordinator, bulk = softener
    bulk.assert_awaited_once()
    device_id, paths = bulk.await_args.args
    assert device_id == DEVICE_ID
    assert sorted(paths) == sorted(SNAPSHOT)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, DEVICE_ID)})
    assert device.model == "Aqua 8000i S (8000iS26L)"
    assert device.sw_version == "8.5"
    states = _states(hass, entry)
    assert len(states) == 9
    for key, value, unit in (
        ("softener_salt_level", 44, "%"),
        ("softener_available_water", 3500, "L"),
        ("softener_water_flow", 0, "L/min"),
        ("softener_time_until_regeneration", 2, "d"),
        ("softener_regeneration_progress", 0, "%"),
    ):
        assert float(states[key].state) == value
        assert states[key].attributes["unit_of_measurement"] == unit
    assert states["softener_regeneration_enabled"].state == "off"
    assert states["softener_holiday_mode"].state == "off"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["data"][0]["sw1"]["sensor/saltLevel"] == 44
    assert DEVICE_ID not in str(diagnostics)
    assert DEVICE_ID not in str(_redacted_snapshot(coordinator.data))


@pytest.mark.parametrize(
    "softener",
    [{BASE + "sensor/saltLevel": {"value": 0, "unitOfMeasure": "%"}}],
    indirect=True,
)
async def test_partial_then_complete_then_partial(hass, softener):
    entry, coordinator, bulk = softener
    assert set(_states(hass, entry)) == {
        "softener_salt_level",
        "softener_log_salt_bag",
        "softener_salt_added",
    }
    bulk.return_value = SNAPSHOT
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_states(hass, entry)) == 9

    bulk.return_value = {
        BASE + "sensor/waterFlow": {"value": 1.5, "unitOfMeasure": "l/min"},
        BASE + "holidayMode/enabled": {"value": "on"},
        BASE + "regeneration/enabled": {"value": "unknown"},
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert all(path.startswith(BASE) for path in bulk.await_args.args[1])
    states = _states(hass, entry)
    assert len(states) == 9
    assert float(states["softener_water_flow"].state) == 1.5
    assert states["softener_holiday_mode"].state == "on"
    assert states["softener_salt_level"].state == STATE_UNAVAILABLE
    assert states["softener_regeneration_enabled"].state == STATE_UNAVAILABLE


async def test_no_readings_holds_then_fails_and_recovers(hass, softener):
    entry, coordinator, bulk = softener
    bulk.return_value = {"/system/appliance/model": {"value": "8000iS26L"}}
    for _ in range(MAX_CLOUD_FAILURES_HELD):
        await coordinator.async_refresh()
        assert coordinator.last_update_success
    bulk.return_value = None
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailed)
    states = _states(hass, entry)
    assert states.pop("softener_salt_added").state == "0"
    assert states.pop("softener_log_salt_bag").state != STATE_UNAVAILABLE
    assert all(state.state == STATE_UNAVAILABLE for state in states.values())
    bulk.return_value = SNAPSHOT
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert _states(hass, entry)["softener_holiday_mode"].state == "off"


async def test_invalid_values_are_not_zero_or_off(softener):
    _, coordinator, bulk = softener
    bulk.return_value = {
        BASE + "sensor/saltLevel": {"value": 101, "unitOfMeasure": "%"},
        BASE + "sensor/availableWater": {"value": -1, "unitOfMeasure": "l"},
        BASE + "sensor/waterFlow": {"value": float("nan"), "unitOfMeasure": "l/min"},
        BASE + "regeneration/timeUntilNext": {"value": 1, "unitOfMeasure": "h"},
        BASE
        + "regeneration/totalProgressStatus": {"value": True, "unitOfMeasure": "%"},
        BASE + "regeneration/enabled": {"value": "on"},
        BASE + "holidayMode/enabled": None,
    }
    await coordinator.async_refresh()
    assert coordinator.data.readings == {"regeneration/enabled": True}


async def test_softener_is_read_only(hass, softener):
    """The generic gateway clock action must not write through an Aqua sensor."""
    entry, coordinator, _ = softener
    entity_id = _states(hass, entry)["softener_salt_level"].entity_id
    with (
        patch.object(coordinator.bhc, "async_action_universal_put") as write,
        pytest.raises(ServiceValidationError, match="read-only water softener"),
    ):
        await hass.services.async_call(
            DOMAIN, "set_date_time", {"entity_id": entity_id}, blocking=True
        )
    write.assert_not_awaited()


async def _log_bag(hass, entry):
    button = _states(hass, entry)["softener_log_salt_bag"]
    await hass.services.async_call(
        "button", "press", {"entity_id": button.entity_id}, blocking=True
    )


async def test_manual_salt_bag_event_and_total(hass, softener):
    entry, coordinator, bulk = softener
    events = async_capture_events(hass, "bosch_homecom_salt_refilled")
    logs = async_capture_events(hass, EVENT_LOGBOOK_ENTRY)
    states = _states(hass, entry)
    sensor = states["softener_salt_added"]
    assert sensor.state == "0"
    assert sensor.attributes["state_class"] == "total_increasing"
    assert sensor.attributes["unit_of_measurement"] == "kg"
    assert sensor.attributes["last_refill"] is None
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, DEVICE_ID)})
    with patch.object(coordinator.bhc, "async_action_universal_put") as write:
        await _log_bag(hass, entry)
        await hass.async_block_till_done()
        write.assert_not_awaited()
    bulk.assert_awaited_once()
    button_id = states["softener_log_salt_bag"].entity_id
    assert [event.data for event in events] == [
        {"entity_id": button_id, "device_id": device.id, "added_kg": 20, "total_kg": 20}
    ]
    assert len(logs) == 1
    assert logs[0].data["entity_id"] == button_id
    assert "+20 kg" in logs[0].data["message"]
    after = hass.states.get(sensor.entity_id)
    assert after.state == "20"
    assert after.attributes["last_refill"]
    # No automatic double-count when the physical level catches up.
    bulk.return_value = {BASE + "sensor/saltLevel": {"value": 99, "unitOfMeasure": "%"}}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state == "20"
    assert len(events) == 1


async def test_two_bags_survive_reload_without_replaying(hass, softener, hass_storage):
    entry, _, _ = softener
    events = async_capture_events(hass, "bosch_homecom_salt_refilled")
    await asyncio.gather(_log_bag(hass, entry), _log_bag(hass, entry))
    await hass.async_block_till_done()
    sensor = _states(hass, entry)["softener_salt_added"]
    assert sensor.state == "40"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    restored = hass.states.get(sensor.entity_id)
    assert restored.state == "40"
    assert restored.attributes["last_refill"] == sensor.attributes["last_refill"]
    assert [event.data["total_kg"] for event in events] == [20, 40]
    key = f"{DOMAIN}.{entry.entry_id}.{DEVICE_ID}.salt_refills"
    assert hass_storage[key]["data"]["total_kg"] == 40
    await async_remove_entry(hass, entry)
    assert key not in hass_storage


async def test_bag_during_cloud_outage(hass, softener):
    entry, coordinator, bulk = softener
    bulk.return_value = None
    for _ in range(MAX_CLOUD_FAILURES_HELD + 1):
        await coordinator.async_refresh()
    assert not coordinator.last_update_success
    await _log_bag(hass, entry)
    await hass.async_block_till_done()
    states = _states(hass, entry)
    assert states["softener_salt_added"].state == "20"
    assert states["softener_salt_level"].state == STATE_UNAVAILABLE
