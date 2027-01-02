"""Guided setup and separate commissioning options; devices are subentries (``flow/subentry_flows.py``)."""
import asyncio
from datetime import datetime
from functools import partial
import logging
import re
from urllib.parse import urlsplit

import probatio as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util import dt as dt_util

from .bridge.configuration import DEVICE_OPTIONS, ENTRY_VERSION, GUIDED_TARIFF, global_options, options_from
from .bridge.measurement_check import Sensors, options_frame
from .bridge.discovery import PROBE_TIMEOUT_S, discovered_url, eos_health, eos_probe, instance_id, same_url
from .const import DEFAULTS, DOMAIN, GROUPS, LANGUAGES
from .energy.adapters.eos_api import EOS_TIMEOUT_S, eos_timeout
from .energy.sdk.http import request
from .flow.validation import validate_options
from .flow.config_logging import configuration_failure, configuration_success
from .flow.plugin_forms import plugin_configuration_error
from .energy.sdk.planning import EOS_PLANNING_OPTION, EOS_PLANNINGS, VEHICLE_GOALS_OPTION, external_planning, planning_mode, vehicle_goals
from .energy.sdk.measurements import GRID_SIGN_OPTION, GRID_SIGNS, SENSOR_OPTIONS, grid_factor
from .flow.menus import show_menu
from .flow.plugin_forms import FoldedSchema
from .flow.subentry_flows import SUBENTRY_FLOWS, choice, option_texts
from .bridge.first_setup import eos_setup, setup_hardware
from .energy.eos import guided
from .energy.eos.setup import factory_location
from .energy.sdk.failures import BackendError
from .flow.energy_prefs import async_suggestions
from .flow.device_pages import HINTS, best_entity, candidates
from .flow.guided_setup import FirstSetupDevicesMixin, GuidedSetupMixin, decimal
from .flow.house_check import HouseCheckMixin, battery_sensor
from .flow.translations import flow_language
from .flow.vehicle_values import VehicleValuesMixin

_LOGGER = logging.getLogger(__name__)


class OptionalWeatherSelector(selector.EntitySelector):
    """Keep the native weather picker while accepting a cleared optional selection."""

    def __call__(self, value):
        return "" if value == "" else super().__call__(value)


# Optional fields besides the sensors: a cleared one is missing in the answer of the form and means empty.
CLEARABLE = ('weather_entity', 'backup_mode_entity', 'influx_url', 'influx_user', 'influx_password_env')


def schema_for(group, values, resources=None):
    """Form of one topic; ``resources`` lists the EOS storages for ``battery_resource``."""
    fields = {}
    for key in GROUPS[group]:
        default = values[key]
        if key == 'battery_resource':
            # Picked from what EOS has, never typed: an unknown id would leave the storage without a plan.
            choices = list(dict.fromkeys([default, *(resources or ())]))
            fields[vol.Required(key, default=default)] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=choices, mode=selector.SelectSelectorMode.DROPDOWN))
            continue
        if key.endswith("_entity"):
            field = (OptionalWeatherSelector(selector.EntitySelectorConfig(domain="weather"))
                     if key == 'weather_entity' else OptionalWeatherSelector(selector.EntitySelectorConfig(domain=['binary_sensor','sensor']))
                     if key == 'backup_mode_entity' else OptionalWeatherSelector(selector.EntitySelectorConfig(domain="sensor")))
        elif isinstance(default, bool):
            field = selector.BooleanSelector()
        elif key == GRID_SIGN_OPTION:
            # Which way the grid meter counts; the labels are translated (selector.grid_power_sign).
            field = selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(GRID_SIGNS), translation_key=GRID_SIGN_OPTION, mode=selector.SelectSelectorMode.DROPDOWN))
        elif key == 'export_block_unknown_price':
            field = selector.SelectSelector(selector.SelectSelectorConfig(
                options=['allow', 'block'], translation_key=key, mode=selector.SelectSelectorMode.DROPDOWN))
        elif key == EOS_PLANNING_OPTION:
            # Who plans in EOS; the labels are translated (selector.eos_planning).
            field = selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(EOS_PLANNINGS), translation_key=EOS_PLANNING_OPTION, mode=selector.SelectSelectorMode.DROPDOWN))
        elif key in {"language", "heat_load_scale"}:
            choices = {"language": list(LANGUAGES), "heat_load_scale": ["percent","factor"]}[key]
            field = selector.SelectSelector(selector.SelectSelectorConfig(options=choices))
        elif isinstance(default, (int, float)):
            field = vol.Coerce(type(default))
        else:
            field = selector.TextSelector(selector.TextSelectorConfig(
                type=selector.TextSelectorType.PASSWORD if key == "influx_password"
                else selector.TextSelectorType.TEXT))
        if key == "influx_password":
            # Password fields must not send the saved credential back.
            fields[vol.Optional(key)] = field
        elif key in SENSOR_OPTIONS or key in CLEARABLE:
            # Suggested values remain visible, but clearing an optional field
            # must not reinsert the old value through schema defaults.
            fields[vol.Optional(key, description={"suggested_value": default} if default else {})] = field
        else:
            fields[vol.Required(key, default=default)] = field
    return vol.Schema(fields)


def eos_batteries(values):
    """Storage resources EOS has; none when EOS cannot be read (executor).

    Only offered as a choice next to the stored one: nothing is created when the read fails. EOS answers late
    while it plans, so the waiting time is the one set for EOS."""
    try:
        timeout = eos_timeout(values.get("eos_timeout_s", EOS_TIMEOUT_S))
    except ValueError:
        timeout = EOS_TIMEOUT_S
    try:
        configuration = request(values["eos_url"].rstrip("/") + "/v1/config", timeout=timeout)
    except (OSError, ValueError, TypeError):
        return []
    devices = configuration.get('devices') if isinstance(configuration, dict) else None
    batteries = devices.get('batteries') if isinstance(devices, dict) else None
    if isinstance(batteries, dict):
        batteries = list(batteries)
    names = [row.get('device_id') if isinstance(row, dict) else row for row in batteries or ()]
    return [name for name in names if isinstance(name, str) and name.replace('_', '').replace('-', '').isalnum()]


def without_devices(values):
    """Global settings only: the devices are subentries."""
    return {key: value for key, value in values.items() if key not in DEVICE_OPTIONS}


async def check(hass, values, connection=False, stage='validation'):
    try:
        validate_options(values)
        if connection:
            await hass.async_add_executor_job(partial(request, values["eos_url"].rstrip("/") + "/v1/config",
                                                       timeout=eos_timeout(values.get("eos_timeout_s", EOS_TIMEOUT_S))))
    except (ValueError, TypeError, KeyError) as error:
        configuration_failure(hass, stage, error)
        return plugin_configuration_error(getattr(error,'plugin_identifier',None),error)
    except OSError as error:
        configuration_failure(hass, stage, error)
        return {"base": "cannot_connect"}
    configuration_success(hass, stage)
    return {}


# The add-on from the repository https://github.com/Akkudoktor-EOS/EOS in the internal network of Home Assistant.
# The Supervisor derives the prefix from the address of the repository, so a fork has another one.
EOS_ADDON_URL = 'http://ec9bffb2-eos:8503'
# The pattern for an add-on from another repository; its page in Home Assistant shows the host name.
EOS_ADDON_URL_PATTERN = 'http://<hostname>:8503'
# Shown as an example of an EOS on another computer.
EOS_NETWORK_URL_EXAMPLE = 'http://192.0.2.20:8503'
# Where EOS usually runs, the first one that answers is suggested: the add-on (also as a local one) by its internal
# address, which works without a published port; a container named "eos"; the published port; the same computer.
URL_CANDIDATES = (EOS_ADDON_URL, 'http://local-eos:8503', 'http://eos:8503', 'http://homeassistant.local:8503',
                  'http://localhost:8503')
HOUSE_FIELDS = ('pv_entity', 'grid_entity', 'house_entity')
# What a sensor of each house measurement is called, for the page shown without an energy dashboard.
HOUSE_HINTS = {'pv_entity': 'solar', 'grid_entity': 'grid', 'house_entity': 'house_total'}
# Where the installation of EOS is explained, linked when no EOS is found.
EOS_GUIDES = 'https://eos.akkudoktor.net/anleitungen.html'


async def probe(hass, candidates=URL_CANDIDATES):
    """``(address, health)`` of the first candidate where EOS answers, or ``(None, None)``."""
    found = await asyncio.gather(*(hass.async_add_executor_job(eos_probe, url) for url in candidates))
    return next(((url, answer) for url, (state, answer) in zip(candidates, found) if state == 'ok'), (None, None))


def already_set_up(configuration):
    """Whether an EOS configuration holds a setup somebody made: PV planes, a battery, inverter or vehicle, or a
    location that is not EOS's factory location. A fresh EOS has none of these."""
    configuration = configuration if isinstance(configuration, dict) else {}
    def section(name):
        value = configuration.get(name)
        return value if isinstance(value, dict) else {}
    planes = section('pvforecast').get('planes')
    devices = section('devices')
    general = section('general')
    located = (isinstance(general.get('latitude'), (int, float)) and isinstance(general.get('longitude'), (int, float))
               and not factory_location(general))
    return bool(planes) or any(devices.get(kind) for kind in ('batteries', 'electric_vehicles', 'inverters')) or located


def identity(url, health):
    """What the address page shows about the EOS found at ``url``: its version, since when it runs
    (``health['started_at']``) and whether it already has a configuration (executor, one read of ``/v1/config``)."""
    health = health if isinstance(health, dict) else {}
    version = str(health.get('version') or '')
    started = None
    try:
        started = datetime.fromisoformat(str(health.get('started_at')).replace('Z', '+00:00'))
    except ValueError:
        pass
    try:
        configured = already_set_up(request(url.rstrip('/') + '/v1/config', timeout=PROBE_TIMEOUT_S))
    except (OSError, ValueError, TypeError):
        configured = False
    return {'version': version if VERSION_TEXT.fullmatch(version) else '', 'started': started, 'configured': configured}


MONTHS_EN = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def since_text(started, language):
    """'18.12. 07:03' ('18 Dec 07:03' in English) in the time zone of Home Assistant."""
    started = dt_util.as_local(started)
    if language == 'en':
        return f'{started.day} {MONTHS_EN[started.month - 1]} {started:%H:%M}'
    return f'{started:%d.%m. %H:%M}'


# What any host on the network announces is shown in the frontend, which renders Markdown.
VERSION_TEXT = re.compile(r'[A-Za-z0-9.+-]{1,40}')
NAME_UNSAFE = re.compile(r'[^\w .()-]')


def service_name(discovery_info, host):
    """Card name: the instance name EOS announces ("EOS (<host name>)"), else "EOS (<address>)"."""
    suffix = '.' + discovery_info.type
    name = discovery_info.name[:-len(suffix)] if discovery_info.name.endswith(suffix) else ''
    return NAME_UNSAFE.sub('', name)[:63].strip() or f'EOS ({host})'


def announced_version(properties):
    """The EOS version of the TXT record, or '?' if it is missing or no plain version."""
    version = str(properties.get('version') or '')
    return version if VERSION_TEXT.fullmatch(version) else '?'


class ConfigFlow(HouseCheckMixin, VehicleValuesMixin, FirstSetupDevicesMixin, GuidedSetupMixin, config_entries.ConfigFlow, domain=DOMAIN):
    """Guided first setup: EOS address, site, solar system, devices, tariff, check of the plan.

    The measurements of the house come from the energy dashboard without a page; the page is shown only when
    the dashboard names none and Home Assistant has sensors that look like them."""
    VERSION = ENTRY_VERSION
    translation_section = 'config'

    def __init__(self):
        self.values = {**{key: value for key, value in DEFAULTS.items() if key not in DEVICE_OPTIONS}}
        self.pending = {}
        self.answers = None
        self.suggestions = {}
        self.discovered = None
        # Where the house measurements came from: 'dashboard', 'page' or None (none taken).
        self.house_source = None

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry):
        """Storages, inverters, vehicles and household appliances are added on the integration page."""
        return dict(SUBENTRY_FLOWS)

    def global_values(self):
        from .bridge.configuration import STORAGE
        values = without_devices(self.values)
        storages = [subentry.data for subentry in self.of_kind(STORAGE) if subentry.data.get('kind') == 'battery']
        if len(storages) == 1:
            # One storage: its power is what EOS plans with (the core sums several), not the preset of the options.
            values.update({f'battery_{key}': storages[0][key] for key in ('charge_w', 'discharge_w') if storages[0].get(key)})
        return values

    async def async_step_user(self, user_input=None):
        if user_input is None:
            # A setup by hand left open (page reloaded or closed, e.g. while EOS plans) stays in Home Assistant
            # until a restart and would turn every new start away as "already in progress": the new start replaces it.
            # Discoveries stay; the address step offers them.
            for flow in self._async_in_progress(include_uninitialized=True,
                                                match_context={'source': config_entries.SOURCE_USER}):
                self.hass.config_entries.flow.async_abort(flow['flow_id'])
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        # One entry only; an entry set up from a discovery has the id of its EOS instead.
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason='already_configured')
        errors = {}
        discovered = self.discovered_flows()
        health = None
        if user_input is not None:
            url = str(user_input.get('eos_url', '')).strip().rstrip('/')
            errors = await self.connect(url)
            if not errors:
                found = next((flow for flow in discovered if same_url(flow['context'].get('configuration_url'), url)), None)
                if found is not None:
                    # The discovered EOS: the entry gets its id, Home Assistant closes the discovery card.
                    await self.async_set_unique_id(found['context']['unique_id'], raise_on_progress=False)
                return await self.after_address()
            shown = url
        elif discovered:
            # Already found via mDNS and checked there; no need to search the usual addresses.
            shown = discovered[0]['context']['configuration_url']
        else:
            # Only an address where EOS answers is filled in; otherwise the help text says what to enter.
            shown, health = await probe(self.hass)
        return await self.address_form(shown, errors, health)

    async def address_form(self, shown, errors, health=None):
        """The address of EOS; the text says which EOS was found (version, running since when, already set up),
        and where to get EOS when none was."""
        from .flow.guided_setup import selector_label
        language = flow_language(self)
        label = partial(selector_label, language, 'summary_text')
        note = await self.hass.async_add_executor_job(label, 'eos_found' if shown else 'eos_missing')
        which = configured = ''
        if shown and not errors:
            which, configured = await self.found_text(shown, health, language, label)
        return self.async_show_form(step_id='user', errors=errors, last_step=False,
                                    description_placeholders={'found': note.format(
                                        guides=EOS_GUIDES, eos_addon_url=EOS_ADDON_URL_PATTERN, eos_network_url=EOS_NETWORK_URL_EXAMPLE,
                                        which=which, configured=configured)},
                                    data_schema=vol.Schema({
            vol.Required('eos_url', description={'suggested_value': shown} if shown else {}): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.URL))}))

    async def found_text(self, url, health, language, label):
        """``(which, configured)`` texts of the EOS found at ``url``; the health answer of the search is reused,
        a discovered EOS is asked once. Never fails: what cannot be read is left out."""
        if health is None:
            health = (await self.hass.async_add_executor_job(eos_probe, url))[1]
        who = await self.hass.async_add_executor_job(identity, url, health)
        which = f"EOS {who['version']}".strip()
        if who['started'] is not None:
            which += (await self.hass.async_add_executor_job(label, 'eos_since')).format(since=since_text(who['started'], language))
        configured = ''
        if who['configured']:
            configured = ' ' + await self.hass.async_add_executor_job(label, 'eos_configured')
        return which, configured

    def discovered_flows(self):
        """Discoveries of EOS waiting for a confirmation, each with its checked address."""
        return [flow for flow in self._async_in_progress(match_context={'source': config_entries.SOURCE_ZEROCONF})
                if flow['context'].get('configuration_url') and flow['context'].get('unique_id')]

    async def connect(self, url):
        """Errors of the EOS address ``url``; without errors it is taken for the setup."""
        errors = {}
        state = await self.hass.async_add_executor_job(eos_health, url, eos_timeout(self.values['eos_timeout_s']))
        values = {**self.values, 'eos_url': url}
        if state is None:
            configuration_failure(self.hass, 'connection', OSError('EOS not reachable'))
            errors['base'] = 'cannot_connect'
        elif state == 'not_eos':
            configuration_failure(self.hass, 'connection', ValueError('No EOS at this address'))
            errors['base'] = 'not_eos'
        else:
            errors = await check(self.hass, options_from(without_devices(values), self.pending), True, stage='connection')
        if not errors:
            self.values = values
        return errors

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo):
        """EOS announced itself via mDNS (``_akkudoktor-eos._tcp.local.``) before the first setup.

        With an entry Home Assistant aborts this flow before it starts (``single_config_entry``); the
        running integration follows the address of its EOS (``bridge/discovery.py``)."""
        identity = instance_id(discovery_info)
        if identity is None:
            return self.async_abort(reason='missing_id')
        url = discovered_url(discovery_info)
        if url is None:
            return self.async_abort(reason='cannot_connect')
        await self.async_set_unique_id(identity)
        # An ignored EOS stays hidden.
        self._abort_if_unique_id_configured()
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason='already_configured')
        state = await self.hass.async_add_executor_job(eos_health, url)
        if state is None:
            return self.async_abort(reason='cannot_connect')
        if state == 'not_eos':
            return self.async_abort(reason='not_eos')
        self.discovered = {'name': service_name(discovery_info, urlsplit(url).hostname),
                           'version': announced_version(discovery_info.properties), 'url': url}
        self.context['title_placeholders'] = {'name': self.discovered['name']}
        self.context['configuration_url'] = url
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(self, user_input=None):
        """Ask before the setup starts; then it goes on as the manual setup, with the address known."""
        errors = {}
        if user_input is not None:
            if self._async_current_entries(include_ignore=False):
                return self.async_abort(reason='already_configured')
            errors = await self.connect(self.discovered['url'])
            if not errors:
                return await self.after_address()
        return self.async_show_form(step_id='zeroconf_confirm', last_step=False, data_schema=vol.Schema({}), errors=errors,
                                    description_placeholders=dict(self.discovered))

    async def after_address(self):
        """An EOS somebody set up already: first whether its configuration may be changed at all."""
        def settled():
            try:
                return already_set_up(request(self.values['eos_url'] + '/v1/config',
                                              timeout=eos_timeout(self.values['eos_timeout_s'])))
            except (OSError, ValueError, TypeError):
                return True  # Unknown: ask rather than write over a configuration that was not seen.
        if await self.hass.async_add_executor_job(settled):
            return await self.async_step_planning()
        return await self.after_planning()

    async def async_step_planning(self, user_input=None):
        errors = {}
        if user_input is not None:
            mode = user_input.get(EOS_PLANNING_OPTION)
            if mode in EOS_PLANNINGS:
                self.values = {**self.values, EOS_PLANNING_OPTION: mode, VEHICLE_GOALS_OPTION: False}
                self.goals, self.agreed = False, {}
                return await self.after_planning()
            errors[EOS_PLANNING_OPTION] = 'pick_choice'
        # Nothing is preselected on the first visit: the answer decides whether EOS is written to.
        marker = (vol.Required(EOS_PLANNING_OPTION) if self.answers is None else
                  vol.Required(EOS_PLANNING_OPTION, default=planning_mode(self.values)))
        return self.async_show_form(step_id='planning', last_step=False, errors=errors, data_schema=FoldedSchema({
            marker: choice(list(EOS_PLANNINGS), EOS_PLANNING_OPTION)}))

    def kept(self):
        """The EOS configuration stays as it is: only devices are asked and nothing is planned from here."""
        return external_planning(self.values)

    def pv_unknown(self):
        return self.kept()

    async def after_devices(self):
        if not self.kept():
            return await super().after_devices()
        from .bridge.configuration import STORAGE
        if self.of_kind(STORAGE):
            self.eos_storages = await self.hass.async_add_executor_job(eos_batteries, self.values)
            if len(self.eos_storages) > 1:
                return await self.async_step_kept_storage()
            if self.eos_storages:
                self.values = {**self.values, 'battery_resource': self.eos_storages[0]}
        return await self.after_storage()

    async def async_step_kept_storage(self, user_input=None):
        """Which storage of EOS the one of this setup is."""
        errors = {}
        if user_input is not None:
            if user_input.get('battery_resource') in self.eos_storages:
                self.values = {**self.values, 'battery_resource': user_input['battery_resource']}
                return await self.after_storage()
            errors['battery_resource'] = 'pick_choice'
        current = self.values['battery_resource']
        return self.async_show_form(step_id='kept_storage', last_step=False, errors=errors, data_schema=FoldedSchema({
            vol.Required('battery_resource', default=current if current in self.eos_storages else self.eos_storages[0]):
                choice(self.eos_storages)}))

    async def after_storage(self):
        if planning_mode(self.values) == 'keep' and self.goal_vehicles():
            return await self.async_step_vehicle_goals()
        self.goals, self.agreed = False, {}
        return await self.after_vehicle_values()

    def goal_options(self):
        return self.values

    def goal_vehicles(self):
        from .bridge.configuration import VEHICLE
        return [(subentry.title, dict(subentry.data)) for subentry in self.of_kind(VEHICLE)
                if subentry.data.get('wallbox_type', 'none') != 'none' and subentry.data.get('resource')]

    async def after_vehicle_values(self):
        self.values = {**self.values, VEHICLE_GOALS_OPTION: self.goals}
        return await self.after_tariff()

    def change_steps(self):
        if not self.kept():
            return super().change_steps()
        return ['planning', 'devices', *(('remove_devices',) if self.pending else ()), 'result_failed']

    async def async_step_summary(self, user_input=None):
        if not self.kept():
            return await super().async_step_summary(user_input)
        return await self.async_step_summary_kept()

    async def async_step_summary_kept(self, user_input=None):
        """What is taken over from EOS and, only where the user agreed, what is added to it."""
        if user_input is not None:
            self.apply_task = None
            return await self.async_step_apply()
        texts = await self.hass.async_add_executor_job(option_texts, flow_language(self), 'summary_text')
        lines = [*self.device_lines(texts)]
        for name, data in self.goal_vehicles() if self.goals else ():
            values, added = self.eos_values[data['resource']], self.agreed.get(data['resource']) or {}
            known = {key: added[key] if values[key] is None and added.get(key) is not None else values[key] for key in values}
            if None in known.values():
                lines.append(texts['kept_vehicle_paused'].format(name=name))
                continue
            lines.append(texts['kept_vehicle_added' if added else 'kept_vehicle'].format(
                name=name, resource=data['resource'], size=f"{known['capacity_wh'] / 1000:g}",
                power=f"{known['max_charge_power_w'] / 1000:g}"))
            lines.append(texts['kept_goal'].format(name=name))
        lines += self.house_lines(texts)
        if not self.agreed:
            lines.append(texts['kept_nothing_written'])
        return self.async_show_form(step_id='summary_kept', last_step=True, data_schema=FoldedSchema({}),
                                    description_placeholders={'summary': decimal(flow_language(self), '\n'.join('- ' + line for line in lines))})

    async def async_step_result(self, user_input=None):
        if not self.kept() or not (self.outcome or {}).get('valid'):
            return await super().async_step_result(user_input)
        return await self.async_step_result_kept()

    async def async_step_result_kept(self, user_input=None):
        if user_input is not None:
            return await self.finish()
        texts = await self.hass.async_add_executor_job(option_texts, flow_language(self), 'result_text')
        checked, others = self.planned_devices(self.outcome)
        lines = [texts['planned' if planned else 'unplanned_kept'].format(name=name) for name, planned in checked]
        lines += [texts['appliance_kept' if reason == 'on_request' else reason].format(name=name) for name, reason in others]
        return self.async_show_form(step_id='result_kept', last_step=True, data_schema=FoldedSchema({}),
                                    description_placeholders={'devices': '\n'.join('- ' + line for line in lines or [texts['no_devices']])})

    async def after_planning(self):
        """The measurements of the house from the energy dashboard, without a page; else the page, if Home
        Assistant has sensors that look like them; else none (EOS then plans with the yearly consumption)."""
        self.suggestions = await async_suggestions(self.hass)
        found = {key: self.suggestions[key] for key in HOUSE_FIELDS if self.suggestions.get(key)}
        if self.suggestions.get('several_pv'):
            # One sensor of several solar systems is not the PV power of the house: the page asks for their sum.
            self.values = {**self.values, **found}
            return await self.async_step_house()
        if found:
            values = {**self.values, **found}
            if not await check(self.hass, options_from(without_devices(values), self.pending), stage='house_sensors'):
                self.values, self.house_source = values, 'dashboard'
                return await self.start_site()
        if self.house_guesses():
            return await self.async_step_house()
        return await self.start_site()

    def house_guesses(self):
        """Sensors named like the PV, the grid meter or the consumption of the house, each used once."""
        pool, found = candidates(self.hass), {}
        for key, hint in HOUSE_HINTS.items():
            entity_id = best_entity(self.hass, HINTS[hint], ('sensor',), pool, set(found.values()), key=hint, kind='house')
            if entity_id is not None:
                found[key] = entity_id
        return found

    async def start_site(self):
        loaded = await self.hass.async_add_executor_job(self.loaded_draft)
        self.start_answers(loaded)
        if 'feedin_ct' in self.suggestions and self.answers['feedin']['kind'] == 'fixed':
            # The energy dashboard knows what a kWh fed in earns.
            self.answers['feedin'] = {'kind': 'fixed', 'price_ct': self.suggestions['feedin_ct']}
        if self.kept():
            return await self.async_step_devices()
        return await self.async_step_site()

    async def async_step_house(self, user_input=None):
        """What the house uses and produces, when the energy dashboard does not say it."""
        errors = {}
        if user_input is not None:
            values = {**self.values, **{key: user_input.get(key) or '' for key in HOUSE_FIELDS}}
            errors = await check(self.hass, options_from(without_devices(values), self.pending), stage='house_sensors')
            if not errors:
                self.values = values
                self.house_source = 'page' if any(values[key] for key in HOUSE_FIELDS) else None
                return await self.start_site()
        guesses = self.house_guesses() if user_input is None else {}
        if user_input is None and self.suggestions.get('several_pv'):
            guesses.pop('pv_entity', None)
            errors = {'pv_entity': 'several_pv'}
        shown = {key: (user_input or {}).get(key) or self.values.get(key) or guesses.get(key) for key in HOUSE_FIELDS}
        power = selector.EntitySelector(selector.EntitySelectorConfig(domain='sensor', device_class='power'))
        return self.async_show_form(step_id='house', errors=errors, last_step=False, data_schema=vol.Schema({
            vol.Optional(key, description={'suggested_value': shown[key]} if shown[key] else {}): power
            for key in HOUSE_FIELDS}))

    def house_lines(self, texts):
        names = []
        for key in HOUSE_FIELDS:
            entity_id = self.values.get(key)
            state = self.hass.states.get(entity_id) if entity_id else None
            if entity_id:
                names.append(texts['house_' + key].format(name=state.name if state is not None else entity_id))
        if not names:
            return [texts['line_house_none']]
        lines = [texts['line_house_dashboard' if self.house_source == 'dashboard' else 'line_house'].format(
            values=', '.join(names))]
        if grid_factor(self.values) < 0:
            lines.append(texts['line_grid_sign'])
        return lines

    def loaded_draft(self):
        """What EOS already has, to prefill the answers; nothing when it cannot be read (executor)."""
        try:
            return eos_setup(self.values).load([], self.location())
        except (BackendError, OSError, ValueError, KeyError, TypeError) as error:
            _LOGGER.debug('EOS configuration not read for the setup: %s', type(error).__name__)
            return None

    async def after_tariff(self):
        """The check of the house measurements comes last: only now the size of the PV system and the yearly
        consumption are known, and the storage that carries a battery sensor."""
        if any(self.values.get(key) for key in HOUSE_FIELDS):
            return await self.async_step_house_check()
        return await self.async_step_summary()

    def check_options(self):
        return self.values

    def check_sensors(self):
        from .bridge.configuration import STORAGE
        battery, factor = battery_sensor([subentry.data for subentry in self.of_kind(STORAGE)])
        if not battery and self.suggestions.get('battery_power'):
            # The energy dashboard counts discharging as positive.
            battery, factor = self.suggestions['battery_power'], -1
        return Sensors(solar=self.values.get('pv_entity', ''), grid=self.values.get('grid_entity', ''),
                       house=self.values.get('house_entity', ''), battery=battery, battery_factor=factor,
                       grid_factor=grid_factor(self.values))

    def check_frame(self):
        planes = [row.get('peakpower') for row in self.answers['planes'] if isinstance(row.get('peakpower'), (int, float))]
        return options_frame(self.values, pv_peak_w=sum(planes) * 1000 if planes else None,
                             annual_kwh=self.answers.get('annual_kwh'), battery=bool(self.check_sensors().battery))

    async def async_step_house_check(self, user_input=None):
        """What the check of the measurements found; shown only, nothing is changed by it."""
        if user_input is not None:
            self.values = {**self.values, **self.house_check_changes(user_input)}
            return await self.async_step_summary()
        await self.run_house_check()
        return await self.house_check_form(last_step=False)

    async def setup_job(self):
        options = self.site_options()
        hardware = await self.hass.async_add_executor_job(setup_hardware, options)
        if self.kept():
            def adopt():
                self.write_agreed()
                return guided.read_plan(options['eos_url'], hardware)
            return await self.hass.async_add_executor_job(adopt)
        setup = eos_setup(options)
        return await self.hass.async_add_executor_job(guided.run, setup, setup.eos.url, hardware, self.location(),
                                                      self.run_answers())

    async def finish(self):
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason='already_configured')
        # One entry only: discoveries of other EOS installations are no longer offered.
        for flow in self._async_in_progress(include_uninitialized=True,
                                            match_context={'source': config_entries.SOURCE_ZEROCONF}):
            self.hass.config_entries.flow.async_abort(flow['flow_id'])
        return self.async_create_entry(title='EOS Energiezentrale',
                                       data={**self.global_values(),
                                             **({} if self.kept() else {GUIDED_TARIFF: self.stored_tariff()})},
                                       subentries=self.subentries_data())

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return OptionsFlow()


class OptionsFlow(HouseCheckMixin, VehicleValuesMixin, GuidedSetupMixin, config_entries.OptionsFlow):
    """Global settings; devices are changed on the integration page (subentries)."""
    translation_section = 'options'
    rerun = True
    pending_input = None

    def asks_grid_fee(self):
        """With a storage, a vehicle or a heat pump of the entry."""
        from .bridge.configuration import STORAGE, VEHICLE
        kinds = {subentry.subentry_type for subentry in self.config_entry.subentries.values()}
        return bool(kinds & {STORAGE, VEHICLE}) or bool(global_options(self.config_entry).get('heat_entity'))

    def resource_names(self, resource):
        """Titles of the devices of the integration page behind an EOS resource."""
        from .bridge.configuration import STORAGE, VEHICLE
        options = global_options(self.config_entry)
        subentries = self.config_entry.subentries.values()
        if resource == options.get('battery_resource'):
            names = [subentry.title for subentry in subentries if subentry.subentry_type == STORAGE]
        else:
            names = [subentry.title for subentry in subentries if subentry.subentry_type == VEHICLE
                     and subentry.data.get('resource') == resource]
        return names or [resource]

    async def async_step_init(self, user_input=None):
        # The guided setup first: it is what most people look for here.
        options = global_options(self.config_entry)
        first = ('vehicle_goals',) if planning_mode(options) == 'keep' else () if external_planning(options) else ('rerun_setup',)
        return await show_menu(self,'options','init',[*first, *GROUPS])

    async def async_step_vehicle_goals(self, user_input=None, errors=None):
        """Charging plan of the vehicles while the EOS configuration is kept."""
        if user_input is None:
            self.goals = global_options(self.config_entry).get(VEHICLE_GOALS_OPTION) is True
        return await super().async_step_vehicle_goals(user_input, errors)

    def goal_options(self):
        return global_options(self.config_entry)

    def goal_vehicles(self):
        from .bridge.configuration import VEHICLE
        return [(subentry.title, dict(subentry.data)) for subentry in self.config_entry.subentries.values()
                if subentry.subentry_type == VEHICLE and subentry.data.get('wallbox_type', 'none') != 'none'
                and subentry.data.get('resource')]

    async def after_vehicle_values(self):
        try:
            await self.hass.async_add_executor_job(self.write_agreed)
        except (BackendError, OSError, ValueError) as error:
            reason = guided.failure(error)['reasons'][0]
            _LOGGER.warning('Vehicle values were not added to EOS: reason=%s', reason)
            return await self.async_step_vehicle_goals({VEHICLE_GOALS_OPTION: True}, {'base': 'reason_' + reason})
        if not self.goals:
            await self.clear_goals()
        return self.async_create_entry(title='', data={**self.config_entry.options, VEHICLE_GOALS_OPTION: self.goals})

    async def clear_goals(self):
        """Take the goals this integration sent out of an EOS it no longer plans the vehicles of; nobody else would.

        Only a hint in the log when EOS does not answer: nothing here follows its charging plan any more."""
        coordinator = getattr(self.config_entry, 'runtime_data', None)
        if not vehicle_goals(global_options(self.config_entry)) or not hasattr(coordinator, 'vehicle_controllers'):
            return
        for app in coordinator.vehicle_controllers():
            resource = app.config.options['vehicle_resource']
            if app.config.options.get('wallbox_type') == 'none' or not resource:
                continue
            try:
                await self.hass.async_add_executor_job(app.config.eos.release_vehicle_goal, resource)
            except (BackendError, OSError, ValueError) as error:
                _LOGGER.warning('Vehicle goal was not removed from EOS: resource=%s exception=%s', resource, type(error).__name__)

    async def async_step_rerun_setup(self, user_input=None):
        """The guided setup again, with the devices of the integration page; only with control off."""
        coordinator = getattr(self.config_entry, 'runtime_data', None)
        if coordinator is None or not hasattr(coordinator, 'app') or not hasattr(coordinator.app, 'config'):
            return self.async_abort(reason='not_loaded')
        if external_planning(global_options(self.config_entry)):
            # EOS is not written to in this mode: said before the pages are filled in, not after.
            return self.async_abort(reason='eos_external_planning')
        if coordinator.app.armed or coordinator.app.owned:
            return self.async_abort(reason='control_active')
        from .bridge.commissioning import Commissioning
        self.commissioning = Commissioning(coordinator)
        loaded = await self.hass.async_add_executor_job(self.loaded_draft)
        self.start_answers(loaded, global_options(self.config_entry).get(GUIDED_TARIFF))
        return await self.async_step_site()

    def loaded_draft(self):
        try:
            return self.commissioning.setup.load([], self.location())
        except (BackendError, OSError, ValueError, KeyError, TypeError) as error:
            _LOGGER.debug('EOS configuration not read for the setup: %s', type(error).__name__)
            return None

    async def setup_job(self):
        commissioning = self.commissioning
        app = commissioning.coordinator.app

        def run():
            with app.lock:
                if app.armed or app.owned:
                    return guided.failure(BackendError('Control is active', reason='setup_control_active'))
                hardware = commissioning.hardware()
                return guided.run(commissioning.setup, commissioning.setup.eos.url, hardware, self.location(),
                                  self.run_answers(), commissioning.reset)
        try:
            return await self.hass.async_add_executor_job(run)
        finally:
            await commissioning.coordinator.publish_snapshot()

    async def finish(self):
        # Only the tariff answers change, to show them again; the EOS configuration was written.
        return self.async_create_entry(title='', data={**self.config_entry.options, GUIDED_TARIFF: self.stored_tariff()})

    # A password typed on a page that was rejected for another field: the form never shows it again.
    typed_influx_password = None

    async def _step(self, group, user_input):
        if group == "house_sensors" and user_input is not None:
            user_input = {**dict.fromkeys((*SENSOR_OPTIONS,'backup_mode_entity'), ""), "weather_entity":"", **user_input}
        if group == "history" and user_input is not None:
            user_input = {"influx_url": "", "influx_user": "", "influx_password_env": "", **user_input}
            typed = user_input.get("influx_password")
            if user_input["influx_password_env"] and not typed:
                user_input["influx_password"] = ""
            elif not typed and self.typed_influx_password:
                user_input["influx_password"] = self.typed_influx_password
            self.typed_influx_password = typed or self.typed_influx_password
        from .bridge.configuration import entry_options
        base = entry_options(self.config_entry)
        values = {**base, **(user_input or {})}
        errors = {}
        if user_input is not None:
            errors = await check(self.hass, values, group == "connection", stage=group)
            if group == "history" and values["influx_password"] and values["influx_password_env"]:
                errors = {"influx_password_env": "influx_password_choice"}
            if not errors and group == 'house_sensors' and any(
                    user_input.get(key) and user_input.get(key) != base.get(key) for key in (*HOUSE_FIELDS, GRID_SIGN_OPTION)):
                # New sensors are checked before they are saved; the page only shows the result.
                self.pending_input = user_input
                await self.run_house_check()
                return await self.house_check_form(last_step=True)
            if not errors:
                if group == 'connection' and not same_url(base.get('eos_url'), values['eos_url']):
                    # Another address may be another EOS: until it announces itself there, the entry follows none.
                    self.hass.config_entries.async_update_entry(self.config_entry, unique_id=DOMAIN)
                saved = {**global_options(self.config_entry), **user_input}
                if group == 'connection':
                    mode, before = planning_mode(saved), planning_mode(base)
                    other_eos = not same_url(base.get('eos_url'), values['eos_url'])
                    if not mode == before == 'keep' or other_eos:
                        # Off until it is switched on for the configuration that is kept from now on.
                        saved[VEHICLE_GOALS_OPTION] = False
                    if mode != before or other_eos and before == 'keep':
                        await self.clear_goals()
                return self.async_create_entry(title="", data=without_devices(saved))
        resources = await self.hass.async_add_executor_job(eos_batteries, values) if group == 'connection' else None
        return self.async_show_form(step_id=group, data_schema=schema_for(group, values, resources), errors=errors,
                                    description_placeholders={'eos_addon_url': EOS_ADDON_URL} if group == 'connection' else None,
                                    last_step=True)

    def check_options(self):
        return {**global_options(self.config_entry), **self.pending_input}

    def check_sensors(self):
        from .bridge.configuration import STORAGE, subentry_rows
        values = self.check_options()
        battery, factor = battery_sensor(subentry_rows(self.config_entry.subentries, STORAGE))
        return Sensors(solar=values.get('pv_entity', ''), grid=values.get('grid_entity', ''),
                       house=values.get('house_entity', ''), battery=battery, battery_factor=factor,
                       grid_factor=grid_factor(values))

    def check_frame(self):
        from .bridge.configuration import entry_options
        return options_frame(entry_options(self.config_entry), battery=bool(self.check_sensors().battery))

    def check_history(self):
        coordinator = getattr(self.config_entry, 'runtime_data', None)
        return getattr(getattr(getattr(coordinator, 'app', None), 'history', None), 'read_range', None)

    async def async_step_house_check(self, user_input=None):
        """The result page of the new sensors; Submit saves them as they were entered."""
        if self.pending_input is None:
            return await self.async_step_init()
        return self.async_create_entry(title="", data=without_devices(
            {**global_options(self.config_entry), **self.pending_input, **self.house_check_changes(user_input)}))

    async def async_step_connection(self, user_input=None):
        return await self._step("connection", user_input)

    async def async_step_house_sensors(self, user_input=None):
        return await self._step("house_sensors", user_input)

    async def async_step_grid_limits(self, user_input=None):
        return await self._step("grid_limits", user_input)

    async def async_step_regulation(self, user_input=None):
        return await self._step("regulation", user_input)

    async def async_step_history(self, user_input=None):
        return await self._step("history", user_input)

    async def async_step_language_timeout(self, user_input=None):
        return await self._step("language_timeout", user_input)
