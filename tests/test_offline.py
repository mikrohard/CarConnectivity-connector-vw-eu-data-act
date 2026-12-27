"""Offline tests: dataset parsing and field -> attribute mapping.

These run without any network access. The mapping test builds a real
CarConnectivity garage and exercises the connector's ``_map_dataset`` against
the sample dataset shipped by the EU Data Act portal.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest

from carconnectivity.carconnectivity import CarConnectivity
from carconnectivity.charging import Charging
from carconnectivity.charging_connector import ChargingConnector
from carconnectivity.climatization import Climatization
from carconnectivity.doors import Doors
from carconnectivity.errors import RetrievalError, TooManyRequestsError
from carconnectivity.observable import Observable
from carconnectivity.window_heating import WindowHeatings

import requests

from carconnectivity.units import Current, Energy, Heading, LatitudeLongitude, Length, Speed, Temperature

from carconnectivity_connectors.vw_eu_data_act.brands import BRANDS
from carconnectivity_connectors.vw_eu_data_act.client import (
    MAX_LOGIN_TRACE, ApiError, AuthError, EudaApiClient, LoginFlowError, PortalMovedError, _redact_path,
    format_login_trace,
)
from carconnectivity.vehicle import GenericVehicle
from carconnectivity.position import Position

from carconnectivity_connectors.vw_eu_data_act.connector import (
    Connector, _filename_timestamp, _log_euda_v2_notice, KNOWN_MAPPED_FIELDS,
    _charge_mode, _charge_mode_flat, VWEudaChargeMode,
    KEY_PRIMARY_RANGE, KEY_PRIMARY_RANGE_UNIT,
    POSITION_SOURCES, _coordinates, _read_position, _state_from_clampstate, _max_charge_current_ac,
    _charging_scenario_state, _reported_charge_mode, _target_reachability, _driving_mode,
    _state_from_update_reason,
    VWEudaReportedChargeMode, VWEudaTargetReachability, VWEudaDrivingMode,
)
from carconnectivity_connectors.vw_eu_data_act.dataset import Dataset
from carconnectivity_connectors.vw_eu_data_act.vehicle import VWEudaElectricVehicle, VWEudaVehicle

SAMPLE = os.path.join(os.path.dirname(__file__), "sample_dataset.json")
VIN = "WVWZZZE1ZLP010257"

# A minimal eGolf flat-format payload (no dotted field names).
EGOLF_VIN = "WVWZZZE1ZLP000001"
EGOLF_PAYLOAD = {
    "vin": EGOLF_VIN,
    "user_id": "173ba297-16cd-4da6-bdd7-de433cd4fdf2",
    "Data": [
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "26", "timestampUtc": "2026-05-31T14:11:43.000Z"},
        {"key": "55e0d40b-38ed-3cb5-9dcd-6193df6fc493", "dataFieldName": "cruising_range_primary_engine",
         "value": "67", "timestampUtc": "2026-05-31T14:11:43.000Z"},
        {"key": "9da735bb-c5d5-39f8-bf53-0fa2a367aa8f", "dataFieldName": "charging_state",
         "value": "charging", "timestampUtc": "2026-05-31T14:11:43.000Z"},
        {"key": "41c0805c-43e5-313e-9dfb-356cb8d20f7c", "dataFieldName": "mileage",
         "value": "100571", "timestampUtc": "2026-05-31T14:11:15.000Z"},
        {"key": "60bc0937-f5a7-3809-9535-9a7942e5dd94", "dataFieldName": "lock_state",
         "value": "locked", "timestampUtc": "2026-05-31T14:11:43.000Z"},
        {"key": "6810b781-e54a-35e8-af98-fcdefb54bac6", "dataFieldName": "outside_temperature",
         "value": "2956", "timestampUtc": "2026-05-31T14:11:15.000Z"},
    ]
}


def _load() -> Dataset:
    with open(SAMPLE, "r", encoding="utf-8") as fh:
        return Dataset.from_json(json.load(fh))


def test_dataset_parsing():
    ds = _load()
    assert ds.vin == VIN
    assert ds.value_of("mileage.value") == 116803
    assert ds.value_of("battery_state_report.soc") == 69
    assert ds.value_of("battery_state_report.charge_power") == 0.0
    assert ds.value_of("settings.target_soc") == 80
    assert ds.value_of("min_temperature") == 19.5
    assert ds.value_of("max_temperature") == 20.0
    assert ds.value_of("locked") is True
    assert ds.value_of("window_heating_state") == "WINDOW_HEATING_STATE_OFF"
    assert ds.value_of("charging_state_report.current_charge_state") == "CHARGE_STATE_NOT_READY_FOR_CHARGING"
    # captured_at is the max of the car_captured_time points
    assert ds.captured_at is not None
    assert ds.captured_at.isoformat().startswith("2026-05-29T22:59:28")


@pytest.fixture()
def connector():
    cc = CarConnectivity(config={"carConnectivity": {"connectors": []}})
    conn = Connector(connector_id="test", car_connectivity=cc,
                     config={"username": "user@example.com", "password": "secret"})
    return conn


def test_flat_data_basic_field_mapping(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "mileage.value", "value": "12345"},
        ]
    })

    connector._map_dataset(VIN, ds)

    assert garage.get_vehicle(VIN).odometer.value == 12345


def test_flat_data_multiple_fields_mapped(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "mileage.value", "value": "100"},
            {"key": "k2", "dataFieldName": "locked", "value": "true"},
            {"key": "k3", "dataFieldName": "settings.target_soc", "value": "80"},
        ]
    })

    connector._map_dataset(VIN, ds)

    v = garage.get_vehicle(VIN)
    assert v.odometer.value == 100
    assert v.doors.lock_state.value == Doors.LockState.LOCKED

    assert v.charging.settings.target_level.value == 80


@pytest.mark.parametrize("raw, expected", [
    ("AUTO_UNLOCK_AC_PERMANENT", True),
    ("AUTO_UNLOCK_AC_ONCE", True),
    ("AUTO_UNLOCK_AC_OFF", False),
    ("2", True),  # raw protobuf enum index of PERMANENT
    ("AUTO_UNLOCK_AC_INVALID", None),
    ("AUTO_UNLOCK_AC_SOMETHING_NEW", None),
])
def test_auto_unlock_maps_to_charging_settings(connector, raw, expected):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "2d7b0796-dc72-343d-b69f-4789bc0fcff2", "dataFieldName": "settings.auto_unlock_ac", "value": raw},
    ]}))

    assert garage.get_vehicle(VIN).charging.settings.auto_unlock.value is expected


def test_auto_unlock_from_real_id4_export(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _load_id4())  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).charging.settings.auto_unlock.value is True


def test_flat_data_enum_mapping(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "charging_state_report.current_charge_state",
             "value": "CHARGE_STATE_CHARGING"},
        ]
    })

    connector._map_dataset(VIN, ds)

    assert garage.get_vehicle(VIN).charging.state.value == Charging.ChargingState.CHARGING


def test_flat_data_enum_index_mapping(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "charging_state_report.current_charge_state",
             "value": "2"},
        ]
    })

    connector._map_dataset(VIN, ds)

    assert garage.get_vehicle(VIN).charging.state.value == Charging.ChargingState.CHARGING


def test_flat_data_unit_resolution(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "mileage.value", "value": "100"},
            {"key": "k2", "dataFieldName": "mileage.unit", "value": "MILES"},
        ]
    })

    connector._map_dataset(VIN, ds)

    assert garage.get_vehicle(VIN).odometer.unit == Length.MI


def test_flat_data_unknown_field_ignored(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "this_field_does_not_exist", "value": "42"},
            {"key": "k2", "dataFieldName": "mileage.value", "value": "100"},
        ]
    })

    connector._map_dataset(VIN, ds)

    assert garage.get_vehicle(VIN).odometer.value == 100


def test_mapping(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    connector._map_dataset(VIN, _load())  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    # EV promotion happened
    assert isinstance(vehicle, VWEudaElectricVehicle)

    assert vehicle.odometer.value == 116803
    assert vehicle.odometer.unit.value == "km"
    assert vehicle.doors.lock_state.value == Doors.LockState.LOCKED
    assert vehicle.window_heatings.heating_state.value == WindowHeatings.HeatingState.OFF

    drive = vehicle.get_electric_drive()
    assert drive is not None
    assert drive.level.value == 69
    assert drive.battery.temperature_min.value == 19.5
    assert drive.battery.temperature_max.value == 20.0

    assert vehicle.charging.power.value == 0.0
    assert vehicle.charging.state.value == Charging.ChargingState.OFF
    assert vehicle.charging.settings.target_level.value == 80
    # estimated range is absent from this dataset -> stays unset
    assert drive.range.value is None


def test_update_vehicles_flushes_transaction(connector):
    """update_vehicles() must call transaction_end() so the mqtt_homeassistant
    plugin's on_transaction_end discovery observer fires. Without it, HA entities
    stay 'unavailable'. This guards against regressing that fix."""
    cc = connector.car_connectivity
    garage = cc.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    # An on_transaction_end ENABLED observer (same registration the HA plugin uses).
    fired = []
    cc.add_observer(lambda element, flags: fired.append(flags),
                    Observable.ObserverEvent.ENABLED,
                    on_transaction_end=True)

    # Stub the API client so update_vehicles() runs fully offline.
    payload = json.load(open(SAMPLE, "r", encoding="utf-8"))

    class _FakeClient:
        def get_metadata(self, vin):
            return {"Identifier": "ident"}

        def list_datasets(self, vin, identifier):
            return [{"name": "20260530104136_%s.zip" % vin,
                     "createdOn": "2026-05-30T10:41:36Z"}]

        def download_dataset(self, vin, identifier, name):
            return payload

    connector.client = _FakeClient()

    connector.update_vehicles()

    # The on_transaction_end observer fired (discovery would be (re)published).
    assert fired, "transaction_end() was not called; HA discovery would not refresh"
    assert garage.get_vehicle(VIN).odometer.value == 116803


def test_by_field_picks_smallest_uuid_deterministically():
    """A curated field can appear several times under different UUIDs with
    conflicting values; the portal does not order the array. by_field() must
    return the entry with the smallest UUID so the mapped attribute tracks the
    same data point across refreshes instead of flip-flopping."""
    data = [
        {"key": "cccc", "dataFieldName": "charging_state_report.current_charge_state",
         "value": "CHARGE_STATE_CHARGING"},
        {"key": "aaaa", "dataFieldName": "charging_state_report.current_charge_state",
         "value": "CHARGE_STATE_OFF"},
        {"key": "bbbb", "dataFieldName": "charging_state_report.current_charge_state",
         "value": "CHARGE_STATE_ERROR"},
    ]
    # smallest UUID ("aaaa") wins regardless of array order
    assert Dataset.from_json({"vin": VIN, "Data": data}).value_of(
        "charging_state_report.current_charge_state") == "CHARGE_STATE_OFF"
    assert Dataset.from_json({"vin": VIN, "Data": list(reversed(data))}).value_of(
        "charging_state_report.current_charge_state") == "CHARGE_STATE_OFF"


def test_by_field_prefers_freshest_timestamp():
    """When a field appears several times, the reading with the latest
    timestampUtc wins, even if a staler reading has a smaller UUID (which the
    old smallest-UUID rule would have picked)."""
    data = [
        {"key": "aaaa", "dataFieldName": "oil_level_actual_level",
         "value": "100.0", "timestampUtc": "2026-06-23T15:14:12.000Z"},
        {"key": "zzzz", "dataFieldName": "oil_level_actual_level",
         "value": "87.5", "timestampUtc": "2026-06-25T10:37:14.000Z"},
    ]
    assert Dataset.from_json({"vin": VIN, "Data": data}).value_of("oil_level_actual_level") == 87.5


def test_merge_prefers_freshest_timestamp_regardless_of_list_order():
    """A stale reading in a later-listed dataset must not override a fresher one.
    Reproduces the oil-level bug: oil 100.0 measured 2026-06-23 must lose to oil
    87.5 measured 2026-06-25 whatever the merge order."""
    fresh = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "oil_level_actual_level",
         "value": "87.5", "timestampUtc": "2026-06-25T10:37:14.000Z"},
    ]})
    stale = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k2", "dataFieldName": "oil_level_actual_level",
         "value": "100.0", "timestampUtc": "2026-06-23T15:14:12.000Z"},
    ]})
    assert Dataset.merge([fresh, stale]).value_of("oil_level_actual_level") == 87.5
    assert Dataset.merge([stale, fresh]).value_of("oil_level_actual_level") == 87.5


def test_merge_timestampless_field_keeps_list_order():
    """Fields without timestampUtc keep the previous behaviour: the later dataset
    in list order wins (no regression for timestamp-less fields)."""
    first = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "charging_state", "value": "off"},
    ]})
    second = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k2", "dataFieldName": "charging_state", "value": "charging"},
    ]})
    assert Dataset.merge([first, second]).value_of("charging_state") == "charging"


def test_filename_timestamp_both_layouts():
    """createdOn-less listings fall back to the filename timestamp; both
    "TIMESTAMP_VIN.zip" and "VIN_TIMESTAMP.zip" layouts must parse, else the
    newest-dataset sort collapses and the wrong dataset can be selected."""
    ts_first = _filename_timestamp("20260530104136_%s.zip" % VIN)
    ts_last = _filename_timestamp("%s_20260530104136.zip" % VIN)
    assert ts_first is not None and ts_last is not None
    assert ts_first == ts_last
    assert ts_first.isoformat().startswith("2026-05-30T10:41:36")
    # no parseable segment -> None (sort falls back to datetime.min)
    assert _filename_timestamp("no_content_found.zip") is None


def test_mileage_unit_resolved_from_companion_field(connector):
    """Vehicles reporting in miles expose a mileage.unit enum; the odometer unit
    must follow it instead of being hardcoded to km."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": "72580"},
        {"key": "k2", "dataFieldName": "mileage.unit", "value": "MILES"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    assert vehicle.odometer.value == 72580
    assert vehicle.odometer.unit == Length.MI


def test_mileage_unit_defaults_to_km_when_absent(connector):
    """Without a mileage.unit companion field, the odometer stays in km."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": "116803"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).odometer.unit == Length.KM


def test_enum_integer_index_resolves_to_label():
    """Enum fields occasionally arrive as the raw protobuf integer index instead
    of the label; value_of() must resolve it back to the documented label."""
    ds = Dataset.from_json({"vin": VIN, "Data": [
        # index 2 of current_charge_state -> CHARGE_STATE_CHARGING_HV_BATTERY
        {"key": "k1", "dataFieldName": "charging_state_report.current_charge_state", "value": "2"},
        # index 1 of window_heating_state -> WINDOW_HEATING_STATE_ON
        {"key": "k2", "dataFieldName": "window_heating_state", "value": "1"},
    ]})
    assert ds.value_of("charging_state_report.current_charge_state") == "CHARGE_STATE_CHARGING_HV_BATTERY"
    assert ds.value_of("window_heating_state") == "WINDOW_HEATING_STATE_ON"
    # string labels still pass through untouched
    ds2 = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "charging_state_report.current_charge_state",
         "value": "CHARGE_STATE_READY_FOR_CHARGING"},
    ]})
    assert ds2.value_of("charging_state_report.current_charge_state") == "CHARGE_STATE_READY_FOR_CHARGING"
    # out-of-range index and non-enum integer fields are left as-is
    ds3 = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "charging_state_report.current_charge_state", "value": "99"},
        {"key": "k2", "dataFieldName": "mileage.value", "value": "116803"},
    ]})
    assert ds3.value_of("charging_state_report.current_charge_state") == 99
    assert ds3.value_of("mileage.value") == 116803


def test_enum_integer_index_maps_to_charging_state(connector):
    """An integer charge-state index resolves to its label and then maps onto the
    CarConnectivity charging enum (index 2 -> CHARGING)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k0", "dataFieldName": "battery_state_report.soc", "value": "55"},
        {"key": "k1", "dataFieldName": "charging_state_report.current_charge_state", "value": "2"},
        {"key": "k2", "dataFieldName": "window_heating_state", "value": "1"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    assert vehicle.charging.state.value == Charging.ChargingState.CHARGING
    assert vehicle.window_heatings.heating_state.value == WindowHeatings.HeatingState.ON


def test_connector_accepts_initialization_kwarg():
    """Newer carconnectivity cores pass an ``initialization`` kwarg when loading
    connectors. The connector must accept it without raising (issue #1):
    previously it forwarded the kwarg to a base __init__ that rejects it,
    raising "TypeError: ...__init__() got an unexpected keyword argument
    'initialization'"."""
    cc = CarConnectivity(config={"carConnectivity": {"connectors": []}})
    conn = Connector(connector_id="test-init", car_connectivity=cc,
                     config={"username": "user@example.com", "password": "secret"},
                     initialization={})
    assert conn is not None


def test_network_errors_become_apierror():
    """Transient requests failures must surface as ApiError (which the background
    loop retries), not raw ConnectionError (which crashed the worker thread)."""
    client = EudaApiClient(email="u", password="p")
    client._logged_in = True  # skip login for this unit test

    def _boom(*args, **kwargs):
        raise requests.exceptions.ConnectionError(
            "('Connection aborted.', RemoteDisconnected(...))")

    client._session.get = _boom

    with pytest.raises(ApiError):
        client.list_datasets("WVWZZZE1ZLP010257", "ident")
    with pytest.raises(ApiError):
        client.download_dataset("WVWZZZE1ZLP010257", "ident", "x.zip")


def _http_response(status_code, headers=None):
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    return response


def test_json_get_raises_too_many_requests_for_http_429(monkeypatch):
    """Real 429s were seen on the listing endpoint (PR #43): they must reach the
    back-off instead of the generic one-minute retry."""
    client = EudaApiClient(email="user@example.com", password="secret")
    monkeypatch.setattr(client, "_session_get", lambda *_args, **_kwargs: _http_response(429))

    with pytest.raises(TooManyRequestsError) as err:
        client._get_json("https://example.invalid/data", _retry=False)  # pylint: disable=protected-access
    assert err.value.retry_after is None


def test_download_raises_too_many_requests_for_http_429(monkeypatch):
    client = EudaApiClient(email="user@example.com", password="secret")
    monkeypatch.setattr(client, "ensure_login", lambda: None)
    monkeypatch.setattr(client, "_session_get",
                        lambda *_args, **_kwargs: _http_response(429, {"Retry-After": "120"}))

    with pytest.raises(TooManyRequestsError) as err:
        client.download_dataset(VIN, "identifier", "dataset.zip")
    assert err.value.retry_after == 120


def test_retry_after_http_date_is_converted_to_seconds(monkeypatch):
    client = EudaApiClient(email="user@example.com", password="secret")
    when = (datetime.now(tz=timezone.utc) + timedelta(minutes=5)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    monkeypatch.setattr(client, "_session_get",
                        lambda *_args, **_kwargs: _http_response(429, {"Retry-After": when}))

    with pytest.raises(TooManyRequestsError) as err:
        client._get_json("https://example.invalid/data", _retry=False)  # pylint: disable=protected-access
    assert 240 <= err.value.retry_after <= 300


def test_json_get_keeps_other_http_errors_generic(monkeypatch):
    client = EudaApiClient(email="user@example.com", password="secret")
    monkeypatch.setattr(client, "_session_get", lambda *_args, **_kwargs: _http_response(500))

    with pytest.raises(ApiError):
        client._get_json("https://example.invalid/data", _retry=False)  # pylint: disable=protected-access


def test_historical_recon_propagates_rate_limits(connector):
    """The optional historical path must not swallow account rate limits."""
    connector.active_config["historical"] = True

    class _RateLimitedClient:
        def get_metadata(self, vin, request_type="partial"):
            raise TooManyRequestsError("HTTP 429")

    connector.client = _RateLimitedClient()

    with pytest.raises(TooManyRequestsError):
        connector._historical_recon(VIN)  # pylint: disable=protected-access


def test_bootstrap_resumes_after_rate_limit(connector):
    """A 429 mid-bootstrap must not throw away what was already downloaded: the
    next attempt only fetches the files it does not have yet (PR #43)."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    payload = json.load(open(SAMPLE, "r", encoding="utf-8"))
    names = ["2026053010%02d00_%s.zip" % (minute, VIN) for minute in (0, 15, 30)]

    class _FakeClient:
        def __init__(self):
            self.listing = names
            self.downloads = []
            self.limit_on = names[1]

        def list_datasets(self, vin, identifier):
            return [{"name": n, "createdOn": "2026-05-30T10:%s:00Z" % n[10:12]} for n in self.listing]

        def download_dataset(self, vin, identifier, name):
            if name == self.limit_on:
                self.limit_on = None
                raise TooManyRequestsError("Download -> HTTP 429")
            self.downloads.append(name)
            return payload

    fake = _FakeClient()
    connector.client = fake
    connector._identifiers[VIN] = "ident"  # pylint: disable=protected-access

    with pytest.raises(TooManyRequestsError):
        connector._update_vehicle(VIN)  # pylint: disable=protected-access
    assert fake.downloads == [names[0]]
    assert VIN not in connector._bootstrapped  # pylint: disable=protected-access

    # A new file arrives before the retry; the first one must not be fetched again.
    fake.listing = names + ["20260530104500_%s.zip" % VIN]
    connector._update_vehicle(VIN)  # pylint: disable=protected-access

    assert fake.downloads == [names[0], names[1], names[2], fake.listing[-1]]
    assert VIN in connector._bootstrapped  # pylint: disable=protected-access
    assert connector._bootstrap_partial == {}  # pylint: disable=protected-access


def test_bootstrap_resume_drops_files_that_left_the_portal_window(connector):
    """Files downloaded before a 429 that are no longer listed on the retry are
    not merged back in: the bootstrap follows the current listing."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    payload = json.load(open(SAMPLE, "r", encoding="utf-8"))
    gone = "20260530100000_%s.zip" % VIN
    kept = "20260530101500_%s.zip" % VIN
    merged_inputs = []
    original_merge = Dataset.merge

    class _FakeClient:
        def __init__(self):
            self.listing = [gone, kept]
            self.limited = True

        def list_datasets(self, vin, identifier):
            return [{"name": n, "createdOn": "2026-05-30T10:%s:00Z" % n[10:12]} for n in self.listing]

        def download_dataset(self, vin, identifier, name):
            if name == kept and self.limited:
                self.limited = False
                raise TooManyRequestsError("Download -> HTTP 429")
            return payload

    fake = _FakeClient()
    connector.client = fake
    connector._identifiers[VIN] = "ident"  # pylint: disable=protected-access
    with pytest.raises(TooManyRequestsError):
        connector._update_vehicle(VIN)  # pylint: disable=protected-access
    assert gone in connector._bootstrap_partial[VIN]  # pylint: disable=protected-access

    fake.listing = [kept]
    Dataset.merge = staticmethod(lambda datasets: merged_inputs.append(len(datasets)) or original_merge(datasets))
    try:
        connector._update_vehicle(VIN)  # pylint: disable=protected-access
    finally:
        Dataset.merge = original_merge
    assert merged_inputs == [1]


def test_background_loop_backs_off_on_rate_limit(connector):
    """The loop honours Retry-After (with a one-minute floor) and falls back to
    15 minutes when the portal sends none."""
    waits = []

    class _Stop:
        def __init__(self, rounds):
            self.rounds = rounds

        def clear(self):
            pass

        def is_set(self):
            return self.rounds <= 0

        def set(self):
            self.rounds = 0

        def wait(self, seconds):
            waits.append(seconds)
            self.rounds -= 1

    for retry_after, expected in ((None, 900), (120, 120), (5, 60)):
        def _limited(retry_after=retry_after):
            raise TooManyRequestsError("HTTP 429", retry_after=retry_after)
        connector.fetch_all = _limited
        connector._stop_event = _Stop(1)  # pylint: disable=protected-access
        connector._background_loop()  # pylint: disable=protected-access
        assert waits[-1] == expected


def test_background_loop_backs_off_on_login_failures(connector):
    """#49: a login failure does not heal by itself, so consecutive failures
    back off exponentially (1 min doubling, capped at 1 h) instead of rerunning
    the login every minute; a successful update resets the back-off."""
    waits = []
    outcomes = iter([False] * 8 + [True, False])

    class _Stop:
        def __init__(self, rounds):
            self.rounds = rounds

        def clear(self):
            pass

        def is_set(self):
            return self.rounds <= 0

        def set(self):
            self.rounds = 0

        def wait(self, seconds):
            waits.append(seconds)
            self.rounds -= 1

    def _attempt():
        if not next(outcomes):
            raise AuthError("Login failed - check email and password")
    connector.fetch_all = _attempt
    connector.update_vehicles = _attempt
    connector._stop_event = _Stop(10)  # pylint: disable=protected-access
    connector._background_loop()  # pylint: disable=protected-access
    assert waits[:8] == [60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert waits[9] == 60


class _CountingStop:
    """Stop event that ends the background loop after ``rounds`` waits."""

    def __init__(self, rounds, waits):
        self.rounds = rounds
        self.waits = waits

    def clear(self):
        pass

    def is_set(self):
        return self.rounds <= 0

    def set(self):
        self.rounds = 0

    def wait(self, seconds):
        self.waits.append(seconds)
        self.rounds -= 1


def test_background_loop_waits_longer_when_the_login_flow_changed(connector, caplog):
    """Unrecognised sign-in pages (EU Data Act 2.0.0 "IDK" change) are not the
    password and only an update fixes them: at least 30 min between attempts,
    a message saying so, and the anonymized trace logged once per distinct
    trace, not on every retry."""
    waits = []
    trace = [{"step": "sign-in page", "status": 200, "url": "identity.vwgroup.io/new/login",
              "fields": ["otp"], "markers": {"forms": 1}}]

    def _attempt():
        err = LoginFlowError("Could not parse the sign-in form (fields found: ['otp'])")
        err.trace = trace
        raise err
    connector.fetch_all = _attempt
    connector.update_vehicles = _attempt
    connector._stop_event = _CountingStop(8, waits)  # pylint: disable=protected-access
    with caplog.at_level(logging.ERROR, logger="carconnectivity.connectors.vw_eu_data_act"):
        connector._background_loop()  # pylint: disable=protected-access

    assert waits == [1800, 1800, 1800, 1800, 1800, 1920, 3600, 3600]
    messages = [record.getMessage() for record in caplog.records]
    assert sum("sign-in page was not recognised" in m for m in messages) == 8
    assert all("probably fine" in m for m in messages if "not recognised" in m)
    assert sum("Anonymized login trace" in m for m in messages) == 1
    assert "identity.vwgroup.io/new/login" in next(m for m in messages if "Anonymized login trace" in m)


def test_euda_v2_notice_is_logged_only_around_the_release(caplog):
    """The startup heads-up about EU Data Act 2.0.0 (as vwgroup-connect-ha
    shows it) is logged before February 2027 and dropped afterwards."""
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        _log_euda_v2_notice(datetime(2026, 12, 12, tzinfo=timezone.utc))
        _log_euda_v2_notice(datetime(2027, 2, 1, tzinfo=timezone.utc))
    messages = [record.getMessage() for record in caplog.records if "EU Data Act 2.0.0" in record.getMessage()]
    assert len(messages) == 1
    assert "not your password" in messages[0] and "one registered main user" in messages[0]


def test_login_failure_while_refreshing_the_identifier_reaches_the_back_off(connector):
    """A session that expires mid-cycle with a broken login must not be
    swallowed as "no identifier": every further call would log in again."""
    calls = []

    class _FakeClient:
        def get_metadata(self, vin, request_type="partial"):
            calls.append("metadata")
            raise LoginFlowError("Login did not complete")

        def list_datasets(self, vin, identifier):
            calls.append("list")
            raise LoginFlowError("Login did not complete")

    connector.client = _FakeClient()
    with pytest.raises(LoginFlowError):
        connector._update_vehicle(VIN)  # pylint: disable=protected-access
    connector._identifiers[VIN] = "ident"  # pylint: disable=protected-access
    with pytest.raises(LoginFlowError):
        connector._update_vehicle(VIN)  # pylint: disable=protected-access
    assert calls == ["metadata", "list"]


def test_bootstrap_stops_on_a_login_failure(connector):
    """A failed re-login during the bootstrap is not a broken file: it stops
    the bootstrap (resumed later, like a rate limit) instead of running one
    login per remaining file."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    names = ["2026053010%02d00_%s.zip" % (minute, VIN) for minute in (0, 15, 30)]
    downloads = []

    class _FakeClient:
        def list_datasets(self, vin, identifier):
            return [{"name": n, "createdOn": "2026-05-30T10:%s:00Z" % n[10:12]} for n in names]

        def download_dataset(self, vin, identifier, name):
            downloads.append(name)
            raise AuthError("Login failed - check email and password")

    connector.client = _FakeClient()
    connector._identifiers[VIN] = "ident"  # pylint: disable=protected-access
    with pytest.raises(AuthError):
        connector._update_vehicle(VIN)  # pylint: disable=protected-access
    assert downloads == [names[0]]
    assert VIN not in connector._bootstrapped  # pylint: disable=protected-access


def test_list_vehicles_stops_on_a_login_failure(monkeypatch):
    """A failed re-login while fetching nicknames is not a missing nickname:
    it stops the listing instead of logging in once per vehicle."""
    client = EudaApiClient(email="u", password="p")
    client._logged_in = True  # pylint: disable=protected-access
    relations = []
    monkeypatch.setattr(client, "_get_json", lambda path, **kw: {"vehicles": [
        {"vin": "WVWZZZE1ZLP010257"}, {"vin": "WVWZZZE1ZLP010258"}]})

    def _relation(vin):
        relations.append(vin)
        raise LoginFlowError("Login did not complete")
    monkeypatch.setattr(client, "get_relation", _relation)
    with pytest.raises(LoginFlowError):
        client.list_vehicles()
    assert relations == ["WVWZZZE1ZLP010257"]


def test_historical_recon_propagates_login_failures(connector):
    connector.active_config["historical"] = True

    class _FakeClient:
        def get_metadata(self, vin, request_type="partial"):
            raise LoginFlowError("Login did not complete")

    connector.client = _FakeClient()
    with pytest.raises(LoginFlowError):
        connector._historical_recon(VIN)  # pylint: disable=protected-access


def test_charge_type_rate_and_remaining_time_mapped(connector):
    """The curated charging fields ported from the HA integration (charge type,
    charge rate, remaining time) map onto native CarConnectivity attributes."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k0", "dataFieldName": "battery_state_report.soc", "value": "55"},
        {"key": "kc", "dataFieldName": "car_captured_time", "value": "2026-05-29T22:59:28Z"},
        {"key": "k1", "dataFieldName": "charging_state_report.charge_type", "value": "CHARGE_TYPE_DC"},
        {"key": "k2", "dataFieldName": "battery_state_report.charge_rate", "value": "120"},
        {"key": "k3", "dataFieldName": "battery_state_report.charge_rate_unit",
         "value": "CHARGE_RATE_UNIT_KM_PER_H"},
        {"key": "k4", "dataFieldName": "battery_state_report.remaining_charging_time_complete",
         "value": "1800s"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    assert vehicle.charging.type.value == Charging.ChargingType.DC
    assert vehicle.charging.rate.value == 120
    assert vehicle.charging.rate.unit == Speed.KMH
    # remaining 1800s after the 22:59:28 capture -> 23:29:28
    assert vehicle.charging.estimated_date_reached.value.isoformat().startswith("2026-05-29T23:29:28")


def test_charge_rate_per_minute_and_miles_normalised(connector):
    """A per-minute / miles charge rate is converted to a per-hour mph speed."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k0", "dataFieldName": "battery_state_report.soc", "value": "55"},
        {"key": "k1", "dataFieldName": "battery_state_report.charge_rate", "value": "2"},
        {"key": "k2", "dataFieldName": "battery_state_report.charge_rate_unit",
         "value": "CHARGE_RATE_UNIT_MILES_PER_MIN"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    assert vehicle.charging.rate.value == 120  # 2 mi/min * 60
    assert vehicle.charging.rate.unit == Speed.MPH


def test_charge_type_integer_index_resolves(connector):
    """charge_type delivered as a raw protobuf index resolves to its label and
    maps onto the charging-type enum (index 2 -> AC)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k0", "dataFieldName": "battery_state_report.soc", "value": "55"},
        {"key": "k1", "dataFieldName": "charging_state_report.charge_type", "value": "2"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).charging.type.value == Charging.ChargingType.AC


class _RefreshFakeClient:
    """Fake client whose list endpoint heals once the identifier is refreshed."""

    def __init__(self, good_id, behaviour):
        self.good_id = good_id
        self.behaviour = behaviour  # "error" or "empty" for the stale identifier
        self.metadata_calls = 0
        self.payload = json.load(open(SAMPLE, "r", encoding="utf-8"))

    def get_metadata(self, vin):
        self.metadata_calls += 1
        return {"Identifier": self.good_id}

    def list_datasets(self, vin, identifier):
        if identifier == self.good_id:
            return [{"name": "20260530104136_%s.zip" % vin,
                     "createdOn": "2026-05-30T10:41:36Z"}]
        if self.behaviour == "error":
            raise ApiError("GET list -> HTTP 500")
        return []  # stale identifier returns an empty listing

    def download_dataset(self, vin, identifier, name):
        assert identifier == self.good_id, "download must use the refreshed identifier"
        return self.payload


@pytest.mark.parametrize("behaviour", ["error", "empty"])
def test_self_heals_stale_identifier(connector, behaviour):
    """A recreated portal subscription assigns a new identifier; the stored one
    goes stale and the listing errors or returns empty. The connector must
    re-fetch the identifier and retry once, recovering without a reload (#13)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    connector.client = _RefreshFakeClient(good_id="new-ident", behaviour=behaviour)
    connector._identifiers[VIN] = "stale-ident"  # pylint: disable=protected-access

    created = connector._update_vehicle(VIN)  # pylint: disable=protected-access

    assert created is not None
    assert connector._identifiers[VIN] == "new-ident"  # pylint: disable=protected-access
    assert connector.client.metadata_calls == 1
    assert garage.get_vehicle(VIN).odometer.value == 116803


def test_no_content_latest_interval_reschedules_to_next_interval(connector):
    """A "no content" zip for the latest interval means there is simply no data
    this interval - not that the dataset is overdue. The next poll must be ~15
    min after that zip, not the ~1-min retry, and the unchanged older content
    must not be re-downloaded."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    now = datetime.now(tz=timezone.utc)
    older_name = "20260101000000_%s.zip" % VIN
    # Pretend the older content dataset was already mapped on a previous cycle.
    connector._identifiers[VIN] = "ident"  # pylint: disable=protected-access
    connector._last_dataset[VIN] = older_name  # pylint: disable=protected-access
    connector._bootstrapped.add(VIN)  # pylint: disable=protected-access

    class _FakeClient:
        def list_datasets(self, vin, identifier):
            return [
                {"name": older_name, "createdOn": (now - timedelta(minutes=30)).isoformat()},
                {"name": "%s_no_content_found.zip" % vin,
                 "createdOn": (now - timedelta(minutes=2)).isoformat()},
            ]

        def download_dataset(self, vin, identifier, name):
            raise AssertionError("must not re-download the unchanged content dataset")

    connector.client = _FakeClient()
    connector.update_vehicles()

    # newest entry was ~2 min ago -> next due ~13 min out, well above the 1-min retry.
    assert connector.interval.value > timedelta(minutes=10)


def test_no_datasets_at_all_uses_configured_interval(connector):
    """An empty listing (e.g. still provisioning) has no cadence to schedule
    from, so the connector falls back to its configured polling interval rather
    than polling every minute indefinitely (PR #43)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)
    connector._identifiers[VIN] = "ident"  # pylint: disable=protected-access

    class _FakeClient:
        def get_metadata(self, vin):
            return {"Identifier": "ident"}  # refresh finds no new identifier

        def list_datasets(self, vin, identifier):
            return []

    connector.client = _FakeClient()
    connector.update_vehicles()

    assert connector.interval.value == timedelta(seconds=connector.active_config["interval"])


def test_overdue_dataset_keeps_short_retry(connector):
    """A late delivery has a cadence to catch up with: keep the one-minute retry
    so it is picked up as soon as it lands."""
    connector._reschedule([datetime.now(tz=timezone.utc) - timedelta(minutes=1)])  # pylint: disable=protected-access

    assert connector.interval.value == timedelta(minutes=1)


def test_future_dataset_target_keeps_cadence_schedule(connector):
    """A future delivery target still takes precedence over any fallback."""
    connector._reschedule([datetime.now(tz=timezone.utc) + timedelta(minutes=5)])  # pylint: disable=protected-access

    assert timedelta(minutes=4, seconds=59) < connector.interval.value <= timedelta(minutes=5)


def test_dataset_merge_latest_per_field():
    ds1 = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": "100"},
        {"key": "k2", "dataFieldName": "locked", "value": "true"},
    ]})
    ds2 = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k3", "dataFieldName": "mileage.value", "value": "200"},
        {"key": "k4", "dataFieldName": "battery_state_report.soc", "value": "80"},
    ]})
    merged = Dataset.merge([ds1, ds2])
    assert merged.vin == VIN
    assert merged.value_of("mileage.value") == 200
    assert merged.value_of("locked") is True
    assert merged.value_of("battery_state_report.soc") == 80


def test_dataset_merge_rejects_empty():
    with pytest.raises(ValueError, match="Cannot merge empty"):
        Dataset.merge([])


def test_dataset_field_names():
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": "100"},
        {"key": "k2", "dataFieldName": "locked", "value": "true"},
    ]})
    assert ds.field_names == {"mileage.value", "locked"}


def test_known_mapped_fields_contains_mapped_fields():
    assert "mileage.value" in KNOWN_MAPPED_FIELDS
    assert "locked" in KNOWN_MAPPED_FIELDS
    assert "battery_state_report.soc" in KNOWN_MAPPED_FIELDS
    assert "charging_state_report.current_charge_state" in KNOWN_MAPPED_FIELDS
    assert "window_heating_state" in KNOWN_MAPPED_FIELDS
    assert "settings.target_soc" in KNOWN_MAPPED_FIELDS
    assert "min_temperature" in KNOWN_MAPPED_FIELDS
    assert "max_temperature" in KNOWN_MAPPED_FIELDS
    assert "battery_state_report.charge_power" in KNOWN_MAPPED_FIELDS
    assert "range" in KNOWN_MAPPED_FIELDS
    # Curated charging fields and flat-format (eGolf) fields are mapped too, so
    # they must not be reported as "new unmapped sensor".
    assert "charging_state_report.charge_type" in KNOWN_MAPPED_FIELDS
    assert "battery_state_report.charge_rate" in KNOWN_MAPPED_FIELDS
    assert "battery_state_report.charge_rate_unit" in KNOWN_MAPPED_FIELDS
    assert "battery_state_report.remaining_charging_time_complete" in KNOWN_MAPPED_FIELDS
    assert "state_of_charge" in KNOWN_MAPPED_FIELDS
    assert "cruising_range_primary_engine" in KNOWN_MAPPED_FIELDS
    assert "mileage" in KNOWN_MAPPED_FIELDS
    assert "battery_level_HV.value" in KNOWN_MAPPED_FIELDS
    assert "battery_level_HV.state" in KNOWN_MAPPED_FIELDS


def test_egolf_flat_fields_not_flagged_unmapped(caplog):
    """The eGolf flat-format payload's mapped fields must not trigger the
    'new unmapped sensor' notice."""
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(EGOLF_VIN, Dataset.from_json(EGOLF_PAYLOAD))  # pylint: disable=protected-access
    assert "state_of_charge" not in caplog.text
    assert "cruising_range_primary_engine" not in caplog.text


def test_unmapped_field_detection(caplog):
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "some_new_sensor", "value": "42"},
    ]})
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(VIN, ds)
    assert "New unmapped sensor for" in caplog.text
    assert "some_new_sensor" in caplog.text


# --- VW's Continuous Vehicle Data Catalog (EU Data Act 2.0.0) ----------------

HV_SOC_KEY = "f89ed652-d104-3fa6-b7e2-ab7543309e7b"          # hv_soc, issue #74
CURRENT_SOC_KEY = "0a18a053-b4b0-3db1-be44-a6c5dba629b1"     # single-user vehicles only
OUTSIDE_TEMPERATURE_KEY = "6810b781-e54a-35e8-af98-fcdefb54bac6"


def test_shipped_catalog_matches_vw_2_0_0():
    """The shipped copy of VW's catalog: version 2.0.0, 1,569 data points of
    which 529 for single-user vehicles only, looked up by the dataset key."""
    from carconnectivity_connectors.vw_eu_data_act import catalog  # pylint: disable=import-outside-toplevel
    points = catalog._load()  # pylint: disable=protected-access
    assert catalog.catalog_version() == "2.0.0"
    assert len(points) == 1569
    assert sum(1 for entry in points.values() if entry.single_user) == 529
    hv_soc = catalog.lookup(HV_SOC_KEY)
    assert (hv_soc.name, hv_soc.unit, hv_soc.datatype, hv_soc.single_user) == ("HV SOC", "%", "int", False)
    assert catalog.lookup(CURRENT_SOC_KEY).single_user
    assert catalog.lookup("not-a-key") is None and catalog.lookup(None) is None


def test_catalog_entry_summary_is_one_short_line():
    from carconnectivity_connectors.vw_eu_data_act.catalog import (  # pylint: disable=import-outside-toplevel
        MAX_DESCRIPTION, CatalogEntry, lookup)
    assert lookup(OUTSIDE_TEMPERATURE_KEY).summary() == \
        '"Outside temperature" (dK): Temperature outside the vehicle in deci-Kelvin'
    assert "[single-user vehicles only]" in lookup(CURRENT_SOC_KEY).summary()
    long_entry = CatalogEntry("X", "", "int", False, "word " * 100)
    summary = long_entry.summary()
    assert "\n" not in summary and summary.endswith("...")
    assert len(summary) <= len('"X": ') + MAX_DESCRIPTION


def test_unmapped_field_quotes_the_vw_catalog(caplog):
    """An unmapped field whose key VW's catalog knows is logged with its
    official name, unit and description, so a report needs no guessing."""
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": HV_SOC_KEY, "dataFieldName": "hv_soc", "value": "85"},
        {"key": "k1", "dataFieldName": "some_new_sensor", "value": "42"},
    ]})
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(VIN, ds)  # pylint: disable=protected-access
    lines = [record.getMessage() for record in caplog.records]
    assert any(line.startswith(f"New unmapped sensor for {VIN}: field=hv_soc value=85 - VW catalog: \"HV SOC\" (%)")
               for line in lines)
    assert f"New unmapped sensor for {VIN}: field=some_new_sensor value=42" in lines


def test_single_user_fields_are_counted(caplog):
    """EU Data Act 2.0.0: the bootstrap says how many delivered fields VW
    reserves for single-user vehicles, and says nothing when there are none."""
    with_single_user = Dataset.from_json({"vin": VIN, "Data": [
        {"key": CURRENT_SOC_KEY, "dataFieldName": "current_soc", "value": "57"},
        {"key": HV_SOC_KEY, "dataFieldName": "hv_soc", "value": "60"},
    ]})
    without = Dataset.from_json({"vin": VIN, "Data": [
        {"key": HV_SOC_KEY, "dataFieldName": "hv_soc", "value": "60"}]})
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._log_single_user_fields(VIN, without)  # pylint: disable=protected-access
        assert "single-user" not in caplog.text
        Connector._log_single_user_fields(VIN, with_single_user)  # pylint: disable=protected-access
    assert f"Vehicle {VIN} receives 1 data point(s) that VW delivers to single-user vehicles only: current_soc" \
        in caplog.text


def test_missing_catalog_only_drops_the_descriptions(monkeypatch, caplog):
    """Without a readable catalog copy every lookup is empty and the unmapped
    sensor line keeps its former shape."""
    from carconnectivity_connectors.vw_eu_data_act import catalog  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(catalog, "_points", None)
    monkeypatch.setattr(catalog, "CATALOG_FILE", "missing_catalog.json")
    assert catalog.lookup(HV_SOC_KEY) is None
    ds = Dataset.from_json({"vin": VIN, "Data": [{"key": HV_SOC_KEY, "dataFieldName": "hv_soc", "value": "85"}]})
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(VIN, ds)  # pylint: disable=protected-access
    assert f"New unmapped sensor for {VIN}: field=hv_soc value=85" in [r.getMessage() for r in caplog.records]
    monkeypatch.setattr(catalog, "_points", None)  # reload the real copy for later tests


def test_catalog_tool_compacts_vw_json():
    """tools/update_data_catalog.py keeps key, name, unit (VW's "no unit"
    placeholders dropped), type, single-user flag and description."""
    import importlib.util  # pylint: disable=import-outside-toplevel
    path = os.path.join(os.path.dirname(__file__), "..", "tools", "update_data_catalog.py")
    spec = importlib.util.spec_from_file_location("update_data_catalog", path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    table = tool.compact({"catalogVersion": "9.9.9", "dataCategory": "continuous", "sourceFile": "x.csv",
                          "dataPoints": [
                              {"key": "b", "name": "B", "unit": "'-", "datatype": "String",
                               "availability": "Independent of User Configuration", "description": " a\n b "},
                              {"key": "a", "name": "A", "unit": "km", "datatype": "int",
                               "availability": "Single-User Vehicle Only", "description": "d"}]})
    assert table["catalogVersion"] == "9.9.9"
    assert list(table["points"]) == ["a", "b"]
    assert table["points"]["a"] == ["A", "km", "int", 1, "d"]
    assert table["points"]["b"] == ["B", "", "String", 0, "a b"]
    with pytest.raises(ValueError, match="duplicate key"):
        tool.compact({"dataPoints": [{"key": "a"}, {"key": "a"}]})


def test_bootstrap_skips_already_bootstrapped(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    payload = json.load(open(SAMPLE, "r", encoding="utf-8"))

    class _FakeClient:
        def __init__(self):
            self.download_count = 0
        def get_metadata(self, vin):
            return {"Identifier": "ident"}
        def list_datasets(self, vin, identifier):
            return [{"name": "20260530104136_%s.zip" % vin,
                     "createdOn": "2026-05-30T10:41:36Z"}]
        def download_dataset(self, vin, identifier, name):
            self.download_count += 1
            return payload

    fake = _FakeClient()
    connector.client = fake

    # First call: bootstrap downloads everything, skips redundant normal fetch
    connector._update_vehicle(VIN)
    assert VIN in connector._bootstrapped
    assert fake.download_count == 1

    # Second call: newest dataset already in _last_dataset, no download
    connector._update_vehicle(VIN)
    assert fake.download_count == 1


def test_flat_data_egolf_payload_promotes_and_maps(connector):
    """A real eGolf flat-format payload (no dotted field names) promotes the
    vehicle to electric and maps the flat fields: state_of_charge -> drive level,
    cruising_range_primary_engine -> drive range, and the flat 'mileage' field
    -> odometer (since there is no 'mileage.value')."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=EGOLF_VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(EGOLF_VIN, vehicle)

    connector._map_dataset(EGOLF_VIN, Dataset.from_json(EGOLF_PAYLOAD))  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(EGOLF_VIN)
    assert isinstance(vehicle, VWEudaElectricVehicle)
    assert vehicle.odometer.value == 100571

    drive = vehicle.get_electric_drive()
    assert drive is not None
    assert drive.level.value == 26
    assert drive.range.value == 67
    assert drive.range.unit == Length.KM


def test_phev_promotes_to_hybrid_and_maps_both_drives(connector):
    """A dataset with both battery and fuel fields -> HybridVehicle with two drives."""
    from carconnectivity.vehicle import HybridVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "state_of_charge", "value": "25"},
        {"key": "b", "dataFieldName": "cruising_range_secondary_engine", "value": "11"},
        {"key": "c", "dataFieldName": "long_term_data_average_electr_engine_consumption", "value": "160"},
        {"key": "d", "dataFieldName": "fuel_level_current_level", "value": "37"},
        {"key": "e", "dataFieldName": "cruising_range_primary_engine", "value": "210"},
        {"key": "f", "dataFieldName": "long_term_data_average_fuel_consumption", "value": "14"},
    ]})
    connector._map_dataset(VIN, ds)
    v = garage.get_vehicle(VIN)
    assert isinstance(v, HybridVehicle)
    electric = v.get_electric_drive()
    combustion = v.get_combustion_drive()
    assert electric.level.value == 25 and electric.range.value == 11
    assert electric.consumption.value == 16.0   # 160 kWh/1000km -> 16.0 kWh/100km
    assert combustion.level.value == 37 and combustion.range.value == 210
    assert combustion.consumption.value == 1.4   # 14 L/1000km -> 1.4 L/100km


def test_pure_ev_stays_electric_not_hybrid(connector):
    """A battery-only dataset stays a pure electric vehicle (no combustion drive)."""
    from carconnectivity.vehicle import CombustionVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "battery_state_report.soc", "value": "69"},
        {"key": "b", "dataFieldName": "range", "value": "312"},
    ]})
    connector._map_dataset(VIN, ds)
    v = garage.get_vehicle(VIN)
    assert not isinstance(v, CombustionVehicle)
    assert v.get_electric_drive().level.value == 69


def test_diesel_creates_dieseldrive_and_maps_adblue(connector):
    """A diesel dataset (numeric scr_range) must create a DieselDrive, because
    adblue_range exists only there. Writing it on a plain CombustionDrive (the
    previous behaviour) raised AttributeError on real diesels."""
    from carconnectivity.drive import DieselDrive
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "60"},
        {"key": "b", "dataFieldName": "cruising_range_primary_engine", "value": "700"},
        {"key": "c", "dataFieldName": "scr_range", "value": "9000"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    drive = garage.get_vehicle(VIN).get_combustion_drive()
    assert isinstance(drive, DieselDrive)
    assert str(drive.type.value) == "Type.DIESEL"
    assert drive.adblue_range.value == 9000
    assert drive.adblue_range.unit == Length.KM


def test_valueless_secondary_range_does_not_make_a_diesel_a_hybrid(connector):
    """A single-engine diesel (VW Caddy, flat format) carries
    cruising_range_secondary_engine as an entry with no value at all. Only a
    field that holds a value may count as electric data, otherwise the car is
    promoted to a PHEV with a phantom electric drive."""
    from carconnectivity.vehicle import ElectricVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "52"},
        {"key": "b", "dataFieldName": "cruising_range_primary_engine", "value": "350"},
        {"key": "c", "dataFieldName": "cruising_range_secondary_engine",
         "timestampUtc": "2026-11-07T15:34:46.000Z"},
        {"key": "d", "dataFieldName": "scr_range", "value": "10000"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert not isinstance(v, ElectricVehicle)
    assert list(v.drives.drives) == ["primary"]


def test_diesel_vehicle_type_is_diesel(connector):
    """A numeric scr_range already makes the drive a DieselDrive; the vehicle
    type must say diesel too rather than the gasoline default."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "52"},
        {"key": "b", "dataFieldName": "scr_range", "value": "10000"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert str(garage.get_vehicle(VIN).type.value) == "Type.DIESEL"


def test_diesel_evidence_in_a_later_dataset_updates_vehicle_type(connector):
    """A combustion vehicle typed gasoline by an earlier dataset without
    scr_range is no longer promoted, so a later numeric scr_range must still
    turn its type into diesel."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "52"},
    ]}))
    assert str(garage.get_vehicle(VIN).type.value) == "Type.GASOLINE"

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "52"},
        {"key": "b", "dataFieldName": "scr_range", "value": "10000"},
    ]}))
    assert str(garage.get_vehicle(VIN).type.value) == "Type.DIESEL"


def test_diesel_evidence_does_not_retype_a_hybrid(connector):
    """A PHEV keeps its hybrid type even when a dataset carries a numeric
    scr_range."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "a", "dataFieldName": "state_of_charge", "value": "25"},
        {"key": "b", "dataFieldName": "fuel_level_current_level", "value": "37"},
        {"key": "c", "dataFieldName": "scr_range", "value": "10000"},
    ]}))
    assert str(garage.get_vehicle(VIN).type.value) == "Type.HYBRID"


def test_hybrid_delivery_without_electric_values_keeps_the_electric_range(connector):
    """A hybrid's combustion and battery values do not always arrive together.
    A later delivery with empty electric fields must not hand the primary (fuel)
    range to the electric drive."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "a", "dataFieldName": "state_of_charge", "value": "25",
         "timestampUtc": "2026-11-07T10:00:00.000Z"},
        {"key": "b", "dataFieldName": "fuel_level_current_level", "value": "37",
         "timestampUtc": "2026-11-07T10:00:00.000Z"},
        {"key": "c", "dataFieldName": "cruising_range_primary_engine", "value": "480",
         "timestampUtc": "2026-11-07T10:00:00.000Z"},
        {"key": "d", "dataFieldName": "cruising_range_secondary_engine", "value": "4",
         "timestampUtc": "2026-11-07T10:00:00.000Z"},
    ]}))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "b", "dataFieldName": "fuel_level_current_level", "value": "37",
         "timestampUtc": "2026-11-07T11:00:00.000Z"},
        {"key": "c", "dataFieldName": "cruising_range_primary_engine", "value": "480",
         "timestampUtc": "2026-11-07T11:00:00.000Z"},
        {"key": "d", "dataFieldName": "cruising_range_secondary_engine",
         "timestampUtc": "2026-11-07T11:00:00.000Z"},
    ]}))

    drive = garage.get_vehicle(VIN).get_electric_drive()
    assert drive.id == "secondary"
    assert drive.range.value == 4


def test_valueless_primary_range_alone_is_not_an_ev(connector):
    """The flat-format EV fallback must ignore a cruising_range_primary_engine
    entry that carries no value."""
    from carconnectivity.vehicle import ElectricVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "a", "dataFieldName": "cruising_range_primary_engine",
         "timestampUtc": "2026-11-07T15:34:46.000Z"},
    ]}))
    assert not isinstance(garage.get_vehicle(VIN), ElectricVehicle)


CADDY_DIESEL_SAMPLE = os.path.join(os.path.dirname(__file__), "caddy_diesel_sample_dataset.json")


def test_caddy_diesel_real_world_sample(connector):
    """Full mapping against an anonymised real flat VW Caddy 2.0 TDI dataset,
    the first combustion-only export: cruising_range_secondary_engine arrives
    without a value and must not make it a hybrid."""
    from carconnectivity.drive import DieselDrive
    from carconnectivity.vehicle import CombustionVehicle, ElectricVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    payload = json.load(open(CADDY_DIESEL_SAMPLE, "r", encoding="utf-8"))
    payload["vin"] = VIN
    connector._map_dataset(VIN, Dataset.from_json(payload))  # pylint: disable=protected-access
    v = garage.get_vehicle(VIN)

    assert isinstance(v, CombustionVehicle) and not isinstance(v, ElectricVehicle)
    assert str(v.type.value) == "Type.DIESEL"
    assert list(v.drives.drives) == ["primary"]
    primary = v.drives.drives["primary"]
    assert isinstance(primary, DieselDrive)
    assert primary.range.value == 130 and primary.level.value == 22
    assert v.odometer.value == 63359


def test_petrol_vehicle_type_stays_gasoline_with_empty_scr_range(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "37"},
        {"key": "b", "dataFieldName": "scr_range", "value": ""},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert str(garage.get_vehicle(VIN).type.value) == "Type.GASOLINE"


def test_petrol_empty_scr_range_stays_combustion_no_crash(connector):
    """Petrol/PHEV cars also carry the scr_range field but report it as an empty
    string. That must NOT be read as diesel (no DieselDrive) and must not raise."""
    from carconnectivity.drive import CombustionDrive, DieselDrive
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "37"},
        {"key": "b", "dataFieldName": "cruising_range_primary_engine", "value": "210"},
        {"key": "c", "dataFieldName": "scr_range", "value": ""},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    drive = garage.get_vehicle(VIN).get_combustion_drive()
    assert isinstance(drive, CombustionDrive)
    assert not isinstance(drive, DieselDrive)
    assert str(drive.type.value) == "Type.GASOLINE"


def test_oil_level_mapped_when_core_supports_it(connector):
    """oil_level_actual_level maps onto the combustion drive's oil_level. The
    attribute only exists in carconnectivity cores that shipped it, so the mapping
    is hasattr-guarded; the test skips (rather than fails) on an older core."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "60"},
        {"key": "b", "dataFieldName": "oil_level_actual_level", "value": "87.5"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    drive = garage.get_vehicle(VIN).get_combustion_drive()
    if not hasattr(drive, "oil_level"):
        pytest.skip("installed carconnectivity core has no oil_level attribute yet")
    assert drive.oil_level.value == 87.5


def test_parking_brake_mapped_when_core_supports_it(connector):
    """parking_brake 1/0 maps to vehicle.parking_brake True/False, when the core
    exposes the attribute (hasattr-guarded; skips on an older core)."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "k1", "dataFieldName": "parking_brake", "value": "1"},
    ]}))
    v = garage.get_vehicle(VIN)
    if not hasattr(v, "parking_brake"):
        pytest.skip("installed carconnectivity core has no parking_brake attribute yet")
    assert v.parking_brake.value is True

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "k1", "dataFieldName": "parking_brake", "value": "0"},
    ]}))
    assert garage.get_vehicle(VIN).parking_brake.value is False


def test_parking_brake_does_not_crash_on_older_core(connector):
    """Mapping parking_brake must not raise even without the core attribute."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "k1", "dataFieldName": "parking_brake", "value": "1"},
    ]}))  # must not raise


def test_oil_level_does_not_crash_on_older_core(connector):
    """Even without oil_level in the core, mapping an oil dataset must not raise."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "fuel_level_current_level", "value": "60"},
        {"key": "b", "dataFieldName": "oil_level_actual_level", "value": "87.5"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access  # must not raise


PHEV_SAMPLE = os.path.join(os.path.dirname(__file__), "phev_sample_dataset.json")


def test_phev_real_world_sample(connector):
    """Full mapping against an anonymised real flat SEAT Leon PHEV dataset."""
    from carconnectivity.vehicle import HybridVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    payload = json.load(open(PHEV_SAMPLE, "r", encoding="utf-8"))
    payload["vin"] = VIN
    connector._map_dataset(VIN, Dataset.from_json(payload))
    v = garage.get_vehicle(VIN)

    assert isinstance(v, HybridVehicle)
    # primary slot = petrol (combustion), secondary = electric (seatcupra convention)
    primary = v.drives.drives["primary"]
    secondary = v.drives.drives["secondary"]
    assert str(primary.type.value) == "Type.GASOLINE"
    assert str(secondary.type.value) == "Type.ELECTRIC"
    assert primary.range.value == 210 and primary.level.value == 37        # petrol
    assert secondary.range.value == 11 and secondary.level.value == 25     # electric
    assert primary.consumption.value == 1.4                               # L/100km
    assert secondary.consumption.value == 16.0                            # kWh/100km
    # vehicle-level
    assert v.odometer.value == 40208
    assert v.outside_temperature.value == 39.0
    # status objects populated
    assert len(v.doors.doors) == 6
    assert v.doors.doors["front_right"].open_state.value.value == "open"
    assert len(v.windows.windows) == 5
    assert v.lights.lights["parking"].light_state.value.value == "off"
    # maintenance distance preserved
    assert v.maintenance.inspection_due_after.value == 23500


def test_charge_mode_normalisation():
    """_charge_mode maps the data-dictionary tokens (with or without the
    CHARGE_MODE_SELECTION_ prefix) to the enum, None stays None, unknown -> UNKNOWN."""
    assert _charge_mode(None) is None
    assert _charge_mode("") is None
    assert _charge_mode("CHARGE_MODE_SELECTION_TIMERCHARGING") == VWEudaChargeMode.TIMER
    assert _charge_mode("CHARGE_MODE_SELECTION_TIMER_CHARGING_CLIMATIZATION") \
        == VWEudaChargeMode.TIMER_CHARGING_WITH_CLIMATISATION
    assert _charge_mode("CHARGE_MODE_SELECTION_PREFERRED_CHARGING_TIMES") \
        == VWEudaChargeMode.PREFERRED_CHARGING_TIMES
    assert _charge_mode("manual") == VWEudaChargeMode.MANUAL
    assert _charge_mode("timer") == VWEudaChargeMode.TIMER
    assert _charge_mode("something_new") == VWEudaChargeMode.UNKNOWN


def test_charge_mode_dotted_mapping(connector):
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "settings.charge_mode_selection",
             "value": "CHARGE_MODE_SELECTION_PREFERRED_CHARGING_TIMES"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.charging.settings.charge_mode.value == VWEudaChargeMode.PREFERRED_CHARGING_TIMES


def test_charge_mode_flat_options_mapping(connector):
    """Flat/continuous format: the active per-option boolean wins."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "charge_mode_selection_options.manual", "value": "false"},
            {"key": "k2", "dataFieldName": "charge_mode_selection_options.timer_charging", "value": "true"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.charging.settings.charge_mode.value == VWEudaChargeMode.TIMER


def test_charge_mode_absent_leaves_attribute_unset(connector):
    """A vehicle that does not report the field gets no charge_mode attribute
    (no regression on brands/platforms without it, e.g. many VWs)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "mileage.value", "value": "100"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert getattr(v.charging.settings, "charge_mode", None) is None


def test_flat_charge_power_and_rate_deci_scaling(connector):
    """Flat-format charge power/rate are deci integers (99 -> 9.9)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "battery_state_report.soc", "value": "50"},
            {"key": "k2", "dataFieldName": "charging_power", "value": "99"},
            {"key": "k3", "dataFieldName": "actual_charge_rate", "value": "99"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.charging.power.value == 9.9   # 99 / 10 kW
    assert v.charging.rate.value == 9.9    # 99 / 10 (km/h default)


def test_dotted_charge_power_takes_precedence_over_flat(connector):
    """The dotted battery_state_report.charge_power is already kW: when present,
    the flat deci-kW field must be ignored (no mis-scaling)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "battery_state_report.soc", "value": "50"},
            {"key": "k2", "dataFieldName": "battery_state_report.charge_power", "value": "7.4"},
            {"key": "k3", "dataFieldName": "charging_power", "value": "99"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).charging.power.value == 7.4   # dotted wins, no /10


def test_freshest_numeric_by_prefix_skips_enum_companion():
    """The prefix lookup returns the numeric physicalValue and skips the
    companion value_type enum; unknown prefixes return None."""
    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "energy_contents.maximal_energy_content.value_type",
             "value": "SOME_ENUM"},
            {"key": "k2", "dataFieldName": "energy_contents.maximal_energy_content.physicalValue",
             "value": "128"},
        ]
    })
    assert ds.freshest_numeric_by_prefix("energy_contents.maximal_energy_content") == 128
    assert ds.freshest_numeric_by_prefix("energy_contents.current_energy_content") is None


def test_battery_available_capacity_mapping(connector):
    """maximal_energy_content maps to battery.available_capacity in kWh (value/10)."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "k1", "dataFieldName": "battery_state_report.soc", "value": "50"},
            {"key": "k2", "dataFieldName": "energy_contents.maximal_energy_content.physicalValue",
             "value": "128"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    drive = garage.get_vehicle(VIN).get_electric_drive()
    assert drive is not None
    assert drive.battery.available_capacity.value == 12.8  # 128 / 10 kWh


def test_request_type_threads_through_client(monkeypatch):
    """client request_type defaults to 'partial' (unchanged behaviour) and, when
    set to 'all', changes both the metadata path segment and the type header."""
    from carconnectivity_connectors.vw_eu_data_act.client import EudaApiClient
    client = EudaApiClient("user@example.com", "secret")
    monkeypatch.setattr(client, "ensure_login", lambda: None)

    seen = {}

    def fake_get_json(url, *, headers=None, _retry=True):
        seen["url"] = url
        seen["headers"] = headers
        return {"Identifier": "id"} if "metadata" in url else []
    monkeypatch.setattr(client, "_get_json", fake_get_json)

    client.get_metadata("VIN1")
    assert seen["url"].endswith("/metadata/partial")
    client.get_metadata("VIN1", "all")
    assert seen["url"].endswith("/metadata/all")

    client.list_datasets("VIN1", "id", "all")
    assert seen["headers"] == {"type": "all"}
    client.list_datasets("VIN1", "id")
    assert seen["headers"] == {"type": "partial"}

    captured = {}

    class _FakeResp:
        status_code = 200
        content = b""

    def fake_session_get(url, *, headers=None):
        captured["headers"] = headers
        return _FakeResp()
    monkeypatch.setattr(client, "_session_get", fake_session_get)
    monkeypatch.setattr(client, "_unzip_json", lambda content, name: {})

    client.download_dataset("VIN1", "id", "file.zip", "all")
    assert captured["headers"] == {"filename": "file.zip", "type": "all"}
    client.download_dataset("VIN1", "id", "file.zip")
    assert captured["headers"] == {"filename": "file.zip", "type": "partial"}


def test_freshest_max_value_prefers_highest_equal_freshness():
    """Two equally-fresh mileage slots: by_field takes the stable smallest-UUID
    (which can be the lower reading); freshest_max_value_of prefers the highest."""
    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "aaaaaaaa-0000-0000-0000-000000000000", "dataFieldName": "mileage.value",
             "value": "70876", "timestampUtc": "2026-05-31T14:11:43.000Z"},
            {"key": "bbbbbbbb-0000-0000-0000-000000000000", "dataFieldName": "mileage.value",
             "value": "70908", "timestampUtc": "2026-05-31T14:11:43.000Z"},
        ]
    })
    assert ds.by_field("mileage.value").value == 70876          # arbitrary stable choice
    assert ds.freshest_max_value_of("mileage.value") == 70908   # highest slot wins


def test_freshest_max_value_single_and_absent():
    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [{"key": "k1", "dataFieldName": "mileage.value", "value": "12345"}],
    })
    assert ds.freshest_max_value_of("mileage.value") == 12345
    assert ds.freshest_max_value_of("does.not.exist") is None


def test_odometer_prefers_highest_slot(connector):
    """The mapped odometer never reads low when a dataset carries several
    equally-fresh mileage slots."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({
        "vin": VIN,
        "Data": [
            {"key": "aaaaaaaa-0000-0000-0000-000000000000", "dataFieldName": "mileage.value",
             "value": "70876", "timestampUtc": "2026-05-31T14:11:43.000Z"},
            {"key": "bbbbbbbb-0000-0000-0000-000000000000", "dataFieldName": "mileage.value",
             "value": "70908", "timestampUtc": "2026-05-31T14:11:43.000Z"},
        ]
    })

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).odometer.value == 70908


# Real "no reading" slot from TommiG1/HA_VAG-EU-Data-Act#70 (SEAT, flat format):
# one below the uint32 maximum, fresher than the real reading next to it.
MILEAGE_SENTINEL_SLOT = {"key": "41c0805c-43e5-313e-9dfb-356cb8d20f7c", "dataFieldName": "mileage",
                         "value": "4294967294", "timestampUtc": "2026-10-24T07:24:13.000Z"}


def test_odometer_ignores_mileage_sentinel(connector):
    """A fresher 4294967294 slot must not become the odometer (it would win the
    highest-slot pick and spike the history): the real reading stays."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    ds = Dataset.from_json({"vin": VIN, "Data": [
        MILEAGE_SENTINEL_SLOT,
        {"key": "aaaaaaaa-0000-0000-0000-000000000000", "dataFieldName": "mileage",
         "value": "12345", "timestampUtc": "2026-10-23T18:00:00.000Z"},
    ]})

    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).odometer.value == 12345


def test_odometer_left_unset_when_only_sentinel(connector):
    """A dataset whose only mileage is a sentinel maps no odometer at all."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)

    connector._map_dataset(VIN, Dataset.from_json(  # pylint: disable=protected-access
        {"vin": VIN, "Data": [MILEAGE_SENTINEL_SLOT]}))

    assert garage.get_vehicle(VIN).odometer.value is None


@pytest.mark.parametrize("raw", ["2147483647", "4294967294", "4294967295"])
def test_value_accessors_skip_sentinels(raw):
    """Every value accessor treats the int32/uint32 sentinels as "no reading"."""
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": raw},
        {"key": "k2", "dataFieldName": "energy_contents.current_energy_content.value", "value": raw},
    ]})
    assert ds.value_of('mileage.value') is None
    assert ds.freshest_max_value_of('mileage.value') is None
    assert ds.value_by_key('k1') is None
    assert ds.freshest_numeric_by_prefix('energy_contents.current_energy_content') is None
    # The field is still inventoried (diagnostics, unmapped-field counts).
    assert 'mileage.value' in ds.field_names


def test_65535_is_not_a_global_sentinel():
    """65535 km is a real odometer reading; only flat remaining_charging_time
    treats 65535 as "no value", where it is mapped."""
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": "65535"}]})
    assert ds.freshest_max_value_of('mileage.value') == 65535


def test_merge_keeps_real_reading_over_newer_sentinel():
    """Merging datasets keeps an older real reading over a newer sentinel."""
    older = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "aaaaaaaa-0000-0000-0000-000000000000", "dataFieldName": "mileage",
         "value": "12345", "timestampUtc": "2026-10-23T18:00:00.000Z"}]})
    newer = Dataset.from_json({"vin": VIN, "Data": [MILEAGE_SENTINEL_SLOT]})

    assert Dataset.merge([older, newer]).value_of('mileage') == 12345


# --- login verdict (issues #29, #49 and VW's October 2026 login changes) ------

PORTAL = "https://eu-data-act.vwgroup-datahub.com"
IDENTITY = "https://identity.vwgroup.io"
CALLBACK_URL = PORTAL + "/services/callbacklogin?state=ch__en__VOLKSWAGEN_PASSENGER_CARS&code=x"
USER_PAGE = PORTAL + "/content/euda/ch/en/user.html"
MARKETING_PAGE = IDENTITY + "/signin-service/v1/consent/marketing/user-1234/xxx@apps_vw-dilab_com/0"


class _FakeResp:
    """Minimal stand-in for requests.Response in login tests."""

    def __init__(self, url, status_code=200, text="", headers=None, cookies=None):
        self.url = url
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.cookies = cookies or {}


def _redirect(url, location, cookies=None):
    return _FakeResp(url, status_code=302, headers={"Location": location}, cookies=cookies)


def _callback_resp(cookies=None):
    """The portal callback: sets access_token and redirects to the CMS page."""
    return _redirect(CALLBACK_URL, USER_PAGE,
                     cookies={"access_token": "tok"} if cookies is None else cookies)


AUTH_START = PORTAL + "/services/redirect/authentication"


def _portal_start_redirect(authorize_url, url=AUTH_START + "?brand=X&method=login"):
    """The portal login start: a redirect.html page wrapping the authorize URL."""
    return _redirect(url, PORTAL + "/content/euda/si/sl/redirect.html?" + urlencode({"redirect": authorize_url}))


def _login_client(routes=None, accept=False, brand="VOLKSWAGEN_PASSENGER_CARS"):
    """Client whose GETs are answered from ``routes`` (url without query ->
    response) and recorded, so tests can assert what was (not) fetched.

    Unless ``routes`` says otherwise, the portal's login start points at the
    classic authorize URL, as it does for brands still on the classic
    identity service."""
    client = EudaApiClient(email="u", password="p", accept_terms_on_login=accept, brand=brand)
    client.gets = []
    routes = dict(routes or {})
    routes.setdefault(AUTH_START, _portal_start_redirect(client._build_authorize_url()))  # pylint: disable=protected-access

    def _get(url, **kwargs):
        client.gets.append((url, kwargs))
        return routes[url.split("?", 1)[0]]

    client._session.get = _get
    return client


def test_login_callback_with_access_token_succeeds():
    """The callback response setting access_token is the success verdict. Its
    redirect to the localized CMS page (missing for e.g. "ch", issue #29) is
    never followed, and no session probe is made afterwards."""
    client = _login_client()
    client._finish_login(_callback_resp())  # pylint: disable=protected-access
    assert not client.gets


def test_login_callback_without_access_token_fails():
    client = _login_client()
    with pytest.raises(AuthError, match="access_token cookie missing"):
        client._finish_login(_callback_resp(cookies={}))  # pylint: disable=protected-access


def test_login_callback_error_fails():
    client = _login_client()
    with pytest.raises(AuthError, match=r"callback rejected \(HTTP 401\)"):
        client._finish_login(_FakeResp(CALLBACK_URL, status_code=401))  # pylint: disable=protected-access


def test_login_4xx_without_callback_still_fails():
    """A 4xx at the end of a chain that never reached the portal callback is a
    real login failure and must keep raising AuthError."""
    client = _login_client()
    resp = _FakeResp(IDENTITY + "/signin-service/v1/x/login/authenticate", status_code=400)
    with pytest.raises(AuthError, match="Login rejected"):
        client._finish_login(resp)  # pylint: disable=protected-access


@pytest.mark.parametrize("url", [IDENTITY + "/signin-service/v1/x/login/authenticate", CALLBACK_URL])
@pytest.mark.parametrize("status", [404, 500, 503])
def test_login_identity_outage_is_not_a_credentials_failure(url, status):
    """5xx/404 at the end of the chain is VW failing, not the password: still an
    AuthError (keeps the login back-off) but saying so."""
    client = _login_client()
    with pytest.raises(AuthError, match=rf"identity service unavailable .*\(HTTP {status}\)") as excinfo:
        client._finish_login(_FakeResp(url, status_code=status))  # pylint: disable=protected-access
    assert "check email and password" not in str(excinfo.value)


def test_login_rate_limit_honours_retry_after():
    client = _login_client()
    resp = _FakeResp(CALLBACK_URL, status_code=429, headers={"Retry-After": "120"})
    with pytest.raises(TooManyRequestsError) as excinfo:
        client._finish_login(resp)  # pylint: disable=protected-access
    assert excinfo.value.retry_after == 120


@pytest.mark.parametrize("status, error", [(503, AuthError), (404, AuthError), (429, TooManyRequestsError)])
def test_login_sign_in_page_outage_is_reported_as_such(status, error):
    """A failing sign-in page used to surface as "could not parse the sign-in
    form" and never reached the identifier POST."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login",
                                                                        status_code=status)})
    client._session.post = lambda *a, **k: pytest.fail("identifier POST after a failed sign-in page")
    with pytest.raises(error) as excinfo:
        client.login()
    assert "parse the sign-in form" not in str(excinfo.value)


def test_login_bad_credentials_still_detected():
    """Bad credentials re-render the identity sign-in page (HTTP 200, URL still
    on signin-service): detection must be unchanged."""
    client = _login_client()
    resp = _FakeResp(IDENTITY + "/signin-service/v1/x/login/authenticate", status_code=200)
    with pytest.raises(AuthError, match="check email and password"):
        client._finish_login(resp)  # pylint: disable=protected-access


def test_login_stopping_on_portal_page_is_not_success():
    """Only the callback proves the login: any other portal page is not enough,
    and the message keeps the query (codes, ids) out."""
    client = _login_client()
    with pytest.raises(AuthError, match=r"did not complete \(ended at https://eu-data-act[^?]*/login\)"):
        client._finish_login(_FakeResp(PORTAL + "/login?code=secret"))  # pylint: disable=protected-access


def test_login_terms_interstitial_gets_specific_message():
    """The terms-and-conditions interstitial (issue #15) is a real login stop,
    but the generic "check email and password" message is misleading there: a
    dedicated message must point at the terms acceptance instead."""
    client = _login_client()
    resp = _FakeResp(IDENTITY + "/signin-service/v1/x/terms-and-conditions"
                     "?relayState=y&updated=dataprivacy", status_code=200)
    with pytest.raises(AuthError, match="terms and conditions"):
        client._finish_login(resp)  # pylint: disable=protected-access


def test_login_consent_interstitial_gets_specific_message():
    """A consent page the chain could not skip (issue #49) is not a credentials
    problem: the message must say so, name the consent kind and keep the user
    id out of the log."""
    client = _login_client()
    with pytest.raises(AuthError, match=r"consent question \(marketing\)") as excinfo:
        client._finish_login(_FakeResp(MARKETING_PAGE, status_code=200))  # pylint: disable=protected-access
    assert "user-1234" not in str(excinfo.value)
    assert "check email and password" not in str(excinfo.value)


def test_login_redirects_stop_at_callback():
    """Redirects are followed by hand (no automatic redirects) and stop at the
    callback response: the localized CMS page is never fetched."""
    callback = _callback_resp()
    identity_callback = IDENTITY + "/oidc/v1/oauth/client/callback"
    client = _login_client({
        identity_callback: _redirect(identity_callback, CALLBACK_URL),
        PORTAL + "/services/callbacklogin": callback,
    })
    start = _redirect(IDENTITY + "/signin-service/v1/x/login/authenticate",
                      "/oidc/v1/oauth/client/callback?code=y")
    assert client._follow_login_redirects(start) is callback  # pylint: disable=protected-access
    assert [url.split("?", 1)[0] for url, _ in client.gets] == [
        identity_callback, PORTAL + "/services/callbacklogin"]
    assert all(kwargs["allow_redirects"] is False for _, kwargs in client.gets)
    assert not any("user.html" in url for url, _ in client.gets)


def test_login_skips_marketing_consent_without_consenting():
    """The optional marketing consent page (issue #49) is skipped the way VW's
    evcc update does it: its callback is followed, the page itself is never
    fetched, and the callback query is re-encoded (raw spaces in scopes)."""
    identity_callback = IDENTITY + "/oidc/v1/oauth/client/callback"
    client = _login_client({
        identity_callback: _redirect(identity_callback, CALLBACK_URL),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    start = _redirect(IDENTITY + "/signin-service/v1/x/login/authenticate",
                      MARKETING_PAGE + "?" + urlencode({"callback": identity_callback + "?scopes=openid cars&x=1"}))
    client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access
    fetched = [url for url, _ in client.gets]
    assert fetched[0] == identity_callback + "?scopes=openid+cars&x=1"
    assert not any("/consent/marketing/" in url for url in fetched)


@pytest.mark.parametrize("callback", [
    "http://identity.vwgroup.io/oidc/v1/oauth/client/callback",
    "https://example.org/oidc/v1/oauth/client/callback",
    "https://identity.vwgroup.io/unexpected/callback",
    "",
])
def test_login_marketing_consent_with_unusable_callback_is_reported(callback):
    """A marketing callback that is not https on the identity host with a known
    path is never followed: the page is reported as a consent question."""
    client = _login_client({MARKETING_PAGE: _FakeResp(MARKETING_PAGE + "?callback=z")})
    query = "?" + urlencode({"callback": callback}) if callback else ""
    start = _redirect(IDENTITY + "/signin-service/v1/x/login/authenticate", MARKETING_PAGE + query)
    with pytest.raises(AuthError, match=r"consent question \(marketing\)"):
        client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access
    assert [url.split("?", 1)[0] for url, _ in client.gets] == [MARKETING_PAGE]


# v2 single-page marketing consent (SEAT/CUPRA after Auth0, TommiG1/HA_VAG-EU-Data-Act#76).
MARKETING_V2_PAGE = IDENTITY + "/v2/login/ui/marketing-consent"
MARKETING_V2_SKIP = MARKETING_V2_PAGE + "/skip"


def _record_posts(client, routes):
    """Answer the client's POSTs from ``routes`` (url -> response) and record them."""
    client.posts = []

    def _post(url, **kwargs):
        client.posts.append((url, kwargs))
        return routes[url]

    client._session.post = _post


def test_login_skips_marketing_consent_v2_without_consenting():
    """The v2 page carries no callback: the skip is a POST of relayState and
    state to .../marketing-consent/skip (what the browser's Skip button does),
    then the chain carries on to the portal callback."""
    identity_callback = IDENTITY + "/oidc/v1/oauth/client/callback"
    client = _login_client({
        MARKETING_V2_PAGE: _FakeResp(MARKETING_V2_PAGE + "?relayState=r1&state=s1"),
        identity_callback: _redirect(identity_callback, CALLBACK_URL),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    _record_posts(client, {MARKETING_V2_SKIP: _redirect(MARKETING_V2_SKIP, identity_callback + "?code=y")})
    start = _redirect(IDENTITY + "/u/login/password", MARKETING_V2_PAGE + "?relayState=r1&state=s1")

    client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access

    assert len(client.posts) == 1
    url, kwargs = client.posts[0]
    assert url == MARKETING_V2_SKIP
    assert kwargs["data"] == {"relayState": "r1", "state": "s1"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["Origin"] == IDENTITY


@pytest.mark.parametrize("status", [500, 503])
def test_login_marketing_consent_v2_skip_refused_asks_for_a_browser_login(status):
    """Several queued consent pages make the skip POST fail with HTTP 500
    (TommiG1/HA_VAG-EU-Data-Act#96, 2026-12-12) until they are answered in a
    browser: the message says so instead of "identity service unavailable",
    and the skip is POSTed once."""
    client = _login_client({MARKETING_V2_PAGE: _FakeResp(MARKETING_V2_PAGE + "?relayState=r1&state=s1")})
    _record_posts(client, {MARKETING_V2_SKIP: _FakeResp(MARKETING_V2_SKIP, status_code=status, text="[{}]")})
    start = _redirect(IDENTITY + "/u/login/password", MARKETING_V2_PAGE + "?relayState=r1&state=s1")

    with pytest.raises(AuthError, match=rf"refused to skip them \(HTTP {status}\)\. Complete one login in a "
                                        r"browser") as excinfo:
        client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access
    assert "unavailable" not in str(excinfo.value)
    assert not isinstance(excinfo.value, LoginFlowError)
    assert len(client.posts) == 1


def test_login_marketing_consent_callback_refused_asks_for_a_browser_login():
    """Same for the classic consent page: its callback answering 5xx means the
    questions must be answered in a browser."""
    identity_callback = IDENTITY + "/oidc/v1/oauth/client/callback"
    client = _login_client({identity_callback: _FakeResp(identity_callback, status_code=500)})
    start = _redirect(IDENTITY + "/signin-service/v1/x/login/authenticate",
                      MARKETING_PAGE + "?" + urlencode({"callback": identity_callback}))
    with pytest.raises(AuthError, match="refused to skip them"):
        client._follow_login_redirects(start)  # pylint: disable=protected-access


def test_login_marketing_consent_v2_skip_rate_limited_keeps_the_rate_limit():
    client = _login_client({MARKETING_V2_PAGE: _FakeResp(MARKETING_V2_PAGE + "?relayState=r1&state=s1")})
    _record_posts(client, {MARKETING_V2_SKIP: _FakeResp(MARKETING_V2_SKIP, status_code=429,
                                                        headers={"Retry-After": "60"})})
    start = _redirect(IDENTITY + "/u/login/password", MARKETING_V2_PAGE + "?relayState=r1&state=s1")
    with pytest.raises(TooManyRequestsError):
        client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access


def test_login_marketing_consent_v2_shown_again_is_reported():
    """The skip is tried once per chain: landing on the page again ends on a
    consent message, not a loop and not "check email and password"."""
    page = MARKETING_V2_PAGE + "?relayState=r1&state=s1"
    client = _login_client({MARKETING_V2_PAGE: _FakeResp(page)})
    _record_posts(client, {MARKETING_V2_SKIP: _redirect(MARKETING_V2_SKIP, page)})
    start = _redirect(IDENTITY + "/u/login/password", page)

    with pytest.raises(AuthError, match=r"consent question \(marketing\)") as excinfo:
        client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access
    assert len(client.posts) == 1
    assert "r1" not in str(excinfo.value)


@pytest.mark.parametrize("query", ["", "?relayState=r1", "?state=s1"])
def test_login_marketing_consent_v2_without_parameters_is_reported(query):
    """Without both relayState and state there is nothing to skip with: the
    page is reported as a consent question and nothing is POSTed."""
    client = _login_client({MARKETING_V2_PAGE: _FakeResp(MARKETING_V2_PAGE + query)})
    _record_posts(client, {})
    start = _redirect(IDENTITY + "/u/login/password", MARKETING_V2_PAGE + query)

    with pytest.raises(AuthError, match=r"consent question \(marketing\)"):
        client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access
    assert not client.posts


def test_marketing_consent_v2_skip_only_on_identity_host():
    """Only the https page on the identity host is skipped."""
    from carconnectivity_connectors.vw_eu_data_act.client import _marketing_consent_v2_skip  # pylint: disable=import-outside-toplevel

    assert _marketing_consent_v2_skip(MARKETING_V2_PAGE + "?relayState=r&state=s") == (
        MARKETING_V2_SKIP, {"relayState": "r", "state": "s"})
    assert _marketing_consent_v2_skip("https://example.org/v2/login/ui/marketing-consent?relayState=r&state=s") is None
    assert _marketing_consent_v2_skip("http://identity.vwgroup.io/v2/login/ui/marketing-consent?relayState=r&state=s") is None
    assert _marketing_consent_v2_skip(MARKETING_V2_SKIP + "?relayState=r&state=s") is None


@pytest.mark.parametrize("location", [
    "https://attacker.example/content/euda/de/de/user.html",
    "http://eu-data-act.drivesomethinggreater.com/services/callbacklogin",
    "weconnect://callback?code=x",
])
def test_login_redirect_to_unexpected_location_fails(location):
    client = _login_client()
    start = _redirect(IDENTITY + "/signin-service/v1/x/login/authenticate", location)
    with pytest.raises(AuthError, match="unexpected location"):
        client._follow_login_redirects(start)  # pylint: disable=protected-access
    assert not client.gets


# --- portal host move (issue #67: drivesomethinggreater.com -> vwgroup-datahub.com) --

LEGACY_PORTAL = "https://eu-data-act.drivesomethinggreater.com"
MOVED_PORTAL = "https://eu-data-act2.vwgroup-datahub.com"


def test_client_targets_the_new_portal_host():
    """The portal now lives on vwgroup-datahub.com: the OIDC redirect_uri and the
    API calls use it (on the old host, 0.3.4 failed with "unexpected location")."""
    client = _login_client()
    assert client.base_url == PORTAL
    assert "redirect_uri=" + urlencode({"": PORTAL + "/login"})[1:] in client._build_authorize_url()  # pylint: disable=protected-access


def test_login_chain_may_cross_the_legacy_portal_host():
    """The old host is VW's and only redirects: a chain crossing it is followed."""
    client = _login_client({
        LEGACY_PORTAL + "/login": _FakeResp(LEGACY_PORTAL + "/login", status_code=301,
                                            headers={"Location": CALLBACK_URL}),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    start = _redirect(IDENTITY + "/oidc/v1/oauth/client/callback", LEGACY_PORTAL + "/login?code=y")
    client._finish_login(client._follow_login_redirects(start))  # pylint: disable=protected-access


def test_login_detects_a_portal_move():
    """A permanent redirect from the portal to another VW portal host is a move,
    not an attack: it is reported as such, with only the new host kept."""
    client = _login_client({
        PORTAL + "/login": _FakeResp(PORTAL + "/login?code=y", status_code=301,
                                     headers={"Location": MOVED_PORTAL + "/somewhere/else?code=y"}),
    })
    start = _redirect(IDENTITY + "/oidc/v1/oauth/client/callback", PORTAL + "/login?code=y")
    with pytest.raises(PortalMovedError) as excinfo:
        client._follow_login_redirects(start)  # pylint: disable=protected-access
    assert excinfo.value.base_url == MOVED_PORTAL


def test_login_starts_over_on_the_new_host_after_a_move(monkeypatch):
    """login() switches host and runs the login once more, now with the new
    redirect_uri, and says so in the log."""
    from carconnectivity_connectors.vw_eu_data_act import client as client_module  # pylint: disable=import-outside-toplevel
    warnings = []
    monkeypatch.setattr(client_module.LOG, "warning", lambda msg, *args: warnings.append(msg % args))
    client = _login_client()
    redirect_uris = []

    def _do_login():
        redirect_uris.append(client._build_authorize_url())  # pylint: disable=protected-access
        if len(redirect_uris) == 1:
            raise PortalMovedError(MOVED_PORTAL)

    client._do_login = _do_login
    client.login()

    assert client.base_url == MOVED_PORTAL
    assert urlencode({"": MOVED_PORTAL + "/login"})[1:] in redirect_uris[1]
    assert any("moved from " + PORTAL + " to " + MOVED_PORTAL in w for w in warnings)


def test_login_gives_up_when_the_portal_moves_twice():
    """A second move right after the first is not followed (no host hopping)."""
    client = _login_client()

    def _do_login():
        raise PortalMovedError(MOVED_PORTAL if client.base_url == PORTAL else "https://x.vwgroup-datahub.com")

    client._do_login = _do_login
    with pytest.raises(PortalMovedError):
        client.login()


@pytest.mark.parametrize("status, location, expected", [
    (301, MOVED_PORTAL + "/login", MOVED_PORTAL),
    (308, "https://euda.vwgroup-datahub.com/x", "https://euda.vwgroup-datahub.com"),
    (302, MOVED_PORTAL + "/login", None),                       # temporary: not a move
    (301, "http://eu-data-act2.vwgroup-datahub.com/login", None),  # not https
    (301, "https://eu-data-act2.vwgroup-datahub.com:8443/login", None),  # explicit port
    (301, "https://evilvwgroup-datahub.com/login", None),       # lookalike domain
    (301, "https://example.org/login", None),                   # foreign domain
    (301, LEGACY_PORTAL + "/login", None),                      # back to the legacy host
    (301, PORTAL + "/elsewhere", None),                         # same host
])
def test_portal_move_target(status, location, expected):
    from carconnectivity_connectors.vw_eu_data_act.client import (  # pylint: disable=import-outside-toplevel
        PORTAL_HOST, _portal_move_target)
    resp = _FakeResp(PORTAL + "/login", status_code=status, headers={"Location": location})
    assert _portal_move_target(resp, PORTAL_HOST) == expected


def test_portal_move_is_only_announced_by_the_portal():
    """The identity provider redirecting to a portal-domain host is not a move."""
    from carconnectivity_connectors.vw_eu_data_act.client import (  # pylint: disable=import-outside-toplevel
        PORTAL_HOST, _portal_move_target)
    resp = _FakeResp(IDENTITY + "/x", status_code=301, headers={"Location": MOVED_PORTAL + "/login"})
    assert _portal_move_target(resp, PORTAL_HOST) is None


def test_unexpected_portal_domain_redirect_hints_at_a_move():
    """A non-permanent redirect to an unknown VW portal host is refused, but the
    message points at a probable portal move so the cause is obvious next time."""
    client = _login_client()
    start = _redirect(IDENTITY + "/oidc/v1/oauth/client/callback", MOVED_PORTAL + "/login")
    with pytest.raises(AuthError, match="portal may have moved"):
        client._follow_login_redirects(start)  # pylint: disable=protected-access


def test_api_call_follows_a_portal_move(monkeypatch):
    """The old host rewrites API paths behind its 301 (e.g. /proxy_api/euda-apim
    -> /euda-b2u) and those answer 404, which looked like "no data" (#67). The
    first hop of the redirect history reveals the move: the client switches
    host, logs in there and repeats the request on the same path."""
    client = EudaApiClient(email="user@example.com", password="secret")
    path = "/proxy_api/euda-apim/datadelivery/vehicles/VIN1/id/list"
    hop = _FakeResp(PORTAL + path, status_code=301,
                    headers={"Location": MOVED_PORTAL + "/euda-b2u/datadelivery/vehicles/VIN1/id/list"})
    rewritten_404 = _http_response(404)
    rewritten_404.history = [hop]
    ok = _http_response(200)
    ok._content = b'[{"name": "a.zip", "createdOn": "2026-11-16T10:00:00Z"}]'  # pylint: disable=protected-access
    requested = []

    def _session_get(url, *, headers=None):
        requested.append(url)
        return rewritten_404 if len(requested) == 1 else ok

    logins = []
    monkeypatch.setattr(client, "_session_get", _session_get)
    monkeypatch.setattr(client, "login", lambda: logins.append(client.base_url))
    monkeypatch.setattr(client, "ensure_login", lambda: None)

    assert client.list_datasets("VIN1", "id") == [{"name": "a.zip", "createdOn": "2026-11-16T10:00:00Z"}]
    assert requested == [PORTAL + path, MOVED_PORTAL + path]
    assert logins == [MOVED_PORTAL]


def test_login_redirect_loop_is_bounded():
    loop = IDENTITY + "/loop"
    client = _login_client({loop: _redirect(loop, loop)})
    with pytest.raises(AuthError, match="exceeded 10 hops"):
        client._follow_login_redirects(_redirect(loop, loop))  # pylint: disable=protected-access
    assert len(client.gets) == 10


SIGNIN_HTML = """<form action="/signin-service/v1/x/login/identifier">
<input name="_csrf" value="c1"><input name="relayState" value="r1"><input name="hmac" value="h1"></form>"""
AUTHENTICATE_HTML = """<script>window._IDK = { templateModel: {"hmac": "h2", "relayState": "r2"},
csrf_token: 'c2' };</script>
<form action="/signin-service/v1/x/login/authenticate"></form>"""


@pytest.mark.parametrize("brand", sorted(BRANDS))
def test_full_login_flow_follows_vw_requirements(brand):
    """End to end: no priming GET of the portal home page, credentials POSTed
    without automatic redirects, and the login ends on the callback without
    fetching the CMS page or probing the API. The flow follows the page, not
    the brand."""
    client = _login_client(brand=brand, routes={
        IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login", text=SIGNIN_HTML),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append((url, data, kwargs))
        if url.endswith("/identifier"):
            return _FakeResp(IDENTITY + "/signin-service/v1/x/login/authenticate?relayState=r2",
                             text=AUTHENTICATE_HTML)
        return _redirect(url, CALLBACK_URL)

    client._session.post = _post
    client.login()

    fetched = [url.split("?", 1)[0] for url, _ in client.gets]
    assert fetched == [AUTH_START, IDENTITY + "/oidc/v1/authorize", PORTAL + "/services/callbacklogin"]
    assert posts[0][0] == IDENTITY + "/signin-service/v1/x/login/identifier"
    assert posts[0][1]["email"] == "u" and "password" not in posts[0][1]
    assert posts[1][0] == IDENTITY + "/signin-service/v1/x/login/authenticate"
    assert posts[1][1]["password"] == "p"
    assert posts[1][2]["allow_redirects"] is False
    assert client._logged_in  # pylint: disable=protected-access


AUTH0_LOGIN_URL = IDENTITY + "/u/login?state=s1"
AUTH0_SIGNIN_HTML = """<form method="POST" class="c-form">
<input type="hidden" name="state" value="s1">
<input type="text" name="username" value=""><input type="password" name="password">
<button type="submit" name="action" value="default">Continue</button></form>"""


@pytest.mark.parametrize("brand", sorted(BRANDS))
def test_full_login_flow_auth0_universal_login(brand):
    """Auth0 Universal Login (Oct 2026, issue #60): a single POST of
    state/username/password back to the /u/login URL, then the usual manual
    redirect chain (/authorize/resume, OIDC callback) to the portal. Whatever
    the brand: VW moves brands to Auth0 one at a time."""
    resume = IDENTITY + "/authorize/resume"
    identity_callback = IDENTITY + "/oidc/v1/oauth/client/callback"
    client = _login_client(brand=brand, routes={
        IDENTITY + "/oidc/v1/authorize": _FakeResp(AUTH0_LOGIN_URL, text=AUTH0_SIGNIN_HTML),
        resume: _redirect(resume + "?state=s1", identity_callback + "?code=y"),
        identity_callback: _redirect(identity_callback + "?code=y", CALLBACK_URL),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append((url, data, kwargs))
        return _redirect(url, "/authorize/resume?state=s1")

    client._session.post = _post
    client.login()

    assert len(posts) == 1
    url, data, kwargs = posts[0]
    assert url == AUTH0_LOGIN_URL
    assert data == {"state": "s1", "username": "u", "password": "p"}
    assert kwargs["allow_redirects"] is False
    assert [u.split("?", 1)[0] for u, _ in client.gets] == [
        AUTH_START, IDENTITY + "/oidc/v1/authorize", resume, identity_callback, PORTAL + "/services/callbacklogin"]
    assert client._logged_in  # pylint: disable=protected-access


GROUP_IDENTITY = "https://group.identity.vwgroup.io"


@pytest.mark.parametrize("brand", sorted(BRANDS))
def test_login_follows_the_identity_service_the_portal_picks(brand):
    """EU Data Act 2.0.0 (2026-12-17): the portal moves brands one at a time to
    group.identity.vwgroup.io and its callback checks a login_nonce cookie set
    by its own login start. The client starts there like the login button
    (brand key, Referer of the login page) and follows the service the portal
    picks, whatever the brand: a later move needs no update."""
    resume = GROUP_IDENTITY + "/authorize/resume"
    authorize = (GROUP_IDENTITY + "/authorize?client_id=c&response_type=code&nonce=n1&state=s0"
                 "&redirect_uri=" + PORTAL + "/login")
    login_url = GROUP_IDENTITY + "/u/login?state=s1"
    client = _login_client(brand=brand, routes={
        AUTH_START: _portal_start_redirect(authorize),
        GROUP_IDENTITY + "/authorize": _FakeResp(login_url, text=AUTH0_SIGNIN_HTML),
        resume: _redirect(resume + "?state=s1", CALLBACK_URL),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append((url, data, kwargs))
        return _redirect(url, "/authorize/resume?state=s1")

    client._session.post = _post
    client.login()

    start_url, start_kwargs = client.gets[0]
    assert start_url.split("?", 1)[0] == AUTH_START
    assert f"brand={BRANDS[brand].key}" in start_url and "method=login" in start_url
    assert start_kwargs["headers"]["Referer"] == PORTAL + "/si/sl/login.html"
    assert start_kwargs["allow_redirects"] is False
    assert client.gets[1][0] == authorize
    assert [(url, data) for url, data, _ in posts] == [
        (login_url, {"state": "s1", "username": "u", "password": "p"})]
    assert client._logged_in  # pylint: disable=protected-access


def test_login_start_tries_the_portal_default_locale_once():
    """The servlet answers HTTP 500 for a Referer it does not accept: the
    portal's own de/en login page is tried once before giving up."""
    client = _login_client()
    authorize = client._build_authorize_url()  # pylint: disable=protected-access
    answers = [_FakeResp(AUTH_START, status_code=500), _portal_start_redirect(authorize)]
    referers = []

    def _get(url, **kwargs):
        referers.append(kwargs["headers"]["Referer"])
        return answers.pop(0)

    client._session.get = _get
    assert client._portal_authorize_url() == authorize  # pylint: disable=protected-access
    assert referers == [PORTAL + "/si/sl/login.html", PORTAL + "/de/en/login.html"]


def test_login_falls_back_to_the_classic_identity_service(monkeypatch):
    """If the portal does not start the login, the classic authorize URL built
    by the client is used (fine for brands not moved yet), with a warning."""
    from carconnectivity_connectors.vw_eu_data_act import client as client_module  # pylint: disable=import-outside-toplevel
    warnings = []
    monkeypatch.setattr(client_module.LOG, "warning", lambda msg, *args: warnings.append(msg % args))
    client = _login_client(routes={
        AUTH_START: _FakeResp(AUTH_START, status_code=500),
        IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login", status_code=503),
    })
    client._session.post = lambda *a, **k: pytest.fail("POST after a failed sign-in page")
    with pytest.raises(AuthError):
        client.login()
    fetched = [url.split("?", 1)[0] for url, _ in client.gets]
    assert fetched == [AUTH_START, AUTH_START, IDENTITY + "/oidc/v1/authorize"]
    assert any("did not start the login" in w for w in warnings)


@pytest.mark.parametrize("location, expected", [
    (PORTAL + "/content/euda/fr/fr/redirect.html?" + urlencode(
        {"redirect": GROUP_IDENTITY + "/authorize?nonce=n"}), GROUP_IDENTITY + "/authorize?nonce=n"),
    (PORTAL + "/content/euda/fr/fr/redirect.html?" + urlencode(
        {"redirect": IDENTITY + "/oidc/v1/authorize?a=1"}), IDENTITY + "/oidc/v1/authorize?a=1"),
    (GROUP_IDENTITY + "/authorize?nonce=n", GROUP_IDENTITY + "/authorize?nonce=n"),
    (PORTAL + "/content/euda/fr/fr/redirect.html?" + urlencode(
        {"redirect": "https://evil.example/authorize"}), None),
    (PORTAL + "/content/euda/fr/fr/redirect.html?" + urlencode(
        {"redirect": "http://group.identity.vwgroup.io/authorize"}), None),
    (PORTAL + "/content/euda/fr/fr/login.html", None),
    ("https://identity.vwgroup.io.evil.example/authorize", None),
])
def test_authorize_url_from_portal_redirect(location, expected):
    """Only an https authorize URL on a VW identity host is taken from the
    portal's login start: credentials are never sent anywhere else."""
    from carconnectivity_connectors.vw_eu_data_act.client import (  # pylint: disable=import-outside-toplevel
        PORTAL_HOST, _authorize_url_from_redirect)
    assert _authorize_url_from_redirect(location, PORTAL_HOST) == expected


def test_portal_login_start_to_a_foreign_host_falls_back():
    """A login start pointing outside the VW identity hosts is ignored."""
    client = _login_client(routes={AUTH_START: _portal_start_redirect("https://evil.example/authorize")})
    assert client._portal_authorize_url() is None  # pylint: disable=protected-access


def test_group_identity_service_pages_are_handled_like_the_classic_one():
    """Bad credentials and the v2 marketing consent page are recognised on the
    group identity service too; the skip POST carries that service's Origin."""
    from carconnectivity_connectors.vw_eu_data_act.client import (  # pylint: disable=import-outside-toplevel
        _is_sign_in_page_again, _marketing_consent_v2_skip)
    assert _is_sign_in_page_again(GROUP_IDENTITY + "/u/login?state=s1", AUTH0_SIGNIN_HTML)
    consent = GROUP_IDENTITY + "/v2/login/ui/marketing-consent?relayState=r1&state=s1"
    assert _marketing_consent_v2_skip(consent) == (
        GROUP_IDENTITY + "/v2/login/ui/marketing-consent/skip", {"relayState": "r1", "state": "s1"})

    client = _login_client()
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append((url, kwargs["headers"]))
        return _redirect(url, CALLBACK_URL)

    client._session.post = _post
    client._session.get = lambda url, **kwargs: _callback_resp()
    client._follow_login_redirects(_FakeResp(consent))  # pylint: disable=protected-access
    assert posts[0][1]["Origin"] == GROUP_IDENTITY


def test_login_auth0_split_identifier_and_password_pages():
    """Auth0 can also ask for the identifier and the password on two pages
    (/u/login/identifier, then /u/login/password): each form gets what it asks
    for, the password only on the password page."""
    identifier_url = IDENTITY + "/u/login/identifier?state=s1"
    password_url = IDENTITY + "/u/login/password?state=s2"
    client = _login_client({
        IDENTITY + "/oidc/v1/authorize": _FakeResp(identifier_url, text=(
            '<form method="POST"><input type="hidden" name="state" value="s1">'
            '<input name="username"></form>')),
        IDENTITY + "/u/login/password": _FakeResp(password_url, text=(
            '<form method="POST"><input type="hidden" name="state" value="s2">'
            '<input type="hidden" name="username" value="u"><input type="password" name="password"></form>')),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append((url, data))
        if url == identifier_url:
            return _redirect(url, "/u/login/password?state=s2")
        return _redirect(url, CALLBACK_URL)

    client._session.post = _post
    client.login()

    assert posts == [(identifier_url, {"state": "s1", "username": "u"}),
                     (password_url, {"state": "s2", "username": "u", "password": "p"})]
    assert client._logged_in  # pylint: disable=protected-access


def test_login_bad_password_is_sent_once():
    """A re-rendered Auth0 form after the password POST is a credentials
    failure: reported as such, and the password is never POSTed again."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(AUTH0_LOGIN_URL, text=AUTH0_SIGNIN_HTML)})
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append(url)
        return _FakeResp(AUTH0_LOGIN_URL, status_code=400, text=AUTH0_SIGNIN_HTML)

    client._session.post = _post
    with pytest.raises(AuthError, match="check email and password"):
        client.login()
    assert posts == [AUTH0_LOGIN_URL]


def test_login_unknown_email_is_not_reposted():
    """signin-service re-rendering the identifier page after the email POST
    means the email was not taken: stop, do not POST it again."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login",
                                                                        text=SIGNIN_HTML)})
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append(url)
        return _FakeResp(IDENTITY + "/signin-service/v1/x/login", text=SIGNIN_HTML)

    client._session.post = _post
    with pytest.raises(AuthError, match="check the email address"):
        client.login()
    assert len(posts) == 1


REGISTER_HTML = """<script>window._IDK = { templateModel: {"template": "registerCredentials", "hmac": "h3",
"relayState": "r3"}, csrf_token: 'c3' };</script>
<form action="/signin-service/v1/x/register"><input name="email"><input name="password"></form>"""


@pytest.mark.parametrize("next_url, next_html", [
    # signin-service sends an unknown email to its registration page (seen live
    # 2026-11-01): it asks for an email and a password too
    (IDENTITY + "/signin-service/v1/x/register", REGISTER_HTML),
    (IDENTITY + "/u/signup?state=s1", '<form><input name="state" value="s1"><input name="email">'
                                     '<input name="password"></form>'),
])
def test_login_never_posts_credentials_to_a_registration_page(next_url, next_html):
    """An unknown email lands on an account creation page: it is reported as
    such and nothing is POSTed to it."""
    client = _login_client({
        IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login", text=SIGNIN_HTML),
        next_url.split("?", 1)[0]: _FakeResp(next_url, text=next_html),
    })
    posts = []

    def _post(url, data=None, **kwargs):
        posts.append(url)
        return _redirect(url, next_url)

    client._session.post = _post
    with pytest.raises(AuthError, match="check the email address"):
        client.login()
    assert posts == [IDENTITY + "/signin-service/v1/x/login/identifier"]


def test_login_form_posting_elsewhere_is_refused():
    """Credentials are only ever POSTed over https to the identity host."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(AUTH0_LOGIN_URL, text=(
        '<form action="https://attacker.example/u/login"><input name="username"><input name="password"></form>'))})
    client._session.post = lambda *a, **k: pytest.fail("credentials POSTed off the identity host")
    with pytest.raises(AuthError, match="unexpected location"):
        client.login()


@pytest.mark.parametrize("status", [200, 400])
def test_login_auth0_bad_credentials_detected(status):
    """Auth0 re-renders /u/login (HTTP 400) on a wrong email or password: that
    must read as a credentials problem, not a generic "Login rejected"."""
    client = _login_client()
    with pytest.raises(AuthError, match="check email and password"):
        client._finish_login(_FakeResp(AUTH0_LOGIN_URL, status_code=status,  # pylint: disable=protected-access
                                       text=AUTH0_SIGNIN_HTML))


@pytest.mark.parametrize("status", [404, 503])
def test_login_auth0_outage_is_not_a_credentials_failure(status):
    client = _login_client()
    with pytest.raises(AuthError, match="identity service unavailable") as excinfo:
        client._finish_login(_FakeResp(AUTH0_LOGIN_URL, status_code=status))  # pylint: disable=protected-access
    assert "check email and password" not in str(excinfo.value)


def test_login_unknown_sign_in_form_still_reported():
    """A form that is neither the old VW identity form nor Auth0's keeps the
    "could not parse" message, listing the field names it found."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(
        AUTH0_LOGIN_URL, text='<form><input name="state" value="s1"><input name="otp"></form>')})
    client._session.post = lambda *a, **k: pytest.fail("POST on an unknown sign-in form")
    with pytest.raises(AuthError, match=r"parse the sign-in form \(fields found: \['otp', 'state'\]\)"):
        client.login()


# --- login flow changes (EU Data Act 2.0.0, "Identity Kit" change, 2026-12-14) ---

def test_unrecognised_sign_in_page_is_a_login_flow_change_with_a_trace():
    """A first sign-in page with no known form is VW changing its login, not
    the password: LoginFlowError, carrying an anonymized trace (names, never
    values)."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(
        AUTH0_LOGIN_URL, text='<form action="/new/login?x=secret"><input name="state" value="s3cr3t-state">'
                              '<input name="otp"></form>')})
    client._session.post = lambda *a, **k: pytest.fail("POST on an unknown sign-in form")
    with pytest.raises(LoginFlowError) as excinfo:
        client.login()
    trace = excinfo.value.trace
    assert trace == client.login_trace
    assert trace[0]["step"] == "portal login start"
    assert trace[1:] == [{"step": "sign-in page", "status": 200, "url": "identity.vwgroup.io/u/login",
                      "fields": ["otp", "state"], "action": "/new/login",
                      "markers": {"forms": 1, "idk_object": False, "template_model": False, "csrf_token": False,
                                  "auth0": False, "error_code": False, "bytes": len(
                                      '<form action="/new/login?x=secret"><input name="state" '
                                      'value="s3cr3t-state"><input name="otp"></form>')}}]
    assert "s3cr3t" not in format_login_trace(trace) and "secret" not in format_login_trace(trace)


def test_full_login_trace_holds_no_values():
    """The trace of a whole signin-service login names every step and field
    without any value, cookie or credential."""
    client = _login_client(routes={
        IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login", text=SIGNIN_HTML),
        PORTAL + "/services/callbacklogin": _callback_resp(),
    })

    def _post(url, data=None, **kwargs):
        if url.endswith("/identifier"):
            return _FakeResp(IDENTITY + "/signin-service/v1/x/login/authenticate?relayState=r2",
                             text=AUTHENTICATE_HTML)
        return _redirect(url, CALLBACK_URL)

    client._session.post = _post
    client.login()

    steps = [entry["step"] for entry in client.login_trace]
    assert steps == ["portal login start", "sign-in page", "signin-service identifier step POST",
                     "signin-service password step POST", "redirect"]
    assert client.login_trace[2]["fields"] == ["_csrf", "hmac", "relayState"]
    assert client.login_trace[2]["markers"]["idk_object"] is True
    assert client.login_trace[2]["model_keys"] == ["hmac", "relayState"]
    assert client.login_trace[4]["cookies"] == ["access_token"]
    text = format_login_trace(client.login_trace)
    for value in ("c1", "r1", "h1", "c2", "r2", "h2", "tok", "code", "state"):
        assert not re.search(rf"\b{value}\b", text), value


def test_login_trace_is_bounded():
    client = _login_client()
    for _ in range(MAX_LOGIN_TRACE + 5):
        client._trace("redirect", _FakeResp(IDENTITY + "/x"))  # pylint: disable=protected-access
    assert len(client.login_trace) == MAX_LOGIN_TRACE


def test_redact_path_drops_user_and_client_ids():
    assert _redact_path("/signin-service/v1/consent/marketing/1a2b3c4d-5e6f-7a8b-9c0d-112233445566/"
                        "9b58543e-1c15-4193-91d5-8a14145bebb0@apps_vw-dilab_com/0") == \
        "/signin-service/v1/consent/marketing/*/*/0"
    assert _redact_path("/u/login/password") == "/u/login/password"


def test_unknown_page_after_the_email_is_a_login_flow_change():
    """After the email, a page with no form that is not an account creation
    page and carries no error is a flow the client does not know."""
    client = _login_client({
        IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login", text=SIGNIN_HTML),
        IDENTITY + "/signin-service/v2/x/login/passkey": _FakeResp(
            IDENTITY + "/signin-service/v2/x/login/passkey", text="<div id='app'></div>"),
    })
    client._session.post = lambda url, **k: _redirect(url, IDENTITY + "/signin-service/v2/x/login/passkey")
    with pytest.raises(LoginFlowError, match="recognisable password form") as excinfo:
        client.login()
    assert [entry["step"] for entry in excinfo.value.trace] == [
        "portal login start", "sign-in page", "signin-service identifier step POST", "redirect"]


def test_page_error_after_the_email_stays_an_account_problem():
    """An error the identity page states itself (e.g. a locked account) is
    about the account: AuthError with that text, not a flow change."""
    error_html = '<script>window._IDK = { templateModel: {"error": "Account locked"} };</script>'
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login",
                                                                        text=SIGNIN_HTML)})
    client._session.post = lambda url, **k: _FakeResp(IDENTITY + "/signin-service/v1/x/login/error",
                                                      text=error_html)
    with pytest.raises(AuthError, match="Account locked") as excinfo:
        client.login()
    assert not isinstance(excinfo.value, LoginFlowError)


def test_credentials_problems_are_not_login_flow_changes():
    """Wrong password, unknown email and registration pages keep a plain
    AuthError: the user has something to fix there."""
    client = _login_client({IDENTITY + "/oidc/v1/authorize": _FakeResp(AUTH0_LOGIN_URL, text=AUTH0_SIGNIN_HTML)})
    client._session.post = lambda url, **k: _FakeResp(AUTH0_LOGIN_URL, status_code=400, text=AUTH0_SIGNIN_HTML)
    with pytest.raises(AuthError) as excinfo:
        client.login()
    assert not isinstance(excinfo.value, LoginFlowError)

    client = _login_client({
        IDENTITY + "/oidc/v1/authorize": _FakeResp(IDENTITY + "/signin-service/v1/x/login", text=SIGNIN_HTML),
        IDENTITY + "/signin-service/v1/x/register": _FakeResp(IDENTITY + "/signin-service/v1/x/register",
                                                              text=REGISTER_HTML),
    })
    client._session.post = lambda url, **k: _redirect(url, IDENTITY + "/signin-service/v1/x/register")
    with pytest.raises(AuthError, match="check the email address") as excinfo:
        client.login()
    assert not isinstance(excinfo.value, LoginFlowError)


@pytest.mark.parametrize("resp", [
    _FakeResp(PORTAL + "/login?code=secret"),
    _FakeResp(IDENTITY + "/v3/new-step/1a2b3c4d-5e6f-7a8b-9c0d-112233445566"),
    _callback_resp(cookies={"other_session": "x"}),
], ids=["portal page", "unknown identity page", "callback without access_token"])
def test_unknown_end_of_login_is_a_login_flow_change(resp):
    """Credentials accepted but the login ends somewhere unknown, or the
    callback sets another session cookie: the flow changed. The message keeps
    the query and the ids out."""
    client = _login_client()
    with pytest.raises(LoginFlowError) as excinfo:
        client._finish_login(resp)  # pylint: disable=protected-access
    assert "secret" not in str(excinfo.value) and "1a2b3c4d" not in str(excinfo.value)


def test_user_agent_is_rfc9110_product_token():
    """VW asked community clients for a product token, not a browser UA."""
    ua = EudaApiClient(email="u", password="p")._session.headers["User-Agent"]
    assert re.fullmatch(r"carconnectivity-connector-vw-eu-data-act/[!#$%&'*+\-.^_`|~0-9A-Za-z]+", ua)
    assert "Mozilla" not in ua


# --- datapoints identified by key only (issues #12 / #33) --------------------

def test_dataset_lookup_by_key():
    """Datapoints whose dataFieldName carries no meaning must be reachable by
    their portal key."""
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "386"},
        {"key": "57b433c8-3dcc-3fbf-9b38-74f8f6480682", "dataFieldName": "value", "value": "7"},
    ]})

    assert ds.value_by_key(KEY_PRIMARY_RANGE) == 386
    assert ds.by_key(KEY_PRIMARY_RANGE).field_name == "value"
    assert ds.value_by_key("no-such-key") is None


def test_range_by_key_when_no_named_field(connector):
    """An ID.4 reporting no cruising_range_* field at all delivers the range as
    a bare 'value' datapoint identified only by its key (issue #33): it must
    still reach drive.range."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "386"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    drive = garage.get_vehicle(VIN).get_electric_drive()
    assert drive.range.value == 386
    assert drive.range.unit == Length.KM


def test_range_by_key_stays_km_despite_companion_unit(connector):
    """The bare range is in km even when its companion 'unit' says MILES: that
    unit is the car's display unit (issue #70, a UK Raval sending 357 with unit
    MILES next to estimatedcruisingrangeprimary 222 MILES)."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "357"},
        {"key": KEY_PRIMARY_RANGE_UNIT, "dataFieldName": "unit", "value": "MILES"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    assert vehicle.get_electric_drive().range.value == 357
    assert vehicle.get_electric_drive().range.unit == Length.KM
    assert vehicle.drives.total_range.unit == Length.KM


def test_named_primary_range_wins_over_key_with_its_unit(connector):
    """estimatedcruisingrangeprimary.value comes with a matching .unit, so it is
    preferred over the bare key-identified value (issue #70)."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "357"},
        {"key": "r1", "dataFieldName": "estimatedcruisingrangeprimary.value", "value": "222"},
        {"key": "r2", "dataFieldName": "estimatedcruisingrangeprimary.unit", "value": "MILES"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    vehicle = garage.get_vehicle(VIN)
    assert vehicle.get_electric_drive().range.value == 222
    assert vehicle.get_electric_drive().range.unit == Length.MI
    assert vehicle.drives.total_range.value == 222
    assert vehicle.drives.total_range.unit == Length.MI


def test_named_primary_range_ignored_on_phev(connector):
    """estimatedcruisingrangeprimary is the *primary* range like the bare key:
    the combustion one on a hybrid, never pushed onto its electric drive."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": "f1000000-0000-0000-0000-000000000001",
         "dataFieldName": "fuel_level_current_level", "value": "33"},
        {"key": "r1", "dataFieldName": "estimatedcruisingrangeprimary.value", "value": "500"},
    ]}))

    assert garage.get_vehicle(VIN).get_electric_drive().range.value is None


def test_named_range_field_wins_over_key(connector):
    """The by-key lookup is a fallback: a vehicle sending the named field keeps
    using it."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": "55e0d40b-38ed-3cb5-9dcd-6193df6fc493",
         "dataFieldName": "cruising_range_primary_engine", "value": "300"},
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "999"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access

    assert garage.get_vehicle(VIN).get_electric_drive().range.value == 300


def test_range_key_ignored_on_phev(connector):
    """The key holds the *primary* range, which is the combustion one as soon
    as there is an engine: it must never be pushed onto the electric drive of a
    hybrid, including on a snapshot that carries no fuel field of its own."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    # First snapshot establishes the hybrid drivetrain (electric + fuel).
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": "f1000000-0000-0000-0000-000000000001",
         "dataFieldName": "fuel_level_current_level", "value": "33"},
    ]}))

    # A later snapshot without any named range must NOT publish the primary
    # (fuel) range as the electric one.
    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "ae0294b4-1286-3e98-a818-1485b8d88430", "dataFieldName": "state_of_charge",
         "value": "80"},
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "999"},
    ]}))

    assert garage.get_vehicle(VIN).get_electric_drive().range.value is None


def test_bare_value_not_reported_as_unmapped():
    """Bare 'value'/'unit' leaves are handled by key, so they must not show up
    in the unmapped-sensor diagnostics."""
    assert 'value' in KNOWN_MAPPED_FIELDS
    assert 'unit' in KNOWN_MAPPED_FIELDS


# --- terms-and-conditions auto-acceptance (issue #15) ------------------------

TERMS_URL = ("https://identity.vwgroup.io/signin-service/v1/xxx@apps_vw-dilab_com/"
             "terms-and-conditions?relayState=rs1&updated=dataprivacy")

# Shape observed in issue #15: the acceptance form lives in the JS
# templateModel, with the pending document under legalDocuments[0].
TERMS_HTML = """
<script>
window._IDK = {
  templateModel: {"relayState": "rs1", "hmac": "h1", "countryOfResidence": "ch",
    "loginUrl": "/signin-service/v1/xxx@apps_vw-dilab_com/terms-and-conditions",
    "legalDocuments": [{"name": "dataPrivacy", "textId": "t16",
      "majorVersion": 16, "minorVersion": 1,
      "skippable": false, "declinable": true, "saveLink": "/save",
      "skipLink": "/skip", "declineLink": "/decline", "changeSummary": "upd"}]},
  csrf_token: 'tok123'
};
</script>
"""


def _terms_client(accept, post_result):
    """Client whose POSTs are captured."""
    client = EudaApiClient(email="u", password="p", accept_terms_on_login=accept)
    calls = []

    def _post(url, data=None, **kwargs):
        calls.append((url, data))
        return post_result

    client._session.post = _post
    return client, calls


def test_terms_interstitial_accepted_when_opted_in():
    """With accept_terms_on_login, the acceptance form embedded in the
    interstitial's templateModel is POSTed (issue #15 recipe: countryOfResidence
    upper-cased, legalDocuments[0].* flattened with yes/no booleans, link and
    version keys excluded, _csrf from csrf_token) and the login completes."""
    client, calls = _terms_client(True, _callback_resp())
    client._finish_login(_FakeResp(TERMS_URL, status_code=200, text=TERMS_HTML))  # pylint: disable=protected-access

    assert len(calls) == 1
    url, data = calls[0]
    assert url == "https://identity.vwgroup.io/signin-service/v1/xxx@apps_vw-dilab_com/terms-and-conditions"
    assert data["relayState"] == "rs1"
    assert data["hmac"] == "h1"
    assert data["_csrf"] == "tok123"
    assert data["countryOfResidence"] == "CH"
    assert data["legalDocuments[0].skippable"] == "no"
    assert data["legalDocuments[0].declinable"] == "yes"
    assert data["legalDocuments[0].saveLink"] == "/save"
    assert data["legalDocuments[0].name"] == "dataPrivacy"
    for excluded in ("majorVersion", "minorVersion", "skipLink", "declineLink", "changeSummary"):
        assert f"legalDocuments[0].{excluded}" not in data


def test_terms_interstitial_still_raises_without_opt_in():
    """Without the opt-in, the interstitial keeps raising the dedicated
    AuthError and nothing is POSTed on the user's behalf."""
    client, calls = _terms_client(False, None)
    with pytest.raises(AuthError, match="terms and conditions"):
        client._finish_login(_FakeResp(TERMS_URL, status_code=200, text=TERMS_HTML))  # pylint: disable=protected-access
    assert not calls


def test_terms_acceptance_does_not_loop():
    """If the IdP serves the interstitial again after the acceptance POST, the
    login fails instead of retrying forever."""
    still_terms = _FakeResp(TERMS_URL, status_code=200, text=TERMS_HTML)
    client, calls = _terms_client(True, still_terms)
    with pytest.raises(AuthError, match="terms and conditions"):
        client._finish_login(_FakeResp(TERMS_URL, status_code=200, text=TERMS_HTML))  # pylint: disable=protected-access
    assert len(calls) == 1


# --- session headers (issue #15) ---------------------------------------------

def test_session_sends_locale_headers():
    """The session must send a browser-like header set: the IdP routes
    header-less clients to legal interstitials a browser never sees (issue
    #15). Accept-Language follows the configured country/language."""
    client = EudaApiClient(email="u", password="p", country="ch", language="fr")
    assert client._session.headers["Accept-Language"] == "fr-CH,fr;q=0.9,en;q=0.8"
    assert "text/html" in client._session.headers["Accept"]
    assert "*/*" in client._session.headers["Accept"]


def test_session_accept_language_default_and_english():
    """Default locale (si/sl) and an English locale (no duplicate 'en' tail)."""
    default = EudaApiClient(email="u", password="p")
    assert default._session.headers["Accept-Language"] == "sl-SI,sl;q=0.9,en;q=0.8"
    english = EudaApiClient(email="u", password="p", country="ie", language="en")
    assert english._session.headers["Accept-Language"] == "en-IE,en;q=0.9"


# --- real ID.4 export (issue #33) --------------------------------------------

ID4_SAMPLE = os.path.join(os.path.dirname(__file__), "id4_sample_dataset.json")


def _load_id4() -> Dataset:
    with open(ID4_SAMPLE, "r", encoding="utf-8-sig") as fh:
        return Dataset.from_json(json.load(fh))


def test_id4_export_has_no_named_range_field():
    """Premise of issue #33, locked against future edits of the fixture: this
    vehicle reports no cruising_range_* field whatsoever, only the bare
    key-identified 'value' entry."""
    ds = _load_id4()
    for name in ("range", "cruising_range_primary_engine",
                 "cruising_range_secondary_engine", "cruising_range_combined"):
        assert ds.by_field(name) is None
    assert ds.value_by_key(KEY_PRIMARY_RANGE) == 386


def test_id4_real_export_maps_range_and_total(connector):
    """End-to-end on the real anonymised export contributed in issue #33: the
    key-identified range reaches drive.range, and the vehicle's total range
    equals it since this EV has a single drive."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _load_id4())  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert isinstance(v, VWEudaElectricVehicle)
    drive = v.get_electric_drive()
    assert drive.range.value == 386
    assert drive.range.unit == Length.KM
    assert drive.level.value == 80
    assert v.drives.total_range.value == 386


def test_total_range_key_fallback_skipped_on_hybrid(connector):
    """The single-drive fallback must not fire once the car has an engine: the
    key holds the primary (combustion) range there."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "h1", "dataFieldName": "fuel_level_current_level", "value": "50"},
        {"key": "h2", "dataFieldName": "state_of_charge", "value": "80"},
        {"key": KEY_PRIMARY_RANGE, "dataFieldName": "value", "value": "999"},
    ]}))

    assert garage.get_vehicle(VIN).drives.total_range.value is None


# --- combined range reconstruction -------------------------------------------

def _range_dataset(entries):
    return Dataset.from_json({"vin": VIN, "Data": [
        {"key": f"r{i}", "dataFieldName": name, "value": value}
        for i, (name, value) in enumerate(entries)
    ]})


def test_combined_range_reconstructed_from_engines(connector):
    """A PHEV reporting both per-engine ranges but an empty combined slot must
    still get a total range, summed from the components."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _range_dataset([  # pylint: disable=protected-access
        ("cruising_range_primary_engine", "630"),
        ("cruising_range_secondary_engine", "51"),
        ("cruising_range_combined", ""),
        ("fuel_level_current_level", "100"),
        ("state_of_charge", "88"),
    ]))

    assert garage.get_vehicle(VIN).drives.total_range.value == 681


def test_portal_combined_range_wins_over_sum(connector):
    """A value actually reported by the portal takes precedence over the sum."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _range_dataset([  # pylint: disable=protected-access
        ("cruising_range_primary_engine", "630"),
        ("cruising_range_secondary_engine", "51"),
        ("cruising_range_combined", "700"),
        ("fuel_level_current_level", "100"),
        ("state_of_charge", "88"),
    ]))

    assert garage.get_vehicle(VIN).drives.total_range.value == 700


def test_combined_range_single_engine(connector):
    """With a single per-engine range the total equals it, and a dataset with
    no per-engine range at all leaves the total unset."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _range_dataset([  # pylint: disable=protected-access
        ("cruising_range_primary_engine", "420"),
    ]))
    assert garage.get_vehicle(VIN).drives.total_range.value == 420

    other = "WVWZZZE1ZLP000999"
    garage.add_vehicle(other, VWEudaVehicle(vin=other, garage=garage, managing_connector=connector))
    connector._map_dataset(other, Dataset.from_json({"vin": other, "Data": [  # pylint: disable=protected-access
        {"key": "x1", "dataFieldName": "mileage.value", "value": "1000"},
    ]}))
    assert garage.get_vehicle(other).drives.total_range.value is None


# --- maintenance countdown sign ----------------------------------------------

def _maintenance_dataset(insp_dist, oil_dist):
    return Dataset.from_json({"vin": VIN, "Data": [
        {"key": "m1", "dataFieldName": "maintenance_interval_distance_until_inspection",
         "value": str(insp_dist)},
        {"key": "m2", "dataFieldName": "maintenance_interval_distance_until_oil_change",
         "value": str(oil_dist)},
    ]})


def test_maintenance_distance_remaining_is_positive(connector):
    """The portal counts down toward zero, so a negative reading means "still
    remaining" and must surface as a positive distance."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _maintenance_dataset(-23500, -12000))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.maintenance.inspection_due_after.value == 23500
    assert v.maintenance.oil_service_due_after.value == 12000


def test_maintenance_distance_overdue_stays_negative(connector):
    """A positive portal reading means the service is overdue. Taking the
    absolute value would render "overdue by 500 km" exactly like "500 km
    remaining"; negating keeps the two states apart."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _maintenance_dataset(500, 1200))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.maintenance.inspection_due_after.value == -500
    assert v.maintenance.oil_service_due_after.value == -1200


def test_maintenance_distance_due_now_is_zero(connector):
    """Zero is the due point and must stay zero."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _maintenance_dataset(0, 0))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.maintenance.inspection_due_after.value == 0
    assert v.maintenance.oil_service_due_after.value == 0


# --- Born battery_level_HV SoC (issue #38) -----------------------------------

BORN_REDUCED_SAMPLE = os.path.join(os.path.dirname(__file__), "born_reduced_sample_dataset.json")
BORN_FULL_SAMPLE = os.path.join(os.path.dirname(__file__), "born_full_sample_dataset.json")


def _load_born(path) -> Dataset:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return Dataset.from_json(json.load(fh))


def test_born_reduced_export_premise():
    """Premise of issue #38, locked against future edits of the fixture: the
    reduced delivery shape (car parked and asleep) carries no named SoC field
    at all; the state of charge only arrives as battery_level_HV."""
    ds = _load_born(BORN_REDUCED_SAMPLE)
    assert ds.by_field("battery_state_report.soc") is None
    assert ds.by_field("state_of_charge") is None
    assert ds.value_of("battery_level_HV.value") == 67.0
    assert ds.value_of("battery_level_HV.state") == "VALID"


def test_born_reduced_maps_soc_from_battery_level_hv(connector):
    """End-to-end on the real Born export contributed in issue #38:
    battery_level_HV.value reaches drive.level, which in turn unblocks the
    attributes the core derives from it (range_estimated_full, consumption)."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _load_born(BORN_REDUCED_SAMPLE))  # pylint: disable=protected-access
    # The fetch loop flushes notifications after mapping; the core's derived
    # attributes are computed by on_transaction_end observers.
    connector.car_connectivity.transaction_end()

    v = garage.get_vehicle(VIN)
    assert isinstance(v, VWEudaElectricVehicle)
    drive = v.get_electric_drive()
    assert drive.level.value == 67.0
    assert drive.range.value == 325
    assert v.drives.total_range.value == 325
    # Derived by the core once level exists: 325 km at 67 % -> ~485 km full,
    # and 77.25 kWh usable over that projected range -> ~15.9 kWh/100km.
    assert drive.range_estimated_full.value == pytest.approx(485.07, abs=0.01)
    assert drive.battery.available_capacity.value == pytest.approx(77.25)
    assert drive.consumption.value == pytest.approx(15.93, abs=0.01)


def test_born_reduced_maps_energy_content_and_battery_care(connector):
    """Connector attributes for portal data with no core model: current energy
    (deci-kWh like the maximal one; 514.5 / 772.5 = 66.6 % against the reported
    67 % SoC) and the battery care mode."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _load_born(BORN_REDUCED_SAMPLE))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    battery = v.get_electric_drive().battery
    assert battery.energy_content.value == pytest.approx(51.45)
    assert battery.energy_content.unit == Energy.KWH
    assert battery.energy_content.tags == {'connector_custom'}
    assert v.charging.settings.battery_care_mode.value is True
    assert v.charging.settings.battery_care_mode.tags == {'connector_custom'}


def test_connector_attributes_not_created_without_data(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "k1", "dataFieldName": "battery_state_report.soc", "value": "50"},
    ]}))

    v = garage.get_vehicle(VIN)
    assert not hasattr(v.get_electric_drive().battery, 'energy_content')
    assert not hasattr(v.charging.settings, 'battery_care_mode')


@pytest.mark.parametrize("raw, expected", [
    ("BCAM_ACTIVATION_ACTIVATED", True),
    ("BCAM_ACTIVATION_DEACTIVATED", False),
    ("2", False),  # raw protobuf enum index of DEACTIVATED
    ("BCAM_ACTIVATION_INVALID", None),
    ("BCAM_ACTIVATION_SOMETHING_NEW", None),
])
def test_battery_care_mode_values(connector, raw, expected):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "5a0b50dc-7e9d-3507-a1c3-d74a066fbf2c", "dataFieldName": "setting.bcam_activation", "value": raw},
    ]}))

    attr = getattr(garage.get_vehicle(VIN).charging.settings, 'battery_care_mode', None)
    assert (attr.value if attr is not None else None) is expected


def test_born_full_maps_soc_from_named_report(connector):
    """The full delivery shape has both SoC sources agreeing; mapping stays on
    the named report and the rest of the dataset maps as usual."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, _load_born(BORN_FULL_SAMPLE))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert isinstance(v, VWEudaElectricVehicle)
    assert v.get_electric_drive().level.value == 72
    assert v.get_electric_drive().range.value == 394
    assert v.odometer.value == 10256


def test_battery_level_hv_yields_to_named_soc(connector):
    """Where both fields are present the named report wins. They agree on every
    real export seen so far; this locks the priority in case they diverge."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "s1", "dataFieldName": "battery_state_report.soc", "value": "50"},
        {"key": "s2", "dataFieldName": "battery_level_HV.value", "value": "60.0"},
    ]}))

    assert garage.get_vehicle(VIN).get_electric_drive().level.value == 50


def test_battery_level_hv_alone_promotes_electric(connector):
    """battery_level_HV is a traction-battery field, so its presence alone must
    promote the vehicle to electric and fill the drive level."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))

    connector._map_dataset(VIN, Dataset.from_json({"vin": VIN, "Data": [  # pylint: disable=protected-access
        {"key": "s1", "dataFieldName": "battery_level_HV.value", "value": "55.0"},
    ]}))

    v = garage.get_vehicle(VIN)
    assert isinstance(v, VWEudaElectricVehicle)
    assert v.get_electric_drive().level.value == 55.0


def test_battery_level_hv_not_flagged_unmapped(caplog):
    """Once mapped, battery_level_HV must no longer be reported as a new
    unmapped sensor (the reduced Born export is full of fields that still are;
    only this family is asserted here)."""
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(VIN, _load_born(BORN_REDUCED_SAMPLE))  # pylint: disable=protected-access
    assert "battery_level_HV" not in caplog.text


# --- flat format: per-field timestamps (premise lock) ------------------------

FLAT_TS_SAMPLE = os.path.join(os.path.dirname(__file__), "flat_timestamped_sample_dataset.json")


def test_flat_export_premise_per_field_timestamps():
    """Premise lock on a real anonymised flat-format export: every entry carries
    its own timestampUtc and there is no report-level car_captured_time entry,
    the mirror image of the dotted MEB shape (see the Born fixtures). The four
    distinct stamp groups span 13 hours, which is why fields of one dataset must
    not be read as simultaneous (see README, dataset-semantics notes)."""
    with open(FLAT_TS_SAMPLE, "r", encoding="utf-8-sig") as fh:
        payload = json.load(fh)
    entries = payload["Data"]
    assert all(e.get("timestampUtc") for e in entries)
    assert not any(e.get("dataFieldName") == "car_captured_time" for e in entries)
    stamps = {e["timestampUtc"] for e in entries}
    assert len(stamps) == 4

    ds = Dataset.from_json(payload)
    # Nothing is named car_captured_time on this format: captured_at is derived
    # from the newest per-field timestampUtc, so values are stamped with a
    # measurement time instead of the delivery slot time.
    assert ds.captured_at == datetime(2026, 7, 31, 10, 40, 28, tzinfo=timezone.utc)


MEB44 = os.path.join(os.path.dirname(__file__), "meb_issue44_sample_dataset.json")


def _meb44_payload() -> dict:
    with open(MEB44, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _with(payload: dict, **overrides) -> dict:
    """Copy of a payload with every entry of the named fields set to the given value."""
    data = [dict(item) for item in payload["Data"]]
    for item in data:
        if item["dataFieldName"] in overrides:
            item["value"] = overrides[item["dataFieldName"]]
    return {**payload, "Data": data}


def test_repeated_capture_time_never_becomes_a_clock_stamp(connector):
    """mikrohard#44: core swaps last_updated for now() when it is handed the same
    measured time twice; the connector must never trigger that, or every later
    real capture (always older than the clock) is refused as 'Value from the past'."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)
    payload = _meb44_payload()
    captured = datetime(2026, 9, 7, 6, 31, 49, tzinfo=timezone.utc)

    ds = Dataset.from_json(payload)
    assert ds.captured_at == captured
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access
    vehicle = garage.get_vehicle(VIN)
    assert vehicle.odometer.value == 53533
    assert vehicle.odometer.last_updated == captured
    assert vehicle.doors.lock_state.last_updated == captured

    # Quiet delivery: same capture time, same values -> no write, no clock stamp.
    connector._map_dataset(VIN, Dataset.from_json(payload))  # pylint: disable=protected-access
    assert vehicle.odometer.last_updated == captured
    assert vehicle.doors.lock_state.last_updated == captured
    assert vehicle.window_heatings.heating_state.last_updated == captured

    # Changed value under the same capture time: taken, and the measurement time
    # stays a measurement time (nudged, not replaced by the clock).
    connector._map_dataset(VIN, Dataset.from_json(_with(payload, **{"mileage.value": "53540"})))  # pylint: disable=protected-access
    assert vehicle.odometer.value == 53540
    assert timedelta(0) < vehicle.odometer.last_updated - captured < timedelta(seconds=1)

    # A genuinely newer capture, delivered later, is accepted: the reporter's
    # 06:31:49Z was refused behind a 06:58:25 clock stamp on 0.3.0.
    newer = _with(payload, **{"mileage.value": "53560", "car_captured_time": "2026-09-07T06:58:49Z"})
    connector._map_dataset(VIN, Dataset.from_json(newer))  # pylint: disable=protected-access
    assert vehicle.odometer.value == 53560
    assert vehicle.odometer.last_updated == datetime(2026, 9, 7, 6, 58, 49, tzinfo=timezone.utc)


def test_nudged_stamp_still_counts_as_the_same_capture(connector):
    """mikrohard#44 follow-up (reporter's log, 2026-09-23 18:03 -> 18:47 -> 19:01):
    values changed under an unchanged capture time are stamped one microsecond
    past it; the next delivery under that same capture time must be compared to
    the capture, not refused as 'Value from the past' behind our own nudge."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)
    payload = _meb44_payload()
    captured = datetime(2026, 9, 7, 6, 31, 49, tzinfo=timezone.utc)
    connector._map_dataset(VIN, Dataset.from_json(payload))  # pylint: disable=protected-access
    vehicle = garage.get_vehicle(VIN)

    # 18:47: changed under the same capture time -> nudged.
    connector._map_dataset(VIN, Dataset.from_json(_with(payload, **{"mileage.value": "53540"})))  # pylint: disable=protected-access
    nudged = vehicle.odometer.last_updated
    assert nudged == captured + timedelta(microseconds=1)

    # 19:01, same values: nothing to write, the stamp stays put.
    connector._map_dataset(VIN, Dataset.from_json(_with(payload, **{"mileage.value": "53540"})))  # pylint: disable=protected-access
    assert vehicle.odometer.value == 53540
    assert vehicle.odometer.last_updated == nudged

    # 19:01, changed again: taken, still a measurement time, not the clock.
    connector._map_dataset(VIN, Dataset.from_json(_with(payload, **{"mileage.value": "53545"})))  # pylint: disable=protected-access
    assert vehicle.odometer.value == 53545
    assert vehicle.odometer.last_updated == nudged + timedelta(microseconds=1)

    # A genuinely older capture is still refused.
    older = _with(payload, **{"mileage.value": "53500", "car_captured_time": "2026-09-07T06:31:48Z"})
    connector._map_dataset(VIN, Dataset.from_json(older))  # pylint: disable=protected-access
    assert vehicle.odometer.value == 53545


COPIES = os.path.join(os.path.dirname(__file__), "meb_charging_report_copies_dataset.json")
SOC_LIVE_KEY = "506cb83e-f99f-3af3-bbeb-0429b69a78d9"
CHARGE_STATE_LIVE_KEY = "a08cca2b-ed42-37bc-b160-d015ce205d3d"


def _copies_payload(*drop_keys: str) -> dict:
    """The #44 reporter's 2026-09-18 ID.4 delivery, taken mid charging session,
    optionally without the entries carrying ``drop_keys``."""
    with open(COPIES, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    return {**payload, "Data": [e for e in payload["Data"] if e["key"] not in drop_keys]}


def test_report_copies_premise():
    """Premise lock: the delivery carries the live readings and the charging-job
    copies side by side, with conflicting values."""
    by_key = {e["key"]: e["value"] for e in _copies_payload()["Data"]}
    assert by_key[SOC_LIVE_KEY] == "76"
    assert by_key["7bddd5e7-43a4-3878-bd63-9502782f77a5"] == "34"  # SoC when charging started
    assert by_key[CHARGE_STATE_LIVE_KEY] == "CHARGE_STATE_NOT_READY_FOR_CHARGING"
    assert by_key["3581f1e0-580b-3f18-aa73-6fbf037b841e"] == "CHARGE_STATE_READY_FOR_CHARGING"


def test_live_report_reading_wins_over_job_copies():
    """#44 follow-up: the smallest-UUID tie-break picked the READY copy of
    current_charge_state over the live NOT_READY reading."""
    ds = Dataset.from_json(_copies_payload())
    assert ds.value_of("battery_state_report.soc") == 76
    assert ds.value_of("charging_state_report.current_charge_state") == "CHARGE_STATE_NOT_READY_FOR_CHARGING"


def test_soc_copy_never_stands_in_for_the_live_soc(connector):
    """A delivery holding only the 'SoC when charging is started' copy must not
    become the vehicle SoC (the reporter's history sat at 34 % for hours): the
    connector falls back to battery_level_HV.value instead."""
    ds = Dataset.from_json(_copies_payload(SOC_LIVE_KEY))
    assert ds.value_of("battery_state_report.soc") is None

    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).get_electric_drive().level.value == 76


def test_job_copy_is_a_fallback_for_same_meaning_fields():
    """Copies that carry the same meaning still stand in when the live reading
    is missing, so no value is lost."""
    ds = Dataset.from_json(_copies_payload(CHARGE_STATE_LIVE_KEY))
    assert ds.value_of("charging_state_report.current_charge_state") == "CHARGE_STATE_READY_FOR_CHARGING"


def test_merge_keeps_live_reading_over_a_later_job_copy():
    """Bootstrap merge: a later dataset carrying only a job copy does not
    replace the live reading from an earlier one."""
    live = Dataset.from_json(_copies_payload())
    copy_only = Dataset.from_json(_copies_payload(CHARGE_STATE_LIVE_KEY))
    merged = Dataset.merge([live, copy_only])
    assert merged.value_of("charging_state_report.current_charge_state") == "CHARGE_STATE_NOT_READY_FOR_CHARGING"


def test_remaining_climate_time_is_not_a_countdown(connector):
    """#44 follow-up: the dotted remaining_climate_time is the AC duration once
    started, not a countdown; mapped as capture time + 1800 s it moved the
    climatisation end date forward on every delivery, AC running or not."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, Dataset.from_json(_copies_payload()))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).climatization.estimated_date_reached.value is None


def test_remaining_climatisation_time_still_maps(connector):
    """The flat format's remaining_climatisation_time is a real countdown in
    minutes and keeps feeding the climatisation end date."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    captured = datetime(2026, 9, 23, 14, 51, 7, tzinfo=timezone.utc)
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "remaining_climatisation_time", "value": "10",
         "timestampUtc": "2026-09-23T14:51:07Z"},
    ]})
    connector._map_dataset(VIN, ds)  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).climatization.estimated_date_reached.value == captured + timedelta(minutes=10)


def test_measured_falls_back_to_created_on_never_none(connector):
    """A dataset with no capture time at all must be stamped with the delivery's
    createdOn, not left to core, which would store the wall clock and then refuse
    every later real capture."""
    garage = connector.car_connectivity.garage
    vehicle = VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)
    created = datetime(2026, 9, 7, 10, 30, 0, tzinfo=timezone.utc)
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "k1", "dataFieldName": "mileage.value", "value": "100"},
    ]})
    assert ds.captured_at is None
    connector._map_dataset(VIN, ds, created)  # pylint: disable=protected-access
    vehicle = garage.get_vehicle(VIN)
    assert vehicle.odometer.last_updated == created


LEON_EHYBRID_SAMPLE = os.path.join(os.path.dirname(__file__), "leon_ehybrid_charging_sample_dataset.json")


def _flat_ev_dataset(*fields) -> Dataset:
    data = [{"key": "k0", "dataFieldName": "state_of_charge", "value": "50"}]
    data += [{"key": f"k{i}", "dataFieldName": name, "value": value}
             for i, (name, value) in enumerate(fields, start=1)]
    return Dataset.from_json({"vin": VIN, "Data": data})


@pytest.mark.parametrize("label, expected", [
    ("chargingHvBattery", Charging.ChargingState.CHARGING),
    ("charging", Charging.ChargingState.CHARGING),
    ("conservationCharging", Charging.ChargingState.CONSERVATION),
    ("completed", Charging.ChargingState.OFF),
    ("off", Charging.ChargingState.OFF),
    ("error", Charging.ChargingState.ERROR),
    ("unsupported", Charging.ChargingState.UNSUPPORTED),
    ("invalid", Charging.ChargingState.UNKNOWN),
    ("discharging", Charging.ChargingState.DISCHARGING),
    ("somethingNew", Charging.ChargingState.UNKNOWN),
])
def test_flat_charging_state_labels(connector, label, expected):
    """Issue #56: camelCase flat labels went through the enum constructor after
    lower-casing and all fell back to UNKNOWN. Dictionary labels plus the observed
    chargingHvBattery now map; other enum values and unknown labels behave as before."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(("charging_state", label)))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).charging.state.value == expected


@pytest.mark.parametrize("plug1, plug2, connection, lock", [
    # Leon e-Hybrid while charging: plug 2 does not exist on the car.
    (("connected", "locked"), ("disconnected", "invalid"),
     ChargingConnector.ChargingConnectorConnectionState.CONNECTED, ChargingConnector.ChargingConnectorLockState.LOCKED),
    # The connected plug wins, whichever it is, and so does its lock.
    (("disconnected", "unlocked"), ("connected", "locked"),
     ChargingConnector.ChargingConnectorConnectionState.CONNECTED, ChargingConnector.ChargingConnectorLockState.LOCKED),
    (("disconnected", "unlocked"), ("disconnected", "invalid"),
     ChargingConnector.ChargingConnectorConnectionState.DISCONNECTED, ChargingConnector.ChargingConnectorLockState.UNLOCKED),
    # invalid / unavailable carry no value.
    (("invalid", "unavailable"), ("invalid", "invalid"), None, None),
])
def test_flat_per_plug_fields(connector, plug1, plug2, connection, lock):
    """Issue #56: charging_plug1_* / charging_plug2_* feed the connector state
    when plug_state is absent; either plug being connected counts."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(  # pylint: disable=protected-access
        ("charging_plug1_connectionstate", plug1[0]), ("charging_plug1_lock_state", plug1[1]),
        ("charging_plug2_connectionstate", plug2[0]), ("charging_plug2_lock_state", plug2[1])))
    charging_connector = garage.get_vehicle(VIN).charging.connector
    assert charging_connector.connection_state.value == connection
    assert charging_connector.lock_state.value == lock


def test_plug_state_takes_precedence_over_per_plug_fields(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(  # pylint: disable=protected-access
        ("plug_state", "disconnected"), ("charging_plug1_connectionstate", "connected")))
    assert garage.get_vehicle(VIN).charging.connector.connection_state.value \
        == ChargingConnector.ChargingConnectorConnectionState.DISCONNECTED


def test_leon_ehybrid_charging_export(connector):
    """End-to-end on the SEAT Leon e-Hybrid export from issue #56, taken during
    an AC charge. Keys were dropped by the reporter; the fixture carries the
    dictionary keys where known and an 'unresolved-' placeholder otherwise."""
    from carconnectivity.vehicle import HybridVehicle
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    with open(LEON_EHYBRID_SAMPLE, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    payload["vin"] = VIN
    connector._map_dataset(VIN, Dataset.from_json(payload))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert isinstance(v, HybridVehicle)
    assert v.charging.state.value == Charging.ChargingState.CHARGING
    assert v.charging.connector.connection_state.value == ChargingConnector.ChargingConnectorConnectionState.CONNECTED
    assert v.charging.connector.lock_state.value == ChargingConnector.ChargingConnectorLockState.LOCKED
    # Unchanged by the fix, already correct in the report.
    assert v.charging.type.value == Charging.ChargingType.INVALID
    assert v.charging.power.value == 1.7
    assert v.charging.rate.value == 9.0
    assert v.charging.estimated_date_reached.value == datetime(2026, 10, 14, 5, 30, 15, tzinfo=timezone.utc)


def test_leon_ehybrid_plug_fields_not_flagged_unmapped(caplog):
    with open(LEON_EHYBRID_SAMPLE, "r", encoding="utf-8") as fh:
        ds = Dataset.from_json(json.load(fh))
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(VIN, ds)  # pylint: disable=protected-access
    assert "charging_plug1_connectionstate" not in caplog.text
    assert "charging_plug1_lock_state" not in caplog.text
    assert "field=climatisation_state " not in caplog.text
    assert "field=boardnetBatteryVoltageIndication " not in caplog.text


# --- climatisation state and 12 V battery voltage (issue #59) ----------------

def test_leon_ehybrid_climatisation_state_and_12v_voltage(connector):
    """The Leon e-Hybrid export carries climatisation_state "off" and the 12 V
    boardnet voltage (13.65 V, in volts as the dictionary says)."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    with open(LEON_EHYBRID_SAMPLE, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    payload["vin"] = VIN
    connector._map_dataset(VIN, Dataset.from_json(payload))  # pylint: disable=protected-access

    v = garage.get_vehicle(VIN)
    assert v.climatization.state.value == Climatization.ClimatizationState.OFF
    assert v.battery_12v_voltage.value == 13.65
    assert v.battery_12v_voltage.unit is None
    assert v.battery_12v_voltage.tags == {'connector_custom'}


@pytest.mark.parametrize("raw, expected", [
    ("off", Climatization.ClimatizationState.OFF),
    ("heating", Climatization.ClimatizationState.HEATING),
    ("heatingAuxiliary", Climatization.ClimatizationState.HEATING),
    ("cooling", Climatization.ClimatizationState.COOLING),
    ("ventilation", Climatization.ClimatizationState.VENTILATION),
    ("invalid", Climatization.ClimatizationState.INVALID),
    ("somethingNew", Climatization.ClimatizationState.UNKNOWN),
    # MEB enum labels (Cupra Raval, issue #70).
    ("CLIMATISATION_STATE_OFF", Climatization.ClimatizationState.OFF),
    ("CLIMATISATION_STATE_HEATING", Climatization.ClimatizationState.HEATING),
    ("CLIMATISATION_STATE_HEATING_AUXILIARY", Climatization.ClimatizationState.HEATING),
    ("CLIMATISATION_STATE_SOMETHING_NEW", Climatization.ClimatizationState.UNKNOWN),
])
def test_flat_climatisation_state_values(connector, raw, expected):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(("climatisation_state", raw)))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).climatization.state.value == expected


@pytest.mark.parametrize("raw", ["0", "-1", "abc"])
def test_12v_voltage_ignores_missing_or_bogus_values(connector, raw):
    """No attribute is created for a vehicle that never reports a usable
    12 V voltage."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(("boardnetBatteryVoltageIndication", raw)))  # pylint: disable=protected-access
    assert not hasattr(garage.get_vehicle(VIN), 'battery_12v_voltage')


def test_12v_voltage_absent_creates_no_attribute(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset())  # pylint: disable=protected-access
    assert not hasattr(garage.get_vehicle(VIN), 'battery_12v_voltage')


# --- Cupra Raval (issue #70) --------------------------------------------------

RAVAL_SAMPLE = os.path.join(os.path.dirname(__file__), "raval_sample_dataset.json")


def _load_raval() -> Dataset:
    with open(RAVAL_SAMPLE, "r", encoding="utf-8") as fh:
        return Dataset.from_json(json.load(fh))


def test_raval_export_premise():
    """Premise of issue #70, locked against future edits of the fixture: the
    bare range is the km twin of the named primary range in miles, and both
    unit fields say MILES."""
    ds = _load_raval()
    assert ds.value_by_key(KEY_PRIMARY_RANGE) == 357
    assert ds.value_by_key(KEY_PRIMARY_RANGE_UNIT) == "MILES"
    assert ds.value_of("estimatedcruisingrangeprimary.value") == 222
    assert ds.value_of("estimatedcruisingrangeprimary.unit") == "MILES"
    assert 357 / 1.609344 == pytest.approx(222, abs=0.5)


def test_raval_maps_end_to_end(connector):
    """End-to-end on the redacted UK Cupra Raval export from issue #70."""
    garage = connector.car_connectivity.garage
    vin = _load_raval().vin
    garage.add_vehicle(vin, VWEudaVehicle(vin=vin, garage=garage, managing_connector=connector))

    connector._map_dataset(vin, _load_raval())  # pylint: disable=protected-access

    v = garage.get_vehicle(vin)
    assert isinstance(v, VWEudaElectricVehicle)
    assert v.odometer.value == 72
    assert v.odometer.unit == Length.MI
    drive = v.get_electric_drive()
    assert drive.level.value == 89
    # Range: the named miles value, not the km bare value relabelled as miles.
    assert drive.range.value == 222
    assert drive.range.unit == Length.MI
    assert v.drives.total_range.value == 222
    assert v.drives.total_range.unit == Length.MI
    # The bare min/max leaves win over the hvbatterytemperature.* copies.
    assert drive.battery.temperature_min.value == 13.0
    assert drive.battery.temperature_max.value == 13.0
    # outdoor_temperature is already in degC.
    assert v.outside_temperature.value == 12.0
    assert v.climatization.state.value == Climatization.ClimatizationState.OFF
    assert v.charging.state.value == Charging.ChargingState.OFF
    assert v.charging.settings.target_level.value == 100
    assert v.doors.lock_state.value == Doors.LockState.LOCKED
    # Climatisation settings, cabin temperature and battery-care limit.
    assert v.climatization.settings.climatization_at_unlock.value is True
    assert v.climatization.settings.climatization_without_external_power.value is True
    assert v.inside_temperature.value == 16.0
    assert v.inside_temperature.tags == {'connector_custom'}
    assert v.charging.settings.battery_care_target_level.value == 80
    # Target temperature: raw bus value 0..255 -> 10.0 + raw * 0.1 degC, so 110
    # is 21.0 degC.
    assert v.climatization.settings.target_temperature.value == 21.0
    assert v.climatization.settings.target_temperature.unit == Temperature.C
    # The four zone flags are connector attributes; any enabled zone drives the
    # core seat_heating flag (front left/right are enabled here, rear are not).
    assert v.climatization.settings.front_zone_left_enabled.value is True
    assert v.climatization.settings.front_zone_right_enabled.value is True
    assert v.climatization.settings.rear_zone_left_enabled.value is False
    assert v.climatization.settings.rear_zone_right_enabled.value is False
    assert v.climatization.settings.seat_heating.value is True
    assert v.climatization.settings.mirror_heating_enabled.value is True


def test_hv_battery_temperatures_fallback(connector):
    """hvbatterytemperature.* back the battery temperatures when the bare
    min/max leaves are absent."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(  # pylint: disable=protected-access
        ("hvbatterytemperature.min_temperature", "13.0"),
        ("hvbatterytemperature.max_temperature", "14.0")))
    battery = garage.get_vehicle(VIN).get_electric_drive().battery
    assert battery.temperature_min.value == 13.0
    assert battery.temperature_max.value == 14.0


@pytest.mark.parametrize("field", ["outdoor_temperature", "outdoor_temperature.outdoor_temperature"])
def test_outdoor_temperature_in_celsius(connector, field):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset((field, "26.5")))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).outside_temperature.value == 26.5


def test_outside_temperature_decikelvin_wins_over_outdoor(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(  # pylint: disable=protected-access
        ("outside_temperature", "2956"), ("outdoor_temperature", "99.0")))
    assert garage.get_vehicle(VIN).outside_temperature.value == pytest.approx(22.5)


def test_flat_climatisation_at_unlock(connector):
    """SEAT Leon: the flat setting_climatisation_at_unlock backs the same setting."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(("setting_climatisation_at_unlock", "false")))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).climatization.settings.climatization_at_unlock.value is False


@pytest.mark.parametrize("state, expected", [
    (None, 21.5),
    ("MEASUREMENT_STATE_VALID", 21.5),
    ("MEASUREMENT_STATE_INVALID", None),
])
def test_inside_temperature_respects_measurement_state(connector, state, expected):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    fields = [("in_cabin_temperature.temperature", "21.5")]
    if state is not None:
        fields.append(("in_cabin_temperature.measurement_state", state))
    connector._map_dataset(VIN, _flat_ev_dataset(*fields))  # pylint: disable=protected-access
    attr = getattr(garage.get_vehicle(VIN), 'inside_temperature', None)
    assert (attr.value if attr is not None else None) == expected


@pytest.mark.parametrize("raw, expected", [("80", 80), ("0", None), ("150", None)])
def test_battery_care_target_level(connector, raw, expected):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaElectricVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _flat_ev_dataset(("battery_care_mode.charge_bcam_threshold", raw)))  # pylint: disable=protected-access
    attr = getattr(garage.get_vehicle(VIN).charging.settings, 'battery_care_target_level', None)
    assert (attr.value if attr is not None else None) == expected


def _lock_dataset(lock_state, lock_ts, doors, door_ts):
    """Flat lock_state plus the four side-door lock codes (2 locked, 3 unlocked)."""
    data = [{"key": "lk", "dataFieldName": "lock_state", "value": lock_state, "timestampUtc": lock_ts}]
    for i, (door_id, code) in enumerate(zip(('front_left', 'front_right', 'rear_left', 'rear_right'), doors)):
        entry = {"key": f"d{i}", "dataFieldName": _DOOR_LOCK_FIELDS[door_id], "value": code}
        if door_ts is not None:
            entry["timestampUtc"] = door_ts
        data.append(entry)
    return Dataset.from_json({"vin": VIN, "Data": data})


_DOOR_LOCK_FIELDS = {
    'front_left': 'locked_state_front_left_door',
    'front_right': 'locked_state_front_right_door',
    'rear_left': 'locked_state__rear_left_door',
    'rear_right': 'locked_state_rear_right_door',
}


@pytest.mark.parametrize("lock_state, lock_ts, doors, door_ts, expected", [
    # SEAT Leon, 2026-11-30: lock_state unlocked at 17:39, every door locked at 17:42.
    ("unlocked", "2026-11-30T17:39:27.000Z", ("2", "2", "2", "2"), "2026-11-30T17:42:44.000Z",
     Doors.LockState.LOCKED),
    # One fresher unlocked door is enough to read unlocked.
    ("locked", "2026-11-30T17:39:27.000Z", ("2", "3", "2", "2"), "2026-11-30T17:42:44.000Z",
     Doors.LockState.UNLOCKED),
    # Older door readings never override lock_state.
    ("unlocked", "2026-11-30T17:42:44.000Z", ("2", "2", "2", "2"), "2026-11-30T17:39:27.000Z",
     Doors.LockState.UNLOCKED),
    # Same timestamp: lock_state keeps the say.
    ("unlocked", "2026-11-30T17:42:44.000Z", ("2", "2", "2", "2"), "2026-11-30T17:42:44.000Z",
     Doors.LockState.UNLOCKED),
    # Doors without a timestamp cannot be compared: lock_state wins.
    ("unlocked", "2026-11-30T17:39:27.000Z", ("2", "2", "2", "2"), None,
     Doors.LockState.UNLOCKED),
    # Invalid door codes (1) carry nothing.
    ("unlocked", "2026-11-30T17:39:27.000Z", ("1", "1", "1", "1"), "2026-11-30T17:42:44.000Z",
     Doors.LockState.UNLOCKED),
])
def test_overall_lock_follows_fresher_doors(connector, lock_state, lock_ts, doors, door_ts, expected):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector._map_dataset(VIN, _lock_dataset(lock_state, lock_ts, doors, door_ts))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).doors.lock_state.value == expected


# --- default vehicle name (issue #70) ----------------------------------------

class _ListingClient:
    """Portal stub for fetch_all: only the vehicle listing matters."""

    def __init__(self, vehicles):
        self.vehicles = vehicles

    def list_vehicles(self):
        return self.vehicles


def _fetch(connector, vehicles, monkeypatch):
    connector.client = _ListingClient(vehicles)
    monkeypatch.setattr(connector, "update_vehicles", lambda: None)
    connector.fetch_all()


def _cupra_connector():
    cc = CarConnectivity(config={"carConnectivity": {"connectors": []}})
    return Connector(connector_id="test", car_connectivity=cc,
                     config={"username": "user@example.com", "password": "secret", "brand": "CUPRA"})


def test_vehicle_without_nickname_gets_brand_and_vin_end(monkeypatch):
    """Without a portal nickname the MQTT Home Assistant plugin sent no device
    name and Home Assistant called the car "Mosquitto broker" (issue #70)."""
    connector = _cupra_connector()
    _fetch(connector, [{"vin": "VSSZZZK1ZTP012345"}], monkeypatch)
    vehicle = connector.car_connectivity.garage.get_vehicle("VSSZZZK1ZTP012345")
    assert vehicle.manufacturer.value == "Cupra"
    assert vehicle.name.value == "Cupra 012345"


def test_portal_nickname_wins_over_default_name(monkeypatch):
    connector = _cupra_connector()
    vin = "VSSZZZK1ZTP012345"
    _fetch(connector, [{"vin": vin}], monkeypatch)
    _fetch(connector, [{"vin": vin, "nickname": "Raval"}], monkeypatch)
    vehicle = connector.car_connectivity.garage.get_vehicle(vin)
    assert vehicle.name.value == "Raval"
    # A later listing without the nickname keeps it rather than reverting.
    _fetch(connector, [{"vin": vin}], monkeypatch)
    assert vehicle.name.value == "Raval"


# --- per-vehicle update errors (issue #72) -------------------------------------

VIN_B = "WVWZZZE1ZLP010258"


def _two_vehicles(connector):
    garage = connector.car_connectivity.garage
    for vin in (VIN, VIN_B):
        garage.add_vehicle(vin, VWEudaVehicle(vin=vin, garage=garage, managing_connector=connector))
    return garage


def _update_outcomes(connector, outcomes):
    """Stub _update_vehicle: each VIN returns a createdOn or raises its error.
    Returns the list of VINs the connector tried, in order."""
    calls = []

    def _update(vin):
        calls.append(vin)
        outcome = outcomes[vin]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    connector._update_vehicle = _update  # pylint: disable=protected-access
    return calls


def test_one_vehicle_failure_does_not_starve_the_others(connector, caplog):
    """Issue #72: an error on the first VIN aborted the whole cycle, so the
    second one never updated and the loop fell back to 1-minute polling."""
    _two_vehicles(connector)
    created = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
    _update_outcomes(connector, {VIN: ApiError("GET .../list -> HTTP 500", status_code=500), VIN_B: created})

    with caplog.at_level(logging.WARNING, logger="carconnectivity.connectors.vw_eu_data_act"):
        connector.update_vehicles()

    # Scheduled from the vehicle that updated (~15 min after its dataset), not 1 min.
    assert connector.interval.value > timedelta(minutes=10)
    assert f"Update of vehicle {VIN} failed" in caplog.text
    assert connector._vehicle_crashed is False  # pylint: disable=protected-access


def test_every_vehicle_failing_still_raises(connector):
    """With nothing updated, the error reaches the background loop as before
    (1-minute retry and error state)."""
    _two_vehicles(connector)
    _update_outcomes(connector, {VIN: ApiError("first", status_code=500),
                                 VIN_B: RetrievalError("second")})
    with pytest.raises(ApiError, match="first"):
        connector.update_vehicles()


@pytest.mark.parametrize("error", [
    AuthError("Login failed"),
    TooManyRequestsError("HTTP 429", retry_after=None),
    PortalMovedError("https://eu-data-act.example.vwgroup-datahub.com"),
])
def test_account_wide_errors_still_propagate(connector, error):
    """Login, rate limit and portal move are not per-vehicle: their back-offs
    must apply even when another vehicle would have updated."""
    _two_vehicles(connector)
    _update_outcomes(connector, {VIN: error, VIN_B: datetime.now(tz=timezone.utc)})
    with pytest.raises(type(error)):
        connector.update_vehicles()


def test_unexpected_error_on_one_vehicle_keeps_connector_unhealthy(connector, caplog):
    """A crash on one car (e.g. a mapping bug on a new data shape) no longer
    blocks the others, but is logged with its traceback and keeps the connector
    unhealthy until that car updates again."""
    _two_vehicles(connector)
    created = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
    calls = _update_outcomes(connector, {VIN: TypeError("unexpected shape"), VIN_B: created})
    waits = []

    class _OneRound:
        def clear(self):
            pass

        def is_set(self):
            return getattr(self, "done", False)

        def wait(self, seconds):
            waits.append(seconds)
            self.done = True

    connector.fetch_all = connector.update_vehicles
    connector._stop_event = _OneRound()  # pylint: disable=protected-access
    with caplog.at_level(logging.CRITICAL, logger="carconnectivity.connectors.vw_eu_data_act"):
        connector._background_loop()  # pylint: disable=protected-access

    # The second car was still updated, and the cycle kept the normal cadence.
    assert calls == [VIN, VIN_B]
    assert waits[-1] > 600
    assert f"Unexpected error while updating vehicle {VIN}" in caplog.text
    assert "TypeError: unexpected shape" in caplog.text
    assert connector.healthy.value is False

    # Once every vehicle updates again, the connector is healthy again.
    _update_outcomes(connector, {VIN: created, VIN_B: created})
    connector._stop_event = _OneRound()  # pylint: disable=protected-access
    connector._background_loop()  # pylint: disable=protected-access
    assert connector.healthy.value is True


class _ListingErrorClient:
    """Listing answers the given HTTP status until ``ok`` is set."""

    def __init__(self, status):
        self.status = status
        self.ok = False

    def get_metadata(self, vin):
        return {"Identifier": "ident"}

    def list_datasets(self, vin, identifier):
        if not self.ok:
            raise ApiError(f"GET .../list -> HTTP {self.status}", status_code=self.status)
        return [{"name": f"20260530104136_{vin}.zip", "createdOn": "2026-05-30T10:41:36Z"}]

    def download_dataset(self, vin, identifier, name):
        return json.load(open(SAMPLE, "r", encoding="utf-8"))


def test_listing_404_before_first_dataset_is_no_data_yet(connector, caplog):
    """A new data request answers 404 on its listing until the first zip
    exists (issue #72): no error and no 1-minute polling, just the
    configured interval."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector.client = _ListingErrorClient(404)

    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        connector.update_vehicles()

    assert f"No dataset yet for vehicle {VIN}" in caplog.text
    assert connector.interval.value == timedelta(seconds=900)


def test_listing_404_after_datasets_were_listed_is_an_error(connector):
    """Once a listing returned datasets, a 404 may mean a deleted request or a
    changed API: it stays an error."""
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    client = _ListingErrorClient(404)
    client.ok = True
    connector.client = client
    connector.update_vehicles()
    assert garage.get_vehicle(VIN).odometer.value == 116803

    client.ok = False
    with pytest.raises(ApiError, match="HTTP 404"):
        connector.update_vehicles()


def test_listing_other_errors_before_first_dataset_stay_errors(connector):
    garage = connector.car_connectivity.garage
    garage.add_vehicle(VIN, VWEudaVehicle(vin=VIN, garage=garage, managing_connector=connector))
    connector.client = _ListingErrorClient(500)
    with pytest.raises(ApiError, match="HTTP 500"):
        connector.update_vehicles()


# --- EU Data Act 2.0.0 single-user fields (unmapped-sensor log, 2026-12-21) ----

def _v2_dataset(*fields) -> Dataset:
    """Electric vehicle dataset carrying the EU Data Act 2.0.0 fields under test."""
    data = [{"key": "v2-base", "dataFieldName": "battery_state_report.soc", "value": "50"}]
    data += [{"key": f"v2-{i}", "dataFieldName": name, "value": value}
             for i, (name, value) in enumerate(fields, start=1)]
    return Dataset.from_json({"vin": VIN, "Data": data})


def _v2_vehicle(connector, cls=VWEudaElectricVehicle):
    garage = connector.car_connectivity.garage
    if garage.get_vehicle(VIN) is not None:
        garage.remove_vehicle(VIN)
    vehicle = cls(vin=VIN, garage=garage, managing_connector=connector)
    garage.add_vehicle(VIN, vehicle)
    return garage, vehicle


def test_location_maps_to_position(connector):
    """The structured location block maps to vehicle.position: lat/lon are
    integer microdegrees, altitude is centimetres, heading is 0.1 deg steps."""
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("location_valid", "true"),
        ("location.latitude.value", "49453367"), ("location.latitude.state", "VALID"),
        ("location.longitude.value", "8475959"), ("location.longitude.state", "VALID"),
        ("location.altitude.value", "14745"), ("location.altitude.state", "VALID"),
        ("location.heading.value", "2452"), ("location.heading.state", "VALID"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.position.latitude.value == pytest.approx(49.453367)
    assert v.position.longitude.value == pytest.approx(8.475959)
    assert v.position.latitude.unit == LatitudeLongitude.DEGREE
    assert v.position.longitude.unit == LatitudeLongitude.DEGREE
    assert v.position.altitude.value == pytest.approx(147.45)
    assert v.position.altitude.unit == Length.M
    assert v.position.heading.value == pytest.approx(245.2)
    assert v.position.heading.unit == Heading.DEGREE


@pytest.mark.parametrize("overrides", [
    {"location_valid": "false"},
    {"location.latitude.state": "INVALID"},
    {"location.longitude.state": "INVALID"},
    {"location.latitude.state": "UNSUPPORTED"},
])
def test_location_invalid_flag_or_state_vetoes_position(connector, overrides):
    garage, _ = _v2_vehicle(connector)
    fields = {
        "location_valid": "true",
        "location.latitude.value": "49453367", "location.latitude.state": "VALID",
        "location.longitude.value": "8475959", "location.longitude.state": "VALID",
    }
    fields.update(overrides)
    connector._map_dataset(VIN, _v2_dataset(*fields.items()))  # pylint: disable=protected-access
    v = garage.get_vehicle(VIN)
    assert v.position.latitude.value is None
    assert v.position.longitude.value is None


def test_location_altitude_and_heading_respect_states(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("location_valid", "false"),
        ("location.altitude.value", "14745"), ("location.altitude.state", "VALID"),
        ("location.heading.value", "2452"), ("location.heading.state", "VALID"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.position.altitude.value is None
    assert v.position.heading.value is None

    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("location_valid", "true"),
        ("location.latitude.value", "49453367"), ("location.longitude.value", "8475959"),
        ("location.altitude.state", "ERROR"),
        ("location.heading.value", "2452"), ("location.heading.state", "VALID"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.position.altitude.value is None
    assert v.position.heading.value == pytest.approx(245.2)


def test_coordinates_are_microdegrees_with_a_fixed_scale():
    assert _coordinates(49453367, 8475959) == (pytest.approx(49.453367), pytest.approx(8.475959))
    assert _coordinates(0, 0) == (None, None)
    assert _coordinates(91 * 1_000_000, 8 * 1_000_000) == (None, None)
    assert _coordinates("x", 8) == (None, None)
    # No guessing from the value: plain degrees are read as microdegrees too.
    assert _coordinates(49, 8) == (pytest.approx(0.000049), pytest.approx(0.000008))


def test_position_sources_use_one_fixed_scale_per_field():
    """A value never picks its own unit: a car 5 m above sea level is not read
    as 500 m, and a heading close to north is not read 10 times too large."""
    structured, flat = POSITION_SOURCES
    assert (structured.altitude_scale, structured.heading_scale) == (0.01, 0.1)
    assert (flat.altitude_scale, flat.heading_scale) == (1.0, 1.0)

    def position(*fields):
        return _read_position(_v2_dataset(*fields))

    low = position(("location_valid", "true"),
                   ("location.latitude.value", "52370216"), ("location.longitude.value", "4895168"),
                   ("location.altitude.value", "500"), ("location.heading.value", "35"))
    assert low.altitude == pytest.approx(5.0)
    assert low.heading == pytest.approx(3.5)
    parked = position(("latitude", "45910576"), ("longitude", "4905809"),
                      ("altitude", "1200"), ("direction", "3"))
    assert parked.altitude == pytest.approx(1200.0)
    assert parked.heading == pytest.approx(3.0)


def test_cso_outdoor_temperature_kelvin(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("cso_v1_drivingenvironment_outdoorTemperature_subscribe", "281.1499938964844"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.outside_temperature.value == pytest.approx(8.0)
    assert v.outside_temperature.unit == Temperature.C


def test_cso_outdoor_temperature_is_a_fallback(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("outside_temperature", "2956"),
        ("cso_v1_drivingenvironment_outdoorTemperature_subscribe", "281.15"),
    ))
    assert garage.get_vehicle(VIN).outside_temperature.value == pytest.approx(22.5)


def test_cso_total_mileage_maps_as_odometer_fallback(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("cso_v1_vehicle_tripstatistics_total_mileage_subscribe", "18137"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.odometer.value == 18137
    assert v.odometer.unit == Length.KM

    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("mileage.value", "12345"),
        ("cso_v1_vehicle_tripstatistics_total_mileage_subscribe", "18137"),
    ))
    assert garage.get_vehicle(VIN).odometer.value == 12345


@pytest.mark.parametrize("raw, expected", [
    ("100", 20.0),
    ("110", 21.0),  # Cupra Raval sample
    ("0", 10.0),
    ("255", 35.5),
    ("256", None),
    ("-1", None),
])
def test_target_temperature_bus_encoding(connector, raw, expected):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("climatisation_settings.target_temperature", raw),
    ))
    attr = garage.get_vehicle(VIN).climatization.settings.target_temperature
    if expected is None:
        assert attr.value is None
    else:
        assert attr.value == pytest.approx(expected)
        assert attr.unit == Temperature.C


def test_climate_zones_drive_seat_heating_and_mirror_heating(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("climatisation_settings.climatisation_element_settings.zone_front_left_enabled", "false"),
        ("climatisation_settings.climatisation_element_settings.zone_front_right_enabled", "false"),
        ("climatisation_settings.climatisation_element_settings.zone_rear_left_enabled", "false"),
        ("climatisation_settings.climatisation_element_settings.zone_rear_right_enabled", "false"),
        ("climatisation_settings.climatisation_element_settings.is_mirror_heating_enabled", "true"),
    ))
    settings = garage.get_vehicle(VIN).climatization.settings
    assert settings.front_zone_left_enabled.value is False
    assert settings.rear_zone_right_enabled.value is False
    assert settings.front_zone_left_enabled.tags == {'connector_custom'}
    assert settings.seat_heating.value is False
    assert settings.mirror_heating_enabled.value is True
    assert settings.mirror_heating_enabled.tags == {'connector_custom'}

    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("climatisation_settings.climatisation_element_settings.zone_rear_left_enabled", "true"),
    ))
    assert garage.get_vehicle(VIN).climatization.settings.seat_heating.value is True


def test_capture_time_uses_profile_state_report_and_iso_utc_timestamp():
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "a", "dataFieldName": "profile_state_report.car_captured_time", "value": "2026-12-21T10:18:11.145Z"},
        {"key": "b", "dataFieldName": "car_captured_utc_timestamp", "value": "2026-12-21T10:03:23Z"},
    ]})
    assert ds.captured_at == datetime(2026, 12, 21, 10, 18, 11, 145000, tzinfo=timezone.utc)

    # car_captured_utc_timestamp is only a last resort when no capture time exists.
    ds = Dataset.from_json({"vin": VIN, "Data": [
        {"key": "b", "dataFieldName": "car_captured_utc_timestamp", "value": "2026-12-21T10:03:23Z"},
    ]})
    assert ds.captured_at == datetime(2026, 12, 21, 10, 3, 23, tzinfo=timezone.utc)


@pytest.mark.parametrize("scenario, power, expected", [
    ("CHARGING_SCENARIO_OFF", None, Charging.ChargingState.OFF),
    ("CHARGING_SCENARIO_IMMEDIATELY_CHARGING_ACTIVE", None, Charging.ChargingState.CHARGING),
    ("CHARGING_SCENARIO_IMMEDIATELY_CHARGING_ACTIVE", "0.0", Charging.ChargingState.CHARGING),
    ("CHARGING_SCENARIO_CHARGING_TO_DEPARTURE_TIME_ACTIVE", "0.0", None),
    ("CHARGING_SCENARIO_CHARGING_TO_DEPARTURE_TIME_ACTIVE", "11.0", Charging.ChargingState.CHARGING),
    ("CHARGING_SCENARIO_IMMEDIATELY_OPTIMISED_CHARGING_FINISHED", None, Charging.ChargingState.READY_FOR_CHARGING),
    ("CHARGING_SCENARIO_INVALID", None, Charging.ChargingState.UNKNOWN),
])
def test_charging_scenario_fallback(connector, scenario, power, expected):
    garage, _ = _v2_vehicle(connector)
    fields = [("charging_state_report.charging_scenario", scenario)]
    if power is not None:
        fields.append(("battery_state_report.charge_power", power))
    connector._map_dataset(VIN, _v2_dataset(*fields))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).charging.state.value == expected


def test_charging_scenario_does_not_override_current_charge_state(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("charging_state_report.current_charge_state", "CHARGE_STATE_READY_FOR_CHARGING"),
        ("charging_state_report.charging_scenario", "CHARGING_SCENARIO_IMMEDIATELY_CHARGING_ACTIVE"),
        ("battery_state_report.charge_power", "11.0"),
    ))
    assert garage.get_vehicle(VIN).charging.state.value == Charging.ChargingState.READY_FOR_CHARGING


@pytest.mark.parametrize("raw, expected", [
    ("MAX_CHARGE_CURRENT_AC_MAXIMUM", 16.0),
    ("MAX_CHARGE_CURRENT_MAXIMUM", 16.0),
    ("MAX_CHARGE_CURRENT_AC_REDUCED", 6.0),
    ("MAX_CHARGE_CURRENT_REDUCED", 6.0),
    ("MAX_CHARGE_CURRENT_AC_INVALID", None),
    ("MAX_CHARGE_CURRENT_AC_SOMETHING_NEW", None),
])
def test_max_charge_current_ac_maps_to_amperes(connector, raw, expected):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(("settings.max_charge_current_ac", raw)))  # pylint: disable=protected-access
    attr = garage.get_vehicle(VIN).charging.settings.maximum_current
    assert attr.value == expected
    if expected is not None:
        assert attr.unit == Current.A


def test_max_charge_current_ac_helper():
    assert _max_charge_current_ac("MAX_CHARGE_CURRENT_AC_MAXIMUM") == 16.0
    assert _max_charge_current_ac("MAX_CHARGE_CURRENT_REDUCED") == 6.0
    assert _max_charge_current_ac("MAX_CHARGE_CURRENT_INVALID") is None
    assert _max_charge_current_ac(None) is None


def test_charge_energy_reported_mode_and_timer_info(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("battery_state_report.charge_energy", "31.0"),
        ("charging_state_report.charge_mode", "CHARGE_MODE_IMMEDIATELY_DEFAULT"),
        ("profile_state_report.next_charging_timer_information.estimated_start_time", "2026-12-20T10:13:00Z"),
        ("profile_state_report.next_charging_timer_information.estimated_finish_time", "2026-12-20T14:05:00Z"),
        ("profile_state_report.next_charging_timer_information.target_reachability", "TARGET_REACHABILITY_CALCULATING"),
    ))
    charging = garage.get_vehicle(VIN).charging
    assert charging.charge_energy.value == pytest.approx(31.0)
    assert charging.charge_energy.unit == Energy.KWH
    assert charging.charge_energy.tags == {'connector_custom'}
    assert charging.charge_mode.value == VWEudaReportedChargeMode.IMMEDIATELY_DEFAULT
    assert charging.charge_mode.tags == {'connector_custom'}
    settings = charging.settings
    assert settings.next_charging_timer_start.value == datetime(2026, 12, 20, 10, 13, tzinfo=timezone.utc)
    assert settings.next_charging_timer_finish.value == datetime(2026, 12, 20, 14, 5, tzinfo=timezone.utc)
    assert settings.next_charging_timer_target_reachability.value == VWEudaTargetReachability.CALCULATING
    assert settings.next_charging_timer_start.tags == {'connector_custom'}


def test_reported_mode_target_reachability_and_driving_mode_helpers():
    assert _reported_charge_mode("CHARGE_MODE_EXTENDED_PROFILE") == VWEudaReportedChargeMode.EXTENDED_PROFILE
    assert _reported_charge_mode("CHARGE_MODE_NEW") == VWEudaReportedChargeMode.UNKNOWN
    assert _reported_charge_mode(None) is None
    assert _target_reachability("TARGET_REACHABILITY_NOT_REACHABLE") == VWEudaTargetReachability.NOT_REACHABLE
    assert _target_reachability("TARGET_REACHABILITY_SOMETHING") == VWEudaTargetReachability.UNKNOWN
    assert _driving_mode("DRIVING_MODE_TYPE_EFFICENCY_MODE_1") == VWEudaDrivingMode.EFFICIENCY_MODE_1
    assert _driving_mode("DRIVING_MODE_TYPE_STANDARD_MODE") == VWEudaDrivingMode.STANDARD_MODE
    assert _driving_mode("DRIVING_MODE_TYPE_SOMETHING") == VWEudaDrivingMode.UNKNOWN


def test_driving_fields_map(connector):
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("driving_mode", "DRIVING_MODE_TYPE_EFFICENCY_MODE_1"),
        ("drivers_presence", "true"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.driving_mode.value == VWEudaDrivingMode.EFFICIENCY_MODE_1
    assert v.driving_mode.tags == {'connector_custom'}
    assert v.drivers_presence.value is True
    assert v.drivers_presence.tags == {'connector_custom'}


def test_state_from_update_reason_helper():
    assert _state_from_update_reason("UPDATE_REASON_CLAMP15_ON") == GenericVehicle.State.IGNITION_ON
    assert _state_from_update_reason("UPDATE_REASON_CLAMP15_OFF") == GenericVehicle.State.PARKED
    assert _state_from_update_reason("UPDATE_REASON_CHARGING") is None
    assert _state_from_update_reason("UPDATE_REASON_OTHER") is None
    assert _state_from_update_reason(None) is None


def test_update_reason_drives_vehicle_state(connector):
    """Real ID.3 Pro S sequence: CLAMP15_OFF -> CLAMP15_ON -> CLAMP15_OFF while
    clamp_15.value stays true throughout. update_reason must drive the state."""
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("update_reason", "UPDATE_REASON_CLAMP15_OFF"),
        ("clamp_15.value", "true"), ("clamp_15.state", "VALID"),
        ("car_captured_time", "2026-12-22T18:34:26Z"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.state.value == GenericVehicle.State.PARKED

    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("update_reason", "UPDATE_REASON_CLAMP15_ON"),
        ("clamp_15.value", "true"), ("clamp_15.state", "VALID"),
        ("car_captured_time", "2026-12-22T18:49:25Z"),
    ))
    assert v.state.value == GenericVehicle.State.IGNITION_ON
    assert v.state.last_updated == datetime(2026, 12, 22, 18, 49, 25, tzinfo=timezone.utc)

    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("update_reason", "UPDATE_REASON_CLAMP15_OFF"),
        ("clamp_15.value", "true"), ("clamp_15.state", "VALID"),
        ("car_captured_time", "2026-12-22T19:06:18Z"),
    ))
    assert v.state.value == GenericVehicle.State.PARKED


def test_other_update_reasons_leave_state_unchanged(connector):
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("update_reason", "UPDATE_REASON_CLAMP15_ON"),
    ))
    v = garage.get_vehicle(VIN)
    assert v.state.value == GenericVehicle.State.IGNITION_ON
    for reason in ("UPDATE_REASON_CHARGING", "UPDATE_REASON_CLIMATISATION", "UPDATE_REASON_OTHER"):
        connector._map_dataset(VIN, _v2_dataset(("update_reason", reason)))  # pylint: disable=protected-access
        assert v.state.value == GenericVehicle.State.IGNITION_ON


# update_reason keys from the VW catalog 2.0.0: one generic slot, three copies.
UPDATE_REASON_GENERIC = "25096bfe-96e0-3bcc-8c78-5ed5b72d5399"
UPDATE_REASON_COPY = "0a56b510-44b9-3ee9-9274-7988c60bd87d"


def _update_reason_dataset(**slots) -> Dataset:
    """Dataset carrying update_reason under the given keys (no timestamps, as delivered)."""
    data = [{"key": "v2-base", "dataFieldName": "battery_state_report.soc", "value": "50"}]
    data += [{"key": key, "dataFieldName": "update_reason", "value": value} for key, value in slots.values()]
    return Dataset.from_json({"vin": VIN, "Data": data})


def test_update_reason_reads_the_generic_slot_before_its_copies():
    """Two ID.3 deliveries from 26 Dec 2026 (#80), verbatim update_reason entries.
    The copy's key sorts first, so it used to win the tie-break."""
    payload_a = _update_reason_dataset(copy=(UPDATE_REASON_COPY, "UPDATE_REASON_OTHER"),
                                       generic=(UPDATE_REASON_GENERIC, "UPDATE_REASON_CHARGING"))
    assert payload_a.value_of("update_reason") == "UPDATE_REASON_CHARGING"
    payload_b = _update_reason_dataset(generic=(UPDATE_REASON_GENERIC, "UPDATE_REASON_OTHER"),
                                       copy=(UPDATE_REASON_COPY, "UPDATE_REASON_OTHER"))
    assert payload_b.value_of("update_reason") == "UPDATE_REASON_OTHER"


def test_update_reason_copy_does_not_hide_clamp15_off(connector):
    """A CLAMP15_OFF in the generic slot ends the trip even when a copy says OTHER."""
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _update_reason_dataset(  # pylint: disable=protected-access
        generic=(UPDATE_REASON_GENERIC, "UPDATE_REASON_CLAMP15_ON")))
    v = garage.get_vehicle(VIN)
    assert v.state.value == GenericVehicle.State.IGNITION_ON

    connector._map_dataset(VIN, _update_reason_dataset(  # pylint: disable=protected-access
        copy=(UPDATE_REASON_COPY, "UPDATE_REASON_OTHER"),
        generic=(UPDATE_REASON_GENERIC, "UPDATE_REASON_CLAMP15_OFF")))
    assert v.state.value == GenericVehicle.State.PARKED


def test_update_reason_copy_stands_in_without_the_generic_slot(connector):
    """A copy is still read when the generic slot is missing from a delivery."""
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _update_reason_dataset(  # pylint: disable=protected-access
        copy=(UPDATE_REASON_COPY, "UPDATE_REASON_CLAMP15_OFF")))
    assert garage.get_vehicle(VIN).state.value == GenericVehicle.State.PARKED


def test_clamp_fields_do_not_drive_vehicle_state(connector):
    """clamp_15/clamp_s/actuation stayed true during CLAMP15_OFF periods, so
    they must not set IGNITION_ON when update_reason says otherwise/absent."""
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("clamp_15.value", "true"), ("clamp_15.state", "VALID"),
        ("clamp_s.value", "true"), ("clamp_s.state", "VALID"),
        ("actuation", "CLAMP_15_ON"),
        ("update_reason", "UPDATE_REASON_OTHER"),
    ))
    assert garage.get_vehicle(VIN).state.value is None

    # Without update_reason the movement fallback's first observation only
    # establishes a PARKED baseline; clamp_15=true is ignored.
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("clamp_15.value", "true"), ("clamp_15.state", "VALID"),
        ("mileage.value", "18259"),
    ))
    assert garage.get_vehicle(VIN).state.value == GenericVehicle.State.PARKED


def test_movement_state_fallback_without_update_reason(connector):
    """Without update_reason: odometer/position movement opens a trip state and
    a stationary delivery after it closes it (ID.3 Pro S 18:38/18:53/19:09 shapes)."""
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    stationary_a = _v2_dataset(
        ("mileage.value", "18259"),
        ("location_valid", "true"),
        ("location.latitude.value", "49458459"), ("location.latitude.state", "VALID"),
        ("location.longitude.value", "8503146"), ("location.longitude.state", "VALID"),
    )
    moved_b = _v2_dataset(
        ("mileage.value", "18263"),
        ("location_valid", "true"),
        ("location.latitude.value", "49453373"), ("location.latitude.state", "VALID"),
        ("location.longitude.value", "8475929"), ("location.longitude.state", "VALID"),
    )
    stationary_b = _v2_dataset(
        ("mileage.value", "18263"),
        ("location_valid", "true"),
        ("location.latitude.value", "49453373"), ("location.latitude.state", "VALID"),
        ("location.longitude.value", "8475929"), ("location.longitude.state", "VALID"),
    )
    connector._map_dataset(VIN, stationary_a)  # pylint: disable=protected-access
    v = garage.get_vehicle(VIN)
    assert v.state.value == GenericVehicle.State.PARKED
    connector._map_dataset(VIN, moved_b)  # pylint: disable=protected-access
    assert v.state.value == GenericVehicle.State.IGNITION_ON
    connector._map_dataset(VIN, stationary_b)  # pylint: disable=protected-access
    assert v.state.value == GenericVehicle.State.PARKED


def test_movement_state_fallback_position_only(connector):
    garage, _ = _v2_vehicle(connector, VWEudaVehicle)
    a = _v2_dataset(
        ("location_valid", "true"),
        ("location.latitude.value", "49458459"), ("location.latitude.state", "VALID"),
        ("location.longitude.value", "8503146"), ("location.longitude.state", "VALID"),
    )
    b = _v2_dataset(
        ("location_valid", "true"),
        ("location.latitude.value", "49453373"), ("location.latitude.state", "VALID"),
        ("location.longitude.value", "8475929"), ("location.longitude.state", "VALID"),
    )
    connector._map_dataset(VIN, a)  # pylint: disable=protected-access
    v = garage.get_vehicle(VIN)
    assert v.state.value == GenericVehicle.State.PARKED
    connector._map_dataset(VIN, b)  # pylint: disable=protected-access
    assert v.state.value == GenericVehicle.State.IGNITION_ON


EUDA_V2_LOG_FIELDS = [
    "user_id", "trigger", "transaction_id", "timestamp", "state",
    "slope_consumption_values.descent_slope_consumption.value_type",
    "slope_consumption_values.descent_slope_consumption.physical_value",
    "slope_consumption_values.ascent_slope_consumption.value_type",
    "slope_consumption_values.ascent_slope_consumption.physical_value",
    "setup_real_speed_ratios.speed_ratio_x4_y4.value_type",
    "setup_real_speed_ratios.speed_ratio_x4_y4.physical_value_y",
    "setup_real_speed_ratios.speed_ratio_x4_y4.physical_value_x",
    "setup_real_speed_ratios.speed_ratio_x3_y3.value_type",
    "setup_real_speed_ratios.speed_ratio_x3_y3.physical_value_y",
    "setup_real_speed_ratios.speed_ratio_x3_y3.physical_value_x",
    "setup_real_speed_ratios.speed_ratio_x2_y2.value_type",
    "setup_real_speed_ratios.speed_ratio_x2_y2.physical_value_y",
    "setup_real_speed_ratios.speed_ratio_x2_y2.physical_value_x",
    "setup_real_speed_ratios.speed_ratio_x1_y1.value_type",
    "settings.max_charge_current_ac", "report_type",
    "profile_state_report.next_charging_timer_information.target_reachability",
    "profile_state_report.next_charging_timer_information.estimated_start_time",
    "profile_state_report.next_charging_timer_information.estimated_finish_time",
    "profile_state_report.instrument_cluster_time", "profile_state_report.car_captured_time",
    "phone_number_list_hash", "parking_light_right", "parking_light_left", "open", "message_id",
    "location_valid", "location.longitude.value", "location.longitude.state",
    "location.latitude.value", "location.latitude.state",
    "location.heading.value", "location.heading.state",
    "location.altitude.value", "location.altitude.state",
    "instrument_cluster_time", "error_number", "error_description", "error_code",
    "driving_mode", "drivers_presence",
    "cso_v1_vehicle_tripstatistics_total_mileage_subscribe",
    "cso_v1_drivingenvironment_outdoorTemperature_subscribe",
    "consumption_value_type", "climatisation_settings.target_temperature",
    "climatisation_settings.climatisation_element_settings.zone_rear_right_enabled",
    "climatisation_settings.climatisation_element_settings.zone_rear_left_enabled",
    "climatisation_settings.climatisation_element_settings.zone_front_right_enabled",
    "climatisation_settings.climatisation_element_settings.zone_front_left_enabled",
    "climatisation_settings.climatisation_element_settings.is_mirror_heating_enabled",
    "clamp_s.value", "clamp_s.state", "clamp_15.value", "clamp_15.state",
    "charging_state_report.immediate_action_state", "charging_state_report.error_code",
    "charging_state_report.charging_scenario", "charging_state_report.charge_mode",
    "car_captured_utc_timestamp", "battery_state_report.charge_energy", "auth_level",
    "additional_consumptions.residual_consumption",
    "additional_consumptions.interior_climatization_consumption", "actuation",
]


def test_all_euda_v2_log_fields_are_known(caplog):
    """Every field from the 2026-12-21 unmapped-sensor log is either mapped or
    deliberately classified; none should be reported as a new unmapped sensor."""
    data = [{"key": f"f{i}", "dataFieldName": name, "value": "1"}
            for i, name in enumerate(EUDA_V2_LOG_FIELDS)]
    dataset = Dataset.from_json({"vin": VIN, "Data": data})
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.vw_eu_data_act"):
        Connector._detect_unmapped_fields(VIN, dataset)  # pylint: disable=protected-access
    assert "New unmapped sensor" not in caplog.text
    assert len(EUDA_V2_LOG_FIELDS) == 69


# --- position and vehicle state on real 2.0.0 exports (anonymised) ---------
# The ID. family sends the structured location block, the SEAT / CUPRA flat
# format a parking position and clampstate; each format keeps its own units.

def _load_location_sample(name) -> Dataset:
    path = os.path.join(os.path.dirname(__file__), f"{name}_location_sample_dataset.json")
    with open(path, encoding="utf-8") as fh:
        return Dataset.from_json(json.load(fh))


@pytest.mark.parametrize("name, lat, lon, altitude, heading, state", [
    # ID.3 2026: altitude in cm, heading in 0.1 deg, report sent on CLAMP15_OFF
    # while clamp_15.value still says true.
    ("id3", 49.581915, 8.737713, 144.78, 51.1, GenericVehicle.State.PARKED),
    # ID.4 2023: UPDATE_REASON_OTHER leaves the state untouched.
    ("id4", 49.748162, 8.015807, 249.21, 88.1, None),
    # SEAT Leon e-HYBRID (flat): altitude in m, direction in degrees (parked
    # facing slightly east of north), clamp_S_off.
    ("leon_ehybrid", 45.910576, 4.905809, 118.0, 3.0, GenericVehicle.State.PARKED),
])
def test_location_samples_map_position_and_state(connector, name, lat, lon, altitude, heading, state):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _load_location_sample(name))  # pylint: disable=protected-access
    v = garage.get_vehicle(VIN)
    assert v.position.latitude.value == pytest.approx(lat)
    assert v.position.longitude.value == pytest.approx(lon)
    assert v.position.altitude.value == pytest.approx(altitude)
    assert v.position.heading.value == pytest.approx(heading)
    assert v.state.value == state


@pytest.mark.parametrize("raw, expected", [
    ("clamp_15_on", GenericVehicle.State.IGNITION_ON),
    ("clamp_S_off", GenericVehicle.State.PARKED),
    ("clamp_S_on_clamp_15_off", GenericVehicle.State.PARKED),
    ("invalid", None),
    (None, None),
])
def test_state_from_clampstate(raw, expected):
    assert _state_from_clampstate(raw) == expected


def test_clampstate_drives_state_without_update_reason(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(("clampstate", "clamp_15_on")))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).state.value == GenericVehicle.State.IGNITION_ON
    connector._map_dataset(VIN, _v2_dataset(("clampstate", "clamp_S_off")))  # pylint: disable=protected-access
    assert garage.get_vehicle(VIN).state.value == GenericVehicle.State.PARKED


def test_update_reason_wins_over_clampstate(connector):
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _v2_dataset(  # pylint: disable=protected-access
        ("update_reason", "UPDATE_REASON_CLAMP15_OFF"), ("clampstate", "clamp_15_on")))
    assert garage.get_vehicle(VIN).state.value == GenericVehicle.State.PARKED


def test_flat_parking_position_extras(connector):
    """The flat position is the parking spot: its type, accuracy (catalog
    "Precision", m) and parking time are mapped too. The ID. block has none."""
    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _load_location_sample("leon_ehybrid"))  # pylint: disable=protected-access
    position = garage.get_vehicle(VIN).position
    assert position.position_type.value == Position.PositionType.PARKING
    assert position.accuracy.value == pytest.approx(8.0)
    assert position.accuracy.unit == Length.M
    assert position.parked_since.value == datetime(2026, 12, 22, 15, 0, 47, tzinfo=timezone.utc)

    garage, _ = _v2_vehicle(connector)
    connector._map_dataset(VIN, _load_location_sample("id3"))  # pylint: disable=protected-access
    position = garage.get_vehicle(VIN).position
    assert position.position_type.value is None
    assert getattr(position, 'accuracy', None) is None
