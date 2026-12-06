"""Button platform for AirPack Home."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AirPackCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: AirPackCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        AirPackSyncTimeButton(coordinator, entry),
        AirPackScanAlarmsButton(coordinator, entry),
        AirPackAcknowledgeAlarmsButton(coordinator, entry),
        AirPackAfcCheckButton(coordinator, entry),
        AirPackConfirmFilterReplacementButton(coordinator, entry),
    ])


class AirPackSyncTimeButton(CoordinatorEntity, ButtonEntity):
    """Button that syncs the device RTC to HA system time."""

    _attr_name = "Synchronizuj czas urządzenia"
    _attr_icon = "mdi:clock-sync"

    def __init__(self, coordinator: AirPackCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_sync_time"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AirPack Home",
            "manufacturer": "Thesslagreen",
            "model": "AirPack Home",
        }

    async def async_press(self) -> None:
        await self.hass.async_add_executor_job(self.coordinator.client.set_datetime_now)
        await self.coordinator.async_request_refresh()


class AirPackScanAlarmsButton(CoordinatorEntity, ButtonEntity):
    """Read the whole S/E/F alarm block (read-only) and refresh the diagnostics."""

    _attr_name = "Skanuj rejestry alarmów"
    _attr_icon = "mdi:magnify-scan"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AirPackCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_scan_alarms"
        self._attr_device_info = {"identifiers": {(DOMAIN, entry.entry_id)}}

    async def async_press(self) -> None:
        await self.coordinator.async_scan_alarms()


class AirPackAcknowledgeAlarmsButton(CoordinatorEntity, ButtonEntity):
    """Acknowledge active alarm flags, e.g. after the filters were replaced.

    Writes only to alarm registers a fresh scan finds active and verifies each
    one by reading it back. The unit raises the alarm again if its cause is
    still present, so this cannot hide a real fault for long.
    """

    _attr_name = "Potwierdź wymianę filtrów / skasuj alarmy"
    _attr_icon = "mdi:alarm-check"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AirPackCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_acknowledge_alarms"
        self._attr_device_info = {"identifiers": {(DOMAIN, entry.entry_id)}}

    async def async_press(self) -> None:
        await self.coordinator.async_acknowledge_alarms()


class AirPackAfcCheckButton(CoordinatorEntity, ButtonEntity):
    """Start the AFC filter control procedure (CF pressure check of the filters).

    Use after replacing the filters when F146/F147 stay active: the unit runs
    its fans, measures the pressure drop on the new filters and clears the
    filter alarms itself if they are fine. Requires firmware 4.75 or later and
    refuses to start while another special procedure is running.
    """

    _attr_name = "Uruchom kontrolę filtrów (AFC)"
    _attr_icon = "mdi:air-filter"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AirPackCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_afc_check"
        self._attr_device_info = {"identifiers": {(DOMAIN, entry.entry_id)}}

    async def async_press(self) -> None:
        await self.coordinator.async_start_afc_check()


class AirPackConfirmFilterReplacementButton(CoordinatorEntity, ButtonEntity):
    """Confirm that both filters were replaced (AirPack4 firmware 4.x units).

    Sends the vendor per-side commands to the filter register (17 = supply,
    33 = exhaust) and makes sure the filter-system value stored in the same
    register is unchanged afterwards (restores it if needed). Only runs while
    F146/F147 is active.
    """

    _attr_name = "Potwierdź wymianę filtrów nawiew+wywiew (AirPack4)"
    _attr_icon = "mdi:air-filter"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AirPackCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_confirm_filter_replacement"
        self._attr_device_info = {"identifiers": {(DOMAIN, entry.entry_id)}}

    async def async_press(self) -> None:
        await self.coordinator.async_confirm_filter_replacement()
