"""Bosch Aqua soft-water circuit resources and local events."""

from __future__ import annotations

from dataclasses import dataclass
import math

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homecom_alt import BHCDeviceGeneric, HomeComGeneric

from .const import DOMAIN

SALT_BAG_KG = 20
EVENT_SALT_REFILLED = f"{DOMAIN}_salt_refilled"
EVENT_REGENERATION_REQUESTED = f"{DOMAIN}_regeneration_requested"
EVENT_REGENERATION_STARTED = f"{DOMAIN}_regeneration_started"
REGENERATION = "regeneration/enabled"
PROGRESS = "regeneration/totalProgressStatus"
START_BUTTON_ID = "sw1-start-regeneration"


def salt_refill_store(hass: HomeAssistant, entry_id: str, device_id: str) -> Store:
    """Keep local bag totals separate from the appliance's salt level."""
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.{device_id}.salt_refills", atomic_writes=True
    )


# The 8000i S reports the appliance model and firmware separately from the
# gateway. Read those with the first snapshot, then poll only the circuit.
MODEL_PATH = "/system/appliance/model"
FIRMWARE_PATH = "/system/appliance/versionFirmware"
CIRCUIT = "/swCircuits/sw1/"
# Relative resource -> Bosch unit. None denotes an on/off string.
RESOURCES: dict[str, str | None] = {
    "sensor/saltLevel": "%",
    "sensor/availableWater": "l",
    "sensor/waterFlow": "l/min",
    "regeneration/timeUntilNext": "days",
    PROGRESS: "%",
    REGENERATION: None,
    "holidayMode/enabled": None,
}


@dataclass(frozen=True)
class WaterSoftenerData(BHCDeviceGeneric):
    """One snapshot. Omitted or invalid resources have no reading."""

    readings: dict[str, float | bool]
    model: str | None
    appliance_firmware: str | None
    regeneration_writable: bool


def _reading(node: object, unit: str | None) -> float | bool | None:
    """Keep legitimate zeroes and off states, reject unknown units and sentinels."""
    if not isinstance(node, dict):
        return None
    value = node.get("value")
    if unit is None:
        return value == "on" if value in ("on", "off") else None
    if (
        node.get("unitOfMeasure") != unit
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or (unit == "%" and value > 100)
    ):
        return None
    return value


def _text(node: object) -> str | None:
    """Extract optional appliance metadata."""
    value = node.get("value") if isinstance(node, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


class HomeComWaterSoftener(HomeComGeneric):
    """Use the shared REST client until homecom_alt has a softener facade."""

    _model: str | None = None
    _firmware: str | None = None

    async def async_start_regeneration(self, device_id: str) -> None:
        """Request one regeneration using the only value advertised by Aqua."""
        await self.async_action_universal_put(
            device_id, "/resource" + CIRCUIT + REGENERATION, "on"
        )

    async def async_update(self, device_id: str) -> WaterSoftenerData:
        """Fetch all current readings in a single request."""
        paths = [CIRCUIT + key for key in RESOURCES]
        if self._model is None:
            paths.append(MODEL_PATH)
        if self._firmware is None:
            paths.append(FIRMWARE_PATH)
        response = await self.async_request_bulk(device_id, paths) or {}
        self._model = self._model or _text(response.get(MODEL_PATH))
        self._firmware = self._firmware or _text(response.get(FIRMWARE_PATH))
        readings = {
            key: value
            for key, unit in RESOURCES.items()
            if (value := _reading(response.get(CIRCUIT + key), unit)) is not None
        }
        command = response.get(CIRCUIT + REGENERATION)
        return WaterSoftenerData(
            device=device_id,
            firmware=[],
            notifications=[],
            readings=readings,
            model=self._model,
            appliance_firmware=self._firmware,
            regeneration_writable=(
                isinstance(command, dict)
                and command.get("writeable") == 1
                and isinstance(command.get("allowedValues"), list)
                and "on" in command["allowedValues"]
            ),
        )
