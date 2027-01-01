"""What the panel shows of the plant check: the state of each check, the findings without the dismissed ones, what is
in order and what could not be checked, the cards of the systems, the potential, and the short summary the snapshot
carries for the navigation and the start page."""
from ..checks.items import FINDING, OK, UNKNOWN, WARNING, dismissed_finding
from ..checks.report import CHECKS

# Money tips that belong to a finding; dismissing the finding hides them too.
TIP_OF_CHECK = {'battery_import': 'A13'}
STATES = ('ok', 'warning', 'info', 'unknown')


def _check_state(check, findings, items):
    """The worst state of a check: a warning, a note, something not checkable, or in order. A dismissed finding counts as
    in order, a check without any item as not checkable."""
    severities = {item['severity'] for item in findings if item['check'] == check}
    if severities:
        return 'warning' if WARNING in severities else 'info'
    states = {item['state'] for item in items if item['check'] == check}
    return 'ok' if states and UNKNOWN not in states else 'unknown'


def _system(card, findings):
    shown = [item for item in findings if item['signature'] in card['findings']]
    if shown:
        state = 'warning' if any(item['severity'] == WARNING for item in shown) else 'info'
    else:
        # A dismissed finding was looked at too.
        state = 'ok' if card['judged'] or card['findings'] else 'unknown'
    known = [value for _, value in card['months'] if value is not None]
    return {'name': card['name'], 'state': state, 'months': card['months'],
            'total_kwh': sum(known) if known else None, 'findings': [item['signature'] for item in shown]}


def _size(tip):
    return tip['numbers'].get('eur_high', -1), tip['numbers'].get('kwh', 0)


def _potential(potential):
    """With what always runs as energy of a year, for the page."""
    if not potential or 'base_w' not in potential:
        return potential
    return {**potential, 'base_kwh': int(round(potential['base_w'] * 8.76, -2))}


def plant_check_view(result, dismissed, checking):
    """``result`` of the last run (None before the first), ``dismissed`` ``{signature: check}``."""
    if result is None:
        return {'status': 'collecting', 'checking': checking, 'checked_at': None, 'duration_s': None,
                'problems': [], 'findings': [], 'ok': [], 'unknown': [], 'tips': [], 'hidden': 0, 'ring': [],
                'counts': {}, 'checked': False, 'warnings': 0, 'systems': [], 'potential': None, 'largest': None}
    by_state = {state: [item for item in result['items'] if item['state'] == state]
                for state in (FINDING, OK, UNKNOWN)}
    findings = [item for item in by_state[FINDING] if not dismissed_finding(item['signature'], dismissed)]
    hidden = {item['check'] for item in by_state[FINDING]} - {item['check'] for item in findings}
    tips = [tip for tip in result['tips'] if TIP_OF_CHECK.get(tip['code']) not in hidden]
    ring = [{'check': check, 'state': _check_state(check, findings, result['items'])} for check in CHECKS]
    return {'status': 'ready', 'checking': checking, 'checked_at': result['checked_at'],
            'duration_s': result['duration_s'], 'problems': result['problems'], 'findings': findings,
            'ok': by_state[OK], 'unknown': by_state[UNKNOWN], 'tips': tips,
            'hidden': len(by_state[FINDING]) - len(findings), 'ring': ring,
            'counts': {state: sum(entry['state'] == state for entry in ring) for state in STATES},
            # Whether anything at all could be looked at: without that, "nothing found" would say too much.
            'checked': any(entry['state'] != 'unknown' for entry in ring),
            'warnings': sum(item['severity'] == WARNING for item in findings),
            'systems': [_system(card, findings) for card in result['systems']],
            'potential': _potential(result['potential']), 'largest': max(tips, key=_size, default=None)}


def plant_check_summary(result, dismissed):
    """The short form for the snapshot; None before the first run."""
    if result is None:
        return None
    view = plant_check_view(result, dismissed, False)
    return {'checked_at': view['checked_at'], 'ring': view['ring'], 'counts': view['counts'], 'checked': view['checked'],
            'warnings': [{key: item[key] for key in ('check', 'code', 'subject')}
                         for item in view['findings'] if item['severity'] == WARNING],
            'largest': view['largest']}
