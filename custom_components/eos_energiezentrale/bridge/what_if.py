"""The what-if calculation in Home Assistant: read once a day, calculate in the executor, keep the last result.

It only observes: no setting is changed and no command sent. Every entry point catches its own failures, so it never
disturbs a poll, the control or the unload. The calculation is pure Python, which holds the interpreter: it gives
others the time between the rows of its tables and stops there when the integration is unloaded.

``what_if.json`` keeps the assumptions the person set, whether the exchange prices may be loaded, and the last result,
so that the page shows something right after a restart.
"""
import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
import threading
from time import monotonic, perf_counter, sleep

from ..energy.adapters.storage import save_json
from ..energy.sdk.values import instant
from ..energy.views.what_if import what_if_summary, what_if_view
from ..energy.whatif import curtailment, inputs
from ..energy.whatif.collect import build_year
from ..energy.whatif.report import Plant, what_if
from ..energy.whatif.year import feeds_in
from .market_prices import MarketPrices
from .measurement_check import hourly
from .plant_check import hourly_energy
from .what_if_data import collect, in_germany

_LOGGER = logging.getLogger(__name__)
# Once a day in the background; a run that could not read everything is repeated after an hour.
INTERVAL_S, STALE_S, RETRY_S = 24 * 3600, 3600, 60
# After the plant check of the first minutes.
START_DELAY_S = 600
# The longest a calculation waits for the first result of the plant check.
CHECK_WAIT_S = 300
# Given to others after every row of a table.
PAUSE_S = .005
FILE = 'what_if.json'
# Of the stored result; an older form is calculated again.
VERSION = 5
# A new storage in a house without one is used between these charges, in percent.
USUAL_WINDOW = (10., 100.)


class Stopped(Exception):
    """The integration is unloaded: the calculation ends between two rows."""


def look_for_curtailing(raw, flows, storage, chosen, prices, sun, pause):
    """``(lost, described)``: what the systems could have given besides, ``{hour: kWh}``, and what the pages say about it.
    ``storage``: whether the house has one."""
    reason = 'no_data' if raw['failed'] and not raw['meters'] else curtailment.unusable(flows, storage, raw['zone'])
    if reason:
        return {}, {'state': 'unknown', 'reason': reason}
    found = curtailment.find(flows, raw['zone'], sun, inputs.entered_power(raw['planes'], raw['check_items']), pause)
    feed_in = inputs.assumptions(chosen, feed_in_ct=raw['feed_in_ct']).feed_in
    return found.lost, curtailment.describe(found, flows, raw['now'], raw['zone'], prices, hourly(raw['soc']), feed_in,
                                            raw['selling'], bool(sun))


def calculate(raw, chosen, market, stop):
    """The stored form of one run (executor; only calculation). ``market``: ``(prices, generation)``."""
    def pause():
        if stop.is_set():
            raise Stopped
        sleep(PAUSE_S)

    now, zone = raw['now'], raw['zone']
    prices, generation = market
    flows = {flow: [hourly_energy(raw['meters'].get(statistic)) for statistic in statistics]
             for flow, statistics in raw['flows'].items()}
    # Meters that also counted a storage: new modules take their shape and yield from the other solar meters.
    stored_too = inputs.storage_meters(raw['check_items'])
    solar = raw['flows'].get('solar', [])
    if any(statistic in stored_too for statistic in solar):
        flows['roof'] = [hours for statistic, hours in zip(solar, flows['solar']) if statistic not in stored_too]
    storage = inputs.battery(raw['capacity_wh'], raw['min_soc'], raw['max_soc'], raw['charge_w'], raw['discharge_w'],
                             raw['grid_charge_w']) if raw['storage'] else None
    present = raw['storage'] or bool(raw['flows']['charged'] or raw['flows']['discharged'])
    sun = inputs.sun_by_hour(generation, now)
    lost, curtailed = look_for_curtailing(raw, flows, present, chosen, prices, sun, pause)
    year, facts = build_year(flows, now, zone, prices or None, inputs.market_value_of(prices, generation, now), lost)
    recorded = hourly(raw['prices'])
    own, state = inputs.own_tariff(raw['fixed_ct'], recorded, prices, zone, now)
    # Outside Germany there are no exchange prices: a tariff that follows them cannot be calculated.
    if state == 'needs_market' and not raw['germany']:
        state = 'abroad'
    # The mean of the own prices then stands in for the fixed price, abroad also beside a price per hour or weekday.
    stands_in = state in ('unknown', 'abroad') or not raw['germany'] and own.kind in ('hours', 'week')
    if raw['failed'] and not raw['meters']:
        missing = {'code': 'recorder'}
    else:
        missing = inputs.missing(raw['flows'], raw['pv_entity'] or bool(raw['planes']), present, storage is not None,
                                 facts, now, zone)
    if missing is None and inputs.full_feed_in(year):
        missing = {'code': 'full_feed_in'}
    stored = {'computed_at': now.isoformat(), 'missing': missing, 'tariff': state, 'germany': raw['germany'],
              'own': {'kind': own.kind, 'by_hour': [round(value, 5) for value in own.by_hour]},
              'selling': raw['selling'], 'grid_fee': raw.get('grid_fee'), 'curtailed': curtailed, 'storage': None,
              'result': None,
              'usual': {'feed_in_ct': raw['feed_in_ct'],
                        'price_ct': inputs.mean_price(recorded) if stands_in else None}}
    if missing:
        return stored
    battery, window, assumed = storage or (None, USUAL_WINDOW, [])
    # Today's storage sells when the integration lets it or when it did; elsewhere the comparison asks what it could do.
    sells = not raw['selling'] or raw['export_allowed'] or inputs.sold_from_storage(year)
    modes = (chosen[inputs.MODE],) if inputs.MODE in chosen else inputs.usual_modes(battery, sells)
    if battery is not None:
        stored['storage'] = {'window': window, 'charge_kw': battery.power, 'discharge_kw': battery.discharge_power,
                             'grid_kw': battery.grid_power, 'assumed': assumed}
        if inputs.MODE in chosen and not battery.grid_power:
            # The person asks what charging from the grid would bring, though EOS allows none.
            battery = replace(battery, grid_power=battery.power)
    locked = curtailment.worthless(curtailed)
    plant = Plant(battery, window, inputs.entered_power(raw['planes'], raw['check_items']), raw['selling'], raw['germany'],
                  # A module of section 14a and its reduction are only there for a device.
                  inputs.steerable(own, raw['charge_w'] if raw['storage'] else None,
                                   raw.get('controllable') or raw.get('grid_fee') or chosen.get(inputs.REDUCED)),
                  (raw.get('latitude') or 0) < 0, sum(stored_too.get(statistic, 0.) for statistic in solar), modes, locked,
                  inputs.flat_reduction(own, raw.get('grid_fee'), chosen) in ('sure', 'known'))
    share = inputs.country_share(inputs.year_hours(facts, now, zone), sun)
    stored['usual'].update(never_feeds_in=not feeds_in(year), curtailed=locked)
    assumed = inputs.assumptions(chosen, any(year.solar), plant.battery is not None, **stored['usual'])
    stored['result'] = what_if(year, facts, plant, inputs.chosen_tariff(own, chosen), assumed,
                               list(hourly(raw['short']).values()), share, pause)
    return stored


class WhatIf:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.last = None
        # What the person set, and whether the exchange prices may be loaded.
        self.chosen, self.consent = {}, False
        self.loaded = False
        self.loading = self.task = None
        # Something changed while a run was going: run once more after it.
        self.again = False
        # A load of the exchange prices asked for by the person.
        self.asked = False
        self.next_run = monotonic() + START_DELAY_S
        self.attempted = None
        self.stop = threading.Event()
        self.market = None
        # The short form for the snapshot, None while there is nothing to say.
        self.summary = None

    def running(self):
        return self.task is not None and not self.task.done()

    def schedule(self):
        """After each poll (event loop): load the stored result once, then calculate when due."""
        try:
            if self.coordinator.closing:
                return
            if not self.loaded:
                if self.loading is None:
                    self.loading = self.coordinator.hass.async_create_background_task(self.load(), 'EOS what-if load')
            if not self.running() and monotonic() >= self.next_run:
                self.start()
        except Exception as error:  # noqa: BLE001 - observation only
            _LOGGER.warning('what_if schedule_failed: %s', type(error).__name__)

    def start(self):
        self.attempted = monotonic()
        self.task = self.coordinator.hass.async_create_background_task(self.run(), 'EOS what-if')

    def run_now(self):
        """After a change of the person: at once, or once more after the run that is going."""
        if self.coordinator.closing:
            return
        if self.running():
            self.again = True
        else:
            self.start()

    def due(self):
        """Opening the page calculates when there is no result yet or it is older than a day, and not just tried."""
        if self.attempted is not None and monotonic() - self.attempted < RETRY_S:
            return False
        computed = self.last and instant(self.last.get('computed_at'))
        return computed is None or (datetime.now(timezone.utc) - computed).total_seconds() >= INTERVAL_S

    def cancel(self):
        self.stop.set()
        for task in (self.loading, self.task):
            if task is not None and not task.done():
                task.cancel()

    def path(self):
        return self.coordinator.app.config.directory / FILE

    def prices(self):
        if self.market is None:
            self.market = MarketPrices(self.coordinator.hass, self.coordinator.app.config.directory)
        return self.market

    def read(self):
        """``(assumptions, consent, last result)`` as stored. An assumption that no longer fits is left out alone; a
        file that is there but cannot be read is logged and gives nothing."""
        try:
            value = json.loads(self.path().read_text(encoding='utf-8'))
            if not isinstance(value, dict):
                raise ValueError('Not an object')
        except FileNotFoundError:
            return {}, False, None
        except (OSError, ValueError) as error:
            _LOGGER.warning('what_if load_failed: %s', type(error).__name__)
            return {}, False, None
        stored, chosen = value.get('assumptions'), {}
        for name, given in stored.items() if isinstance(stored, dict) else ():
            with suppress(ValueError):
                chosen.update(inputs.checked_assumptions({name: given}))
        last = value.get('last') if value.get('version') == VERSION else None
        return chosen, value.get('market') is True, last if isinstance(last, dict) else None

    async def load(self):
        if self.loaded:
            return
        chosen, consent, last = await self.coordinator.hass.async_add_executor_job(self.read)
        if self.loaded:
            return
        self.chosen, self.consent, self.last, self.loaded = chosen, consent, last, True
        if consent:
            await self.prices().load()
        self.summarize()

    async def save(self):
        value = {'version': VERSION, 'assumptions': self.chosen, 'market': self.consent, 'last': self.last}
        try:
            await self.coordinator.hass.async_add_executor_job(save_json, self.path(), value)
        except (OSError, ValueError) as error:
            _LOGGER.warning('what_if store_failed: %s', type(error).__name__)

    async def check_first(self):
        """The power entered for the PV system and its meters count only after the plant check looked at them. A check
        that fails or takes longer than ``CHECK_WAIT_S`` leaves the calculation without it; it goes on meanwhile."""
        check = self.coordinator.plant_check
        if check.result is None:
            if not check.running() and check.due():
                check.start()
            if check.running():
                await asyncio.wait([check.task], timeout=CHECK_WAIT_S)

    async def read_market(self, now, germany):
        """``(prices, generation)``, ``{hour: EUR/kWh}`` and ``{hour: MWh}``; empty without consent."""
        if not (germany and self.consent):
            return {}, {}
        market = self.prices()
        asked, self.asked = self.asked, False
        await market.refresh(now, asked)
        if not self.consent:
            # Taken back while it was loading.
            await market.clear()
            return {}, {}
        return await self.coordinator.hass.async_add_executor_job(
            lambda: (market.hours('prices'), market.hours('solar')))

    async def run(self):
        while True:
            self.again = False
            await self.run_once()
            if not self.again or self.coordinator.closing:
                return

    async def run_once(self):
        started, coordinator = perf_counter(), self.coordinator
        self.next_run = monotonic() + STALE_S
        try:
            await self.load()
            await self.check_first()
            now = datetime.now(timezone.utc)
            raw, problems = await collect(coordinator, now)
            raw['failed'] = bool(problems)
            market = await self.read_market(now, raw['germany'])
            stored = await coordinator.hass.async_add_executor_job(calculate, raw, dict(self.chosen), market,
                                                                   self.stop)
        except Stopped:
            return
        except Exception as error:  # noqa: BLE001 - it must never disturb the control; the type is logged
            coordinator.report_failure('what_if', error, 'what_if_failed')
            return
        stored.update(duration_s=round(perf_counter() - started, 1), problems=sorted(problems))
        self.last = stored
        self.next_run = monotonic() + (STALE_S if problems else INTERVAL_S)
        await self.save()
        self.log_problems()
        self.summarize()

    def curtailed(self):
        """What the last calculation found out about curtailing, None before the first one."""
        return self.last and self.last['curtailed']

    def market_state(self):
        market = self.market
        return {'consent': self.consent, 'loaded': bool(market and market.available()),
                'failed': bool(market and market.failed())}

    def log_problems(self):
        """Each problem once in the log and the diagnostics."""
        problems = [*self.last['problems'], *(['market_prices_unavailable'] if self.market_state()['failed'] else [])]
        self.coordinator.issue_log.update('what_if', [
            {'id': f'what_if/{problem}', 'code': problem, 'scope': 'what_if', 'severity': 'warning'}
            for problem in problems])

    def summarize(self):
        self.summary = what_if_summary(self.last)
        if self.coordinator.data:
            self.coordinator.data = {**self.coordinator.data, 'what_if': self.summary}

    async def async_request(self, values):
        """The page: ``{}`` to read, ``{'assumptions': {...}}`` or ``None`` to set or reset them, ``{'market': bool}``
        to load the exchange prices or to delete them."""
        changes = None
        if values.keys() == {'assumptions'} and values['assumptions'] is not None:
            changes = inputs.checked_assumptions(values['assumptions'])
        elif values.keys() == {'market'} and type(values['market']) is bool:
            if values['market'] and not in_germany(self.coordinator.hass):
                raise ValueError('Exchange prices are for Germany only')
        elif values and values != {'assumptions': None}:
            raise ValueError('Invalid what-if request')
        await self.load()
        if 'assumptions' in values:
            self.chosen = {} if changes is None else {**self.chosen, **changes}
            await self.save()
            self.run_now()
        elif 'market' in values:
            self.consent = values['market']
            if self.consent:
                self.asked = True
            else:
                await self.prices().clear()
            await self.save()
            self.run_now()
        elif not self.coordinator.closing and not self.running() and self.due():
            self.start()
        plant_check = self.coordinator.plant_check
        await plant_check.load_dismissed()
        potential = (plant_check.result or {}).get('potential') or {}
        return what_if_view(self.last, self.chosen, self.market_state(), in_germany(self.coordinator.hass),
                            self.running(), potential.get('base_w'), plant_check.shown())

    def diagnostics(self):
        """States of the last run, without amounts, consumption or names."""
        if self.last is None:
            return {'status': 'not_calculated', 'market': self.market_state()}
        result = self.last['result']
        period = result['period'] if result else {}
        return {'status': 'missing' if self.last['missing'] else 'ready', 'computed_at': self.last['computed_at'],
                'duration_s': self.last.get('duration_s'), 'problems': self.last.get('problems', []),
                'missing': self.last['missing'] and self.last['missing']['code'], 'tariff': self.last['tariff'],
                'days': period.get('days'), 'measured': period.get('measured'), 'market': self.market_state()}
