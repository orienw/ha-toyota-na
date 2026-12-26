"""Remote start timing and vehicle measurement units."""

from datetime import UTC, datetime

from common import make_24mm_vehicle, make_vehicle

from custom_components.toyota_na.vehicle import VehicleFeatures
from custom_components.toyota_na.vehicle_values import Measurement, RemoteStart


def test_remote_start_timing_is_not_clamped_or_gated_by_running_state(freezer):
    freezer.move_to("2026-10-23T12:00:00Z")
    remote = RemoteStart(
        on=True,
        timer=10,
        start_time=datetime(2026, 10, 23, 11, 55, tzinfo=UTC),
    )
    assert remote.start_time == datetime(2026, 10, 23, 11, 55, tzinfo=UTC)
    assert remote.end_time == datetime(2026, 10, 23, 12, 5, tzinfo=UTC)
    assert remote.time_left == 5

    remote.on = False
    assert remote.on is False
    assert remote.time_left == 5
    remote.timer = 2
    assert remote.end_time == datetime(2026, 10, 23, 11, 57, tzinfo=UTC)
    assert remote.time_left == -3


def test_remote_start_accepts_missing_session_metadata(freezer):
    freezer.move_to("2026-10-23T12:00:00Z")
    remote = RemoteStart(on=True, timer=None)
    assert remote.start_time is None
    assert remote.end_time is None
    assert remote.time_left is None
    remote.start_time = datetime(2026, 10, 23, 11, 55, tzinfo=UTC)
    assert remote.end_time is None
    remote.timer = 7.5
    assert remote.end_time == datetime(2026, 10, 23, 12, 2, 30, tzinfo=UTC)
    assert remote.time_left == 2.5
    remote.start_time = None
    assert remote.end_time is None
    assert remote.time_left is None


def test_unitless_reading_keeps_the_last_known_unit():
    vehicle = make_vehicle()
    vehicle._parse_telemetry({"odometer": {"value": 1234, "unit": "mi"}})
    vehicle._parse_telemetry({"odometer": 1235})
    assert vehicle.features[VehicleFeatures.Odometer] == Measurement(1235, "mi")

    vehicle._parse_telemetry({"odometer": {"value": 2000, "unit": "km"}})
    assert vehicle.features[VehicleFeatures.Odometer] == Measurement(2000, "km")


def test_null_unit_uses_the_default_unit():
    vehicle = make_24mm_vehicle()
    vehicle.apply_graphql_status(
        {
            "electric": {
                "battery": {"plugInEnergy": {"value": 60, "unit": None}},
                "charging": {"chargeSettings": {"targetLimit": {"value": 80, "unit": None}}},
            }
        }
    )
    assert vehicle.features[VehicleFeatures.ChargeLevel] == Measurement(60, "%")
    assert vehicle.features[VehicleFeatures.ChargeTargetLimit] == Measurement(80, "%")
