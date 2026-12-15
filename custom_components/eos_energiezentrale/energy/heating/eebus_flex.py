"""Compressor flexibility of an EEBus heat pump (OHPCF) following the SG-Ready recommendation.

Heat pumps such as the Wolf CHA offer EEBus "Optimization of Heat Pump Compressor Function": the
compressor announces an optional consumption ("I could run now, about X W") and an energy manager
may start, pause or resume it. The heat pump chooses the power and what it heats; EEBus offers no
set point raise. The EEBus connection itself is made by an EEBus bridge in Home Assistant (for
example the CoreTex EEBUS add-on and integration), which shows the offer as a sensor and the
commands as buttons. This module only reads that sensor and presses those buttons.

In operation ``control`` the recommendation 4 (raise) starts an offered process or resumes one it
paused; every other recommendation pauses a process it started, once the heat pump's minimum run
time has passed and when the heat pump allows a pause. It never stops a process: stopping ends the
offer. Processes started by someone else are left alone.

Every command is confirmed by the offer state within ``FLEX_CONFIRM_S``; the confirmation is
checked in the following control cycles, so a slow bridge never delays the control loop. An
unconfirmed or failed command latches a fault: from then on processes it started are only paused
until the integration starts again. Without control permission, during backup power or in any
other operation nothing is started and an own process is paused.
"""
from dataclasses import dataclass
import logging

from ..sdk.device_io import DeviceConfirmationError
from ..sdk.issues import failure_details
from ..sdk.states import ENTITY
from ..sdk.values import number

_LOGGER = logging.getLogger(__name__)

NORMAL, RAISE = 2, 4
FLEX_KEYS = ('sg_flex_state_entity', 'sg_flex_start_entity', 'sg_flex_pause_entity', 'sg_flex_resume_entity')
FLEX_DOMAINS = ('sensor', 'button', 'button', 'button')
DEFAULTS = dict.fromkeys(FLEX_KEYS, '')
# Offer states the bridge reports (EEBus OHPCF power consumption process states).
OFFERS = ('available', 'scheduled', 'running', 'paused', 'completed', 'stopped', 'none')
ACTIVE = frozenset(('scheduled', 'running'))
EXPECTED = {'start': ACTIVE, 'resume': frozenset(('running',)), 'pause': frozenset(('paused',))}
FLEX_CONFIRM_S = 60


@dataclass(frozen=True)
class Pending:
    action: str
    entity: str
    deadline: float


def flex_entities(options):
    """``(state, start, pause, resume)`` entities, or None when not all are configured."""
    entities = tuple(str(options.get(key) or '') for key in FLEX_KEYS)
    return entities if all(entities) else None


def offer(row):
    """Offer state of the sensor row, or None when it is unknown."""
    state = (row or {}).get('state')
    return state if state in OFFERS else None


class EebusFlex:
    """Starts and pauses the heat pump's optional consumption and confirms every command."""

    def __init__(self):
        self.fault = None
        self.pending = None
        self.own = False
        self.started_at = None
        self.paused_at = None
        self.applied = None
        self.offer = None
        self.note = None
        self.logged = None
        self.configured = False

    def target(self, view, allowed):
        """``(state, note)`` the heat pump should follow; the note says why it is not the recommendation."""
        if self.fault is not None:
            return NORMAL, 'flex_fault'
        if view is None or view.get('mode') != 'control':
            return NORMAL, None
        if not allowed:
            return NORMAL, 'control_paused'
        if view.get('state') == RAISE:
            return RAISE, None
        return NORMAL, 'block_not_enabled' if view.get('state') == 1 else None

    def sync(self, ha, options, view, allowed, clock, *, force=False):
        """Press the button the target needs; raises when a command fails or is not confirmed in time."""
        entities = flex_entities(options)
        self.configured = entities is not None
        if entities is None:
            self.applied = self.offer = self.note = None
            return
        state_entity, start, pause, resume = entities
        state, self.note = self.target(view, allowed)
        row = ha.state(state_entity)
        current = self.offer = offer(row)
        if self.pending is not None and not self.confirm(current, clock):
            self.view_state(current)
            if self.note is None:
                self.note = 'flex_pending'
            self.log()
            return
        if current is None:
            self.applied, self.note = None, 'flex_unavailable'
            self.log()
            return
        if self.own and current not in ('scheduled', 'running', 'paused'):
            # The process ended (completed, stopped) or a new offer replaced it.
            self.own = False
        attributes = (row or {}).get('attributes') or {}
        action = None
        if state == RAISE:
            if current == 'available':
                action = 'start'
            elif current == 'paused' and self.own:
                waited = self.paused_at is None or clock - self.paused_at >= (number(attributes.get('min_pause_s')) or 0)
                action = 'resume' if waited else None
                self.note = None if waited else 'flex_min_pause'
            elif current in ('none', 'completed', 'stopped'):
                self.note = 'flex_no_offer'
            elif current in ACTIVE and not self.own:
                self.note = 'flex_foreign'
        elif current == 'running' and self.own:
            if attributes.get('pausable') is not True:
                self.note = 'flex_not_pausable'
            elif self.started_at is not None and clock - self.started_at < (number(attributes.get('min_run_s')) or 0):
                self.note = 'flex_min_run'
            else:
                action = 'pause'
        if action is not None:
            self.press(ha, action, {'start': start, 'pause': pause, 'resume': resume}[action], clock)
            self.note = self.note or 'flex_pending'
        self.view_state(current)
        self.log()

    def confirm(self, current, clock):
        """True when no command waits any more; raises when the pending one ran out of time."""
        pending = self.pending
        if current in EXPECTED[pending.action]:
            self.pending = None
            if pending.action == 'pause':
                self.paused_at = clock
            else:
                self.own = True
                if pending.action == 'start':
                    self.started_at = clock
            return True
        if clock < pending.deadline:
            return False
        self.pending = None
        self.latch(DeviceConfirmationError(pending.entity), pending.action)
        raise DeviceConfirmationError(pending.entity)

    def press(self, ha, action, entity, clock):
        try:
            ha.set(entity, True)
        except Exception as error:
            self.latch(error, action)
            raise
        self.pending = Pending(action, entity, clock + FLEX_CONFIRM_S)

    def latch(self, error, action):
        self.note = 'flex_fault'
        if self.fault is None:
            self.fault = failure_details(error)
            _LOGGER.warning('Heat pump EEBus flexibility command not confirmed: action=%s error=%s',
                            action, type(error).__name__)
        self.log()

    def view_state(self, current):
        if current is None:
            self.applied = None
        else:
            self.applied = RAISE if self.own and current in ACTIVE else NORMAL

    def log(self):
        status = (self.applied, self.offer, self.note)
        if status != self.logged:
            _LOGGER.info('Heat pump EEBus flexibility: state=%s offer=%s note=%s',
                         'unknown' if self.applied is None else self.applied, self.offer or 'unknown',
                         self.note or 'none')
            self.logged = status

    def view(self):
        """Flexibility state for the heat pump view; empty without configured entities."""
        if not self.configured:
            return {}
        return {'flex_state': self.applied, 'flex_offer': self.offer, 'flex_note': self.note}


def validate_flex_options(options):
    entities = [options.get(key, '') for key in FLEX_KEYS]
    for entity, domain in zip(entities, FLEX_DOMAINS):
        if not isinstance(entity, str) or (entity and (not ENTITY.fullmatch(entity) or entity.split('.')[0] != domain)):
            raise ValueError('Invalid EEBus flexibility entity')
    if any(entities) and not all(entities):
        raise ValueError('All EEBus flexibility entities are required')
    if all(entities) and len(set(entities)) != len(entities):
        raise ValueError('EEBus flexibility entities must be distinct')
    return all(entities)
