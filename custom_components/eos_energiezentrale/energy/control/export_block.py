"""No grid export while the feed-in price is negative (Einspeisesperre).

The EOS feed-in tariff (``feedin_accounting``: a constant or a series of price slots) says what a kWh
fed into the grid earns. While it is negative, the final storage command carries
``export_allowed=False``; a storage plugin that can stop grid export (``features.export_control``) then
stops all export, the PV export included. The block starts ``EXPORT_BLOCK_LEAD_S`` before a negative slot,
because such a plugin needs time to switch, and ends at the first slot that is not negative.
"""
from dataclasses import replace
from datetime import timedelta

from ..sdk.values import instant, number

EXPORT_BLOCK_LEAD_S = 120
# The tariff is read again this often while the storage is controlled.
FEEDIN_REFRESH_S = 300
STATES = ('off', 'negative_price', 'price_unknown', 'unsupported')


def valid_tariff(tariff):
    """The answer of ``feedin_accounting`` if it has the expected shape, else None."""
    if not isinstance(tariff, dict):
        return None
    if tariff.keys() == {'constant_ct'}:
        return tariff if number(tariff['constant_ct']) is not None else None
    if tariff.keys() == {'series'} and isinstance(tariff['series'], list):
        return tariff
    return None


class ExportBlock:
    """The cached feed-in tariff and the decision made from it; shared by the controllers of a fleet."""

    def __init__(self):
        self.tariff = None
        self.state = 'off'
        self.logged = 'off'

    def reset(self):
        self.state = 'off'

    def store(self, tariff):
        """A new answer of EOS; an invalid one is kept out so that the last valid one stays."""
        tariff = valid_tariff(tariff)
        if tariff is None:
            raise ValueError('Invalid feed-in tariff')
        self.tariff = tariff

    def price_at(self, when):
        """The feed-in price (ct/kWh) at ``when``, None if the cached answer does not cover it."""
        tariff = self.tariff
        if tariff is None:
            return None
        if 'constant_ct' in tariff:
            return number(tariff['constant_ct'])
        for row in tariff['series']:
            start, end = instant(row.get('time')), instant(row.get('end'))
            if start is not None and end is not None and start <= when < end:
                return number(row.get('price_ct'))
        return None

    def decide(self, now, block_unknown, supported):
        """One of STATES for the cycle at ``now``; ``block_unknown`` is the option for an unknown price."""
        prices = [self.price_at(now), self.price_at(now + timedelta(seconds=EXPORT_BLOCK_LEAD_S))]
        if any(price is not None and price < 0 for price in prices):
            wanted = 'negative_price'
        elif block_unknown and any(price is None for price in prices):
            wanted = 'price_unknown'
        else:
            wanted = 'off'
        self.state = 'unsupported' if wanted != 'off' and not supported else wanted
        return self.state

    def blocking(self):
        return self.state in ('negative_price', 'price_unknown')

    def guard(self, command):
        """``command`` without grid export while blocking; a released storage (None) is not touched."""
        if command is None or not self.blocking():
            return command
        if command.mode == 'grid_discharge':
            command = replace(command, mode='limits')
        return replace(command, export_allowed=False)
