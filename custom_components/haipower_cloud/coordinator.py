"""DataUpdateCoordinator for HaiPower Cloud / Sandisolar integration."""
import logging
import datetime
from collections import deque
from datetime import timedelta
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, DEFAULT_SCAN_INTERVAL
from .api import AohaiApiClient, AohaiApiError, AohaiAuthError

_LOGGER = logging.getLogger(__name__)

class AohaiDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching HaiPower inverter data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AohaiApiClient,
        dsn: str,
        csn: str,
        device_name: str,
        model_name: str = "SD-PRO-EU 6.5K",
        addr: int = 1,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        config_entry = None,
    ):
        """Initialize the coordinator."""
        self.client = client
        self.dsn = dsn
        self.csn = csn
        self.device_name = device_name
        self.model_name = model_name
        self.addr = addr
        self.config_entry = config_entry
        self.platforms: list = []
        
        # History buffers for rolling averages (last 10 samples)
        self.pv_history = deque(maxlen=10)
        self.battery_history = deque(maxlen=10)
        self.grid_history = deque(maxlen=10)
        self.eps_history = deque(maxlen=10)
        self.load_history = deque(maxlen=10)

        # ETA and speed tracking
        self.last_soc = None
        self.last_soc_time = None
        self.soc_speed = 0.0
        self.last_battery_power = None
        self.power_speed = 0.0

        # Ring buffer for recent diagnostic logs (last 25 messages)
        self.recent_logs = deque(maxlen=25)
        self._add_log("HaiPower Cloud coordinator initialized.")

        super().__init__(
            hass,
            _LOGGER,
            name=f"{device_name} ({dsn})",
            update_interval=timedelta(seconds=scan_interval),
        )

    def _add_log(self, message: str) -> None:
        """Add a timestamped log entry."""
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.recent_logs.append(f"[{timestamp}] {message}")

    def get_recent_logs_formatted(self) -> str:
        """Return formatted multiline string of recent logs."""
        if not self.recent_logs:
            return "No cloud events recorded yet."
        return "\n".join(reversed(self.recent_logs))

    @staticmethod
    def _safe_float(val, default: float = 0.0) -> float:
        """Convert API telemetry value safely to float."""
        if val is None or val == "":
            return default
        try:
            return float(val)
        except (ValueError, TypeError):
            return default

    async def _async_update_data(self):
        """Fetch real-time data, detailed info, and settings from HaiPower Cloud API."""
        try:
            device_info = await self.hass.async_add_executor_job(
                self.client.get_device_info, self.dsn
            )
            params_info = await self.hass.async_add_executor_job(
                self.client.get_params_info, self.dsn
            )
            detailed_info = await self.hass.async_add_executor_job(
                self.client.get_detailed_info, self.dsn
            )

            # Guarantee dict payloads even if cloud returns null fields
            device_info = device_info if isinstance(device_info, dict) else {}
            params_info = params_info if isinstance(params_info, dict) else {}
            detailed_info = detailed_info if isinstance(detailed_info, dict) else {}
            if not isinstance(detailed_info.get("invData"), dict):
                detailed_info["invData"] = {}
            if not isinstance(detailed_info.get("invInfo"), dict):
                detailed_info["invInfo"] = {}

            # Perform real-time derived calculations
            now = datetime.datetime.now()
            sf = self._safe_float
            inv_data = detailed_info["invData"]
            inv_info = detailed_info["invInfo"]

            # 1. Power values normalized to Watts (deviceInfo flow fields & pcharge/pdischarge are in kW;
            #    invData string/phase/EPS/grid/generator fields are in W; extraACPowertogrid is in W).
            pv1_power = sf(inv_data.get("ppv1")) if inv_data.get("ppv1") is not None else sf(device_info.get("ppv1"))
            pv2_power = sf(inv_data.get("ppv2")) if inv_data.get("ppv2") is not None else sf(device_info.get("ppv2"))
            if any(inv_data.get(f"ppv{i}") is not None for i in range(1, 17)):
                pv_from_strings = sum(sf(inv_data.get(f"ppv{i}")) for i in range(1, 17))
            else:
                pv_from_strings = pv1_power + pv2_power

            if pv_from_strings > 0.0:
                pv_total = round(pv_from_strings, 1)
            else:
                # Fall back to deviceInfo kW total (ppvAll or pvPower) scaled to Watts
                pv_kw = sf(device_info.get("ppvAll")) if device_info.get("ppvAll") is not None else sf(device_info.get("pvPower"))
                pv_total = round(pv_kw * 1000.0, 1)

            # Battery charge / discharge power are in kW in both invData (3 decimals) and deviceInfo (2 decimals)
            pcharge_kw = sf(inv_data.get("pcharge")) if inv_data.get("pcharge") is not None else sf(device_info.get("pcharge"))
            pdischarge_kw = sf(inv_data.get("pdischarge")) if inv_data.get("pdischarge") is not None else sf(device_info.get("pdischarge"))
            pcharge = round(pcharge_kw * 1000.0, 1)
            pdischarge = round(pdischarge_kw * 1000.0, 1)
            net_battery_power = round(pcharge - pdischarge, 1)

            # House load power (FlowView uses plocalLoadtotal for dtc 3000/3003, otherwise loadPower; both kW in deviceInfo)
            dtc = device_info.get("dtc") or device_info.get("deviceType")
            dev_type = device_info.get("type")
            if dev_type == 3 and dtc in (3000, 3003):
                load_kw = sf(device_info.get("plocalLoadtotal"))
            else:
                load_kw = sf(device_info.get("loadPower"))
            load_power = round(load_kw * 1000.0, 1)

            # EPS active load power (invData epSActPac1..3 are in W; deviceInfo epsPower is in kW)
            if any(inv_data.get(k) is not None for k in ("epSActPac1", "epSActPac2", "epSActPac3")):
                eps_power = round(sum(abs(sf(inv_data.get(k))) for k in ("epSActPac1", "epSActPac2", "epSActPac3")), 1)
            else:
                eps_power = round(sf(device_info.get("epsPower")) * 1000.0, 1)

            # Grid active net power (positive = import from grid, negative = export to grid; W in invData, kW in deviceInfo)
            if inv_data.get("pactouserTotal") is not None or inv_data.get("pactogridtotal") is not None:
                grid_signed = round(sf(inv_data.get("pactouserTotal")) - sf(inv_data.get("pactogridtotal")), 1)
            else:
                grid_signed = round((sf(device_info.get("pactouserTotal")) - sf(device_info.get("pactogridtotal"))) * 1000.0, 1)

            # Generator active power (W in invData genAciveR/S/T, kW in deviceInfo genAcivePower)
            if any(inv_data.get(k) is not None for k in ("genAciveR", "genAciveS", "genAciveT")):
                gen_phase_r_power = round(sf(inv_data.get("genAciveR")), 1)
                gen_active_power = round(sum(sf(inv_data.get(k)) for k in ("genAciveR", "genAciveS", "genAciveT")), 1)
            else:
                gen_phase_r_power = round(sf(device_info.get("genAciveR")) * 1000.0, 1)
                gen_active_power = round(sf(device_info.get("genAcivePower")) * 1000.0, 1)

            # Max inverter output power (W in invInfo.maxInvPower, kW in paramsInfo.maxInvPower)
            if inv_info.get("maxInvPower") is not None:
                max_inverter_power = round(sf(inv_info.get("maxInvPower")), 1)
            else:
                raw_max_inv = sf(params_info.get("maxInvPower"), 6.0)
                max_inverter_power = round(raw_max_inv * 1000.0, 1) if 0 < raw_max_inv <= 100.0 else round(raw_max_inv, 1)

            # CO2 reduction total (deviceInfo co2Total is in metric tonnes -> convert to kg)
            co2_reduction_kg = round(sf(device_info.get("co2Total")) * 1000.0, 1)

            # 2. Currents & Apparent Power
            vpv1 = sf(inv_data.get("vpv1")) if inv_data.get("vpv1") is not None else sf(device_info.get("vpv1"))
            if inv_data.get("pv1Curr") is not None:
                pv1_current = round(sf(inv_data.get("pv1Curr")), 2)
            else:
                pv1_current = round(pv1_power / vpv1, 2) if vpv1 > 10.0 else 0.0

            vpv2 = sf(inv_data.get("vpv2")) if inv_data.get("vpv2") is not None else sf(device_info.get("vpv2"))
            if inv_data.get("pv2Curr") is not None:
                pv2_current = round(sf(inv_data.get("pv2Curr")), 2)
            else:
                pv2_current = round(pv2_power / vpv2, 2) if vpv2 > 10.0 else 0.0

            vac1 = sf(inv_data.get("vac1")) if inv_data.get("vac1") is not None else sf(device_info.get("vac1"))
            if inv_data.get("iac1") is not None:
                grid_current = round(sf(inv_data.get("iac1")), 2)
            else:
                grid_current = round(abs(grid_signed) / vac1, 2) if vac1 > 50.0 else 0.0

            eps_vac1 = sf(inv_data.get("epSVac1")) if inv_data.get("epSVac1") is not None else (vac1 if vac1 > 50.0 else 230.0)
            if inv_data.get("epSIac1") is not None:
                eps_current = round(sf(inv_data.get("epSIac1")), 2)
                eps_apparent_power = round(abs(eps_vac1 * eps_current), 1)
            else:
                eps_current = round(eps_power / eps_vac1, 2) if eps_vac1 > 50.0 else 0.0
                eps_apparent_power = round(eps_power * 1.05, 1)

            # 3. Moving Averages
            self.pv_history.append(pv_total)
            self.battery_history.append(net_battery_power)
            self.grid_history.append(grid_signed)
            self.eps_history.append(eps_power)
            self.load_history.append(load_power)

            avg_pv = round(sum(self.pv_history) / len(self.pv_history), 1) if self.pv_history else pv_total
            avg_bat = round(sum(self.battery_history) / len(self.battery_history), 1) if self.battery_history else net_battery_power
            avg_grid = round(sum(self.grid_history) / len(self.grid_history), 1) if self.grid_history else grid_signed
            avg_eps = round(sum(self.eps_history) / len(self.eps_history), 1) if self.eps_history else eps_power
            avg_load = round(sum(self.load_history) / len(self.load_history), 1) if self.load_history else load_power

            # 4. SOC Speed & Power Speed
            soc = sf(inv_data.get("soC")) if inv_data.get("soC") is not None else sf(device_info.get("soc"))
            if self.last_soc is not None and self.last_soc_time is not None:
                dt_h = (now - self.last_soc_time).total_seconds() / 3600.0
                if dt_h >= (10.0 / 3600.0):  # update if >= 10s elapsed
                    self.soc_speed = round((soc - self.last_soc) / dt_h, 2)
                    if self.last_battery_power is not None:
                        self.power_speed = round((net_battery_power - self.last_battery_power) / dt_h, 1)
                    self.last_soc = soc
                    self.last_soc_time = now
                    self.last_battery_power = net_battery_power
            else:
                self.last_soc = soc
                self.last_soc_time = now
                self.last_battery_power = net_battery_power

            # 5. Battery Charge ETA
            capacity_ah = sf(inv_data.get("bmSGaugeFCC"), 100.0) or 100.0
            vbat = sf(inv_data.get("vbat") if inv_data.get("vbat") is not None else device_info.get("vbat"), 51.2)
            if vbat < 10.0:
                vbat = 51.2

            eta_text = "Standby"
            if pcharge > 25.0 and soc < 99.5:
                total_wh = capacity_ah * vbat
                needed_wh = total_wh * ((100.0 - soc) / 100.0)
                hours_left = needed_wh / pcharge
                if hours_left < 24.0:
                    finish_time = now + datetime.timedelta(hours=hours_left)
                    eta_text = f"Full at {finish_time.strftime('%H:%M')} (in {int(hours_left)}h {int((hours_left % 1) * 60)}m)"
                else:
                    eta_text = "Slow Charging (>24h)"
            elif pdischarge > 25.0 and soc > 4.0:
                total_wh = capacity_ah * vbat
                available_wh = total_wh * (soc / 100.0)
                hours_left = available_wh / pdischarge
                if hours_left < 48.0:
                    eta_text = f"Discharging in {int(hours_left)}h {int((hours_left % 1) * 60)}m"
                else:
                    eta_text = "Slow Discharging (>48h)"
            elif soc >= 99.5:
                eta_text = "Full (100%)"

            calculated = {
                "pv_total_power": pv_total,
                "pv1_power": pv1_power,
                "pv2_power": pv2_power,
                "battery_charging_power": pcharge,
                "battery_discharging_power": pdischarge,
                "house_load_power": load_power,
                "eps_output_power": eps_power,
                "grid_active_power": grid_signed,
                "generator_active_power": gen_active_power,
                "generator_phase_r_power": gen_phase_r_power,
                "max_inverter_power": max_inverter_power,
                "co2_reduction_kg": co2_reduction_kg,
                "pv1_current": pv1_current,
                "pv2_current": pv2_current,
                "grid_current": grid_current,
                "eps_current": eps_current,
                "eps_apparent_power": eps_apparent_power,
                "avg_pv_power": avg_pv,
                "avg_battery_power": avg_bat,
                "avg_grid_power": avg_grid,
                "avg_eps_load": avg_eps,
                "avg_house_load": avg_load,
                "battery_charge_eta": eta_text,
                "battery_soc_speed": self.soc_speed,
                "battery_power_speed": self.power_speed,
            }

            status_str = device_info.get("status2") or "Normal"
            self._add_log(
                f"Telemetry updated: Status={status_str}, PV={pv_total}W, Load={load_power}W, Bat={soc}% ({net_battery_power}W), Grid={grid_signed}W"
            )

            return {
                "telemetry": device_info,
                "params": params_info,
                "details": detailed_info,
                "calculated": calculated,
            }
        except AohaiAuthError as err:
            self._add_log(f"Authentication error: {err}")
            raise ConfigEntryAuthFailed(f"Authentication failed for HaiPower Cloud: {err}") from err
        except AohaiApiError as err:
            self._add_log(f"Cloud communication error: {err}")
            raise UpdateFailed(f"Error communicating with HaiPower API: {err}") from err

    async def _async_execute_command(self, description: str, func, *args) -> bool:
        """Execute an inverter write command, handling auth/API errors cleanly."""
        self._add_log(f"Sending command ({description})")
        try:
            success = await self.hass.async_add_executor_job(func, *args)
        except AohaiAuthError as err:
            self._add_log(f"Authentication error during {description}: {err}")
            if self.config_entry is not None:
                self.config_entry.async_start_reauth(self.hass)
            raise
        except AohaiApiError as err:
            self._add_log(f"Cloud error during {description}: {err}")
            raise

        if success:
            self._add_log(f"Command succeeded ({description})")
            await self.async_request_refresh()
        else:
            self._add_log(f"Inverter rejected command ({description})")
        return success

    async def async_set_parameter(self, key_value_list: list[str]) -> bool:
        """Send command to update inverter parameters and refresh local state."""
        return await self._async_execute_command(
            f"parameter={key_value_list}",
            self.client.set_parameter,
            self.csn,
            self.dsn,
            self.addr,
            key_value_list,
        )

    async def async_set_register(self, register: int, value: int) -> bool:
        """Send register command to inverter (e.g. CT Calibration/Detection)."""
        return await self._async_execute_command(
            f"reg {register}={value}",
            self.client.set_one_register,
            self.csn,
            self.addr,
            register,
            value,
        )
