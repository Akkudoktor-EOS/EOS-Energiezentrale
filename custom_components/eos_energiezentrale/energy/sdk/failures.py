"""Structured failure reasons; never expose user values or raw responses."""
import errno
import socket

REASONS = frozenset({'unknown_fields', 'invalid_type', 'out_of_range', 'battery_bounds',
    'invalid_schedule', 'invalid_departure', 'invalid_departure_time', 'invalid_weekdays',
    'profile_invalid', 'profile_nonpositive_power', 'settings_unconfirmed',
    'effective_limits_unavailable', 'effective_limits_differ', 'goal_unconfirmed', 'resource_missing',
    'credential_unavailable', 'device_api_error', 'invalid_charge_plan', 'invalid_holiday_region',
    'setup_unsupported', 'setup_preview_expired', 'setup_conflict', 'setup_control_active',
    'setup_save_failed', 'setup_plan_pending', 'provider_missing', 'price_unavailable',
    'ocpp_not_connected', 'ocpp_command_rejected', 'ocpp_command_timeout', 'ocpp_start_unconfirmed',
    'ocpp_unsafe_state', 'ocpp_listener_failed', 'invalid_layout', 'grid_charge_disabled', 'grid_charge_mode',
    'invalid_appliance', 'invalid_entity', 'entity_unavailable', 'entity_required', 'entity_in_use', 'window_too_short', 'appliance_running',
    'appliance_missing', 'too_many_appliances', 'appliances_unsupported', 'appliances_unreadable',
    'program_required', 'program_missing', 'release_missing', 'appliance_not_ready', 'power_on_unanswered',
    'planning_failed', 'no_plan', 'run_timeout', 'goals_conflict', 'measurement_check_unconfirmed', 'eos_external_planning',
    'no_controllable_device'})
# Fixed causes of a failed Modbus request (_modbus_tcp.ModbusError.reason).
TRANSPORT_REASONS = frozenset({'rejected', 'not_acknowledged', 'readback_mismatch', 'invalid_response', 'connection_closed'})
# Fixed causes of a device state that forbids a command, found before anything is written
# (ModbusError.reason of a plugin's precondition check). Retrying at once does not help.
DEVICE_STATE_REASONS = frozenset({'device_identity', 'telemetry_missing', 'storage_mode', 'forcible_foreign',
                                  'power_limits_invalid', 'remote_block_unreadable', 'ess_service_missing',
                                  'limits_unsupported', 'backup_operation', 'storage_fault', 'battery_limits_invalid',
                                  'limit_unit_missing', 'limit_range_unsuitable', 'protocol_unsupported',
                                  'limit_not_returnable'})
# Those of them that already refuse the read; the source diagnostics of the panel name them.
READ_REASONS = frozenset({'device_identity', 'protocol_unsupported'})
# Those that can end on their own, e.g. a service of the device that starts late, a power cut or a battery too cold:
# control pauses with the cause as its notice and checks again, as for an unreachable device.
AWAITED_REASONS = frozenset({'ess_service_missing', 'backup_operation', 'storage_fault', 'limit_not_returnable'})
FIELDS = frozenset({'target_soc', 'pv_target_soc', 'reserve_w', 'regulation_interval_s',
    'battery_min_soc', 'battery_max_soc', 'battery_pv_min_soc', 'battery_pv_wait_s', 'battery_pv_surplus_w',
    'pv', 'fast', 'battery_pv_support', 'battery_pv_start', 'phase_auto', 'fixed_phases', 'schedule', 'departure',
    'departure_time', 'weekdays', 'capacity_wh', 'nominal_capacity_wh', 'max_charge_power_w',
    'max_discharge_power_w', 'min_charge_power_w', 'min_soc_percentage', 'max_soc_percentage',
    'min_soc_deadline_datetime', 'min_soc_max_duration_h', 'charge_rates', 'profile_adjustment', 'password_env',
    'charge_plans', 'holiday_state', 'holiday_locality', 'holiday_catholic',
    'pv_price_ct', 'pv_price_source', 'efficiency_source', 'charge_efficiency', 'discharge_efficiency',
    'initial_price_ct', 'base_price_eur_month', 'base_price_history', 'co2_factor_g',
    'latitude', 'longitude', 'timezone', 'resource', 'planes', 'pv_provider', 'weather_provider',
    'price_provider', 'load_provider', 'price_ct', 'price_zones', 'fee_ct', 'vat_percent', 'bidding_zone',
    'feedin_ct', 'feedin_provider', 'feedin_bidding_zone', 'feedin_fee_ct', 'direct_marketing', 'tibber_token',
    'tibber_home_id', 'fee_zones', 'annual_kwh', 'inverter_power_w', 'horizon_hours', 'prediction_hours', 'interval_seconds',
    'layout', 'name', 'kind', 'repeat', 'auto', 'shadow', 'entity', 'power_entity', 'energy_wh', 'duration_min',
    'window_start', 'window_end', 'program', 'release_entity', 'state_entity', 'state_ready', 'state_running', 'power_switch', 'plan_resource'})


class BatteryMissing(ValueError):
    """EOS has no battery under the configured resource."""


class BackendError(ValueError):
    def __init__(self, message, *, reason, fields=()):
        super().__init__(message)
        self.reason = reason if reason in REASONS else 'invalid_type'
        self.fields = sorted(set(fields) & FIELDS)


class PluginParameterError(BackendError):
    def __init__(self, message, parameter=None):
        super().__init__(message, reason='invalid_type')
        self.parameter = parameter


class HardwareAPIError(OSError):
    def __init__(self, message, *, reason='device_api_error', fields=()):
        super().__init__(message)
        self.reason = reason if reason in REASONS else 'device_api_error'
        self.fields = sorted(set(fields) & FIELDS)


class GridChargeUnavailable(HardwareAPIError):
    """The storage refuses charging from the grid by its own setting; nothing was written.

    Raised by a battery plugin for a 'grid_charge' command before any write. Control keeps
    running: it holds the storage charge instead (no discharge) and shows a warning.
    ``reason`` 'grid_charge_mode': the charge would end the operating mode the user has chosen.
    """

    def __init__(self, message='Charging from the grid is disabled in the device', *, reason='grid_charge_disabled'):
        super().__init__(message, reason=reason)


class DeviceReadError(HardwareAPIError):
    """The device state needed for a command could not be read; nothing was sent.

    Control keeps the last confirmed command while the device's last valid reading
    is recent (controller.held_read) and only then pauses as before.
    """


# Network errors of an unreachable device or service (connect, route, reset).
_NETWORK_ERRNOS = frozenset(getattr(errno, name) for name in (
    'ENETUNREACH', 'EHOSTUNREACH', 'ENETDOWN', 'EHOSTDOWN', 'EADDRNOTAVAIL', 'ECONNREFUSED', 'ECONNRESET',
    'ECONNABORTED', 'ETIMEDOUT')
    if hasattr(errno, name))


# Modbus exceptions of a gateway (e.g. Victron GX) whose target device is unreachable:
# 10 gateway path unavailable, 11 gateway target device failed to respond.
GATEWAY_UNREACHABLE = frozenset({10, 11})


# Exception 4 (device failure) is a refusal, unless a driver reports it as not acknowledged: that device, e.g. a Sungrow
# WiNet-S, answers so by chance while it is busy, and has done nothing else for several attempts.
DEVICE_FAILURE = 4
# Modbus exceptions of a busy device: 5 acknowledge (still processing), 6 server device busy.
DEVICE_BUSY = frozenset({5, 6})
# Fixed causes of a failed device command shown with their own text; 'device_busy' stands for
# a refusal with a DEVICE_BUSY code.
COMMAND_REASONS = frozenset({'rejected', 'device_busy', 'not_acknowledged', 'readback_mismatch',
                             'invalid_response'}) | DEVICE_STATE_REASONS


def brief_device_failure(error):
    """A device command that may have reached the device but lacked a timely answer:
    a lost connection, a setting the device did not report back in time, a write the
    device did not acknowledge correctly or a refusal because it is busy. A command is
    idempotent and confirmed by reading it back, so it is sent again. A failed read
    before a command (DeviceReadError) is brief as well; nothing was sent."""
    reason = getattr(error, 'reason', None)
    return (connection_lost(error) or reason in ('readback_mismatch', 'not_acknowledged')
            or reason == 'rejected' and getattr(error, 'exception_code', None) in DEVICE_BUSY
            or isinstance(error, DeviceReadError))


def command_failure_reason(details):
    """The fixed cause of a failed device command from its failure details, or None."""
    reason = details.get('reason') if isinstance(details, dict) else None
    if reason == 'rejected' and details.get('exception_code') in DEVICE_BUSY:
        return 'device_busy'
    return reason if reason in COMMAND_REASONS else None


def pauses_control(error):
    """True for a failure that can end on its own: control pauses instead of switching off."""
    reason = getattr(error, 'reason', None)
    return connection_lost(error) or isinstance(reason, str) and reason in AWAITED_REASONS


def connection_lost(error):
    """True when a device or service could not be reached: timeout, refused or dropped
    connection, a host name that is not resolved, a Modbus gateway that cannot reach its target
    device, or a device too busy to answer.

    An empty answer to a reading (DeviceReadError with 'invalid_response') counts as too busy.
    A device that answered with a refusal or a wrong confirmation (other Modbus
    exceptions, readback mismatch, invalid response) or whose state forbids the command
    is not a connection loss, even if an earlier timeout is part of the exception context.
    """
    for _ in range(6):
        if not isinstance(error, BaseException):
            return False
        reason = getattr(error, 'reason', None)
        if reason == 'connection_closed':
            return True
        if reason == 'rejected' and getattr(error, 'exception_code', None) in GATEWAY_UNREACHABLE:
            return True
        if reason == 'not_acknowledged' and getattr(error, 'exception_code', None) == DEVICE_FAILURE:
            return True
        if reason == 'invalid_response' and isinstance(error, DeviceReadError):
            return True
        if isinstance(reason, str) and reason in TRANSPORT_REASONS | DEVICE_STATE_REASONS:
            return False
        if isinstance(error, (TimeoutError, ConnectionError, socket.gaierror)):
            return True
        if isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS:
            return True
        error = reason if isinstance(reason, BaseException) else (error.__cause__ or error.__context__)
    return False

# Why a wallbox delivers no power although charging is enabled (reported by plugins).
IDLE_REASONS = frozenset({
    'vehicle_complete', 'vehicle_waiting', 'access_control', 'load_management', 'ocpp', 'grid_monitoring',
    'unbalanced_load', 'charger_overtemperature', 'charger_error', 'charger_logic', 'simulating_unplug',
    'phase_switch', 'min_pause', 'reconnect_delay', 'adapter', 'unknown'})


class SolutionStartUnknown(ValueError):
    """The start of an EOS solution could not be matched to its energy management run."""


# Why the EOS forecast could not be read; each selects a fixed panel text (notice.forecast_<reason>).
FORECAST_REASONS = frozenset({'timeout', 'unreachable', 'http_error', 'start_unknown', 'invalid_solution', 'unknown'})


def forecast_failure_reason(error):
    """The fixed cause of a failed forecast read (FORECAST_REASONS); no response content or URL is kept.

    A timeout counts even when it is wrapped (URLError reason, exception chain).
    """
    from urllib.error import HTTPError
    if isinstance(error, SolutionStartUnknown):
        return 'start_unknown'
    if isinstance(error, HTTPError):
        return 'http_error'
    current = error
    for _ in range(6):
        if isinstance(current, TimeoutError):
            return 'timeout'
        nested = getattr(current, 'reason', None)
        current = nested if isinstance(nested, BaseException) else (current.__cause__ or current.__context__)
        if not isinstance(current, BaseException):
            break
    if connection_lost(error) or isinstance(error, OSError):
        return 'unreachable'
    if isinstance(error, (ValueError, TypeError, KeyError, ArithmeticError)):
        return 'invalid_solution'
    return 'unknown'
