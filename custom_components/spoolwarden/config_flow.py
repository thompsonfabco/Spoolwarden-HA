"""Discover or add a Hub and pair only after its fingerprint is confirmed."""

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import voluptuous as vol
from yarl import URL

from .client import HubClient, HubError
from .const import CONF_FINGERPRINT, CONF_ORIGIN, CONF_VIEWER_TOKEN, DOMAIN, VERSION
from .pairing import origin_from_address, presented_fingerprint, redeem_code


class SpoolwardenConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the read-only pairing."""

    VERSION = 1
    _entry: ConfigEntry | None = None
    _address = ""

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Read the address entered by the person setting up the integration."""
        errors = {}
        if user_input is not None:
            self._address = user_input["address"]
            try:
                origin = origin_from_address(self._address)
            except ValueError:
                errors["address"] = "invalid_address"
            else:
                try:
                    return await self._show_hub(origin)
                except HubError as err:
                    errors["base"] = err.code
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("address", default=self._address): str}),
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """Offer the same fingerprint comparison for an advertised Hub."""
        if not discovery_info.port:
            return self.async_abort(reason="unreachable")
        try:
            return await self._show_hub(
                URL.build(scheme="https", host=str(discovery_info.ip_address), port=discovery_info.port)
            )
        except (ValueError, HubError):
            return self.async_abort(reason="unreachable")

    async def async_step_reauth(self, entry_data: dict) -> ConfigFlowResult:
        """Re-pair a Hub after credentials or the certificate change."""
        self._entry = self._get_reauth_entry()
        self._address = entry_data[CONF_ORIGIN]
        return await self.async_step_user()

    async def async_step_reconfigure(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Allow a new address with an explicit fingerprint confirmation."""
        self._entry = self._get_reconfigure_entry()
        self._address = self._entry.data[CONF_ORIGIN]
        return await self.async_step_user(user_input)

    async def _show_hub(self, origin: URL) -> ConfigFlowResult:
        """Probe without credentials, then reserve the certificate identity."""
        fingerprint = await presented_fingerprint(origin)
        existing = await self.async_set_unique_id(fingerprint)
        if self._entry is None:
            self._abort_if_unique_id_configured()
        elif existing is not None and existing.entry_id != self._entry.entry_id:
            return self.async_abort(reason="already_configured")
        self._origin = origin
        self._fingerprint = fingerprint
        self.context["title_placeholders"] = {"name": origin.host}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Require a match before sending a code or accepting a viewer token."""
        errors = {}
        if user_input is not None:
            if user_input["matches"] is not True:
                errors["matches"] = "confirm_fingerprint"
            else:
                session = async_get_clientsession(self.hass)
                try:
                    token = await redeem_code(
                        session, self._origin, self._fingerprint, user_input["code"].strip(), VERSION
                    )
                except HubError as err:
                    if err.code == "certificate_changed":
                        return self.async_abort(reason="certificate_changed")
                    errors["base"] = err.code
                else:
                    client = HubClient(session, str(self._origin), self._fingerprint, token, VERSION)
                    try:
                        info = await client.get_json("/api/info")
                    except HubError as err:
                        if err.code == "certificate_changed":
                            return self.async_abort(reason="certificate_changed")
                        return self.async_abort(reason="cannot_pair")
                    title = info.get("name") if isinstance(info, dict) else None
                    data = {
                        CONF_ORIGIN: str(self._origin),
                        CONF_FINGERPRINT: self._fingerprint,
                        CONF_VIEWER_TOKEN: token,
                    }
                    if self._entry is not None:
                        return self.async_update_reload_and_abort(
                            self._entry, unique_id=self._fingerprint, title=title or self._entry.title, data=data
                        )
                    return self.async_create_entry(title=title or self._origin.host, data=data)
        groups = " ".join(self._fingerprint[i:i + 4] for i in range(0, 64, 4)).upper()
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({vol.Required("matches", default=False): bool, vol.Required("code"): str}),
            description_placeholders={"address": str(self._origin), "fingerprint": groups},
            errors=errors,
        )
