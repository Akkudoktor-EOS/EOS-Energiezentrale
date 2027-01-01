"""Loading the exchange prices of SMARD: only when due, checked strictly, old values kept on a failure."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch

from custom_components.eos_energiezentrale.bridge import market_prices
from helpers.homeassistant import HomeAssistantCase
from helpers.smard import Answer, Smard

NOW = datetime(2026, 5, 20, 12, 30, tzinfo=timezone.utc)


class MarketPricesTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.smard = Smard(NOW)
        session = patch.object(market_prices, 'async_get_clientsession', return_value=self.smard)
        session.start()
        self.addCleanup(session.stop)
        self.market = market_prices.MarketPrices(self.hass, self.directory)

    def weeks_asked(self, name='4169'):
        return [path for path in self.smard.paths if path.startswith(name) and 'index' not in path]

    async def test_a_year_of_both_series_is_loaded_and_stored(self):
        self.assertTrue(await self.market.refresh(NOW))
        self.assertTrue(self.market.available())
        prices = self.market.hours('prices')
        # The invented weeks start at 22:00 UTC: 10:00 UTC is the 13th hour of their day.
        hour = datetime(2026, 1, 15, 10, tzinfo=timezone.utc)
        self.assertEqual((prices[hour], self.market.hours('solar')[hour]), (.092, 30000.))
        self.assertGreater(min(prices), NOW - market_prices.WINDOW - timedelta(hours=1))
        self.assertLessEqual(max(prices), NOW)
        self.assertEqual(len(self.weeks_asked()), 54)
        stored = json.loads((self.directory / 'market_prices.json').read_text(encoding='utf-8'))
        self.assertEqual(len(stored['values']['prices']), len(prices))
        again = market_prices.MarketPrices(self.hass, self.directory)
        await again.load()
        self.assertEqual(again.hours('prices'), prices)

    async def test_only_once_a_day_and_then_only_the_newest_weeks(self):
        await self.market.refresh(NOW)
        self.smard.paths.clear()
        self.assertFalse(await self.market.refresh(NOW + timedelta(hours=23)))
        self.assertEqual(self.smard.paths, [])
        await self.market.refresh(NOW + timedelta(days=1))
        self.assertEqual(self.weeks_asked(), [f'4169/DE-LU/4169_DE-LU_hour_{self.smard.weeks[-1]}.json'])
        self.assertEqual(self.weeks_asked('4068'), [f'4068/DE/4068_DE_hour_{self.smard.weeks[-1]}.json'])

    async def test_a_click_may_try_again_after_five_minutes(self):
        self.smard.replaced['index_hour'] = Answer({}, status=503)
        self.assertFalse(await self.market.refresh(NOW, manual=True))
        self.assertTrue(self.market.failed() and not self.market.available())
        self.smard.replaced.clear()
        self.smard.paths.clear()
        self.assertFalse(await self.market.refresh(NOW + timedelta(minutes=4), manual=True))
        self.assertEqual(self.smard.paths, [])
        self.assertTrue(await self.market.refresh(NOW + timedelta(minutes=5), manual=True))
        self.assertFalse(self.market.failed())

    async def test_a_failure_keeps_the_old_values_until_the_next_day(self):
        await self.market.refresh(NOW)
        old = self.market.hours('prices')
        self.smard.replaced['index_hour'] = Answer({}, status=500)
        self.assertFalse(await self.market.refresh(NOW + timedelta(days=1)))
        self.assertEqual((self.market.hours('prices'), self.market.failed()), (old, True))
        self.smard.paths.clear()
        later = market_prices.MarketPrices(self.hass, self.directory)
        self.assertFalse(await later.refresh(NOW + timedelta(days=1, hours=12)))
        self.assertEqual((self.smard.paths, later.hours('prices')), ([], old))

    async def test_broken_or_too_large_answers_are_refused(self):
        broken = [b'not json', {'timestamps': []}, {'timestamps': [True]}, {'series': 'no'},
                  b' ' * (market_prices.MAX_BYTES + 1)]
        for index, answer in enumerate(broken):
            self.smard.replaced = {'index_hour': Answer(answer)}
            market = market_prices.MarketPrices(self.hass, self.directory)
            self.assertFalse(await market.refresh(NOW + timedelta(days=index)), answer[:20] if isinstance(answer, bytes)
                             else answer)
            self.assertTrue(market.failed())
        for index, content in enumerate(({'series': [[self.smard.weeks[-1], 20000.]]}, {'series': [[self.smard.weeks[-1], '80']]},
                                         {'series': [[self.smard.weeks[-1] + 1, 80.]]}, {'series': [[1]]})):
            self.smard.replaced = {f'hour_{self.smard.weeks[-1]}': Answer(content)}
            market = market_prices.MarketPrices(self.hass, self.directory)
            self.assertFalse(await market.refresh(NOW + timedelta(days=10 + index)), content)
            self.assertTrue(market.failed())

    async def test_a_slow_answer_ends_the_loading(self):
        self.smard.replaced['index_hour'] = Answer({'timestamps': self.smard.weeks}, delay=1.)
        with patch.object(market_prices, 'TIMEOUT_S', .05):
            self.assertFalse(await self.market.refresh(NOW))
        self.assertTrue(self.market.failed())

    async def test_clearing_forgets_the_prices_and_the_file(self):
        await self.market.refresh(NOW)
        await self.market.clear()
        self.assertFalse(self.market.available() or (self.directory / 'market_prices.json').exists())
        self.assertTrue(self.market.due(NOW))

    async def test_an_unreadable_file_counts_as_empty(self):
        (self.directory / 'market_prices.json').write_text('{"values": {"prices": [[1, "x"], 5]}, "weeks": 1}',
                                                           encoding='utf-8')
        await self.market.load()
        self.assertFalse(self.market.available())
        self.assertTrue(self.market.due(NOW))
