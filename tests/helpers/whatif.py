"""Invented hours of a house, for the calculations behind "Was wäre, wenn?"."""
import random
from copy import deepcopy
from dataclasses import replace
from datetime import date
from functools import lru_cache

from custom_components.eos_energiezentrale.energy.whatif.inputs import assumptions, flat_reduction, usual_modes
from custom_components.eos_energiezentrale.energy.whatif.planner import Battery
from custom_components.eos_energiezentrale.energy.whatif.report import Plant, what_if
from custom_components.eos_energiezentrale.energy.whatif.year import Tariff, Year

# What the yearly calculation says about a house that was never curtailed.
NOT_CURTAILED = {'state': 'none', 'needs': None, 'no_feed_in': False, 'storage': True, 'from': '2025-05-01', 'whole_year': True,
                 'days': 0, 'recent_days': 0, 'blind_days': 0, 'kwh': 0., 'recent_kwh': 0., 'unwanted_kwh': 0.,
                 'eur': 0., 'recent_since': None, 'unwanted_since': None, 'weeks': [], 'periods': []}
OWN = {'fixed': Tariff('fixed', (.35,) * 24), 'unknown': Tariff('unknown'), 'dynamic': Tariff('dynamic', (.185,) * 24),
       'hours': Tariff('hours', (.28,) * 6 + (.36,) * 18)}


def last_run(days=365, state='recognised', kind='fixed', solar=True, storage=True, selling=False, germany=True,
             market=True, missing=None, problems=(), price_ct=None, steerable=True, sun=True, curtailed=NOT_CURTAILED,
             never=False, mode=None, grid_fee=None):
    """The stored form of a run for the invented house, as the background run keeps it."""
    own = OWN[kind]
    battery, window = _storage(storage)
    modes = (mode,) if mode else usual_modes(battery, True)
    result = None
    if not missing:
        # The calculation takes seconds; every caller gets a copy of its own to change.
        reduced = flat_reduction(own, grid_fee, {}) in ('sure', 'known')
        result = deepcopy(_calculated(days, kind, solar, storage, selling, germany, market, steerable, sun, modes, reduced))
    return {'computed_at': '2026-05-01T00:00:00+00:00', 'missing': missing, 'tariff': state, 'problems': list(problems),
            'own': {'kind': own.kind, 'by_hour': list(own.by_hour)}, 'germany': germany, 'selling': selling,
            'grid_fee': grid_fee, 'curtailed': dict(curtailed), 'usual': {'feed_in_ct': None, 'never_feeds_in': never, 'price_ct': price_ct},
            'storage': {'window': list(window), 'charge_kw': 5., 'discharge_kw': 5., 'grid_kw': 5.,
                        'assumed': []} if storage else None,
            'result': result}


def _storage(storage):
    return Battery(9.4, 5., 5.) if storage else None, (6., 100.) if storage else (10., 100.)


@lru_cache(maxsize=None)
def _calculated(days, kind, solar, storage, selling, germany, market, steerable, sun, modes, reduced):
    year = house(days, solar)
    if not market:
        year = replace(year, market=None)
    facts = {'from': date(2025, 5, 1), 'to': date(2026, 4, 30), 'days': days, 'measured': days - days // 30}
    share = tuple(max(0., 4 - abs(hour - 12)) / (16 * 365) for _, hour in year.local) if sun else None
    # 5.8 MWh a year from 6 kWp: about what a new kWp is usually expected to deliver.
    plant = Plant(*_storage(storage), 6. if solar else None, selling, germany, steerable, modes=modes, reduced=reduced)
    return what_if(year, facts, plant, OWN[kind], assumptions({}, solar, storage), [300., 900.], share)


def house(days=20, solar=True):
    """A house with a midday yield, dearer evenings at the exchange and a fixed seed."""
    rng = random.Random(5)
    # Ten days to a month, so that a short house has several of them.
    local = tuple(((2025 + day // 120, 1 + day // 10 % 12), hour) for day in range(days) for hour in range(24))
    load = tuple(.3 + rng.uniform(0, .6) for _ in local)
    sun = tuple(max(0., 4 - abs(hour - 12)) * solar for _, hour in local)
    market = tuple(.08 + .04 * (hour in (18, 19, 20)) - .05 * (hour in (12, 13)) for _, hour in local)
    imported = tuple(max(0., a - b) for a, b in zip(load, sun))
    exported = tuple(max(0., b - a) for a, b in zip(load, sun))
    return Year(local, load, sun, imported, exported, (0.,) * len(local), market, .06)
