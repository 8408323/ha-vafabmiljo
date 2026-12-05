"""The VafabMiljö integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .api import VafabMiljoClient
from .const import (
    CONF_DEVICE_BEARER,
    CONF_DEVICE_UUID,
    CONF_MS_ACCESS,
    CONF_MS_REFRESH,
    CONF_MS_REFRESH_EXPIRES,
    DOMAIN,
)
from .coordinator import VafabMiljoCoordinator, bankid_issue_id, expiring_issue_id, no_customer_issue_id
from .invoices import VafabMiljoInvoiceNotifier, async_remove_invoice_store
from .login import async_cancel_login
from .minasidor import MinaSidorClient
from .panel import async_register_panel, async_unregister_panel
from .reminders import VafabMiljoNotifier, async_setup_websocket, store_for
from .services import async_setup_services
from .session import async_create_session

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.CALENDAR, Platform.SENSOR, Platform.SWITCH, Platform.TIME]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_create_session(hass)
    # the app API without any login: pickup schedule and notification settings
    client = VafabMiljoClient(session, entry.data[CONF_DEVICE_UUID], entry.data[CONF_DEVICE_BEARER])
    minasidor = None
    if entry.data.get(CONF_MS_REFRESH):
        minasidor = MinaSidorClient(
            session,
            entry.data[CONF_MS_REFRESH],
            float(entry.data.get(CONF_MS_REFRESH_EXPIRES) or 0),
            entry.data.get(CONF_MS_ACCESS),
        )
    # 0.5.3 raised this when the app API had no customer data; account data comes from Mina sidor now
    ir.async_delete_issue(hass, DOMAIN, no_customer_issue_id(entry.entry_id))
    coordinator = VafabMiljoCoordinator(hass, entry, client, minasidor)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    # Before the notifier: its first check can fire an invoice event straight
    # away, and an automation reacting to that event may call this service.
    # Registration is idempotent across entries.
    async_setup_services(hass)
    await async_register_panel(hass, entry.entry_id)
    async_setup_websocket(hass)
    entry.async_on_unload(lambda: async_cancel_login(hass, entry.entry_id))
    # Per-recipient notifications configured in the panel (reminders.py).
    coordinator.reminders = VafabMiljoNotifier(hass, entry, coordinator)
    entry.async_on_unload(coordinator.reminders.async_unload)
    if coordinator.data.authenticated:
        # Event-based new-invoice / due-reminder delivery (see invoices.py).
        # Only for BankID-connected entries: an anonymous one never sees an
        # invoice, and the notifier's coordinator listener would otherwise keep
        # the cloud polling alive even with every entity disabled. Torn down via
        # the entry's own unload hooks, so a failure later in setup can't leak it.
        notifier = VafabMiljoInvoiceNotifier(hass, entry, coordinator)
        coordinator.invoice_notifier = notifier
        entry.async_on_unload(notifier.async_unload)
    try:
        # Before the invoice notifier, so it already listens when that one's first check fires an event.
        await coordinator.reminders.async_setup()
        if coordinator.invoice_notifier is not None:
            await coordinator.invoice_notifier.async_setup()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    except BaseException:
        # HA only runs on_unload callbacks for its own ConfigEntry* exceptions;
        # on any other failure the notifier (listener + timer) would leak and a
        # retried setup would create a second one on the same store.
        coordinator.reminders.async_unload()
        async_unregister_panel(hass, entry.entry_id)
        if coordinator.invoice_notifier is not None:
            coordinator.invoice_notifier.async_unload()
            coordinator.invoice_notifier = None
        raise
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # The scan-interval option only takes effect on the coordinator at
    # construction time, so a change needs a full reload to apply. So does a
    # new Mina sidor login saved by the panel. The coordinator also writes the renewed Mina sidor session
    # (refresh cookie, expiry, access token) to the entry on its own; that must not reload it.
    coordinator = getattr(entry, "runtime_data", None)
    if isinstance(coordinator, VafabMiljoCoordinator) and not coordinator.needs_reload():
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # The invoice notifier, reminders and a running panel login are unloaded through entry.async_on_unload.
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        async_unregister_panel(hass, entry.entry_id)
        # nothing polls a disabled entry, so its repair would never clear; setup recreates it if still expired
        ir.async_delete_issue(hass, DOMAIN, bankid_issue_id(entry.entry_id))
        ir.async_delete_issue(hass, DOMAIN, expiring_issue_id(entry.entry_id))
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the per-entry persisted invoice state when the entry is deleted."""
    await async_remove_invoice_store(hass, entry)
    await store_for(hass, entry).async_remove()
    ir.async_delete_issue(hass, DOMAIN, bankid_issue_id(entry.entry_id))
    ir.async_delete_issue(hass, DOMAIN, expiring_issue_id(entry.entry_id))
