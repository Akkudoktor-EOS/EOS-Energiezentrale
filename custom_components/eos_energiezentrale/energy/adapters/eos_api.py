"""EOS REST API client."""
from datetime import timedelta
from math import ceil
from http.client import HTTPException
import logging
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re

from ..eos.battery_profile import (
    accounting_values, confirmed, limits_patch, matches, profiled, updated_collection,
)
from ..eos.efficiency_curves import CurveError, battery_curves, inverter_curves
from ..eos.profile_maps import device_rows
from ..eos.vehicle_values import completion, missing_values, vehicle_values
from ..sdk.failures import BatteryMissing, BackendError, SolutionStartUnknown
from ..sdk.http import base_url, configuration_lock, request, set_backend_timeout
from ..sdk.values import instant, number
from .goal_records import GoalRecords
from .native_forecast import ALGORITHM, FORECAST_HOURS, OUTLOOK, OUTLOOK_HOLD, frame
from .native_forecast import plan_value as native_plan_value

_LOGGER = logging.getLogger(__name__)


def constant_value(schedule):
    """The value of an EOS setting that holds at any time, or None: a number or one window over the whole day."""
    if not isinstance(schedule, dict):
        return number(schedule)
    windows = schedule.get('windows')
    if not isinstance(windows, list) or len(windows) != 1 or not isinstance(windows[0], dict):
        return None
    window = windows[0]
    if (window.get("start_time") in {"00:00", "00:00:00", "00:00:00.000000"}
            and window.get("duration") in {"1 day", "24 hours", "PT24H", "P1D"}
            and all(window.get(key) is None for key in ("end_time", "day_of_week", "date", "month", "locale"))):
        return number(window.get("value"))
    return None


def feedin_fee(configuration, key):
    """A fee EOS deducts from the feed-in tariff (``elecfee``); None if it is not the same at any time."""
    fees = configuration.get('elecfee')
    fixed = fees.get('elecfeefixed') if isinstance(fees, dict) and fees.get('provider') == 'ElecFeeFixed' else None
    schedule = fixed.get(key) if isinstance(fixed, dict) else None
    windows = schedule.get('windows') if isinstance(schedule, dict) else [{'value': schedule}]
    if not any(isinstance(window, dict) and number(window.get('value')) for window in windows or []):
        return 0.
    return constant_value(schedule)


def device_row(collection, device):
    """Profile and known values of one EOS device, whatever its name in EOS is."""
    return next(iter(device_rows({collection: {'device': device}})), None)


def configured_vehicles(configuration):
    """The EOS vehicle mapping, or None for a configuration without one."""
    devices = configuration.get('devices') if isinstance(configuration, dict) else None
    return devices.get('electric_vehicles') if isinstance(devices, dict) else None


# Computed by EOS in its answers, not accepted as configuration.
APPLIANCE_OUTPUTS = frozenset({'measurement_keys', 'effective_num_cycles'})


def appliances_match(current, owned, desired):
    """EOS holds exactly the desired runs of this integration."""
    def same(actual, wanted, key):
        return instant(actual) == instant(wanted) if key.endswith('_datetime') else actual == wanted
    return (not (set(owned) - desired.keys()) & current.keys()
            and all(name in current and all(same(current[name].get(key), value, key) for key, value in row.items())
                    for name, row in desired.items()))


# EOS answers late while it optimizes, especially on a busy Home Assistant host.
EOS_TIMEOUT_S = 10
EOS_TIMEOUT_RANGE_S = (3, 60)


def eos_timeout(value):
    """Validated EOS socket inactivity timeout in seconds."""
    if isinstance(value, bool) or number(value) is None or not EOS_TIMEOUT_RANGE_S[0] <= value <= EOS_TIMEOUT_RANGE_S[1]:
        raise ValueError("Invalid EOS timeout")
    return float(value)


# The EOS timezone only changes with its configuration; the forecast reuses it this long.
TIMEZONE_MAX_AGE_S = 3600


# Solution warnings of EOS for a device it planned as 0 % because no state of charge reached it.
SOC_MISSING = frozenset({'battery_soc_missing', 'vehicle_soc_missing'})


def devices_without_soc(solution):
    """The devices an EOS solution names as planned without a state of charge, sorted."""
    found = set()
    warnings = solution.get('warnings') if isinstance(solution, dict) else None
    for warning in warnings if isinstance(warnings, list) else ():
        if isinstance(warning, dict) and warning.get('code') in SOC_MISSING:
            devices = warning.get('devices')
            found.update(name for name in (devices if isinstance(devices, list) else ()) if isinstance(name, str))
    return sorted(found)


# EOS profile names as written by the setup wizard (eos_setup.NAME).
PROFILE_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')

class EOS:
    def __init__(self, url, timeout=None, external=False, vehicle_goals=False, goal_records=None):
        """``timeout`` applies to every request to this EOS peer; validation passes none.

        ``external``: the configuration of this EOS is not ours, so the writes below are refused;
        ``vehicle_goals`` still allows the vehicle goal and measured values. ``goal_records`` keeps which goals were sent."""
        self.url = base_url(url)
        self.external = external
        self.vehicle_goals = vehicle_goals
        self.goal_records = GoalRecords() if goal_records is None else goal_records
        self._configuration_lock = configuration_lock(self.url)
        if timeout is not None:
            set_backend_timeout(self.url, eos_timeout(timeout))
        # (zone or None, monotonic time read) of general.timezone; see timezone().
        self._timezone = None
        # The last native answer and whether its outlook is final; a new run has another id.
        self._native = None
        self._outlook_final = False
        # (plan id, devices EOS planned without a state of charge) of the last plan checked.
        self._soc_check = (None, [])

    def writable(self):
        """Refuse a write to an EOS that another tool feeds (callers skip before; this is the safety net)."""
        if self.external:
            raise BackendError('EOS is planned externally', reason='eos_external_planning')

    def goal_writable(self):
        """The vehicle goal and measured values may be allowed although the configuration is kept."""
        if not self.vehicle_goals:
            self.writable()

    def plan(self):
        """The latest plan. ``soc_missing`` lists the devices EOS planned without a state of charge.

        Only the solution of the same run names them, so every new plan is read together with it.
        Without that answer the new plan counts as not read yet, like a failed request for the plan.
        """
        url = self.url + "/v1/energy-management/plan"
        # A run that ends between the two requests leaves answers of different runs: read again once.
        for _ in range(2):
            plan = request(url)
            identity = plan.get('id') if isinstance(plan, dict) else None
            if not identity:
                return plan
            if identity != self._soc_check[0]:
                try:
                    solution = request(self.url + '/v1/energy-management/optimization/solution/' + ALGORITHM)
                except HTTPError as error:
                    if error.code not in (404, 422):
                        raise
                    solution = None  # GENETIC or an older EOS: nothing names the devices
                planned = solution.get('energy_management_plan_id') if isinstance(solution, dict) else None
                if planned and planned != identity:
                    continue
                self._soc_check = (identity, devices_without_soc(solution) if planned else [])
            missing = self._soc_check[1]
            return {**plan, 'soc_missing': missing} if missing else plan
        raise ValueError('EOS plan and solution belong to different runs')

    def solution(self):
        """The latest optimization result: native from OHMRAKEL42, otherwise the GENETIC format."""
        native = self._native_solution()
        return native if native is not None else self._genetic_solution()

    def _native_solution(self):
        """Figures and curves of the latest OHMRAKEL42 run; None for an EOS without this optimizer.

        EOS refuses the GENETIC format for several batteries or vehicles and for a partial
        discharge limit (HTTP 409); the native answers have no such limits.
        """
        base = self.url + "/v1/energy-management/optimization/solution"
        # A run that ends between the two requests leaves answers of different runs: read again once.
        for _ in range(2):
            try:
                native = request(base + "/" + ALGORITHM)
            except HTTPError as error:
                # 422: unknown algorithm; 404: unknown path or no run yet, which GENETIC then reports.
                if error.code in (404, 422):
                    self._native = None
                    return None
                raise
            if not isinstance(native, dict) or native.get("algorithm") != ALGORITHM:
                raise ValueError("Invalid native EOS solution")
            identity = native.get("optimization_solution_id")
            if not identity:
                raise ValueError("Native EOS solution has no run id")
            if self._native is None or self._native["native"].get("optimization_solution_id") != identity:
                general = request(base)
                if not isinstance(general, dict) or general.get("id") != identity:
                    continue
                # Never keep an incomplete answer: it would hide the plan until the next run.
                if instant(native.get("start_datetime")) not in frame(general, "solution"):
                    raise ValueError("EOS solution does not cover its start")
                self._native = {"algorithm": ALGORITHM, "native": native, "solution": general.get("solution"),
                                "prediction": general.get("prediction"), "valid_until": general.get("valid_until"),
                                "outlook": {}}
                self._outlook_final = False
            if not self._outlook_final:
                outlook, self._outlook_final = self._outlook(instant(self._native["valid_until"]))
                self._native = {**self._native, "outlook": outlook}
            return self._native
        raise SolutionStartUnknown("EOS solution and run do not match")

    def _outlook(self, start):
        """Raw predictions after the planned slots, and whether another attempt is pointless.

        The resampled EOS frames repeat the last value without end; raw points show what is known.
        """
        if start is None:
            return {}, True
        outlook = {}
        for key in OUTLOOK:
            query = urlencode({'key': key, 'processing': 'raw', 'start_datetime': (start - OUTLOOK_HOLD).isoformat(),
                               'end_datetime': (start + timedelta(hours=FORECAST_HOURS)).isoformat()})
            try:
                outlook[key] = request(self.url + '/v1/prediction/series?' + query)
            except (OSError, ValueError, HTTPException) as error:
                _LOGGER.debug('EOS prediction after the plan is unavailable: %s', type(error).__name__)
                if isinstance(error, HTTPError) and error.code in (400, 404, 422):
                    continue  # EOS does not have this prediction; asking again would not change that.
                # The planned slots stay usable. EOS is busy or away: the next poll tries again.
                return outlook, False
        return outlook, True

    def _genetic_solution(self):
        solution = request(self.url + "/v1/energy-management/optimization/solution/GENETIC")
        # EOS 0.4.0rc4 answers without a start; its energy management start is slot 0 of the run.
        if (isinstance(solution, dict) and solution.get("start_solution_datetime") is None
                and "first_slot_fraction" in solution):
            health = self.health()
            management = health.get("energy-management") if isinstance(health, dict) else None
            start = instant(management.get("start_datetime")) if isinstance(management, dict) else None
            if start is None:
                raise SolutionStartUnknown("EOS solution start is unknown")
            # start_hour is the hour in the timezone configured in EOS; the health start may
            # arrive in UTC (Z). Without a usable timezone, the start's own offset applies.
            zone = self.timezone()
            if (start.astimezone(zone) if zone is not None else start).hour != solution.get("start_hour"):
                raise SolutionStartUnknown("EOS solution start is unknown")
            solution = {**solution, "start_solution_datetime": start.isoformat(),
                        # The forecast inputs start at midnight of this zone, see history.forecast_offset.
                        "start_timezone": zone.key if zone is not None else None}
        return solution

    def health(self):
        return request(self.url + '/v1/health')

    def forecast_overview(self, past_days=7, future_days=3):
        """The forecasts, measurements and plans EOS prepared for the forecast page; None for an EOS without it."""
        query = urlencode({'past_days': past_days, 'future_days': future_days})
        try:
            return request(self.url + '/v1/prediction/overview?' + query)
        except HTTPError as error:
            # 404: an EOS that predates the endpoint; asking again would not change that.
            if error.code in (404, 405):
                return None
            raise

    def plan_value(self):
        """The terminal value and the parts of the objective of the latest OHMRAKEL42 run; None without them.

        An EOS without this optimizer (404, 422) or without a run yet has none, and neither has a plan without
        a battery as far as the terminal value is concerned. Read errors are raised.
        """
        try:
            native = request(self.url + '/v1/energy-management/optimization/solution/' + ALGORITHM)
        except HTTPError as error:
            if error.code in (404, 422):
                return None
            raise
        return native_plan_value(native)

    def timezone(self):
        """The timezone configured in EOS (general.timezone), or None if missing or unknown.

        It is read again after TIMEZONE_MAX_AGE_S. A failed read is raised, not cached.
        """
        cached = self._timezone
        if cached is not None and monotonic() - cached[1] < TIMEZONE_MAX_AGE_S:
            return cached[0]
        configuration = request(self.url + "/v1/config")
        general = configuration.get("general") if isinstance(configuration, dict) else None
        name = general.get("timezone") if isinstance(general, dict) else None
        try:
            zone = ZoneInfo(name) if isinstance(name, str) and name else None
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
        self._timezone = (zone, monotonic())
        return zone

    def pv_planes(self):
        """``[(name, peak power in kWp, power of the inverter in kW or None, tilt, azimuth)]`` of the parts of the PV
        system entered in EOS. Tilt and azimuth (0 = north, 180 = south) in degrees, both None when EOS lacks one of them
        or the surface follows the sun."""
        configuration = request(self.url + "/v1/config")
        pv = configuration.get("pvforecast") if isinstance(configuration, dict) else None
        rows = pv.get("planes") if isinstance(pv, dict) else None
        planes = []
        for row in rows if isinstance(rows, list) else ():
            power = number(row.get("peakpower")) if isinstance(row, dict) else None
            if power is not None and power > 0:
                name, limit = row.get("name"), number(row.get("inverter_paco"))
                tilt, azimuth = number(row.get("surface_tilt")), number(row.get("surface_azimuth"))
                # A surface that follows the sun, or whose angles EOS works out, has no direction of its own.
                moving = number(row.get("trackingtype")) not in (None, 0) \
                    or row.get("optimalangles") is True or row.get("optimal_surface_tilt") is True
                if moving or tilt is None or azimuth is None:
                    tilt = azimuth = None
                planes.append((name if isinstance(name, str) else "", power,
                               limit / 1000 if limit is not None and limit > 0 else None, tilt, azimuth))
        return planes

    def electricity_prices(self, now, until=None):
        """Raw prediction slots, with EOS fees applied; independent of optimization readiness.

        ``until`` extends the default three hours, at most to 48 hours.
        """
        from ..eos.prices import price_intervals
        end = now + timedelta(hours=3)
        if until is not None:
            end = min(max(until, end), now + timedelta(hours=48))
        query = urlencode({'key': 'elecprice_marketprice_wh', 'processing': 'raw', 'dropna': 'false',
                           'start_datetime': (now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)).isoformat(),
                           'end_datetime': end.isoformat()})
        return price_intervals(request(self.url + '/v1/prediction/series?' + query), now)

    def feedin_accounting(self, now):
        configuration = request(self.url + "/v1/config")
        tariff = configuration.get("feedintariff", {})
        if tariff.get("provider") == "FeedInTariffFixed":
            value = constant_value(tariff.get("feedintarifffixed", {}).get("feed_in_tariff_amt_kwh"))
            percent, amount = (feedin_fee(configuration, key) for key in ("feedin_percent_amt", "feedin_amt_kwh"))
            if None not in (value, percent, amount):
                # EOS deducts its feed-in fees the same way; the series below already contains them.
                value = value*(100-percent)/100-amount
                if -10 <= value <= 10:
                    return {"constant_ct": value*100}
        # EOS prediction values use currency/Wh; preserve sign and interval bounds.
        # Missing values arrive as null: they end the interval before them.
        query = urlencode({"key":"feed_in_tariff_wh", "processing":"raw", "dropna":"false", "start_datetime":(now-timedelta(hours=1)).isoformat(),
                           "end_datetime":(now+timedelta(hours=24)).isoformat()})
        response = request(self.url + "/v1/prediction/series?" + query)
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            raise ValueError("Feed-in tariff is not ready")
        # A null is a known gap; an unreadable value is no answer about its interval.
        points = sorted(((instant(stamp),None if value is None else number(value),value is None)
                         for stamp,value in data.items() if instant(stamp) is not None), key=lambda point: point[0])
        # A price holds for one step of the series, at most an hour; it never fills a gap.
        steps = [following[0]-point[0] for point,following in zip(points,points[1:]) if following[0]>point[0]]
        cadence = min([timedelta(hours=1),*steps])
        rows = []
        gap = False
        for index,(stamp,value,missing) in enumerate(points):
            end = (min(stamp+cadence,points[index+1][0]) if index+1<len(points)
                   else stamp+min(cadence,timedelta(minutes=15)))
            if value is None:
                # EOS reports no price now: the series answers, the current price is unknown.
                gap = gap or (missing and stamp<=now<end)
                continue
            price = value*100000
            if -1000 <= price <= 1000 and end>stamp:
                rows.append({"time":stamp.isoformat(),"end":end.isoformat(),"price_ct":price})
        if not gap and not any(instant(row["time"])<=now<instant(row["end"]) for row in rows):
            raise ValueError("No current feed-in tariff")
        return {"series":rows}

    def sells_at_market_price(self, now):
        """Whether the exchange pays the feed-in: EOS reports direct marketing, or a feed-in price of a market source
        that changes over the day."""
        configuration = request(self.url + "/v1/config")
        tariff = configuration.get("feedintariff") if isinstance(configuration, dict) else None
        if not isinstance(tariff, dict):
            return False
        if tariff.get("direct_marketing_enabled") is True:
            return True
        if tariff.get("provider") in (None, "FeedInTariffFixed"):
            return False
        prices = [row["price_ct"] for row in self.feedin_accounting(now).get("series", ())]
        return bool(prices) and max(prices) - min(prices) > .1

    def battery_accounting(self, resource):
        configuration = request(self.url + "/v1/config")
        battery = (configuration.get("devices", {}).get("batteries") or {}).get(resource)
        if not isinstance(battery, dict):
            raise BatteryMissing("Stationary battery configuration missing")
        values = accounting_values(battery)
        values["curves"], values["curves_reason"] = self.efficiency_curves(configuration, resource, battery)
        return values

    def profile(self, kind, name):
        if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
            raise CurveError("Invalid profile name")
        return request(self.url + "/v1/profile/" + kind + "/" + quote(name, safe=""))

    def efficiency_curves(self, configuration, resource, battery):
        """Battery and assigned inverter efficiency curves, or None and a fixed reason.

        Without curves the accounting keeps the constant effective efficiencies.
        """
        if not profiled(battery) or not isinstance(battery.get("battery_profile"), str):
            return None, "no_battery_profile"
        try:
            curves = {"battery": battery_curves(self.profile("battery", battery["battery_profile"]),
                                                device_row("batteries", battery)), "inverter": None}
        except HTTPError as error:
            return None, "profile_api_missing" if error.code == 404 else "battery_profile_unavailable"
        except CurveError:
            return None, "battery_profile_invalid"
        inverters = configuration.get("devices", {}).get("inverters") or {}
        inverter = next((row for row in inverters.values() if isinstance(row, dict) and row.get("battery_id") == resource), None)
        if inverter is None or not isinstance(inverter.get("inverter_profile"), str):
            return curves, "inverter_unassigned"
        try:
            profile = self.profile("inverter", inverter["inverter_profile"])
            nominal = inverter.get("effective_nominal_power_w")
            if nominal is None and isinstance(profile, dict):
                nominal = profile.get("nominal_power_w")
            curves["inverter"] = inverter_curves(profile, nominal, device_row("inverters", inverter))
        except HTTPError:
            return curves, "inverter_profile_unavailable"
        except CurveError:
            return curves, "inverter_profile_invalid"
        return curves, None

    def measurement_keys(self):
        """Keys the EOS measurement store accepts; None for an EOS without measurement API."""
        try:
            keys = request(self.url + '/v1/measurement/keys')
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ValueError('Invalid EOS measurement keys')
        return frozenset(keys)

    def put_measurements(self, values, when):
        """Store measured values of one time in one call (EOS: PUT /v1/measurement/dataframe).

        EOS leaves out a key it does not know without a word, so the caller checks ``measurement_keys``.
        """
        self.goal_writable()
        if (not values or when.utcoffset() is None
                or not all(isinstance(key, str) and number(value) is not None for key, value in values.items())):
            raise ValueError('Invalid EOS measurement')
        payload = {'data': {when.isoformat(): {key: float(value) for key, value in values.items()}},
                   'dtypes': {}, 'tz': 'UTC', 'datetime_columns': []}
        request(self.url + '/v1/measurement/dataframe', method='PUT', payload=payload, discard=True)

    def set_battery_limits(self, resource, minimum, maximum, capacity_wh=None, charge_w=None, discharge_w=None):
        self.writable()
        if (type(minimum) is not int or type(maximum) is not int
                or not 0 <= minimum < maximum <= 100):
            raise ValueError("Invalid stationary battery SoC limits")
        if capacity_wh is not None and (not isinstance(capacity_wh,(int,float))
                                       or number(capacity_wh) is None or not 100<=capacity_wh<=1000000):
            raise ValueError('Invalid stationary battery capacity')
        for power in (charge_w,discharge_w):
            if power is not None and (not isinstance(power,(float,int)) or number(power) is None or not 0<=power<=1000000):
                raise ValueError('Invalid stationary battery power limit')
        with self._configuration_lock:
            self._set_battery_limits(resource, minimum, maximum, capacity_wh, charge_w, discharge_w)

    def _set_battery_limits(self, resource, minimum, maximum, capacity_wh=None, charge_w=None, discharge_w=None):
        configuration = request(self.url + "/v1/config")
        batteries = configuration.get("devices", {}).get("batteries")
        if (not isinstance(batteries, dict) or resource not in batteries
                or not isinstance(batteries[resource], dict)):
            raise BackendError("Configured stationary battery is missing in EOS", reason='resource_missing')
        desired = {"min_soc_percentage": minimum, "max_soc_percentage": maximum}
        if capacity_wh is not None:
            desired['capacity_wh']=capacity_wh
        if charge_w is not None: desired['max_charge_power_w']=charge_w
        if discharge_w is not None: desired['max_discharge_power_w']=discharge_w
        desired=limits_patch(batteries[resource],desired)
        if matches(batteries[resource],desired):
            confirmed(batteries[resource],desired)
            return
        updated = updated_collection(batteries,resource,desired)
        # Updating the collection avoids EOS versions rejecting a raw leaf dict.
        request(self.url + "/v1/config/devices/batteries", method="PUT", payload=updated)
        returned = request(self.url + "/v1/config").get("devices", {}).get("batteries", {}).get(resource)
        confirmed(returned,desired)

    def set_vehicle_charging_limits(self, resource, maximum, minimum, rates, active, capacity_wh=None):
        """EOS requires positive maximum power; disable an absent EV via rates.

        ``capacity_wh`` follows the vehicle connected to the wallbox where several
        vehicles share wallboxes; otherwise the configured EOS capacity stays.
        Schema: devices/settings/batterysettings.py in Akkudoktor-EOS/EOS.
        """
        self.writable()
        if capacity_wh is not None and (isinstance(capacity_wh, bool) or number(capacity_wh) is None
                                        or not 100 <= capacity_wh <= 1000000):
            raise ValueError('Invalid vehicle capacity')
        if (type(active) is not bool or not isinstance(rates, (tuple,list)) or not rates
                or (active and (maximum is None or minimum is None))
                or any(isinstance(rate,bool) or number(rate) is None or not 0<=rate<=1 for rate in rates)
                or (maximum is not None and (number(maximum) is None or not 0<maximum<=25000))
                or (minimum is not None and (number(minimum) is None or maximum is None or not 0<minimum<=maximum))):
            raise ValueError('Invalid vehicle charging limits')
        with self._configuration_lock:
            configuration = request(self.url + '/v1/config')
            vehicles = configured_vehicles(configuration)
            if not isinstance(vehicles,dict) or not isinstance(vehicles.get(resource),dict):
                raise BackendError('Configured vehicle is missing in EOS', reason='resource_missing')
            desired = {'charge_rates':list(rates) if active else [0.]}
            if capacity_wh is not None: desired['capacity_wh']=capacity_wh
            if maximum is not None: desired['max_charge_power_w']=maximum
            if minimum is not None: desired['min_charge_power_w']=minimum
            current = vehicles[resource]
            if not active:
                desired.update(min_soc_percentage=0,max_soc_percentage=100 if profiled(current) else 0,
                               min_soc_deadline_datetime=None,min_soc_max_duration_h=None)
            elif (isinstance(current.get('charge_rates'), list) and not any(current['charge_rates'])
                  and not current.get('min_soc_percentage') and current.get('min_soc_deadline_datetime') is None
                  and current.get('max_soc_percentage') == 100):
                # Released without a goal: the range of an absent vehicle would allow charging to
                # 100 %, also when the goal was cleared before this release.
                desired['max_soc_percentage'] = self._cleared_maximum({**current, 'charge_rates': list(rates)})
            if 'max_soc_percentage' in desired:
                # Also without a goal the vehicle has a limit of ours that has to go with this mode.
                self.goal_records.put(self.url, resource, {'kept': None, 'written': []})
            desired=limits_patch(vehicles[resource],desired)
            if matches(vehicles[resource],desired):
                confirmed(vehicles[resource],desired)
                return
            updated = updated_collection(vehicles,resource,desired)
            request(self.url + '/v1/config/devices/electric_vehicles',method='PUT',payload=updated)
            returned = request(self.url + '/v1/config').get('devices',{}).get('electric_vehicles',{}).get(resource)
            confirmed(returned,desired)

    def set_home_appliances(self, owned, desired):
        """Write the appliance runs of this integration and remove its finished ones.

        ``owned`` are the device ids this integration created; appliances configured in EOS by
        others stay untouched. Schema: devices/settings/homeappliancesettings.py in Akkudoktor-EOS/EOS.
        """
        self.writable()
        with self._configuration_lock:
            devices = request(self.url + '/v1/config').get('devices')
            if not isinstance(devices, dict) or 'home_appliances' not in devices:
                raise BackendError('EOS without home appliances', reason='appliances_unsupported')
            current = devices['home_appliances'] or {}
            if not isinstance(current, dict) or not all(isinstance(row, dict) for row in current.values()):
                raise ValueError('Invalid EOS appliance collection')
            foreign = {name: {key: value for key, value in row.items() if key not in APPLIANCE_OUTPUTS}
                       for name, row in current.items() if name not in owned and name not in desired}
            updated, limit = {**foreign, **desired}, devices.get('max_home_appliances')
            raise_limit = bool(desired) and type(limit) is int and limit < len(updated)
            if appliances_match(current, owned, desired) and not raise_limit:
                return
            if raise_limit:
                # With more appliances than this limit EOS refuses the whole plan, also for the storage.
                request(self.url + '/v1/config/devices/max_home_appliances', method='PUT', payload=len(updated))
            request(self.url + '/v1/config/devices/home_appliances', method='PUT', payload=updated)
            returned = request(self.url + '/v1/config').get('devices', {})
            limit = returned.get('max_home_appliances')
            if (not appliances_match(returned.get('home_appliances') or {}, owned, desired)
                    or desired and type(limit) is int and limit < len(updated)):
                raise BackendError('EOS did not confirm the appliances', reason='settings_unconfirmed')

    def _vehicle(self, resource):
        vehicles = configured_vehicles(request(self.url + '/v1/config'))
        if vehicles is not None and not isinstance(vehicles, dict):
            raise BackendError('EOS vehicles have an unknown format', reason='setup_unsupported')
        return (vehicles or {}).get(resource)

    def vehicle_values(self, resource):
        """Charging values EOS has for a vehicle (read only); None marks a missing one."""
        return vehicle_values(self._vehicle(resource))

    def complete_vehicle(self, resource, values):
        """Add the values EOS lacks for a vehicle, after the user agreed; present ones are never changed.

        The configuration is saved, so the values outlast a restart of EOS. Returns what EOS has then."""
        self.goal_writable()
        with self._configuration_lock:
            patch = completion(self._vehicle(resource), resource, values)
            if patch:
                try:
                    request(self.url + '/v1/config', method='PUT',
                            payload={'devices': {'electric_vehicles': {resource: patch}}})
                except HTTPError as error:
                    if error.code >= 500:
                        raise
                    raise BackendError('EOS rejected the vehicle values', reason='invalid_type',
                                       fields=missing_values({})) from error
            returned = self._vehicle(resource)
            if patch:
                confirmed(returned, patch)
            result = vehicle_values(returned)
            if missing_values(result):
                raise BackendError('EOS vehicle is still incomplete', reason='vehicle_values_missing',
                                   fields=missing_values(result))
            # Also without a change: an earlier try may have ended before saving.
            try:
                request(self.url + '/v1/config/file', method='PUT')
            except OSError as error:
                raise BackendError('EOS did not save its configuration', reason='setup_save_failed') from error
        return result

    def set_vehicle_goal(self, resource, target, departure):
        self.goal_writable()
        with self._configuration_lock:
            self._set_vehicle_goal(resource, target, departure)

    def release_vehicle_goal(self, resource):
        """Take a goal of ours out of EOS before the vehicle is no longer planned from here.

        Returns False when none was sent: what EOS has then belongs to somebody else."""
        self.goal_writable()
        with self._configuration_lock:
            if self.goal_records.get(self.url, resource) is None:
                return False
            try:
                self._set_vehicle_goal(resource, 0, None, release=True)
            except BackendError as error:
                if error.reason != 'resource_missing':
                    raise
                self.goal_records.put(self.url, resource, None)  # Gone together with the vehicle.
        return True

    def release_vehicle_goals(self, keep=()):
        """Take the goals of ours out of EOS, also those of vehicles removed here since; ``keep`` stay.

        Returns ``{resource: error}`` of those that are still there."""
        self.goal_writable()
        failed = {}
        with self._configuration_lock:
            for resource in self.goal_records.names(self.url):
                if resource not in keep:
                    try:
                        self.release_vehicle_goal(resource)
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        failed[resource] = error
        return failed

    def address_changed(self, url):
        """This EOS answers at ``url`` from now on: what was sent to it is remembered there."""
        with self._configuration_lock:
            self.goal_records.move(self.url, base_url(url))

    def _cleared_maximum(self, vehicle):
        """Highest SoC [%] without a goal: no charging, but never an empty SoC range.

        EOS refuses to plan when a maximum lies below the technical minimum of the profile.
        """
        if not profiled(vehicle) or not isinstance(vehicle.get("battery_profile"), str):
            return 0
        rates = vehicle.get("charge_rates")
        if rates is not None and not any(rates):
            return 100  # Already disabled by its rates, see set_vehicle_charging_limits.
        try:
            profile = self.profile("battery", vehicle["battery_profile"])
        except CurveError:
            return 0
        except HTTPError as error:
            if error.code == 404:
                return 0
            raise
        technical = number(profile.get("technical_min_soc_percent")) if isinstance(profile, dict) else None
        return ceil(technical) if technical is not None and 0 < technical < 100 else 0

    def _kept_maximum(self, resource, vehicle):
        """The highest SoC [%] EOS had before a higher goal raised it; None when it has none."""
        current = number(vehicle.get("max_soc_percentage"))
        entry = self.goal_records.get(self.url, resource) or {}
        original = number(entry.get('kept'))
        return original if original is not None and current in entry.get('written', ()) else current

    def _set_vehicle_goal(self, resource, target, departure, release=False):
        configuration = request(self.url + "/v1/config")
        vehicles = configured_vehicles(configuration)
        if not isinstance(vehicles, dict) or not isinstance(vehicles.get(resource), dict):
            raise BackendError("Fahrzeug fehlt in EOS", reason='resource_missing')
        current = vehicles[resource]
        if self.external:
            # The limit is part of the configuration that is kept; only a goal above it needs more.
            kept = self._kept_maximum(resource, current)
            maximum = max(kept, target) if kept is not None else current.get("max_soc_percentage")
        else:
            # Released, EOS may plan the vehicle again; without a goal it stays out of the plan.
            kept, maximum = None, 100 if release else target or self._cleared_maximum(current)
        desired = {"min_soc_percentage": target, "max_soc_percentage": maximum,
                   "min_soc_deadline_datetime": departure.isoformat() if departure else None}
        if departure is None:
            desired["min_soc_max_duration_h"] = None
        # Without a goal nothing of ours is left in a kept configuration; otherwise the limit still is.
        ours = None if release or self.external and not target else {'kept': kept, 'written': [maximum] if self.external else []}
        if all(current.get(key) == value for key, value in desired.items()):
            self.goal_records.put(self.url, resource, ours)
            return
        if ours is not None:
            # Until EOS confirms, it may still have the former value, which is then ours as well.
            before = current.get("max_soc_percentage")
            pending = [before, maximum] if self.external and before not in (kept, maximum) else ours['written']
            self.goal_records.put(self.url, resource, {**ours, 'written': pending})
        updated = updated_collection(vehicles,resource,desired)
        request(self.url + "/v1/config/devices/electric_vehicles", method="PUT", payload=updated)
        confirmed = request(self.url + "/v1/config")["devices"]["electric_vehicles"][resource]
        if (confirmed.get("min_soc_percentage") != target or confirmed.get("max_soc_percentage") != maximum
                or instant(confirmed.get("min_soc_deadline_datetime")) != departure
                or (departure is None and confirmed.get("min_soc_max_duration_h") is not None)):
            raise BackendError("EOS hat das Ladeziel nicht bestätigt", reason='goal_unconfirmed', fields=desired.keys())
        self.goal_records.put(self.url, resource, ours)
