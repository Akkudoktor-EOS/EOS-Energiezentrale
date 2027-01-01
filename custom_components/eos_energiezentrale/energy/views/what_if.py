"""What the panel shows of the what-if calculation: the money of the head, the two tiles, the tables of both areas, the
fields of the assumptions and what is missing.

Everything derived from the stored result is worked out here; the panel only looks it up and formats it."""
from datetime import date, timedelta

from ..whatif import inputs
from ..whatif.report import MONTH_DAYS, SPANS
from ..whatif.year import MODES, Tariff, without_sale

DAYS_PER_MONTH = 30.4375
# A day is too small only beyond the rounding of a tenth of a kWh.
ROUNDING = .05
# The share of the base load in everything, said as the nearest simple fraction; between these limits only.
FRACTIONS = (('tenth', 1 / 10), ('eighth', 1 / 8), ('sixth', 1 / 6), ('fifth', 1 / 5), ('quarter', 1 / 4),
             ('third', 1 / 3), ('two_fifths', 2 / 5), ('half', 1 / 2), ('two_thirds', 2 / 3), ('three_quarters', 3 / 4))
SHARE_LIMITS = .075, .85
EVEN = .04
# Feeding in all the time: from this share in percent on almost everything stays in the house, from the next one on a
# part goes to the grid.
GOOD_PERCENT, PART_PERCENT = 95, 85
# Another tariff is only worth naming from this difference on: a share of what today's costs, at least so much in a year.
CLEAR_SHARE, CLEAR_EUR = .03, 50.
# The plan knows weather and prices in advance, which nobody does. So much of what a storage brings at a price that changes
# by the hour is missing in everyday life.
FORESIGHT = .15
# How much a storage has to do changes from this difference on, in percent: below it a plan only chose other hours of the
# same price.
SAME_PERCENT = 2
# What the stored form of a plan holds (``report.use``).
FLOWS = ('bought', 'spent', 'sold', 'earned', 'unused', 'given', 'high_hours')
# The order of the bars of the tariffs; without a device to dim, section 14a goes last.
BARS = ('fixed', 'dynamic', 'section14a', 'marketing', 'own')


def _added(table):
    """The steps of more storage in kWh, the first being 0."""
    return [round(size - table['sizes'][table['now']], 1) for size in table['sizes'][table['now']:]]


def _work(percent):
    """How much more or less each kWh of a storage does: ``{case, value}`` with 'less', 'same' or 'more' and the percent."""
    value = round(abs(percent))
    return {'case': 'same' if value < SAME_PERCENT else 'less' if percent < 0 else 'more', 'value': value}


def _use(table, span, known):
    """What the plan of every step of more solar (rows) and more storage does: the flows in kWh, EUR and hours, for a
    storage also what it gives ``per_kwh`` of its size and against today's its ``work``. None of the storage without one,
    and none of the ``unused`` solar power unless what there was is ``known``."""
    sizes, rows, given = table['sizes'][table['now']:], table['use_' + span], FLOWS.index('given')
    before = sizes[0] and rows[0][0][given] / sizes[0]

    def plan(values, size):
        result = {name: round(value) for name, value in zip(FLOWS, values)}
        if not known:
            result['unused'] = None
        if not size:
            return {**result, 'given': None, 'high_hours': None, 'per_kwh': None, 'work': None}
        return {**result, 'per_kwh': round(values[given] / size),
                'work': _work(100 * (values[given] / size / before - 1)) if before else None}

    return [[plan(values, size) for values, size in zip(row, sizes)] for row in rows]


def _table(table, known):
    now = table['now']
    result = {'solar': table['solar'], 'sizes': table['sizes'], 'now': now, 'added': _added(table),
              # Only then most of what more solar brings comes in spring and summer.
              'surplus_paid': table['surplus_paid'], 'mode': table['mode'],
              'faster': table['faster'] and {span: round(value) for span, value in table['faster'].items()}}
    for span in SPANS:
        result['use_' + span] = _use(table, span, known)
        # Rounded first, so that the numbers on the page add up.
        saved = [[round(value) for value in row] for row in table[span]]
        result[span] = saved
        # What a storage of each size brings against none, and what the added one alone brings.
        result['curve_' + span] = [[value - row[0] for value in row] for row in saved]
        result['storage_' + span] = [[value - row[now] for value in row[now:]] for row in saved]
        result['enough_' + span] = table['enough_' + span]
    return result


def _too_small(work, table):
    """For every step of more solar and more storage, on how many days the storage was too small."""
    return [[sum(value > size + ROUNDING for value in days) for size in table['sizes'][table['now']:]] for days in work]


def _best(result, curtailed):
    """The recommendation, None without one or without a whole year of measurements. Nor is a storage recommended while
    nobody can say what it would bring."""
    best = result['best']
    if best is None or not result['period']['whole_year'] or (best['storage'] and curtailed and not curtailed['counted']):
        return None
    return best


def _what_if_tile(best, table):
    """The recommendation with what it brings."""
    if best is None:
        return None
    row = table['solar'].index(best['solar']) if best['solar'] else 0
    column = table['now'] + (_added(table).index(best['storage']) if best['storage'] else 0)
    return {'solar': best['solar'], 'storage': best['storage'],
            **{span: round(table[span][row][column]) for span in SPANS}}


def _named(last, cheapest):
    """``(key, without)`` to say how the ``cheapest`` tariff differs from today's one: the tariff that has what is new
    with it, and what of today's it is ``without``, direct marketing or section 14a, None for another price."""
    own = last['result']['own']
    if own == 'own' and last['selling']:
        # Direct marketing is there already, only with a price that none of the usual tariffs has together with it.
        if cheapest == 'marketing':
            return 'section14a' if last['result']['steerable'] else 'dynamic', None
        return cheapest, 'marketing' if cheapest == last['own']['kind'] else None
    if own == 'marketing' and cheapest == 'section14a':
        return cheapest, 'marketing'
    return cheapest, 'section14a' if own in ('section14a', 'marketing') and cheapest == 'dynamic' else None


def _foreseen(last, span):
    """``{tariff: EUR}``: what today's storage brings only because the plan knew weather and prices: a share of all it brings
    (``FORESIGHT``), at most what it brings more than at the fixed price. There it just keeps the surplus for the evening,
    which takes no foresight and can be done at every price. Selling at the exchange takes no less than the same price does
    without it: the storage may bring less there, but for the premium it loses, and it still plans with changing prices."""
    result = last['result']
    brings = {key: -table[span][0][0] for key, table in result['tables'].items()}
    foreseen = {key: max(0., min(FORESIGHT * value, value - brings['fixed'])) for key, value in brings.items()}
    for sells, price in (('marketing', 'section14a' if result['steerable'] else 'dynamic'), ('own', last['own']['kind'])):
        if sells in foreseen:
            foreseen[sells] = max(foreseen[sells], foreseen.get(price, 0.))
    return foreseen


def _tariff_tile(last, span, fee_known):
    """What the tile and the area of the tariffs say, None with nothing to compare.

    ``case``: another tariff is clearly cheaper ('cheaper', with ``key`` and ``without`` as in ``_named``), else today's
    is clearly cheaper than the fixed price ('beats_fixed'), else neither ('fits'); 'unknown' names the cheapest while
    today's is unknown. ``value``: the difference in EUR; ``good``: the tariffs the bars mark. What only comes of knowing
    weather and prices (``_foreseen``) makes no tariff clearly cheaper, and of several the one counts that is the cheapest
    without it. While nobody entered the fee of selling at the exchange (``fee_known``), nothing is called cheaper that
    would cost more without the assumed one, nor the cheapest while the fixed price without selling would be cheaper still
    with it: 'fee' then says that it depends on it, and no bar is marked."""
    result = last['result']
    # Without a device to dim, section 14a is only shown, never named.
    costs = {row['key']: row[span] for row in result['tariffs'] if result['steerable'] or row['key'] != 'section14a'}
    if len(costs) < 2:
        return None

    def tile(case, key, value=None, good=None, without=None):
        return {'case': case, 'key': key, 'value': value, 'without': without, 'good': [key] if good is None else good}

    foreseen = _foreseen(last, span)
    everyday = {key: cost + foreseen[key] for key, cost in costs.items()}
    own = result['own']
    if own is None:
        good = [key for key, cost in everyday.items() if cost == min(everyday.values())]
        return tile('unknown', good[0], good=good)
    days = result['period']['days'] if span == 'year' else MONTH_DAYS
    limit = max(CLEAR_SHARE * costs[own], CLEAR_EUR * days / 365)
    fee = 0 if fee_known or not result['exchange'] else result['exchange']['fee'][span]
    less = {key: costs[own] - cost for key, cost in costs.items()
            if costs[own] - cost >= limit + max(0., foreseen[key] - foreseen[own])}
    # What of it is only the assumed fee of today's tariff.
    assumed = {key: fee * (result['tables'][own]['exchange'] - result['tables'][key]['exchange']) for key in less}
    good = [key for key in less if less[key] >= assumed[key]]
    if less and (not good or 'fixed' not in good and min(less, key=everyday.get) == 'fixed'):
        return tile('fee', own, good=[])
    if good:
        cheapest = min(good, key=everyday.get)
        key, without = _named(last, cheapest)
        return tile('cheaper', key, less[cheapest], good, without)
    ahead = costs['fixed'] - costs[own]
    return tile('beats_fixed', own, ahead) if ahead >= limit + foreseen[own] else tile('fits', own)


def _exchange(last, fee_known):
    """What selling at the exchange brings today's house against its feed-in rate at the same prices of the grid, None
    where nothing is sold there.

    Per span in whole EUR that add up: what is ``earned`` there ``instead`` of the rate, how much ``more`` the power from
    the grid costs then, and what is ``left`` before the fee of the marketer, below 0 for a loss; None where nothing
    changes. ``premium``: the market premium is in it; ``sells_today``: the house sells there already."""
    result = last['result']
    if not result['exchange']:
        return None
    table = result['tables'][result['exchange']['key']]

    def money(span):
        there, rated = dict(zip(FLOWS, table['use_' + span][0][0])), result['exchange']['instead'][span]
        earned, instead, more = round(there['earned']), round(rated['earned']), round(there['spent'] - rated['spent'])
        if not (earned or instead or more):
            return None
        return {'earned': earned, 'instead': instead, 'more': more, 'left': earned - instead - more}

    return {'premium': result['exchange']['premium'], 'sells_today': last['selling'], 'fee_known': fee_known,
            **{span: money(span) for span in SPANS}}


def _base_share(result, base_w):
    """``{fraction, about}`` of what always runs in the whole consumption, None without a whole year or out of range."""
    if not base_w or not result['period']['whole_year'] or result['load'] <= 0:
        return None
    share = base_w * 8.76 / (result['load'] * 365 / result['period']['days'])
    if not SHARE_LIMITS[0] <= share <= SHARE_LIMITS[1]:
        return None
    fraction, value = min(FRACTIONS, key=lambda item: abs(share / item[1] - 1))
    about = 'over' if share > value * (1 + EVEN) else 'under' if share < value * (1 - EVEN) else 'even'
    return {'fraction': fraction, 'about': about}


def _feed(feed):
    """With a judgement of each step of feeding in all the time, on the percent the panel shows."""
    def verdict(share):
        percent = int(share * 100 + .5)
        return 'good' if percent >= GOOD_PERCENT else 'part' if percent >= PART_PERCENT else 'much'

    return {**feed, 'constant_verdict': feed['constant'] and [verdict(share) for share in feed['constant']]}


def _too_high(period, findings):
    """Per span the solar meter that counted a storage as yield on days of it, ``{name, until}``, else None.

    ``findings``: what the plant check found and the person did not hide. ``until``: the last such day, None while the
    storage still counts. Of several meters the first is named."""
    meters = [{'name': item['subject'], 'until': item['numbers'].get('until')}
              for item in findings if item['code'] in inputs.STORAGE_IN_YIELD]
    month = (date.fromisoformat(period['to']) - timedelta(days=MONTH_DAYS - 1)).isoformat()
    return {span: next((meter for meter in meters if meter['until'] is None or meter['until'] >= first), None)
            for span, first in (('year', period['from']), ('month', month))}


def _money(last, price_ct, findings):
    """What the system saves; None without a system, or while today's price cannot be calculated. Below 0 it costs more
    than it saves: in a dark month the losses of the storage or the fee can outweigh the rest. ``price_ct``: the fixed
    price of the page."""
    result = last['result']
    if not (result['solar'] > 0 or _has_storage(result)) or last['tariff'] == 'needs_market':
        return None
    # With a tariff that cannot be calculated the fixed price stands in for it, and the page says so.
    price = None if last['tariff'] == 'recognised' else price_ct
    return {**result['saved'], 'price_ct': price, 'too_high': _too_high(result['period'], findings)}


def _curtailed(found, never_feeds_in):
    """``{counted, kwh, needs}`` of the solar power that nothing took and the figures count, None without any worth a
    word. ``counted``: False when nobody can say how much it was, so what a storage brings is unknown and ``kwh`` is None;
    ``needs`` says what is missing for it: 'sun', 'size' or 'storage', the counter of a storage behind the modules."""
    if found.get('reason') == 'own_storage' and never_feeds_in:
        return {'counted': False, 'kwh': None, 'needs': 'storage'}
    if found['state'] in ('unknown', 'none', 'unclear'):
        return None
    return {'counted': found['state'] != 'uncounted', 'kwh': found['kwh'], 'needs': found['needs']}


def _curtailed_open(found):
    """Whether nobody can say if solar power stayed unused, so that the figures lack it. Without a solar system there is
    none, and without the feed-in in the dashboard the page says something else."""
    return found['state'] == 'unclear' or found.get('reason') in ('no_battery', 'whole_kwh', 'own_storage')


def _storage(known):
    """What the calculation takes for today's storage: charges in percent, powers in kW and what of it is only
    ``assumed``; None without a storage."""
    return known and {'low': known['window'][0], 'high': known['window'][1],
                      **{name: known[name] for name in ('charge_kw', 'discharge_kw', 'grid_kw', 'assumed')}}


def _mode(result, chosen):
    """What the storage does: ``{value, options}``. Where nothing is sold at the exchange only the grid is a question."""
    sold = result['exchange']
    mode = chosen.get(inputs.MODE, result['tables'][sold['key'] if sold else 'fixed']['mode'])
    return {'value': mode, 'options': list(MODES)} if sold else \
        {'value': without_sale(mode), 'options': ['solar', 'grid']}


def _has_storage(result):
    table = result['tables'][result['own'] or 'fixed']
    return table['sizes'][table['now']] > 0


def _bars(result):
    order = BARS if result['steerable'] else [*(key for key in BARS if key != 'section14a'), 'section14a']
    return sorted(result['tariffs'], key=lambda row: order.index(row['key']))


def _flat(last, chosen, eur):
    """``{case, eur}`` of the flat reduction of section 14a in a year, with ``case`` as ``inputs.flat_reduction`` tells
    it: only while that is 'open' the bars count it at the tariffs of section 14a alone, else at every one. None without
    a device to dim, outside Germany and without an amount."""
    own = Tariff(last['own']['kind'], tuple(last['own']['by_hour']))
    case = inputs.flat_reduction(own, last['grid_fee'], chosen)
    if not (case and eur and last['germany'] and last['result']['steerable']):
        return None
    return {'case': case, 'eur': eur}


def _result(last, chosen, fields, base_w, findings):
    result, fee_known = last['result'], 'marketing_fee_eur' in chosen
    selected = result['own'] or 'fixed'
    table = result['tables'][selected]
    has_storage, days = _has_storage(result), result['period']['days']
    curtailed = _curtailed(last['curtailed'], last['usual']['never_feeds_in'])
    unclear = curtailed is None and _curtailed_open(last['curtailed'])
    known = not unclear and (curtailed is None or curtailed['counted'])
    best = _best(result, curtailed)
    return {'period': result['period'], 'months': round(days / DAYS_PER_MONTH),
            'own': result['own'], 'selected': selected, 'load': result['load'], 'solar': result['solar'],
            'has_solar': result['solar'] > 0, 'has_storage': has_storage, 'tariffs': _bars(result),
            'steerable': result['steerable'], 'sun_unknown': result['sun_unknown'],
            'solar_missing': result['solar_missing'], 'curtailed': curtailed,
            'curtailed_open': unclear,
            # Without the feed-in in the dashboard the surplus passes for consumption.
            'export_missing': last['curtailed'].get('reason') == 'no_export',
            'saved': _money(last, fields['fixed_price_ct']['value'], findings), 'proof': result['proof'],
            'exchange': _exchange(last, fee_known), 'flat': _flat(last, chosen, fields['reduction_eur']['value']),
            # A storage that is planned at changing prices brings less in everyday life than in the bars.
            'foreseen': any(_foreseen(last, 'year').values()),
            'tables': {key: _table(value, known) for key, value in result['tables'].items()},
            'storage': _storage(last['storage']),
            'work': result['work'] if has_storage else [],
            'too_small': _too_small(result['work'], table) if has_storage else [],
            'tiles': {'what_if': _what_if_tile(best, table),
                      'tariff': {span: _tariff_tile(last, span, fee_known) for span in SPANS}},
            'best': best, 'feed': _feed(result['feed']),
            'base_share': _base_share(result, base_w),
            'selling_keys': [key for key, value in result['tables'].items() if value['exchange']]}


def what_if_view(last, chosen, market, germany, checking, base_w=None, findings=()):
    """``last``: the stored form of the last run (None before the first), ``chosen``: the assumptions the person set,
    ``market``: ``{consent, loaded, failed}``, ``base_w``: what always runs, as the plant check found it, ``findings``:
    what it found and the person did not hide."""
    own = Tariff(last['own']['kind'], tuple(last['own']['by_hour'])) if last else Tariff('unknown')
    status = 'collecting' if last is None else 'missing' if last['missing'] else 'ready'
    result = last['result'] if last else None
    # What is usual to pay depends on what the house has today.
    house = (result['solar'] > 0, _has_storage(result)) if result else (True, True)
    fields = inputs.assumption_view(own, chosen, *house, **(last['usual'] if last else {}))
    shown = _result(last, chosen, fields, base_w, findings) if status == 'ready' else None
    return {'status': status, 'checking': checking, 'computed_at': last and last['computed_at'],
            'missing': last and last['missing'], 'problems': last['problems'] if last else [], 'germany': germany,
            'market': market, 'tariff': {'state': last['tariff'] if last else 'unknown', 'kind': own.kind},
            'assumptions': fields,
            'limits': {name: list(bounds) for name, bounds in inputs.LIMITS.items()},
            'mode': shown and _mode(result, chosen), 'result': shown}


def what_if_summary(last):
    """For the start page: what the system saves in a year, None unless a whole year was measured at today's price."""
    if not last or last['missing'] or last['tariff'] != 'recognised':
        return None
    result = last['result']
    if not result['period']['whole_year'] or not result['saved'] or result['saved']['year'] <= 0:
        return None
    return {'saved_year': result['saved']['year']}
