"""Opt-in electricity submission, with an explicit preview and an attempt journal."""
import asyncio
from datetime import timedelta
import logging

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from inter_rao_energosbyt.enums import ServiceType
from inter_rao_energosbyt.interfaces import AbstractSubmittableMeter

from ._auto_rules import (
    AttemptJournal, SubmissionBlocked, due, parse_reading, period_key,
    prepare_readings, validate_period,
)
from .const import CONF_AUTO_SUBMIT, CONF_DEV_PRESENTATION, DATA_ENTITIES, DOMAIN, EVENT_AUTO_SUBMIT

_LOGGER = logging.getLogger(__name__)


class SubmissionUncertain(HomeAssistantError):
    """The provider may have accepted the request; it must not be replayed."""

SOURCE_PREFIX = "source_"
TARIFFS = ("t1", "t2", "t3")
CHECK_INTERVAL = timedelta(minutes=1)
RECHECK_SECONDS = 900
HEALTH_MAX_AGE = timedelta(hours=2)


def configured_meters(hass, entry):
    """Only electricity meters managed by this config entry and supporting submission."""
    from .sensor import LkcomuMeter
    entities = hass.data.get(DATA_ENTITIES, {}).get(entry.entry_id, {}).get(LkcomuMeter, {})
    return {
        obj.unique_id: obj for obj in entities.values()
        if isinstance(obj, LkcomuMeter)
        and obj._account.service_type == ServiceType.ELECTRICITY
        and not obj._account_config.get(CONF_DEV_PRESENTATION)
        and isinstance(obj._meter, AbstractSubmittableMeter)
        and obj._meter.zones
        and set(obj._meter.zones).issubset(TARIFFS)
    }


def resolve_source(hass, reference):
    """Use registry identity when possible, so a renamed source stays linked."""
    if not isinstance(reference, str) or not reference:
        raise SubmissionBlocked("source_missing")
    item = er.async_get(hass).async_get(reference)
    if item is not None:
        if item.platform == DOMAIN or item.disabled_by is not None:
            raise SubmissionBlocked("invalid_source")
        reference = item.entity_id
    if not reference.startswith("sensor."):
        raise SubmissionBlocked("invalid_source")
    return reference


def source_value(hass, reference):
    entity_id = resolve_source(hass, reference)
    state = hass.states.get(entity_id)
    if state is None:
        raise SubmissionBlocked("source_unavailable")
    attrs = state.attributes
    if (
        attrs.get("device_class") != "energy"
        or attrs.get("unit_of_measurement") != "kWh"
        or attrs.get("state_class") != "total_increasing"
    ):
        raise SubmissionBlocked("invalid_energy_source")
    return entity_id, state, parse_reading(state.state)


def source_readings(hass, config, zones):
    """Read the real zone sources; paused tariff counters must not be aged out."""
    if set(config.get("zones", ())) != set(zones):
        raise SubmissionBlocked("zone_mismatch")
    result = {}
    seen = set()
    for zone in zones:
        entity_id, _, value = source_value(hass, config.get(SOURCE_PREFIX + zone))
        if entity_id in seen:
            raise SubmissionBlocked("duplicate_source")
        result[zone] = value
        seen.add(entity_id)
    if health := config.get("health_source"):
        _, state, _ = source_value(hass, health)
        last_reported = getattr(state, "last_reported", state.last_updated)
        if dt_util.utcnow() - last_reported > HEALTH_MAX_AGE:
            raise SubmissionBlocked("health_source_stale")
    return result


class AutoSubmitManager:
    """Runtime bound to a single config entry; nothing runs until enabled."""

    def __init__(self, hass: HomeAssistant, entry):
        self.hass = hass
        self.entry = entry
        self.journal = AttemptJournal(hass.config.path(".storage", DOMAIN + ".attempts"))
        self._lock = asyncio.Lock()
        self._unsub = None
        self._stopping = False
        self._next_check = {}
        self._reported = set()
        self._finished = set()

    @property
    def configs(self):
        value = self.entry.options.get(CONF_AUTO_SUBMIT, {})
        return value if isinstance(value, dict) else {}

    def start(self):
        self._stopping = False
        if self._unsub is None and any(
            isinstance(c, dict) and c.get("enabled") is True
            for c in self.configs.values()
        ):
            self._unsub = async_track_time_interval(
                self.hass, self._async_tick, CHECK_INTERVAL
            )

    async def stop(self):
        self._stopping = True
        if self._unsub:
            self._unsub()
            self._unsub = None
        # Wait for an in-flight call before closing its API client.
        async with self._lock:
            pass

    def _event(self, meter, status, reason, values=None, manual=False, notify=False):
        data = {
            "entry_id": self.entry.entry_id,
            "meter_id": meter.unique_id,
            "entity_id": meter.entity_id,
            "status": status,
            "reason": reason,
            "success": status in ("accepted", "confirmed"),
            "indications": values,
            "manual": manual,
        }
        self.hass.bus.async_fire(EVENT_AUTO_SUBMIT, data)
        if notify:
            reading_text = ", ".join(f"{z.upper()}: {v}" for z, v in (values or {}).items())
            russian = getattr(self.hass.config, "language", None) == "ru"
            labels = {
                "preview": "Проверка — запрос передачи не отправлен",
                "confirmed": "Показания переданы и сверены с личным кабинетом",
                "accepted": "Сервер подтвердил приём; повторная сверка пока не получена",
                "uncertain": "Результат неизвестен. Проверьте личный кабинет. Повтор заблокирован",
                "blocked": "Передача заблокирована",
            }
            status_text = labels.get(status, status) if russian else status
            persistent_notification.async_create(
                self.hass,
                f"{meter.name}: {status_text} ({reason})" + (f"\n{reading_text}" if reading_text else ""),
                title="Интер РАО — Передача показаний" if russian else "Inter RAO — Meter submission",
                notification_id=f"{DOMAIN}_{self.entry.entry_id}_{meter.unique_id}",
            )

    async def _async_tick(self, _now):
        if self._stopping or self.hass.is_stopping or self._lock.locked():
            return
        now = dt_util.now()
        loop = asyncio.get_running_loop()
        meters = configured_meters(self.hass, self.entry)
        for key, config in self.configs.items():
            if not isinstance(config, dict) or config.get("enabled") is not True:
                continue
            if not due(now, config.get("day"), config.get("time")):
                continue
            if (key, now.year, now.month) in self._finished:
                continue
            if loop.time() < self._next_check.get(key, 0):
                continue
            self._next_check[key] = loop.time() + RECHECK_SECONDS
            meter = meters.get(key)
            if meter is None:
                marker = (key, now.date(), "meter_unavailable")
                if marker not in self._reported:
                    self._reported.add(marker)
                    self.hass.bus.async_fire(EVENT_AUTO_SUBMIT, {
                        "entry_id": self.entry.entry_id, "meter_id": key,
                        "status": "blocked", "reason": "meter_unavailable",
                        "success": False, "manual": False,
                    })
                continue
            await self.run(meter, confirm=True, manual=False)

    async def run(self, meter_entity, *, confirm, manual):
        """Preview or send once. A manual managed send uses the same safety guard."""
        async with self._lock, meter_entity._submission_lock:
            try:
                return await self._run(meter_entity, confirm=confirm, manual=manual)
            except SubmissionBlocked as exc:
                reason = str(exc)
                now = dt_util.now()
                marker = (meter_entity.unique_id, now.date(), reason)
                if not manual and reason in ("already_submitted", "period_already_attempted"):
                    self._finished.add((meter_entity.unique_id, now.year, now.month))
                    # An existing durable attempt is not a new error.
                    if reason == "period_already_attempted":
                        return
                if manual or marker not in self._reported:
                    self._reported.add(marker)
                    self._event(meter_entity, "blocked", reason, manual=manual, notify=manual)
                if manual:
                    raise HomeAssistantError(f"Managed submission blocked: {reason}") from exc
            except SubmissionUncertain:
                raise
            except Exception as exc:
                # A preflight/storage failure must never fall through into a write.
                reason = type(exc).__name__
                marker = (meter_entity.unique_id, dt_util.now().date(), reason)
                if manual or marker not in self._reported:
                    self._reported.add(marker)
                    _LOGGER.warning("Managed submission failed safely (%s)", reason)
                    self._event(meter_entity, "blocked", reason, manual=manual, notify=manual)
                if manual:
                    raise HomeAssistantError("Managed submission failed; check the journal and cabinet") from exc

    async def _run(self, entity, *, confirm, manual):
        if self._stopping or self.hass.is_stopping:
            raise SubmissionBlocked("stopping")
        config = self.configs.get(entity.unique_id)
        if not isinstance(config, dict):
            raise SubmissionBlocked("not_configured")
        if not manual and config.get("enabled") is not True:
            raise SubmissionBlocked("disabled")
        if (entity._account.service_type != ServiceType.ELECTRICITY
                or entity._account_config.get(CONF_DEV_PRESENTATION)):
            raise SubmissionBlocked("unsupported_meter")
        if not entity.enabled or not entity._coordinator_linked:
            raise SubmissionBlocked("meter_unavailable")
        # Fast local check before touching the API. Confirm with fresh data below.
        meter = entity._meter
        today = dt_util.now().date()
        start, end = meter.submission_period
        if not start <= today <= end:
            raise SubmissionBlocked("outside_period")
        key = period_key(self.entry.entry_id, entity.unique_id, start, end)
        if await self.hass.async_add_executor_job(self.journal.exists, key):
            raise SubmissionBlocked("period_already_attempted")
        source_readings(self.hass, config, meter.zones)
        # An actual refresh, not debounced. Never write using a stale server snapshot.
        await entity._coordinator.async_refresh()
        meter = (entity._coordinator.data or {}).get(meter.id)
        if not entity._coordinator.last_update_success or meter is None:
            raise SubmissionBlocked("meter_unavailable")
        if not isinstance(meter, AbstractSubmittableMeter) or not getattr(meter, "is_submission_available", True):
            raise SubmissionBlocked("provider_rejects_submission")
        today = dt_util.now().date()
        start, end = meter.submission_period
        validate_period(start, end, today, meter.last_indications_date)
        if not manual and not due(dt_util.now(), config.get("day"), config.get("time")):
            raise SubmissionBlocked("outside_schedule")
        key = period_key(self.entry.entry_id, entity.unique_id, start, end)
        # Re-read after the network round trip and enforce exact zone coverage.
        raw = source_readings(self.hass, config, meter.zones)
        references = {
            zone_id: (zone.last_indication, zone.today_indication)
            for zone_id, zone in meter.zones.items()
        }
        values = prepare_readings(raw, references)
        if not confirm:
            self._event(entity, "preview", "no_request_sent", values, manual=True, notify=True)
            return
        if self._stopping or self.hass.is_stopping:
            raise SubmissionBlocked("stopping")
        record = {
            "status": "attempted", "time": dt_util.utcnow().isoformat(),
            "period_start": start.isoformat(), "period_end": end.isoformat(),
            "indications": values,
        }
        # The marker is persisted before any write, even if HA crashes afterwards.
        if not await self.hass.async_add_executor_job(self.journal.claim, key, record):
            raise SubmissionBlocked("period_already_attempted")
        # From now on no scheduled repeat, regardless of network outcome.
        self._finished.add((entity.unique_id, today.year, today.month))
        if self._stopping or self.hass.is_stopping:
            raise SubmissionBlocked("stopping_after_claim")
        try:
            async with asyncio.timeout(120):
                # No auth retry or network replay of the actual write.
                await meter.async_submit_indications(
                    **values, ignore_periods=False, ignore_values=False
                )
        except (Exception, asyncio.CancelledError) as exc:
            record["status"] = "uncertain"
            record["reason"] = type(exc).__name__
            try:
                await self.hass.async_add_executor_job(self.journal.update, key, record)
            except Exception:
                _LOGGER.warning("Attempt marker retained; could not update outcome")
            self._event(entity, "uncertain", "check_cabinet_before_manual_retry",
                        values, manual=manual, notify=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if manual:
                raise SubmissionUncertain("Submission result uncertain; check the cabinet before retry") from exc
            return
        # The API explicitly reported success. Do not retry if readback lags.
        record["status"] = "accepted"
        try:
            await self.hass.async_add_executor_job(self.journal.update, key, record)
        except Exception:
            _LOGGER.warning("Attempt marker retained; could not record acceptance")
        confirmed = False
        try:
            await entity._coordinator.async_refresh()
            latest = (entity._coordinator.data or {}).get(meter.id)
            if entity._coordinator.last_update_success and latest is not None:
                last_date = latest.last_indications_date
                confirmed = (
                    last_date is not None and start <= last_date <= end
                    and all(
                        parse_reading(latest.zones[z].last_indication) >= value
                        for z, value in values.items()
                    )
                )
        except Exception:
            # Successful API response remains accepted, not failed.
            pass
        status = "confirmed" if confirmed else "accepted"
        if confirmed:
            record["status"] = "confirmed"
            try:
                await self.hass.async_add_executor_job(self.journal.update, key, record)
            except Exception:
                _LOGGER.warning("Attempt marker retained; could not record readback")
        self._event(entity, status, "readback_verified" if confirmed else "readback_pending",
                    values, manual=manual, notify=True)
