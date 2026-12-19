"""Native metering, SoC estimates, EOS modes and every value of the start page tiles."""
from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers import entity_registry as er

from .energy.sdk.values import instant
from .energy.views.overview_layout import DEFAULT_ENTITIES, entity_items, tile_key
from .entity import EnergyEntity

SENSORS = {
    "solar": ("kW", "power"), "house": ("kW", "power"), "heat": ("kW", "power"),
    "grid": ("kW", "power"), "car": ("kW", "power"), "battery": ("kW", "power"), "house_total": ("kW", "power"),
    "battery_charge": ("kW", "power"), "battery_discharge": ("kW", "power"),
    "battery_soc": ("%", "battery"), "car_soc": ("%", "battery"),
    "car_soc_factor": (None, None), "price": ("ct/kWh", None),
    "battery_mode": (None, None), "car_mode": (None, None), "car_status": (None, None),
}


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator=entry.runtime_data
    entities=[EnergySensor(coordinator,key) for key in SENSORS]
    for identity,app,_ in getattr(coordinator.app,"controllers",[]):
        entities.extend(VehicleSensor(coordinator,identity,app.config.options["vehicle_name"],key)
                        for key in ("car","car_soc","car_soc_factor","car_mode","car_status"))
    data = coordinator.data or {}
    for item in entity_items(data.get("features"), data.get("vehicles")):
        fields = ("range_km", "reached_at") if item["id"] == "vehicle" else (None,)
        entities.extend(TileSensor(coordinator, item, field) for field in fields)
    async_add_entities(entities)
    heat_device_sensors(hass, entry, coordinator, async_add_entities)


def heat_device_sensors(hass, entry, coordinator, async_add_entities):
    """One set point sensor per climate device of the heat area; devices are added and removed in the panel."""
    known = {}

    def sync():
        configured = ((coordinator.data or {}).get("climate") or {}).get("configured")
        if not isinstance(configured, list):
            return
        added = [HeatDeviceSensor(coordinator, ident) for ident in configured if ident not in known]
        for sensor in added:
            known[sensor.device] = sensor
        if added:
            async_add_entities(added)
        registry = er.async_get(hass)
        for ident in [ident for ident in known if ident not in configured]:
            sensor = known.pop(ident)
            if sensor.entity_id and registry.async_get(sensor.entity_id):
                registry.async_remove(sensor.entity_id)

    entry.async_on_unload(coordinator.async_add_listener(sync))
    sync()


# Main value, unit, device class and state class of each tile kind; other fields become attributes.
ENERGY = ("kwh", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL)
MONEY = ("eur", "EUR", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL)
PERCENT = ("percent", "%", None, SensorStateClass.MEASUREMENT)
TILE_SENSORS = {
    "consumption": ENERGY, "pv_energy": ENERGY, "grid_energy": ENERGY, "battery_energy": ENERGY,
    "cost": MONEY, "grid_cost": MONEY, "battery_cost": MONEY, "net_cost": MONEY, "feed_in": MONEY, "savings": MONEY,
    # Savings of everything except vehicle charging; the vehicle part is the savings sensor of the car.
    "savings_split": ("other_eur", "EUR", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL),
    # The whole previous period and a projection are no running totals.
    "cost_compare": ("previous_eur", "EUR", SensorDeviceClass.MONETARY, None),
    "cost_forecast": ("eur", "EUR", SensorDeviceClass.MONETARY, None),
    "grid_price": ("price_ct", "ct/kWh", None, SensorStateClass.MEASUREMENT),
    "autarky": PERCENT, "self_consumption": PERCENT,
    "co2_savings": ("kg", "kg", SensorDeviceClass.WEIGHT, SensorStateClass.TOTAL),
    "pv_today": ENERGY, "pv_tomorrow": ("kwh", "kWh", SensorDeviceClass.ENERGY, None),
    "cheapest_window": ("start", None, SensorDeviceClass.TIMESTAMP, None),
    "battery_outlook": ("time", None, SensorDeviceClass.TIMESTAMP, None),
    "next_event": ("time", None, SensorDeviceClass.TIMESTAMP, None),
    "range_km": ("range_km", "km", SensorDeviceClass.DISTANCE, SensorStateClass.MEASUREMENT),
    "reached_at": ("reached_at", None, SensorDeviceClass.TIMESTAMP, None),
}
FIXED_CONSUMERS = ("total", "house", "heat", "car")


def tile_translation_key(item, field=None):
    """Translation of a tile sensor: kind, period and consumer; vehicles by name placeholder."""
    if item["id"] == "vehicle":
        return f"tile_vehicle_{field}"
    parts = ["tile", item["id"], item.get("period")]
    consumer = item.get("consumer")
    if consumer is not None:
        parts.append(consumer if consumer in FIXED_CONSUMERS else "vehicle")
    return "_".join(part for part in parts if part)


class TileSensor(EnergyEntity, SensorEntity):
    """One value of a start page tile; month and year values follow a slower background refresh."""

    def __init__(self, coordinator, item, field=None):
        key = tile_key(item)
        super().__init__(coordinator, f"tile_{key}{'_' + field if field else ''}")
        self.item, self.tile = item, key
        self.spec = TILE_SENSORS[field or item["id"]]
        self._attr_translation_key = tile_translation_key(item, field)
        consumer = item.get("consumer") or ""
        if consumer.startswith("car/") or item["id"] == "vehicle":
            names = {option.get("id"): option.get("name") for option in (coordinator.data or {}).get("vehicles") or []}
            self._attr_translation_placeholders = {"vehicle": str(names.get(consumer[4:]) or (coordinator.data or {}).get("vehicle_name")
                                                                  or coordinator.app.config.options.get("vehicle_name") or "E-Auto")}
        _, unit, device_class, state_class = self.spec
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        if unit is not None:
            self._attr_suggested_display_precision = 0 if unit == "km" else 2 if unit in ("EUR", "kWh") else 1
        self._attr_entity_registry_enabled_default = key in DEFAULT_ENTITIES or item["id"] == "vehicle"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.coordinator.register_tile_entity(self.item)

    async def async_will_remove_from_hass(self):
        self.coordinator.unregister_tile_entity(self.item)
        await super().async_will_remove_from_hass()

    @property
    def value(self):
        return self.coordinator.tile_value(self.tile) or {}

    @property
    def native_value(self):
        field = self.spec[0]
        raw = self.value.get(field) if self.value.get("available") else None
        if raw is None:
            return None
        return instant(raw) if self.device_class == SensorDeviceClass.TIMESTAMP else raw

    @property
    def last_reset(self):
        """Start of the running day, month or year for totals that restart each period."""
        if self.state_class != SensorStateClass.TOTAL:
            return None
        now = datetime.now(self.coordinator.app.config.zone)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        period = self.item.get("period", "day")
        return start.replace(day=1) if period == "month" else start.replace(month=1, day=1) if period == "year" else start

    @property
    def extra_state_attributes(self):
        field = self.spec[0]
        return {key: value for key, value in self.value.items() if key not in ("available", field) and value is not None} or None


class EnergySensor(EnergyEntity, SensorEntity):
    def __init__(self, coordinator, key):
        super().__init__(coordinator, key)
        if key in {"car", "car_soc", "car_soc_factor", "car_mode", "car_status"}:
            self._attr_translation_placeholders = {
                "vehicle": "E-Autos" if isinstance(getattr(coordinator.app,"controllers",None),list) else coordinator.app.config.options.get("vehicle_name", "E-Auto").strip()}
        unit, device_class = SENSORS[key]
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        if unit is not None or key == "car_soc_factor":
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 2 if unit == "kW" else 1

    @property
    def native_value(self):
        live = (self.coordinator.data or {}).get("live", {})
        value = live.get("car_soc" if self.key == "car_soc_factor" else self.key)
        if value is None:
            return None
        if self.key == "car_soc_factor":
            return value / 100
        return value / 1000 if self.native_unit_of_measurement == "kW" else value

    @property
    def extra_state_attributes(self):
        if self.key in {"car_soc", "car_soc_factor"}:
            return {"source": (self.coordinator.data or {}).get("live", {}).get("soc_source")}
        return None


class HeatDeviceSensor(EnergyEntity, SensorEntity):
    """The set point the heat area wants for one climate device; in trial operation it is only shown."""
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, device):
        super().__init__(coordinator, f"heat_device_{device}")
        self.device = device
        self._attr_translation_key = "heat_device"
        self._attr_translation_placeholders = {"device": device.replace("_", " ").title()}

    @property
    def row(self):
        view = (self.coordinator.data or {}).get("climate") or {}
        return next((item for item in view.get("devices") or [] if item.get("id") == self.device), None)

    @property
    def available(self):
        view = (self.coordinator.data or {}).get("climate") or {}
        return super().available and self.device in (view.get("configured") or [])

    @property
    def native_value(self):
        wanted = (self.row or {}).get("wanted") or {}
        return wanted.get("setpoint_c")

    @property
    def extra_state_attributes(self):
        view = (self.coordinator.data or {}).get("climate") or {}
        row = self.row
        if row is None:
            return {"mode": view.get("mode")}
        wanted = row.get("wanted") or {}
        values = {"mode": view.get("mode"), "status": row.get("status"), "reason": wanted.get("reason"),
                  "applied": row.get("applied"), "planned_w": row.get("plan_w"), "plan_basis": row.get("plan_basis"),
                  "protecting": row.get("protecting"), "room_c": row.get("room_c"),
                  "fan_mode": wanted.get("fan_mode"), "hvac_mode": wanted.get("hvac_mode"),
                  "paused_until": row.get("paused_until"), "climate_entity": row.get("entity")}
        return {key: value for key, value in values.items() if value is not None}


class VehicleSensor(EnergySensor):
    """Stable per-vehicle entities in addition to the aggregate charger power."""
    def __init__(self,coordinator,identity,name,key):
        super().__init__(coordinator,key)
        self.identity=identity
        self._attr_unique_id=f"{coordinator.entry.entry_id}_vehicle_{identity}_{key}"
        self._attr_translation_placeholders={"vehicle":name}

    @property
    def vehicle_live(self):
        return next((item["live"] for item in (self.coordinator.data or {}).get("vehicles",[])
                     if item["id"]==self.identity),{})

    @property
    def native_value(self):
        value=self.vehicle_live.get("car_soc" if self.key=="car_soc_factor" else self.key)
        if value is None:
            return None
        if self.key=="car_soc_factor":
            return value/100
        return value/1000 if self.native_unit_of_measurement=="kW" else value

    @property
    def extra_state_attributes(self):
        return {"vehicle_id":self.identity,"source":self.vehicle_live.get("soc_source")}
