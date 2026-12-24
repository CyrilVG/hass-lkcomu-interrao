"""Read-only, event-driven electricity meter information on the existing device."""
from datetime import date, datetime, timedelta, time
from functools import partial
import logging
import math

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfEnergy
from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_track_state_change_event, async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from ._auto_rules import (
    AttemptJournal, SubmissionBlocked, due, period_key, prepare_readings, validate_period,
)
from ._auto_submit import resolve_source, source_value, source_readings, SOURCE_PREFIX, TARIFFS
from ._meter_values import monotonic_reading
from .const import CONF_AUTO_SUBMIT, DOMAIN, EVENT_AUTO_SUBMIT

_LOGGER = logging.getLogger(__name__)
AUTO_STATES = (
    "not_configured", "disabled", "scheduled", "waiting", "outside_period",
    "provider_unavailable", "blocked", "already_submitted", "accepted",
    "confirmed", "uncertain", "checking",
)
ATTEMPT_STATES = ("checking", "not_attempted", "accepted", "confirmed", "uncertain")


def configured_options(entry, unique_id):
    options = entry.options.get(CONF_AUTO_SUBMIT, {})
    if not isinstance(options, dict):
        return {}
    result = options.get(unique_id, {})
    return result if isinstance(result, dict) else {}


def comparison(zones, source_values, cabinet_values):
    """No missing zone is silently interpreted as zero."""
    differences = {}
    for zone in zones:
        source = source_values.get(zone)
        cabinet = cabinet_values.get(zone)
        differences[zone] = None if source is None or cabinet is None else round(source - cabinet, 3)
    total = None
    if differences and all(value is not None for value in differences.values()):
        total = round(sum(differences.values()), 3)
    return total, differences


def attempt_status(record):
    if record is None:
        return "not_attempted"
    return record.get("status") if record.get("status") in ("accepted", "confirmed") else "uncertain"


def auto_status(config, available, start, end, today, last_date, record, valid, now):
    if not config:
        return "not_configured"
    if record is not None and attempt_status(record) == "uncertain":
        return "uncertain"
    if not config.get("enabled"):
        return "disabled"
    if record is not None:
        return attempt_status(record)
    if not available:
        return "provider_unavailable"
    if start is None or end is None or not start <= today <= end:
        return "outside_period"
    if last_date is not None and start <= last_date <= end:
        return "already_submitted"
    if not valid:
        return "blocked"
    return "waiting" if due(now, config.get("day"), config.get("time")) else "scheduled"


def planned_time(config, start, end, now):
    """Show the earliest planned slot, never a promise of successful transfer."""
    if not config.get("enabled") or start is None or end is None:
        return None
    try:
        day = int(config["day"])
        if not 1 <= day <= 28:
            return None
        clock = time.fromisoformat(config["time"])
        candidate = max(start, start.replace(day=day))
        if candidate > end:
            return None
        return datetime.combine(candidate, clock, tzinfo=now.tzinfo).isoformat()
    except (ValueError, KeyError, TypeError):
        return None


class MeterDisplay:
    """One local snapshot and subscription set for all information sensors.

    It consumes existing coordinator data and local entity states. It never
    polls the provider, calls the submission manager or initiates a transfer.
    """

    def __init__(self, parent, entry, hass):
        self.parent = parent
        self.entry = entry
        self.hass = hass
        self.coordinator = parent._coordinator
        self.zones = tuple(sorted(parent._meter.zones))
        self.config = configured_options(entry, parent.unique_id)
        self.subscribers = set()
        self._unsubs = []
        self._source_unsub = None
        self._source_ids = set()
        self._journal = AttemptJournal(hass.config.path(".storage", DOMAIN + ".attempts"))
        self._journal_key = None
        self._journal_task = None
        self._record = None
        self._journal_ready = False
        self._last_event = {}
        self.snapshot = {}

    @callback
    def subscribe(self, listener):
        first = not self.subscribers
        self.subscribers.add(listener)
        if first:
            self._unsubs = [
                self.coordinator.async_add_listener(self._remote_changed),
                self.hass.bus.async_listen(EVENT_AUTO_SUBMIT, self._managed_event),
                async_track_time_interval(self.hass, self._time_changed, timedelta(minutes=1)),
            ]
            if self.config:
                self._unsubs.append(
                    self.hass.bus.async_listen("entity_registry_updated", self._registry_changed)
                )
                self._bind_sources()
            self._remote_changed()
        else:
            listener()
        return partial(self._unsubscribe, listener)

    @callback
    def _unsubscribe(self, listener):
        self.subscribers.discard(listener)
        if not self.subscribers:
            for unsub in self._unsubs:
                unsub()
            self._unsubs = []
            if self._source_unsub:
                self._source_unsub()
                self._source_unsub = None
            self._source_ids = set()
            if self._journal_task:
                self._journal_task.cancel()
                self._journal_task = None
            self._journal_key = None
            self._journal_ready = False

    @callback
    def _bind_sources(self):
        ids = set()
        references = [self.config.get(SOURCE_PREFIX + z) for z in self.zones]
        references.append(self.config.get("health_source"))
        for ref in references:
            if ref:
                try:
                    ids.add(resolve_source(self.hass, ref))
                except SubmissionBlocked:
                    pass
        if ids == self._source_ids and self._source_unsub:
            return
        if self._source_unsub:
            self._source_unsub()
            self._source_unsub = None
        self._source_ids = ids
        if ids:
            self._source_unsub = async_track_state_change_event(
                self.hass, tuple(ids), self._source_changed
            )

    @callback
    def _registry_changed(self, event):
        # A registry UUID might now resolve to a renamed or disabled sensor.
        self._bind_sources()
        self._update()

    @callback
    def _source_changed(self, event):
        self._update()

    @callback
    def _time_changed(self, _now):
        if self.config:
            self._bind_sources()
        self._remote_changed()

    @callback
    def _managed_event(self, event):
        data = event.data
        if data.get("entry_id") != self.entry.entry_id or data.get("meter_id") != self.parent.unique_id:
            return
        # Journal is the durable source of truth, not a notification event alone.
        self._schedule_journal_read(force=True)
        self._last_event = dict(data)
        self._update()

    def _meter(self):
        if not self.coordinator.last_update_success:
            return None
        return (self.coordinator.data or {}).get(self.parent._meter.id)

    def _period(self, meter):
        if meter is None:
            return None, None
        try:
            start, end = meter.submission_period
            if (isinstance(start, date) and not isinstance(start, datetime)
                    and isinstance(end, date) and not isinstance(end, datetime) and start <= end):
                return start, end
        except (ValueError, TypeError, AttributeError):
            pass
        return None, None

    @callback
    def _remote_changed(self):
        self._schedule_journal_read()
        self._update()

    @callback
    def _schedule_journal_read(self, force=False):
        if not self.config or not self.subscribers:
            return
        # Fallback only for locating the journal; do not display stale cabinet data.
        start, end = self._period(self._meter() or self.parent._meter)
        if start is None:
            return
        key = period_key(self.entry.entry_id, self.parent.unique_id, start, end)
        if not force and key == self._journal_key:
            return
        if key != self._journal_key:
            self._record = None
            self._last_event = {}
        self._journal_ready = False
        self._journal_key = key
        if self._journal_task:
            self._journal_task.cancel()
        self._journal_task = self.hass.async_create_task(self._read_journal(key))

    async def _read_journal(self, key):
        try:
            record = await self.hass.async_add_executor_job(self._journal.read, key)
        except OSError:
            _LOGGER.warning("Unable to read meter attempt journal for display")
            record = {"status": "uncertain", "reason": "journal_unavailable"}
        if self.subscribers and key == self._journal_key:
            self._record = record
            self._journal_ready = True
            self._update()

    @callback
    def _update(self):
        now = dt_util.now()
        meter = self._meter()
        start, end = self._period(meter)
        today = now.date()
        local_values, sources, errors, cabinet = {}, {}, {}, {}
        last_date = None if meter is None else meter.last_indications_date
        if not isinstance(last_date, date) or isinstance(last_date, datetime):
            last_date = None
        for zone in self.zones:
            ref = self.config.get(SOURCE_PREFIX + zone)
            if ref:
                try:
                    entity_id, _, value = source_value(self.hass, ref)
                    local_values[zone] = value
                    sources[zone] = entity_id
                except SubmissionBlocked as exc:
                    errors[zone] = str(exc)
                    try:
                        sources[zone] = resolve_source(self.hass, ref)
                    except SubmissionBlocked:
                        pass
            data = None if meter is None else meter.zones.get(zone)
            cabinet[zone] = None if data is None else monotonic_reading(
                data.today_indication, data.last_indication, None
            )
        difference, by_zone = comparison(self.zones, local_values, cabinet)
        valid = False
        validation_error = None
        preflight_error = None
        if self.config:
            try:
                raw = source_readings(self.hass, self.config, self.zones)
                valid = True
            except SubmissionBlocked as exc:
                validation_error = str(exc)
            if valid and meter is not None:
                try:
                    if not getattr(meter, "is_submission_available", True):
                        raise SubmissionBlocked("provider_rejects_submission")
                    validate_period(start, end, today, last_date)
                    prepare_readings(raw, {
                        z: (meter.zones[z].last_indication, meter.zones[z].today_indication)
                        for z in self.zones if z in meter.zones
                    })
                except SubmissionBlocked as exc:
                    valid = False
                    preflight_error = str(exc)
        status = auto_status(self.config, meter is not None, start, end,
                             today, last_date, self._record, valid, now)
        if self.config.get("enabled") and self._record is None and not self._journal_ready:
            if status in ("scheduled", "waiting"):
                status = "checking"
        active = start is not None and start <= today <= end
        self.snapshot = {
            "local": local_values, "sources": sources, "source_errors": errors,
            "cabinet": cabinet, "difference": difference, "differences": by_zone,
            "start": start, "end": end, "active": active,
            "last_submission": last_date, "cabinet_available": meter is not None,
            "auto_status": status,
            "attempt_status": attempt_status(self._record) if self._journal_ready else "checking",
            "record": self._record, "event": self._last_event,
            "validation_error": validation_error, "preflight_error": preflight_error,
            "planned_time": planned_time(self.config, start, end, now),
        }
        for listener in tuple(self.subscribers):
            listener()


class MeterDisplaySensor(SensorEntity):
    """An informational entity, without duplicate long-term energy statistics."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, display, kind, zone=None):
        self._display = display
        self._kind = kind
        self._zone = zone
        suffix = f"local_{zone}" if kind == "local" else kind
        self._attr_unique_id = f"{display.parent.unique_id}_info_{suffix}"
        self.entity_id = f"{display.parent.entity_id}_info_{suffix}"
        self._attr_device_info = display.parent.device_info
        self._attr_translation_key = f"meter_{suffix}"
        self._attr_available = False
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        if kind in ("local", "difference"):
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_suggested_display_precision = 2
            # The original Utility Meter already owns the energy statistics.
            self._attr_state_class = None
        elif kind == "window":
            self._attr_icon = "mdi:calendar-clock"
        elif kind == "last_submission":
            self._attr_device_class = SensorDeviceClass.DATE
        elif kind == "auto_status":
            self._attr_icon = "mdi:calendar-sync"
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(AUTO_STATES)
        elif kind == "attempt_status":
            self._attr_icon = "mdi:clipboard-check-outline"
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(ATTEMPT_STATES)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self._display.subscribe(self._handle_update))

    @callback
    def _handle_update(self):
        snap = self._display.snapshot
        attrs = {}
        if self._kind == "local":
            zone = self._zone
            value = snap["local"].get(zone)
            attrs = {
                "tariff": zone,
                "source": snap["sources"].get(zone),
                "to_submit": None if value is None else math.floor(value),
                "cabinet_reading": snap["cabinet"].get(zone),
                "difference_from_cabinet": snap["differences"].get(zone),
                "source_error": snap["source_errors"].get(zone),
            }
        elif self._kind == "difference":
            value = snap["difference"]
            attrs = {"by_tariff": snap["differences"]}
        elif self._kind == "window":
            start, end = snap["start"], snap["end"]
            value = None if start is None else f"{start:%d.%m}–{end:%d.%m}"
            attrs = {
                "start_date": start.isoformat() if start else None,
                "end_date": end.isoformat() if end else None,
                "active": snap["active"],
            }
        elif self._kind == "last_submission":
            value = snap["last_submission"]
        elif self._kind == "auto_status":
            value = snap["auto_status"]
            attrs = {
                "enabled": self._display.config.get("enabled", False),
                "scheduled_day": self._display.config.get("day"),
                "scheduled_time": self._display.config.get("time"),
                "planned_time": snap["planned_time"],
                "source_validation_error": snap["validation_error"],
                "preflight_error": snap["preflight_error"],
                "cabinet_available": snap["cabinet_available"],
                "last_event_status": snap["event"].get("status"),
                "last_event_reason": snap["event"].get("reason"),
            }
        else:
            value = snap["attempt_status"]
            record = snap["record"] or {}
            attrs = {
                "attempt_time": record.get("time"),
                "indications": record.get("indications"),
                "reason": record.get("reason"),
                "period_start": record.get("period_start"),
                "period_end": record.get("period_end"),
            }
        self._attr_native_value = value
        self._attr_available = value is not None
        self._attr_extra_state_attributes = attrs
        self.async_write_ha_state()


def build_display_entities(parent, config_entry, hass):
    """Register one set of info sensors on the existing account device."""
    display = MeterDisplay(parent, config_entry, hass)
    result = {}
    for kind in ("window", "last_submission", "auto_status"):
        result[kind] = MeterDisplaySensor(display, kind)
    if display.config:
        for zone in display.zones:
            if zone in TARIFFS and display.config.get(SOURCE_PREFIX + zone):
                result[f"local_{zone}"] = MeterDisplaySensor(display, "local", zone)
        if any(key.startswith("local_") for key in result):
            result["difference"] = MeterDisplaySensor(display, "difference")
        result["attempt_status"] = MeterDisplaySensor(display, "attempt_status")
    return result
