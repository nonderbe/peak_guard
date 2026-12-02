# Peak Guard — Next Steps

Updated: 2026-12-03 (v1.9.16, not yet released).

## Status Legend
- ✅ Done
- 🔄 In progress
- ⏳ Not started

---

## Previous items (all complete)

| # | Issue | Status |
|---|-------|--------|
| 1 | Split `apply_action` into `_apply_peak` + `_apply_solar` | ✅ |
| 2 | Fix cascade aliasing | ✅ |
| 3 | `CascadeDevice` god-dataclass | ✅ |
| 4–5 | `_sensor_value` / `_track_action` duplicated | ✅ |
| 6–13 | Various cleanup | ✅ |

---

## New items — architecture review 2026-05-21

### P0 — Critical

| # | Issue | Status | Location |
|---|-------|--------|----------|
| P0-1 | `DEFAULT_EV_CABLE_ENTITY` hardcoded to `"sensor.tesla_opladen"` → `None` | ✅ | `const.py:59` |
| P0-2 | `CascadeContext` fields typed `Any` → proper types | ✅ | `models.py:144` |
| P0-3 | `_apply_solar` god-method + 15-second `asyncio.sleep` loop blocks HA event loop | ✅ | `ev_guard.py` — state-machine wake-up (v1.8.0) |

### P1 — Should Fix Soon

| # | Issue | Status | Location |
|---|-------|--------|----------|
| P1-1 | Empty `if TYPE_CHECKING: pass` block | ✅ | `models.py:19` |
| P1-2 | `except Exception: pass` silences failures | ✅ | `controller.py:253`, `_teardown_ev_listeners` |
| P1-3 | `_quarter_start` defined twice → extract to `utils.py` | ✅ | `avoided_peak_tracker.py:38`, `quarter_calculator.py:27` |
| P1-4 | `_BaseCascadeDevice` naming contradiction → rename to `BaseCascadeDevice`, drop `CascadeDevice` alias | ✅ | `models.py` + all imports |
| P1-5 | `datetime.now(timezone.utc)` called 30+ times per loop → thread `now` through signatures | ✅ | `ev_guard.py`, trackers, deciders |
| P1-6 | `from_dict` manual string-dispatch → class registry on subclasses | ✅ | `models.py` |
| P1-7 | Stale-sensor workaround duplicated in two places | ✅ | `ev_guard.py` — extracted to `_effective_current_amps()` |

### P2 — Worth Addressing

| # | Issue | Status | Location |
|---|-------|--------|----------|
| P2-1 | Test coverage thin for financial calculations | ✅ | `tests/test_tracker.py` — 16 tests for PeakAvoidTracker + SolarShiftTracker |
| P2-2 | `_monitor_loop` 80+ lines mixing concerns | ✅ | `controller.py` — extracted `_resolve_interval()`, `_read_consumption()`, `_dispatch()` |
| P2-3 | `to_dict()` has inline datetime arithmetic in dict comprehension | ✅ | `ev_guard.py` — moved to `status_dict()` |
| P2-4 | `_warn` duplicated between `BaseDecider` and `EVGuard` | ✅ | `base.py`, `ev_guard.py` |

---

## BLE home detection — requires user action, no code changes needed

### Background

The `device_tracker.niels_en_puji_tesla_location` entity is permanently `unknown`
(Tesla cloud integration unreliable). The v1.8.3 fix (last_known_home fallback) is
a workaround. A better long-term solution: replace the cloud-based tracker with
BLE proximity detection, which is local and doesn't depend on the Tesla API.

**Peak Guard itself needs zero code changes.** The only action needed is:
1. Verify the Tesla BLE MAC is stable (user action — see below)
2. Configure `bluetooth_le_tracker` in HA's `configuration.yaml`
3. Point the Peak Guard `location_tracker` field to the new entity

**The plan**: use HA's built-in `bluetooth_le_tracker` (YAML, no HACS) to expose a
`device_tracker.tesla_ble` entity. Point the Peak Guard `location_tracker` config
to that entity. Zero code changes needed in peak_guard itself.

### Before doing anything: verify Tesla BLE MAC stability

| Step | Action |
|---|---|
| 1 | Install **nRF Connect** (iOS/Android) |
| 2 | Wake Tesla (unlock it or open app) |
| 3 | Scan in nRF Connect — note MAC of Tesla BLE device |
| 4 | Let car sleep, wake again, scan again |
| 5 | Check if MAC is the same both times |

**If MAC is stable** → proceed with `bluetooth_le_tracker` YAML config below.  
**If MAC is randomized** → BLE MAC tracking won't work; consider alternative (UUID scan, or accept v1.8.3 as good enough).

### If MAC is stable: configure `bluetooth_le_tracker` in `configuration.yaml`

```yaml
device_tracker:
  - platform: bluetooth_le_tracker
    interval_seconds: 12
    consider_home: 300
    track_new_devices: false
```

In `known_devices.yaml`:

```yaml
tesla_ble:
  name: Tesla BLE
  mac: 'AA:BB:CC:DD:EE:FF'   # replace with actual MAC from nRF Connect
  track: true
  hide_if_away: false
```

Then in Peak Guard UI, change the Tesla `location_tracker` field from
`device_tracker.niels_en_puji_tesla_location` to `device_tracker.tesla_ble`.

### Caveats

- HA host must have Bluetooth (Pi 3/4/5, HA Yellow, HA Green all do — check
  Settings → System → Hardware)
- Tesla BLE is off when sleeping → tracker shows `not_home` while car is home
  but asleep. The `consider_home: 300` grace period (5 min) helps, and the
  v1.8.3 `last_known_home` guard bridges the rest.
- BLE only activates when car wakes up → presence detection lags slightly.
  For injection prevention this is acceptable (can't charge a sleeping car anyway).

---

## Recent fixes (for context)

| Version | Fix |
|---------|-----|
| v1.8.7 | Manual override per device per cascade — auto/manual pill toggle in the panel; manual devices are skipped by the monitoring loop and their snapshots are silently discarded. EV charge speed slider and on/off button only visible in manual mode. |
| v1.8.6 | Solar events missing after first session — `last_switch_state` was never reset in solar `restore()` paths, so the manual-start gate failed from session 2 onwards. Fixed by setting `guard.last_switch_state = None` in all three solar restore paths. |
| v1.8.4 | EV solar events missing (first session) — `start_solar_measurement` was never called on the "manual start" path (switch `unknown`, status_sensor confirms charging). |
| v1.8.3 | `is_home()` uses `last_known_home` fallback to handle holiday / unknown tracker state |
| v1.8.2 | Solar injection prevention blocked when Tesla switch/tracker entities report `unknown` |
| v1.8.1 | Keep EV charging at hw-min when solar still covers part of draw |
| v1.8.0 | Tesla API JSONL logging + Logboek tab; replace 15-second sleep loop with state-machine wake-up (P0-3) |

---

## Open items — accepted limitations (2026-10-02, v1.8.17)

Not planned; the owner decided these need no work. Full descriptions are in
CLAUDE.md under "Known limitations".

| Item | Status |
|------|--------|
| Energy sensor that is not strictly increasing loses each quarter in which it dips (no epsilon) | ⏳ accepted |
| Unrecognised energy units (GWh, unitless Wh) are read as kWh without a warning | ⏳ accepted |
| Last quarter of each month is not verified against the P1 meter | ⏳ accepted |
| Too-low monthly records are not raised to the P1 meter's value | ✅ v1.9.3 (current month raised to the meter) |
| `controller.py` and the panel have no automated tests | ⏳ accepted |

---

---

## v1.9.3 follow-ups (field-data review 2026-10-24)

v1.9.3 released and installed on HA 2026-10-24 12:00 CEST; monitoring running.

| # | Item | Status |
|---|------|--------|
| R3 | October savings: hypothetical from old (too-low) quarters vs meter-raised actual → lower bound; panel month-peak note uses own peak's ts after a raise | ⏳ |
| R5 | Use the energy state's `last_updated` as reading time (slow energy sensors) | ⏳ |
| R6 | `note_exhausted` also fires when devices were skipped (rate limit, unreachable); only note when every device is really off/min | ⏳ |
| R7 | Schedule books the deferral on a `turn_on` that may not lead to charging (bounded by the 15-min cap) | ⏳ |
| R8 | `PEAK_SWITCH_MIN_OFF_S` per device / persisted across restarts | ⏳ |
| F7 | Re-shed chain: counterfactual energy contiguous from the first shed | ⏳ |
| S1 | Schedule raise hysteresis vs. peak reduction (8→7→8 A ping-pong) | ⏳ |
| S2 | `charge_state_sensor: sensor.niels_en_puji_tesla_opladen` configured for the Tesla (peak, inject, schedule) | ✅ 2026-10-24 |

## v1.9.4 — thermostat (bathroom floor heating), released 2026-10-24

| # | Item | Status |
|---|------|--------|
| T1 | `ClimateDevice` released and installed on HA (running since 19:03 CEST) | ✅ |
| T2 | Tuya linked; heater = `climate.badkamer_vloerverwarming_rm` (modes off/heat_cool, no hvac_action) | ✅ |
| T3 | v1.9.5: own heat mode auto-detected, heating inferred from temperatures | ✅ |
| T4 | Heater added: peak cascade priority 3 (last), inject cascade priority 1 (24 °C), 1800 W | ✅ |
| T6 | Tuya "Smart Plug" (power/voltage sensors) offline in the Tuya cloud — user to check | ⏳ user |
| T5 | Solar savings for a thermostat count full power while it idles at temperature (D4) | ⏳ |
| T7 | v1.9.6: idle thermostat not shed (kept its firmware schedule running); peak restore sends only the mode, setpoint only when still `inject_temp` | ✅ 2026-11-08 |
| T8 | Why the 2026-11-07 17:59 shed was never restored is unexplained (no snapshot left, heater stayed off; only WARNING logs) — watch after v1.9.6 | ⏳ |
| T9 | Solar `set_temperature` 24 °C may still flip the Tuya program into manual mode (no program-mode entity exposed) | ⏳ user |

## Next release (user request 2026-11-08)

| # | Item | Status |
|---|------|--------|
| U1 | Show the version number in the UI: read `version` from `manifest.json` once at setup; expose it as `sw_version` in the device info (device page) and in `/api/peak_guard/cascade` (`config.version`) and show it in the panel header. No separate release for this — ship it with the next one | ✅ (v1.9.7) |

### Open after v1.9.7 (2026-11-16)

| # | Item | Status |
|---|------|--------|
| B6 | Slow energy sensor delays peak shedding: when the energy reading is older than ~30 s, extrapolate energy-so-far with the power readings since it (PowerAverager samples); older than ~5 min → fall back to the instantaneous rule. Not affecting the owner's P1 meter | ✅ (v1.9.8) |
| B7 | Solar-started EV stopped by the peak is restarted from the grid by the peak restore: carry the inject snapshot's original `off` into the peak snapshot | ✅ (v1.9.8) |
| L1 | A charger without charge-state sensor that PG once stopped can stay "stopped" for `_apply_peak` (reset `last_switch_state` when a real switch reports `on`) | ✅ (v1.9.8) |
| L2 | Restored pending peak measurement can be stale after a restart within the save minute (drop pendings without peak snapshot) | ✅ (v1.9.8) |
| L3 | A device that raises every tick adds a GUI warning every tick (dedup) | ✅ (v1.9.8) |
| M1 | Watch the EV API log (`charge_state` per call) for `turn_on` sent while charging / refused with `is_charging` | ⏳ |

## Tesla over Bluetooth: `tesla_ble_mqtt` add-on (owner's choice 2026-12-03, to look into later)

Why: Tesla Fleet polls about every 10 min, and Peak Guard steers on that picture. Field log 2026-12-02: a restart in the app was invisible for up to 10 min, and a peak "reduction" from a stale 8 A was really a raise from the 5 A the owner had set. A local BLE link can poll often, without using the Tesla API quota.

- Add-on: [tesla_ble_mqtt](https://github.com/iainbullock/tesla_ble_mqtt_docker) (also packaged as the tesla-local-control HA add-on). Uses the HA host's Bluetooth (or an ESPHome BLE proxy) and Tesla's vehicle-command protocol, publishes entities over MQTT (needs the Mosquitto broker).
- To check first: is the car within BLE range of the HA host / a proxy in the garage; which entities it exposes (charge switch, charge current number, charging state, charger current/power, SoC, charge limit) and how often it can poll without draining the 12 V battery or keeping the car awake; does it wake a sleeping car; pairing the key (tap the key card on the console); stability (recent issues/commits).
- In Peak Guard: point the Tesla device's entities (switch, current, charge state, SoC limit, battery, wake button) at the BLE entities, keeping Tesla Fleet as a fallback where BLE lacks something. Then re-check the stale-state rules (`EV_STALE_*`, `restarted_after_pg_stop`, `EV_SENSOR_STALE_S`) and the API budget (BLE calls don't count against the Tesla quota — maybe a separate, looser limit).
- Alternatives considered: ESPHome on an ESP32 (yoziru/esphome-tesla-ble, PedroKTFC fork); Teslemetry with BLE in beta (different integration, entities would change).

## Open decisions (2026-12-03)

- Disabling a schedule entry mid-window stops the car (window close). Field case 2026-12-02: the owner disabled it to keep charging into the morning. Option: release without stopping (car stays under peak control).
- On-demand refresh of the Tesla charge state (`homeassistant.update_entity`) after a Peak Guard start/stop: one API call each; probably moot once BLE is in.

## How to resume

1. Read this file first.
2. Continue with first ⏳ item above.
3. Mark ✅ when done and committed.
4. Session limit policy (CLAUDE.md): commit all work before stopping.

## Key files

| File | Role |
|------|------|
| `custom_components/peak_guard/controller.py` | Core orchestrator, monitoring loop |
| `custom_components/peak_guard/decision_logger.py` | Writes peak_guard_decisions.log |
| `custom_components/peak_guard/deciders/ev_guard.py` | EV state machine |
| `custom_components/peak_guard/deciders/base.py` | Shared cascade logic |
| `custom_components/peak_guard/deciders/peak_decider.py` | Peak cascade decisions |
| `custom_components/peak_guard/deciders/injection_decider.py` | Solar cascade decisions |
| `custom_components/peak_guard/sensor.py` | 16+ sensors, SharedCapacityState |
| `custom_components/peak_guard/avoided_peak_tracker.py` | PeakAvoidTracker + SolarShiftTracker |
| `custom_components/peak_guard/models.py` | Dataclasses, EVDeviceGuard, EVRateLimiter |
| `custom_components/peak_guard/utils.py` | Shared helpers (after P1-3) |
