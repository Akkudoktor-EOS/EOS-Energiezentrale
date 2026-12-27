import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.eos_energiezentrale.energy.whatif import year as y
from custom_components.eos_energiezentrale.energy.whatif.planner import Battery

from helpers.whatif import house

# A Monday; the invented local time is UTC.
MONDAY = datetime(2026, 3, 2, tzinfo=timezone.utc)


def hours(days):
    return [MONDAY + timedelta(hours=index) for index in range(24 * days)]


def local_time(moment):
    return y.day_kind(moment), moment.hour


def prices(kind, spot):
    fee = [.07] * 6 + [.18] * 11 + [.27] * 4 + [.18] * 3
    if kind == 'dynamic':
        return {hour: 1.19 * value + fee[hour.hour] for hour, value in spot.items()}
    if kind == 'fixed':
        return {hour: .33 for hour in spot}
    if kind == 'hours':
        return {hour: .24 if hour.hour < 6 else .34 for hour in spot}
    if kind == 'week':
        return {hour: .25 if y.day_kind(hour) else .24 if hour.hour < 6 else .34 for hour in spot}
    return {hour: .3 + .1 * ((int(hour.timestamp()) // 3600 * 7919) % 13) / 13 for hour in spot}


@pytest.mark.parametrize('kind', ['dynamic', 'fixed', 'hours', 'week', 'unknown'])
def test_tariff_is_read_from_prices(kind):
    rng = random.Random(1)
    spot = {hour: rng.uniform(.02, .2) for hour in hours(20)}
    tariff = y.read_tariff(prices(kind, spot), spot, local_time)
    assert tariff.kind == kind
    if kind == 'dynamic':
        assert tariff.usual == pytest.approx(.18)
        assert set(tariff.windows) == {*range(0, 6), *range(17, 21)}
    if kind == 'week':
        year = house(14)
        buy = y.buy_prices(replace(year, day_kinds=(0,) * 24 * 5 + (1,) * 24 + (2,) * 24 + (0,) * 24 * 7), tariff)
        assert buy[0] == pytest.approx(.24) and buy[24 * 5] == buy[24 * 6] == pytest.approx(.25)


def changing(days, after, old=.32, new=.34):
    """A fixed price over ``days`` days that changes ``after`` days before the end."""
    return {hour: new if hour >= MONDAY + timedelta(days=days - after) else old for hour in hours(days)}


@pytest.mark.parametrize('after, price', [(1, .32), (2, .32), (3, .34), (4, .34), (13, .34), (30, .34)])
def test_a_changed_price_counts_after_three_days(after, price):
    tariff = y.read_tariff(changing(60, after), {}, local_time)
    assert (tariff.kind, tariff.by_hour[0]) == ('fixed', pytest.approx(price))


def test_prices_that_change_from_day_to_day_stay_unknown():
    rng = random.Random(3)
    colours = [rng.choice((.20, .30, .60)) for _ in range(60)]
    daily = {hour: colours[(hour - MONDAY).days] * (1.3 if 6 <= hour.hour < 22 else 1.) for hour in hours(60)}
    assert y.read_tariff(daily, {}, local_time).kind == 'unknown'


def test_without_market_prices_only_the_fixed_tariff():
    year = house()
    bare = y.Year(year.local, year.load, year.solar, year.imported, year.exported, year.discharged)
    assert list(y.tariffs(bare, y.Tariff('unknown'), y.Assumptions())) == ['fixed']


def test_without_solar_no_marketing_and_no_solar_rows():
    year = house(solar=False)
    offers = y.tariffs(year, y.Tariff('unknown'), y.Assumptions())
    assert 'marketing' not in offers
    assert y.table(year, None, offers['section14a'], None)['solar'] == [0]


def test_table_falls_with_more_solar_and_more_storage():
    year = house()
    offer = y.tariffs(year, y.Tariff('unknown'), y.Assumptions())['marketing']
    result = y.table(year, Battery(10., 5., 5.), offer, y.solar_per_kwp(year, 4.), 1.)
    assert result['sizes'] == [0, 5, 10, 15, 20, 25]
    assert all(a >= b - 1e-9 for row in result['costs'] for a, b in zip(row, row[1:]))
    assert all(a >= b - 1e-9 for above, below in zip(result['costs'], result['costs'][1:])
               for a, b in zip(above, below))


def test_new_modules_get_their_own_rate_by_their_share_of_the_roof():
    year = house()
    offer = y.tariffs(year, y.Tariff('unknown'), y.Assumptions(feed_in=.5, new_feed_in=.1))['fixed']
    new = y.solar_per_kwp(year, 4.)
    table = y.table(year, None, offer, new, own=4.)
    net = [load - solar for load, solar in zip(year.load, y.with_solar(year, 4, new))]
    # As many new modules as today's roof has: every kWh fed in gets the mean of both rates.
    expected = sum(need * (.35 if need > 0 else .3) for need in net)
    assert table['costs'][table['solar'].index(4)][0] == pytest.approx(expected)


def test_the_roof_of_today_is_the_entered_one_while_it_fits_the_yield():
    year = house()
    assert y.installed_kwp(year, 6.) == 6.
    assert y.installed_kwp(year, None) == pytest.approx(sum(year.solar) / (950 * 20 / 365))
    # A tenth of what a year of the sun of the country is: the yield is far too high for one kWp.
    share = (.1 / len(year.load),) * len(year.load)
    assert y.installed_kwp(year, 1., share) == pytest.approx(sum(year.solar) / 95)
    assert y.installed_kwp(house(solar=False), 6.) == 0.


def test_the_work_pauses_after_every_row_and_stops_when_the_pause_raises():
    year = house()
    offer = y.tariffs(year, y.Tariff('unknown'), y.Assumptions())['fixed']
    pauses, new = [], y.solar_per_kwp(year, 4.)
    table = y.table(year, Battery(10., 5., 5.), offer, new, pause=lambda: pauses.append(1))
    assert len(pauses) == len(table['solar']) == 5

    class Stopped(Exception):
        pass

    def stop():
        pauses.append(2)
        raise Stopped

    pauses.clear()
    with pytest.raises(Stopped):
        y.table(year, Battery(10., 5., 5.), offer, new, pause=stop)
    assert pauses == [2]


def test_daily_work_sees_surplus_and_dear_hours():
    year = house()
    buy = [.10 if hour < 6 else .30 for _, hour in year.local]
    first = list(zip(year.solar[:24], year.load[:24], year.local))
    surplus = sum(max(0., sun - load) for sun, load, _ in first) * .93
    dear = sum(max(0., load - sun) for sun, load, (_, hour) in first if hour >= 6) / .93
    assert len(y.daily_work(year, year.solar, buy, True)) == 20
    assert y.daily_work(year, year.solar, buy, True)[0] == pytest.approx(max(dear, surplus))
    # One price all day: only the surplus counts, and no more of it than the house needs itself.
    doubled = [value * 2 for value in year.solar]
    needed = sum(max(0., load - sun) for sun, load in zip(doubled[:24], year.load[:24])) / .93
    assert y.daily_work(year, doubled, [.3] * len(buy), False)[0] == pytest.approx(needed)


def test_saved_without_a_system_is_nothing():
    year = house(solar=False)
    assert y.saved(year, [.3] * len(year.load), [.08] * len(year.load)) == pytest.approx(0.)


def part_of_a_year(year):
    """An invented share of the generation of the country: the days of ``house`` in a year of equal days."""
    return tuple(max(0., 4 - abs(hour - 12)) / (16 * 365) for _, hour in year.local)


def test_a_new_kwp_yields_like_the_own_roof_while_that_is_plausible():
    year = house()
    share = part_of_a_year(year)
    # 16 kWh a day from 6 kWp: 973 kWh per kWp in a year.
    assert y.solar_per_kwp(year, 6., share) == pytest.approx([sun / 6 for sun in year.solar])
    # From 2 kWp it would be 2,920 kWh: then a usual kWp with the sun of the whole country.
    assert y.solar_per_kwp(year, 2., share) == pytest.approx([y.USUAL_YIELD * value for value in share])
    assert y.solar_per_kwp(year, None, share) == pytest.approx([y.USUAL_YIELD * value for value in share])
    assert y.solar_per_kwp(year, None) is None
    # Less than a year and nothing to compare with: the entry counts.
    assert y.solar_per_kwp(year, 2.) == pytest.approx([sun / 2 for sun in year.solar])
    bare = house(solar=False)
    assert y.solar_per_kwp(bare, 5.) is None
    assert sum(y.solar_per_kwp(bare, None, part_of_a_year(house()))) == pytest.approx(950. * 20 / 365)


def test_a_whole_year_is_judged_without_the_sun_of_the_country():
    year = house(365)
    assert y.solar_per_kwp(year, 6.) == pytest.approx([sun / 6 for sun in year.solar])
    assert y.solar_per_kwp(year, 2.) is None


def test_a_balcony_system_says_nothing_about_the_yield_of_a_roof():
    year = house()
    # A small system in the evening sun: 40 kWh in 20 days, about 1.2 kWp.
    balcony = replace(year, solar=tuple(value / 5 * (hour >= 12) for value, (_, hour) in zip(year.solar, year.local)))
    share = part_of_a_year(year)
    for kwp in (1.2, None):
        assert y.solar_per_kwp(balcony, kwp, share) == pytest.approx([y.USUAL_YIELD * value for value in share])
    # Without the sun of the country the own yield is the only one there is.
    assert y.solar_per_kwp(balcony, 1.2) == pytest.approx([sun / 1.2 for sun in balcony.solar])


def test_the_own_roof_counts_while_its_yield_is_possible():
    year = house()  # 320 kWh in 20 days
    share = part_of_a_year(year)  # a usual kWp: 52 kWh in these days
    for kwp in (4.2, 10.):  # 1.46 and 0.62 times the usual one
        assert y.solar_per_kwp(year, kwp, share) == pytest.approx([sun / kwp for sun in year.solar])
    for kwp in (4., 10.5):
        assert sum(y.solar_per_kwp(year, kwp, share)) == pytest.approx(950. * 20 / 365)
    whole = house(365)  # 5,840 kWh
    for kwp in (4.5, 9.7):  # 1,298 and 602 kWh per kWp
        assert y.solar_per_kwp(whole, kwp) == pytest.approx([sun / kwp for sun in whole.solar])
    for kwp in (4.4, 9.8):  # 1,327 and 596
        assert y.solar_per_kwp(whole, kwp) is None
    # More sun outside Germany: up to 2,000 kWh.
    for kwp, fits in ((3., True), (2.9, False), (9.7, True), (9.8, False)):
        assert (y.solar_per_kwp(whole, kwp, germany=False) is not None) == fits


def test_without_a_plausible_power_the_own_roof_still_gives_the_shape():
    year = house()
    east = replace(year, solar=tuple(max(0., 4 - abs(hour - 9)) for _, hour in year.local))
    new = y.solar_per_kwp(east, None, part_of_a_year(year))
    assert sum(new) == pytest.approx(950. * 20 / 365)
    assert new == pytest.approx([sun * sum(new) / sum(east.solar) for sun in east.solar])


def test_a_meter_that_also_counts_a_storage_gives_new_modules_no_yield_at_night():
    roof = house(365)  # 5,840 kWh from 6 kWp, none at night
    share = part_of_a_year(roof)
    # A second meter: 3 kWp of sun, and 0.3 kWh an hour that a storage gives back in the night.
    given = [.3 * (hour < 5) for _, hour in roof.local]
    both = replace(roof, solar=tuple(sun * 1.5 + night for sun, night in zip(roof.solar, given)), roof=roof.solar)
    for sun in (share, None):
        new = y.solar_per_kwp(both, 9., sun, storage_kwp=3.)
        # As without that meter and its entry.
        assert new == pytest.approx(y.solar_per_kwp(roof, 6., sun))
        assert not any(value for value, (_, hour) in zip(new, roof.local) if hour < 5)
    # Without a trusted entry: a usual kWp over the hours of the other meters.
    new = y.solar_per_kwp(both, None, share, storage_kwp=3.)
    assert sum(new) == pytest.approx(y.USUAL_YIELD)
    assert new == pytest.approx([sun * y.USUAL_YIELD / 5840 for sun in roof.solar])
    # Every meter counts a storage: a usual kWp with the sun of the country, without it the meters have to do.
    every = replace(both, roof=(0.,) * len(both.local))
    usual = [y.USUAL_YIELD * value for value in share]
    assert y.solar_per_kwp(every, 9., share, storage_kwp=9.) == pytest.approx(usual)
    assert y.solar_per_kwp(every, 9., storage_kwp=9.) == y.solar_per_kwp(replace(both, roof=None), 9.)
    assert both.last(48).roof == roof.solar[-48:] and roof.last(48).roof is None


def test_more_solar_adds_to_the_own_one():
    year = house()
    new = [value / 4 for value in year.solar]
    assert y.with_solar(year, 0, None) == list(year.solar)
    assert y.with_solar(year, 2, new) == pytest.approx([value * 1.5 for value in year.solar])


def summer(days=40, noon=.5, night=.3, month=6):
    """Days with a sunny noon: the house takes ``night`` kWh an hour at night and ``noon`` around noon."""
    local = tuple(((2026, month), hour) for _ in range(days) for hour in range(24))
    load = tuple(night if hour < 5 else noon if 10 <= hour < 16 else .5 for _, hour in local)
    sun = tuple(1. if 10 <= hour < 16 else 0. for _, hour in local)
    return y.Year(local, load, sun, load, (0.,) * len(local), (0.,) * len(local))


def test_a_solar_system_that_no_meter_counts_shows_at_noon():
    assert y.solar_missing(summer(noon=.1))
    # The house takes at least as much at noon as at night, or the night says nothing.
    assert not y.solar_missing(summer())
    assert not y.solar_missing(summer(noon=.01, night=.015))
    # Twenty sunny days are needed, and the night of a warm month.
    assert not y.solar_missing(summer(noon=.1, days=19))
    assert not y.solar_missing(summer(noon=.1, month=12))
    assert y.solar_missing(summer(noon=.1, month=12), south=True)
    # A few days of the house taking little at noon are no sign: here 8 of 40.
    usual, away = summer(days=32), summer(days=8, noon=.1)
    both = y.Year(*(getattr(usual, part) + getattr(away, part)
                    for part in ('local', 'load', 'solar', 'imported', 'exported', 'discharged')))
    assert not y.solar_missing(both)


def curtailed(days=20):
    """The house with 1 kWh that nothing took in every sunny noon."""
    year = house(days)
    return replace(year, lost=tuple(float(10 <= hour < 14) for _, hour in year.local))


def test_the_available_solar_power_counts_what_was_curtailed():
    year = curtailed()
    assert sum(year.available) == pytest.approx(sum(year.solar) + 4 * 20)
    assert house().available == house().solar
    assert replace(year, lost=(0.,) * len(year.load)).available == year.solar
    assert year.last(48).lost == year.lost[-48:] and house().last(48).lost == ()


def test_more_solar_and_the_roof_of_today_count_what_was_curtailed():
    year = curtailed()
    kwp = sum(year.available) / (950 * 20 / 365)
    assert y.installed_kwp(year, None) == pytest.approx(kwp) and kwp > y.installed_kwp(house(), None)
    assert y.solar_per_kwp(year, 6.) == pytest.approx([sun / 6 for sun in year.available])
    assert y.with_solar(year, 0, None) == list(year.available)
    new = [1.] * len(year.load)
    assert y.with_solar(year, 2, new) == pytest.approx([sun + 2 for sun in year.available])
