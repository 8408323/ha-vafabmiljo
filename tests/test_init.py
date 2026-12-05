"""Tests for the integration's setup/unload entry points."""

from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from vafabmiljo import _async_reload_entry, async_remove_entry, async_setup_entry, async_unload_entry
from vafabmiljo.const import CONF_DEVICE_BEARER, CONF_DEVICE_UUID, CONF_SESSION_COOKIE
from vafabmiljo.coordinator import VafabMiljoCoordinator


def _hass() -> HomeAssistant:
    hass = HomeAssistant()
    hass.data["test_session"] = object()
    hass.config_entries = AsyncMock()
    return hass


def _entry() -> ConfigEntry:
    return ConfigEntry(
        data={
            CONF_DEVICE_UUID: "dev1",
            CONF_DEVICE_BEARER: "bearer1",
            CONF_SESSION_COOKIE: "cookie1",
        }
    )


async def test_setup_entry_creates_coordinator_and_forwards_platforms(monkeypatch):
    from vafabmiljo.coordinator import VafabMiljoData

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=False)

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)
    hass = _hass()
    entry = _entry()

    result = await async_setup_entry(hass, entry)

    assert result is True
    assert isinstance(entry.runtime_data, VafabMiljoCoordinator)
    # anonymous entry: no BankID, no invoices, no notifier
    assert entry.runtime_data.invoice_notifier is None
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
    assert len(entry._unload_callbacks) == 3  # panel login + reminders + update listener
    entry._unload_callbacks[0]()  # cancelling a login when none runs is a no-op


async def test_setup_entry_creates_notifier_for_authenticated_entry(monkeypatch):
    from vafabmiljo.coordinator import VafabMiljoData

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=True, invoices={"data": []})

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)
    hass = _hass()
    entry = _entry()

    await async_setup_entry(hass, entry)

    notifier = entry.runtime_data.invoice_notifier
    assert notifier is not None
    # unload is wired through the entry's own hooks (update listener + notifier)
    # panel login + reminders + invoice notifier + update listener
    assert len(entry._unload_callbacks) == 4
    assert entry._unload_callbacks[2] == notifier.async_unload


async def test_reload_entry_calls_hass_reload():
    hass = _hass()
    entry = _entry()

    await _async_reload_entry(hass, entry)

    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_unload_entry_delegates_to_hass():
    hass = _hass()
    hass.config_entries.async_unload_platforms.return_value = True
    entry = _entry()

    hass.data["_issues"] = {
        ("vafabmiljo", "bankid_expired_test_entry"): {},
        ("vafabmiljo", "login_expiring_test_entry"): {},
    }
    result = await async_unload_entry(hass, entry)

    assert result is True
    hass.config_entries.async_unload_platforms.assert_awaited_once()
    assert hass.data["_issues"] == {}  # a disabled entry can't clear its repair later


async def test_failed_platform_unload_keeps_the_panel(monkeypatch):
    import vafabmiljo

    removed = []
    monkeypatch.setattr(vafabmiljo, "async_unregister_panel", lambda hass, eid: removed.append(eid))
    hass = _hass()
    hass.config_entries.async_unload_platforms.return_value = False
    assert await async_unload_entry(hass, _entry()) is False
    assert removed == []


async def test_setup_failure_after_notifier_tears_it_down(monkeypatch):
    from vafabmiljo.coordinator import VafabMiljoData

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=True, invoices={"data": []})

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)
    hass = _hass()
    hass.config_entries.async_forward_entry_setups.side_effect = RuntimeError("platform boom")
    entry = _entry()

    import pytest

    with pytest.raises(RuntimeError):
        await async_setup_entry(hass, entry)

    coordinator = entry.runtime_data
    assert coordinator.invoice_notifier is None
    assert coordinator._listeners == []  # notifier's listener was removed
    assert hass.bus.listeners == []  # and the reminders' event listeners


async def test_notifier_setup_failure_tears_it_down(monkeypatch):
    from vafabmiljo.coordinator import VafabMiljoData
    from vafabmiljo.invoices import VafabMiljoInvoiceNotifier

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=True, invoices={"data": []})

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)

    async def _boom(self):
        self._unsub_listener = self._coordinator.async_add_listener(self._handle_coordinator_update)
        raise OSError("store write failed")

    monkeypatch.setattr(VafabMiljoInvoiceNotifier, "async_setup", _boom)
    hass = _hass()
    entry = _entry()

    import pytest

    with pytest.raises(OSError):
        await async_setup_entry(hass, entry)

    assert entry.runtime_data.invoice_notifier is None
    assert entry.runtime_data._listeners == []


async def test_remove_entry_deletes_the_invoice_store():
    hass = _hass()
    hass.data["_stores"] = {"vafabmiljo.test_entry.invoices": {"announced": [1]}}
    entry = _entry()

    hass.data["_issues"] = {
        ("vafabmiljo", "bankid_expired_test_entry"): {},
        ("vafabmiljo", "login_expiring_test_entry"): {},
    }
    await async_remove_entry(hass, entry)
    assert hass.data["_issues"] == {}  # the repair goes with the entry

    assert hass.data["_stores"] == {}


async def test_download_service_is_registered_before_the_notifier_can_fire(monkeypatch):
    """An event fired by the notifier's first check may be acted on immediately."""
    from vafabmiljo.const import DOMAIN
    from vafabmiljo.coordinator import VafabMiljoData
    from vafabmiljo.invoices import VafabMiljoInvoiceNotifier

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=True, invoices={"data": []})

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)

    hass = _hass()
    seen: dict[str, bool] = {}
    original_setup = VafabMiljoInvoiceNotifier.async_setup

    async def _record(self):
        seen["service_registered"] = hass.services.has_service(DOMAIN, "download_invoice")
        await original_setup(self)

    monkeypatch.setattr(VafabMiljoInvoiceNotifier, "async_setup", _record)

    await async_setup_entry(hass, _entry())

    assert seen["service_registered"] is True


async def test_setup_uses_a_session_without_cookie_jar(monkeypatch):
    """HA's shared session has one cookie jar for everyone. The entry gets its own session that keeps
    no cookies at all - the Mina sidor refresh cookie is sent by hand."""
    from aiohttp import DummyCookieJar
    from vafabmiljo.coordinator import VafabMiljoData

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=True)

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)
    hass = _hass()
    await async_setup_entry(hass, _entry())

    (kwargs,) = hass.data["created_sessions"]
    assert isinstance(kwargs["cookie_jar"], DummyCookieJar)


async def test_an_options_change_still_reloads():
    hass = _hass()
    entry = _entry()
    entry.runtime_data = VafabMiljoCoordinator(hass, entry, AsyncMock())
    entry.options = {"scan_interval": 60}

    await _async_reload_entry(hass, entry)

    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_persisting_the_renewed_session_does_not_reload():
    from vafabmiljo.const import CONF_MS_ACCESS, CONF_MS_REFRESH, CONF_MS_REFRESH_EXPIRES
    from vafabmiljo.minasidor import MinaSidorClient

    hass = HomeAssistant()  # its config_entries records async_update_entry calls
    hass.config_entries.async_reload = AsyncMock()
    entry = _entry()
    entry.data = {**entry.data, CONF_MS_REFRESH: "r1", CONF_MS_REFRESH_EXPIRES: 1.0, CONF_MS_ACCESS: "a1"}
    ms = MinaSidorClient(object(), "r1", 1.0, "a1")
    coordinator = entry.runtime_data = VafabMiljoCoordinator(hass, entry, AsyncMock(), ms)

    ms.refresh_cookie, ms.refresh_expires, ms.access_token = "r2", 2.0, "a2"  # a refresh renewed the session
    coordinator._persist_session()
    assert entry.data[CONF_MS_REFRESH] == "r2"
    assert len(hass.config_entries.updates) == 1

    await _async_reload_entry(hass, entry)  # the update listener, run for that very update
    hass.config_entries.async_reload.assert_not_awaited()


async def test_a_new_panel_login_still_reloads():
    from vafabmiljo.const import CONF_MS_REFRESH
    from vafabmiljo.minasidor import MinaSidorClient

    hass = _hass()
    entry = _entry()
    entry.data = {**entry.data, CONF_MS_REFRESH: "r1"}
    entry.runtime_data = VafabMiljoCoordinator(hass, entry, AsyncMock(), MinaSidorClient(object(), "r1", 1.0, None))
    entry.data = {**entry.data, CONF_MS_REFRESH: "from-the-panel"}  # what PanelLogin._save writes

    await _async_reload_entry(hass, entry)

    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def _setup(monkeypatch, data):
    from vafabmiljo.coordinator import VafabMiljoData

    async def _refresh(self):
        self.data = VafabMiljoData(pickups=[], authenticated=False)

    monkeypatch.setattr(VafabMiljoCoordinator, "async_config_entry_first_refresh", _refresh)
    hass = _hass()
    hass.data["_issues"] = {("vafabmiljo", "no_customer_test_entry"): {}}
    entry = ConfigEntry(data=data)
    await async_setup_entry(hass, entry)
    return hass, entry


async def test_setup_without_a_mina_sidor_login(monkeypatch):
    hass, entry = await _setup(monkeypatch, {CONF_DEVICE_UUID: "dev1", CONF_DEVICE_BEARER: "bearer1"})

    assert entry.runtime_data.minasidor is None
    assert entry.runtime_data.client.session_cookie is None  # the app API is used without login
    assert ("vafabmiljo", "no_customer_test_entry") not in hass.data["_issues"]  # 0.5.3's repair is gone


async def test_setup_with_a_mina_sidor_login(monkeypatch):
    from vafabmiljo.const import CONF_MS_ACCESS, CONF_MS_REFRESH, CONF_MS_REFRESH_EXPIRES
    from vafabmiljo.minasidor import MinaSidorClient

    _hass_, entry = await _setup(
        monkeypatch,
        {
            CONF_DEVICE_UUID: "dev1",
            CONF_DEVICE_BEARER: "bearer1",
            CONF_MS_REFRESH: "refresh1",
            CONF_MS_REFRESH_EXPIRES: "1800000000",
            CONF_MS_ACCESS: "access1",
        },
    )

    ms = entry.runtime_data.minasidor
    assert isinstance(ms, MinaSidorClient)
    assert ms.refresh_cookie == "refresh1"
    assert ms.refresh_expires == 1800000000.0
    assert ms.access_token == "access1"


async def test_setup_with_a_mina_sidor_login_without_expiry_or_token(monkeypatch):
    from vafabmiljo.const import CONF_MS_REFRESH

    _hass_, entry = await _setup(
        monkeypatch, {CONF_DEVICE_UUID: "dev1", CONF_DEVICE_BEARER: "bearer1", CONF_MS_REFRESH: "refresh1"}
    )

    ms = entry.runtime_data.minasidor
    assert ms.refresh_expires == 0.0
    assert ms.access_token is None
