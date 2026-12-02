"""Peak Guard — __init__.py"""

import logging
import math
import os
from datetime import datetime, timezone

from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.panel_custom import async_register_panel
from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from .const import DOMAIN, PANEL_URL, PANEL_TITLE, PANEL_ICON
from .controller import PeakGuardController
from .ev_api_logger import EVApiLogger
from .ev_call_budget import EVDailyCallBudget

_LOGGER = logging.getLogger(__name__)

_PANEL_REGISTERED_KEY = f"{DOMAIN}_panel_registered"

# Platforms die door deze integratie geladen worden
PLATFORMS = ["sensor", "button", "switch", "number"]


class PeakGuardCascadeView(HomeAssistantView):
    """REST API voor het ophalen en opslaan van de cascades."""

    url = "/api/peak_guard/cascade"
    name = "peak_guard:cascade_api"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        controller = hass.data.get(DOMAIN, {}).get("controller")
        if not controller:
            return self.json_message("Peak Guard niet geïnitialiseerd", status_code=503)
        return self.json(controller.to_dict())

    async def post(self, request):
        hass = request.app["hass"]
        controller = hass.data.get(DOMAIN, {}).get("controller")
        if not controller:
            return self.json_message("Peak Guard niet geïnitialiseerd", status_code=503)
        try:
            data = await request.json()
        except Exception:
            return self.json_message("Ongeldige JSON", status_code=400)

        cascade_type = data.get("type")
        devices = data.get("devices", [])

        if cascade_type == "schedule":
            entries = data.get("entries", devices)
            if not isinstance(entries, list):
                return self.json_message("Ongeldige schema-items", status_code=400)
            saved = controller.update_schedule(entries)
            await controller.async_save()
            return self.json({"status": "ok", "opgeslagen": saved})

        if cascade_type not in ("peak", "inject"):
            return self.json_message(
                "Ongeldig type: gebruik 'peak', 'inject' of 'schedule'", status_code=400
            )

        controller.update_cascade(cascade_type, devices)
        await controller.async_save()
        return self.json({"status": "ok", "opgeslagen": len(devices)})


class PeakGuardForceCheckView(HomeAssistantView):
    """REST endpoint om direct een nieuwe check te triggeren."""
    url = "/api/peak_guard/force_check"
    name = "peak_guard:force_check"
    requires_auth = True

    async def post(self, request):
        hass = request.app["hass"]
        controller = hass.data.get(DOMAIN, {}).get("controller")
        if not controller:
            return self.json_message("Peak Guard niet geïnitialiseerd", status_code=503)
        controller.trigger_wakeup()
        return self.json({"status": "ok", "message": "force check getriggerd"})


class PeakGuardEvLogView(HomeAssistantView):
    """REST endpoint om de dagelijkse Tesla API JSONL-log te raadplegen."""

    url = "/api/peak_guard/ev_log"
    name = "peak_guard:ev_log"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        logger = hass.data.get(DOMAIN, {}).get("ev_api_logger")
        if not logger:
            return self.json({
                "entries": [],
                "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            })
        date_str = request.query.get("date")
        entries = await logger.read_entries(date_str)
        return self.json({
            "entries": entries,
            "date": date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        })


class PeakGuardEventsView(HomeAssistantView):
    """REST endpoint voor het event-archief: alle events van één maand.

    GET ?month=YYYY-MM (standaard de lopende maand). Antwoord: month,
    current, final, late, months (beschikbare maanden, nieuwste eerst),
    totals, maandpiek, peak[], solar[] (nieuwste eerst). Piek-events van de
    lopende maand krijgen hun actuele waarden uit de tracker.
    """

    url = "/api/peak_guard/events"
    name = "peak_guard:events"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        data = hass.data.get(DOMAIN, {})
        archive = data.get("event_archive")
        if archive is None or archive.current_month is None:
            return self.json_message("Event-archief niet beschikbaar", status_code=503)
        current = archive.current_month
        month_q = request.query.get("month")
        if month_q:
            try:
                year_s, month_s = month_q.split("-")
                year, month = int(year_s), int(month_s)
                if not 1 <= month <= 12:
                    raise ValueError
            except ValueError:
                return self.json_message("'month' moet YYYY-MM zijn", status_code=400)
        else:
            year, month = current
        live = (year, month) == current
        controller = data.get("controller")
        shared = data.get("shared")
        result = await archive.async_month(
            year, month,
            peak_tracker=controller.peak_tracker if live and controller else None,
            totals=shared.month_totals() if live and shared else None,
            maandpiek=shared.month_peak_info() if live and shared else None,
        ) or {"year": year, "month": month, "final": False, "late": False,
              "totals": None, "maandpiek": None, "peak": [], "solar": []}
        for rec in result.get("peak", []):
            rec.pop("avoid_quarters", None)   # intern, enkel voor de herberekening
        result["month"] = f"{year:04d}-{month:02d}"
        result["current"] = live
        result["months"] = await archive.async_months()
        return self.json(result)


class PeakGuardEvCommandView(HomeAssistantView):
    """REST endpoint voor de knoppen van een EV-lader op 'Manueel' in het paneel:
    start, stop en laadstroom gaan via Peak Guard (gelogd, geteld in het
    API-budget, guard bijgewerkt) in plaats van rechtstreeks naar HA."""

    url = "/api/peak_guard/ev_command"
    name = "peak_guard:ev_command"
    requires_auth = True

    async def post(self, request):
        hass = request.app["hass"]
        controller = hass.data.get(DOMAIN, {}).get("controller")
        if not controller:
            return self.json_message("Peak Guard niet geïnitialiseerd", status_code=503)
        try:
            data = await request.json()
        except Exception:
            return self.json_message("Ongeldige JSON", status_code=400)
        if not isinstance(data, dict):
            return self.json_message("Ongeldige JSON", status_code=400)
        command = data.get("command")
        if command not in ("turn_on", "turn_off", "set_current"):
            return self.json_message(
                "Ongeldig commando: gebruik 'turn_on', 'turn_off' of 'set_current'",
                status_code=400,
            )
        value = data.get("value")
        if command == "set_current":
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = None
            if value is None or not math.isfinite(value):
                return self.json_message("'value' moet een getal zijn (A)", status_code=400)
        try:
            await controller.async_ev_command(
                data.get("type", "peak"), str(data.get("device_id", "")), command, value,
            )
        except KeyError:
            return self.json_message("EV-lader niet gevonden", status_code=404)
        except PermissionError:
            return self.json_message(
                "Zet de lader eerst op 'Manueel' om hem zelf te bedienen", status_code=409
            )
        except ValueError as err:
            return self.json_message(str(err), status_code=400)
        except HomeAssistantError as err:
            return self.json_message(f"Commando mislukt: {err}", status_code=409)
        return self.json({"status": "ok"})


class PeakGuardSimulateView(HomeAssistantView):
    """REST endpoint voor simulatiemodus: injecteer een kunstmatige verbruikswaarde."""

    url = "/api/peak_guard/simulate"
    name = "peak_guard:simulate"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        controller = hass.data.get(DOMAIN, {}).get("controller")
        if not controller:
            return self.json_message("Peak Guard niet geïnitialiseerd", status_code=503)
        return self.json({
            "active":        controller.simulation_active,
            "consumption_w": controller.simulation_consumption,
        })

    async def post(self, request):
        hass = request.app["hass"]
        controller = hass.data.get(DOMAIN, {}).get("controller")
        if not controller:
            return self.json_message("Peak Guard niet geïnitialiseerd", status_code=503)
        try:
            data = await request.json()
        except Exception:
            return self.json_message("Ongeldige JSON", status_code=400)

        consumption_w = data.get("consumption_w")
        if consumption_w is not None:
            try:
                consumption_w = float(consumption_w)
            except (TypeError, ValueError):
                return self.json_message(
                    "'consumption_w' moet een getal zijn (W), of null om simulatie uit te zetten",
                    status_code=400,
                )
        controller.set_simulation(consumption_w)
        return self.json({
            "status":        "ok",
            "active":        controller.simulation_active,
            "consumption_w": controller.simulation_consumption,
        })


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stel Peak Guard in vanuit een config entry."""
    # Merge entry.data (initial config) with entry.options (changeable via "Configureren").
    # entry.options wins on conflict so users can override defaults without re-adding.
    controller = PeakGuardController(hass, {**entry.data, **entry.options})
    await controller.async_load()
    # Versie uit manifest.json (zonder HACS toont HA ze nergens anders).
    try:
        controller.version = str((await async_get_integration(hass, DOMAIN)).version or "")
    except Exception:  # noqa: BLE001 — versie is enkel informatief
        _LOGGER.debug("Peak Guard: versie niet gevonden", exc_info=True)

    # Sla alles op onder DOMAIN als dict zodat meerdere objecten
    # (controller + toekomstige uitbreiding) naast elkaar kunnen leven
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["controller"] = controller

    # Tesla API JSONL logger
    ev_api_logger = EVApiLogger(hass)
    controller._ev_guard_decider.set_logger(ev_api_logger)
    hass.data[DOMAIN]["ev_api_logger"] = ev_api_logger

    # Dagelijks EV-API-budget (vangnet tegen accountquotum-uitputting)
    ev_call_budget = EVDailyCallBudget(hass)
    await ev_call_budget.async_load()
    controller._ev_guard_decider.set_daily_budget(ev_call_budget)
    hass.data[DOMAIN]["ev_call_budget"] = ev_call_budget

    # REST API
    hass.http.register_view(PeakGuardCascadeView())
    hass.http.register_view(PeakGuardForceCheckView())
    hass.http.register_view(PeakGuardSimulateView())
    hass.http.register_view(PeakGuardEvLogView())
    hass.http.register_view(PeakGuardEventsView())
    hass.http.register_view(PeakGuardEvCommandView())

    # Frontend panel (eenmalig)
    if not hass.data.get(_PANEL_REGISTERED_KEY):
        frontend_path = os.path.join(os.path.dirname(__file__), "frontend")
        static_url = "/peak_guard_static"
        await hass.http.async_register_static_paths([
            StaticPathConfig(static_url, frontend_path, cache_headers=False)
        ])
        await async_register_panel(
            hass,
            webcomponent_name="peak-guard-panel",
            frontend_url_path=PANEL_URL,
            sidebar_title=PANEL_TITLE,
            sidebar_icon=PANEL_ICON,
            module_url=f"{static_url}/peak_guard_panel.js",
            embed_iframe=False,
            require_admin=False,
        )
        hass.data[_PANEL_REGISTERED_KEY] = True

    await controller.start_monitoring()

    # Registreer service: peak_guard.get_dashboard_yaml
    async def _handle_get_dashboard_yaml(call):
        from .dashboard_yaml import COMPACT_CARD_YAML
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "Peak Guard -- Dashboard card YAML",
                "message": (
                    "Voeg toe via Dashboard > Bewerken > + Kaart > Handmatig:\n\n"
                    "```yaml\n" + COMPACT_CARD_YAML + "\n```"
                ),
                "notification_id": "peak_guard_dashboard_yaml",
            },
        )

    hass.services.async_register(
        DOMAIN, "get_dashboard_yaml", _handle_get_dashboard_yaml
    )

    # Laad sensor-platform (sensor.py)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Opties ("Configureren") meteen toepassen: alle deciders delen dezelfde
    # config-dict, dus bijwerken volstaat (geen herladen nodig).
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Versie op de apparaatpagina's (sw_version) van alle Peak Guard-apparaten.
    if controller.version:
        dev_reg = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            if device.sw_version != controller.version:
                dev_reg.async_update_device(device.id, sw_version=controller.version)

    _LOGGER.info("Peak Guard succesvol geladen")
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Opties gewijzigd: werk de gedeelde config van de controller bij."""
    controller = hass.data.get(DOMAIN, {}).get("controller")
    if controller is None:
        return
    controller.config.update({**entry.data, **entry.options})
    _LOGGER.info("Peak Guard: opties bijgewerkt zonder herladen")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Verwijder Peak Guard."""
    # Stop de minuut-timer van SharedCapacityState voor unload van de platforms
    shared = hass.data.get(DOMAIN, {}).get("shared")
    if shared:
        shared.stop()

    # Unload sensor- en button-platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    controller = hass.data[DOMAIN].pop("controller", None)
    if controller:
        await controller.stop_monitoring()

    hass.data.get(DOMAIN, {}).pop("ev_api_logger", None)
    hass.data.get(DOMAIN, {}).pop("ev_call_budget", None)
    hass.data.get(DOMAIN, {}).pop("event_archive", None)
    hass.data.pop(_PANEL_REGISTERED_KEY, None)
    hass.services.async_remove(DOMAIN, "get_dashboard_yaml")
    frontend.async_remove_panel(hass, PANEL_URL)
    return unload_ok
