"""What the panel shows of the what-if calculation: the money of the head, the two tiles, the tables of both areas, the
fields of the assumptions and what is missing.

Everything derived from the stored result is worked out here; the panel only looks it up and formats it."""
from datetime import date, timedelta

from ..whatif import inputs
from ..whatif.report import MONTH_DAYS
from ..whatif.year import Tariff

SPANS = ('year', 'month')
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
# The order of the bars of the tariffs; without a device to dim, section 14a goes last.
BARS = ('fixed', 'dynamic', 'section14a', 'marketing', 'own')


def _added(table):
    """The steps of more storage in kWh, the first being 0."""
    return [round(size - table['sizes'][table['now']], 1) for size in table['sizes'][table['now']:]]


def _table(table):
    now = table['now']
    result = {'solar': table['solar'], 'sizes': table['sizes'], 'now': now, 'added': _added(table),
              # Only then most of what more solar brings comes in spring and summer.
              'surplus_paid': table['surplus_paid']}
    for span in SPANS:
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


def _without(own, cheapest):
    """What today's tariff has and the cheapest one is without: direct marketing or section 14a, None for another one."""
    if own == 'marketing' and cheapest == 'section14a':
        return 'marketing'
    return 'section14a' if own in ('section14a', 'marketing') and cheapest == 'dynamic' else None


def _tariff_tile(result, span):
    """What the tile and the area of the tariffs say, None with nothing to compare.

    ``case``: another tariff is clearly cheaper ('cheaper', with ``without`` as in ``_without``), else today's is clearly
    cheaper than the fixed price ('beats_fixed'), else neither ('fits'); 'unknown' names the cheapest while today's is
    unknown. ``value``: the difference in EUR; ``good``: the tariffs the bars mark."""
    # Without a device to dim, section 14a is only shown, never named.
    costs = {row['key']: row[span] for row in result['tariffs'] if result['steerable'] or row['key'] != 'section14a'}
    if len(costs) < 2:
        return None

    def tile(case, key, value=None, good=None, without=None):
        return {'case': case, 'key': key, 'value': value, 'without': without, 'good': good or [key]}

    cheapest = min(costs, key=costs.get)
    own = result['own']
    if own is None:
        return tile('unknown', cheapest, good=[key for key, cost in costs.items() if cost == costs[cheapest]])
    days = result['period']['days'] if span == 'year' else MONTH_DAYS
    limit = max(CLEAR_SHARE * costs[own], CLEAR_EUR * days / 365)
    if costs[own] - costs[cheapest] >= limit:
        return tile('cheaper', cheapest, costs[own] - costs[cheapest],
                    [key for key, cost in costs.items() if costs[own] - cost >= limit], _without(own, cheapest))
    ahead = costs['fixed'] - costs[own]
    return tile('beats_fixed', own, ahead) if ahead >= limit else tile('fits', own)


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
    """What the system saves; None without a saving, or while today's price cannot be calculated. ``price_ct``: the
    fixed price of the page."""
    saved = last['result']['saved']
    if not saved or saved['year'] <= 0 or last['tariff'] == 'needs_market':
        return None
    # With a tariff that cannot be calculated the fixed price stands in for it, and the page says so.
    price = None if last['tariff'] == 'recognised' else price_ct
    # In a dark month the losses of the storage can outweigh the saving; the page then says 0 €.
    return {'year': saved['year'], 'month': max(0, saved['month']), 'price_ct': price,
            'too_high': _too_high(last['result']['period'], findings)}


def _curtailed(found, never_feeds_in):
    """``{counted, kwh, needs}`` of the solar power that nothing took and the figures count, None without any worth a
    word. ``counted``: False when nobody can say how much it was, so what a storage brings is unknown; ``needs`` says what
    is missing for it: 'sun', 'size' or 'storage', the counter of a storage behind the modules."""
    if found.get('reason') == 'own_storage' and never_feeds_in:
        return {'counted': False, 'kwh': 0., 'needs': 'storage'}
    if found['state'] in ('unknown', 'none'):
        return None
    return {'counted': found['state'] != 'uncounted', 'kwh': found['kwh'], 'needs': found['needs']}


def _has_storage(result):
    table = result['tables'][result['own'] or 'fixed']
    return table['sizes'][table['now']] > 0


def _bars(result):
    order = BARS if result['steerable'] else [*(key for key in BARS if key != 'section14a'), 'section14a']
    return sorted(result['tariffs'], key=lambda row: order.index(row['key']))


def _result(last, price_ct, germany, base_w, findings):
    result = last['result']
    selected = result['own'] or 'fixed'
    table = result['tables'][selected]
    has_storage = _has_storage(result)
    curtailed = _curtailed(last['curtailed'], last['usual']['never_feeds_in'])
    best = _best(result, curtailed)
    selling = ['marketing'] + (['own'] if last['selling'] else [])
    return {'period': result['period'], 'months': round(result['period']['days'] / DAYS_PER_MONTH),
            'own': result['own'], 'selected': selected, 'load': result['load'], 'solar': result['solar'],
            'has_solar': result['solar'] > 0, 'has_storage': has_storage, 'tariffs': _bars(result),
            'steerable': result['steerable'], 'sun_unknown': result['sun_unknown'],
            'solar_missing': result['solar_missing'], 'curtailed': curtailed,
            # Without the feed-in in the dashboard the surplus passes for consumption.
            'export_missing': last['curtailed'].get('reason') == 'no_export',
            'saved': _money(last, price_ct, findings), 'proof': result['proof'],
            'tables': {key: _table(value) for key, value in result['tables'].items()},
            'work': result['work'] if has_storage else [],
            'too_small': _too_small(result['work'], table) if has_storage else [],
            'tiles': {'what_if': _what_if_tile(best, table),
                      'tariff': {span: _tariff_tile(result, span) for span in SPANS}},
            'best': best, 'feed': _feed(result['feed']),
            'base_share': _base_share(result, base_w),
            'selling_keys': [key for key in selling if germany and key in result['tables']]}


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
    return {'status': status, 'checking': checking, 'computed_at': last and last['computed_at'],
            'missing': last and last['missing'], 'problems': last['problems'] if last else [], 'germany': germany,
            'market': market, 'tariff': {'state': last['tariff'] if last else 'unknown', 'kind': own.kind},
            'assumptions': fields,
            'limits': {name: list(bounds) for name, bounds in inputs.LIMITS.items()},
            'result': _result(last, fields['fixed_price_ct']['value'], germany, base_w, findings)
                      if status == 'ready' else None}


def what_if_summary(last):
    """For the start page: what the system saves in a year, None unless a whole year was measured at today's price."""
    if not last or last['missing'] or last['tariff'] != 'recognised':
        return None
    result = last['result']
    if not result['period']['whole_year'] or not result['saved'] or result['saved']['year'] <= 0:
        return None
    return {'saved_year': result['saved']['year']}
