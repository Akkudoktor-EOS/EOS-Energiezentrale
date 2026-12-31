"""Backend-owned notices and control status, shared by the UI and HA logs."""
from ..sdk.values import instant, number
from ..sdk.measurements import MEASUREMENT_KEYS
from ..sdk.failures import AWAITED_REASONS, FORECAST_REASONS, IDLE_REASONS, SETUP_REASONS, command_failure_reason
from ..sdk.issues import safe_kind

ERROR_MESSAGES = {key: 'notice.' + key for key in (
    'eos', 'eos_price', 'accounting', 'device_pending', 'goal', 'runtime', 'forecast', 'release',
    'battery_limits', 'vehicle_limits', 'eos_measurements', 'wallbox', 'wallbox_stop', 'battery_read', 'wallbox_read', 'control_persistence', 'connection', 'control_resume',
    'vehicle_idle', 'assignment_save', 'battery_grid_charge', 'held_limits')}
# The measurements of the house EOS can plan without (it then uses the yearly consumption). While the control is
# off, a missing one is a calm hint, not a warning; with the control on, the control relies on them.
HOUSE_MEASUREMENTS = frozenset(('grid', 'house_total', 'solar'))
# The measurement keys of the panel texts for the readings the check names.
CHECK_MEASUREMENTS = {'solar': 'solar', 'grid': 'grid', 'house': 'house_total', 'battery': 'battery_charge'}
EXPORT_BLOCK_REASONS = ('negative_price', 'price_unknown', 'unsupported')
CRITICAL = {'runtime', 'release', 'wallbox_stop', 'control_persistence'}
# A wallbox this much weaker than EOS assumes is named; rounding of the voltage is not.
POWER_TOLERANCE = .95
CONTROL_STATUSES = ('waiting', 'read_only', 'backup', 'power_supply_waiting', 'cached_eos', 'syncing_vehicle', 'planning_vehicle', 'active')
BATTERY_LIMIT_STATUSES = ('failed', 'confirmed', 'pending', 'unmanaged')
CONNECTION_STATUSES = ('fetch_failed', 'plan_available', 'no_plan', 'local_history', 'history_available', 'no_samples', 'connecting', 'calculating', 'updating')


def view_state(data, now):
    """No device I/O: turn backend facts into an explicit presentation contract."""
    result = dict(data)
    notices = []
    from ..sdk.contracts import PowerSupplyReading
    from ..sdk.power_supply import supply_view
    raw_supply = data.get('power_supply') or {}
    supply = supply_view(PowerSupplyReading(raw_supply.get('state'), instant(raw_supply.get('sample'))), now
                         ) if raw_supply.get('state') not in (None, 'unsupported') else supply_view(None, now)
    result['power_supply'] = supply
    if supply.get('state') in ('backup', 'unknown'):
        backup = supply['state'] == 'backup'
        code = 'backup_power_active' if backup else 'backup_power_unknown'
        message = 'backup_power_paused' if backup and data.get('armed') and data.get('control_paused') else code
        notices.append({'id':'system/power_supply', 'code':code, 'message':'notice.'+message,
                        'severity':'info' if backup else 'warning', 'scope':'system', 'details':{}})
    if data.get('eos_planning') == 'external':
        notices.append({'id': 'system/eos_planning', 'code': 'eos_external_planning', 'message': 'notice.eos_external_planning',
                        'severity': 'info', 'scope': 'system', 'details': {}})
    elif data.get('eos_planning') == 'keep':
        notices.append({'id': 'system/eos_planning', 'code': 'eos_configuration_kept', 'message': 'notice.eos_configuration_kept',
                        'severity': 'info', 'scope': 'system', 'details': {}})
    if any((issue.get('details') or {}).get('reason') in SETUP_REASONS
           for device in (data.get('battery_group') or {}).get('devices') or () for issue in device.get('telemetry_status') or ()):
        # The device answers, but its battery needs it to be a storage: checking the connection would not help.
        notices.append({'id': 'system/inverter_has_storage', 'code': 'inverter_has_storage',
                        'message': 'notice.inverter_has_storage', 'severity': 'warning', 'scope': 'system', 'details': {}})
    check = data.get('measurement_check')
    if isinstance(check, dict) and check.get('status') in ('finding', 'note'):
        # A calm hint: the details are in the diagnostics of the settings, the change under Configure.
        named = sorted({CHECK_MEASUREMENTS[field] for item in check.get('findings') or () for field in item.get('fields') or ()
                        if field in CHECK_MEASUREMENTS})
        notices.append({'id': 'system/measurement_check', 'code': 'measurement_check',
                        'message': 'notice.measurement_check' if named else 'notice.measurement_check_general',
                        'severity': 'info', 'scope': 'system', 'measurements': named, 'details': {}})
    vehicles = data.get('vehicles') or [data]
    scopes = [(data, 'system', None)] + [(vehicle, f'vehicle/{index}', vehicle.get('name'))
        for index, vehicle in enumerate(vehicles[1:], 2)]
    for source, scope, name in scopes:
        for area, value in source.get('errors', {}).items():
            if scope != 'system' and area not in {'goal', 'vehicle_limits', 'wallbox', 'wallbox_stop', 'vehicle_idle', 'plan_fallback'}:
                continue
            # Without a state of charge EOS does answer, so this is not the outage text.
            without_soc = source.get('error_details', {}).get('eos', {}).get('reason') == 'plan_without_soc'
            code = 'eos_cached' if area == 'eos' and source.get('eos_cache') and not without_soc else area
            message = 'notice.eos_cached' if code == 'eos_cached' else ERROR_MESSAGES.get(area, 'notice.unknown')
            details = {'exception': safe_kind(value)}
            details.update(source.get('error_details', {}).get(area, {}))
            if area == 'vehicle_idle':
                # The wallbox's own cause selects a fixed text; unknown causes keep the generic one.
                reason = details.get('reason')
                message = 'notice.vehicle_idle_' + (reason if reason in IDLE_REASONS else 'unknown')
            elif area == 'runtime' and command_failure_reason(details):
                message = 'notice.runtime_' + command_failure_reason(details)
            elif area == 'control_resume' and details.get('reason') in AWAITED_REASONS:
                message = 'notice.control_resume_' + details['reason']
            elif area == 'forecast' and details.get('reason') in FORECAST_REASONS:
                message = 'notice.forecast_' + details['reason']
            elif area == 'eos' and code == 'eos' and details.get('reason') in ('plan_stale', 'plan_incomplete',
                                                                               'plan_without_soc'):
                message = 'notice.eos_' + details['reason']
            elif area == 'battery_failsafe':
                message = 'notice.battery_failsafe_' + (details.get('reason') if details.get('reason') in
                                                        ('eos_unreachable', 'plan_expired', 'soc_unknown') else 'plan_expired')
            elif area == 'vehicle_limits' and details.get('reason') == 'vehicle_values_missing':
                message = 'notice.vehicle_values_missing'
            elif area == 'plan_fallback':
                message = ('notice.plan_fallback_wait' if details.get('reason') == 'wait' else
                           'notice.plan_fallback_charge' if details.get('prices') else 'notice.plan_fallback_no_prices')
            elif area == 'export_block':
                message = 'notice.export_block_' + (details.get('reason') if details.get('reason') in EXPORT_BLOCK_REASONS else 'negative_price')
            notices.append({'id': f'{scope}/{area}', 'code': code, 'message': message,
                'severity': 'info' if area == 'export_block' else 'error' if area in CRITICAL else 'warning', 'scope': scope,
                'vehicle_name': name, 'details': details})
        planned = source.get('eos_vehicle') or {}
        eos_w, wallbox_w = planned.get('max_charge_power_w'), planned.get('wallbox_power_w')
        if eos_w and wallbox_w and wallbox_w < eos_w * POWER_TOLERANCE:
            # EOS keeps its value, so it plans too short; the text names both powers.
            notices.append({'id': f'{scope}/vehicle_power', 'code': 'vehicle_power_below_eos',
                            'message': 'notice.vehicle_power_below_eos', 'severity': 'info', 'scope': scope, 'vehicle_name': name,
                            'powers_w': {'eos': eos_w, 'wallbox': wallbox_w}, 'details': {}})
        report = source.get('source_configuration') or {}
        for kind in ('missing', 'unavailable'):
            measurements = [key for key in report.get(kind, []) if key in MEASUREMENT_KEYS
                            and (scope == 'system' or key == 'car_soc')
                            and not (supply['state'] == 'backup' and kind == 'unavailable'
                                     and key in ('grid', 'house_total')
                                     and not (key == 'house_total' and
                                         (report.get('sources', {}).get(key, {}).get('source') or {}).get('type') == 'backup')
                                     and report.get('sources', {}).get(key, {}).get('reason')
                                         not in ('unit_invalid', 'future_sample'))
                            and not (kind == 'unavailable' and key == 'solar'
                                and (instant(report.get('sources', {}).get(key, {}).get('warning_after')) or now) > now)]
            if kind == 'missing' and scope == 'system' and not data.get('armed'):
                optional = [key for key in measurements if key in HOUSE_MEASUREMENTS]
                measurements = [key for key in measurements if key not in HOUSE_MEASUREMENTS]
                if optional:
                    notices.append({'id': f'{scope}/sources_optional', 'code': 'sources_optional',
                        'message': 'notice.sources_optional', 'severity': 'info', 'scope': scope,
                        'vehicle_name': name, 'measurements': sorted(optional), 'details': {}})
            if measurements:
                notices.append({'id': f'{scope}/sources_{kind}', 'code': f'sources_{kind}',
                    'message': f'notice.sources_{kind}', 'severity': 'warning', 'scope': scope,
                    'vehicle_name': name, 'measurements': sorted(measurements), 'details': {}})
                notices[-1]['source_problems'] = [{'measurement':key,
                    'reason':report.get('sources', {}).get(key, {}).get('reason', kind),
                    'max_age_s':report.get('sources', {}).get(key, {}).get('max_age_s')}
                    for key in sorted(measurements)]
    result['notices'] = notices
    pending = {vehicle.get('vehicle_planning') for vehicle in vehicles}
    result['control_status'] = ('backup' if data.get('armed') and data.get('control_paused') and supply['state'] == 'backup' else
        'power_supply_waiting' if data.get('armed') and data.get('control_paused') and supply['state'] != 'grid' else
        'waiting' if data.get('control_waiting') else
        'read_only' if not data.get('armed') else 'cached_eos' if data.get('eos_cache') else
        'syncing_vehicle' if pending & {'goal_pending', 'limits_pending'} else
        'planning_vehicle' if 'plan_pending' in pending else 'active')
    eos_run = (data.get('eos_run') or {}).get('state')
    result['eos_status'] = (eos_run if eos_run in ('calculating', 'updating') else
        'fetch_failed' if data.get('errors', {}).get('eos') else
        # A valid plan may hold no instruction, e.g. without storage and with every vehicle unplugged.
        'plan_available' if any(data.get('plan', {}).values()) or data.get('plan_end') else 'no_plan')
    limits = data.get('battery_limits') or {}
    result['battery_limits_status'] = ('failed' if 'battery_limits' in data.get('errors', {}) else
        'confirmed' if limits.get('confirmed') else 'pending' if limits.get('managed') else 'unmanaged')
    soc = number(data.get('live', {}).get('battery_soc'))
    minimum = number(data.get('settings', {}).get('battery_min_soc'))
    result['battery_low'] = soc is not None and minimum is not None and soc <= minimum
    result['next_mode'], result['upcoming_plan'] = {}, {}
    for key, rows in data.get('plan', {}).items():
        future = [row for row in rows if (stamp := instant(row.get('time'))) is not None and stamp > now]
        result['upcoming_plan'][key] = future[:5]
        result['next_mode'][key] = next((row for row in future
            if row.get('mode') != data.get('live', {}).get(key + '_mode')), None)
    if data.get('vehicles'):
        result['vehicles'] = [view_state(vehicle, now) for vehicle in vehicles]
    return result
