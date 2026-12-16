"""Aqua 8000i S bulk responses, discovery and state updates."""

from unittest.mock import AsyncMock, patch

from homeassistant.const import CONF_TOKEN, STATE_UNAVAILABLE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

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
    assert len(states) == 7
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
    assert set(_states(hass, entry)) == {"softener_salt_level"}
    bulk.return_value = SNAPSHOT
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_states(hass, entry)) == 7

    bulk.return_value = {
        BASE + "sensor/waterFlow": {"value": 1.5, "unitOfMeasure": "l/min"},
        BASE + "holidayMode/enabled": {"value": "on"},
        BASE + "regeneration/enabled": {"value": "unknown"},
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert all(path.startswith(BASE) for path in bulk.await_args.args[1])
    states = _states(hass, entry)
    assert len(states) == 7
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
    assert all(s.state == STATE_UNAVAILABLE for s in _states(hass, entry).values())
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
