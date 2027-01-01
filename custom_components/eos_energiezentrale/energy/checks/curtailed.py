"""D13: solar power that nothing took, as the yearly calculation found it (``whatif.curtailment.describe``)."""
from .items import INFO, WARNING, fine, finding, unknown

NUMBERS = ('kwh', 'unwanted_kwh', 'recent_kwh', 'eur', 'days', 'recent_days', 'blind_days', 'whole_year', 'from')
# All of it was not meant to be from this share on.
NEARLY_ALL = .95
MIN_EUR = 1.


def _hints(found, state):
    """What applies besides, each one a sentence of the finding; without an amount there is none."""
    unwanted = state == 'unwanted'
    whole = unwanted and found['unwanted_kwh'] >= NEARLY_ALL * found['kwh']
    return {'curtailed_whole': whole, 'curtailed_part': unwanted and not whole,
            'curtailed_money': unwanted and found['eur'] >= MIN_EUR,
            # Another storage, missing in the energy dashboard, would have taken the power without being seen.
            'curtailed_storage': state in ('recent', 'unwanted') and not found['storage']}


def check_curtailed(found):
    """``found``: None before the first yearly calculation."""
    if found is None:
        return unknown('D13', 'not_calculated')
    state = found['state']
    if state == 'unknown':
        return unknown('D13', found['reason'])
    if state == 'none':
        return fine('D13', 'not_curtailed')
    if state == 'unclear':
        return unknown('D13', 'curtailed_unclear')
    # What was not meant to be is known by the day it began, so hiding it does not hide the next time.
    mark = {'recent': found['recent_since'], 'unwanted': found['unwanted_since'], 'wanted': 'price'}.get(state, 'no_feed_in')
    # Without an amount there is nothing to draw.
    chart = None if state == 'uncounted' else {'type': 'curtailed', 'values': found['weeks'], 'periods': found['periods']}
    return finding('D13', f'curtailed_{state}', f'curtailed:{mark}', WARNING if state == 'recent' else INFO, chart=chart,
                   numbers={**{name: found[name] for name in NUMBERS}, **_hints(found, state)})
