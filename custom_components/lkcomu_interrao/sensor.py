"""
Sensor for Inter RAO cabinet.
Retrieves indications regarding current state of accounts.
"""

import asyncio
import logging
import re
from datetime import date, datetime
from enum import IntEnum
from typing import (
    Any,
    ClassVar,
    Dict,
    Final,
    Hashable,
    Mapping,
    Optional,
    TypeVar,
    Union,
)

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorStateClass
from homeassistant.const import CONF_SCAN_INTERVAL, UnitOfEnergy
from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from inter_rao_energosbyt.enums import ServiceType
from ._meter_values import monotonic_reading, valid_reading
from ._meter_display import build_display_entities
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SERVICE,
    CONF_DESCRIPTION,
    # STATE_LOCKED,
    STATE_OK,
    STATE_PROBLEM,
    STATE_UNKNOWN,
)

STATE_LOCKED = "locked"

from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import slugify

from custom_components.lkcomu_interrao._base import (
    LkcomuInterRAOEntity,
    SupportedServicesType,
    make_common_async_setup_entry,
)
from custom_components.lkcomu_interrao._encoders import (
    invoice_to_attrs,
    payment_to_attrs,
)
from custom_components.lkcomu_interrao._util import mask_username, with_auto_auth
from custom_components.lkcomu_interrao.const import (
    ATTR_ACCOUNT_CODE,
    ATTR_ACCOUNT_ID,
    ATTR_ADDRESS,
    ATTR_BENEFITS,
    ATTR_CALL_PARAMS,
    ATTR_CHARGED,
    ATTR_COMMENT,
    ATTR_DESCRIPTION,
    ATTR_END,
    ATTR_FULL_NAME,
    ATTR_IGNORE_INDICATIONS,
    ATTR_IGNORE_PERIOD,
    ATTR_INCREMENTAL,
    ATTR_INDICATIONS,
    ATTR_INITIAL,
    ATTR_INSTALL_DATE,
    ATTR_INSURANCE,
    ATTR_INVOICE_ID,
    ATTR_LAST_INDICATIONS_DATE,
    ATTR_LIVING_AREA,
    ATTR_METER_CATEGORY,
    ATTR_METER_CODE,
    ATTR_METER_MODEL,
    ATTR_MODEL,
    ATTR_PAID,
    ATTR_PENALTY,
    ATTR_PERIOD,
    ATTR_PREVIOUS,
    ATTR_PROVIDER_NAME,
    ATTR_PROVIDER_TYPE,
    ATTR_REASON,
    ATTR_REMAINING_DAYS,
    ATTR_RESULT,
    ATTR_SERVICE_NAME,
    ATTR_SERVICE_TYPE,
    ATTR_START,
    ATTR_STATUS,
    ATTR_SUBMIT_PERIOD_ACTIVE,
    ATTR_SUBMIT_PERIOD_END,
    ATTR_SUBMIT_PERIOD_START,
    ATTR_SUCCESS,
    ATTR_SUM,
    ATTR_TOTAL,
    ATTR_TOTAL_AREA,
    CONF_ACCOUNTS,
    CONF_DEV_PRESENTATION,
    CONF_LAST_INVOICE,
    CONF_LOGOS,
    CONF_METERS,
    DATA_PROVIDER_LOGOS,
    DATA_AUTO_SUBMIT,
    DOMAIN,
    FORMAT_VAR_ID,
    FORMAT_VAR_TYPE_EN,
    FORMAT_VAR_TYPE_RU,
)
from inter_rao_energosbyt.exceptions import EnergosbytException
from inter_rao_energosbyt.interfaces import (
    AbstractAccountWithBalance,
    AbstractAccountWithInvoices,
    AbstractAccountWithMeters,
    AbstractAccountWithPayments,
    AbstractBalance,
    AbstractCalculatableMeter,
    AbstractInvoice,
    AbstractMeter,
    AbstractSubmittableMeter,
    Account,
)
from inter_rao_energosbyt.presets.byt import AccountWithBytInfo, BytInfoSingle
from inter_rao_energosbyt.util import process_start_end_arguments

_LOGGER = logging.getLogger(__name__)

RE_HTML_TAGS = re.compile(r"<[^<]+?>")
RE_MULTI_SPACES = re.compile(r"\s{2,}")

INDICATIONS_MAPPING_SCHEMA = vol.Schema(
    {
        vol.Required(vol.Match(r"t\d+")): cv.positive_float,
    }
)

INDICATIONS_SEQUENCE_SCHEMA = vol.All(
    vol.Any(vol.All(cv.positive_float, cv.ensure_list), [cv.positive_float]),
    lambda x: dict(map(lambda y: ("t" + str(y[0]), y[1]), enumerate(x, start=1))),
)

CALCULATE_PUSH_INDICATIONS_SCHEMA = vol.All(
    cv.deprecated("notification"),
    cv.make_entity_service_schema(
        {
            vol.Required(ATTR_INDICATIONS): vol.Any(
                vol.All(
                    cv.string,
                    lambda x: list(map(str.strip, x.split(","))),
                    INDICATIONS_SEQUENCE_SCHEMA,
                ),
                INDICATIONS_MAPPING_SCHEMA,
                INDICATIONS_SEQUENCE_SCHEMA,
            ),
            vol.Optional(ATTR_IGNORE_PERIOD, default=False): cv.boolean,
            vol.Optional(ATTR_IGNORE_INDICATIONS, default=False): cv.boolean,
            vol.Optional(ATTR_INCREMENTAL, default=False): cv.boolean,
            vol.Optional("notification", default=None): lambda x: x,
        }
    ),
)

SERVICE_PUSH_INDICATIONS: Final = "push_indications"
SERVICE_PUSH_INDICATIONS_SCHEMA: Final = CALCULATE_PUSH_INDICATIONS_SCHEMA

SERVICE_CALCULATE_INDICATIONS: Final = "calculate_indications"
SERVICE_CALCULATE_INDICATIONS_SCHEMA: Final = CALCULATE_PUSH_INDICATIONS_SCHEMA

_SERVICE_SCHEMA_BASE_DATED: Final = {
    vol.Optional(ATTR_START, default=None): vol.Any(vol.Equal(None), cv.datetime),
    vol.Optional(ATTR_END, default=None): vol.Any(vol.Equal(None), cv.datetime),
}

FEATURE_PUSH_INDICATIONS: Final = 1
FEATURE_CALCULATE_INDICATIONS: Final = FEATURE_PUSH_INDICATIONS * 2
FEATURE_GET_PAYMENTS: Final = FEATURE_CALCULATE_INDICATIONS * 2
FEATURE_GET_INVOICES: Final = FEATURE_GET_PAYMENTS * 2

SERVICE_SET_DESCRIPTION: Final = "set_description"
SERVICE_GET_PAYMENTS: Final = "get_payments"
SERVICE_GET_INVOICES: Final = "get_invoices"

_TLkcomuInterRAOEntity = TypeVar("_TLkcomuInterRAOEntity", bound=LkcomuInterRAOEntity)


def get_supported_features(
    from_services: SupportedServicesType, for_object: Any
) -> int:
    features = 0
    for type_feature, services in from_services.items():
        if type_feature is None:
            continue
        check_cls, feature = type_feature
        if isinstance(for_object, check_cls):
            features |= feature

    return features


class LkcomuAccount(LkcomuInterRAOEntity[Account]):
    """The class for this sensor"""

    config_key: ClassVar[str] = CONF_ACCOUNTS

    _supported_services: ClassVar[SupportedServicesType] = {
        None: {
            "set_description": {
                vol.Optional(CONF_DESCRIPTION): vol.Any(vol.Equal(None), cv.string),
            },
        },
        (AbstractAccountWithInvoices, FEATURE_GET_INVOICES): {
            "get_invoices": _SERVICE_SCHEMA_BASE_DATED,
        },
        (AbstractAccountWithPayments, FEATURE_GET_PAYMENTS): {
            "get_payments": _SERVICE_SCHEMA_BASE_DATED,
        },
    }

    def __init__(
        self, *args, balance: Optional[AbstractBalance] = None, **kwargs
    ) -> None:
        super().__init__(*args, *kwargs)
        self._balance = balance

        self.entity_id: Optional[str] = f"sensor." + slugify(
            f"{self.account_provider_code or 'unknown'}_{self._account.code}_account"
        )

    @property
    def entity_picture(self) -> Optional[str]:
        if not self._account_config[CONF_LOGOS]:
            return None

        logos = self.hass.data.get(DATA_PROVIDER_LOGOS)
        if not logos:
            return None

        account_provider_code = self.account_provider_code
        if account_provider_code is None:
            return None

        provider_logo = logos.get(account_provider_code)
        if isinstance(provider_logo, str):
            return provider_logo

        return None

    @property
    def code(self) -> str:
        return self._account.code

    @property
    def device_class(self) -> Optional[str]:
        return DOMAIN + "_account"

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the sensor"""
        acc = self._account
        return f"{acc.api.__class__.__name__}_account_{acc.id}"

    @property
    def state(self) -> Union[str, float]:
        if self._account.is_locked:
            return STATE_PROBLEM
        balance = self._balance
        if balance is not None:
            if self._account_config[CONF_DEV_PRESENTATION]:
                return ("-" if (balance.balance or 0.0) < 0.0 else "") + "#####.###"
            return round(balance.balance or 0.0, 2)  # fixes -0.0 issues
        return STATE_UNKNOWN

    @property
    def icon(self) -> str:
        return "mdi:lightning-bolt-circle"

    @property
    def unit_of_measurement(self) -> Optional[str]:
        return "руб."

    @property
    def sensor_related_attributes(self) -> Optional[Mapping[str, Any]]:
        account = self._account
        service_type_value = account.service_type
        service_type = (
            service_type_value.name.lower()
            if isinstance(service_type_value, IntEnum)
            else str(service_type_value)
        )

        provider_type_value = account.provider_type
        provider_type = (
            provider_type_value.name.lower()
            if isinstance(provider_type_value, IntEnum)
            else str(provider_type_value)
        )

        attributes = {
            ATTR_ADDRESS: account.address,
            ATTR_DESCRIPTION: account.description,
            ATTR_PROVIDER_TYPE: provider_type,
            ATTR_PROVIDER_NAME: account.provider_name,
            ATTR_SERVICE_TYPE: service_type,
            ATTR_SERVICE_NAME: account.service_name,
        }

        if account.is_locked:
            attributes[ATTR_STATUS] = STATE_LOCKED
            attributes[ATTR_REASON] = account.lock_reason

        else:
            attributes[ATTR_STATUS] = STATE_OK

        if isinstance(account, AccountWithBytInfo):
            info = account.info
            if info:
                attributes.update(
                    {
                        ATTR_FULL_NAME: info.full_name,
                        ATTR_LIVING_AREA: info.living_area,
                        ATTR_TOTAL_AREA: info.total_area,
                        ATTR_METER_CATEGORY: info.meter_category,
                        ATTR_METER_CODE: info.meter_code,
                    }
                )

                zones = account.info.zones
                if zones is not None:
                    for zone_id, zone_def in zones.items():
                        attrs = ("name", "description", "tariff")
                        for prefix in ("", "within_"):
                            values = tuple(
                                getattr(zone_def, prefix + attr) for attr in attrs
                            )
                            if any(values):
                                attributes.update(
                                    zip(
                                        map(
                                            lambda x: f"zone_{zone_id}_{prefix}{x}",
                                            attrs,
                                        ),
                                        values,
                                    )
                                )

                if isinstance(info, BytInfoSingle):
                    attributes[ATTR_METER_MODEL] = info.meter_model

        self._handle_dev_presentation(
            attributes,
            (),
            (
                ATTR_DESCRIPTION,
                ATTR_FULL_NAME,
                ATTR_ADDRESS,
                ATTR_LIVING_AREA,
                ATTR_TOTAL_AREA,
                ATTR_METER_MODEL,
                ATTR_METER_CODE,
            ),
        )

        return attributes

    @property
    def name_format_values(self) -> Mapping[str, Any]:
        """Return the name of the sensor"""
        account = self._account
        return {
            FORMAT_VAR_ID: str(account.id),
            FORMAT_VAR_TYPE_EN: "account",
            FORMAT_VAR_TYPE_RU: "лицевой счёт",
        }

    #################################################################################
    # Functional implementation of inherent class
    #################################################################################

    @classmethod
    async def async_refresh_accounts(
        cls,
        entities: Dict[Hashable, _TLkcomuInterRAOEntity],
        account: "Account",
        config_entry: ConfigEntry,
        account_config: ConfigType,
        *, hass=None,
    ):
        entity_key = account.id
        try:
            entity = entities[entity_key]
        except KeyError:
            entity = cls(account, account_config)
            entities[entity_key] = entity

            return [entity]
        else:
            if entity.enabled:
                entity.async_schedule_update_ha_state(force_refresh=True)

    async def async_update_internal(self) -> None:
        await self._account.async_update_related()
        account = self._account

        if isinstance(account, AbstractAccountWithBalance):
            self._balance = await account.async_get_balance()

        if isinstance(account, AccountWithBytInfo):
            await account.async_update_info()

        self.register_supported_services(account)

    #################################################################################
    # Services callbacks
    #################################################################################

    @property
    def supported_features(self) -> int:
        return get_supported_features(
            self._supported_services,
            self._account,
        )

    async def async_service_get_payments(self, **call_data):
        account = self._account

        _LOGGER.info(self.log_prefix + "Begin handling payments retrieval")

        if not isinstance(account, AbstractAccountWithPayments):
            raise ValueError("account does not support payments retrieval")

        dt_start: Optional["datetime"] = call_data[ATTR_START]
        dt_end: Optional["datetime"] = call_data[ATTR_END]

        dt_start, dt_end = process_start_end_arguments(dt_start, dt_end)
        results = []

        event_data = {
            ATTR_ACCOUNT_CODE: account.code,
            ATTR_ACCOUNT_ID: account.id,
            ATTR_SUCCESS: False,
            ATTR_START: dt_start.isoformat(),
            ATTR_END: dt_end.isoformat(),
            ATTR_RESULT: results,
            ATTR_COMMENT: None,
            ATTR_SUM: 0.0,
        }

        try:
            payments = await with_auto_auth(
                account.api,
                account.async_get_payments,
                dt_start,
                dt_end,
            )

            for payment in payments:
                event_data[ATTR_SUM] += payment.amount
                results.append(payment_to_attrs(payment))

        except Exception as e:
            event_data[ATTR_COMMENT] = "Unknown error: %r" % e
            _LOGGER.exception(event_data[ATTR_COMMENT])
            raise
        else:
            event_data[ATTR_SUCCESS] = True

        finally:
            self.hass.bus.async_fire(
                event_type=DOMAIN + "_" + SERVICE_GET_PAYMENTS,
                event_data=event_data,
            )

            _LOGGER.info(self.log_prefix + "Finish handling payments retrieval")

    async def async_service_get_invoices(self, **call_data):
        account = self._account

        _LOGGER.info(self.log_prefix + "Begin handling invoices retrieval")

        if not isinstance(account, AbstractAccountWithInvoices):
            raise ValueError("account does not support invoices retrieval")

        dt_start: Optional["datetime"] = call_data[ATTR_START]
        dt_end: Optional["datetime"] = call_data[ATTR_END]

        dt_start, dt_end = process_start_end_arguments(dt_start, dt_end)
        results = []

        event_data = {
            ATTR_ACCOUNT_CODE: account.code,
            ATTR_ACCOUNT_ID: account.id,
            ATTR_SUCCESS: False,
            ATTR_START: dt_start.isoformat(),
            ATTR_END: dt_end.isoformat(),
            ATTR_RESULT: results,
            ATTR_COMMENT: None,
            ATTR_SUM: 0.0,
        }

        try:
            invoices = await with_auto_auth(
                account.api,
                account.async_get_invoices,
                dt_start,
                dt_end,
            )

            for invoice in invoices:
                event_data[ATTR_SUM] += invoice.total
                results.append(invoice_to_attrs(invoice))

        except Exception as e:
            event_data[ATTR_COMMENT] = "Unknown error: %r" % e
            _LOGGER.exception(event_data[ATTR_COMMENT])
            raise
        else:
            event_data[ATTR_SUCCESS] = True

        finally:
            self.hass.bus.async_fire(
                event_type=DOMAIN + "_" + SERVICE_GET_INVOICES,
                event_data=event_data,
            )

            _LOGGER.info(self.log_prefix + "Finish handling invoices retrieval")

    async def async_service_set_description(self, **call_data):
        account = self._account

        _LOGGER.info(self.log_prefix + "Begin handling description setting")

        event_data = {
            ATTR_ACCOUNT_CODE: account.code,
            ATTR_ACCOUNT_ID: account.id,
            ATTR_SUCCESS: False,
            ATTR_DESCRIPTION: call_data.get(CONF_DESCRIPTION),
            ATTR_PREVIOUS: account.description,
        }

        try:
            await with_auto_auth(
                account.api,
                account.async_set_description,
                description=event_data[ATTR_DESCRIPTION],
                update=False,
            )

        except EnergosbytException as e:
            event_data[ATTR_COMMENT] = "Error: %s" % e
            raise

        except Exception as e:
            event_data[ATTR_COMMENT] = "Unknown error: %s" % e
            _LOGGER.exception("Unknown error: %s", e)
            raise

        else:
            event_data[ATTR_COMMENT] = "Successful calculation"
            event_data[ATTR_SUCCESS] = True
            self.async_schedule_update_ha_state(force_refresh=True)

        finally:
            self.hass.bus.async_fire(
                event_type=DOMAIN + "_" + SERVICE_SET_DESCRIPTION,
                event_data=event_data,
            )

            _LOGGER.info(self.log_prefix + "End handling indications calculation")


class MeterCoordinator(DataUpdateCoordinator):
    """One meter snapshot per account, shared by status and tariff entities."""

    def __init__(self, hass, config_entry, account, interval):
        super().__init__(
            hass, _LOGGER, config_entry=config_entry, name="Inter RAO meters",
            update_interval=interval,
        )
        self.account = account

    async def _async_update_data(self):
        try:
            return await with_auto_auth(self.account.api, self.account.async_get_meters)
        except ConfigEntryAuthFailed:
            raise
        except (EnergosbytException, TimeoutError, OSError, ValueError, TypeError) as exc:
            raise UpdateFailed("Could not retrieve meters: " + type(exc).__name__) from exc


class LkcomuMeterIndication(RestoreSensor):
    """Cumulative electricity reading for one real tariff zone."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_should_poll = False

    def __init__(self, parent, zone_id):
        self._parent = parent
        self._zone_id = zone_id
        self._coordinator = parent._coordinator
        self._attr_unique_id = f"{parent.unique_id}_zone_{zone_id}"
        self.entity_id = f"{parent.entity_id}_{slugify(str(zone_id))}"
        if zone_id in ("t1", "t2", "t3"):
            self._attr_translation_key = f"meter_lk_{zone_id}"
        else:
            self._attr_name = str(zone_id).upper()
        self._attr_device_info = parent.device_info
        self._attr_native_value = None
        self._attr_available = False
        self._linked = False

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_unit_of_measurement == self.native_unit_of_measurement:
            self._attr_native_value = valid_reading(last.native_value)
        self._linked = True
        self.async_on_remove(self._coordinator.async_add_listener(self._handle_update))
        self._handle_update()

    async def async_will_remove_from_hass(self):
        self._linked = False
        await super().async_will_remove_from_hass()

    @callback
    def _handle_update(self):
        meter = (self._coordinator.data or {}).get(self._parent._meter.id)
        zone = None if meter is None else meter.zones.get(self._zone_id)
        reading = None if zone is None else monotonic_reading(
            zone.today_indication, zone.last_indication, self._attr_native_value
        )
        self._attr_available = self._coordinator.last_update_success and reading is not None
        if self._attr_available:
            self._attr_native_value = reading
        # On unavailability retain last genuine value internally for restore/guard,
        # while HA exposes unavailable, not a fabricated zero.
        self.async_write_ha_state()

    async def async_update(self):
        if self._linked:
            await self._coordinator.async_request_refresh()

    @property
    def extra_state_attributes(self):
        meter = (self._coordinator.data or {}).get(self._parent._meter.id)
        zone = None if meter is None else meter.zones.get(self._zone_id)
        return {
            "zone_id": self._zone_id,
            "zone_name": None if zone is None else zone.name,
            "last_indication": None if zone is None else zone.last_indication,
            "today_indication": None if zone is None else zone.today_indication,
        }


class LkcomuMeter(LkcomuInterRAOEntity[AbstractAccountWithMeters]):
    """The class for this sensor"""

    config_key: ClassVar[str] = CONF_METERS

    _supported_services: ClassVar[SupportedServicesType] = {
        (AbstractSubmittableMeter, FEATURE_PUSH_INDICATIONS): {
            "push_indications": SERVICE_PUSH_INDICATIONS_SCHEMA,
            "push_configured_indications": cv.make_entity_service_schema({
                vol.Optional("confirm", default=False): cv.boolean,
            }),
        },
        (AbstractCalculatableMeter, FEATURE_CALCULATE_INDICATIONS): {
            "calculate_indications": SERVICE_CALCULATE_INDICATIONS_SCHEMA,
        },
    }

    def __init__(self, *args, meter: AbstractMeter, coordinator, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._meter = meter
        self._coordinator = coordinator
        self._coordinator_linked = False
        self._submission_lock = asyncio.Lock()

        self.entity_id: Optional[str] = f"sensor." + slugify(
            f"{self.account_provider_code or 'unknown'}_{self._account.code}_meter_{self.code}"
        )

    #################################################################################
    # Implementation base of inherent class
    #################################################################################

    @classmethod
    async def async_refresh_accounts(
        cls,
        entities: Dict[Hashable, Optional[_TLkcomuInterRAOEntity]],
        account: "Account",
        config_entry: ConfigEntry,
        account_config: ConfigType,
        *, hass=None,
    ):
        new_meter_entities = []
        if not isinstance(account, AbstractAccountWithMeters):
            return None
        coordinator = next((
            entity._coordinator for key, entity in entities.items()
            if isinstance(entity, cls) and key[0] == account.id
        ), None)
        if coordinator is None:
            coordinator = MeterCoordinator(
                hass, config_entry, account, account_config[CONF_SCAN_INTERVAL][CONF_METERS],
            )
        else:
            coordinator.account = account
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            _LOGGER.warning("Meter discovery temporarily unavailable")
            return None
        for meter_id, meter in (coordinator.data or {}).items():
            key = (account.id, meter_id)
            entity = entities.get(key)
            if entity is None:
                entity = cls(account, account_config, meter=meter, coordinator=coordinator)
                entities[key] = entity
                new_meter_entities.append(entity)
            # Units must come from an explicit service type, never guess from provider.
            if (account.service_type == ServiceType.ELECTRICITY
                    and not account_config[CONF_DEV_PRESENTATION]):
                for zone_id in meter.zones:
                    zone_key = (account.id, meter_id, zone_id)
                    if zone_key not in entities:
                        child = LkcomuMeterIndication(entity, zone_id)
                        entities[zone_key] = child
                        new_meter_entities.append(child)
                if (isinstance(meter, AbstractSubmittableMeter)
                        and meter.zones and set(meter.zones).issubset({"t1", "t2", "t3"})
                        and (account.id, meter_id, "info", "auto_status") not in entities):
                    for kind, child in build_display_entities(entity, config_entry, hass).items():
                        entities[(account.id, meter_id, "info", kind)] = child
                        new_meter_entities.append(child)
        return new_meter_entities or None

    @property
    def available(self):
        return (
            self._coordinator.last_update_success
            and self._meter.id in (self._coordinator.data or {})
        )

    async def async_added_to_hass(self):
        self._coordinator_linked = True
        self.async_on_remove(self._coordinator.async_add_listener(self._handle_meter_update))
        self._handle_meter_update()

    def updater_restart(self):
        # Coordinator owns the polling schedule.
        self.updater_stop()

    async def async_will_remove_from_hass(self):
        self._coordinator_linked = False
        await super().async_will_remove_from_hass()

    @callback
    def _handle_meter_update(self):
        meter = (self._coordinator.data or {}).get(self._meter.id)
        if meter is not None:
            self._meter = meter
        self.async_write_ha_state()

    async def async_update(self):
        if self._coordinator_linked:
            await self._coordinator.async_request_refresh()
        await self.async_update_internal()

    async def async_update_internal(self):
        meter = (self._coordinator.data or {}).get(self._meter.id)
        if meter is not None:
            self._meter = meter
            self.register_supported_services(meter)

    #################################################################################
    # Data-oriented implementation of inherent class
    #################################################################################

    @property
    def code(self) -> str:
        return self._meter.code

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the sensor"""
        met = self._meter
        acc = met.account
        return f"{acc.api.__class__.__name__}_meter_{acc.id}_{met.id}"

    @property
    def state(self) -> str:
        return self._meter.status or STATE_OK

    @property
    def icon(self):
        return "mdi:counter"

    @property
    def device_class(self) -> Optional[str]:
        return DOMAIN + "_meter"

    @property
    def supported_features(self) -> int:
        meter = self._meter
        return (
            isinstance(meter, AbstractSubmittableMeter) * FEATURE_PUSH_INDICATIONS
            | isinstance(meter, AbstractCalculatableMeter)
            * FEATURE_CALCULATE_INDICATIONS
        )

    @property
    def sensor_related_attributes(self) -> Optional[Mapping[str, Any]]:
        met = self._meter
        attributes = {
            ATTR_METER_CODE: met.code,
            ATTR_ACCOUNT_CODE: met.account.code,
        }

        # Meter model attribute
        model = met.model
        if model:
            attributes[ATTR_MODEL] = model

        # Installation date attribute
        install_date = met.installation_date
        if install_date:
            attributes[ATTR_INSTALL_DATE] = install_date.isoformat()

        # Submission periods attributes
        is_submittable = False
        if isinstance(met, AbstractSubmittableMeter):
            is_submittable = True  # this weird hack calms my IDE

            # noinspection PyUnresolvedReferences
            today = date.today()
            try:
                start_date, end_date = met.submission_period
            except (ValueError, TypeError, AttributeError):
                start_date = end_date = None
            if start_date is not None and end_date is not None:
                attributes[ATTR_SUBMIT_PERIOD_START] = start_date.isoformat()
                attributes[ATTR_SUBMIT_PERIOD_END] = end_date.isoformat()
                attributes[ATTR_SUBMIT_PERIOD_ACTIVE] = start_date <= today <= end_date
                remaining_days = (
                    max(0, (end_date - today).days)
                    if today >= start_date else (start_date - today).days
                )
                attributes[ATTR_REMAINING_DAYS] = remaining_days
            else:
                attributes[ATTR_SUBMIT_PERIOD_START] = None
                attributes[ATTR_SUBMIT_PERIOD_END] = None
                attributes[ATTR_SUBMIT_PERIOD_ACTIVE] = False
                attributes[ATTR_REMAINING_DAYS] = None

        last_indications_date = met.last_indications_date
        attributes[ATTR_LAST_INDICATIONS_DATE] = (
            None if last_indications_date is None else last_indications_date.isoformat()
        )

        # Add zone information
        for zone_id, zone_def in met.zones.items():
            iterator = [
                ("name", zone_def.name),
                ("last_indication", zone_def.last_indication),
                ("today_indication", zone_def.today_indication),
            ]

            if is_submittable:
                submitted_indication = zone_def.today_indication
                if submitted_indication is None and last_indications_date is not None:
                    # noinspection PyUnboundLocalVariable
                    if start_date is not None and end_date is not None and start_date <= last_indications_date <= end_date:
                        submitted_indication = zone_def.last_indication
                iterator.append(("period_indication", submitted_indication))

            for attribute, value in iterator:
                attributes[f"zone_{zone_id}_{attribute}"] = value

        self._handle_dev_presentation(
            attributes,
            (),
            (
                ATTR_METER_CODE,
                ATTR_INSTALL_DATE,
                ATTR_LAST_INDICATIONS_DATE,
                *filter(lambda x: x.endswith("_indication"), attributes.keys()),
            ),
        )

        return attributes

    @property
    def name_format_values(self) -> Mapping[str, Any]:
        meter = self._meter
        return {
            FORMAT_VAR_ID: meter.id or "<unknown>",
            FORMAT_VAR_TYPE_EN: "meter",
            FORMAT_VAR_TYPE_RU: "счётчик",
        }

    #################################################################################
    # Additional functionality
    #################################################################################

    def _fire_callback_event(
        self,
        call_data: Mapping[str, Any],
        event_data: Mapping[str, Any],
        event_id: str,
        title: str,
    ):
        meter = self._meter
        hass = self.hass
        comment = event_data.get(ATTR_COMMENT)

        if comment is not None:
            message = str(comment)
            comment = "Response comment: " + str(comment)
        else:
            comment = "Response comment not provided"
            message = comment

        _LOGGER.log(
            logging.INFO if event_data.get(ATTR_SUCCESS) else logging.ERROR,
            RE_MULTI_SPACES.sub(" ", RE_HTML_TAGS.sub("", comment)),
        )

        meter_code = meter.code

        event_data = {
            ATTR_ENTITY_ID: self.entity_id,
            ATTR_METER_CODE: meter_code,
            ATTR_CALL_PARAMS: dict(call_data),
            ATTR_SUCCESS: False,
            ATTR_INDICATIONS: None,
            ATTR_COMMENT: None,
            **event_data,
        }

        _LOGGER.debug("Firing event '%s' with post_fields: %s" % (event_id, event_data))

        hass.bus.async_fire(event_type=event_id, event_data=event_data)

    def _get_real_indications(
        self, call_data: Mapping
    ) -> Mapping[str, Union[int, float]]:
        indications: Mapping[str, Union[int, float]] = call_data[ATTR_INDICATIONS]
        meter_zones = self._meter.zones

        for zone_id, new_value in indications.items():
            if zone_id not in meter_zones:
                raise ValueError(f"meter zone {zone_id} does not exist")

        if call_data[ATTR_INCREMENTAL]:
            result = {}
            for zone_id, new_value in indications.items():
                zone = meter_zones[zone_id]
                base = monotonic_reading(zone.today_indication, zone.last_indication, None)
                if base is None:
                    raise ValueError(f"No reliable current reading for {zone_id}")
                result[zone_id] = base + new_value
            return result

        return indications

    async def async_service_push_configured_indications(self, confirm=False):
        """Preview configured readings, or explicitly submit with the period guard."""
        manager = self.hass.data.get(DATA_AUTO_SUBMIT, {}).get(
            self._coordinator.config_entry.entry_id
        )
        if manager is None or self._account.service_type != ServiceType.ELECTRICITY:
            raise HomeAssistantError("Managed electricity submission is unavailable")
        await manager.run(self, confirm=confirm, manual=True)

    async def async_service_push_indications(self, **call_data):
        """
        Push indications entity service.
        :param call_data: Parameters for service call
        :return:
        """
        _LOGGER.info(self.log_prefix + "Begin handling indications submission")

        meter = self._meter

        if meter is None:
            raise Exception("Meter is unavailable")

        meter_code = meter.code

        if not isinstance(meter, AbstractSubmittableMeter):
            raise Exception(
                "Meter '%s' does not support indications submission" % (meter_code,)
            )

        else:
            event_data = {}

            try:
                indications = self._get_real_indications(call_data)

                event_data[ATTR_INDICATIONS] = dict(indications)

                async with self._submission_lock:
                    if not self.available:
                        raise ValueError("Meter data temporarily unavailable; refresh before submitting")
                    await meter.async_submit_indications(
                        **indications,
                        ignore_periods=call_data[ATTR_IGNORE_PERIOD],
                        ignore_values=call_data[ATTR_IGNORE_INDICATIONS],
                    )

            except EnergosbytException as e:
                event_data[ATTR_COMMENT] = "API error: %s" % e
                raise

            except Exception as e:
                event_data[ATTR_COMMENT] = "Unknown error: %r" % e
                _LOGGER.error(event_data[ATTR_COMMENT])
                raise

            else:
                event_data[ATTR_COMMENT] = "Indications submitted successfully"
                event_data[ATTR_SUCCESS] = True
                self.async_schedule_update_ha_state(force_refresh=True)

            finally:
                self._fire_callback_event(
                    call_data,
                    event_data,
                    DOMAIN + "_" + SERVICE_PUSH_INDICATIONS,
                    "Передача показаний",
                )

                _LOGGER.info(self.log_prefix + "End handling indications submission")

    async def async_service_calculate_indications(self, **call_data):
        meter = self._meter

        if meter is None:
            raise Exception("Meter is unavailable")

        meter_code = meter.code

        _LOGGER.info(self.log_prefix + "Begin handling indications calculation")

        if not isinstance(meter, AbstractCalculatableMeter):
            raise Exception(
                "Meter '%s' does not support indications calculation" % (meter_code,)
            )

        event_data = {ATTR_CHARGED: None, ATTR_SUCCESS: False}

        try:
            indications = self._get_real_indications(call_data)

            event_data[ATTR_INDICATIONS] = dict(indications)

            calculation = await with_auto_auth(
                meter.account.api,
                meter.async_calculate_indications,
                **indications,
                ignore_periods=call_data[ATTR_IGNORE_PERIOD],
                ignore_values=call_data[ATTR_IGNORE_INDICATIONS],
            )

        except EnergosbytException as e:
            event_data[ATTR_COMMENT] = "Error: %s" % e
            raise

        except Exception as e:
            event_data[ATTR_COMMENT] = "Unknown error: %r" % e
            _LOGGER.exception(event_data[ATTR_COMMENT])
            raise

        else:
            event_data[ATTR_CHARGED] = float(calculation)
            event_data[ATTR_COMMENT] = "Successful calculation"
            event_data[ATTR_SUCCESS] = True

            self.async_schedule_update_ha_state(force_refresh=True)

        finally:
            self._fire_callback_event(
                call_data,
                event_data,
                DOMAIN + "_" + SERVICE_CALCULATE_INDICATIONS,
                "Подсчёт показаний",
            )

            _LOGGER.info(self.log_prefix + "End handling indications calculation")


class LkcomuLastInvoice(LkcomuInterRAOEntity[AbstractAccountWithInvoices]):
    config_key = CONF_LAST_INVOICE

    def __init__(
        self, *args, last_invoice: Optional["AbstractInvoice"] = None, **kwargs
    ) -> None:
        super().__init__(*args, **kwargs)
        self._last_invoice = last_invoice

        self.entity_id: Optional[str] = "sensor." + slugify(
            f"{self.account_provider_code or 'unknown'}_{self._account.code}_last_invoice"
        )

    @property
    def code(self) -> str:
        return self._account.code

    @property
    def device_class(self) -> Optional[str]:
        return DOMAIN + "_invoice"

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the sensor"""
        acc = self._account
        return f"{acc.api.__class__.__name__}_lastinvoice_{acc.id}"

    @property
    def state(self) -> Union[float, str]:
        invoice = self._last_invoice
        if invoice:
            if self._account_config[CONF_DEV_PRESENTATION]:
                return ("-" if (invoice.total or 0.0) < 0.0 else "") + "#####.###"
            return round(invoice.total or 0.0, 2)
        return STATE_UNKNOWN

    @property
    def icon(self) -> str:
        return "mdi:receipt"

    @property
    def unit_of_measurement(self) -> str:
        return "руб." if self._last_invoice else None

    @property
    def sensor_related_attributes(self):
        invoice = self._last_invoice

        if invoice:
            attributes = invoice_to_attrs(invoice)

            self._handle_dev_presentation(
                attributes,
                (ATTR_PERIOD, ATTR_INVOICE_ID),
                (
                    ATTR_TOTAL,
                    ATTR_PAID,
                    ATTR_INITIAL,
                    ATTR_CHARGED,
                    ATTR_INSURANCE,
                    ATTR_BENEFITS,
                    ATTR_PENALTY,
                    ATTR_SERVICE,
                ),
            )

            return attributes

        return {}

    @property
    def name_format_values(self) -> Mapping[str, Any]:
        invoice = self._last_invoice
        return {
            FORMAT_VAR_ID: invoice.id if invoice else "<?>",
            FORMAT_VAR_TYPE_EN: "last invoice",
            FORMAT_VAR_TYPE_RU: "последняя квитанция",
        }

    @classmethod
    async def async_refresh_accounts(
        cls,
        entities: Dict[Hashable, _TLkcomuInterRAOEntity],
        account: "Account",
        config_entry: ConfigEntry,
        account_config: ConfigType,
        *, hass=None,
    ):
        entity_key = account.id
        if isinstance(account, AbstractAccountWithInvoices):
            try:
                entity = entities[entity_key]
            except KeyError:
                entity = cls(account, account_config)
                entities[entity_key] = entity
                return [entity]
            else:
                if entity.enabled:
                    await entity.async_update_ha_state(force_refresh=True)

        return None

    async def async_update_internal(self) -> None:
        self._last_invoice = await self._account.async_get_last_invoice()


async_setup_entry = make_common_async_setup_entry(
    LkcomuAccount,
    LkcomuLastInvoice,
    LkcomuMeter,
)

