"""Data update coordinator for AirPack Home."""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta
from typing import Any

from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ADDRESS_ALIASES,
    ALARM_REGISTERS,
    ALARM_SCAN_MAX_SLOW_READS,
    ALARM_SCAN_RANGES,
    ALARM_SCAN_SLOW_READ_S,
    AFC_MIN_FIRMWARE,
    CONFIGURATION_MODE_ADDR,
    CONFIGURATION_MODE_AFC_CHECK,
    FILTER_ALARM_ADDRESSES,
    FILTER_REGISTER_ADDR,
    FILTER_REPLACED_EXHAUST,
    FILTER_REPLACED_SUPPLY,
    DEFAULT_SCAN_INTERVAL,
    DIAGNOSTIC_REGISTERS,
    DOMAIN,
    alarm_code_for,
    alarm_label_for,
)
from .modbus_client import AirPackModbusClient

_LOGGER = logging.getLogger(__name__)


class AirPackCoordinator(DataUpdateCoordinator):
    """Polls the AirPack unit and caches all data."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._has_gwc = entry.options.get("has_gwc", entry.data.get("has_gwc", False))
        # Last raw value of each shared alarm register, to log a bitfield only once.
        self._last_shared_raw: dict[int, int] = {}
        # Serialises bus access: a full alarm scan or an acknowledgement must not
        # interleave its requests with a regular poll on the same RS485 line.
        self._io_lock = threading.Lock()
        # Last full alarm scan / acknowledgement, shown by the diagnostic sensor.
        self.alarm_scan: dict[str, Any] | None = None
        self.alarm_ack: dict[str, Any] | None = None
        self._last_alarm_flags: tuple | None = None
        self._scan_running = False
        self._last_configuration_mode: int | None = None
        self.afc_check: dict[str, Any] | None = None
        self.filter_confirm: dict[str, Any] | None = None
        self._client = AirPackModbusClient(
            port=entry.data["port"],
            slave=entry.data.get("slave", 10),
            baudrate=entry.data.get("baudrate", 9600),
            hass=hass,
        )
        self._client.connect()

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)),
        )

        # Sync time on startup
        hass.async_add_executor_job(self._client.set_datetime_now)

        # Sync time daily at 03:00
        self._unsub_time_sync = async_track_time_change(
            hass, self._async_sync_time, hour=3, minute=0, second=0
        )

    async def _async_sync_time(self, now=None) -> None:
        await self.hass.async_add_executor_job(self._client.set_datetime_now)
        _LOGGER.debug("AirPack: auto-synced device clock at 03:00")

    def close(self) -> None:
        self._unsub_time_sync()
        self._client.close()

    @property
    def client(self) -> AirPackModbusClient:
        return self._client

    @property
    def has_gwc(self) -> bool:
        """Whether the configured installation has a ground heat exchanger."""
        return self._has_gwc

    async def _async_update_data(self) -> dict:
        """Fetch all data from the device."""
        try:
            data = await self.hass.async_add_executor_job(self._fetch_all)
        except Exception as exc:
            raise UpdateFailed(f"AirPack communication error: {exc}") from exc

        # Re-scan the whole alarm block whenever a global E/S flag changes (and
        # once after start-up), so the diagnostic sensor names the real code
        # even when it is not one of the individually polled registers.
        flags = (data.get("any_warning"), data.get("any_error"))
        if None not in flags and flags != self._last_alarm_flags:
            self._last_alarm_flags = flags
            self.hass.async_create_task(self.async_scan_alarms())

        # A special procedure (e.g. AFC filter check) has just finished:
        # rescan so cleared or newly raised alarms show up immediately.
        mode = data.get("configuration_mode")
        if mode == 0 and self._last_configuration_mode not in (None, 0):
            if self.afc_check is not None:
                self.afc_check["finished"] = dt_util.now().isoformat(timespec="seconds")
            self.hass.async_create_task(self.async_scan_alarms())
        if mode is not None:
            self._last_configuration_mode = mode
        return data

    async def async_confirm_filter_replacement(self) -> dict[str, Any]:
        """Confirm replaced supply+exhaust filters (AirPack4: 0x1FFF = 17, 33)."""
        scan = await self.async_scan_alarms() or {}
        active = {int(a["address"], 16) for a in scan.get("active", [])}
        if not active & set(FILTER_ALARM_ADDRESSES):
            raise HomeAssistantError("No filter replacement alarm (F146/F147) is active")

        def _confirm() -> dict[str, Any]:
            with self._io_lock:
                return self._client.confirm_filter_replacement(
                    FILTER_REGISTER_ADDR, (FILTER_REPLACED_SUPPLY, FILTER_REPLACED_EXHAUST)
                )

        result = await self.hass.async_add_executor_job(_confirm)
        result["time"] = dt_util.now().isoformat(timespec="seconds")
        self.filter_confirm = result
        _LOGGER.warning("AirPack: filter replacement confirmation -> %s", result)
        await self.async_scan_alarms()
        await self.async_request_refresh()
        if result.get("result") != "ok":
            raise HomeAssistantError(f"Filter register did not keep its value: {result}")
        return result

    async def async_start_afc_check(self) -> dict[str, Any]:
        """Start the vendor AFC filter control procedure (0x000D = 65)."""
        data = self.data or {}
        firmware = str(data.get("firmware_version") or "")
        parts = firmware.strip().lstrip("vV").split(".")
        if len(parts) < 2 or not all(p.isdigit() for p in parts[:2]):
            raise HomeAssistantError(f"AFC check needs a known firmware version (got {firmware!r})")
        if tuple(map(int, parts[:2])) < AFC_MIN_FIRMWARE:
            raise HomeAssistantError(f"AFC check needs firmware 4.75 or later (unit has {firmware})")
        if data.get("configuration_mode") not in (0, None):
            raise HomeAssistantError(
                f"Unit is already running procedure {data.get('configuration_mode')}; wait until it ends"
            )

        def _start() -> dict[str, Any]:
            with self._io_lock:
                return self._client.start_configuration_mode(
                    CONFIGURATION_MODE_ADDR, CONFIGURATION_MODE_AFC_CHECK
                )

        result = await self.hass.async_add_executor_job(_start)
        result["started"] = dt_util.now().isoformat(timespec="seconds")
        self.afc_check = result
        _LOGGER.warning("AirPack: AFC filter check requested -> %s", result)
        if not result["write_ok"]:
            raise HomeAssistantError(f"Unit did not accept the AFC check command: {result}")
        await self.async_request_refresh()
        return result

    # ── alarm diagnostics ───────────────────────────────────────────────────

    async def async_scan_alarms(self) -> dict[str, Any] | None:
        """Read every S/E/F alarm register and publish the result."""
        if self._scan_running:
            return self.alarm_scan
        self._scan_running = True
        try:
            self.alarm_scan = await self.hass.async_add_executor_job(self._scan_alarms)
        finally:
            self._scan_running = False
        self.async_update_listeners()
        return self.alarm_scan

    def _scan_alarms(self) -> dict[str, Any]:
        started = time.monotonic()
        with self._io_lock:
            raw = self._client.scan_alarm_registers(
                ALARM_SCAN_RANGES, ALARM_SCAN_MAX_SLOW_READS, ALARM_SCAN_SLOW_READ_S
            )
        active = [
            {
                "code": alarm_code_for(address),
                "label": alarm_label_for(address),
                "address": f"0x{address:04X}",
                "value": value,
            }
            for address, value in sorted(raw["active"].items())
        ]
        result = {
            "time": dt_util.now().isoformat(timespec="seconds"),
            "active": active,
            "registers_read": raw["read"],
            "registers_missing": len(raw["missing"]),
            "aborted": raw["aborted"],
            "duration_s": round(time.monotonic() - started, 1),
        }
        if active or raw["aborted"]:
            _LOGGER.warning(
                "AirPack alarm scan: %s%s",
                ", ".join(a["label"] for a in active) or "no active alarm register",
                " (scan aborted: unit stopped answering)" if raw["aborted"] else "",
            )
        return result

    async def async_acknowledge_alarms(self) -> dict[str, Any]:
        """Acknowledge every alarm flag that a fresh scan finds active."""
        self.alarm_ack = await self.hass.async_add_executor_job(self._acknowledge_alarms)
        await self.async_scan_alarms()
        await self.async_request_refresh()
        return self.alarm_ack

    def _acknowledge_alarms(self) -> dict[str, Any]:
        with self._io_lock:
            raw = self._client.scan_alarm_registers(
                ALARM_SCAN_RANGES, ALARM_SCAN_MAX_SLOW_READS, ALARM_SCAN_SLOW_READ_S
            )
            results = {}
            for address in sorted(raw["active"]):
                outcome = self._client.acknowledge_alarm(address)
                results[alarm_code_for(address)] = outcome
                _LOGGER.warning(
                    "AirPack: acknowledge %s -> %s %s",
                    alarm_label_for(address), outcome["result"], outcome.get("attempts", ""),
                )
            flags = self._client.get_alarm_flags()
        return {
            "time": dt_util.now().isoformat(timespec="seconds"),
            "results": results or "no active alarm register found",
            "flags_after": flags,
        }

    def _fetch_all(self) -> dict:
        with self._io_lock:
            return self._fetch_all_unlocked()

    def _fetch_all_unlocked(self) -> dict:
        data: dict = {}

        # 0. System / Model
        model = self._client.get_device_name()
        if model:
            data["device_model"] = model
        
        fw = self._client.get_firmware_version()
        if fw:
            data["firmware_version"] = fw

        # 1. Temperatures
        temps = self._client.get_temperatures(include_gwc=self._has_gwc)
        data.update(temps)
        
        # Calculate efficiency: (TN1 - TZ1) / (TP - TZ1) * 100
        # TZ1 = outside_temperature
        # TN1 = supply_temperature
        # TP  = exhaust_temperature
        tz1 = data.get("outside_temperature")
        tn1 = data.get("supply_temperature")
        tp  = data.get("exhaust_temperature")
        
        if tz1 is not None and tn1 is not None and tp is not None:
            try:
                # Avoid division by zero and unrealistic values
                if tp > tz1 + 1: # Only calculate if there's a significant diff
                    efficiency = round(((tn1 - tz1) / (tp - tz1)) * 100, 1)
                    # Cap between 0 and 100
                    data["heat_recovery_efficiency"] = max(0, min(100, efficiency))
                else:
                    data["heat_recovery_efficiency"] = 0
            except Exception:
                data["heat_recovery_efficiency"] = None

        # 2. Airflow
        airflow = self._client.get_airflow()
        data.update(airflow)

        # 3. CF live flow
        cf = self._client.get_cf_flow()
        data.update(cf)

        # 4. Operating mode
        mode = self._client.get_mode()
        if mode:
            data.update(mode)

        # 5. ON/OFF
        on_off = self._client.get_on_off()
        if on_off is not None:
            data["on_off"] = on_off

        # 6. Comfort
        comfort = self._client.get_comfort()
        if comfort:
            data.update(comfort)

        # 7. Bypass
        bypass = self._client.get_bypass()
        if bypass:
            data.update(bypass)
        bypass_mode_regs = self._client.read_holding_registers(0x10EA, 1)
        if bypass_mode_regs:
            data["bypass_mode"] = bypass_mode_regs[0]
        bypass_user_regs = self._client.read_holding_registers(0x10EB, 1)
        if bypass_user_regs:
            data["bypass_user_mode"] = bypass_user_regs[0]

        # 8. GWC (optional hardware)
        if self._has_gwc:
            gwc = self._client.get_gwc()
            if gwc:
                data.update(gwc)
            gwc_settings = self._client.get_gwc_settings()
            if gwc_settings:
                data.update(gwc_settings)

        from .const import SUMMER_SCHEDULE_START, WINTER_SCHEDULE_START, SUMMER_SETTINGS_START, WINTER_SETTINGS_START
        # Automatic schedules are available independently of the optional GWC.
        summer_schedule = self._client.get_schedule(SUMMER_SCHEDULE_START)
        winter_schedule = self._client.get_schedule(WINTER_SCHEDULE_START)
        if summer_schedule is not None:
            data["summer_schedule"] = summer_schedule
        if winter_schedule is not None:
            data["winter_schedule"] = winter_schedule
        # Per-segment [AATT] settings (intensity %, supply-temp setpoint °C)
        summer_settings = self._client.get_schedule_settings(SUMMER_SETTINGS_START)
        winter_settings = self._client.get_schedule_settings(WINTER_SETTINGS_START)
        if summer_settings is not None:
            data["summer_settings"] = summer_settings
        if winter_settings is not None:
            data["winter_settings"] = winter_settings
        # Airing (Wietrzenie) start hours — one BCD [HHMM] register per season/day,
        # independent of the schedule segments (disabled = 0x2400).
        airing_starts = self._client.get_airing_start_times()
        if airing_starts:
            data.update(airing_starts)

        # 9. Special mode
        sm = self._client.get_special_mode()
        if sm is not None:
            data["special_mode"] = sm

        # 10. PWM voltages
        pwms = self._client.get_pwm_voltages()
        data.update(pwms)

        # 11. Nominal flows
        nominals = self._client.get_nominal_flows()
        data.update(nominals)

        # 12. Global alarm flags
        alarm_flags = self._client.get_alarm_flags()
        if alarm_flags:
            data.update(alarm_flags)

        # 13. Individual alarms (non-contiguous — read one by one)
        alarms = self._client.get_all_alarms(ALARM_REGISTERS)
        data.update(alarms)

        # Shared alarm registers: a value above 1 means the register is a bitfield
        # (one bit per code), not a single "some alarm of this group" flag. Logged
        # so the mapping can be settled from a real fault instead of guesswork.
        for address in ADDRESS_ALIASES:
            raw = alarms.get(f"raw_{address:04X}")
            if isinstance(raw, int) and raw > 1 and raw != self._last_shared_raw.get(address):
                _LOGGER.warning(
                    "AirPack: shared alarm register 0x%04X reads %d (binary %s) — "
                    "looks like a bitfield, please report the alarm code shown on the unit",
                    address, raw, format(raw, "b"),
                )
            if isinstance(raw, int):
                self._last_shared_raw[address] = raw

        # 14. Antifreeze
        af_regs = self._client.read_holding_registers(0x1060, 1)
        if af_regs:
            data["antifreeze_mode"] = af_regs[0]
        afs_regs = self._client.read_holding_registers(0x1066, 1)
        if afs_regs:
            data["antifreeze_stage"] = afs_regs[0]

        # 15. Filter type
        ft = self._client.get_filter_type()
        if ft is not None:
            data["filter_change"] = ft

        # 16. Coils (relay outputs)
        coil_map = {
            "coil_info": 0x000A,
            "coil_power_supply_fans": 0x000B,
            "coil_heating_cable": 0x000C,
        }
        for key, addr in coil_map.items():
            result = self._client.read_coils(addr, 1)
            if result:
                data[key] = result[0]

        # 17. Discrete inputs
        disc_map = {
            "disc_ppoz": 0x000F,
            "disc_dp_ahu_filter_overflow": 0x0012,
            "disc_ahu_filter_protection": 0x0013,
        }
        for key, addr in disc_map.items():
            result = self._client.read_discrete_inputs(addr, 1)
            if result:
                data[key] = result[0]

        # 18. Stop alarm code
        stop_regs = self._client.read_holding_registers(0x1120, 1)
        if stop_regs:
            data["stop_ahu_code"] = stop_regs[0]

        # 19. Number entity registers - airing times, delays, coefficients
        number_map = {
            "airing_panel_mode_time":   0x1089,
            "airing_switch_mode_time":  0x108A,
            "airing_switch_on_delay":   0x108B,
            "airing_switch_off_delay":  0x108C,
            "fireplace_mode_time":      0x108D,
            "airing_bathroom_coef":     0x1085,
            "airing_coef":              0x1086,
            "contamination_coef":       0x1087,
            "empty_house_coef":         0x1088,
            "fireplace_supply_coef":    0x1084,
            "bypass_coef1":             0x10EC,
            "bypass_coef2":             0x10ED,
            "fan_speed_1_coef":         0x1078,
            "fan_speed_2_coef":         0x1079,
            "fan_speed_3_coef":         0x107A,
        }
        for key, addr in number_map.items():
            regs = self._client.read_holding_registers(addr, count=1)
            if regs:
                data[key] = regs[0]

        # 20. Device datetime
        dt = self._client.get_datetime()
        if dt:
            data["device_datetime"] = dt["datetime_str"]
            data["device_time_raw"] = dt

        # 21. Diagnostic registers (filter-check schedule, special procedure,
        # filter wear). Registers a given unit does not have read as None.
        for key, addr in DIAGNOSTIC_REGISTERS.items():
            regs = self._client.read_holding_registers(addr, 1)
            if regs:
                data[key] = regs[0]

        # P.POZ is active-low: input=1 means NO alarm (circuit closed), 0 means alarm
        if "disc_ppoz" in data:
            data["disc_ppoz"] = not data["disc_ppoz"]

        return data

    def get_client(self) -> AirPackModbusClient:
        return self._client
