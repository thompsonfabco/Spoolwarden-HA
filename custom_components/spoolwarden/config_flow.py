"""Discover or add a Hub and pair only after its fingerprint is confirmed."""

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.helpers.storage import Store
import voluptuous as vol
from yarl import URL

from .client import HubClient, HubError, hub_id_from_info
from .const import (
    CONF_FINGERPRINT, CONF_HUB_ID, CONF_ORIGIN, CONF_ROLE, CONF_VIEWER_TOKEN, DOMAIN, ROLE_VIEWER, VERSION,
)
from .pairing import PairTarget, find_hub, format_fingerprint, parse_address, redeem_code


class SpoolwardenConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the read-only pairing."""

    VERSION = 1
    _entry: ConfigEntry | None = None
    _address = ""
    _link_fingerprint: str | None = None
    _verified = False

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Read the address entered by the person setting up the integration."""
        errors = {}
        if user_input is not None:
            self._address = user_input["address"]
            try:
                target = parse_address(self._address)
            except ValueError:
                errors["address"] = "invalid_address"
            else:
                try:
                    return await self._show_hub(target)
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
        origin = URL.build(scheme="https", host=str(discovery_info.ip_address), port=discovery_info.port)
        try:
            return await self._show_hub(PairTarget((origin,)))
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

    async def _show_hub(self, target: PairTarget) -> ConfigFlowResult:
        """Probe without credentials, then reserve the certificate identity."""
        origin, fingerprint = await find_hub(target)
        if target.fingerprint is not None and target.fingerprint != fingerprint:
            raise HubError("fingerprint_mismatch", "The Hub's certificate is not the one in the pairing link.")
        self._link_fingerprint = target.fingerprint
        existing = await self.async_set_unique_id(fingerprint)
        if self._entry is None:
            # An advertised Hub that moved to a new address keeps its entry and follows the address.
            self._abort_if_unique_id_configured(updates={CONF_ORIGIN: str(origin)})
        elif existing is not None and existing.entry_id != self._entry.entry_id:
            return self.async_abort(reason="already_configured")
        self._origin = origin
        self._fingerprint = fingerprint
        self._verified = target.fingerprint is not None
        self.context["title_placeholders"] = {"name": origin.host}
        if self._entry is not None and self._entry.unique_id != fingerprint:
            return await self.async_step_different_hub()
        return await self.async_step_confirm()

    async def async_step_different_hub(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Ask before a pairing replaces a Hub with another certificate."""
        errors = {}
        if user_input is not None:
            if user_input["same_hub"] is True:
                return await self.async_step_confirm()
            errors["same_hub"] = "confirm_same_hub"
        return self.async_show_form(
            step_id="different_hub",
            data_schema=vol.Schema({vol.Required("same_hub", default=False): bool}),
            description_placeholders={"address": str(self._origin), "name": self._entry.title},
            errors=errors,
        )

    async def async_step_confirm(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Require a match before sending a code or accepting a viewer token."""
        errors = {}
        hub_message = ""
        if user_input is not None:
            if not self._verified and user_input["matches"] is not True:
                errors["matches"] = "confirm_fingerprint"
            else:
                session = async_get_clientsession(self.hass)
                try:
                    info = None
                    previous_id = self._entry.data.get(CONF_HUB_ID) if self._entry else None
                    other_ids = {
                        entry.data[CONF_HUB_ID]
                        for entry in self.hass.config_entries.async_entries(DOMAIN)
                        if entry is not self._entry and entry.data.get(CONF_HUB_ID)
                    }
                    if previous_id or other_ids:
                        public = HubClient(session, str(self._origin), self._fingerprint, None, VERSION)
                        info = await public.get_json("/api/info")
                        reported_id = hub_id_from_info(info)
                        if reported_id in other_ids:
                            return self.async_abort(reason="hub_already_linked")
                        if previous_id and reported_id and reported_id != previous_id:
                            return self.async_abort(reason="hub_identity_changed")
                    token = await redeem_code(
                        session, self._origin, self._fingerprint, user_input["code"].strip(), VERSION
                    )
                    if info is None:
                        client = HubClient(session, str(self._origin), self._fingerprint, token, VERSION)
                        info = await client.get_json("/api/info")
                except HubError as err:
                    if err.code == "certificate_changed":
                        return self.async_abort(reason="certificate_changed")
                    errors["base"] = err.code
                    hub_message = err.hub_message or str(err)
                else:
                    return await self._finish(info, token)
        schema = {vol.Required("code"): str}
        if not self._verified:
            schema = {vol.Required("matches", default=False): bool, **schema}
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "address": str(self._origin),
                "fingerprint": format_fingerprint(self._fingerprint),
                "check": (
                    "The fingerprint in your link matches the Hub's certificate."
                    if self._verified else
                    "Compare its certificate fingerprint with the one the Hub printed, then tick the box."
                ),
                "hub_message": hub_message,
            },
            errors=errors,
        )

    async def _finish(self, info: object, token: str) -> ConfigFlowResult:
        title = info.get("name") if isinstance(info, dict) else None
        data = {
            CONF_ORIGIN: str(self._origin),
            CONF_FINGERPRINT: self._fingerprint,
            CONF_VIEWER_TOKEN: str(token),
            CONF_ROLE: getattr(token, "role", ROLE_VIEWER),
        }
        reported_id = hub_id_from_info(info)
        if reported_id:
            data[CONF_HUB_ID] = reported_id
        if self._entry is None:
            return self.async_create_entry(title=title or self._origin.host, data=data)
        previous_id = self._entry.data.get(CONF_HUB_ID)
        same_hub = bool(previous_id and previous_id == reported_id)
        if self._entry.data[CONF_FINGERPRINT] != self._fingerprint and not same_hub:
            # Older Hubs lack an ID, so a changed certificate can mean a different event history.
            await Store(self.hass, 1, f"{DOMAIN}.{self._entry.entry_id}.events").async_remove()
        elif previous_id and not reported_id:
            data[CONF_HUB_ID] = previous_id
        return self.async_update_reload_and_abort(
            self._entry, unique_id=self._fingerprint, title=title or self._entry.title, data=data
        )
