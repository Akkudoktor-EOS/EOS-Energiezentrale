"""Deterministic synthetic household for the documentation screenshots.

Never used for device control. A single-family house in central Germany in spring:
9.9 kWp PV, 10.24 kWh battery, air-water heat pump, one electric car on an 11 kW wallbox
and a dynamic electricity tariff. Every two-minute step satisfies the AC balance

    PV + grid import + battery discharge = house + heat pump + car + battery charge + export

(grid is positive for import and negative for export). Weather, appliances and trips come
from a seeded random generator per day, so every run produces the same values.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
import random
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Europe/Berlin')
STEP = timedelta(minutes=2)
LATITUDE = 51.0  # Central Germany; never shown in the screenshots.

PV_PEAK_W = 9900
INVERTER_W = 10000
BATTERY_WH = 10240
BATTERY_W = 5000
BATTERY_EFFICIENCY = 0.95
BATTERY_MIN, BATTERY_MAX = 10.0, 100.0
CAR_WH = 64000
CAR_EFFICIENCY = 0.9
CAR_MAX_A, CAR_MIN_A, VOLTAGE = 16, 6, 230
CAR_PV_TARGET, CAR_GRID_TARGET = 80.0, 50.0
FEED_IN_CT = 7.94
SEED = 20260423


@dataclass
class Day:
    """Weather, trips and appliance runs of one local calendar day."""
    cloud: float
    cumulus: float
    t_min: float
    t_max: float
    trip_wh: float
    home_office: bool
    washing: float | None
    dishwasher: float | None
    price_offset: float


def day_of(date):
    rng = random.Random(f'{SEED}-{date.isoformat()}')
    # The screenshot day and its neighbours are fixed for a readable forecast.
    fixed = {'2026-04-22': 0.35, '2026-04-23': 0.18, '2026-04-24': 0.72, '2026-04-25': 0.45}
    cloud = fixed.get(date.isoformat(), min(0.95, max(0.0, rng.betavariate(1.6, 1.8))))
    season = math.cos((date.timetuple().tm_yday - 196) / 365 * 2 * math.pi)  # 1 in mid July
    t_max = 13 + 9 * season + rng.uniform(-3, 3) - 4 * cloud
    t_min = t_max - 9 + 4 * cloud + rng.uniform(-1.5, 1.5)
    weekday = date.weekday()
    return Day(cloud=cloud, cumulus=rng.uniform(0.1, 0.5) if cloud < 0.6 else rng.uniform(0.0, 0.2),
               t_min=t_min, t_max=t_max,
               trip_wh=0 if weekday >= 5 and rng.random() < 0.5 else rng.uniform(7000, 15000),
               home_office=weekday == 3 or (weekday < 5 and rng.random() < 0.15),
               washing=rng.choice([9.5, 10.0, 15.5]) if rng.random() < 0.45 else None,
               dishwasher=rng.choice([20.5, 21.0, 13.0]) if rng.random() < 0.6 else None,
               price_offset=rng.uniform(-1.5, 2.5))


def hours(local):
    return local.hour + local.minute / 60 + local.second / 3600


def sun_elevation(local):
    """Solar elevation in degrees (simple declination model, solar noon about 13:20 CEST)."""
    day = local.timetuple().tm_yday
    declination = 23.44 * math.sin(math.radians(360 / 365 * (day - 81)))
    utc_hours = hours(local.astimezone(timezone.utc))
    solar_time = utc_hours + 10 / 60 + 0.7  # 10.5° E longitude
    angle = math.radians(15 * (solar_time - 12))
    lat, dec = math.radians(LATITUDE), math.radians(declination)
    return math.degrees(math.asin(math.sin(lat) * math.sin(dec) + math.cos(lat) * math.cos(dec) * math.cos(angle)))


def pv_power(local, day, expected=False):
    elevation = sun_elevation(local)
    if elevation <= 0:
        return 0.0
    clear = PV_PEAK_W * 0.84 * math.sin(math.radians(elevation)) ** 1.15
    # Passing cumulus clouds: deterministic flicker within the day, none in the forecast.
    t = hours(local)
    flicker = 0 if expected else day.cumulus * max(0.0, math.sin(t * 7.3) * math.sin(t * 3.1 + 1) + 0.2)
    share = 1 - 0.78 * day.cloud - 0.45 * flicker
    return max(0.0, min(INVERTER_W, clear * max(0.08, share)))


def temperature(local, day):
    """Daily cycle with its minimum around 3:00 and its maximum around 15:00."""
    middle, amplitude = (day.t_max + day.t_min) / 2, (day.t_max - day.t_min) / 2
    return middle + amplitude * math.cos((hours(local) - 15) / 24 * 2 * math.pi)


def price_ct(local, day):
    """Gross dynamic price in ct/kWh: exchange price plus fees, levies and VAT."""
    t = local.hour  # hourly day-ahead prices
    spot = 8.5 + day.price_offset
    spot += 5.5 * math.exp(-((t - 7.5) / 1.6) ** 2)          # morning peak
    spot += 10.0 * math.exp(-((t - 19.0) / 2.0) ** 2)        # evening peak
    spot -= 9.0 * (1 - day.cloud) * math.exp(-((t - 13.0) / 2.6) ** 2)  # solar dip
    spot -= 2.5 * math.exp(-((t - 3.0) / 2.0) ** 2)          # night valley
    if local.weekday() >= 5:
        spot -= 1.5
    return round(spot * 1.19 + 17.8, 2)


def house_power(local, day):
    t = hours(local)
    minute = local.hour * 60 + local.minute
    watts = 210 + (95 if (minute // 7) % 3 == 0 else 0)  # standby plus fridge cycles
    if 6.4 <= t < 8.1:
        watts += 380 + (1800 if 6.6 <= t < 6.7 or 7.2 <= t < 7.25 else 0)  # lights, kettle, coffee
    if 11.75 <= t < 12.55 and (day.home_office or local.weekday() >= 5):
        watts += 1500 if (minute // 4) % 3 else 600  # induction hob cycles
    if day.home_office and 8.5 <= t < 16.5:
        watts += 140  # office
    if 17.3 <= t < 22.8:
        watts += 320 + (1400 if 18.0 <= t < 18.7 and (minute // 5) % 3 else 0)
    if day.washing is not None and day.washing <= t < day.washing + 1.6:
        watts += 2050 if t < day.washing + 0.3 else 260
    if day.dishwasher is not None and day.dishwasher <= t < day.dishwasher + 1.8:
        watts += 1950 if day.dishwasher + 0.2 <= t < day.dishwasher + 0.5 or day.dishwasher + 1.3 <= t < day.dishwasher + 1.5 else 90
    return float(watts)


def heat_power(local, day):
    t = hours(local)
    outdoor = temperature(local, day)
    demand = max(0.0, 15.5 - outdoor)
    watts = 0.0
    if demand > 0:
        # Modulating space heating; night setback from 22:30 to 5:30.
        setback = 0.55 if t >= 22.5 or t < 5.5 else 1.0
        watts = min(2000.0, 150 + 62 * demand) * setback
        if (local.minute // 20) % 3 == 2 and demand < 7:
            watts = 0.0  # cycling at low load
    if 13.0 <= t < 13.75:
        watts = 1450.0  # domestic hot water, timed into the PV peak
    return watts


@dataclass
class State:
    battery_wh: float = BATTERY_WH * 0.42
    car_wh: float = CAR_WH * 0.46
    car_home: bool = True
    car_phases: int = 1
    car_grid: bool = False
    # Night grid charging of the car starts below grid_start and stops at grid_target [%].
    grid_start: float = 35.0
    grid_target: float = CAR_GRID_TARGET
    # Departure of a charge goal: grid charging then also uses dearer hours if time runs short.
    deadline: datetime | None = None


def car_home(local, day):
    if local.weekday() >= 5 or day.home_office:
        # Errands on days off between 10:00 and 12:00 when a trip happens.
        return not (day.trip_wh and local.weekday() >= 5 and 10 <= hours(local) < 12)
    return not 7.4 <= hours(local) < 17.25


def step(state, now, *, expected=False):
    """Advance the household by one step from ``now`` (UTC) and return the row."""
    local = now.astimezone(ZONE)
    day = day_of(local.date())
    tomorrow = day_of(local.date() + timedelta(days=1))
    dt = STEP.total_seconds() / 3600
    t = hours(local)
    solar = pv_power(local, day, expected)
    house = house_power(local, day)
    heat = heat_power(local, day)
    price = price_ct(local, day)

    home = car_home(local, day)
    if not state.car_home and home:
        state.car_wh = max(CAR_WH * 0.08, state.car_wh - day.trip_wh)  # energy driven while away
    state.car_home = home
    car_soc = state.car_wh / CAR_WH * 100
    battery_soc = state.battery_wh / BATTERY_WH * 100

    # Cheap night hours: grid charging of the car below 35 % and of the battery before a dull day.
    night = t >= 23 or t < 5.5
    if state.deadline is not None and now < state.deadline:
        night = night or (t < 12 and local.date() == state.deadline.astimezone(ZONE).date())
    cheap = price <= price_ct(local.replace(hour=3), day) + 0.6
    if state.deadline is not None and now < state.deadline:
        needed = (CAR_WH * state.grid_target / 100 - state.car_wh) / (3 * VOLTAGE * CAR_MAX_A * CAR_EFFICIENCY)
        cheap = cheap or (state.deadline - now).total_seconds() / 3600 <= needed + 0.5
    state.car_grid = home and night and cheap and car_soc < state.grid_target and (state.car_grid or car_soc < state.grid_start)
    car_grid = state.car_grid
    battery_grid = night and 2 <= t < 4.5 and tomorrow.cloud > 0.6 and battery_soc < 60

    surplus = solar - house - heat
    car = 0.0
    car_mode = 'IDLE'
    if home and car_grid:
        state.car_phases = 3
        amps = CAR_MAX_A
        car = 3 * VOLTAGE * amps
        car_mode = 'GRID_SUPPORT_IMPORT'
    elif home and car_soc < CAR_PV_TARGET and surplus - 300 >= VOLTAGE * CAR_MIN_A:
        available = surplus - 300
        state.car_phases = 3 if available >= 3 * VOLTAGE * CAR_MIN_A + 400 else 1
        amps = min(CAR_MAX_A, math.floor(available / (state.car_phases * VOLTAGE) * 10) / 10)
        car = state.car_phases * VOLTAGE * amps
        car_mode = 'NON_EXPORT'
    car = min(car, max(0.0, (CAR_WH * (CAR_PV_TARGET if car_mode == 'NON_EXPORT' else state.grid_target) / 100
                                  - state.car_wh) / (dt * CAR_EFFICIENCY)))
    if car < VOLTAGE * CAR_MIN_A * 0.95:
        car, car_mode = 0.0, 'IDLE'
    amps = car / (state.car_phases * VOLTAGE) if car else 0.0

    charge = discharge = 0.0
    room = (BATTERY_WH * BATTERY_MAX / 100 - state.battery_wh) / (dt * BATTERY_EFFICIENCY)
    stock = (state.battery_wh - BATTERY_WH * BATTERY_MIN / 100) * BATTERY_EFFICIENCY / dt
    rest = surplus - car
    if battery_grid:
        battery_mode = 'FORCED_CHARGE'
        charge = max(0.0, min(3000.0, room, (BATTERY_WH * 0.6 - state.battery_wh) / (dt * BATTERY_EFFICIENCY)))
    elif rest > 0:
        battery_mode = 'SELF_CONSUMPTION'
        charge = max(0.0, min(rest, BATTERY_W, room))
    else:
        # The battery does not discharge into the car while it charges from the grid.
        battery_mode = 'NON_EXPORT' if car_mode == 'GRID_SUPPORT_IMPORT' else 'SELF_CONSUMPTION'
        if battery_mode == 'SELF_CONSUMPTION':
            discharge = max(0.0, min(-rest, BATTERY_W, stock))
    grid = house + heat + car + charge - discharge - solar

    row = {'time': now.isoformat(), 'solar': round(solar, 1), 'house': house, 'heat': round(heat, 1),
           'car': round(car, 1), 'house_total': round(house + heat + car, 1),
           'battery_charge': round(charge, 1), 'battery_discharge': round(discharge, 1),
           'grid': round(grid, 1), 'price': price, 'battery_soc': round(battery_soc, 2),
           'car_soc': round(car_soc, 2), 'car_connected': home, 'car_phases': state.car_phases,
           'car_amps': round(amps, 1), 'battery_mode': battery_mode, 'car_mode': car_mode,
           'temperature': round(temperature(local, day), 1), 'cloud': day.cloud}
    state.battery_wh += charge * dt * BATTERY_EFFICIENCY - discharge * dt / BATTERY_EFFICIENCY
    state.car_wh += car * dt * CAR_EFFICIENCY
    return row


def simulate(start, end, state=None, *, expected=False):
    """Rows from ``start`` (inclusive) to ``end`` (exclusive), UTC datetimes on the step grid."""
    state = state or State()
    now = start
    while now < end:
        yield step(state, now, expected=expected)
        now += STEP


def weather_condition(cloud, raining=False):
    if raining:
        return 'rainy'
    return 'sunny' if cloud < 0.25 else 'partlycloudy' if cloud < 0.6 else 'cloudy'


def controlled_step(state, now, *, car_w, battery):
    """One step in which the real controller drives the devices.

    ``car_w`` is the power the wallbox delivers for its current command. ``battery`` is
    ``(mode, charge_limit_w, discharge_limit_w, grid_charge_w)`` of the storage entities, with
    mode 'auto', 'limits', 'block' or 'grid'. The car takes no more than it can store.
    """
    local = now.astimezone(ZONE)
    day = day_of(local.date())
    dt = STEP.total_seconds() / 3600
    solar = pv_power(local, day)
    house = house_power(local, day)
    heat = heat_power(local, day)
    home = car_home(local, day)
    if not state.car_home and home:
        state.car_wh = max(CAR_WH * 0.08, state.car_wh - day.trip_wh)
    state.car_home = home
    car_soc = state.car_wh / CAR_WH * 100
    battery_soc = state.battery_wh / BATTERY_WH * 100
    car = min(car_w, max(0.0, (CAR_WH - state.car_wh) / (dt * CAR_EFFICIENCY))) if home else 0.0

    mode, charge_limit, discharge_limit, grid_w = battery
    room = (BATTERY_WH * BATTERY_MAX / 100 - state.battery_wh) / (dt * BATTERY_EFFICIENCY)
    stock = (state.battery_wh - BATTERY_WH * BATTERY_MIN / 100) * BATTERY_EFFICIENCY / dt
    charge_cap = BATTERY_W if mode == 'auto' else min(BATTERY_W, charge_limit)
    discharge_cap = 0.0 if mode in ('block', 'grid') else BATTERY_W if mode == 'auto' else min(BATTERY_W, discharge_limit)
    rest = solar - house - heat - car
    charge = discharge = 0.0
    if mode == 'grid':
        charge = max(0.0, min(grid_w, BATTERY_W, room))
    elif rest > 0:
        charge = max(0.0, min(rest, charge_cap, room))
    else:
        discharge = max(0.0, min(-rest, discharge_cap, stock))
    grid = house + heat + car + charge - discharge - solar
    row = {'time': now.isoformat(), 'solar': round(solar, 1), 'house': house, 'heat': round(heat, 1),
           'car': round(car, 1), 'house_total': round(house + heat + car, 1),
           'battery_charge': round(charge, 1), 'battery_discharge': round(discharge, 1),
           'grid': round(grid, 1), 'price': price_ct(local, day), 'battery_soc': round(battery_soc, 2),
           'car_soc': round(car_soc, 2), 'car_connected': home,
           'temperature': round(temperature(local, day), 1), 'cloud': day.cloud}
    state.battery_wh += charge * dt * BATTERY_EFFICIENCY - discharge * dt / BATTERY_EFFICIENCY
    state.car_wh += car * dt * CAR_EFFICIENCY
    return row
