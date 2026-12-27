"""What the panel gets of a stored calculation: everything derived is worked out here."""
import pytest

from custom_components.eos_energiezentrale.energy.views.what_if import what_if_summary, what_if_view

from helpers.whatif import NOT_CURTAILED, last_run as last

MARKET = {'consent': True, 'loaded': True, 'failed': False}


def view(stored, chosen=None):
    return what_if_view(stored, chosen or {}, MARKET, True, False)


def test_the_tables_carry_what_the_page_would_otherwise_work_out():
    result = view(last())['result']
    table = result['tables']['fixed']
    now = table['now']
    assert table['added'] == [0, 5, 10, 15] and table['sizes'][now] == 10.
    for row, curve, storage in zip(table['year'], table['curve_year'], table['storage_year']):
        assert curve[0] == 0 and curve == [value - row[0] for value in row]
        assert storage == [value - row[now] for value in row[now:]]
    assert len(result['too_small']) == 5 and len(result['too_small'][0]) == 4
    # A bigger storage is too small on no more days.
    assert all(counts == sorted(counts, reverse=True) for counts in result['too_small'])
    assert result['feed']['constant_verdict'][0] == 'good'


def tiles(stored, today, /, **costs):
    """The tariff tiles for ``{tariff: (year, month)}`` with today's tariff ``today``."""
    stored['result']['own'] = today
    stored['result']['tariffs'] = [{'key': key, 'year': year, 'month': month} for key, (year, month) in costs.items()]
    return view(stored)['result']['tiles']['tariff']


def tile(case, key, value=None, good=None, without=None):
    return {'case': case, 'key': key, 'value': value, 'without': without, 'good': good or [key]}


def test_another_tariff_is_named_only_when_it_is_clearly_cheaper():
    stored = last()
    # At least 50 € in a year, in the month its share of 4.11 €; the bars mark every tariff that much cheaper.
    answer = tiles(stored, 'fixed', fixed=(1000, 80), dynamic=(951, 76), section14a=(950, 75))
    assert answer == {'year': tile('cheaper', 'section14a', 50), 'month': tile('cheaper', 'section14a', 5)}
    # From 3 % of today's costs on.
    answer = tiles(stored, 'fixed', fixed=(2000, 160), dynamic=(1945, 150))
    assert answer == {'year': tile('fits', 'fixed'), 'month': tile('cheaper', 'dynamic', 10)}


def test_a_tariff_that_fits_says_what_it_saves_against_the_fixed_price():
    # Without direct marketing 6 € cheaper, which is no reason to give it up.
    answer = tiles(last(), 'marketing', fixed=(2000, 90), dynamic=(1500, 70), section14a=(1394, 60), marketing=(1400, 60))
    assert answer == {'year': tile('beats_fixed', 'marketing', 600), 'month': tile('beats_fixed', 'marketing', 30)}


@pytest.mark.parametrize('own, cheapest, without', [
    ('marketing', 'section14a', 'marketing'), ('marketing', 'dynamic', 'section14a'),
    ('section14a', 'dynamic', 'section14a'), ('dynamic', 'section14a', None), ('marketing', 'fixed', None)])
def test_a_tariff_that_is_cheaper_by_leaving_something_out_says_what(own, cheapest, without):
    costs = dict.fromkeys(('fixed', 'dynamic', 'section14a', 'marketing'), (1000, 90))
    costs[cheapest] = (800, 70)
    assert tiles(last(), own, **costs)['year'] == tile('cheaper', cheapest, 200, without=without)


def test_without_a_device_to_dim_section_14a_is_shown_last_and_never_named():
    stored = last(steerable=False)
    answer = tiles(stored, 'fixed', fixed=(2000, 160), dynamic=(1800, 150), section14a=(1000, 80), marketing=(1700, 140))
    assert answer == {'year': tile('cheaper', 'marketing', 300, ['dynamic', 'marketing']),
                      'month': tile('cheaper', 'marketing', 20, ['dynamic', 'marketing'])}
    assert [row['key'] for row in view(stored)['result']['tariffs']] == ['fixed', 'dynamic', 'marketing', 'section14a']


def test_the_view_says_when_the_sun_of_the_country_is_missing():
    assert view(last(solar=False, sun=False))['result']['sun_unknown']
    assert not view(last(solar=False))['result']['sun_unknown']


def test_the_view_passes_on_a_missing_solar_system():
    stored = last()
    assert not view(stored)['result']['solar_missing']
    stored['result']['solar_missing'] = True
    assert view(stored)['result']['solar_missing']


def test_the_share_of_a_shorter_time_and_nothing_to_compare():
    stored = last()
    stored['result']['period']['days'] = 90
    # 90 of 365 days of 50 € are 12.33 €.
    assert tiles(stored, 'fixed', fixed=(300, 80), dynamic=(285, 80))['year'] == tile('cheaper', 'dynamic', 15)
    assert tiles(stored, 'fixed', fixed=(300, 80), dynamic=(290, 80))['year'] == tile('fits', 'fixed')
    assert tiles(stored, 'fixed', fixed=(300, 80))['year'] is None


def test_a_first_system_costs_more():
    def usual(stored, chosen=None):
        shown = view(stored, chosen)['assumptions']
        return shown['solar_cost_eur'], shown['storage_cost_eur']

    solar, storage = usual(last())
    assert (solar['usual'], storage['usual']) == (1000, 300)
    solar, storage = usual(last(solar=False, storage=False))
    assert (solar['value'], storage['value']) == (1400, 500)
    # What the person set stays, and the usual value stays that of the house.
    solar, storage = usual(last(storage=False), {'storage_cost_eur': 400.})
    assert solar['value'] == 1000 and storage == {'value': 400, 'usual': 500, 'recognised': False}


def test_a_month_that_cost_more_saves_nothing():
    stored = last()
    stored['result']['saved'] = {'year': 400, 'month': -6}
    assert view(stored)['result']['saved'] == {'year': 400, 'month': 0, 'price_ct': None,
                                               'too_high': {'year': None, 'month': None}}


def test_an_unknown_tariff_compares_without_a_saving():
    stored = last(state='unknown', kind='unknown')
    answer = view(stored, {'fixed_price_ct': 40.})
    assert answer['result']['own'] is None and answer['result']['selected'] == 'fixed'
    costs = {row['key']: row['year'] for row in answer['result']['tariffs']}
    assert answer['result']['tiles']['tariff']['year'] == tile('unknown', min(costs, key=costs.get))
    assert answer['result']['saved']['price_ct'] == 40.
    assert what_if_summary(stored) is None


def test_the_mean_of_the_own_prices_stands_in_for_a_tariff_that_follows_the_exchange_abroad():
    stored = last(state='abroad', kind='unknown', germany=False, market=False, price_ct=21.4)
    answer = view(stored)
    assert answer['assumptions']['fixed_price_ct'] == {'value': 21.4, 'usual': 21.4, 'recognised': False}
    assert answer['result']['saved']['price_ct'] == 21.4
    assert view(stored, {'fixed_price_ct': 30.})['result']['saved']['price_ct'] == 30.


def test_the_recommendation_and_the_summary_need_a_year():
    stored = last()
    stored['result']['best'] = {'solar': 4, 'storage': 0, 'year': 300, 'paid': 9.}
    table = stored['result']['tables']['fixed']
    tile = view(stored)['result']['tiles']['what_if']
    assert tile['year'] == round(table['year'][2][table['now']]) and tile['month'] == round(table['month'][2][table['now']])
    stored['result']['best'] = {'solar': 0, 'storage': 10, 'year': 100, 'paid': 9.}
    assert view(stored)['result']['tiles']['what_if']['year'] == round(table['year'][0][table['now'] + 2])
    assert what_if_summary(stored) == {'saved_year': stored['result']['saved']['year']}
    short = last(days=100)
    short['result']['best'] = stored['result']['best']
    answer = view(short)['result']
    assert answer['tiles']['what_if'] is None and answer['best'] is None and answer['months'] == 3
    assert what_if_summary(short) is None


def test_no_money_without_today_s_price_or_without_a_saving():
    stored = last(state='needs_market')
    assert view(stored)['result']['saved'] is None and what_if_summary(stored) is None
    stored = last()
    stored['result']['saved'] = {'year': 0, 'month': 0}
    assert view(stored)['result']['saved'] is None and what_if_summary(stored) is None


def test_before_the_first_run_and_with_something_missing():
    answer = what_if_view(None, {}, MARKET, True, True)
    assert (answer['status'], answer['result'], answer['checking']) == ('collecting', None, True)
    assert answer['assumptions']['fixed_price_ct']['value'] == 35.
    stored = last()
    stored.update(missing={'code': 'gaps'}, result=None)
    assert (view(stored)['status'], view(stored)['result']) == ('missing', None)
    assert what_if_summary(stored) is None


def test_without_a_storage_there_is_no_day_strip():
    result = view(last(storage=False))['result']
    assert not result['has_storage'] and result['work'] == [] and result['too_small'] == []


def test_the_base_load_is_said_as_a_fraction_of_a_whole_year():
    stored = last()
    stored['result']['load'] = 4000
    days = stored['result']['period']['days']

    def share(base_w):
        return what_if_view(stored, {}, MARKET, True, False, base_w)['result']['base_share']

    def watts(part):
        return part * 4000 * 365 / days / 8.76

    assert share(watts(.2)) == {'fraction': 'fifth', 'about': 'even'}
    assert share(watts(.22)) == {'fraction': 'fifth', 'about': 'over'}
    assert share(watts(.48)) == {'fraction': 'half', 'about': 'even'}
    assert share(watts(.3)) == {'fraction': 'third', 'about': 'under'}
    assert [share(watts(.05)), share(watts(.9)), share(None)] == [None] * 3
    short = last(days=100)
    assert what_if_view(short, {}, MARKET, True, False, 300.)['result']['base_share'] is None


def finding(subject, code='storage_in_yield', until=None):
    return {'check': 'M2', 'state': 'finding', 'code': code, 'subject': subject,
            'numbers': {'until': until} if until else {}}


def too_high(*findings):
    answer = what_if_view(last(), {}, MARKET, True, False, findings=findings)
    return answer['result']['saved']['too_high']


def test_a_storage_counted_as_yield_is_named_for_the_spans_with_its_days():
    # The year of the invented house is 1 May 2025 to 30 April 2026, its last month starts on 1 April.
    shed, roof = {'name': 'Schuppen', 'until': '2026-03-31'}, {'name': 'Dach', 'until': '2026-04-01'}
    assert too_high(finding('Schuppen', until='2026-03-31')) == {'year': shed, 'month': None}
    assert too_high(finding('Dach', until='2026-04-01')) == {'year': roof, 'month': roof}
    # Of several the first with days of the span; one that still counts has no last day.
    answer = too_high(finding('Schuppen', until='2026-03-31'), finding('Dach', 'storage_on_meter'),
                      finding('Garage', 'storage_on_meter'))
    assert answer == {'year': shed, 'month': {'name': 'Dach', 'until': None}}
    # Days before the year and other findings change nothing.
    assert too_high(finding('Dach', until='2025-04-30'), finding('Dach', 'peak_low')) == {'year': None, 'month': None}


@pytest.mark.parametrize('state, kwh, shown', (
    ('none', 3., None), ('unknown', 0., None), ('unwanted', 120., {'counted': True, 'kwh': 120., 'needs': None}),
    ('limited', 80., {'counted': True, 'kwh': 80., 'needs': None}),
    ('uncounted', 0., {'counted': False, 'kwh': 0., 'needs': 'sun'})))
def test_the_view_says_how_much_solar_power_nothing_took(state, kwh, shown):
    needs = 'sun' if state == 'uncounted' else None
    answer = view(last(curtailed={**NOT_CURTAILED, 'state': state, 'needs': needs, 'kwh': kwh}))['result']
    assert answer['curtailed'] == shown and not answer['export_missing']


@pytest.mark.parametrize('state, best, shown', (
    ('uncounted', {'solar': 0, 'storage': 10}, False), ('uncounted', {'solar': 4, 'storage': 0}, True),
    ('limited', {'solar': 0, 'storage': 10}, True), ('none', {'solar': 0, 'storage': 10}, True)))
def test_no_storage_is_recommended_while_nobody_knows_what_it_would_bring(state, best, shown):
    stored = last(curtailed={**NOT_CURTAILED, 'state': state, 'kwh': 80.})
    stored['result']['best'] = {**best, 'year': 100, 'paid': 9.}
    answer = view(stored)['result']
    assert (answer['best'] is not None, answer['tiles']['what_if'] is not None) == (shown, shown)


@pytest.mark.parametrize('never, shown', ((True, {'counted': False, 'kwh': 0., 'needs': 'storage'}), (False, None)))
def test_a_storage_behind_the_modules_hides_what_stays_unused_only_in_a_house_that_never_feeds_in(never, shown):
    stored = last(curtailed={'state': 'unknown', 'reason': 'own_storage'}, never=never)
    stored['result']['best'] = {'solar': 0, 'storage': 10, 'year': 100, 'paid': 9.}
    answer = view(stored)['result']
    assert answer['curtailed'] == shown and (answer['best'] is None) == never


@pytest.mark.parametrize('reason, missing', (('no_export', True), ('no_grid', False)))
def test_the_view_says_when_the_dashboard_lacks_the_feed_in(reason, missing):
    answer = view(last(curtailed={'state': 'unknown', 'reason': reason}))['result']
    assert answer['export_missing'] == missing and answer['curtailed'] is None
