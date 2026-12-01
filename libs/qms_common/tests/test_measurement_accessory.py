from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from qms_common.measurement_accessory import AccessoryError, CaptureRequest, Reading, validate_reading


@pytest.fixture
def capture():
    now = datetime.now(timezone.utc)
    request = CaptureRequest("capture-1", "asset-1", "mm", "measurement", now)
    reading = Reading("capture-1", "asset-1", 1.25, "mm", "simulated:source-1", now, "latest")
    return request, reading, now


@pytest.mark.parametrize(("changes", "message"), [
    ({"capture_id": "expired-capture"}, "different capture"),
    ({"asset_id": "other-asset"}, "different asset"),
    ({"units": "in"}, "No units were converted"),
    ({"units": ""}, "No units were converted"),
    ({"status": "disconnected", "message": "Gauge is disconnected"}, "Gauge is disconnected"),
    ({"status": ""}, "missing status"),
    ({"value": None}, "finite numeric"),
    ({"value": True}, "finite numeric"),
    ({"value": "1.25"}, "finite numeric"),
    ({"value": float("nan")}, "finite numeric"),
    ({"value": float("inf")}, "finite numeric"),
    ({"value": 10 ** 400}, "too large"),
    ({"source_id": ""}, "identify"),
    ({"acquisition_mode": "fresh"}, "acquisition mode"),
    ({"received_at": datetime(2026, 1, 1)}, "timezone-aware"),
    ({"received_at": "today"}, "timezone-aware"),
    ({"sampled_at": datetime(2026, 1, 1)}, "device sample time"),
])
def test_rejects_invalid_accessory_responses(capture, changes, message):
    request, reading, now = capture
    with pytest.raises(AccessoryError, match=message):
        validate_reading(request, replace(reading, **changes), "latest", now)


@pytest.mark.parametrize("offset", [-1, 1])
def test_receipt_must_belong_to_request_not_a_previous_or_future_response(capture, offset):
    request, reading, now = capture
    with pytest.raises(AccessoryError, match="outside this capture"):
        validate_reading(request, replace(reading, received_at=now + timedelta(seconds=offset)), "latest", now)


def test_cached_physical_sample_is_not_claimed_to_be_fresh_and_equal_values_are_allowed(capture):
    request, reading, now = capture
    reading = replace(reading, sampled_at=now - timedelta(hours=1))
    assert validate_reading(request, reading, "latest", now) == 1.25
    next_request = replace(request, capture_id="capture-2")
    assert validate_reading(next_request, replace(reading, capture_id="capture-2"), "latest", now) == 1.25
    with pytest.raises(AccessoryError, match="malformed"):
        validate_reading(request, {"value": 1.25}, "latest", now)
