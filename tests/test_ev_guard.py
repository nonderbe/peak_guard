"""
Peak Guard — tests/test_ev_guard.py

26 scenario-tests voor de EV-lader state machine, rate-limiting en debounce.
Alle tests werken zonder echte Home Assistant-installatie via stub-modules
die in conftest.py geladen worden.

Categorieën:
  1. EVRateLimiter          (3 tests)
  2. _surplus_floor         (4 tests)
  3. Kabel/status/locatie   (5 tests)
  4. apply_action — piek    (4 tests)
  5. apply_action — solar   (7 tests)
  6. throttle_down_solar    (3 tests)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.peak_guard.models import (
    BaseCascadeDevice,
    DeviceSnapshot,
    EVChargerDevice,
    EVDeviceGuard,
    EVRateLimiter,
    EVState,
    EV_DEBOUNCE_STABLE_S,
    EV_MIN_OFF_DURATION_S,
    EV_MIN_UPDATE_INTERVAL_S,
    EV_HYSTERESIS_AMPS,
    EV_RATE_LIMIT_MAX_CALLS,
    EV_RATE_LIMIT_RESERVE,
    EV_VOLTS_1PHASE,
    from_dict as cascade_from_dict,
)
from custom_components.peak_guard.deciders.ev_guard import EVCallBlocked, EVGuard
from custom_components.peak_guard.ev_call_budget import EVDailyCallBudget
from tests.conftest import (
    HomeAssistantError,
    MockHass,
    MockPeakTracker,
    MockSolarTracker,
    make_ev_budget,
    make_surplus_history,
)


# ═══════════════════════════════════════════════════════════════════════════ #
#  1. EVRateLimiter                                                           #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestEVRateLimiter:
    def test_allows_when_under_limit(self):
        rl = EVRateLimiter(max_calls=3, window_s=60)
        for _ in range(3):
            assert rl.is_allowed()
            rl.record()
        assert not rl.is_allowed()

    def test_blocks_at_limit(self):
        rl = EVRateLimiter(max_calls=2, window_s=600)
        rl.record()
        rl.record()
        assert rl.calls_in_window == 2
        assert not rl.is_allowed()

    def test_old_calls_expire_from_window(self):
        rl = EVRateLimiter(max_calls=1, window_s=60)
        old_ts = datetime.now(timezone.utc) - timedelta(seconds=61)
        rl.record(now=old_ts)
        # Oude call zit buiten het venster → limiet is vrij
        assert rl.is_allowed()
        assert rl.calls_in_window == 0


# ═══════════════════════════════════════════════════════════════════════════ #
#  1b. EVDailyCallBudget                                                    #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestEVDailyCallBudget:
    def test_allows_when_under_cap(self):
        budget = make_ev_budget(MockHass(), max_calls=3)
        assert budget.is_allowed()
        budget.record()
        budget.record()
        assert budget.is_allowed()
        assert budget.calls_today == 2
        assert budget.remaining == 1

    def test_blocks_at_cap(self):
        budget = make_ev_budget(MockHass(), max_calls=2)
        budget.record()
        budget.record()
        assert not budget.is_allowed()
        assert budget.remaining == 0

    def test_new_day_resets_counter(self):
        """
        Dagwissel reset de teller — bewust dagelijks i.p.v. maandelijks, zodat
        een storing op één dag zich niet doorheen de rest van de maand
        voortsleept: de volgende dag is er weer een vol dagbudget.
        """
        budget = make_ev_budget(MockHass(), max_calls=2)
        budget.record()
        budget.record()
        assert not budget.is_allowed()
        budget._day = "2000-01-01"  # simuleer een voorbije dag
        assert budget.is_allowed(), "Nieuwe dag moet de teller resetten"
        assert budget.calls_today == 0


# ═══════════════════════════════════════════════════════════════════════════ #
#  2. _surplus_floor                                                          #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestSurplusFloor:
    def setup_method(self):
        self.hass = MockHass()
        self.guard_obj = EVGuard(hass=self.hass, config={}, iteration_actions=[])
        self.dg = EVDeviceGuard()

    def test_single_sample_not_ready(self):
        now = datetime.now(timezone.utc)
        ready, floor = self.guard_obj._surplus_floor(self.dg, 5000.0, now)
        assert not ready
        assert floor == 0.0

    def test_short_span_not_ready(self):
        """Tijdspanne < EV_DEBOUNCE_STABLE_S → nog niet stabiel."""
        t0 = datetime.now(timezone.utc) - timedelta(seconds=5)
        self.guard_obj._surplus_floor(self.dg, 4000.0, t0)
        now = datetime.now(timezone.utc)
        ready, floor = self.guard_obj._surplus_floor(self.dg, 4500.0, now)
        assert not ready, "Tijdspanne < 20 s moet nog niet stabiel zijn"

    def test_ready_after_sufficient_span(self):
        """Na tijdspanne ≥ EV_DEBOUNCE_STABLE_S met alle positieve waarden → klaar."""
        t0 = datetime.now(timezone.utc) - timedelta(seconds=25)
        values = [4000.0, 4200.0, 4400.0, 4600.0, 4800.0]
        for i, v in enumerate(values):
            ts = t0 + timedelta(seconds=i * 5)
            self.guard_obj._surplus_floor(self.dg, v, ts)
        now = t0 + timedelta(seconds=25)
        ready, floor = self.guard_obj._surplus_floor(self.dg, 5000.0, now)
        assert ready
        assert floor > 0
        # 10e-percentiel van gesorteerde waarden (incl. toegevoegde 5000W)
        all_vals = sorted(values + [5000.0])
        expected_idx = max(0, int(len(all_vals) * 10 / 100))
        assert floor == pytest.approx(all_vals[expected_idx])

    def test_negative_value_in_history_blocks_start(self):
        """Als surplus ooit ≤ 0 W was, mag EV nog niet starten."""
        t0 = datetime.now(timezone.utc) - timedelta(seconds=25)
        for i in range(5):
            ts = t0 + timedelta(seconds=i * 5)
            surplus = -200.0 if i == 2 else 4000.0   # één negatief sample
            self.guard_obj._surplus_floor(self.dg, surplus, ts)
        now = t0 + timedelta(seconds=25)
        ready, floor = self.guard_obj._surplus_floor(self.dg, 4000.0, now)
        assert not ready, "Negatief sample in history moet start blokkeren"


# ═══════════════════════════════════════════════════════════════════════════ #
#  3. Kabel / verbindingsstatus / locatie                                     #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestHelpers:
    def setup_method(self):
        self.hass = MockHass()
        self.guard_obj = EVGuard(hass=self.hass, config={}, iteration_actions=[])

    def _device(self, **kwargs) -> BaseCascadeDevice:
        base = {"id": "ev1", "name": "Tesla", "entity_id": "switch.ev",
                "priority": 1, "action_type": "ev_charger"}
        base.update(kwargs)
        return cascade_from_dict(base)

    def test_cable_connected_no_entity_assumes_connected(self):
        """Zonder geconfigureerde kabelentity → aannemen dat kabel aangesloten is."""
        dev = self._device(ev_cable_entity=None)
        assert self.guard_obj.cable_connected(dev) is True

    def test_cable_connected_truthy_tesla_states(self):
        """Tesla-specifieke kabelstates (charging, stopped, nopower, …) → verbonden."""
        truthy = ["connected", "charging", "stopped", "nopower", "starting",
                  "complete", "fully_charged", "pending", "on", "1"]
        dev = self._device(ev_cable_entity="sensor.cable")
        for state in truthy:
            self.hass.states.set("sensor.cable", state)
            assert self.guard_obj.cable_connected(dev), f"State '{state}' zou verbonden moeten zijn"

    def test_cable_not_connected_for_false_states(self):
        """Niet-truthy states → kabel niet aangesloten."""
        false_states = ["disconnected", "not_connected", "off", "0", "false"]
        dev = self._device(ev_cable_entity="sensor.cable")
        for state in false_states:
            self.hass.states.set("sensor.cable", state)
            assert not self.guard_obj.cable_connected(dev), f"State '{state}' zou niet verbonden moeten zijn"

    def test_is_connected_unavailable_with_wake_button_means_sleeping(self):
        """Status 'unavailable' + wake_button geconfigureerd → auto slaapt (False)."""
        dev = self._device(
            ev_status_sensor="binary_sensor.tesla_status",
            ev_wake_button="button.tesla_wake",
        )
        self.hass.states.set("binary_sensor.tesla_status", "unavailable")
        assert self.guard_obj.is_connected(dev) is False

    def test_is_home_returns_false_for_not_home(self):
        """device_tracker-state 'not_home' → EV is niet thuis."""
        dev = self._device(ev_location_tracker="device_tracker.tesla")
        self.hass.states.set("device_tracker.tesla", "not_home")
        assert self.guard_obj.is_home(dev) is False

    def test_is_home_returns_true_for_unknown_tracker(self):
        """
        device_tracker nooit bekende staat (altijd 'unknown') → NIET blokkeren.
        Regressiontest voor bug waarbij Tesla-integratie 'unknown' meldt terwijl
        de auto thuis staat en laadt — zonder guard, dus last_known_home=None.
        """
        dev = self._device(ev_location_tracker="device_tracker.tesla")
        for state in ("unknown", "unavailable", ""):
            self.hass.states.set("device_tracker.tesla", state)
            assert self.guard_obj.is_home(dev) is True, (
                f"State '{state}' mag NIET blokkeren als locatie nooit bekend was"
            )

    def test_is_home_tracks_last_known_location_in_guard(self):
        """is_home() met bekende staat slaat last_known_home op in de guard."""
        dev = self._device(ev_location_tracker="device_tracker.tesla")
        guard = self.guard_obj.get_guard(dev.id)

        self.hass.states.set("device_tracker.tesla", "home")
        assert self.guard_obj.is_home(dev, guard) is True
        assert guard.last_known_home is True

        self.hass.states.set("device_tracker.tesla", "not_home")
        assert self.guard_obj.is_home(dev, guard) is False
        assert guard.last_known_home is False

    def test_is_home_unknown_falls_back_to_last_known_not_home(self):
        """
        Vakantie-scenario: auto was 'not_home', API slaapt → locatie wordt 'unknown'.
        is_home() moet terugvallen op last_known_home=False (niet thuis).
        Voorkomt dat PG de auto op vakantie probeert te sturen.
        """
        dev = self._device(ev_location_tracker="device_tracker.tesla")
        guard = self.guard_obj.get_guard(dev.id)

        self.hass.states.set("device_tracker.tesla", "not_home")
        self.guard_obj.is_home(dev, guard)
        assert guard.last_known_home is False

        # API slaapt: locatie wordt 'unknown'
        self.hass.states.set("device_tracker.tesla", "unknown")
        assert self.guard_obj.is_home(dev, guard) is False, (
            "Auto was 'not_home' vóór 'unknown' → vakantie → NIET thuis"
        )

    def test_is_home_unknown_falls_back_to_last_known_home(self):
        """
        Auto thuis slapend: locatie was 'home', API slaapt → 'unknown'.
        is_home() moet terugvallen op last_known_home=True (wel thuis).
        """
        dev = self._device(ev_location_tracker="device_tracker.tesla")
        guard = self.guard_obj.get_guard(dev.id)

        self.hass.states.set("device_tracker.tesla", "home")
        self.guard_obj.is_home(dev, guard)
        assert guard.last_known_home is True

        self.hass.states.set("device_tracker.tesla", "unknown")
        assert self.guard_obj.is_home(dev, guard) is True, (
            "Auto was 'home' vóór 'unknown' → thuis slapend → WEL thuis"
        )


# ═══════════════════════════════════════════════════════════════════════════ #
#  4. apply_action — piekbeperking                                             #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestApplyActionPeak:
    @pytest.fixture(autouse=True)
    def setup(self, hass, ev_device, peak_tracker, solar_tracker):
        self.hass = hass
        self.device = ev_device
        self.pt = peak_tracker
        self.st = solar_tracker
        self.ev_guard = EVGuard(hass=hass, config={}, iteration_actions=[])

    async def _apply_peak(self, excess: float, snapshots: dict | None = None):
        return await self.ev_guard.apply_action(
            self.device, excess, snapshots or {}, "peak", self.pt, self.st
        )

    async def test_ev_off_is_skipped(self):
        """EV staat al uit → geen service-aanroep, surplus ongewijzigd."""
        self.hass.states.set("switch.tesla_charge", "off")
        result = await self._apply_peak(2000.0)
        assert result == 2000.0
        assert not self.hass.services.calls

    async def test_ev_turned_off_when_reduction_exceeds_minimum(self):
        """
        16 A @ 230 V = 3 680 W, excess 5 000 W → new_a = floor(0) = 0 < min 6 A
        → EV uitschakelen.
        """
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "16")
        await self._apply_peak(5000.0)
        assert self.hass.services.has_call("turn_off"), "EV moet uitgeschakeld worden"
        assert len(self.pt.pending_avoids) == 1, "Piek-event moet geregistreerd worden"

    async def test_ev_current_reduced_not_turned_off(self):
        """
        16 A @ 230 V = 3 680 W, excess 1 000 W
        → nieuwe stroom = floor((3680 - 1000) / 230) = floor(11.65) = 11 A
        → niet uitschakelen, set_value aanroepen.
        """
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "16")
        result = await self._apply_peak(1000.0)
        set_calls = self.hass.services.calls_for("set_value")
        assert set_calls, "Laadstroom moet verlaagd worden via set_value"
        assert set_calls[0]["data"]["value"] == 11.0
        assert not self.hass.services.has_call("turn_off")

    async def test_reduction_not_skipped_by_stale_last_sent_amps(self):
        """
        Veldlog 2026-12-02: de wagen meldt 16 A (manueel gestart), Peak Guard
        stuurde zelf ooit 10 A. excess 1 500 W → new_a = floor((3680 − 1500) / 230)
        = 9 A. Vroeger: |9 − 10| < 1 A hysteresis → overgeslagen maar wel als
        afgeschakeld geteld. Nu: set_value 9 A.
        """
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "16")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.last_sent_amps = 10.0
        result = await self._apply_peak(1500.0)
        set_calls = self.hass.services.calls_for("set_value")
        assert set_calls and set_calls[0]["data"]["value"] == 9.0
        assert result == pytest.approx(1500.0 - 7 * 230)


# ═══════════════════════════════════════════════════════════════════════════ #
#  5. apply_action — injectiepreventie (solar)                                #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestApplyActionSolar:
    @pytest.fixture(autouse=True)
    def setup(self, hass, ev_device, peak_tracker, solar_tracker):
        self.hass = hass
        self.device = ev_device
        self.pt = peak_tracker
        self.st = solar_tracker
        self.ev_guard = EVGuard(hass=hass, config={}, iteration_actions=[])

    async def _apply_solar(self, excess: float, snapshots: dict | None = None):
        return await self.ev_guard.apply_action(
            self.device, excess, snapshots or {}, "solar", self.pt, self.st
        )

    async def test_surplus_below_threshold_ev_off_no_action(self):
        """Surplus < start-drempel (230 W) én EV uit → geen service-aanroep."""
        self.hass.states.set("switch.tesla_charge", "off")
        result = await self._apply_solar(100.0)
        assert result == 100.0
        assert not self.hass.services.calls

    async def test_any_injection_triggers_debounce_when_threshold_unconfigured(self):
        """
        start_threshold_w niet geconfigureerd (None) → val terug op
        DEFAULT_EV_SOLAR_START_THRESHOLD_W (0 W). Elke injectie (ook 5 W) mag
        de start-drempel-gate NIET stil overslaan, maar moet de debounce starten
        (WAITING_FOR_STABLE). Doel: solar-cascade vermijdt injectie.
        """
        self.device.start_threshold_w = None
        self.hass.states.set("switch.tesla_charge", "off")
        result = await self._apply_solar(5.0)
        guard = self.ev_guard.get_guard(self.device.id)
        assert result == 5.0, "Surplus blijft onaangeroerd tijdens debounce"
        assert guard.state == EVState.WAITING_FOR_STABLE, (
            "5 W injectie moet de debounce in gang zetten, niet de start-drempel-gate raken"
        )
        assert "start-drempel" not in guard.skip_reason, (
            "Met default-drempel 0 W mag een injectie van 5 W niet op de start-drempel stranden"
        )
        assert guard.debounce_start_at is not None

    async def test_cable_disconnected_mid_charge_turns_off_ev(self):
        """
        Kabel ontkoppeld terwijl EV aan het laden was
        → EV uitschakelen, staat = CABLE_DISCONNECTED.
        """
        self.device.cable_entity = "sensor.cable"
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("sensor.cable", "disconnected")
        await self._apply_solar(5000.0)
        guard = self.ev_guard.get_guard(self.device.id)
        assert guard.state == EVState.CABLE_DISCONNECTED
        assert self.hass.services.has_call("turn_off"), "EV moet uitgeschakeld worden na kabelontkoppeling"

    async def test_debounce_builds_waiting_for_stable_state(self):
        """
        Eerste aanroep met voldoende surplus → surplus-geschiedenis opbouwen,
        staat = WAITING_FOR_STABLE, EV NIET starten.
        Wallclock-debounce: debounce_remaining_s en debounce_start_at worden gezet.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        result = await self._apply_solar(5000.0)
        guard = self.ev_guard.get_guard(self.device.id)
        assert result == 5000.0, "Surplus mag niet verbruikt worden tijdens debounce"
        assert guard.state == EVState.WAITING_FOR_STABLE
        assert guard.debounce_start_at is not None, "Wallclock-timer moet gestart zijn"
        assert guard.debounce_remaining_s > 0, "Resterende debounce-tijd moet zichtbaar zijn"
        assert not self.hass.services.calls

    @patch("custom_components.peak_guard.deciders.ev_guard.asyncio.sleep", new_callable=AsyncMock)
    async def test_ev_starts_after_surplus_history_complete(self, _mock_sleep):
        """
        Wallclock-timer 25 s geleden gestart, history gevuld met positieve waarden
        → EV starten via switch.turn_on + number.set_value.
        De timer (debounce_start_at) moet expliciet gezet worden; make_surplus_history
        vult alleen de ringbuffer maar start de wallclock-timer niet.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=25.0, value_w=5000.0)
        await self._apply_solar(5000.0)
        assert self.hass.services.has_call("turn_on"), "EV moet gestart worden"
        assert self.hass.services.has_call("set_value"), "Laadstroom moet worden ingesteld"
        assert guard.state == EVState.CHARGING
        assert len(self.st.started) == 1, "Solar meting moet geregistreerd worden"

    @patch("custom_components.peak_guard.deciders.ev_guard.asyncio.sleep", new_callable=AsyncMock)
    async def test_rate_limiter_counts_every_real_attempt_including_failures(self, _mock_sleep):
        """
        turn_on faalt op elke retry-poging (bv. Tesla meldt 'vehicle not online').
        Elke poging is een ECHTE service-aanroep (en dus een echte Tesla API-call)
        en moet meetellen in de rate-limiter, ook als de actie als geheel mislukt.
        Regressietest: _record_call() werd voorheen alleen bij succes aangeroepen,
        waardoor volledig mislukte retry-reeksen onzichtbaar bleven voor de
        rate-limiter en zich ongelimiteerd elke cyclus konden herhalen.
        """
        self.hass.services._raise_on.add("turn_on")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=25.0, value_w=5000.0)
        await self._apply_solar(5000.0)

        attempts = self.hass.services.calls_for("turn_on")
        assert len(attempts) == 3, "Moet 3 echte pogingen doen (EV_CMD_MAX_RETRIES + 1)"
        assert self.ev_guard.rate_limiter.calls_in_window == len(attempts), (
            "Elke echte API-poging moet meetellen in de rate-limiter, "
            "ook mislukte pogingen"
        )

    async def test_min_off_cooldown_blocks_turn_on(self):
        """
        EV 10 s geleden door PG uitgeschakeld (min OFF = 300 s)
        → aanzetten geblokkeerd.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.turned_off_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        guard.turned_off_by_pg = True
        make_surplus_history(guard, seconds_span=25.0, value_w=5000.0)
        result = await self._apply_solar(5000.0)
        assert result == 5000.0
        assert not self.hass.services.has_call("turn_on"), (
            "EV mag niet starten binnen min-OFF cooldown"
        )

    async def test_current_adjusted_when_ev_already_charging(self):
        """
        EV laadt al op 16 A; surplus neemt toe met 2 300 W (= 10 A)
        → laadstroom verhogen naar ceil((16 × 230 + 2300) / 230) = ceil(26) = 26 A.
        """
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "16")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.state = EVState.CHARGING
        guard.last_switch_state = True
        guard.last_sent_amps = 16.0
        guard.last_current_update = datetime.now(timezone.utc) - timedelta(seconds=30)
        result = await self._apply_solar(2300.0)
        set_calls = self.hass.services.calls_for("set_value")
        assert set_calls, "Laadstroom moet aangepast worden"
        import math
        expected_a = max(6, min(32, math.ceil((16 * 230 + 2300) / 230)))
        assert set_calls[0]["data"]["value"] == float(expected_a)

    async def test_wallclock_timer_independent_of_sample_span(self):
        """
        Wallclock-timer staat al op 25 s geleden, slechts 2 samples in history.
        → debounce klaar want 25 s ≥ EV_DEBOUNCE_STABLE_S (20 s),
          ook al liggen de samples dicht bij elkaar.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        guard = self.ev_guard.get_guard(self.device.id)
        # Timer op 25 s geleden simuleren (zoals bij een 60 s loop-interval)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=1.0, value_w=5000.0)  # korte span, 6 samples
        result = await self._apply_solar(5000.0)
        assert self.hass.services.has_call("turn_on"), (
            "EV moet starten: wallclock 25 s ≥ debounce 20 s, ook bij korte sample-span"
        )

    async def test_debounce_resets_when_surplus_drops_below_threshold(self):
        """
        Surplus daalt onder start-drempel terwijl debounce bezig was
        → timer en history worden gewist, zodat de 20 s opnieuw telt.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        make_surplus_history(guard, seconds_span=10.0, value_w=5000.0)

        await self._apply_solar(100.0)   # < 230 W start-drempel

        assert guard.debounce_start_at is None, "Wallclock-timer moet gereset zijn"
        assert len(guard.surplus_history) == 0, "History moet leeg zijn"
        assert guard.debounce_remaining_s == 0.0

    async def test_skip_reason_shows_floor_preview_in_amps(self):
        """
        Na ≥ 2 samples toont skip_reason al de verwachte floor in ampère,
        ook als de debounce nog loopt. Transparant voor de gebruiker.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        guard = self.ev_guard.get_guard(self.device.id)
        # Timer 5 s geleden → debounce loopt nog
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        make_surplus_history(guard, seconds_span=5.0, value_w=4600.0)  # ≈ 20 A @ 230 V

        await self._apply_solar(4600.0)

        assert "floor" in guard.skip_reason, (
            f"skip_reason moet floor-preview bevatten: '{guard.skip_reason}'"
        )
        assert " A" in guard.skip_reason, (
            f"Floor moet in ampère worden getoond: '{guard.skip_reason}'"
        )

    async def test_manual_start_sets_charging_state(self):
        """
        EV handmatig aangezet terwijl PG niet de schakelaar had bediend
        → staat = CHARGING, turned_off_by_pg = False.
        Regressie v1.8.4: start_solar_measurement moet worden aangeroepen zodat
        complete_solar_calculation later een event aanmaakt.
        """
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "16")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.last_switch_state = None   # PG heeft niet ingeschakeld
        guard.state = EVState.IDLE
        await self._apply_solar(5000.0)
        assert guard.state == EVState.CHARGING
        assert guard.turned_off_by_pg is False
        assert self.st.started, (
            "start_solar_measurement moet worden aangeroepen bij handmatige start "
            "(anders maakt complete_solar_calculation geen event aan — bug v1.8.4)"
        )


# ═══════════════════════════════════════════════════════════════════════════ #
#  5b. Dagelijks EV-API-budget — integratie met EVGuard                       #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestDailyBudgetIntegration:
    @pytest.fixture(autouse=True)
    def setup(self, hass, ev_device, peak_tracker, solar_tracker):
        self.hass = hass
        self.device = ev_device
        self.pt = peak_tracker
        self.st = solar_tracker
        self.ev_guard = EVGuard(hass=hass, config={}, iteration_actions=[])

    async def _apply_solar(self, excess: float, snapshots: dict | None = None):
        return await self.ev_guard.apply_action(
            self.device, excess, snapshots or {}, "solar", self.pt, self.st
        )

    async def test_svc_blocks_real_call_when_budget_exhausted(self):
        """
        _svc() zelf moet blokkeren zodra het dagbudget op is, ongeacht of de
        aanroeper _rate_check() gebruikte — dit is het vangnet voor call sites
        zoals de wake-button die geen _rate_check() doorlopen.
        """
        budget = make_ev_budget(self.hass, max_calls=1)
        budget.record()  # budget al volledig verbruikt
        self.ev_guard.set_daily_budget(budget)
        self.ev_guard._log_ctx = {"device": "Tesla", "cascade": "solar", "surplus_w": 0.0}

        with pytest.raises(HomeAssistantError):
            await self.ev_guard._svc("button", "press", {"entity_id": "button.wake"})

        assert not self.hass.services.calls, (
            "Geen enkele echte service-call mag vertrekken als het dagbudget op is"
        )

    async def test_exhausted_daily_budget_blocks_apply_action(self):
        """Uitgeput dagbudget → apply_action() start de EV niet, zelfs met vrije rate-limiter."""
        budget = make_ev_budget(self.hass, max_calls=1)
        budget.record()
        self.ev_guard.set_daily_budget(budget)

        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=25.0, value_w=5000.0)
        await self._apply_solar(5000.0)

        assert not self.hass.services.calls, (
            "apply_action mag geen service aanroepen als het dagbudget op is"
        )

    @patch("custom_components.peak_guard.deciders.ev_guard.asyncio.sleep", new_callable=AsyncMock)
    async def test_successful_call_increments_daily_budget(self, _mock_sleep):
        """Een geslaagde turn_on telt mee in het dagbudget."""
        budget = make_ev_budget(self.hass, max_calls=10)
        self.ev_guard.set_daily_budget(budget)

        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=25.0, value_w=5000.0)
        await self._apply_solar(5000.0)

        assert self.hass.services.has_call("turn_on")
        assert budget.calls_today >= 1


class TestBudgetReserveAndUnreachable:
    """Reserve in het dagbudget en back-off bij een onbereikbare wagen (_svc)."""

    @pytest.fixture(autouse=True)
    def setup(self, hass, ev_device, peak_tracker, solar_tracker):
        self.hass = hass
        self.device = ev_device
        self.pt = peak_tracker
        self.st = solar_tracker
        self.ev_guard = EVGuard(hass=hass, config={}, iteration_actions=[])
        self.ev_guard._log_ctx = {"device": "Tesla", "cascade": "solar", "surplus_w": 0.0}
        self.hass.states.set("number.tesla_charge_current", "10")

    def _budget_with_remaining(self, remaining: int, max_calls: int = 333):
        budget = make_ev_budget(self.hass, max_calls=max_calls)
        for _ in range(max_calls - remaining):
            budget.record()
        self.ev_guard.set_daily_budget(budget)
        return budget

    async def test_reserve_blocks_increase_and_start_but_not_reduction(self):
        budget = self._budget_with_remaining(30)
        with pytest.raises(EVCallBlocked):
            await self.ev_guard._svc("switch", "turn_on", {"entity_id": "switch.tesla_charge"})
        with pytest.raises(EVCallBlocked):
            await self.ev_guard._svc(
                "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 12.0})
        await self.ev_guard._svc(
            "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 8.0})
        await self.ev_guard._svc("switch", "turn_off", {"entity_id": "switch.tesla_charge"})
        assert [c["service"] for c in self.hass.services.calls] == ["set_value", "turn_off"]
        assert budget.calls_today == 333 - 30 + 2, "geblokkeerde calls tellen niet mee"
        assert self.ev_guard.rate_limiter.calls_in_window == 2

    async def test_reserve_scales_with_small_budget(self):
        self._budget_with_remaining(5, max_calls=10)    # reserve = 10 // 4 = 2
        await self.ev_guard._svc("switch", "turn_on", {"entity_id": "switch.tesla_charge"})
        assert self.hass.services.has_call("turn_on")

    async def test_unreachable_blocks_non_reducing_calls(self):
        self.hass.services._raise_on.add("turn_on")
        self.hass.services.error_message = "Command failed: The vehicle is not 'online'."
        with pytest.raises(HomeAssistantError):
            await self.ev_guard._svc("switch", "turn_on", {"entity_id": "switch.tesla_charge"})
        assert self.ev_guard.unreachable_remaining_s("Tesla") > 0
        with pytest.raises(EVCallBlocked):
            await self.ev_guard._svc(
                "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 12.0})
        # Verlagen blijft mogelijk; een geslaagde call wist de back-off.
        await self.ev_guard._svc(
            "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 8.0})
        assert self.ev_guard.unreachable_remaining_s("Tesla") == 0
        await self.ev_guard._svc(
            "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 12.0})
        assert len(self.hass.services.calls_for("set_value")) == 2

    async def test_other_errors_do_not_mark_unreachable(self):
        self.hass.services._raise_on.add("set_value")
        self.hass.services.error_message = "out_of_range"
        with pytest.raises(HomeAssistantError):
            await self.ev_guard._svc(
                "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 3.0})
        assert self.ev_guard.unreachable_remaining_s("Tesla") == 0

    async def test_wake_button_success_does_not_clear_unreachable(self):
        self.hass.services._raise_on.add("turn_on")
        self.hass.services.error_message = "Command failed: The vehicle is not 'online'."
        with pytest.raises(HomeAssistantError):
            await self.ev_guard._svc("switch", "turn_on", {"entity_id": "switch.tesla_charge"})
        await self.ev_guard._svc("button", "press", {"entity_id": "button.wake"})
        assert self.ev_guard.unreachable_remaining_s("Tesla") > 0

    async def test_solar_restore_turns_off_inside_budget_reserve(self):
        # Herstel na injectiepreventie zet eerst de stroom terug (hoger → geblokkeerd
        # door de reserve); de turn_off moet toch vertrekken.
        self._budget_with_remaining(10)
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "6")
        snap = DeviceSnapshot(entity_id="switch.tesla_charge", original_state="off",
                              original_current=16.0)
        ok = await self.ev_guard.restore(self.device, snap, self.pt, self.st, cascade_type="solar")
        assert ok
        assert self.hass.services.has_call("turn_off")
        assert not self.hass.services.calls_for("set_value")

    async def test_rate_limit_reserve_kept_for_reductions(self):
        for _ in range(EV_RATE_LIMIT_MAX_CALLS - EV_RATE_LIMIT_RESERVE):
            self.ev_guard.rate_limiter.record()
        assert not self.ev_guard._rate_check("Tesla", "verhogen")
        assert self.ev_guard._rate_check("Tesla", "verlagen", reducing=True)
        with pytest.raises(EVCallBlocked):
            await self.ev_guard._svc(
                "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 12.0})
        await self.ev_guard._svc(
            "number", "set_value", {"entity_id": "number.tesla_charge_current", "value": 8.0})
        assert len(self.hass.services.calls_for("set_value")) == 1

    async def test_peak_reduction_skipped_by_rate_limiter_returns_full_excess(self):
        for _ in range(EV_RATE_LIMIT_MAX_CALLS):
            self.ev_guard.rate_limiter.record()
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "16")
        left = await self.ev_guard.apply_action(self.device, 1000.0, {}, "peak", self.pt, self.st)
        assert left == 1000.0, "niet verlaagd → de cascade moet het volgende apparaat proberen"
        assert not self.hass.services.calls

    @patch("custom_components.peak_guard.deciders.ev_guard.asyncio.sleep", new_callable=AsyncMock)
    async def test_turn_on_not_retried_when_vehicle_unreachable(self, _mock_sleep):
        self.hass.services._raise_on.add("turn_on")
        self.hass.services.error_message = "Command failed: The vehicle is not 'online'."
        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=25.0, value_w=5000.0)
        await self.ev_guard.apply_action(self.device, 5000.0, {}, "solar", self.pt, self.st)
        assert len(self.hass.services.calls_for("turn_on")) == 1
        n = len(self.hass.services.calls)
        await self.ev_guard.apply_action(self.device, 5000.0, {}, "solar", self.pt, self.st)
        assert len(self.hass.services.calls) == n, "volgende loop: niets naar een onbereikbare wagen"

    @patch("custom_components.peak_guard.deciders.ev_guard.asyncio.sleep", new_callable=AsyncMock)
    async def test_is_charging_refusal_counts_as_started(self, _mock_sleep):
        """Veldlog nov 2026: de laadstatus loopt achter, Tesla weigert met
        'is_charging' — dat is geen mislukking en wordt niet herhaald."""
        self.hass.services._raise_on.add("turn_on")
        self.hass.services.error_message = "Command was unsuccessful: is_charging"
        ok, err = await self.ev_guard._turn_on_with_retry(
            self.device, "switch.tesla_charge", "SCHEMA", "laadschema")
        assert ok is True and err is not None   # ok met fout = laadt al
        assert len(self.hass.services.calls_for("turn_on")) == 1

    @pytest.mark.parametrize("msg", [
        "Command was unsuccessful: complete", "Command was unsuccessful: disconnected",
    ])
    @patch("custom_components.peak_guard.deciders.ev_guard.asyncio.sleep", new_callable=AsyncMock)
    async def test_final_refusal_not_retried(self, _mock_sleep, msg):
        self.hass.services._raise_on.add("turn_on")
        self.hass.services.error_message = msg
        ok, err = await self.ev_guard._turn_on_with_retry(
            self.device, "switch.tesla_charge", "SOLAR", "injectiepreventie")
        assert ok is False and err is not None
        assert len(self.hass.services.calls_for("turn_on")) == 1


# ═══════════════════════════════════════════════════════════════════════════ #
#  6. throttle_down_solar                                                     #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestThrottleDownSolar:
    @pytest.fixture(autouse=True)
    def setup(self, hass, ev_device):
        self.hass = hass
        self.device = ev_device
        self.ev_guard = EVGuard(hass=hass, config={}, iteration_actions=[])
        # Verlagen gaat enkel over een EV die laadt (sinds v1.9.7).
        hass.states.set("switch.tesla_charge", "on")

    async def test_reduces_current_for_grid_import(self):
        """
        Netimport 500 W → reductie max(0, ceil((500−230)/230)) = 2 A → 16 − 2 = 14 A.
        De drempel van 1 A (230 W) zorgt dat kleine imports de EV niet laten oscilleren.
        Returns True (EV blijft laden).
        """
        self.hass.states.set("number.tesla_charge_current", "16")
        result = await self.ev_guard.throttle_down_solar(self.device, consumption=500.0)
        assert result is True
        set_calls = self.hass.services.calls_for("set_value")
        assert set_calls
        assert set_calls[0]["data"]["value"] == 14.0

    async def test_small_import_below_one_amp_causes_no_reduction(self):
        """
        Netimport 40 W (< 230 W = 1 A drempel) → reductie = 0 → geen set_value.
        EV blijft op huidige stroom; returns True (geen stop).
        Regressie: vroeger reduceerde ceil(40/230)=1 A, waardoor EV oscilleerde
        tussen twee ampèrewaarden om de 20 s.
        """
        self.hass.states.set("number.tesla_charge_current", "8")
        result = await self.ev_guard.throttle_down_solar(self.device, consumption=40.0)
        assert result is True
        assert not self.hass.services.has_call("set_value"), (
            "Geen set_value bij netimport < 1 A drempel"
        )

    async def test_at_hw_min_solar_still_contributing_returns_true(self):
        """
        Op hardware-minimum (6 A = 1380 W), maar solar dekt nog een deel van het
        EV-verbruik (consumption 500 W < ev_draw_w 1380 W).
        → Returns True (EV blijft laden op hw-min), geen set_value aanroep.
        """
        self.hass.states.set("number.tesla_charge_current", "6")
        result = await self.ev_guard.throttle_down_solar(self.device, consumption=500.0)
        assert result is True
        assert not self.hass.services.has_call("set_value")

    async def test_at_hw_min_solar_gone_returns_false(self):
        """
        Op hardware-minimum (6 A = 1380 W) én consumption >= ev_draw_w (1500 W ≥ 1380 W):
        solar levert niets meer → eerst bevestiging (True, hold solar_stop_confirm),
        bij een meting ≥ EV_SOLAR_STOP_CONFIRM_S later False (aanroeper mag EV stoppen).
        """
        self.hass.states.set("number.tesla_charge_current", "6")
        t0 = datetime.now(timezone.utc)
        assert await self.ev_guard.throttle_down_solar(self.device, consumption=1500.0, now=t0) is True
        assert self.ev_guard.hold_for(self.device.id)["code"] == "solar_stop_confirm"
        result = await self.ev_guard.throttle_down_solar(
            self.device, consumption=1500.0, now=t0 + timedelta(seconds=60))
        assert result is False
        assert not self.hass.services.has_call("set_value")

    async def test_within_min_update_interval_returns_true_without_call(self):
        """
        Vorige aanpassing < 20 s geleden → update-interval actief
        → returns True (wacht, stop EV niet), geen service-aanroep.
        """
        self.hass.states.set("number.tesla_charge_current", "16")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.last_current_update = datetime.now(timezone.utc) - timedelta(seconds=5)
        result = await self.ev_guard.throttle_down_solar(self.device, consumption=500.0)
        assert result is True
        assert not self.hass.services.has_call("set_value"), (
            "Geen set_value tijdens update-interval"
        )


# ═══════════════════════════════════════════════════════════════════════════ #
#  7. Tesla-entiteiten 'unknown' — regressiontests voor de bugfix            #
# ═══════════════════════════════════════════════════════════════════════════ #

class TestTeslaUnknownEntities:
    """
    Regressiontests voor de situatie waarin Tesla-schakelaar en locatie-tracker
    permanent 'unknown' rapporteren terwijl de auto thuis staat en laadt.

    Bug: is_home() blokkeerde op 'unknown', waardoor injectiepreventie nooit
    actief werd. Bijkomend: snapshot registreerde 'unknown' als originele staat,
    waardoor restore() nooit opruimde.
    """

    @pytest.fixture(autouse=True)
    def setup(self, hass, peak_tracker, solar_tracker):
        self.hass = hass
        self.pt = peak_tracker
        self.st = solar_tracker
        self.ev_guard = EVGuard(hass=hass, config={}, iteration_actions=[])

        # Configureer een apparaat met locatie-tracker én status-sensor,
        # zoals een echte Tesla-integratie.
        self.device = EVChargerDevice(
            id="ev_tesla",
            name="Tesla",
            entity_id="switch.tesla_charge",
            priority=1,
            action_type="ev_charger",
            min_value=5.0,
            max_value=8.0,
            switch_entity="switch.tesla_charge",
            current_entity="number.tesla_charge_current",
            phases=1,
            min_current=5.0,
            start_threshold_w=1150.0,
            location_tracker="device_tracker.tesla",
            status_sensor="binary_sensor.tesla_status",
        )

    async def _apply_solar(self, excess: float, snapshots: dict | None = None):
        if snapshots is None:
            snapshots = {}
        return await self.ev_guard.apply_action(
            self.device, excess, snapshots, "solar", self.pt, self.st
        )

    async def test_unknown_location_does_not_block_injection_prevention(self):
        """
        Locatie-tracker 'unknown', kabel aan, surplus boven drempel, debounce al klaar
        → injectiepreventie mag NIET geblokkeerd worden door locatie 'unknown'.
        """
        self.hass.states.set("switch.tesla_charge", "off")
        self.hass.states.set("number.tesla_charge_current", "5")
        self.hass.states.set("device_tracker.tesla", "unknown")
        self.hass.states.set("binary_sensor.tesla_status", "off")

        guard = self.ev_guard.get_guard(self.device.id)
        guard.debounce_start_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        make_surplus_history(guard, seconds_span=25.0, value_w=1500.0)

        await self._apply_solar(1500.0)

        assert self.hass.services.has_call("turn_on"), (
            "EV moet gestart worden ondanks locatie-tracker 'unknown'"
        )

    async def test_status_sensor_on_treats_switch_unknown_as_charging(self):
        """
        Schakelaar 'unknown' maar status-sensor 'on' (auto laadt al)
        → geen onnodige turn_on, maar stroom wél aanpassen.
        Snapshot moet 'on' registreren zodat restore de auto niet uitschakelt.
        """
        self.hass.states.set("switch.tesla_charge", "unknown")
        self.hass.states.set("number.tesla_charge_current", "5")
        self.hass.states.set("binary_sensor.tesla_status", "on")
        self.hass.states.set("device_tracker.tesla", "unknown")

        snaps: dict = {}
        guard = self.ev_guard.get_guard(self.device.id)
        guard.state = EVState.CHARGING
        guard.last_switch_state = True
        guard.last_sent_amps = 5.0
        guard.last_current_update = datetime.now(timezone.utc) - timedelta(seconds=30)

        await self._apply_solar(1500.0, snapshots=snaps)

        assert not self.hass.services.has_call("turn_on"), (
            "Geen turn_on als status-sensor aangeeft dat de auto al laadt"
        )
        assert self.hass.services.has_call("set_value"), (
            "Laadstroom moet wél worden aangepast"
        )
        # Snapshot moet 'on' vastleggen zodat restore de EV niet uitschakelt.
        snap = snaps.get("switch.tesla_charge")
        assert snap is not None
        assert snap.original_state == "on", (
            "Snapshot moet 'on' registreren wanneer status-sensor aangeeft dat auto laadt"
        )

    async def test_restore_unknown_original_state_turns_off_and_cleans_up(self):
        """
        Restore met original_state='unknown' (schakelaar was unknown bij snapshot)
        → EV uitschakelen, SOC-limiet herstellen, solar tracking afsluiten.
        Regressiontest: eerder keerde restore() False terug voor 'unknown',
        waardoor het snapshot nooit opgeruimd werd.
        """
        from custom_components.peak_guard.models import DeviceSnapshot

        snap = DeviceSnapshot(
            entity_id="switch.tesla_charge",
            original_state="unknown",
            original_current=None,
            original_soc=None,
        )
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("number.tesla_charge_current", "8")

        result = await self.ev_guard.restore(
            self.device, snap, self.pt, self.st, cascade_type="solar"
        )

        assert result is True, "restore() moet True teruggeven voor unknown original_state"
        assert self.hass.services.has_call("turn_off"), (
            "EV moet worden uitgeschakeld bij restore van unknown-snapshot"
        )
        assert len(self.st.completed) == 1, (
            "Solar tracking moet worden afgesloten"
        )

    async def test_restore_on_original_state_solar_keeps_ev_running(self):
        """
        Restore met original_state='on' in solar cascade (auto was al aan het laden)
        → EV NIET uitschakelen, SOC-limiet wél herstellen, solar tracking afsluiten.
        """
        from custom_components.peak_guard.models import DeviceSnapshot

        snap = DeviceSnapshot(
            entity_id="switch.tesla_charge",
            original_state="on",
            original_current=None,
            original_soc=None,
        )
        self.hass.states.set("switch.tesla_charge", "on")

        guard = self.ev_guard.get_guard(self.device.id)
        guard.soc_override_active = True

        result = await self.ev_guard.restore(
            self.device, snap, self.pt, self.st, cascade_type="solar"
        )

        assert result is True
        assert not self.hass.services.has_call("turn_off"), (
            "EV mag NIET worden uitgeschakeld als het al aan was vóór PG ingreep"
        )
        assert len(self.st.completed) == 1, "Solar tracking moet worden afgesloten"
        assert guard.soc_override_active is False, "SOC-override moet worden teruggezet"

    async def test_second_session_manual_start_tracked_after_restore(self):
        """
        Regressie v1.8.6: na een eerste solar sessie (restore) staat last_switch_state
        nog op True. Wanneer de EV daarna opnieuw laadt (handmatige start), triggert de
        handmatige-start gate niet meer → start_solar_measurement wordt overgeslagen →
        complete_solar_calculation maakt geen event aan.

        Fix: restore() zet last_switch_state = None in alle solar-paden zodat sessie 2
        schoon begint.
        """
        from custom_components.peak_guard.models import DeviceSnapshot

        # --- Sessie 1: restore sluit de solar tracking af --- #
        snap = DeviceSnapshot(
            entity_id="switch.tesla_charge",
            original_state="off",
            original_current=None,
            original_soc=None,
        )
        self.hass.states.set("switch.tesla_charge", "on")
        guard = self.ev_guard.get_guard(self.device.id)
        guard.last_switch_state = True   # PG had EV ingeschakeld in sessie 1
        guard.state = EVState.CHARGING

        await self.ev_guard.restore(
            self.device, snap, self.pt, self.st, cascade_type="solar"
        )

        # Na restore moet last_switch_state gereset zijn zodat sessie 2 schoon begint.
        assert guard.last_switch_state is None, (
            "restore() moet last_switch_state = None zetten zodat sessie 2 "
            "de handmatige-start gate correct triggert"
        )

        # --- Sessie 2: EV laadt al (handmatige start), PG nog niet ingeschakeld --- #
        self.hass.services.calls.clear()
        self.st.started.clear()
        self.hass.states.set("switch.tesla_charge", "on")
        self.hass.states.set("binary_sensor.tesla_status", "on")
        guard.state = EVState.IDLE

        await self._apply_solar(5000.0)

        assert self.st.started, (
            "start_solar_measurement moet worden aangeroepen bij handmatige start "
            "in sessie 2 — anders maakt complete_solar_calculation geen event aan"
        )
