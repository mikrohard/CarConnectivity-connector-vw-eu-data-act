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
- **Partial data.** Some WeConnect data points are absent (e.g. GPS location; estimated range is
  often missing). Only the data points present in a dataset are exposed.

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
| `mileage.value` / `mileage` | `vehicle.odometer` | unit from `mileage.unit` |
| `outside_temperature` / `outdoor_temperature` | `vehicle.outside_temperature` | `outside_temperature` is deci-Kelvin → °C; `outdoor_temperature` (and `outdoor_temperature.outdoor_temperature`, MEB) is already °C and only used when the former is absent |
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
| `climatisation_settings.climatisation_without_hv_power` | `climatization.settings.climatization_without_external_power` | read-only. `climatisation_settings.target_temperature` stays unmapped: its encoding is unknown (a Cupra Raval sends `110`) |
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
| `charging_state_report.charge_type` / `charging_mode` | `charging.type` (AC / DC / off) | |
| `battery_state_report.charge_rate` (+ unit) | `charging.rate` (km/h or mph) | |
| `…remaining_charging_time_complete` / `remaining_charging_time` | `charging.estimated_date_reached` | |
| `settings.target_soc` | `charging.settings.target_level` (%) | |
| `settings.auto_unlock_ac` | `charging.settings.auto_unlock` | on for `PERMANENT` and `ONCE`, off for `OFF` |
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
  `fuel_level__accuracy`, `update_reason`, `charging_state_report.profile_charge_reason`, …).
- **Climate and residual consumption** (`additional_consumptions.*`) — the data dictionary gives no
  unit, so any unit shown would be a guess.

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

## License

MIT
