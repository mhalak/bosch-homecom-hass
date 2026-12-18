"""Aqua 8000i S bulk responses, discovery and state updates."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

from homeassistant.const import CONF_TOKEN, EVENT_LOGBOOK_ENTRY, STATE_UNAVAILABLE
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homecom_alt import ApiError, AuthFailedError, NotRespondingError
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)
import voluptuous as vol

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
    BASE
    + "regeneration/enabled": {"value": "off", "allowedValues": ["on"], "writeable": 1},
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
        patch(
            "custom_components.bosch_homecom.coordinator.AQUA_RETRY_DELAY",
            0,
        ),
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
    assert len(states) == 10
    last = states["softener_last_success"]
    assert last.attributes["device_class"] == "timestamp"
    assert datetime.fromisoformat(last.state).tzinfo is not None
    assert last.attributes["connection_status"] == "online"
    assert last.attributes["readings_received"] == 7
    assert "softener_start_regeneration" not in states
    assert hass.services.has_service(DOMAIN, "start_regeneration")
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
        "softener_last_success",
    }
    assert (
        _states(hass, entry)["softener_last_success"].attributes["connection_status"]
        == "partial"
    )
    assert not coordinator.can_start_regeneration
    bulk.return_value = SNAPSHOT
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_states(hass, entry)) == 10
    assert coordinator.can_start_regeneration

    bulk.return_value = {
        BASE + "sensor/waterFlow": {"value": 1.5, "unitOfMeasure": "l/min"},
        BASE + "holidayMode/enabled": {"value": "on"},
        BASE + "regeneration/enabled": {"value": "unknown"},
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert all(path.startswith(BASE) for path in bulk.await_args.args[1])
    states = _states(hass, entry)
    assert len(states) == 10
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
    assert (
        states.pop("softener_last_success").attributes["connection_status"] == "offline"
    )
    assert all(state.state == STATE_UNAVAILABLE for state in states.values())
    bulk.return_value = SNAPSHOT
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert _states(hass, entry)["softener_holiday_mode"].state == "off"


@pytest.mark.parametrize(
    "first", [TimeoutError(), NotRespondingError("bulk is not responding"), None]
)
async def test_retry_recovers_and_records_only_real_reads(
    hass, softener, freezer, first
):
    entry, coordinator, bulk = softener
    old = _states(hass, entry)["softener_last_success"].state
    freezer.tick(15)
    bulk.reset_mock()
    bulk.side_effect = [first, SNAPSHOT]
    await coordinator.async_refresh()
    assert bulk.await_count == 2
    assert bulk.await_args_list[0] == bulk.await_args_list[1]
    last = _states(hass, entry)["softener_last_success"]
    assert last.state != old
    assert last.attributes["connection_status"] == "online"
    assert last.attributes["attempts"] == 2
    health = (await async_get_config_entry_diagnostics(hass, entry))["data"][0][
        "communication"
    ]
    assert health["retry_recoveries"] == health["retries"] == 1
    assert health["consecutive_failed_polls"] == 0
    assert health["last_poll_ms"] >= 0


async def test_outage_and_recovery(hass, softener, freezer):
    entry, coordinator, bulk = softener
    old = _states(hass, entry)["softener_last_success"].state
    bulk.reset_mock()
    error = NotRespondingError("https://example.test/secret?token=private")
    error.__cause__ = TimeoutError()
    bulk.side_effect = error
    for i in range(1, 5):
        freezer.tick(5)
        await coordinator.async_refresh()
        assert bulk.await_count == i * 2
        states = _states(hass, entry)
        last = states["softener_last_success"]
        assert last.state == old
        assert last.attributes["connection_status"] == (
            "cached" if i <= 2 else "offline"
        )
        assert last.attributes["last_error"] == "timeout"
        assert last.attributes["readings_received"] == 0
        assert (states["softener_salt_level"].state == STATE_UNAVAILABLE) == (i > 2)
        assert not coordinator.can_start_regeneration
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert "private" not in str(diag)
    assert "private" not in str(last.attributes)
    assert diag["data"][0]["communication"]["consecutive_failed_polls"] == 4
    bulk.side_effect = None
    await coordinator.async_refresh()
    last = _states(hass, entry)["softener_last_success"]
    assert last.state != old and last.attributes["connection_status"] == "online"
    assert last.attributes["attempts"] == 1
    assert coordinator.can_start_regeneration


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (NotRespondingError("bulk is rate limited"), "rate_limited"),
        (ApiError("denied"), "api_error"),
        (AuthFailedError("denied"), "authentication"),
    ],
)
async def test_do_not_retry_refusals(hass, softener, error, reason):
    entry, coordinator, bulk = softener
    bulk.reset_mock()
    bulk.side_effect = error
    await coordinator.async_refresh()
    bulk.assert_awaited_once()
    assert (
        _states(hass, entry)["softener_last_success"].attributes["last_error"] == reason
    )
    assert not coordinator.can_start_regeneration


async def test_regeneration_put_timeout_never_retried(hass, softener):
    entry, coordinator, bulk = softener
    bulk.side_effect = [TimeoutError(), SNAPSHOT]
    with patch.object(
        coordinator.bhc, "async_action_universal_put", side_effect=TimeoutError()
    ) as put:
        with pytest.raises(HomeAssistantError):
            await _start(hass, {"device_id": _device_id(hass, entry)})
    put.assert_awaited_once()


async def test_first_read_after_reload_retries_without_replaying(hass, softener):
    entry, _, bulk = softener
    started = async_capture_events(hass, STARTED)
    bulk.reset_mock()
    bulk.side_effect = [NotRespondingError("bulk is not responding"), _cycle(50)]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert bulk.await_count == 2
    last = _states(hass, entry)["softener_last_success"]
    assert last.attributes["attempts"] == 2
    assert last.attributes["connection_status"] == "partial"
    assert not started


async def test_token_timeout_never_retries_or_reuses_a_read(hass, softener):
    entry, coordinator, bulk = softener
    initial = _states(hass, entry)["softener_last_success"].state
    bulk.reset_mock()
    with patch.object(coordinator.bhc, "get_token", side_effect=TimeoutError()) as auth:
        await coordinator.async_refresh()
        auth.assert_awaited_once()
    bulk.assert_not_awaited()
    last = _states(hass, entry)["softener_last_success"]
    assert last.state == initial
    assert last.attributes["attempts"] == 0
    assert last.attributes["last_error"] == "token_refresh"
    assert last.attributes["connection_status"] == "offline"
    assert not coordinator.can_start_regeneration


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


async def test_softener_rejects_clock_changes(hass, softener):
    """The generic gateway clock action must not write through an Aqua sensor."""
    entry, coordinator, _ = softener
    entity_id = _states(hass, entry)["softener_salt_level"].entity_id
    with (
        patch.object(coordinator.bhc, "async_action_universal_put") as write,
        pytest.raises(ServiceValidationError, match="without clock control"),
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


STARTED = "bosch_homecom_regeneration_started"
REQUESTED = "bosch_homecom_regeneration_requested"
ENABLE = BASE + "regeneration/enabled"
PROGRESS = BASE + "regeneration/totalProgressStatus"


def _cycle(percent):
    return {ENABLE: {"value": "on"}, PROGRESS: {"value": percent, "unitOfMeasure": "%"}}


def _device_id(hass, entry):
    feedback = _states(hass, entry)["softener_regeneration_enabled"].entity_id
    return er.async_get(hass).async_get(feedback).device_id


async def _start(hass, data, **kwargs):
    return await hass.services.async_call(
        DOMAIN, "start_regeneration", data, blocking=True, **kwargs
    )


async def test_regeneration_action_and_confirmed_event(hass, softener):
    entry, coordinator, bulk = softener
    requested = async_capture_events(hass, REQUESTED)
    started = async_capture_events(hass, STARTED)
    logs = async_capture_events(hass, EVENT_LOGBOOK_ENTRY)
    device_id = _device_id(hass, entry)
    data = {"device_id": device_id, "request_id": "panel-42"}
    with patch.object(coordinator.bhc, "async_action_universal_put") as write:
        response = await _start(hass, data, return_response=True)
        assert response == {**data, "status": "requested"}
        await hass.async_block_till_done()
        write.assert_awaited_once_with(DEVICE_ID, "/resource" + ENABLE, "on")
        assert len(requested) == 1
        assert requested[0].data["device_id"] == device_id
        assert requested[0].data["request_id"] == "panel-42"
        assert (
            requested[0].data["entity_id"]
            == _states(hass, entry)["softener_regeneration_enabled"].entity_id
        )
        assert not coordinator.can_start_regeneration
        with pytest.raises(ServiceValidationError, match="pending"):
            await _start(hass, data)
        write.assert_awaited_once()
    bulk.return_value = _cycle(0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not started
    for progress in (1, 25, 99):
        bulk.return_value = _cycle(progress)
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(started) == 1
    assert started[0].data == requested[0].data
    assert started[0].data["source"] == "home_assistant"
    assert started[0].data["device_id"] == device_id
    assert len(logs) == 1
    assert "Regeneration started" in logs[0].data["message"]
    assert not coordinator.can_start_regeneration
    bulk.return_value = SNAPSHOT
    await coordinator.async_refresh()
    assert coordinator.can_start_regeneration


async def test_regeneration_action_without_request_id(hass, softener):
    entry, coordinator, _ = softener
    events = async_capture_events(hass, REQUESTED)
    with patch.object(coordinator.bhc, "async_action_universal_put") as write:
        await _start(hass, {"device_id": _device_id(hass, entry)})
        await hass.async_block_till_done()
        write.assert_awaited_once()
    assert len(events) == 1
    assert "request_id" not in events[0].data


async def test_reject_invalid_action_target_or_payload(hass, softener):
    entry, coordinator, _ = softener
    device = {"device_id": _device_id(hass, entry)}
    foreign = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("other", "abc")}
    )
    with patch.object(coordinator.bhc, "async_action_universal_put") as write:
        for bad in (
            {},
            {"device_id": [device["device_id"], "other"]},
            {**device, "request_id": " "},
            {**device, "request_id": "x" * 65},
            {**device, "path": "anything"},
        ):
            with pytest.raises(vol.Invalid):
                await _start(hass, bad)
        for key in ("missing", DEVICE_ID, foreign.id):
            with pytest.raises(ServiceValidationError):
                await _start(hass, {"device_id": key})
        write.assert_not_awaited()


async def test_control_permission_required(hass, softener, hass_read_only_user):
    entry, coordinator, _ = softener
    with patch.object(coordinator.bhc, "async_action_universal_put") as write:
        with pytest.raises(Unauthorized):
            await _start(
                hass,
                {"device_id": _device_id(hass, entry)},
                context=Context(user_id=hass_read_only_user.id),
            )
        write.assert_not_awaited()


async def test_external_regeneration_once_per_cycle(hass, softener):
    _, coordinator, bulk = softener
    started = async_capture_events(hass, STARTED)
    requested = async_capture_events(hass, REQUESTED)
    for payload in (
        _cycle(3),
        None,
        {ENABLE: {"value": "off"}},
        _cycle(60),
        _cycle(100),
        SNAPSHOT,
        _cycle(5),
    ):
        bulk.return_value = payload
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not requested
    assert all("request_id" not in event.data for event in started)
    assert [event.data["source"] for event in started] == ["external", "external"]


async def test_concurrent_starts_send_only_one_http_put(hass, softener):
    """Run the real homecom_alt write path as far as the mocked HTTP session."""
    _, coordinator, _ = softener
    sending = asyncio.Event()
    finish = asyncio.Event()

    async def delayed_response(*args, **kwargs):
        sending.set()
        await finish.wait()
        return AsyncMock(status=204)

    with patch.object(
        coordinator.bhc._session, "request", side_effect=delayed_response
    ) as request:
        first = hass.async_create_task(coordinator.async_start_regeneration(None))
        try:
            await asyncio.wait_for(sending.wait(), timeout=3)
            with pytest.raises(ServiceValidationError, match="pending"):
                await coordinator.async_start_regeneration(None)
        finally:
            finish.set()
            await first
        request.assert_called_once()
        method, url = request.call_args.args
        assert method.lower() == "put"
        assert url.endswith(f"/gateways/{DEVICE_ID}/resource{ENABLE}")
        assert request.call_args.kwargs["json"] == {"value": "on"}


@pytest.mark.parametrize("softener", [_cycle(20)], indirect=True)
async def test_startup_during_regeneration_does_not_replay(hass, softener):
    entry, coordinator, bulk = softener
    started = async_capture_events(hass, STARTED)
    assert not coordinator.can_start_regeneration
    bulk.return_value = _cycle(45)
    await coordinator.async_refresh()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not started


@pytest.mark.parametrize(
    "reply",
    [
        None,
        _cycle(20),
        {ENABLE: SNAPSHOT[ENABLE]},
        {**SNAPSHOT, ENABLE: {**SNAPSHOT[ENABLE], "writeable": 0}},
        {**SNAPSHOT, ENABLE: {**SNAPSHOT[ENABLE], "allowedValues": ["off"]}},
    ],
)
async def test_recheck_blocks_unsafe_or_stale_request(hass, softener, reply):
    _, coordinator, bulk = softener
    bulk.return_value = reply
    with patch.object(coordinator.bhc, "async_action_universal_put") as write:
        with pytest.raises(ServiceValidationError):
            await coordinator.async_start_regeneration(None)
        write.assert_not_awaited()
    assert not coordinator.can_start_regeneration


async def test_failed_or_expired_request_never_claims_an_external_cycle(
    hass, softener, freezer
):
    _, coordinator, bulk = softener
    started = async_capture_events(hass, STARTED)
    requested = async_capture_events(hass, REQUESTED)
    with patch.object(
        coordinator.bhc, "async_action_universal_put", side_effect=ApiError("403")
    ):
        with pytest.raises(HomeAssistantError):
            await coordinator.async_start_regeneration(None)
    assert not requested
    with patch.object(coordinator.bhc, "async_action_universal_put"):
        await coordinator.async_start_regeneration(None, "expired-1")
    freezer.tick(301)
    bulk.return_value = _cycle(10)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(requested) == 1
    assert [event.data["source"] for event in started] == ["external"]
    assert "request_id" not in started[0].data
