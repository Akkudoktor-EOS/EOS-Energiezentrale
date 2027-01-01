"""What the calculation needs from an installation, worked out from what Home Assistant and EOS know. No I/O."""
from datetime import timedelta

from ..sdk.values import number
from . import year as y
from .collect import FLOWS, MEASURED_SHARE, MIN_DAYS, local_days, priced
from .planner import Battery

# Sources of one kind of the energy dashboard that are added up.
MAX_SOURCES = 10
# Findings of the plant check: a solar meter also counted a storage, so its yield holds what the storage gave back.
STORAGE_IN_YIELD = ('storage_in_yield', 'storage_on_meter')
# A feed-in price that varies less than this in ct/kWh is a fixed one.
STEADY_CT = .1
# A roof feeds everything into the grid when it yielded at least this many kWh and the house took less than this share of
# what it could have taken straight from the roof.
FULL_FEED_KWH, FULL_FEED_SHARE = 500., .2
# The mean of the own prices counts from this many recorded hours on.
MEAN_HOURS = 72
# From this charge power on a storage counts as a device that section 14a may dim, in W.
STEERABLE_W = 4200
# A price of an hour that differs from day to day this often changes with the market.
CHANGING = 5
# What the person can set on the page with its lowest and highest value, prices in ct/kWh, money in EUR.
LIMITS = {'fixed_price_ct': (5., 100.), 'feed_in_ct': (0., 50.), 'new_feed_in_ct': (0., 50.), 'surcharge_ct': (0., 60.),
          'reduction_eur': (0., 500.), 'marketing_fee_eur': (0., 1000.), 'solar_cost_eur': (100., 5000.),
          'storage_cost_eur': (50., 2000.)}
# Name on the page: (field of the calculation, factor from the page to the calculation).
FIELDS = {'fixed_price_ct': ('fixed_price', .01), 'feed_in_ct': ('feed_in', .01),
          'new_feed_in_ct': ('new_feed_in', .01), 'surcharge_ct': ('surcharge', .01),
          'reduction_eur': ('reduction', 1.), 'marketing_fee_eur': ('marketing_fee', 1.),
          'solar_cost_eur': ('solar_cost', 1.), 'storage_cost_eur': ('storage_cost', 1.)}
# What the person can choose besides: what the storage may do, one of ``year.MODES``, and whether the house already gets
# the flat reduction of section 14a.
MODE, REDUCED = 'storage_mode', 'reduced'
# The modules of section 14a that bring it: the third only comes together with the first.
REDUCED_MODULES = ('modul1', 'modul3')
# A storage sold to the grid when more than this share of what it gave went there beyond the sun of the hour: less can
# come from meters that count at other moments than each other.
SOLD_SHARE = .05


def flow_statistics(sources):
    """``{flow: [statistic ids]}`` of the sources of the energy dashboard, at most ``MAX_SOURCES`` per flow."""
    result = {flow: [] for flow in FLOWS}

    def add(flow, statistic):
        if isinstance(statistic, str) and statistic and statistic not in result[flow] and len(result[flow]) < MAX_SOURCES:
            result[flow].append(statistic)

    for row in sources or ():
        if not isinstance(row, dict):
            continue
        kind = row.get('type')
        if kind == 'solar':
            add('solar', row.get('stat_energy_from'))
        elif kind == 'grid':
            # The unified form of Home Assistant; the older one lists meters per direction.
            add('imported', row.get('stat_energy_from'))
            add('exported', row.get('stat_energy_to'))
            for meter in row.get('flow_from') or ():
                add('imported', meter.get('stat_energy_from'))
            for meter in row.get('flow_to') or ():
                add('exported', meter.get('stat_energy_to'))
        elif kind == 'battery':
            if row.get('stat_energy_from') or row.get('stat_energy_to'):
                add('discharged', row.get('stat_energy_from'))
                add('charged', row.get('stat_energy_to'))
            else:
                # Or a meter per direction, from the battery's point of view.
                add('charged', row.get('stat_energy_from_grid'))
                add('charged', row.get('stat_energy_from_solar'))
                add('discharged', row.get('stat_energy_to_home'))
                add('discharged', row.get('stat_energy_to_grid'))
    return result


def battery(capacity_wh, min_soc=None, max_soc=None, charge_w=None, discharge_w=None, grid_w=None):
    """``(Battery, (lowest, highest charge in percent), assumed)`` of the configured storage, None without a known size.

    A power of 0 counts: such a storage does not charge, give or take anything from the grid. ``assumed`` names what is
    not known or contradicts itself, so that something usual counts: 'window' (the whole storage), 'power' (full in two
    hours) and 'grid' (from the grid it charges as fast as from the sun)."""
    capacity = number(capacity_wh)
    if capacity is None or capacity < 500:
        return None
    low, high = number(min_soc), number(max_soc)
    known = low is not None and high is not None and 0 <= low < high <= 100
    window = (low, high) if known else (0., 100.)
    size = capacity / 1000 * (window[1] - window[0]) / 100
    powers = [value / 1000 if value is not None and value >= 0 else None
              for value in map(number, (charge_w, discharge_w, grid_w))]
    charge, give = (y.usual_power(size) if power is None else power for power in powers[:2])
    grid = charge if powers[2] is None else min(powers[2], charge)
    assumed = [name for name, missing in (('window', not known), ('power', None in powers[:2]),
                                          ('grid', powers[2] is None)) if missing]
    return Battery(size, charge, grid, discharge_power=give), window, assumed


def sold_from_storage(year):
    """Whether the storage evidently fed into the grid: more went there than the sun gave in the hour."""
    sold = sum(max(0., fed - sun) for fed, sun in zip(year.exported, year.solar))
    return sold > SOLD_SHARE * sum(year.discharged)


def usual_modes(battery, sells):
    """What the storage probably may do (``year.MODES``), of several the cheapest counts: no charging from the grid where
    EOS allows none, and selling unless the house sells at the exchange without its storage (``sells``). One that may do
    both can still leave the grid alone: then there is a premium for what it sells."""
    buys = battery is None or battery.grid_power > 0
    return (('both', 'sell') if buys else ('sell',)) if sells else ('grid' if buys else 'solar',)


def steerable(own, charge_w, device):
    """Whether the house may take section 14a: with a storage that charges with more than 4.2 kW, another device to dim
    (``device``: a wallbox or a heat pump) or a tariff of today that already has its windows."""
    return bool(device or (number(charge_w) or 0) > STEERABLE_W or own.kind == 'dynamic' and own.windows)


def flat_reduction(own, module, chosen):
    """Whether today's tariff has the flat reduction of section 14a, which goes with the device to dim and not with the
    price: 'sure' with the windows of the network fee, which only come together with it; 'known' when the person says so
    or else the setup (``module``); None with the reduction of module 2 instead; 'open' while nobody said it."""
    if own.kind == 'dynamic' and own.windows:
        return 'sure'
    if chosen.get(REDUCED, module in REDUCED_MODULES):
        return 'known'
    return None if module == 'modul2' else 'open'


def mean_price(prices_ct):
    """The mean of the recorded prices of the last year ``{hour: ct/kWh}``, None with too few of them or an unlikely one.
    A shorter time would carry its season: in winter the price at the exchange is higher than over the year."""
    values = list((prices_ct or {}).values())
    if len(values) < MEAN_HOURS:
        return None
    value = sum(values) / len(values)
    low, high = LIMITS['fixed_price_ct']
    return round(value, 2) if low <= value <= high else None


def steady_feed_in(accounting):
    """The feed-in rate in ct/kWh as EOS knows it (``feedin_accounting``), None when it is not one steady value."""
    if not isinstance(accounting, dict):
        return None
    values = [accounting['constant_ct']] if 'constant_ct' in accounting \
        else [row['price_ct'] for row in accounting.get('series') or ()]
    if not values or max(values) - min(values) >= STEADY_CT:
        return None
    value = sum(values) / len(values)
    low, high = LIMITS['feed_in_ct']
    return round(value, 2) if low <= value <= high else None


def full_feed_in(year):
    """Whether the whole solar yield goes into the grid. Taken day by day, as the meters of a house may count at other
    moments than each other."""
    if sum(year.solar) < FULL_FEED_KWH:
        return False
    used = sum(max(0., sum(year.solar[hour] - year.exported[hour] for hour in day)) for day in y.days(year))
    possible = sum(min(solar, load) for solar, load in zip(year.solar, year.load))
    return used < FULL_FEED_SHARE * possible


def storage_meters(items):
    """``{statistic id: kWp entered for it}`` of the solar meters that the plant check found to count a storage too,
    also where the person said that this is how it is."""
    return {item['signature'].partition(':')[2]: (item.get('numbers') or {}).get('entered_kw', 0.)
            for item in items or () if item.get('state') == 'finding' and item.get('code') in STORAGE_IN_YIELD}


def entered_power(planes, items):
    """The kWp entered in EOS; None without an entry or while the plant check doubts it."""
    if any(item.get('check') == 'M9' and item.get('state') == 'finding' for item in items or ()):
        return None
    total = sum(row[1] for row in planes or ())
    return round(total, 3) if total > 0 else None


def changes_with_market(prices, local_hour):
    """Whether the price of most hours of the day is another one on most days."""
    by_hour = {}
    for hour, price in prices.items():
        by_hour.setdefault(local_hour(hour), []).append(round(price, 3))
    if len(by_hour) < 24 or any(len(rows) < 3 for rows in by_hour.values()):
        return False
    return sum(len(set(rows)) >= min(CHANGING, len(rows)) for rows in by_hour.values()) > 12


def own_tariff(fixed_ct, prices_ct, market, zone, now):
    """``(Tariff, state)`` of today: 'recognised', 'needs_market' (it changes with the exchange, whose prices are
    missing) or 'unknown'. ``fixed_ct``: the fixed price set in the integration; ``prices_ct``: ``{hour: ct/kWh}`` of
    the own price sensor; ``market``: ``{hour: EUR/kWh}``."""
    if fixed_ct is not None:
        return y.Tariff('fixed', (fixed_ct / 100,) * 24), 'recognised'

    def local_time(hour):
        moment = hour.astimezone(zone)
        return y.day_kind(moment), moment.hour

    prices = {hour: value / 100 for hour, value in (prices_ct or {}).items()}
    # The tariff of today shows in the latest days only, counted from now: a year of prices holds past tariffs as well,
    # and the old prices of a silent sensor say nothing about today.
    since = now - timedelta(days=max(y.WINDOWS))
    prices = {hour: value for hour, value in prices.items() if hour >= since}
    tariff = y.read_tariff(prices, market or {}, local_time)
    if tariff.kind != 'unknown':
        return tariff, 'recognised'
    changes = not market and changes_with_market(prices, lambda hour: local_time(hour)[1])
    return tariff, 'needs_market' if changes else 'unknown'


def checked_assumptions(values):
    """``{name: number}`` as set on the page, what the storage may do and whether the house gets the flat reduction;
    unknown names and values are refused."""
    if not isinstance(values, dict) or values.keys() - LIMITS.keys() - {MODE, REDUCED}:
        raise ValueError('Invalid assumptions')
    result = {}
    for name, value in values.items():
        if name == MODE:
            if value not in tuple(y.MODES):
                raise ValueError('Invalid use of the storage')
            result[name] = value
            continue
        if name == REDUCED:
            if not isinstance(value, bool):
                raise ValueError('Invalid answer about the flat reduction')
            result[name] = value
            continue
        parsed = None if isinstance(value, bool) else number(value)
        low, high = LIMITS[name]
        if parsed is None or not low <= parsed <= high:
            raise ValueError('Invalid assumption value')
        result[name] = float(parsed)
    return result


def assumptions(chosen, solar=True, storage=True, feed_in_ct=None, never_feeds_in=False, price_ct=None,
                curtailed=False):
    """The usual values of the house with what the person set themselves.

    ``solar`` and ``storage``: whether it has one; ``feed_in_ct``: the feed-in rate EOS knows; ``never_feeds_in``: none
    of the yield went into the grid (``feeds_in``), so new modules earn nothing either while the rate is 0;
    ``price_ct``: the mean of the own prices, where it stands in for the fixed price; ``curtailed``: the house may not
    feed in, so its surplus brings nothing."""
    usual = {} if solar else {'solar_cost': y.FIRST_SOLAR_COST}
    if not storage:
        usual['storage_cost'] = y.FIRST_STORAGE_COST
    if feed_in_ct is not None:
        usual['feed_in'] = feed_in_ct / 100
        if feed_in_ct == 0 and never_feeds_in:
            usual['new_feed_in'] = 0.
    if curtailed:
        usual['feed_in'] = usual['new_feed_in'] = 0.
    if price_ct is not None:
        usual['fixed_price'] = price_ct / 100
    changed = {FIELDS[name][0]: value * FIELDS[name][1] for name, value in chosen.items() if name in FIELDS}
    return y.Assumptions(**{**usual, **changed})


def chosen_tariff(own, chosen):
    """The recognised tariff with the price or surcharge the person set themselves."""
    if own.kind == 'fixed' and 'fixed_price_ct' in chosen:
        return y.Tariff('fixed', (chosen['fixed_price_ct'] / 100,) * 24)
    if own.kind == 'dynamic' and 'surcharge_ct' in chosen:
        change = chosen['surcharge_ct'] / 100 - own.usual
        return y.Tariff('dynamic', tuple(value + change for value in own.by_hour))
    return own


def assumption_view(own, chosen, solar=True, storage=True, **house):
    """``{name: {value, usual, recognised}}`` for the fields of the page, rounded for showing; ``solar``, ``storage``
    and ``house`` as for ``assumptions``."""
    usual = assumptions({}, solar, storage, **house)
    result = {}
    for name, (field, factor) in FIELDS.items():
        value = getattr(usual, field) / factor
        recognised = name == 'feed_in_ct' and house.get('feed_in_ct') is not None
        if name == 'fixed_price_ct' and own.kind == 'fixed':
            value, recognised = own.by_hour[0] * 100, True
        elif name == 'surcharge_ct' and own.kind == 'dynamic':
            value, recognised = own.usual * 100, True
        result[name] = {'value': round(chosen.get(name, value), 2), 'usual': round(value, 2),
                        'recognised': recognised and name not in chosen}
    return result


def year_hours(facts, now, zone):
    """The UTC hours of the year that ``collect.build_year`` made, in its order."""
    if facts['from'] is None:
        return []
    return [hour for date, hours in local_days(now, zone) if facts['from'] <= date <= facts['to'] for hour in hours]


def sun_by_hour(generation, now):
    """``{hour: part of a year's solar generation of the whole country}``, None without nearly a whole year of it.
    ``generation``: ``{hour: MWh}``."""
    last_year = [value for hour, value in (generation or {}).items() if now - timedelta(days=365) <= hour < now]
    if len(last_year) < .98 * 8760:
        return None
    total = sum(last_year) * 8760 / len(last_year)
    return {hour: value / total for hour, value in generation.items()} if total > 0 else None


def country_share(hours, sun):
    """``sun`` (``sun_by_hour``) for every hour of the house's year, None with more than 1 % of the hours missing."""
    return priced(hours, sun, 1.)[0] if sun else None


def market_value_of(prices, generation, now):
    """What solar power brought on average on the market over the last year, None without prices."""
    start = now - timedelta(days=365)
    return y.solar_market_value(prices, {hour: value for hour, value in (generation or {}).items() if start <= hour < now})


def missing(flows, solar_expected, storage_present, storage_known, facts, now, zone):
    """Why nothing can be calculated, as ``{code, date}``, or None.

    ``flows``: ``flow_statistics``; ``solar_expected``: the installation has a solar system; ``storage_present``: it has
    a storage, by the integration or the dashboard; ``storage_known``: its size is known."""
    if not flows['imported']:
        return {'code': 'no_grid'}
    if solar_expected and not flows['solar']:
        return {'code': 'solar_meter'}
    if storage_present and not (flows['charged'] and flows['discharged']):
        return {'code': 'battery_meter'}
    if storage_present and not storage_known:
        return {'code': 'capacity'}
    if facts is None:
        return None
    if facts.get('mismatch'):
        return {'code': 'mismatch'}
    days, measured = facts['days'], facts['measured']
    if days >= MIN_DAYS and measured < MEASURED_SHARE * days:
        return {'code': 'gaps'}
    if measured < MIN_DAYS:
        today = now.astimezone(zone).date()
        return {'code': 'too_few_days', 'date': (today + timedelta(days=MIN_DAYS - measured)).isoformat()}
    return None
