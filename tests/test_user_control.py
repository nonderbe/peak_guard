"""
Peak Guard — tests/test_user_control.py

v1.9.16, veldlog 2026-12-02: de gebruiker herstartte de Tesla in de app nadat
Peak Guard hem gestopt had. Peak Guard bleef hem als "al gestopt door Peak
Guard" zien en schakelde hem bij een piek nooit meer af.

- ChargerView.restarted_after_pg_stop / EVGuard.sync_user_control: een
  melding van na de eigen stop die zegt dat de wagen laadt, maakt de stop ongedaan.
- Manuele bediening (alle kopieën op 'Manueel'): Peak Guard vergeet zijn eigen
  stop en stroom, zodat hij bij 'Automatisch' vertrekt van de echte toestand.
- EVGuard.manual_command: de knoppen in het paneel lopen via Peak Guard.
- Verklaringen (holds) voor elke overgeslagen wagen in het piekpad.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.peak_guard.deciders.ev_guard import EVGuard
from custom_components.peak_guard.models import EVChargerDevice, EVState
from tests.conftest import MockHass, MockPeakTracker, MockSolarTracker

T0 = datetime(2026, 12, 2, 22, 43, 10, tzinfo=timezone.utc)   # stop door Peak Guard
SW = "switch.tesla_charge"
CUR = "number.tesla_current"
CS = "sensor.tesla_charging"


def _ev(device_id: str = "ev", manual: bool = False) -> EVChargerDevice:
    return EVChargerDevice(
        id=device_id, name="Tesla", entity_id=SW, priority=1,
        action_type="ev_charger", switch_entity=SW, current_entity=CUR,
        phases=1, min_value=5, max_value=8, charge_state_sensor=CS,
        manual_override=manual,
    )


def _stopped_by_pg(sw_state="off", sw_changed=T0, cs="charging",
                   cs_changed=T0 - timedelta(seconds=13), cs_reported=None):
    """Zoals om 23:43:10: Peak Guard stopte de wagen, laadstatus nog van ervoor."""
    hass = MockHass()
    ev = EVGuard(hass, {}, [])
    dev = _ev()
    g = ev.guard_for(dev)
    g.last_switch_state = False
    g.turned_off_by_pg = True
    g.turned_off_at = T0
    g.last_sent_amps = 5.0
    g.state = EVState.IDLE
    hass.states.set(SW, sw_state, reported=sw_changed, changed=sw_changed)
    hass.states.set(CUR, "5")
    hass.states.set(CS, cs, reported=cs_reported or cs_changed, changed=cs_changed)
    return hass, ev, dev, g


async def _peak(ev, dev, excess, now):
    return await ev.apply_action(dev, excess, {}, "peak", MockPeakTracker(), MockSolarTracker(), now=now)


# ── herstart na de eigen stop ──────────────────────────────────────────── #

def test_switch_on_after_stop_is_a_restart():
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(minutes=9))
    now = T0 + timedelta(minutes=10)
    assert ev.view(dev).restarted_after_pg_stop(now)
    ev.sync_user_control([dev], now)
    assert g.last_switch_state is None
    assert g.turned_off_by_pg is False
    assert ev.hold_for(dev.id)["code"] == "manual_restart"
    assert any("laadt weer na een stop" in w["message"] for w in ev.status_dict()["warnings"])


async def test_restarted_car_at_minimum_is_turned_off_by_peak():
    """Het veldgeval: herstart op 5 A (= minimum), piek → turn_off, niet 'al gestopt'."""
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(minutes=9))
    now = T0 + timedelta(minutes=10)
    ev.sync_user_control([dev], now)
    left = await _peak(ev, dev, 500.0, now)
    assert hass.services.has_call("turn_off")
    assert left == pytest.approx(500.0 - 5 * 230)
    assert g.last_switch_state is False and g.turned_off_by_pg is True


async def test_without_sync_the_restart_is_skipped_with_an_explanation():
    """Zonder sync (oud gedrag): overgeslagen — nu met verklaring in het paneel."""
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(minutes=9))
    now = T0 + timedelta(minutes=10)
    left = await _peak(ev, dev, 500.0, now)
    assert left == 500.0
    assert not hass.services.calls
    hold = ev.hold_for(dev.id)
    assert hold["code"] == "peak_already_stopped"
    assert "stopte deze wagen zelf" in hold["text"]


def test_no_restart_in_the_first_minutes_after_the_stop():
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(seconds=30))
    now = T0 + timedelta(seconds=60)
    assert not ev.view(dev).restarted_after_pg_stop(now)
    ev.sync_user_control([dev], now)
    assert g.last_switch_state is False


def test_stale_charging_from_before_the_stop_is_no_restart():
    hass, ev, dev, g = _stopped_by_pg(cs_reported=T0 + timedelta(seconds=30))
    now = T0 + timedelta(minutes=10)
    assert not ev.view(dev).restarted_after_pg_stop(now)
    ev.sync_user_control([dev], now)
    assert g.last_switch_state is False and g.turned_off_by_pg is True


def test_charging_changed_after_the_stop_is_a_restart():
    hass, ev, dev, g = _stopped_by_pg(cs_changed=T0 + timedelta(minutes=8))
    assert ev.view(dev).restarted_after_pg_stop(T0 + timedelta(minutes=10))


def test_fresh_report_of_charging_after_the_stop_is_a_restart():
    hass, ev, dev, g = _stopped_by_pg(cs_reported=T0 + timedelta(minutes=9))
    assert ev.view(dev).restarted_after_pg_stop(T0 + timedelta(minutes=10))


def test_stopped_report_after_the_stop_is_no_restart():
    hass, ev, dev, g = _stopped_by_pg(cs="stopped", cs_changed=T0 + timedelta(minutes=8))
    assert not ev.view(dev).restarted_after_pg_stop(T0 + timedelta(minutes=10))


def test_own_restart_is_not_reported_again():
    """Startte Peak Guard hem zelf opnieuw, dan is er geen eigen stop meer."""
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(minutes=9))
    g.last_switch_state = True
    ev.sync_user_control([dev], T0 + timedelta(minutes=10))
    assert ev.hold_for(dev.id) is None


# ── manuele bediening ──────────────────────────────────────────────────── #

def test_manual_mode_forgets_own_stop_and_current():
    hass, ev, dev, g = _stopped_by_pg()
    g.last_current_update = T0
    ev.memory.charge_started[SW] = T0
    peak, inject = _ev("ev", manual=True), _ev("ev", manual=True)
    ev.sync_user_control([peak, inject], T0 + timedelta(minutes=1))
    assert g.last_switch_state is None
    assert g.turned_off_by_pg is False
    assert g.last_sent_amps is None and g.last_current_update is None
    # Feiten over de wagen (start, bevestiging) blijven: een start via de
    # paneelknop telt zo ook na 'Automatisch' nog (review v1.9.16).
    assert ev.memory.charge_started[SW] == T0


def test_one_automatic_copy_keeps_the_memory():
    hass, ev, dev, g = _stopped_by_pg()
    ev.sync_user_control([_ev("ev", manual=True), _ev("ev")], T0 + timedelta(minutes=1))
    assert g.last_switch_state is False and g.turned_off_by_pg is True
    assert g.last_sent_amps == 5.0


async def test_back_to_automatic_sheds_a_manual_charge():
    """Manueel gestart tijdens 'Manueel', terug op 'Automatisch': piek stopt hem."""
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(seconds=30))
    ev.sync_user_control([_ev(manual=True)], T0 + timedelta(minutes=1))
    now = T0 + timedelta(minutes=2)
    ev.sync_user_control([dev], now)
    await _peak(ev, dev, 500.0, now)
    assert hass.services.has_call("turn_off")


# ── knoppen in het paneel ──────────────────────────────────────────────── #

async def test_manual_turn_on_goes_through_peak_guard():
    hass, ev, dev, g = _stopped_by_pg()
    now = T0 + timedelta(minutes=1)
    await ev.manual_command(dev, "turn_on", now=now)
    assert hass.services.calls_for("turn_on")
    assert g.last_switch_state is None and g.turned_off_by_pg is False
    assert g.turned_on_at == now and g.state == EVState.CHARGING
    assert ev.memory.charge_started.get(SW) is not None
    assert ev.rate_limiter.calls_in_window == 1


async def test_manual_turn_on_refused_is_charging_counts_as_charging():
    hass, ev, dev, g = _stopped_by_pg(cs="stopped")
    hass.services._raise_on.add("turn_on")
    hass.services.error_message = "Command was unsuccessful: is_charging"
    await ev.manual_command(dev, "turn_on", now=T0 + timedelta(minutes=1))
    assert ev.is_charging(dev)
    assert g.last_switch_state is None


async def test_manual_turn_on_other_error_is_raised():
    hass, ev, dev, g = _stopped_by_pg()
    hass.services._raise_on.add("turn_on")
    with pytest.raises(HomeAssistantError):
        await ev.manual_command(dev, "turn_on", now=T0 + timedelta(minutes=1))


async def test_manual_turn_off_is_not_a_peak_stop():
    hass, ev, dev, g = _stopped_by_pg(sw_state="on")
    g.last_switch_state = True
    g.turned_off_by_pg = False
    await ev.manual_command(dev, "turn_off", now=T0 + timedelta(minutes=1))
    assert hass.services.calls_for("turn_off")
    assert g.last_switch_state is None and g.turned_off_by_pg is False
    assert ev.min_off_remaining_s(dev, T0 + timedelta(minutes=2)) == 0.0


async def test_manual_set_current_is_clamped_and_remembered():
    hass, ev, dev, g = _stopped_by_pg()
    now = T0 + timedelta(minutes=1)
    await ev.manual_command(dev, "set_current", 12, now=now)
    assert hass.services.calls_for("set_value")[0]["data"]["value"] == 8.0
    assert g.last_sent_amps == 8.0 and g.last_current_update == now


async def test_unknown_manual_command_is_refused():
    hass, ev, dev, g = _stopped_by_pg()
    with pytest.raises(ValueError):
        await ev.manual_command(dev, "wake", now=T0)
    assert not hass.services.calls


# ── verklaringen in het piekpad ────────────────────────────────────────── #

async def test_hold_when_the_switch_reads_off():
    hass, ev, dev, g = _stopped_by_pg()
    g.last_switch_state = None
    g.turned_off_by_pg = False
    await _peak(ev, dev, 500.0, T0 + timedelta(minutes=10))
    hold = ev.hold_for(dev.id)
    assert hold["code"] == "peak_not_on" and "'off'" in hold["text"]


async def test_hold_when_the_charge_state_says_not_charging():
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", cs="complete")
    g.last_switch_state = None
    g.turned_off_by_pg = False
    await _peak(ev, dev, 500.0, T0 + timedelta(minutes=10))
    assert ev.hold_for(dev.id)["code"] == "peak_not_charging"


async def test_hold_on_update_interval():
    hass, ev, dev, g = _stopped_by_pg(sw_state="on")
    hass.states.set(CUR, "8")
    g.last_switch_state = True
    g.turned_off_by_pg = False
    now = T0 + timedelta(minutes=10)
    g.last_current_update = now - timedelta(seconds=5)
    await _peak(ev, dev, 500.0, now)
    assert not hass.services.calls
    assert ev.hold_for(dev.id)["code"] == "update_interval"


# ── kwartierbudget in de status ────────────────────────────────────────── #

def test_budget_status_for_the_panel():
    from types import SimpleNamespace
    from custom_components.peak_guard.deciders.peak_decider import PeakDecider
    from custom_components.peak_guard.quarter_budget import PeakBudget

    fake = SimpleNamespace(_budget_cache=None)
    assert PeakDecider.budget_status(fake) is None
    b = PeakBudget(limit_w=3032.0, allowed_w=4548.4, shed_power_w=3600.0,
                   restore_power_w=3700.0, avg_w=None, on_budget=True)
    fake._budget_cache = ((T0, 3600.0, 3132.0, 100.0), b)
    assert PeakDecider.budget_status(fake) == {
        "ts": T0.isoformat(), "limit_w": 3032, "allowed_w": 4548,
        "avg_w": None, "on_budget": True,
    }



# ── review v1.9.16 ─────────────────────────────────────────────────────── #

async def test_restart_with_switch_still_off_is_turned_off_by_peak():
    """Het veldgeval: de schakelaar toont nog Peak Guards eigen 'off', de poll
    meldt 'charging' na de stop → de piek-cascade stopt de wagen."""
    hass, ev, dev, g = _stopped_by_pg(cs_changed=T0 + timedelta(minutes=9))
    now = T0 + timedelta(minutes=10)
    ev.sync_user_control([dev], now)
    assert g.restarted_outside_pg
    left = await _peak(ev, dev, 500.0, now)
    assert hass.services.has_call("turn_off")
    assert left == pytest.approx(500.0 - 5 * 230)
    assert not g.restarted_outside_pg


async def test_restart_flag_clears_when_the_car_stops_charging():
    hass, ev, dev, g = _stopped_by_pg(cs_changed=T0 + timedelta(minutes=9))
    ev.sync_user_control([dev], T0 + timedelta(minutes=10))
    hass.states.set(CS, "stopped", changed=T0 + timedelta(minutes=12))
    left = await _peak(ev, dev, 500.0, T0 + timedelta(minutes=13))
    assert left == 500.0 and not hass.services.calls
    assert not g.restarted_outside_pg


@pytest.mark.parametrize("cs", ["stopped", "complete", "disconnected"])
def test_switch_on_without_charging_is_no_restart(cs):
    """Een Tesla-schakelaar kan 'on' gaan zonder te laden (vol, uitgeplugd)."""
    hass, ev, dev, g = _stopped_by_pg(
        sw_state="on", sw_changed=T0 + timedelta(minutes=9),
        cs=cs, cs_changed=T0 + timedelta(minutes=9),
    )
    now = T0 + timedelta(minutes=10)
    assert not ev.view(dev).restarted_after_pg_stop(now)
    ev.sync_user_control([dev], now)
    assert g.last_switch_state is False and g.turned_off_by_pg is True


def test_switch_on_without_charge_state_sensor_is_a_restart():
    hass, ev, dev, g = _stopped_by_pg(sw_state="on", sw_changed=T0 + timedelta(minutes=9))
    dev.charge_state_sensor = None
    assert ev.view(dev).restarted_after_pg_stop(T0 + timedelta(minutes=10))


async def test_blocked_manual_command_leaves_the_guard_alone():
    from custom_components.peak_guard.deciders.ev_guard import EVCallBlocked
    hass, ev, dev, g = _stopped_by_pg()
    for _ in range(ev.rate_limiter.remaining):
        ev.rate_limiter.record()
    with pytest.raises(EVCallBlocked):
        await ev.manual_command(dev, "turn_on", now=T0 + timedelta(minutes=1))
    assert not hass.services.calls
    assert g.last_switch_state is False and g.turned_off_by_pg is True


async def test_same_current_not_resent_while_the_sensor_says_nothing_new():
    """Zonder hysteresis: geen set_value elke 20 s zolang de stroom-entity
    na de eigen set_value nog niets nieuws meldde."""
    hass, ev, dev, g = _stopped_by_pg(sw_state="on")
    g.last_switch_state = True
    g.turned_off_by_pg = False
    now = T0 + timedelta(minutes=10)
    hass.states.set(CUR, "8", reported=now - timedelta(minutes=1))
    g.last_sent_amps = 5.0
    g.last_current_update = now - timedelta(seconds=30)
    left = await _peak(ev, dev, 500.0, now)
    assert not hass.services.calls
    assert left == pytest.approx(500.0 - 3 * 230)
    # De entity meldt na de eigen set_value nog steeds 8 A: wel opnieuw.
    hass.states.set(CUR, "8", reported=now - timedelta(seconds=10))
    await _peak(ev, dev, 500.0, now)
    assert hass.services.calls_for("set_value")[0]["data"]["value"] == 5.0


async def test_run_tick_sheds_a_car_restarted_after_a_peak_stop():
    """Door dispatch.run_tick: piek- en inject-kopie, geen schema."""
    from tests.test_schedule import CHG, CUR as S_CUR, SW as S_SW, build, tesla
    b = build([], peak_w=3132.0)
    g = b.ev.guard_for(tesla())
    g.last_switch_state = False
    g.turned_off_by_pg = True
    g.turned_off_at = T0
    b.hass.states.set(S_SW, "off", reported=T0, changed=T0)
    b.hass.states.set(S_CUR, "6")
    b.hass.states.set(CHG, "charging", changed=T0 + timedelta(minutes=9))
    await b.tick(4000.0, T0 + timedelta(minutes=10))
    assert [c["service"] for c in b.calls][:1] == ["turn_off"]


# ── review v1.9.16, ronde 2 ────────────────────────────────────────────── #

async def test_any_own_stop_ends_the_restart_flag():
    """Stop door het schema (of solar, kabel, paneel) na een herstart: de nog
    verouderde 'charging' mag de gestopte wagen niet als 'aan' laten tellen
    (review ronde 2: anders turn_off + set_value naar de gestopte wagen)."""
    hass, ev, dev, g = _stopped_by_pg(cs_changed=T0 + timedelta(minutes=9))
    ev.sync_user_control([dev], T0 + timedelta(minutes=10))
    assert g.restarted_outside_pg
    hass.states.set(SW, "on", changed=T0 + timedelta(minutes=10))
    assert await ev.schedule_stop(dev, T0 + timedelta(minutes=11), "test")
    assert hass.services.has_call("turn_off")
    assert not g.restarted_outside_pg
    hass.services.calls.clear()
    left = await _peak(ev, dev, 500.0, T0 + timedelta(minutes=12))
    assert left == 500.0 and not hass.services.calls


def test_manual_mode_clears_the_restart_flag():
    hass, ev, dev, g = _stopped_by_pg(cs_changed=T0 + timedelta(minutes=9))
    ev.sync_user_control([dev], T0 + timedelta(minutes=10))
    ev.sync_user_control([_ev(manual=True)], T0 + timedelta(minutes=11))
    assert not g.restarted_outside_pg
