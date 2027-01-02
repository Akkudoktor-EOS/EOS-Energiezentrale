"""E1: whether EOS gets the energy meters it learns from, each once, and whether its forecasts use them.

EOS and the service of the meters say how they are (``eos/meters.py``); this only judges it. What the person chose
stays chosen: meters they confirmed side by side and a single meter from elsewhere are in order.
"""
from hashlib import sha256

from .items import INFO, UNKNOWN, WARNING, Item, fine, finding, unknown

CHECK = 'E1'
# The energies a forecast of EOS learns from. The ones of the grid EOS only stores, so a missing one is no loss.
LEARNED = ('load', 'solar')


def _mark(rows, names):
    """Changes when a meter of these energies does, without naming one. The letter keeps it from reading as a day."""
    text = repr([(name, sorted(rows[name]['others']), rows[name]['key']) for name in names])
    return 'm' + sha256(text.encode()).hexdigest()[:12]


def check_meters(meters):
    """The items of the check. ``meters`` is ``{'status', 'rows'}``: 'ready', or why nothing is known ('external',
    'unreachable'; None: not looked yet). A row has the ``state``, the ``others`` and the ``key`` of ``meter_states``,
    ``former`` (EOS has only a former key of the Energiezentrale), ``available`` (it measures the energy now), ``own_sensor`` (the other meters are its own sensors) and
    ``learns`` (whether the forecast of EOS uses the meter, None when it cannot)."""
    status = (meters or {}).get('status')
    if status == 'external':
        return [unknown(CHECK, 'meters_external')]
    if status == 'unreachable':
        return [unknown(CHECK, 'meters_unreachable')]
    if status != 'ready':
        return [unknown(CHECK, 'meters_pending')]
    rows, found, held = meters['rows'], [], []

    def which(names, test):
        return [name for name in names if name in rows and test(rows[name])]

    def report(code, names, severity=INFO, mark=True):
        if names:
            signature = ':'.join(('meters', code, ','.join(names), *((_mark(rows, names),) if mark else ())))
            flags = {f'{name}_{code}': True for name in names} if code == 'unused' else {}
            found.append(finding(CHECK, f'meters_{code}', signature, severity, numbers={'energies': names, **flags}))

    def takeover(code, names, mark=True):
        """What the Energiezentrale could send instead: only while it has a value of at least one. Without any the
        finding is held, not settled, or what the person hid would come back after every restart."""
        report(code, names, mark=mark)
        if names and not which(names, lambda row: row['available']):
            held.append(found.pop().signature)

    every = sorted(rows)
    # A former key gets no values: next to another meter nothing counts twice, but a decision is still needed.
    report('double', which(every, lambda row: row['state'] == 'parallel' and not row['former']), WARNING)
    report('mixed', which(every, lambda row: row['state'] == 'parallel' and row['former']), WARNING)
    report('outdated', which(every, lambda row: row['state'] == 'outdated'), WARNING)
    # Only what a forecast can learn from: with a forecast from elsewhere EOS has no use for the meter.
    takeover('missing', which(LEARNED, lambda row: row['state'] == 'missing' and row['learns'] is not None), mark=False)
    takeover('own_sensor', which(every, lambda row: row['state'] == 'other' and row['own_sensor']))
    report('unused', which(LEARNED, lambda row: row['state'] in ('own', 'other', 'accepted') and row['learns'] is False),
           mark=False)
    # EOS waits for a value the Energiezentrale has to send and does not have.
    unmeasured = which(LEARNED, lambda row: row['state'] in ('own', 'accepted') and row['learns'] is not None and not row['available'])
    if held or unmeasured:
        found.append(Item(CHECK, UNKNOWN, 'meters_unmeasured', numbers={'held': held}))
    if found:
        return found
    needed = which(LEARNED, lambda row: row['state'] != 'missing')
    return [fine(CHECK, 'meters_ok' if needed else 'meters_unneeded')]
