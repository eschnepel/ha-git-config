"""Repairs fix flows."""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    ISSUE_AUTH_FAILED,
    ISSUE_PENDING_CHANGES,
    ISSUE_PENDING_COMMITS,
    ISSUE_RESTART_REQUIRED,
)
from .keys import async_new_keypair, async_store_keypair
from .services import _coordinator


class PendingFlow(RepairsFlow):
    """Confirm and perform an existing repository action."""

    def __init__(self, issue_id: str) -> None:
        """Select the pending issue to repair."""
        self._issue_id = issue_id

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Start the flow without treating issue metadata as confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Show the current snapshot and perform the action on confirmation."""
        errors: dict[str, str] = {}
        detail = ""
        try:
            coordinator = _coordinator(self.hass)
            if user_input is not None:
                try:
                    if self._issue_id == ISSUE_PENDING_CHANGES:
                        await coordinator.async_commit_push()
                    else:
                        await coordinator.async_pull()
                except HomeAssistantError as err:
                    detail = str(err)
                    errors["base"] = "action_failed"
                    await coordinator.async_refresh()
                else:
                    if not coordinator.last_update_success:
                        errors["base"] = "status_failed"
                    elif (
                        coordinator.data.pending
                        if self._issue_id == ISSUE_PENDING_CHANGES
                        else coordinator.data.behind
                    ):
                        errors["base"] = "changes_remain"
                    else:
                        return self.async_create_entry(data={})
        except HomeAssistantError as err:
            detail = str(err)
            errors["base"] = "action_failed"

        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id)
        if issue is None and not errors:
            return self.async_abort(reason="no_longer_needed")
        placeholders = dict(issue.translation_placeholders or {}) if issue else {}
        placeholders.setdefault("count", "0")
        placeholders.setdefault("items", "")
        placeholders["error"] = detail
        return self.async_show_form(
            step_id="confirm", errors=errors, description_placeholders=placeholders
        )


class RestartFlow(RepairsFlow):
    """Restart Home Assistant to apply pulled changes."""

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Start the flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Confirm and restart."""
        if user_input is not None:
            await self.hass.services.async_call("homeassistant", "restart")
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="confirm")


class RegenerateKeyFlow(RepairsFlow):
    """Replace a rejected Deploy Key."""

    def __init__(self) -> None:
        """Initialize."""
        self._private = ""
        self._public = ""

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Generate a key and show it."""
        if not self._private:
            self._private, self._public = await async_new_keypair(self.hass)
        if user_input is not None:
            for entry in self.hass.config_entries.async_entries(DOMAIN):
                async_store_keypair(self.hass, entry, self._private, self._public)
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="init", description_placeholders={"public_key": self._public}
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for an issue."""
    if issue_id == ISSUE_RESTART_REQUIRED:
        return RestartFlow()
    if issue_id == ISSUE_AUTH_FAILED:
        return RegenerateKeyFlow()
    if issue_id in (ISSUE_PENDING_CHANGES, ISSUE_PENDING_COMMITS):
        return PendingFlow(issue_id)
    return ConfirmRepairFlow()
