"""Inter RAO integration config and option flow handlers"""

import asyncio
import logging
from collections import OrderedDict
from datetime import time, timedelta
from typing import (
    Any,
    ClassVar,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    TYPE_CHECKING,
    Type,
    Union,
)

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.const import (
    CONF_DEFAULT,
    CONF_ENTITIES,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_TYPE,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv, entity_registry as er, selector
from homeassistant.helpers.typing import ConfigType

from custom_components.lkcomu_interrao._util import async_import_api_cls
from custom_components.lkcomu_interrao.const import (
    API_TYPE_DEFAULT,
    API_TYPE_NAMES,
    CONF_ACCOUNTS,
    CONF_AUTO_SUBMIT,
    CONF_LAST_INVOICE,
    CONF_METERS,
    CONF_NAME_FORMAT,
    CONF_USER_AGENT,
    DATA_API_OBJECTS,
    DATA_ENTITIES,
    DOMAIN,
)
from inter_rao_energosbyt.const import DEFAULT_USER_AGENT
from inter_rao_energosbyt.exceptions import EnergosbytException, TfaRequired
from inter_rao_energosbyt.interfaces import (
    AbstractAccountWithMeters,
    AbstractMeter,
    Account,
    BaseEnergosbytAPI,
)

if TYPE_CHECKING:
    from custom_components.lkcomu_interrao._base import LkcomuInterRAOEntity

_LOGGER = logging.getLogger(__name__)

CONF_DISABLE_ENTITIES = "disable_entities"


def _flatten(conf: Any):
    if isinstance(conf, timedelta):
        return conf.total_seconds()
    if isinstance(conf, Mapping):
        return dict(zip(conf.keys(), map(_flatten, conf.values())))
    if isinstance(conf, (list, tuple)):
        return list(map(_flatten, conf))
    return conf


class LkcomuInterRAOConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Inter RAO config entries."""

    VERSION = 1

    CACHED_API_TYPE_NAMES: ClassVar[Optional[Dict[str, Any]]] = {}

    def __init__(self):
        """Instantiate config flow."""
        self._current_type = None
        self._current_config: Optional[ConfigType] = None
        self._devices_info = None
        self._accounts: Optional[Mapping[int, "Account"]] = None
        self._pending_api = None
        self._pending_config = None
        self._reauth_entry = None

        self.schema_user = None

    async def _check_entry_exists(self, type_: str, username: str):
        current_entries = self._async_current_entries()

        for config_entry in current_entries:
            if (
                config_entry.data[CONF_TYPE] == type_
                and config_entry.data[CONF_USERNAME] == username
            ):
                return True

        return False

    @staticmethod
    def make_entry_title(
        api_cls: Union[Type["BaseEnergosbytAPI"], "BaseEnergosbytAPI"], username: str
    ) -> str:
        from urllib.parse import urlparse

        return urlparse(api_cls.BASE_URL).netloc + " (" + username + ")"

    async def async_step_reauth(self, entry_data):
        self._reauth_entry = self._get_reauth_entry()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            )
        entry_data = self._reauth_entry.data
        return await self.async_step_user({
            CONF_TYPE: entry_data[CONF_TYPE],
            CONF_USERNAME: entry_data[CONF_USERNAME],
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            CONF_USER_AGENT: entry_data.get(CONF_USER_AGENT, DEFAULT_USER_AGENT),
        })

    # Initial step for user interaction
    async def async_step_user(
        self, user_input: Optional[ConfigType] = None
    ) -> Dict[str, Any]:
        """Handle a flow start."""
        if self.schema_user is None:
            default_user_agent = DEFAULT_USER_AGENT

            schema_user = OrderedDict()
            schema_user[vol.Required(CONF_TYPE, default=API_TYPE_DEFAULT)] = vol.In(
                API_TYPE_NAMES
            )
            schema_user[vol.Required(CONF_USERNAME)] = str
            schema_user[vol.Required(CONF_PASSWORD)] = str
            schema_user[vol.Optional(CONF_USER_AGENT, default=default_user_agent)] = str
            self.schema_user = vol.Schema(schema_user)

        if user_input is None:
            if self._reauth_entry is not None:
                return await self.async_step_reauth_confirm()
            return self.async_show_form(step_id="user", data_schema=self.schema_user)

        if self._pending_api is not None:
            await self._pending_api.async_close()
            self._pending_api = None
            self._pending_config = None

        if self._reauth_entry is not None:
            user_input = dict(user_input)
            user_input[CONF_TYPE] = self._reauth_entry.data[CONF_TYPE]
            user_input[CONF_USERNAME] = self._reauth_entry.data[CONF_USERNAME]

        username = user_input[CONF_USERNAME]
        type_ = user_input[CONF_TYPE]

        if self._reauth_entry is None and await self._check_entry_exists(type_, username):
            return self.async_abort(reason="already_configured_service")

        try:
            api_cls = await async_import_api_cls(self.hass, type_)
        except (ImportError, AttributeError):
            _LOGGER.error("Could not find API type: %s", type_)
            return self.async_abort(reason="api_load_error")

        api = api_cls(
            username=username,
            password=user_input[CONF_PASSWORD],
            user_agent=user_input.get(CONF_USER_AGENT, DEFAULT_USER_AGENT),
            tfa_device_token=user_input.get("tfa_device_token"),
            max_request_attempts=1,
        )

        try:
            await api.async_authenticate()

        except TfaRequired as e:
            try:
                await api.async_send_tfa(e.response, kd_tfa=2)
            except EnergosbytException:
                await api.async_close()
                _LOGGER.error("SMS request failed")

                return self.async_show_form(
                    step_id="user",
                    data_schema=self.schema_user,
                    errors={"base": "authentication_error"},
                )

            self._pending_api = api
            self._pending_config = dict(user_input)

            _LOGGER.info("SMS confirmation required")

            return self.async_show_form(
                step_id="tfa",
                data_schema=vol.Schema(
                    {
                        vol.Required("nn_tfa_code"): vol.All(str, vol.Match(r"^[0-9]{4}$")),
                    }
                ),
            )

        except EnergosbytException as e:
            await api.async_close()
            _LOGGER.error("Authentication error (%s)", type(e).__name__)

            return self.async_show_form(
                step_id="user",
                data_schema=self.schema_user,
                errors={"base": "authentication_error"},
            )

        try:
            self._accounts = await api.async_update_accounts()
        except EnergosbytException as e:
            await api.async_close()
            _LOGGER.error("Account request error (%s)", type(e).__name__)

            return self.async_show_form(
                step_id="user",
                data_schema=self.schema_user,
                errors={"base": "update_accounts_error"},
            )

        self._current_config = dict(user_input)
        if api.tfa_device_token:
            self._current_config["tfa_device_token"] = api.tfa_device_token
        await api.async_close()
        return await self.async_step_select()

    async def async_step_tfa(self, user_input=None):
        """Complete the actual SMS challenge (no bypass)."""
        schema = vol.Schema({
            vol.Required("nn_tfa_code"): vol.All(str, vol.Match(r"^[0-9]{4}$")),
        })
        api = self._pending_api
        current_config = self._pending_config
        if api is None or current_config is None:
            return await self.async_step_user()
        if user_input is None:
            return self.async_show_form(step_id="tfa", data_schema=schema)
        try:
            await api.async_authenticate(
                nn_tfa_code=user_input["nn_tfa_code"],
                kd_tfa=2, reset_session=False,
            )
        except EnergosbytException:
            # Do not close the pending session on an incorrect/expired code.
            _LOGGER.warning("SMS verification failed")
            return self.async_show_form(
                step_id="tfa", data_schema=schema,
                errors={"base": "authentication_error"},
            )
        try:
            self._accounts = await api.async_update_accounts()
            if api.tfa_device_token:
                current_config["tfa_device_token"] = api.tfa_device_token
        except EnergosbytException:
            _LOGGER.warning("Could not retrieve accounts after SMS verification")
            return self.async_show_form(
                step_id="user", data_schema=self.schema_user,
                errors={"base": "update_accounts_error"},
            )
        finally:
            await api.async_close()
            self._pending_api = None
            self._pending_config = None

        self._current_config = current_config
        return await self.async_step_select()

    async def async_step_select(
        self, user_input: Optional[ConfigType] = None
    ) -> Dict[str, Any]:
        accounts, current_config = self._accounts, self._current_config
        if self._reauth_entry is not None and current_config is not None and accounts is not None:
            # Preserve all existing selection/options and the config entry identity.
            return self.async_update_reload_and_abort(
                self._reauth_entry,
                data_updates={
                    CONF_PASSWORD: current_config[CONF_PASSWORD],
                    CONF_USER_AGENT: current_config.get(CONF_USER_AGENT, DEFAULT_USER_AGENT),
                    "tfa_device_token": current_config.get("tfa_device_token") or "",
                },
            )
        if user_input is None:
            if accounts is None or current_config is None:
                return await self.async_step_user()

            return self.async_show_form(
                step_id="select",
                data_schema=vol.Schema(
                    {
                        vol.Optional(CONF_ACCOUNTS): cv.multi_select(
                            {
                                account.code: account.code
                                + " ("
                                + account.provider_name
                                + ")"
                                for account_id, account in self._accounts.items()
                            }
                        )
                    }
                ),
            )

        if user_input.get(CONF_ACCOUNTS):
            current_config[CONF_DEFAULT] = False
            current_config[CONF_ACCOUNTS] = dict.fromkeys(
                user_input[CONF_ACCOUNTS], True
            )

        return self.async_create_entry(
            title=self.make_entry_title(
                await async_import_api_cls(self.hass, current_config[CONF_TYPE]),
                current_config[CONF_USERNAME],
            ),
            data=_flatten(current_config),
        )

    async def async_step_import(
        self, user_input: Optional[ConfigType] = None
    ) -> Dict[str, Any]:
        if user_input is None:
            return self.async_abort(reason="unknown_error")

        username = user_input[CONF_USERNAME]
        type_ = user_input[CONF_TYPE]

        if await self._check_entry_exists(type_, username):
            return self.async_abort(reason="already_exists")

        api_cls = await async_import_api_cls(self.hass, type_)

        return self.async_create_entry(
            title=self.make_entry_title(api_cls, username),
            data={CONF_USERNAME: username, CONF_TYPE: type_},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return ManagedSubmissionOptionsFlow()


class ManagedSubmissionOptionsFlow(OptionsFlow):
    """Choose a meter and configure optional guarded submission per meter."""

    def __init__(self):
        self._meter_id = None

    def _existing(self):
        value = self.config_entry.options.get(CONF_AUTO_SUBMIT, {})
        return dict(value) if isinstance(value, Mapping) else {}

    async def async_step_init(self, user_input=None):
        from ._auto_submit import configured_meters
        meters = configured_meters(self.hass, self.config_entry)
        choices = {key: str(obj.name or obj.entity_id or key) for key, obj in meters.items()}
        for key, conf in self._existing().items():
            choices.setdefault(key, conf.get("label", key))
        if not choices:
            return self.async_abort(reason="no_supported_meters")
        if user_input is not None:
            self._meter_id = user_input["meter"]
            if self._meter_id not in choices:
                return self.async_abort(reason="no_supported_meters")
            return await self.async_step_auto_config()
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Required("meter", default=next(iter(choices))): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[{"value": key, "label": label} for key, label in choices.items()]
                    )
                )
            }),
        )

    async def async_step_auto_config(self, user_input=None):
        from ._auto_rules import SubmissionBlocked
        from ._auto_submit import configured_meters, source_readings, resolve_source
        old_configs = self._existing()
        meter = configured_meters(self.hass, self.config_entry).get(self._meter_id)
        old = old_configs.get(self._meter_id, {})
        zones = sorted(meter._meter.zones) if meter is not None else old.get("zones", [])
        if not zones:
            return self.async_abort(reason="no_supported_meters")
        errors = {}
        if user_input is not None:
            config = dict(user_input)
            config["zones"] = zones
            config["label"] = str(meter.name or meter.entity_id) if meter is not None else old.get("label", self._meter_id)
            try:
                config["time"] = time.fromisoformat(config["time"]).strftime("%H:%M:%S")
                config["day"] = int(config["day"])
                # Store registry UUIDs where available (survive entity renames).
                registry = er.async_get(self.hass)
                for key in ["source_" + z for z in zones] + ["health_source"]:
                    if config.get(key):
                        try:
                            entity_id = resolve_source(self.hass, config[key])
                        except SubmissionBlocked:
                            if config.get("enabled"):
                                raise
                            # Turning off must work even if a source was removed.
                            continue
                        item = registry.async_get(entity_id)
                        config[key] = item.id if item is not None else entity_id
                if config.get("enabled"):
                    if meter is None:
                        raise SubmissionBlocked("meter_unavailable")
                    source_readings(self.hass, config, zones)
            except (ValueError, KeyError, TypeError):
                errors["base"] = "invalid_sources"
            else:
                old_configs[self._meter_id] = config
                return self.async_create_entry(
                    title="", data={**self.config_entry.options, CONF_AUTO_SUBMIT: old_configs}
                )

        # Keep suggestions without requiring sources when disabling an entry.
        values = {**old, **(user_input or {})}
        schema = {
            vol.Required("enabled", default=bool(values.get("enabled", False))): bool,
            vol.Required("day", default=values.get("day", 27)): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=28)
            ),
            vol.Required("time", default=values.get("time", "12:00:00")): selector.TimeSelector(),
        }
        registry = er.async_get(self.hass)
        energy_selector = selector.EntitySelector(
            selector.EntitySelectorConfig(
                filter=[{"domain": "sensor", "device_class": "energy"}]
            )
        )
        for field in ["source_" + z for z in zones] + ["health_source"]:
            selected = values.get(field)
            item = registry.async_get(selected) if selected else None
            selected = item.entity_id if item is not None else selected
            kwargs = {"description": {"suggested_value": selected}} if selected else {}
            schema[vol.Optional(field, **kwargs)] = energy_selector
        return self.async_show_form(step_id="auto_config", data_schema=vol.Schema(schema), errors=errors)


CONF_DISABLE_ACCOUNTS = "disable_" + CONF_ACCOUNTS
CONF_DISABLE_METERS = "disable_" + CONF_METERS
CONF_DISABLE_INVOICES = "disable_" + CONF_LAST_INVOICE
CONF_USE_TEXT_FIELDS = "use_text_fields"


class InterRAOOptionsFlow(OptionsFlow):
    """Handler for Inter RAO options"""

    def __init__(self, config_entry: ConfigEntry):
        self.config_entry = config_entry
        self.use_text_fields = False
        self.config_codes: Optional[Dict[str, List[str]]] = None

    async def async_fetch_config_codes(self):
        api: "BaseEnergosbytAPI" = self.hass.data[DATA_API_OBJECTS][
            self.config_entry.entry_id
        ]
        accounts = await api.async_update_accounts(with_related=True)
        account_codes = {
            account.code for account in accounts.values() if account.code is not None
        }

        aws = (
            account.async_get_meters()
            for account in accounts
            if isinstance(account, AbstractAccountWithMeters)
        )

        meters_maps: Iterable[Mapping[int, "AbstractMeter"]] = await asyncio.gather(
            *aws
        )
        meter_codes = set()

        for meters_map in meters_maps:
            meter_codes.update(
                [meter.code for meter in meters_map.values() if meter.code is not None]
            )

        return {
            CONF_ACCOUNTS: sorted(account_codes),
            CONF_LAST_INVOICE: sorted(account_codes),
            CONF_METERS: sorted(meter_codes),
        }

    async def async_get_options_multiselect(self, config_key: str) -> Dict[str, str]:
        if self.config_codes is None:
            try:
                self.config_codes = await self.async_fetch_config_codes()
                config_codes = self.config_codes
            except EnergosbytException:
                self.use_text_fields = True
                config_codes = {}

        else:
            config_codes = self.config_codes

        options = OrderedDict()

        entities: List["LkcomuInterRAOEntity"] = (
            self.hass.data.get(DATA_ENTITIES, {})
            .get(self.config_entry.entry_id, {})
            .get(config_key, [])
        )

        for code in sorted(config_codes.get(config_key, [])):
            text = code

            for entity in entities:
                if entity.code == code:
                    text += " (" + entity.entity_id + ")"
                    break

            options[code] = text

        return options

    async def async_generate_schema_dict(
        self, user_input: Optional[ConfigType] = None
    ) -> OrderedDict:
        user_input = user_input or {}

        schema_dict = OrderedDict()

        all_cfg = {**self.config_entry.data}

        if self.config_entry.options:
            all_cfg.update(self.config_entry.options)

        # Entity filtering
        try:
            option_entities = ENTITY_CONF_VALIDATORS[CONF_ENTITIES](
                all_cfg.get(CONF_ENTITIES, {})
            )
        except vol.Invalid:
            option_entities = ENTITY_CONF_VALIDATORS[CONF_ENTITIES]({})

        async def _add_filter(config_key_: str):
            filter_key = CONF_ENTITIES + "_" + config_key_
            blacklist_key = filter_key + "_blacklist"

            default_value = vol.UNDEFINED
            blacklisted = True

            if filter_key in user_input:
                default_value = user_input[filter_key]

            else:
                options_value = option_entities.get(config_key_)

                if options_value:
                    blacklisted = options_value[CONF_DEFAULT]

                    default_value = [
                        key
                        for key, value in options_value.items()
                        if key != CONF_DEFAULT and value is not blacklisted
                    ]

            if self.use_text_fields:
                # Validate text for text fields
                validator = cv.string

                if default_value is not vol.UNDEFINED and isinstance(
                    default_value, list
                ):
                    default_value = ",".join(default_value)
            else:
                # Validate options for multi-select fields
                select_options = await self.async_get_options_multiselect(config_key_)

                if default_value is not vol.UNDEFINED:
                    if isinstance(default_value, str):
                        default_value = list(map(str.strip, default_value.split(",")))

                    for value in default_value:
                        if value not in select_options:
                            select_options[value] = value

                validator = cv.multi_select(select_options)

            schema_dict[vol.Optional(filter_key, default=default_value)] = validator
            schema_dict[vol.Optional(blacklist_key, default=blacklisted)] = cv.boolean

        # Scan intervals
        try:
            option_scan_interval = ENTITY_CONF_VALIDATORS[CONF_SCAN_INTERVAL](
                all_cfg.get(CONF_SCAN_INTERVAL, {})
            )
        except vol.Invalid:
            option_scan_interval = ENTITY_CONF_VALIDATORS[CONF_SCAN_INTERVAL]({})

        async def _add_scan_interval(config_key_: str):
            scan_interval_key = CONF_SCAN_INTERVAL + "_" + config_key_

            if scan_interval_key in user_input:
                default_value = user_input[scan_interval_key]

            else:
                default_value = option_scan_interval[config_key_][CONF_DEFAULT]

            if isinstance(default_value, timedelta):
                default_value = default_value.total_seconds()

            default_value = {
                "seconds": default_value % 60,
                "minutes": default_value % (60 * 60) // 60,
                "hours": default_value % (60 * 60 * 24) // (60 * 60),
            }

            schema_dict[vol.Optional(scan_interval_key, default=default_value)] = (
                cv.positive_time_period_dict
            )

        # Name formats
        try:
            option_name_format = ENTITY_CONF_VALIDATORS[CONF_NAME_FORMAT](
                all_cfg.get(CONF_NAME_FORMAT, {})
            )
        except vol.Invalid:
            option_name_format = ENTITY_CONF_VALIDATORS[CONF_NAME_FORMAT]({})

        async def _add_name_format(config_key_: str):
            name_format_key = CONF_NAME_FORMAT + "_" + config_key_
            name_format_value = user_input.get(name_format_key)

            if name_format_value is None:
                name_format_value = option_name_format[config_key_][CONF_DEFAULT]

            schema_dict[vol.Optional(name_format_key, default=name_format_value)] = (
                cv.string
            )

        for config_key in ENTITY_CODES_VALIDATORS.keys():
            await _add_filter(config_key)
            await _add_scan_interval(config_key)
            await _add_name_format(config_key)

        schema_dict[
            vol.Optional(CONF_USE_TEXT_FIELDS, default=self.use_text_fields)
        ] = cv.boolean

        default_user_agent = all_cfg.get(CONF_USER_AGENT) or DEFAULT_USER_AGENT
        schema_dict[vol.Optional(CONF_USER_AGENT, default=default_user_agent)] = (
            cv.string
        )

        return schema_dict

    async def async_step_init(
        self, user_input: Optional[ConfigType] = None
    ) -> Dict[str, Any]:
        if self.config_entry.source == config_entries.SOURCE_IMPORT:
            return self.async_abort(reason="yaml_not_supported")

        errors = {}
        if user_input:
            use_text_fields = user_input.get(CONF_USE_TEXT_FIELDS, self.use_text_fields)
            if use_text_fields == self.use_text_fields:
                new_options = {}

                if CONF_USER_AGENT in user_input:
                    new_options[CONF_USER_AGENT] = user_input[CONF_USER_AGENT]

                def _save_filter(config_key_: str):
                    filter_key = CONF_ENTITIES + "_" + config_key_
                    blacklist_key = filter_key + "_blacklist"

                    value = user_input.get(filter_key)

                    if value is None:
                        value = []
                    elif isinstance(value, str):
                        value = list(filter(bool, map(str.strip, value.split(","))))

                    if CONF_DEFAULT in value:
                        errors[filter_key] = "value_default_not_valid"
                        return

                    blacklisted = user_input[blacklist_key]

                    try:
                        codes = list(map(validator, value))

                    except vol.Invalid as e:
                        _LOGGER.error("Error parsing options: %s", e)
                        errors[config_key_] = "invalid_code_format"
                        return

                    else:
                        entities_options = new_options.setdefault(CONF_ENTITIES, {})
                        entities_options[config_key_] = dict.fromkeys(
                            codes, not blacklisted
                        )
                        entities_options[config_key_][CONF_DEFAULT] = blacklisted

                def _save_scan_interval(config_key_: str):
                    scan_interval_key = CONF_SCAN_INTERVAL + "_" + config_key_
                    scan_interval_value = user_input.get(scan_interval_key)

                    if scan_interval_value is not None:
                        scan_interval_options = new_options.setdefault(
                            CONF_SCAN_INTERVAL, {}
                        )
                        scan_interval_options[config_key_] = int(
                            scan_interval_value.total_seconds()
                        )

                def _save_name_format(config_key_: str):
                    name_format_key = CONF_NAME_FORMAT + "_" + config_key_
                    name_format_value = user_input.get(name_format_key)

                    if name_format_value is not None:
                        name_format_options = new_options.setdefault(
                            CONF_NAME_FORMAT, {}
                        )
                        name_format_options[config_key_] = str(
                            name_format_value
                        ).strip()

                for config_key, validator in ENTITY_CODES_VALIDATORS.items():
                    _save_filter(config_key)
                    _save_scan_interval(config_key)
                    _save_name_format(config_key)

                if not errors:
                    _LOGGER.debug("Saving options: %s", new_options)
                    return self.async_create_entry(title="", data=new_options)

            else:
                self.use_text_fields = use_text_fields

        schema_dict = await self.async_generate_schema_dict(user_input)

        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(schema_dict), errors=errors or None
        )

