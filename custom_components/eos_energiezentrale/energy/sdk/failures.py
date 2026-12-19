"""Structured failure reasons; never expose user values or raw responses."""
import errno

REASONS = frozenset({'unknown_fields', 'invalid_type', 'out_of_range', 'battery_bounds',
    'invalid_schedule', 'invalid_departure', 'invalid_departure_time', 'invalid_weekdays',
    'profile_invalid', 'profile_nonpositive_power', 'settings_unconfirmed',
    'effective_limits_unavailable', 'effective_limits_differ', 'goal_unconfirmed', 'resource_missing',
    'credential_unavailable', 'device_api_error', 'invalid_charge_plan', 'invalid_holiday_region',
    'setup_unsupported', 'setup_preview_expired', 'setup_conflict', 'setup_control_active',
    'setup_save_failed', 'setup_plan_pending', 'provider_missing', 'price_unavailable',
    'ocpp_not_connected', 'ocpp_command_rejected', 'ocpp_command_timeout', 'ocpp_start_unconfirmed',
    'ocpp_unsafe_state', 'ocpp_listener_failed', 'invalid_layout', 'heat_sensors_missing', 'setup_rejected',
    'heat_history_missing', 'heat_model_insufficient', 'heat_model_inaccurate', 'heat_model_profile', 'heat_keys_missing',
    'thermal_model', 'thermal_heat_inference', 'thermal_room_history', 'thermal_forecast', 'thermal_measurement',
    'thermal_other', 'duplicate_device', 'too_many_devices', 'invalid_mode'})
# Fixed causes of a failed Modbus request (_modbus_tcp.ModbusError.reason).
TRANSPORT_REASONS = frozenset({'rejected', 'not_acknowledged', 'readback_mismatch', 'invalid_response', 'connection_closed'})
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
    'feedin_ct', 'annual_kwh', 'inverter_power_w', 'horizon_hours', 'prediction_hours', 'interval_seconds',
    'layout', 'heat_curve_type', 'heat_slope', 'heat_level', 'heat_room_c', 'heat_norm_outdoor_c', 'heat_limit_c',
    'heat_flow_min_c', 'heat_flow_max_c', 'heat_base_flow_c', 'heat_start_c', 'heat_flow_at_norm_c',
    'heat_adjustment', 'heat_gain', 'heat', 'heat_model', 'heat_max_electric_w', 'heat_min_electric_w',
    'comfort_min_c', 'comfort_target_c', 'comfort_max_c', 'room_temperature_entity', 'outdoor_temperature_entity', 'heat_thermal_entity',
    'heat_entity', 'room_model', 'heat_standby_w', 'heat_block_s', 'heat_polish_s', 'heat_startup_wh', 'heat_warmup_s',
    'devices', 'entity', 'room_entity', 'occupancy_entity', 'nominal_w', 'reheat_w', 'boost_w', 'gap_hold_k',
    'gap_reheat_k', 'gap_boost_k', 'sensor_offset_k', 'comfort_margin_k', 'hold_c', 'manual_c', 'hvac_mode', 'fan_high', 'fan_quiet',
    'plan_max_age_min', 'manual_pause_min', 'repeat_min', 'mode'})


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


class DeviceReadError(HardwareAPIError):
    """The device state needed for a command could not be read; nothing was sent.

    Control keeps the last confirmed command while the device's last valid reading
    is recent (controller.held_read) and only then pauses as before.
    """


# Network errors of an unreachable device or service (connect, route, reset).
_NETWORK_ERRNOS = frozenset(getattr(errno, name) for name in (
    'ENETUNREACH', 'EHOSTUNREACH', 'ENETDOWN', 'EHOSTDOWN', 'ECONNREFUSED', 'ECONNRESET', 'ECONNABORTED', 'ETIMEDOUT')
    if hasattr(errno, name))


# Modbus exceptions of a gateway (e.g. Victron GX) whose target device is unreachable:
# 10 gateway path unavailable, 11 gateway target device failed to respond.
GATEWAY_UNREACHABLE = frozenset({10, 11})


def brief_device_failure(error):
    """A device command that may have reached the device but lacked a timely answer:
    a lost connection or a setting the device did not report back in time. A failed
    read before a command (DeviceReadError) is brief as well; nothing was sent."""
    return (connection_lost(error) or getattr(error, 'reason', None) == 'readback_mismatch'
            or isinstance(error, DeviceReadError))


def connection_lost(error):
    """True when a device or service could not be reached: timeout, refused or dropped
    connection, or a Modbus gateway that cannot reach its target device.

    A device that answered with a refusal or a wrong confirmation (other Modbus
    exceptions, readback mismatch, invalid response) is not a connection loss, even if
    an earlier timeout is part of the exception context.
    """
    for _ in range(6):
        if not isinstance(error, BaseException):
            return False
        reason = getattr(error, 'reason', None)
        if reason == 'connection_closed':
            return True
        if reason == 'rejected' and getattr(error, 'exception_code', None) in GATEWAY_UNREACHABLE:
            return True
        if isinstance(reason, str) and reason in TRANSPORT_REASONS:
            return False
        if isinstance(error, (TimeoutError, ConnectionError)):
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
