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


def tiles(stored, today, chosen=None, /, storage=None, **costs):
    """The tariff tiles for ``{tariff: (year, month)}`` with today's tariff ``today``; ``storage``: ``{tariff: (year,
    month)}`` that today's storage brings, nothing where it is not named."""
    stored['result']['own'] = today
    for key, table in stored['result']['tables'].items():
        table['year'][0][0], table['month'][0][0] = (-value for value in (storage or {}).get(key, (0, 0)))
    stored['result']['tariffs'] = [{'key': key, 'year': year, 'month': month} for key, (year, month) in costs.items()]
    return view(stored, chosen)['result']['tiles']['tariff']


def tile(case, key, value=None, good=None, without=None):
    return {'case': case, 'key': key, 'value': value, 'without': without, 'good': [key] if good is None else good}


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


@pytest.mark.parametrize('brings, steady, year, month', (
    # 15 % of what the storage brings at prices that change comes of knowing them: so much more it takes.
    ((400, 40), (300, 30), tile('fits', 'fixed'), tile('fits', 'fixed')),
    ((330, 38), (200, 20), tile('cheaper', 'dynamic', 100), tile('cheaper', 'dynamic', 10)),
    # At most what it brings more than at the fixed price: keeping the surplus for the evening takes no foresight.
    ((400, 40), (351, 35), tile('cheaper', 'dynamic', 100), tile('cheaper', 'dynamic', 10)),
    ((400, 40), (900, 90), tile('cheaper', 'dynamic', 100), tile('cheaper', 'dynamic', 10))))
def test_a_changing_price_is_not_called_cheaper_for_what_only_comes_of_knowing_weather_and_prices(
        brings, steady, year, month):
    storage = {'dynamic': brings, 'fixed': steady}
    answer = tiles(last(), 'fixed', storage=storage, fixed=(1000, 80), dynamic=(900, 70))
    assert answer == {'year': year, 'month': month}
    # The other way round, today's changing price has to be so far ahead of the fixed one; that one is never named instead.
    ahead = {span: tile('beats_fixed', 'dynamic', value['value']) if value['value'] else tile('fits', 'dynamic')
             for span, value in answer.items()}
    assert tiles(last(), 'dynamic', storage=storage, fixed=(1000, 80), dynamic=(900, 70)) == ahead


def test_between_two_changing_prices_only_the_difference_counts():
    storage = {'dynamic': (1000, 100), 'section14a': (1300, 130), 'marketing': (1500, 150)}
    costs = {'fixed': (2000, 200), 'dynamic': (1500, 150), 'marketing': (1420, 142)}
    # 50 € and 15 % of the 300 € that the storage brings more there.
    answer = tiles(last(), 'dynamic', storage=storage, **costs, section14a=(1406, 140))
    assert answer['year'] == tile('beats_fixed', 'dynamic', 500)
    answer = tiles(last(), 'dynamic', storage=storage, **costs, section14a=(1405, 140))
    assert answer['year'] == tile('cheaper', 'section14a', 95)
    # Of two that are cheaper the one is named that is ahead without foresight: 1360 + 225 € against 1370 + 195 €.
    costs['marketing'] = (1360, 136)
    answer = tiles(last(), 'dynamic', storage=storage, **costs, section14a=(1370, 137))
    assert answer['year'] == tile('cheaper', 'section14a', 130, ['marketing', 'section14a'])
    # Nor does it decide while today's tariff is unknown.
    answer = tiles(last(), None, storage=storage, **costs, section14a=(1370, 137))
    assert answer['year'] == tile('unknown', 'section14a')


def test_selling_at_the_exchange_takes_no_less_foresight_than_the_same_price_without_it():
    # A storage that mixes loses the premium, so it hardly brings more than at the fixed price. It still plans with
    # changing prices: the 100 € are not named here, as 50 € and the 63 € of section 14a are more.
    storage = {'fixed': (300, 30), 'dynamic': (400, 40), 'section14a': (420, 42), 'marketing': (310, 31), 'own': (305, 30)}
    costs = {'fixed': (1000, 100), 'dynamic': (1010, 101), 'section14a': (890, 90), 'marketing': (900, 91)}
    assert tiles(last(), 'fixed', storage=storage, **costs) == {'year': tile('fits', 'fixed'), 'month': tile('fits', 'fixed')}
    # Without a device to dim it is the dynamic price that counts, 50 and 60 €.
    costs['marketing'] = (889, 88)
    assert tiles(last(steerable=False), 'fixed', storage=storage, **costs)['year'] == tile('cheaper', 'marketing', 111)
    # Today's tariff is no different: who sells at the dynamic price already lacks only the 3 € between the two.
    costs.update(marketing=(947, 94), section14a=(1200, 120), own=(1000, 100))
    assert tiles(last(kind='dynamic', selling=True), 'own', storage=storage, **costs)['year'] == tile(
        'cheaper', 'section14a', 53, ['marketing'])


def test_the_flat_reduction_is_worth_a_word_while_nobody_said_whether_the_house_gets_it():
    def flat(chosen=None, **run):
        return view(last(**run), chosen)['result']['flat']

    assert flat() == flat(kind='dynamic') == flat(kind='unknown') == flat(market=False) == {'case': 'open', 'eur': 125.}
    assert flat({'reduction_eur': 160.}) == {'case': 'open', 'eur': 160.}
    assert flat(grid_fee='modul1') == flat({'reduced': True}) == {'case': 'known', 'eur': 125.}
    # Nothing to say without a device to dim, abroad, with the other reduction of module 2 and without an amount.
    assert flat(steerable=False) is flat(germany=False) is flat(grid_fee='modul2') is flat({'reduction_eur': 0.}) is None
    stored = last(kind='dynamic')
    stored['own']['by_hour'][:6] = [.12] * 6
    assert view(stored)['result']['flat'] == {'case': 'sure', 'eur': 125.}


def test_a_house_with_the_flat_reduction_is_not_told_that_section_14a_brings_it():
    def costs(**run):
        return {row['key']: row['year'] for row in last(**run)['result']['tariffs']}

    open_, there = costs(), costs(grid_fee='modul1')
    assert there == {key: value - (125 if key in ('fixed', 'dynamic') else 0) for key, value in open_.items()}


@pytest.mark.parametrize('storage, foreseen', (
    ({'dynamic': (400, 40), 'fixed': (300, 30)}, True), ({'dynamic': (400, 40), 'fixed': (400, 40)}, False), ({}, False)))
def test_the_view_says_whether_the_storage_lives_on_knowing_weather_and_prices(storage, foreseen):
    stored = last()
    tiles(stored, 'fixed', storage=storage, fixed=(1000, 80), dynamic=(900, 70))
    assert view(stored)['result']['foreseen'] is foreseen


@pytest.mark.parametrize('own, cheapest, without', [
    ('marketing', 'section14a', 'marketing'), ('marketing', 'dynamic', 'section14a'),
    ('section14a', 'dynamic', 'section14a'), ('dynamic', 'section14a', None), ('marketing', 'fixed', None)])
def test_a_tariff_that_is_cheaper_by_leaving_something_out_says_what(own, cheapest, without):
    costs = dict.fromkeys(('fixed', 'dynamic', 'section14a', 'marketing'), (1000, 90))
    costs[cheapest] = (800, 70)
    assert tiles(last(), own, **costs)['year'] == tile('cheaper', cheapest, 200, without=without)


@pytest.mark.parametrize('kind, cheapest, key, without', [
    ('dynamic', 'marketing', 'section14a', None), ('dynamic', 'section14a', 'section14a', None),
    ('dynamic', 'dynamic', 'dynamic', 'marketing'), ('dynamic', 'fixed', 'fixed', None),
    ('fixed', 'marketing', 'section14a', None), ('fixed', 'dynamic', 'dynamic', None),
    ('fixed', 'fixed', 'fixed', 'marketing'), ('hours', 'fixed', 'fixed', None)])
def test_who_sells_at_the_exchange_is_not_told_to_begin_with_it(kind, cheapest, key, without):
    costs = dict.fromkeys(('fixed', 'dynamic', 'section14a', 'marketing', 'own'), (1000, 90))
    costs[cheapest] = (800, 70)
    assert tiles(last(kind=kind, selling=True), 'own', **costs)['year'] == tile('cheaper', key, 200, [cheapest], without)
    # Without a device to dim, only the dynamic price can be new.
    if cheapest == 'marketing':
        costs['section14a'] = (700, 60)
        answer = tiles(last(kind=kind, selling=True, steerable=False), 'own', **costs)
        assert answer['year'] == tile('cheaper', 'dynamic', 200, [cheapest])


def test_a_price_by_the_hour_without_direct_marketing_is_told_of_it():
    costs = dict.fromkeys(('fixed', 'dynamic', 'section14a', 'own'), (1000, 90))
    assert tiles(last(kind='hours'), 'own', **costs, marketing=(800, 70))['year'] == tile('cheaper', 'marketing', 200)


@pytest.mark.parametrize('chosen, without, year, month', (
    # An assumed fee of 140 € a year is 12 € a month: without it today's tariff would be the cheaper one.
    ({}, (900, 80), tile('fee', 'marketing', good=[]), tile('fee', 'marketing', good=[])),
    ({'marketing_fee_eur': 140.}, (900, 80), tile('cheaper', 'section14a', 100, without='marketing'),
     tile('cheaper', 'section14a', 10, without='marketing')),
    # Even for nothing direct marketing would cost as much or more.
    ({}, (860, 78), tile('cheaper', 'section14a', 140, without='marketing'),
     tile('cheaper', 'section14a', 12, without='marketing')),
    # Too close with and without the fee.
    ({}, (980, 88), tile('beats_fixed', 'marketing', 500), tile('beats_fixed', 'marketing', 60))))
def test_nothing_is_called_cheaper_only_because_of_a_fee_that_nobody_entered(chosen, without, year, month):
    answer = tiles(last(), 'marketing', chosen, fixed=(1500, 150), dynamic=(1400, 140), section14a=without,
                   marketing=(1000, 90))
    assert answer == {'year': year, 'month': month}


def test_an_assumed_fee_that_both_tariffs_hold_changes_nothing():
    stored = last(kind='dynamic', selling=True)
    costs = {'fixed': (2000, 160), 'dynamic': (1200, 95), 'section14a': (1150, 92), 'marketing': (1000, 80), 'own': (1100, 90)}
    # Against today's 1100 € the 50 € and more of section 14a would only be the fee.
    assert tiles(stored, 'own', **costs)['year'] == tile('cheaper', 'section14a', 100, ['marketing'])
    costs['section14a'] = (1040, 82)
    assert tiles(stored, 'own', **costs)['year'] == tile('cheaper', 'section14a', 100, ['marketing'])
    assert tiles(stored, 'own', {'marketing_fee_eur': 140.}, **costs)['year'] == tile(
        'cheaper', 'section14a', 100, ['section14a', 'marketing'])


def test_no_tariff_is_the_cheapest_while_the_assumed_fee_decides_between_two():
    # Who sells at a fixed price pays less with the dynamic one whatever the fee is. With the assumed 140 € the fixed price
    # without selling would be cheaper still, without a fee it would not.
    stored = last(kind='fixed', selling=True, steerable=False)
    costs = {'fixed': (400, 40), 'dynamic': (600, 60), 'marketing': (440, 44), 'own': (500, 50)}
    assert tiles(stored, 'own', **costs) == {'year': tile('fee', 'own', good=[]), 'month': tile('fee', 'own', good=[])}
    assert tiles(stored, 'own', {'marketing_fee_eur': 140.}, **costs)['year'] == tile(
        'cheaper', 'fixed', 100, ['fixed', 'marketing'], 'marketing')
    # Neither does it depend on the fee when the dynamic price is the cheapest with it as well.
    assert tiles(stored, 'own', **{**costs, 'fixed': (450, 45)})['year'] == tile('cheaper', 'dynamic', 60, ['marketing'])


def sold(there, instead, chosen=None, **house):
    """What the view says of selling at the exchange; ``there`` and ``instead``: ``(EUR paid, EUR earned)`` of the year."""
    stored = last(days=40, **house)
    exchange = stored['result']['exchange']
    stored['result']['tables'][exchange['key']]['use_year'][0][0] = [0, there[0], 0, there[1], 0, 0, 0]
    exchange['instead']['year'] = dict(zip(('spent', 'earned'), instead))
    return view(stored, chosen)['result']['exchange']


@pytest.mark.parametrize('there, instead, expected', (
    # Every number is rounded once, so that they add up on the page.
    ((500.4, 300.4), (400.6, 100.6), {'earned': 300, 'instead': 101, 'more': 100, 'left': 99}),
    ((390., 120.), (400., 100.), {'earned': 120, 'instead': 100, 'more': -10, 'left': 30}),
    ((420., 90.), (400., 100.), {'earned': 90, 'instead': 100, 'more': 20, 'left': -30}),
    # Where nothing is fed in there is nothing to say.
    ((400.2, .3), (400., .4), None)))
def test_what_selling_at_the_exchange_brings_against_the_feed_in_rate(there, instead, expected):
    assert sold(there, instead)['year'] == expected


def test_the_comparison_with_the_exchange_says_whether_the_house_sells_there_and_the_fee_is_known():
    amounts = (0., 0.), (0., 0.)
    today = sold(*amounts, {'marketing_fee_eur': 60.}, kind='dynamic', selling=True)
    assert (today['sells_today'], today['fee_known']) == (True, True)
    other = sold(*amounts)
    assert (other['sells_today'], other['fee_known']) == (False, False)
    assert view(last(days=40, market=False))['result']['exchange'] is None


@pytest.mark.parametrize('house, premium', (({'mode': 'sell'}, True), ({'mode': 'both'}, False),
                                            # Nothing mixes without a storage.
                                            ({'mode': 'both', 'storage': False}, True)))
def test_the_comparison_with_the_exchange_says_whether_the_market_premium_is_in_it(house, premium):
    assert view(last(days=40, **house))['result']['exchange']['premium'] is premium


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


@pytest.mark.parametrize('year, month, summary', ((400, -6, {'saved_year': 400}), (-40, -6, None), (0, 0, None)))
def test_what_costs_more_than_it_saves_is_shown_and_only_a_saving_reaches_the_start_page(year, month, summary):
    stored = last()
    stored['result']['saved'] = {'year': year, 'month': month}
    stored['result']['tables']['fixed']['year'][1][-1] = -25.4
    answer = view(stored)['result']
    assert answer['saved'] == {'year': year, 'month': month, 'price_ct': None,
                               'too_high': {'year': None, 'month': None}}
    assert answer['tables']['fixed']['year'][1][-1] == -25
    assert what_if_summary(stored) == summary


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


def test_no_money_without_today_s_price_or_without_a_system():
    stored = last(state='needs_market')
    assert view(stored)['result']['saved'] is None and what_if_summary(stored) is None
    assert view(last(solar=False, storage=False))['result']['saved'] is None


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
    ('none', 3., None), ('unknown', 0., None), ('unclear', None, None),
    ('unwanted', 120., {'counted': True, 'kwh': 120., 'needs': None}),
    ('limited', 80., {'counted': True, 'kwh': 80., 'needs': None}),
    ('uncounted', None, {'counted': False, 'kwh': None, 'needs': 'sun'})))
def test_the_view_says_how_much_solar_power_nothing_took(state, kwh, shown):
    needs = 'sun' if state in ('uncounted', 'unclear') else None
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


@pytest.mark.parametrize('never, shown', ((True, {'counted': False, 'kwh': None, 'needs': 'storage'}), (False, None)))
def test_a_storage_behind_the_modules_hides_what_stays_unused_only_in_a_house_that_never_feeds_in(never, shown):
    stored = last(curtailed={'state': 'unknown', 'reason': 'own_storage'}, never=never)
    stored['result']['best'] = {'solar': 0, 'storage': 10, 'year': 100, 'paid': 9.}
    answer = view(stored)['result']
    assert answer['curtailed'] == shown and (answer['best'] is None) == never


@pytest.mark.parametrize('reason, missing', (('no_export', True), ('no_grid', False)))
def test_the_view_says_when_the_dashboard_lacks_the_feed_in(reason, missing):
    answer = view(last(curtailed={'state': 'unknown', 'reason': reason}))['result']
    assert answer['export_missing'] == missing and answer['curtailed'] is None


@pytest.mark.parametrize('found, unclear', (
    ({**NOT_CURTAILED, 'state': 'unclear', 'needs': 'sun', 'kwh': None}, True),
    ({'state': 'unknown', 'reason': 'no_battery'}, True), ({'state': 'unknown', 'reason': 'whole_kwh'}, True),
    ({'state': 'unknown', 'reason': 'own_storage'}, True), ({'state': 'unknown', 'reason': 'no_export'}, False),
    ({'state': 'unknown', 'reason': 'no_producers'}, False), (NOT_CURTAILED, False),
    ({**NOT_CURTAILED, 'state': 'uncounted', 'needs': 'sun', 'kwh': None}, False),
))
def test_what_nothing_took_is_not_given_while_nobody_knows_what_there_was(found, unclear):
    answer = view(last(days=40, curtailed=found))['result']
    unused = answer['tables']['fixed']['use_year'][0][0]['unused']
    assert answer['curtailed_open'] == unclear
    assert (unused is None) == (unclear or found.get('state') == 'uncounted')


@pytest.mark.parametrize('selling', (False, True))
def test_without_an_extension_nothing_changes_for_any_tariff(selling):
    result = view(last(days=40, selling=selling))['result']
    for key, table in result['tables'].items():
        for span in ('year', 'month'):
            assert table[span][0][table['now']] == 0, (key, span)
            today = table['use_' + span][0][0]
            assert today['work'] == {'case': 'same', 'value': 0}, (key, span)


def used(storage, *cells):
    """The view's flows of today's storage and the next steps, stored with these kWh given."""
    stored = last(days=40, storage=storage)
    table = stored['result']['tables']['fixed']
    row = table['use_year'][0]
    for index, given in enumerate(cells):
        row[index] = [0, 0, 0, 0, 0, given, 0]
    return view(stored)['result']['tables']['fixed']['use_year'][0]


def test_the_same_work_on_more_kwh_is_less_per_kwh():
    # 10, 15, 20 and 25 kWh: the same kWh given, 2 % less per kWh, and under 2 %.
    today, bigger, far, near = used(True, 1000, 1000, 1960, 2470)
    assert (today['per_kwh'], bigger['per_kwh']) == (100, 67)
    assert bigger['work'] == {'case': 'less', 'value': 33}
    assert far['work'] == {'case': 'less', 'value': 2}
    assert near['work'] == {'case': 'same', 'value': 1}


def test_without_a_storage_there_is_nothing_of_today_to_compare_with():
    today, bigger = used(False, 0, 500)[:2]
    assert [today[name] for name in ('given', 'high_hours', 'per_kwh', 'work')] == [None] * 4
    assert (bigger['per_kwh'], bigger['work']) == (100, None)


@pytest.mark.parametrize('selling, chosen, value, options', (
    (False, {}, 'grid', ['solar', 'grid']),
    (False, {'storage_mode': 'both'}, 'grid', ['solar', 'grid']),
    (False, {'storage_mode': 'sell'}, 'solar', ['solar', 'grid']),
    # Without a choice of the person the one that the calculation found cheapest.
    (True, {}, 'sell', ['solar', 'grid', 'sell', 'both']),
    (True, {'storage_mode': 'both'}, 'both', ['solar', 'grid', 'sell', 'both']),
))
def test_what_the_storage_may_do_is_offered_as_far_as_something_can_be_sold(selling, chosen, value, options):
    stored = last(days=40, selling=selling, market=selling)
    assert view(stored, chosen)['mode'] == {'value': value, 'options': options}
