# CarConnectivity Connector for the Volkswagen EU Data Act Portal

[![GitHub sourcecode](https://img.shields.io/badge/Source-GitHub-green)](https://github.com/mikrohard/CarConnectivity-connector-vw-eu-data-act/)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/mikrohard/CarConnectivity-connector-vw-eu-data-act)](https://github.com/mikrohard/CarConnectivity-connector-vw-eu-data-act/releases/latest)
[![GitHub](https://img.shields.io/github/license/mikrohard/CarConnectivity-connector-vw-eu-data-act)](https://github.com/mikrohard/CarConnectivity-connector-vw-eu-data-act/blob/main/LICENSE)
[![GitHub issues](https://img.shields.io/github/issues/mikrohard/CarConnectivity-connector-vw-eu-data-act)](https://github.com/mikrohard/CarConnectivity-connector-vw-eu-data-act/issues)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/carconnectivity-connector-vw-eu-data-act?label=PyPI%20Downloads)](https://pypi.org/project/carconnectivity-connector-vw-eu-data-act/)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/carconnectivity-connector-vw-eu-data-act)](https://pypi.org/project/carconnectivity-connector-vw-eu-data-act/)

A [CarConnectivity](https://github.com/tillsteinbach/CarConnectivity) connector that reads vehicle
data from the **VW Group EU Data Act portal** (`eu-data-act.vwgroup-datahub.com`, formerly
`eu-data-act.drivesomethinggreater.com`). If VW moves the portal again to another of its hosts, the
connector follows the permanent redirect on its own and logs a warning. It supports
every VW Group brand on the portal (Volkswagen, Audi, Škoda, SEAT, Cupra, Bentley) and models pure
EVs, combustion and **PHEV** drivetrains.

## Why this connector exists

Volkswagen has blocked WeConnect API access for all 3rd-party integrations, which breaks the
`carconnectivity-connector-volkswagen` connector. For personal use, the EU Data Act portal is the
remaining access path. Its data has important limitations:

- **Read-only.** No commands are possible (lock/unlock, climatization, charge start/stop, etc.).
- **~15-minute cadence.** Data is delivered as batch datasets roughly every 15 minutes, not live.
- **Partial data.** Some WeConnect data points are absent (estimated range is often missing).
  GPS position and several driver/terminal fields arrive only for single-user vehicles on a
  data request created after EU Data Act 2.0.0 (see Troubleshooting). Only the data points
  present in a dataset are exposed.

This connector authenticates against the portal (OIDC login, reusing the proven flow from the
[homeassistant-vw-eu-data-act](https://github.com/) integration), downloads the newest dataset per
vehicle, and maps the available data points onto native CarConnectivity attributes as **read-only**
values.

## Prerequisites — enable continuous data on the portal first

Before adding the connector, you must enable a **continuous 15-minute data request** for your
vehicle on the EU Data Act portal. The connector only *downloads* the datasets the portal
generates — it cannot create the data request for you, and without an active request there will be
nothing to fetch.

1. Open <https://eu-data-act.vwgroup-datahub.com/> and **log in** with your Volkswagen ID
   (the same email/password you'll use in the connector config).
2. Go to **Data clusters → Vehicle overview**.
3. **Connect your car** to the site if it isn't already listed (follow the on-screen
   pairing/consent steps for your VIN).
4. Click **Get customised data** for the vehicle and follow the instructions to configure a
   **continuous** data request with a **15-minute** frequency.
5. Wait until the portal starts producing datasets (you'll see ZIP files appear in the vehicle's
   data delivery list, roughly every 15 minutes). The first file can take a little while to show up.

Once datasets are being generated, continue with the installation below.

> The connector polls at most every 15 minutes because that is how often the portal publishes new
> data — a shorter interval cannot produce fresher values.

If the connector starts before the first file exists, it logs `No dataset yet for vehicle ...` and
checks again at the configured interval. With several vehicles on the account, a vehicle whose
update fails is logged and retried on the next cycle while the others keep updating.

## Installation

```bash
pip install -e .
```

Requires `carconnectivity>=0.11.9`.

## Configuration

Add a connector of type `vw_eu_data_act` to your `carconnectivity.json`:

```json
{
  "carConnectivity": {
    "connectors": [
      {
        "type": "vw_eu_data_act",
        "config": {
          "username": "you@example.com",
          "password": "your-portal-password",
          "interval": 900,
          "country": "si",
          "language": "sl",
          "brand": "VOLKSWAGEN_PASSENGER_CARS"
        }
      }
    ]
  }
}
```

| Key | Default | Description |
|---|---|---|
| `username` / `password` | — | VW ID credentials. May instead be provided in `.netrc` under machine `vw_eu_data_act`. |
| `netrc` | `~/.netrc` | Path to a netrc file (used when `username`/`password` are omitted). |
| `interval` | `900` | Base poll interval (seconds, min 60). The connector auto-schedules ~15 min after the newest dataset and retries every minute while a delivery is overdue; with nothing dated to schedule from (empty listing, no dataset yet), this interval is the fallback. When every vehicle fails, the connector retries after one minute. |
| `country` / `language` / `brand` | `si` / `sl` / `VOLKSWAGEN_PASSENGER_CARS` | OIDC `state` components. Each brand authenticates with its own OIDC `client_id` — set `brand` to match your car (see below). |
| `vin` | — | Optional. Restrict to a single VIN; otherwise all consented vehicles are used. |
| `hide_vins` | `[]` | VINs to exclude. |

### Supported brands

Set `brand` to the canonical key (or a friendly alias) for your vehicle. Matching is
case-insensitive; an unknown value falls back to Volkswagen Passenger Cars.

| `brand` key | Aliases | Manufacturer |
|---|---|---|
| `VOLKSWAGEN_PASSENGER_CARS` | `VW`, `VOLKSWAGEN` | Volkswagen |
| `VOLKSWAGEN_COMMERCIAL_VEHICLES` | `VWN`, `VW_COMMERCIAL` | Volkswagen Commercial Vehicles |
| `AUDI` | | Audi |
| `SKODA` | `ŠKODA` | Škoda |
| `SEAT` | | SEAT |
| `CUPRA` | | Cupra |
| `BENTLEY` | | Bentley |

### Drivetrains (EV / combustion / PHEV)

The connector detects the drivetrain from the data points present (battery vs fuel) and promotes the
vehicle to electric, combustion or hybrid accordingly, following the same conventions as the official
`carconnectivity-connector-seatcupra`:

- **Pure EV** — a single `primary` (electric) drive.
- **PHEV** — the `primary` drive is the **combustion** engine and the `secondary` drive is the
  **electric** one (so the petrol range is no longer assigned to the electric drive).

## Exposed data points (read-only)

Both the dotted (nested) and flat portal field names are accepted. Drive slots follow the drivetrain
(see *Drivetrains* above): on a PHEV the electric drive is the `secondary` slot and combustion is
`primary`; on a pure EV the electric drive is the single `primary` slot.

**A dataset is a merge, not a moment.** One portal delivery flattens several vehicle reports, each
captured at its own time, into a single unordered array. The official data dictionary defines a
capture timestamp per report group, but the flat export drops the grouping: nothing ties a field to
the report it came from. Two fields of the same dataset must therefore not be read as simultaneous
(spreads from minutes to several hours between report groups have been observed on real exports).
The failure mode is quiet: a charging state captured before a scheduled charge can sit right next to
a charge power captured during it, and both are correct. The two payload formats age differently:
flat-format vehicles stamp (nearly) every entry with its own `timestampUtc` ("when the car last
reported this field"), while dotted-format (MEB) exports carry no `timestampUtc` at all, only
report-level `car_captured_time` entries that nothing references.

**A new delivery is not a new measurement.** The vehicle reports on events (ignition, charging
steps, warnings) and goes quiet when parked; the portal publishes on its own cadence regardless, so
a delivery can carry values captured many hours earlier. `connector.last_update` is the delivery
time and the vehicle's `captured_at` the newest measurement time of the merged dataset: the delivery
is the postman, `captured_at` is the date on the letter. Automations acting on momentary values
(such as `charging.power`) should check `captured_at` before trusting them.

**A repeated capture time is not re-stamped.** While the car sleeps, most deliveries carry the
same newest capture time as the previous one (63 of 74 consecutive deliveries on a real flat-format
run). The connector then leaves an unchanged attribute alone rather than writing it again: the core
would otherwise replace the stored measurement time with the wall clock, after which every later real
capture, always older than that clock, is refused as "Value from the past" until the car reports
something newer than the clock itself (#44). A value that does change under an unchanged capture time
is still taken, with its measurement time kept. When a dataset carries no capture time at all, the
delivery's `createdOn` is used as the measurement time rather than leaving it to the clock.

**A sentinel is not a reading.** Instead of leaving a field out, the portal sometimes fills it with
an integer maximum meaning "no reading": `2147483647`, `4294967295`, and since late October 2026
`4294967294` on the flat `mileage` field. Those values are skipped on every field, so the previous
reading stays in place and the odometer never jumps to four billion km. `65535` is not treated
that way globally, since it is a plausible odometer value. Only flat `remaining_charging_time`
treats it as "no value".

### Vehicle

| EU Data Act field | CarConnectivity attribute | Notes |
|---|---|---|
| vehicle nickname (portal vehicle list) | `vehicle.name` | without a nickname: brand plus the last 6 VIN characters (e.g. `Cupra 012345`), so Home Assistant does not name the device after the MQTT integration |
| `mileage.value` / `mileage` / `cso_v1_vehicle_tripstatistics_total_mileage_subscribe` | `vehicle.odometer` | unit from `mileage.unit`; the `cso_v1_*` total mileage (km) is a last-resort fallback |
| `outside_temperature` / `outdoor_temperature` / `cso_v1_drivingenvironment_outdoorTemperature_subscribe` | `vehicle.outside_temperature` | `outside_temperature` is deci-Kelvin → °C; `outdoor_temperature` (and `outdoor_temperature.outdoor_temperature`, MEB) is already °C; the `cso_v1_*` topic is Kelvin → °C; each is only used when the previous is absent |
| `location.latitude.value` / `location.longitude.value` (ID. family), `latitude` / `longitude` (SEAT / CUPRA parking position) | `vehicle.position.latitude` / `longitude` (°) | EU Data Act 2.0.0 single-user vehicles only. Integer microdegrees ÷ 1,000,000 in both formats (e.g. 49453367 → 49.453367); `(0, 0)` rejected. The structured block is gated on `location_valid` and the axis `.state` being VALID |
| `location.altitude.value` (ID.), `altitude` (SEAT / CUPRA) | `vehicle.position.altitude` (m) | single-user only. One fixed scale per field: centimetres ÷ 100 for the ID. block (catalog unit blank; ID.3 14478 → 144.78 m, ID.4 24921 → 249.21 m, GPS heights), metres for the flat field (catalog unit `m`). Read only with valid coordinates |
| `location.heading.value` (ID.), `direction` (SEAT / CUPRA) | `vehicle.position.heading` (°) | single-user only. Fixed scale per field: 0.1° for the ID. block (catalog unit blank; 511 → 51.1°, plain degrees cannot exceed 360), degrees for the flat field (catalog: "0 is North"). Read only with valid coordinates |
| `precision`, `parking_time` (SEAT / CUPRA) | `vehicle.position.position_type` = `parking`; `vehicle.position.accuracy` (m) and `vehicle.position.parked_since` (connector attributes) | single-user only. The flat position is the parking spot (catalog cluster "Parking Data"); `precision` is "Deviation of the position in meter". The ID. block carries neither, so its position type is left unset |
| `update_reason` (ID.), `clampstate` (SEAT / CUPRA) | `vehicle.state` | `UPDATE_REASON_CLAMP15_ON` → `IGNITION_ON`, `UPDATE_REASON_CLAMP15_OFF` → `PARKED`; other reasons (charging, climatisation, other) leave the state untouched. `update_reason` arrives under a generic key and up to three copies, without timestamps; the generic key is read first and a copy only when it is missing (an ID.3 delivery carried `CHARGING` in the generic key and `OTHER` in a copy). `clamp_15.value` is *not* used: on an ID.3 it (and `clamp_s.value`, `actuation`) stayed `true`/`CLAMP_15_ON` through `CLAMP15_OFF` deliveries. Flat-format cars send no `update_reason` but `clampstate`: `clamp_15_on` → `IGNITION_ON`, `clamp_S_off` / `clamp_S_on_clamp_15_off` → `PARKED`. With neither field, a movement fallback compares consecutive deliveries: odometer +1 km or position move ≥ 200 m → `IGNITION_ON`, no movement after that → `PARKED` (first delivery only sets a `PARKED` baseline) |
| `driving_mode` | `vehicle.driving_mode` | connector attribute (tag `connector_custom`), no core model; `STANDARD_MODE` / `EFFICENCY_MODE_1|2` / `CURRENT_MODE` |
| `drivers_presence` | `vehicle.drivers_presence` | connector attribute (tag `connector_custom`), no core model |
| `boardnetBatteryVoltageIndication` | `vehicle.battery_12v_voltage` | 12 V battery voltage in volts (no unit attached: the core has none for voltage); connector attribute (tag `connector_custom`), not in the core model |
| `locked` / `lock_state` | `vehicle.doors.lock_state` | when every side door reporting a `locked_state_*` is newer than `lock_state`, the doors decide (locked if all are locked) |
| `in_cabin_temperature.temperature` | `vehicle.inside_temperature` (°C) | skipped unless `in_cabin_temperature.measurement_state` is valid or absent; connector attribute (tag `connector_custom`), not in the core model |
| `open_state_*` (per door) | `vehicle.doors[*].open_state` | front/rear L/R, bonnet, tailgate |
| `locked_state_*` (per door) | `vehicle.doors[*].lock_state` | |
| `position_*_window_lifter` (fallback `state_*_window_lifter`) | `vehicle.windows[*].open_state` | opening % → closed / ajar / open; incl. sunroof |
| `window_heating_state` (+ `_front` / `_rear`) | `vehicle.window_heatings` (overall + per element) | |
| `parking_lights` | `vehicle.lights[parking].light_state` | |
| `parking_brake` | `vehicle.parking_brake` | 1 → engaged, 0 → released; requires a core with `parking_brake`, skipped on older cores |
| `cruising_range_combined` | `vehicle.drives.total_range` (km) | otherwise the sum of the per-engine ranges; on a pure EV without them, the primary range below |
| `estimatedcruisingrangeprimary.value` / bare `value` (by key) | `drive.range` and `total_range` | pure EV only, when no `cruising_range_*` field is sent. The named field takes its unit from `estimatedcruisingrangeprimary.unit`; the bare key-identified `value` is always km, its companion `unit` being the car's display unit (a UK Cupra Raval sends 357 with unit `MILES` next to the named 222 miles) |

### Maintenance & climatisation

| EU Data Act field | CarConnectivity attribute | Notes |
|---|---|---|
| `maintenance_interval__time_until_inspection` | `maintenance.inspection_due_at` | signed countdown → due date |
| `maintenance_interval__time_until_oil_change` | `maintenance.oil_service_due_at` | |
| `maintenance_interval_distance_until_*` | `maintenance.*_due_after` (km) | |
| `remaining_climatisation_time` | `climatization.estimated_date_reached` | minutes (flat). The dotted `remaining_climate_time` is left unmapped: the data dictionary defines it as how long the AC runs once started, not a countdown |
| `climatisation_settings.climatisation_element_settings.is_climatisation_at_unlock` / `setting_climatisation_at_unlock` | `climatization.settings.climatization_at_unlock` | read-only |
| `climatisation_settings.climatisation_without_hv_power` | `climatization.settings.climatization_without_external_power` | read-only |
| `climatisation_settings.target_temperature` | `climatization.settings.target_temperature` (°C) | raw bus value 0..255 → 10.0 + raw × 0.1 °C (100 → 20.0 °C, the Raval's 110 → 21.0 °C); values outside 0..255 ignored |
| `climatisation_settings.climatisation_element_settings.zone_front_left_enabled` / `zone_front_right_enabled` / `zone_rear_left_enabled` / `zone_rear_right_enabled` | `climatization.settings.front_zone_left_enabled` / `front_zone_right_enabled` / `rear_zone_left_enabled` / `rear_zone_right_enabled` + `climatization.settings.seat_heating` | the four zone flags are connector attributes (tag `connector_custom`, same names as the official volkswagen connector); the core `seat_heating` flag is true when any zone is enabled |
| `climatisation_settings.climatisation_element_settings.is_mirror_heating_enabled` | `climatization.settings.mirror_heating_enabled` | connector attribute (tag `connector_custom`): mirrors are heated when AC starts |
| `climatisation_state` | `climatization.state` | `off`, `heating` (also `heatingAuxiliary`), `cooling`, `ventilation`, `invalid`, flat or as MEB enum labels (`CLIMATISATION_STATE_OFF`); any other value reads as unknown |

### Electric drive (`secondary` on PHEV, `primary` on EV)

| EU Data Act field | CarConnectivity attribute | Notes |
|---|---|---|
| `battery_state_report.soc` / `state_of_charge` / `battery_level_HV.value` | `drive.level` (%) | `battery_level_HV` is the fallback when the named SoC fields are absent (reduced MEB deliveries). The charging-job copies of `battery_state_report.soc` are ignored: the data dictionary defines them as the SoC when charging started, not the current one |
| `range` / `cruising_range_secondary_engine` | `drive.range` (km) | |
| `long_term_data_average_electr_engine_consumption` | `drive.consumption` | kWh/1000km → kWh/100km |
| `min_temperature` / `max_temperature` | `battery.temperature_min` / `temperature_max` (°C) | `hvbatterytemperature.*` (Cupra Raval) when the bare leaves are absent |
| `energy_contents.current_energy_content.*` | `battery.energy_content` (kWh) | deci-kWh → kWh; connector attribute (tag `connector_custom`), not in the core model |

### Combustion drive (`primary` on PHEV)

| EU Data Act field | CarConnectivity attribute | Notes |
|---|---|---|
| `fuel_level_current_level` / `tank_current_level` | `drive.level` (%) | |
| `cruising_range_primary_engine` | `drive.range` (km) | |
| `long_term_data_average_fuel_consumption` | `drive.consumption` | L/1000km → L/100km |
| `scr_range` | `drive.adblue_range` (km) | diesel / SCR |
| `oil_level_actual_level` | `drive.oil_level` (%) | requires a carconnectivity core with `oil_level`; skipped on older cores |

### Charging

During a charging session the dotted `battery_state_report.*` / `charging_state_report.*` fields
also arrive as copies carried by the charging-job reports, under their own keys and sometimes
contradicting the live reading. The live key is read first; a copy is only used when the live
reading is missing.

| EU Data Act field | CarConnectivity attribute | Notes |
|---|---|---|
| `battery_state_report.charge_power` | `charging.power` (kW) | |
| `charging_state_report.current_charge_state` / `charging_state` | `charging.state` | flat labels such as `chargingHvBattery`, `conservationCharging`, `completed` translated |
| `charging_state_report.charging_scenario` | `charging.state` | fallback only when `current_charge_state` is absent: `IMMEDIATELY_CHARGING_ACTIVE` → charging; other `*_ACTIVE` plans only when charge power > 0; `*_FINISHED` → ready for charging; `OFF` → off |
| `charging_state_report.charge_mode` | `charging.charge_mode` | the currently active charge mode (connector attribute, tag `connector_custom`), distinct from the selected mode in `charging.settings.charge_mode` |
| `battery_state_report.charge_energy` | `charging.charge_energy` (kWh) | energy charged in the current/last charging session (0..1000, 0 when idle); connector attribute (tag `connector_custom`) |
| `charging_state_report.charge_type` / `charging_mode` | `charging.type` (AC / DC / off) | |
| `battery_state_report.charge_rate` (+ unit) | `charging.rate` (km/h or mph) | |
| `…remaining_charging_time_complete` / `remaining_charging_time` | `charging.estimated_date_reached` | |
| `settings.target_soc` | `charging.settings.target_level` (%) | |
| `settings.auto_unlock_ac` | `charging.settings.auto_unlock` | on for `PERMANENT` and `ONCE`, off for `OFF` |
| `settings.max_charge_current_ac` | `charging.settings.maximum_current` (A) | relative enum mapped like the official volkswagen connector: `MAXIMUM` → 16 A, `REDUCED` → 6 A; `INVALID` ignored |
| `profile_state_report.next_charging_timer_information.estimated_start_time` / `estimated_finish_time` | `charging.settings.next_charging_timer_start` / `next_charging_timer_finish` | connector attributes (tag `connector_custom`), UTC timestamps |
| `profile_state_report.next_charging_timer_information.target_reachability` | `charging.settings.next_charging_timer_target_reachability` | connector attribute (tag `connector_custom`): reachable / not_reachable / calculating / invalid |
| `setting.bcam_activation` | `charging.settings.battery_care_mode` | connector attribute (tag `connector_custom`), not in the core model |
| `battery_care_mode.charge_bcam_threshold` | `charging.settings.battery_care_target_level` (%) | charge limit while battery care is on; connector attribute (tag `connector_custom`), not in the core model |
| `plug_state` | `charging.connector.connection_state` | |
| `charging_plug1_connectionstate` / `charging_plug2_connectionstate` | `charging.connector.connection_state` | when `plug_state` is absent; connected if either plug is |
| `charging_plug1_lock_state` / `charging_plug2_lock_state` | `charging.connector.lock_state` | connected plug first; `invalid` ignored |
| `external_power_supply_state` | `charging.connector.external_power` | |

## Not exposed (and why)

These portal fields have **no native CarConnectivity model**, so they are left as the connector's
"unmapped sensor" log entries rather than forced into an ill-fitting attribute:

- **Tyre pressures** (`tyre_pressure_actual/required/differential_*`) — no tyre-pressure model.
- **Instrument-cluster warnings** (`active_warnings_in_instrument_cluster_*`) — no warning model; the
  value is also a latched hex bitmask that does not clear reliably.
- **Oil level extras** (`oil_level_additional_oil_level`, `oil_level_dipstick_indicator_function`,
  `oil_level_total_max`) — VW-specific quirks with no native model; the actual oil level
  (`oil_level_actual_level`) *is* mapped to `drive.oil_level` (see above).
- **Trip statistics** (`short_/long_term_data_*`: average speed, trip mileage, travel time,
  recuperation, aux/gas consumption, zero-emission distance) — no trip-statistics model.
- **"Safe" / secured states** (`safe_state_*`), `state_spoiler`,
  `state_service_hatch`, `state_of_hood`, `bem_level`, `energy_flow` — no attribute.
- **Exact window opening percentage** — used to derive the window `open_state` (closed / ajar / open),
  but the `Window` model has no numeric position attribute, so the percentage itself is not stored.
- **Raw HV SoC** (`hv_soc`) — the displayed SoC is already mapped to `drive.level`.
- **Diagnostics / triggers** (`echo`, `trueness`, `charging_state_error_code`,
  `window_heating_error_code`, `charging_reason_trigger`, `led_state` / `led_color`, `cng_gas_level`,
  `fuel_level__accuracy`, `charging_state_report.profile_charge_reason`, …).
- **Terminal/diagnostic booleans** (`clamp_15.value` / `clamp_15.state`, `clamp_s.value` /
  `clamp_s.state`, `actuation`) — these stayed `true`/`CLAMP_15_ON` through `CLAMP15_OFF`
  deliveries on an ID.3 Pro S, so they are not used as a live ignition state.
  `update_reason` drives `vehicle.state` instead (see Vehicle table).
- **Climate and residual consumption** (`additional_consumptions.*`) — the data dictionary gives no
  unit, so any unit shown would be a guess.
- **Slope consumption** (`slope_consumption_values.*`) — no unit in the dictionary either, and the
  values are a rough vehicle estimate; left unmapped rather than showing an unlabelled number.
- **Speed-ratio calibration** (`setup_real_speed_ratios.*`) — technical weighting coordinates, not
  vehicle state.
- **Parking-light booleans** (`parking_light_left` / `parking_light_right`) — unreliable plain
  booleans: every MEB sample carries `true`/`true` regardless of state, and the HA integration team
  found an Audi Q4 sending `true` with the lights off, so they are not mapped to `lights`.
- **Bare `open`** (`c0bb1348…`) — the dictionary only says "Openig status" with no owning component
  (the sunroof has its own key), so there is nothing safe to map it to.
- **Report metadata / diagnostics** (`user_id`, `transaction_id`, `trigger`, `timestamp`, `state`,
  `message_id`, `report_type`, `auth_level`, `phone_number_list_hash`, `error_*`,
  `charging_state_report.error_code`, `charging_state_report.immediate_action_state`,
  `instrument_cluster_time`, `consumption_value_type`, `clamp_s.*`, `location_valid` and the
  `location.*.state` / `*.value_type` companions) — identifiers, quality flags or diagnostics, no
  vehicle attribute.

## Reference exports

Real portal exports back the regression tests in `tests/`. They are anonymised: VIN, user and
message identifiers are replaced, and positions are shifted. The portal uses two delivery formats,
and both are mapped:

- **structured**: dotted names such as `battery_state_report.soc` (ID. family, CUPRA Born and Raval);
- **flat**: plain names such as `state_of_charge` (SEAT / CUPRA Leon, Caddy, plug-in hybrids).

Exports from before and after EU Data Act 2.0.0 are kept side by side, so both stay supported.

| File | Vehicle | Format | EU Data Act | Covers |
|---|---|---|---|---|
| `sample_dataset.json` | EV | structured | before 2.0.0 | first fixture |
| `phev_sample_dataset.json` | plug-in hybrid | flat | before 2.0.0 | combustion and electric drives |
| `id4_sample_dataset.json` | VW ID.4 (issue #33) | structured | before 2.0.0 | total range |
| `born_full_sample_dataset.json`, `born_reduced_sample_dataset.json` | CUPRA Born (issue #38) | structured | before 2.0.0 | SoC from `battery_level_HV` |
| `flat_timestamped_sample_dataset.json` | plug-in hybrid | flat | before 2.0.0 | per-field timestamps |
| `meb_issue44_sample_dataset.json` | EV (issue #44) | structured | before 2.0.0 | measurement times |
| `meb_charging_report_copies_dataset.json` | EV | structured | before 2.0.0 | charging-job report copies |
| `leon_ehybrid_charging_sample_dataset.json` | SEAT / CUPRA Leon e-HYBRID (issue #56) | flat | before 2.0.0 | flat charging labels, plugs |
| `caddy_diesel_sample_dataset.json` | VW Caddy 2.0 TDI | flat | before 2.0.0 | diesel |
| `raval_sample_dataset.json` | CUPRA Raval (issue #70) | structured | before 2.0.0 | range unit, outdoor temperature |
| `id3_location_sample_dataset.json` | VW ID.3 (2026) | structured | 2.0.0, single user | position, `update_reason` |
| `id4_location_sample_dataset.json` | VW ID.4 (2023) | structured | 2.0.0, single user | position |
| `leon_ehybrid_location_sample_dataset.json` | SEAT Leon e-HYBRID | flat | 2.0.0, single user | parking position, `clampstate` |

Each "unmapped sensor" log entry quotes VW's
[Continuous Vehicle Data Catalog](https://vwgroupdatahuborg.github.io/EUDA/vehicle-data-catalog/continuous/)
when it knows the field: its name, unit, description and whether VW delivers it to single-user
vehicles only. For example:

```
New unmapped sensor for VSSZZZ...: field=bem_level value=0 - VW catalog: "BEM Level" (%): BEM (Battery Energy Management) Level for auxiliary battery
```

The connector ships a compact copy of the catalog (`data_catalog.json`). To refresh it after VW
publishes a new version, run `python tools/update_data_catalog.py` (it reads the catalog from the
EUDA repository, or from a local file given as argument).

## Troubleshooting

### Login failures

A failed login is retried with a growing delay (1 minute, doubling up to 1 hour), never every
minute, so the VW identity service does not lock the account. The log says what stopped it: wrong
email or password, terms to accept or a consent question to answer in a browser (see
`accept_terms_on_login`), or the identity service being unavailable.

### "The EU Data Act sign-in page was not recognised"

VW changed its sign-in pages and the connector does not know them yet. With EU Data Act 2.0.0
(live since 17 December 2026) VW moves brands one at a time to a new sign-in service
(`group.identity.vwgroup.io`): Audi, Škoda and Bentley first. The connector starts the sign-in
through the portal, like its login button, so the portal picks the service for your brand and a
later move needs no update; it only uses its own sign-in address when the portal does not answer.
Your email and password are probably fine: do not change them. The connector keeps the last known
values and tries again every 30 to 60 minutes. Update the connector when a new version is out. If
none is out yet, open an issue and paste the `Anonymized login trace` that follows the error in the
log: it lists the sign-in steps with field and cookie names only, never values, cookies or
credentials.

### More data points for single-user vehicles (EU Data Act 2.0.0)

EU Data Act 2.0.0 makes more continuous data available for vehicles with one registered main user
and no additional users (529 of the 1,569 data points in VW's
[Continuous Vehicle Data Catalog](https://github.com/VWGroupDatahubOrg/EUDA/tree/main/vehicle-data-catalog/continuous),
such as GPS position and speed). Existing data requests do not get it: end the continuous data
request on the portal and create a new one. The connector picks up the new request's
identifier on its own; new fields show up in the log as unmapped sensors until they are mapped.
At startup the connector also logs how many of the vehicle's data points VW delivers to
single-user vehicles only (`Vehicle … receives N data point(s) that VW delivers to single-user
vehicles only: …`), so you can check that the new request carries them.

## License

MIT
